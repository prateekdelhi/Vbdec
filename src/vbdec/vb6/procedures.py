"""Enumerate the procedures of a VB project and locate their code."""
from __future__ import annotations

import struct
from dataclasses import dataclass

from ..pe import PEError, PEImage
from .events import event_name
from .formprops import CTYPE_FORM
from .project import VBObject, VBProject

NATIVE_STUB = b"\x81\x6c\x24\x04"


@dataclass
class Procedure:
    obj: VBObject
    name: str
    kind: str  # "native" or "pcode"
    address: int  # native: first instruction; pcode: ProcDscInfo
    method_index: int | None = None
    is_event: bool = False
    # p-code only
    body_start: int = 0
    body_size: int = 0
    arg_size: int = 0
    frame_size: int = 0

    @property
    def qualified_name(self) -> str:
        return f"{self.obj.name}.{self.name}"


def follow_native_stub(img: PEImage, va: int) -> int:
    """``sub [esp+4], imm32 / jmp rel32`` -> jump target; other code unchanged."""
    try:
        code = img.read(va, 13)
    except PEError:
        return va
    if code[:4] == NATIVE_STUB and code[8] == 0xE9:
        return (va + 13 + struct.unpack_from("<i", code, 9)[0]) & 0xFFFFFFFF
    return va


def _read_pcode_desc(img: PEImage, proc: Procedure) -> bool:
    try:
        _table, arg_size, frame_size, size = struct.unpack("<IHHH", img.read(proc.address, 10))
    except PEError:
        return False
    if not size or size > proc.address - img.image_base:
        return False
    proc.arg_size, proc.frame_size, proc.body_size = arg_size, frame_size, size
    proc.body_start = proc.address - size
    return img.is_valid_va(proc.body_start)


def collect_procedures(project: VBProject) -> list[Procedure]:
    img = project.image
    native = project.is_native
    procs: list[Procedure] = []
    for obj in project.objects:
        # Name event handlers <control>_<event>; unknown events keep their slot number.
        ctypes: dict[str, int] = {}
        if obj.form:
            ctypes = {c.name: c.ctype for c in obj.form.root.walk()}
            ctypes[obj.form.root.name] = CTYPE_FORM
        event_names: dict[int, str] = {}
        native_events: list[tuple[str, int]] = []
        for c in obj.controls:
            ctype = CTYPE_FORM if c.name == "Form" else ctypes.get(c.name)
            for h in c.handlers:
                ev = event_name(ctype, h.index, c.event_count)
                label = f"{c.name}_{ev}" if ev else f"{c.name}_Event{h.index}"
                if h.method_index is not None:
                    event_names.setdefault(h.method_index, label)
                elif h.stub_kind == "native" and h.target:
                    native_events.append((label, h.target))
        seen: set[int] = set()
        for m in obj.methods:
            if not m.address or not img.is_valid_va(m.address):
                continue
            name = m.name or event_names.get(m.index) or f"Proc_{m.index}"
            if native:
                addr = follow_native_stub(img, m.address)
                p = Procedure(obj, name, "native", addr, m.index, m.index in event_names)
            else:
                p = Procedure(obj, name, "pcode", m.address, m.index, m.index in event_names)
                if not _read_pcode_desc(img, p):
                    continue
            seen.add(p.address)
            procs.append(p)
        for label, target in native_events:
            if target not in seen and img.is_valid_va(target):
                seen.add(target)
                procs.append(Procedure(obj, label, "native", target, None, True))
    return procs
