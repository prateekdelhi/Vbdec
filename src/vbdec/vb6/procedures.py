"""Enumerate the procedures of a VB project and locate their code."""
from __future__ import annotations

import struct
from dataclasses import dataclass

from ..pe import PEError, PEImage
from .components import event_names as event_names_of
from .events import event_name, hosted_event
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
    is_main: bool = False  # the project's startup Sub Main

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


CTL_WITHEVENTS = 46  # ControlInfo type of a WithEvents variable
CTL_IMPLEMENTS = 122  # ... and of an implemented interface


def _withevents_events(project: VBProject, obj, ctl) -> list[str] | None:
    """Event names of the class a WithEvents variable holds: the one project object with
    as many events as the variable's sink has slots."""
    from .components import event_names as names_of

    found = []
    for o in project.objects:
        if o is obj:
            continue
        names = names_of(project, o.name)
        if names and len(names) == ctl.info.event_count:
            found.append(names)
    return found[0] if len(found) == 1 else None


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
        prog_ids: dict[str, str] = {}
        if obj.form:
            prog_ids = {c.name: c.prog_id or "" for c in obj.form.root.walk()}
        own_objects = {o.name.lower() for o in project.objects}
        for c in obj.controls:
            if c.name == "Form":
                ctype = obj.form.root.ctype if obj.form else CTYPE_FORM
            elif c.name in ("Class", "UserControl", "PropertyPage", "UserDocument", "MDIForm"):
                ctype = c.name
            else:
                ctype = ctypes.get(c.name)
            hosted = None  # one of the project's own UserControls placed here
            pid = prog_ids.get(c.name, "")
            if pid and pid.rsplit(".", 1)[-1].lower() in own_objects:
                hosted = event_names_of(project, pid.rsplit(".", 1)[-1])
            iface_methods = None  # Implements: the interface's procedures, after 4 IUnknown-like slots
            source_events = None  # WithEvents variable: the events of the class it holds
            if hosted is None and c.control_type == CTL_IMPLEMENTS:
                iface = next((o for o in project.objects if o.name == c.name and o is not obj), None)
                if iface is not None:
                    iface_methods = [m.name for m in iface.methods]
            elif hosted is None and c.control_type == CTL_WITHEVENTS:
                source_events = _withevents_events(project, obj, c)
            for h in c.handlers:
                if hosted is not None:
                    ev = hosted_event(hosted, h.index)
                elif iface_methods is not None:
                    k = h.index - 4
                    ev = iface_methods[k] if 0 <= k < len(iface_methods) else None
                elif source_events is not None:
                    ev = source_events[h.index] if h.index < len(source_events) else None
                else:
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
        links = method_links(img, obj) if native else []
        link_of = {t: i for i, t in enumerate(links) if t}
        for label, target in native_events:
            if target not in seen and img.is_valid_va(target):
                seen.add(target)
                procs.append(Procedure(obj, label, "native", target, link_of.get(target), True))
        # Every procedure of a native object has a link thunk, private ones included.
        # The first entries are the get/let accessors of public variables (no code of ours).
        skip = accessor_links(links, obj)
        # The links list public procedures first (the ones with names), then private ones,
        # each group in source order.
        # An Implements procedure (Measure_Area) has a name but sits with the private ones.
        own = {o.name for o in project.objects if o is not obj}
        public = [m for m in obj.methods if m.name and m.name.split("_", 1)[0] not in own]
        ordered = public + [m for m in obj.methods if m not in public]
        for i, target in enumerate(links):
            if i < skip or not target or target in seen or not img.is_valid_va(target):
                continue
            m = ordered[i - skip] if i - skip < len(ordered) else None
            name = (m.name if m and m.name else None) or f"Proc_{obj.index}_{i}"
            seen.add(target)
            procs.append(Procedure(obj, name, "native", target, i, False))
        if links:
            for p in procs:
                if p.obj is obj and p.method_index is None and p.address in link_of:
                    p.method_index = link_of[p.address]
    _name_sub_main(project, procs)
    return procs


def _name_sub_main(project: VBProject, procs: list[Procedure]) -> None:
    """The project's startup ``Sub Main`` (the VB header points at it)."""
    va = getattr(project.header, "lp_sub_main", 0)
    if not va:
        return
    img = project.image
    try:
        code = img.read(va, 5)
    except PEError:
        return
    target = struct.unpack_from("<I", code, 1)[0] if code[0] == 0xBA else follow_native_stub(img, va)
    for p in procs:
        if p.address == target and p.name.startswith("Proc_"):
            p.name = "Main"
            p.is_main = True


def accessor_links(links: list[int], obj: VBObject) -> int:
    """How many links at the start are a public variable's get/let accessors. The slots of
    WithEvents variables at the end have no link (0) and are not counted."""
    n = len(links)
    while n and not links[n - 1]:
        n -= 1
    return max(n - len(obj.methods), 0)


def method_links(img: PEImage, obj: VBObject) -> list[int]:
    """Targets of a native object's method link thunks (``jmp rel32``), by link index.

    The link index is also the procedure's vtable slot: for a form the slot of
    link ``i`` is at offset 0x6F8 + 4*i (after the _Form members and 256
    control accessors)."""
    opt = obj.optional
    if opt is None or not opt.lp_events or not 0 < opt.event_count < 0x4000:
        return []
    out = []
    for i in range(opt.event_count):
        try:
            th = img.u32(opt.lp_events + 4 * i)
            if not th or not img.is_valid_va(th):
                out.append(0)
                continue
            code = img.read(th, 13)
        except PEError:
            out.append(0)
            continue
        if code[0] == 0xE9:
            out.append((th + 5 + struct.unpack_from("<i", code, 1)[0]) & 0xFFFFFFFF)
        else:
            out.append(follow_native_stub(img, th) if code[:4] == NATIVE_STUB else 0)
    return out
