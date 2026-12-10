#!/usr/bin/env python3
"""macOS 默认输入/输出设备的查看与切换，只用 ctypes 打 CoreAudio，不装任何东西。

为什么需要它：会议室那台机器插上 Jabra 之后，如果系统默认输出还是内置扬声器，
浏览器朗读出来的声音就是从 Mac mini 的小喇叭里响，而不是从 Jabra 出来；
默认输入也可能被向日葵这类虚拟声卡占着。macOS 没有改默认设备的命令行工具，
SwitchAudioSource 要 brew 装，而国内连不上 GitHub/ghcr。CoreAudio 就三个函数，
自己调反而最省事。

    python voice/audio_device.py                      # 列设备，标出默认
    python voice/audio_device.py --input Jabra         # 默认输入换成 Jabra
    python voice/audio_device.py --output Jabra        # 默认输出换成 Jabra
    python voice/audio_device.py --input Jabra --output Jabra

名字只要是不区分大小写的子串即可，例如 Jabra / SPEAK / 扬声器。
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, byref, c_long, c_uint32, c_void_p

CA = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
CF = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

SYSTEM_OBJECT = 1
UTF8 = 0x08000100


class Address(ctypes.Structure):
    _fields_ = [
        ("mSelector", c_uint32),
        ("mScope", c_uint32),
        ("mElement", c_uint32),
    ]


def fourcc(code: str) -> int:
    value = 0
    for ch in code.encode("ascii"):
        value = (value << 8) | ch
    return value


SEL_DEVICES = fourcc("dev#")
SEL_NAME = fourcc("lnam")
SEL_STREAMS = fourcc("slay")
SEL_DEFAULT_IN = fourcc("dIn ")
SEL_DEFAULT_OUT = fourcc("dOut")
SCOPE_GLOBAL = fourcc("glob")
SCOPE_INPUT = fourcc("inpt")
SCOPE_OUTPUT = fourcc("outp")

CA.AudioObjectGetPropertyDataSize.argtypes = [
    c_uint32, POINTER(Address), c_uint32, c_void_p, POINTER(c_uint32)
]
CA.AudioObjectGetPropertyData.argtypes = [
    c_uint32, POINTER(Address), c_uint32, c_void_p, POINTER(c_uint32), c_void_p
]
CA.AudioObjectSetPropertyData.argtypes = [
    c_uint32, POINTER(Address), c_uint32, c_void_p, c_uint32, c_void_p
]

CF.CFStringGetLength.argtypes = [c_void_p]
CF.CFStringGetLength.restype = c_long
CF.CFStringGetMaximumSizeForEncoding.argtypes = [c_long, c_uint32]
CF.CFStringGetMaximumSizeForEncoding.restype = c_long
CF.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p, c_long, c_uint32]
CF.CFStringGetCString.restype = ctypes.c_bool
CF.CFRelease.argtypes = [c_void_p]


def _addr(selector: int, scope: int) -> Address:
    return Address(selector, scope, 0)


def device_ids() -> list[int]:
    addr = _addr(SEL_DEVICES, SCOPE_GLOBAL)
    size = c_uint32()
    if CA.AudioObjectGetPropertyDataSize(SYSTEM_OBJECT, byref(addr), 0, None, byref(size)) != 0:
        return []
    count = size.value // ctypes.sizeof(c_uint32)
    if not count:
        return []
    buf = (c_uint32 * count)()
    size.value = ctypes.sizeof(buf)
    if CA.AudioObjectGetPropertyData(SYSTEM_OBJECT, byref(addr), 0, None, byref(size), buf) != 0:
        return []
    return [int(v) for v in buf]


def device_name(dev: int) -> str:
    addr = _addr(SEL_NAME, SCOPE_GLOBAL)
    size = c_uint32(ctypes.sizeof(c_void_p))
    ref = c_void_p()
    if CA.AudioObjectGetPropertyData(dev, byref(addr), 0, None, byref(size), byref(ref)) != 0 or not ref:
        return f"<设备 {dev}>"
    try:
        length = CF.CFStringGetLength(ref)
        room = CF.CFStringGetMaximumSizeForEncoding(length, UTF8) + 1
        buf = ctypes.create_string_buffer(room)
        if CF.CFStringGetCString(ref, buf, room, UTF8):
            return buf.value.decode("utf-8", "replace")
        return f"<设备 {dev}>"
    finally:
        CF.CFRelease(ref)


def channel_count(dev: int, scope: int) -> int:
    """数一下某方向的声道数：为 0 就说明这个设备没有该方向。"""
    addr = _addr(SEL_STREAMS, scope)
    size = c_uint32()
    if CA.AudioObjectGetPropertyDataSize(dev, byref(addr), 0, None, byref(size)) != 0 or size.value < 8:
        return 0
    raw = ctypes.create_string_buffer(size.value)
    size2 = c_uint32(size.value)
    if CA.AudioObjectGetPropertyData(dev, byref(addr), 0, None, byref(size2), raw) != 0:
        return 0
    count = ctypes.cast(raw, POINTER(c_uint32))[0]
    total = 0
    base = ctypes.addressof(raw)
    for i in range(count):
        # AudioBufferList: UInt32 mNumberBuffers + (padding) + AudioBuffer[]，每项 16 字节
        channels = ctypes.cast(base + 8 + i * 16, POINTER(c_uint32))[0]
        total += int(channels)
    return total


def default_device(selector: int) -> int:
    addr = _addr(selector, SCOPE_GLOBAL)
    size = c_uint32(ctypes.sizeof(c_uint32))
    value = c_uint32()
    if CA.AudioObjectGetPropertyData(SYSTEM_OBJECT, byref(addr), 0, None, byref(size), byref(value)) != 0:
        return 0
    return int(value.value)


def set_default_device(selector: int, dev: int) -> None:
    addr = _addr(selector, SCOPE_GLOBAL)
    value = c_uint32(dev)
    status = CA.AudioObjectSetPropertyData(
        SYSTEM_OBJECT, byref(addr), 0, None, ctypes.sizeof(value), byref(value)
    )
    if status != 0:
        raise OSError(f"设置默认设备失败，CoreAudio 返回 {status}")


def snapshot() -> list[dict]:
    din = default_device(SEL_DEFAULT_IN)
    dout = default_device(SEL_DEFAULT_OUT)
    out = []
    for dev in device_ids():
        out.append(
            {
                "id": dev,
                "name": device_name(dev),
                "inputs": channel_count(dev, SCOPE_INPUT),
                "outputs": channel_count(dev, SCOPE_OUTPUT),
                "default_input": dev == din,
                "default_output": dev == dout,
            }
        )
    return out


def find(text: str, need: str) -> dict:
    want = text.lower()
    hits = [d for d in snapshot() if want in d["name"].lower() and d[need] > 0]
    if not hits:
        names = "、".join(f"{d['name']}" for d in snapshot())
        raise SystemExit(f"没找到名字含「{text}」且有{'输入' if need == 'inputs' else '输出'}的设备。\n现有：{names}")
    if len(hits) > 1:
        names = "、".join(d["name"] for d in hits)
        raise SystemExit(f"含「{text}」的设备不止一个：{names}\n换个更精确的名字。")
    return hits[0]


def main() -> None:
    args = sys.argv[1:]
    want_in = want_out = None
    i = 0
    while i < len(args):
        if args[i] in {"--input", "--output"}:
            if i + 1 >= len(args):
                raise SystemExit(f"{args[i]} 后面要跟设备名")
            if args[i] == "--input":
                want_in = args[i + 1]
            else:
                want_out = args[i + 1]
            i += 2
        elif args[i] in {"-h", "--help"}:
            print(__doc__)
            return
        else:
            raise SystemExit(f"看不懂的参数：{args[i]}\n{__doc__}")

    if want_in is None and want_out is None:
        for dev in snapshot():
            marks = []
            if dev["default_input"]:
                marks.append("默认输入")
            if dev["default_output"]:
                marks.append("默认输出")
            io = f"入{dev['inputs']} 出{dev['outputs']}"
            print(f"#{dev['id']:<4} {dev['name']:<34} {io:<10} {'、'.join(marks)}")
        return

    if want_in:
        dev = find(want_in, "inputs")
        set_default_device(SEL_DEFAULT_IN, dev["id"])
        print(f"默认输入 → {dev['name']}（入{dev['inputs']}）")
    if want_out:
        dev = find(want_out, "outputs")
        set_default_device(SEL_DEFAULT_OUT, dev["id"])
        print(f"默认输出 → {dev['name']}（出{dev['outputs']}）")


if __name__ == "__main__":
    main()
