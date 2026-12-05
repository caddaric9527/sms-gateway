"""从模块的 DBG 日志口抓短信原始 PDU。

为什么需要它：Air780EPM 只支持 LuatOS 开发，短信在模块内核里解析，桥接脚本
拿到的只有解码后的 `txt`。而内核解 alphanumeric 发件人（Google 这类字母数字
地址）时，把 `Address-Length`（半字节数）当成字符数，多读了 4 个字节，指针
整体后移 —— 正文因此带着 32 bit 错位往下解，变成 `?#+?J?iJa...` 这种乱码。
这段正文在模块侧就已经损坏，光靠 `txt` 无法还原。

内核留了后门：`sms.debug(true)` 之后，`luat_sms_pdu_message_unpack()` 会打一行
`PDU Data: <hex>` 到 DBG 日志。DBG 走同一台模块的另一个 USB 复合接口，和协议口
互不干扰 —— 所以可以「一边收短信，一边抓报文」，再由网关用 pdu.py 自己解。
pdu.py 里 `(addr_len * 4) // 7` 的算法是符合 3GPP TS 23.040 的，能正确解出
字母数字发件人。

本模块只做两件事：按 0x7E 切帧、在帧里找 PDU hex。日志帧内部的指针/参数布局
不需要知道 —— PDU 在帧里就是明文 ASCII。
"""
from __future__ import annotations

import re
import threading
import time
from collections import deque

from .config import settings

try:
    import serial
    HAS_SERIAL = True
except ImportError:
    serial = None  # type: ignore
    HAS_SERIAL = False


FRAME_DELIM = b"\x7e"          # LuatOS DBG 帧定界符
PDU_TOKEN = b"PDU Data:"       # 内核 LLOGI("PDU Data: %s", hex)
MAX_AGE = 12.0                 # PDU 与 +SMS 之间允许的最大时间差
MAX_KEEP = 16                  # 未消费的 PDU 上限，超过就丢最老的

_HEX_RUN = re.compile(rb"[0-9A-Fa-f]{20,}")


def extract_pdu(frame: bytes) -> str:
    """在一个日志帧里找出 PDU hex（大写）。找不到返回空串。

    帧里可能还有别的字符串参数，所以取长度最长的 hex 串，而不是第一个 ——
    短信 PDU 最短也有 20 个字符，一眼就能和 `%d` 之类区分开。
    """
    idx = frame.find(PDU_TOKEN)
    if idx < 0:
        return ""
    tail = frame[idx + len(PDU_TOKEN):]
    best = b""
    for match in _HEX_RUN.finditer(tail):
        run = match.group(0)
        if len(run) % 2:            # hex 必然是偶数长度，末尾多半个就丢掉
            run = run[:-1]
        if len(run) > len(best):
            best = run
    return best.decode("ascii").upper()


class FrameSlicer:
    """把连续的字节流切成日志帧，容忍任意切分位置。"""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, chunk: bytes) -> list[str]:
        self._buf += chunk
        segments = self._buf.split(FRAME_DELIM)
        self._buf = segments.pop()      # 末段可能还没收完，留到下一轮
        if len(self._buf) > 16384:      # 一直等不到定界符说明流已失步，丢掉重来
            self._buf = self._buf[-4096:]
        out: list[str] = []
        for seg in segments:
            pdu = extract_pdu(seg)
            if pdu:
                out.append(pdu)
        return out


class PduLogReader:
    """在某个串口上持续读日志帧，缓存最近抓到的 PDU。"""

    def __init__(self, port: str, max_age: float = MAX_AGE) -> None:
        self.port = port
        self.max_age = max_age
        self.connected = False
        self.last_error = ""
        self.total = 0                       # 累计抓到的 PDU 条数
        self._queue: deque[tuple[float, str]] = deque(maxlen=MAX_KEEP)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._slicer = FrameSlicer()
        self.ser = None

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        if not HAS_SERIAL:
            self.last_error = "未安装 pyserial"
            return False
        if self._thread and self._thread.is_alive():
            return True
        try:
            ser = serial.Serial()
            ser.port = self.port
            ser.baudrate = settings.modem_baud or 115200
            ser.timeout = 0.2
            ser.open()
        except Exception as exc:
            self.last_error = f"{self.port} 打开失败: {exc}"
            return False
        self.ser = ser
        self.connected = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=f"dbg-{self.port}", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread and thread.is_alive():
            thread.join(timeout=1.0)
        self.connected = False
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            ser = self.ser
            if not ser:
                return
            try:
                chunk = ser.read(4096)
            except Exception as exc:
                self.connected = False
                self.last_error = f"日志口读取失败: {exc}"
                return
            if chunk:
                self.feed(chunk)

    # ------------------------------------------------------------------ 数据
    def feed(self, chunk: bytes, now: float | None = None) -> list[str]:
        """喂入原始字节，返回本次新抓到的 PDU。测试直接调这里。"""
        stamps = self._slicer.feed(chunk)
        if not stamps:
            return stamps
        ts = time.time() if now is None else now
        with self._lock:
            for pdu in stamps:
                self._queue.append((ts, pdu))
            self.total += len(stamps)
        return stamps

    def pop_recent(self, max_age: float | None = None) -> str:
        """取最早一条未消费的 PDU；超过时限的一律丢弃。

        按「最早优先」出队：内核先打 PDU、再回调 Lua 发 `+SMS`，两条短信连着来时
        顺序天然对齐。
        """
        limit = self.max_age if max_age is None else max_age
        now = time.time()
        with self._lock:
            while self._queue and now - self._queue[0][0] > limit:
                self._queue.popleft()
            if not self._queue:
                return ""
            return self._queue.popleft()[1]

    def pending(self) -> int:
        with self._lock:
            return len(self._queue)


# --------------------------------------------------------------------------- #
# 发现日志口
# --------------------------------------------------------------------------- #
_DBG_CACHE: dict[str, list[str]] = {}


def _answers_ping(port: str, timeout: float = 1.6) -> bool:
    """协议口会回 +PONG；日志口和 AT 口都不会。用来排除真正的业务串口。"""
    from .luatos import probe_bridge

    return probe_bridge(port, timeout)


def dbg_ports(modem_port: str) -> list[str]:
    """给一台模块挑出候选日志口（同 USB 复合设备的其它接口）。

    不做「谁是 DBG」的精确判定：同组里除了协议口之外的接口可能就是 DBG、AT、
    或者诊断口，从外面看不出区别。干脆都挂上只读监听，谁真吐出 PDU 谁就是，
    这样不会因为接口编号变化而失效。找不到返回空列表。
    """
    want = (settings.modem_dbg_port or "auto").strip()
    if want.lower() == "off":
        return []
    if want.lower() != "auto":
        return [want]
    if modem_port in _DBG_CACHE:
        return _DBG_CACHE[modem_port]

    try:
        from .device import candidate_groups
        groups = candidate_groups()
    except Exception:
        groups = []

    siblings: list[str] = []
    for _key, ports in groups:
        if modem_port in ports:
            siblings = [p for p in ports if p != modem_port]
            break
    out: list[str] = []
    for port in siblings[:3]:
        if _answers_ping(port):
            continue                      # 应答 PING = 又一个协议口，不是日志口
        out.append(port)
    if out:
        _DBG_CACHE[modem_port] = out
    return out
