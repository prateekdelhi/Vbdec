"""Local variables, arguments and globals of a native VB procedure.

Native VB6 procedures use an EBP frame: locals live at ``[ebp - X]`` and
arguments at ``[ebp + X]`` (``[ebp+8]`` is ``Me`` in a form or class). Names
follow the usual convention: ``var_C8`` is ``[ebp-0xC8]``, ``arg_C`` is
``[ebp+0xC]``, ``g_5B79444`` is the global at ``0x5B79444``.

Types are inferred from the runtime functions the code hands each slot to:
a slot freed with ``__vbaFreeStr`` is a String, with ``__vbaFreeVar`` a
Variant, and so on. Slots with no evidence default to Long.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..disasm import Line

# runtime function -> type of the slot whose address is passed to it
_ADDR_TYPE = {
    "__vbaFreeStr": "String",
    "__vbaFreeStrList": "String",
    "__vbaStrMove": "String",
    "__vbaStrCopy": "String",
    "__vbaFreeVar": "Variant",
    "__vbaFreeVarList": "Variant",
    "__vbaVarMove": "Variant",
    "__vbaVarCopy": "Variant",
    "__vbaVarDup": "Variant",
    "__vbaFreeObj": "Object",
    "__vbaFreeObjList": "Object",
    "__vbaObjSet": "Object",
    "__vbaObjSetAddref": "Object",
}
_LEA = re.compile(r"^(e[a-d]x|e[sd]i), \[ebp ([+-]) (0x[0-9a-f]+|\d+)\]$")
_EBP_REF = re.compile(r"(byte|word|dword|qword) ptr \[ebp ([+-]) (0x[0-9a-f]+|\d+)\]")
_ABS_REF = re.compile(r"(byte|word|dword|qword) ptr \[(0x[0-9a-f]+)\]")
_SIZE_TYPE = {"byte": "Byte", "word": "Integer", "dword": "Long", "qword": "Double"}
_LOOKBACK = 8


@dataclass
class Slot:
    name: str
    offset: int  # from EBP (locals negative), or absolute address for globals
    vbtype: str
    evidence: str = ""
    is_global: bool = False

    def address(self, ebp: int) -> int:
        return self.offset if self.is_global else (ebp + self.offset) & 0xFFFFFFFF


@dataclass
class Frame:
    locals: list[Slot] = field(default_factory=list)
    args: list[Slot] = field(default_factory=list)
    globals: list[Slot] = field(default_factory=list)

    def all(self) -> list[Slot]:
        return self.args + self.locals + self.globals

    def find(self, name: str) -> Slot | None:
        name = name.lower()
        return next((s for s in self.all() if s.name.lower() == name), None)


def slot_name(offset: int) -> str:
    return f"var_{-offset:X}" if offset < 0 else f"arg_{offset:X}"


def analyse_frame(lines: list[Line], image_lo: int = 0, image_hi: int = 0xFFFFFFFF,
                  has_me: bool = True) -> Frame:
    """Collect the frame slots a procedure uses, from its disassembly."""
    slots: dict[int, Slot] = {}
    globs: dict[int, Slot] = {}

    def note(off: int, vbtype: str, why: str, strong: bool) -> None:
        cur = slots.get(off)
        if cur is None:
            slots[off] = Slot(slot_name(off), off, vbtype, why)
        elif strong and (cur.evidence.startswith("size") or not cur.evidence):
            cur.vbtype, cur.evidence = vbtype, why

    for i, ln in enumerate(lines):
        for m in _EBP_REF.finditer(ln.operands):
            off = int(m.group(3), 0) * (-1 if m.group(2) == "-" else 1)
            if off in (0, 4):  # saved EBP and return address
                continue
            note(off, _SIZE_TYPE[m.group(1)], f"size {m.group(1)}", False)
        for m in _ABS_REF.finditer(ln.operands):
            addr = int(m.group(2), 16)
            if image_lo <= addr < image_hi and not ln.comment:  # skip import slots
                globs.setdefault(addr, Slot(f"g_{addr:X}", addr, _SIZE_TYPE[m.group(1)], "global", True))
        if ln.mnemonic == "call" and ln.comment in _ADDR_TYPE:
            vbtype = _ADDR_TYPE[ln.comment]
            for prev in reversed(lines[max(0, i - _LOOKBACK) : i]):
                if prev.mnemonic == "call":
                    break
                m = _LEA.match(prev.operands) if prev.mnemonic == "lea" else None
                if m:
                    off = int(m.group(3), 0) * (-1 if m.group(2) == "-" else 1)
                    note(off, vbtype, ln.comment, True)
        elif ln.mnemonic == "lea":
            m = _LEA.match(ln.operands)
            if m:
                off = int(m.group(3), 0) * (-1 if m.group(2) == "-" else 1)
                if off not in (0, 4):
                    note(off, "Long", "", False)

    frame = Frame()
    for off in sorted(slots):
        (frame.args if off > 0 else frame.locals).append(slots[off])
    frame.locals.sort(key=lambda s: -s.offset)  # var_8, var_C, ... like the stack grows
    frame.globals = sorted(globs.values(), key=lambda s: s.offset)
    if has_me and frame.args and frame.args[0].offset == 8:
        frame.args[0].name = "Me"
        frame.args[0].vbtype = "Object"
    return frame
