"""DBG 日志口 PDU 抓取自测：帧切分、hex 提取、时间窗配对。

不依赖真实硬件，跑法：python -m tests.test_dbglog
"""
from __future__ import annotations

import sys
import time

from app.dbglog import FrameSlicer, PduLogReader, extract_pdu

results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((name, bool(cond), detail))


# 一条真实的 Google 验证码 PDU（字母数字发件人 + 7bit 正文）
PDU = ("00000BD0C7F7FBCC2E030000629150613250002AC7564C36A3D56CA0F41C947FD7E5"
       "A0E3FB7D669741F6B23C6D4E8FC3F4F4DB0D1ABFC96517")


def frame(fmt: bytes, args: bytes = b"") -> bytes:
    """按实测帧长相拼一个日志帧：7E 7E 头 … 格式串\\0 … 参数 7E。"""
    return (b"\x7e\x7e" + b"\x4c\x6a\xd2\x08\x02\x00\x00\x00\x00\x00"
            + fmt + b"\x00" + args + b"\x7e")


def main() -> int:
    # 1. 单个帧里取 PDU
    f = frame(b"I/sms PDU Data: " + PDU.encode() + b"\x00")
    check("取帧内 PDU", extract_pdu(f) == PDU, extract_pdu(f)[:24])

    # 2. 没有 token 的帧（普通 CSQ 日志）不误报
    csq = frame(b"D/uart +CSQ: %d", b"\x1a\x00\x00\x00")
    check("无 PDU 的帧返回空", extract_pdu(csq) == "", extract_pdu(csq))

    # 3. 帧里有多个 %d 参数时，不会被短 hex 串骗到
    noisy = frame(b"I/sms PDU Data: " + PDU.encode() + b"\x00" + b"ABCDEF" + b"\x2a\x00")
    check("忽略短 hex 串", extract_pdu(noisy) == PDU, extract_pdu(noisy)[:24])

    # 4. 逐字节喂入（最坏的分片方式）
    slicer = FrameSlicer()
    got: list[str] = []
    for byte in [bytes([b]) for b in f]:
        got += slicer.feed(byte)
    check("逐字节喂入仍可解析", got == [PDU], str(got)[:40])

    # 5. 一个 chunk 里有两帧
    slicer = FrameSlicer()
    two = slicer.feed(csq + f + f)
    check("多帧一次到达", two == [PDU, PDU], str(len(two)))

    # 6. 帧还没收完时不能吐 PDU（避免把半截 hex 当报文）
    slicer = FrameSlicer()
    head = f[:len(f) // 2]
    check("半帧不吐", slicer.feed(head) == [])
    tail = slicer.feed(f[len(f) // 2:])
    check("补齐后吐 PDU", tail == [PDU], str(tail)[:40])

    # 7. 流里的脏数据不影响后续帧
    slicer = FrameSlicer()
    check("脏数据后仍能恢复", slicer.feed(b"\x00\x13garbage" + f) == [PDU])

    # 8. 缓存：最早优先、过期的丢弃
    base = time.time()
    reader = PduLogReader("FAKE")
    reader.feed(frame(b"I/sms PDU Data: " + b"AA" * 30 + b"\x00"), now=base)
    reader.feed(frame(b"I/sms PDU Data: " + PDU.encode() + b"\x00"), now=base + 1)
    check("最早优先", reader.pop_recent(max_age=10.0) == "AA" * 30)
    check("第二条跟上", reader.pop_recent(max_age=10.0) == PDU)
    check("取空后返回空", reader.pop_recent(max_age=10.0) == "")

    reader2 = PduLogReader("FAKE")
    reader2.feed(frame(b"I/sms PDU Data: " + PDU.encode() + b"\x00"), now=0.0)
    check("超时丢弃", reader2.pop_recent(max_age=1.0) == "", "超过 1 秒应丢弃")

    # 9. 队列上限：洪泛时不会无限增长
    reader = PduLogReader("FAKE")
    for i in range(40):
        reader.feed(frame(b"I/sms PDU Data: " + (f"{i:02X}" * 20).encode() + b"\x00"))
    check("队列有上限", reader.pending() <= 16, str(reader.pending()))

    print()
    passed = sum(1 for _, ok, _ in results if ok)
    for name, ok, detail in results:
        print(f"  {'✔' if ok else '✘'} {name}" + (f"  [{detail}]" if detail and not ok else ""))
    print(f"\n{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
