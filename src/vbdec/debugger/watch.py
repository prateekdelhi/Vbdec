"""Watch expressions.

Syntax: ``<target> [as <Type>]`` where target is one of

* a frame or global name: ``var_C8``, ``arg_C``, ``Me``, ``g_5B79444``
* a register: ``eax`` ... ``eip``
* a memory reference: ``[ebp-0xC8]``, ``[esp+4]``, ``[0x5B79444]``
* an address: ``0x5B79444`` or ``&H5B79444`` (same as ``[...]``)

Without ``as``, a known slot uses its inferred type and anything else is a Long.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .frame import Frame
from .values import Memory, describe_pointer, parse_type, read_value

REGISTERS = ("eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp", "eip")
_AS = re.compile(r"^(.*?)\s+as\s+(\w+)\s*$", re.I)
_MEM = re.compile(r"^\[\s*(\w+)?\s*(?:([+-])\s*(0x[0-9a-f]+|&h[0-9a-f]+|\d+))?\s*\]$", re.I)


class WatchError(ValueError):
    pass


def _num(text: str) -> int:
    t = text.strip().lower()
    if t.startswith("&h"):
        return int(t[2:], 16)
    return int(t, 0)


@dataclass
class WatchResult:
    expression: str
    address: int | None
    vbtype: str
    value: str


def evaluate(expr: str, regs: dict[str, int], mem: Memory, frame: Frame | None) -> WatchResult:
    text = expr.strip()
    vbtype = None
    m = _AS.match(text)
    if m:
        text = m.group(1).strip()
        vbtype = parse_type(m.group(2))
        if vbtype is None:
            raise WatchError(f"unknown type {m.group(2)!r}")
    low = text.lower()

    if low in REGISTERS and vbtype is None:
        v = regs[low]
        shown = describe_pointer(mem, v) or str(v if v < 0x80000000 else v - 0x100000000)
        return WatchResult(expr, None, "Register", shown)

    slot = frame.find(text) if frame else None
    if slot is None and re.fullmatch(r"g_[0-9a-f]+", low):
        address = int(low[2:], 16)
    elif slot is not None:
        address = slot.address(regs["ebp"])
        vbtype = vbtype or slot.vbtype
    elif (mm := _MEM.match(text)) is not None:
        base, sign, off = mm.groups()
        if base and base.lower() in REGISTERS:
            address = regs[base.lower()]
        elif base:
            address = _num(base)
        else:
            raise WatchError("empty memory reference")
        if off:
            address += _num(off) * (-1 if sign == "-" else 1)
    else:
        try:
            address = _num(text)
        except ValueError:
            raise WatchError(f"cannot understand {expr!r}") from None
    address &= 0xFFFFFFFF
    vbtype = vbtype or "Long"
    return WatchResult(expr, address, vbtype, read_value(mem, address, vbtype))
