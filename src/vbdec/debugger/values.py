"""Read VB6 values out of a process's memory."""
from __future__ import annotations

import struct
from datetime import datetime, timedelta
from typing import Callable, Protocol

MAX_STRING = 4096


class Memory(Protocol):
    def read(self, address: int, size: int) -> bytes: ...


class MemoryError_(Exception):
    """Memory could not be read."""


# VARIANT types
VT_NAMES = {
    0: "Empty", 1: "Null", 2: "Integer", 3: "Long", 4: "Single", 5: "Double", 6: "Currency",
    7: "Date", 8: "String", 9: "Object", 10: "Error", 11: "Boolean", 12: "Variant", 13: "Unknown",
    14: "Decimal", 17: "Byte",
}
VT_BYREF = 0x4000
VT_ARRAY = 0x2000

TYPE_SIZES = {
    "Byte": 1, "Boolean": 2, "Integer": 2, "Long": 4, "Single": 4, "Double": 8, "Currency": 8,
    "Date": 8, "String": 4, "Object": 4, "Variant": 16, "Pointer": 4,
}
TYPES = tuple(TYPE_SIZES)
_VB_EPOCH = datetime(1899, 12, 30)


def _u32(mem: Memory, addr: int) -> int:
    return struct.unpack("<I", mem.read(addr, 4))[0]


def read_bstr(mem: Memory, ptr: int) -> str | None:
    """A BSTR: UTF-16 text whose byte length is the dword in front of it."""
    if ptr == 0:
        return None
    n = _u32(mem, ptr - 4)
    if n > 0x7FFFFFFF:
        raise MemoryError_(f"bad BSTR length at {ptr:#x}")
    raw = mem.read(ptr, min(n, MAX_STRING * 2))
    text = raw.decode("utf-16-le", errors="replace")
    return text + ("…" if n > MAX_STRING * 2 else "")


def _date(d: float) -> str:
    try:
        return (_VB_EPOCH + timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, ValueError):
        return f"<date {d}>"


def _quote(s: str | None) -> str:
    return "vbNullString" if s is None else '"' + s.replace('"', '""') + '"'


def read_value(mem: Memory, addr: int, vbtype: str) -> str:
    """Format the value of type ``vbtype`` stored at ``addr`` like VB would show it."""
    try:
        if vbtype == "Byte":
            return str(mem.read(addr, 1)[0])
        if vbtype == "Boolean":
            v = struct.unpack("<h", mem.read(addr, 2))[0]
            return "True" if v else "False"
        if vbtype == "Integer":
            return str(struct.unpack("<h", mem.read(addr, 2))[0])
        if vbtype == "Long":
            v = struct.unpack("<i", mem.read(addr, 4))[0]
            return f"{v}  (&H{v & 0xFFFFFFFF:X})"
        if vbtype == "Pointer":
            return f"&H{_u32(mem, addr):08X}"
        if vbtype == "Single":
            return f"{struct.unpack('<f', mem.read(addr, 4))[0]:g}"
        if vbtype == "Double":
            return f"{struct.unpack('<d', mem.read(addr, 8))[0]:g}"
        if vbtype == "Currency":
            return f"{struct.unpack('<q', mem.read(addr, 8))[0] / 10000:.4f}"
        if vbtype == "Date":
            return _date(struct.unpack("<d", mem.read(addr, 8))[0])
        if vbtype == "String":
            return _quote(read_bstr(mem, _u32(mem, addr)))
        if vbtype == "Object":
            p = _u32(mem, addr)
            return "Nothing" if p == 0 else f"<object &H{p:08X}>"
        if vbtype == "Variant":
            return read_variant(mem, addr)
    except MemoryError_ as exc:
        return f"<{exc}>"
    except OSError as exc:
        return f"<unreadable: {exc}>"
    return f"<unknown type {vbtype}>"


def read_variant(mem: Memory, addr: int) -> str:
    vt = struct.unpack("<H", mem.read(addr, 2))[0]
    base = vt & ~(VT_BYREF | VT_ARRAY)
    name = VT_NAMES.get(base, f"vt{base}")
    if vt & VT_ARRAY:
        return f"<{name}() array>"
    data = addr + 8
    if vt & VT_BYREF:
        data = _u32(mem, data)
    if base == 0:
        return "Empty"
    if base == 1:
        return "Null"
    if base == 10:
        return f"Error {_u32(mem, data)}"
    if base in (13, 9) or base not in VT_NAMES:
        return f"<{name}>" if base not in (9, 13) else read_value(mem, data, "Object")
    if base == 12:
        return read_variant(mem, data)
    if base == 14:
        return "<Decimal>"
    inner = read_value(mem, data, name)
    return f"{inner}  ({name})"


def parse_type(text: str) -> str | None:
    for t in TYPES:
        if t.lower() == text.strip().lower():
            return t
    return None


ReadFn = Callable[[int, int], bytes]


class FuncMemory:
    """Adapts a ``read(address, size)`` function to the Memory protocol."""

    def __init__(self, fn: ReadFn):
        self.read = fn  # type: ignore[assignment]
