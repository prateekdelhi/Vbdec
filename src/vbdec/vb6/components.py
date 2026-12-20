"""What an ActiveX project (OCX / ActiveX DLL / ActiveX EXE) says about its own objects.

Such a project embeds a type library (resource ``TYPELIB``): the default
interface ``_Knob`` of each public class or UserControl names its members by
DISPID, and the events interface ``__Knob`` names its events in declaration
order. A Standard EXE has no type library, so there these names are unknown.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..typelib import TypeInfo, TypeLib, TypeLibError, parse_typelib

_CACHE: dict[int, TypeLib | None] = {}


def project_typelib(project) -> TypeLib | None:
    key = id(project)
    if key not in _CACHE:
        lib = None
        try:
            from ..resources import list_resources

            raw = next((r.raw for r in list_resources(project.image) if r.type == "TYPELIB"), None)
            if raw:
                lib = parse_typelib(raw)
        except (TypeLibError, ValueError, IndexError, KeyError):
            lib = None
        _CACHE[key] = lib
    return _CACHE[key]


def _info(project, name: str) -> TypeInfo | None:
    lib = project_typelib(project)
    return lib.by_name().get(name.lower()) if lib is not None else None


def event_names(project, obj_name: str) -> list[str]:
    """Declared events of a class or UserControl, in declaration order (by DISPID)."""
    cache = getattr(project, "_vbdec_events", None)
    if cache is None:
        cache = {}
        try:
            project._vbdec_events = cache
        except AttributeError:
            pass
    if obj_name not in cache:
        cache[obj_name] = _event_names(project, obj_name)
    return list(cache[obj_name])


def _event_names(project, obj_name: str) -> list[str]:
    ti = _info(project, f"__{obj_name}")
    if ti is None:
        obj = next((o for o in project.objects if o.name == obj_name), None)
        return own_event_names(project, obj) if obj is not None else []
    return [m.name for m in sorted(ti.members, key=lambda m: m.memid)]


def dispid_member(project, obj_name: str, dispid: int) -> str | None:
    """Name of the member with ``dispid`` in the object's default interface."""
    ti = _info(project, f"_{obj_name}")
    if ti is None:
        return None
    return next((m.name for m in ti.members if m.memid == dispid), None)


def event_params(project, obj_name: str, event: str) -> list[str] | None:
    """Parameter names of a declared event, or None when unknown."""
    ti = _info(project, f"__{obj_name}")
    if ti is None:
        return None
    m = next((m for m in ti.members if m.name.lower() == event.lower()), None)
    return list(m.params) if m is not None else None


VB_TYPES = {2: "Integer", 3: "Long", 4: "Single", 5: "Double", 6: "Currency", 7: "Date", 8: "String",
            9: "Object", 11: "Boolean", 12: "Variant", 13: "Unknown", 17: "Byte"}
_SLOT_BYTES = {5: 8, 6: 8, 7: 8, 12: 16}


def event_signature(project, obj_name: str, event: str) -> list[tuple[str, int | None]] | None:
    """(name, VARTYPE) of each parameter of a declared event; the type is None for ByRef ones."""
    ti = _info(project, f"__{obj_name}")
    if ti is None:
        return None
    m = next((m for m in ti.members if m.name.lower() == event.lower()), None)
    if m is None:
        return None
    types = list(m.param_types) + [None] * (len(m.params) - len(m.param_types))
    return list(zip(m.params, types))


def param_decl(name: str, vt: int | None) -> str:
    if vt is None or vt not in VB_TYPES:
        return name
    return f"ByVal {name} As {VB_TYPES[vt]}"


def slot_bytes(vt: int | None) -> int:
    """Bytes a parameter takes on the stack: ByVal Double / Currency / Date 8, Variant 16."""
    return _SLOT_BYTES.get(vt, 4) if vt is not None else 4


def event_declarations(project, obj_name: str) -> list[str]:
    """``Public Event Turned(ByVal Position, ByVal Delta)`` lines for an object's events."""
    ti = _info(project, f"__{obj_name}")
    if ti is None:
        obj = next((o for o in project.objects if o.name == obj_name), None)
        if obj is None:
            return []
        out = []
        for i, n in enumerate(own_event_names(project, obj)):
            rec = own_event_record(project, obj, i + 1)
            out.append(f"Public Event {n}(" + ", ".join(p.decl() for p in (rec.params if rec else [])) + ")")
        return out
    out = []
    for m in sorted(ti.members, key=lambda m: m.memid):
        types = list(m.param_types) + [None] * (len(m.params) - len(m.param_types))
        decl = [param_decl(p, t) if t is not None else f"ByVal {p}" for p, t in zip(m.params, types)]
        out.append(f"Public Event {m.name}(" + ", ".join(decl) + ")")
    return out


def hosted_class(obj, control_name: str, project) -> str | None:
    """The project's own UserControl that ``control_name`` on ``obj``'s designer is an instance of."""
    if obj.form is None:
        return None
    own = {o.name.lower(): o.name for o in project.objects}
    for c in obj.form.root.walk():
        if c.name == control_name and c.prog_id:
            return own.get(c.prog_id.rsplit(".", 1)[-1].lower())
    return None


_INVOKE = {"Property Get": "get", "Property Let": "let", "Property Set": "set"}


def member_signature(project, obj_name: str, name: str, kind: str):
    """(parameter declarations by position, result type) of a public member, from the type
    library of an ActiveX project; None when the project has none."""
    ti = _info(project, f"_{obj_name}")
    if ti is None:
        return None
    inv = _INVOKE.get(kind, "method")
    m = next((m for m in ti.members if m.name.lower() == name.lower() and m.invoke == inv), None)
    if m is None:
        return None
    n = len(m.params)
    types = list(m.param_types) + [None] * (n - len(m.param_types))
    refs = list(m.param_refs) + [None] * (n - len(m.param_refs))
    params = []
    for pname, vt, ref in zip(m.params, types, refs):
        if vt in VB_TYPES:
            params.append(("ByVal", pname, VB_TYPES[vt]))
        elif ref in VB_TYPES:
            params.append(("", pname, VB_TYPES[ref]))
        else:
            params.append(("", pname, None))
    return params, VB_TYPES.get(m.ret_type) if m.ret_type is not None else None


# ---- the object's own descriptor tables (also in Standard EXEs) -------------------------------
# The private object descriptor (ObjectInfo +0x0C) points at +0x18 to an array of 0x24-byte
# records, one per public procedure: u16 vtable offset (| flags) at +2, DISPID at +0x0C and,
# at +0x10, an array of pointers to the parameter names. At +0x24 an array of records of the
# same shape describes the object's events (DISPID = event number).

_CODES = {3: "Boolean", 5: "Byte", 6: "Integer", 8: "Long", 0xA: "Single", 0xB: "Double", 0xC: "Date",
          0xD: "Currency", 0xF: "Variant", 0x10: "String", 0x1B: "Object"}


@dataclass
class ParamInfo:
    name: str
    type: str | None = None  # VB type name; None when unknown (a class, a UDT, ...)
    byref: bool = True
    array: bool = False
    optional: bool = False

    def decl(self) -> str:
        parts = []
        if self.optional:
            parts.append("Optional")
        if self.type is not None and not self.byref and not self.array:
            parts.append("ByVal")
        parts.append(self.name + ("()" if self.array else ""))
        if self.type:
            parts.append(f"As {self.type}")
        return " ".join(parts)


@dataclass
class ProcRecord:
    vtable: int
    dispid: int
    params: list[ParamInfo]
    returns: str | None = None
    invoke: int = 0  # 1 Property Get, 2 Property Let, 3 Property Set (low bits of the record)
    index: int = -1  # the slot: the procedure's method index


def _type_codes(img, rec: int, n: int) -> list[tuple[str | None, int]]:
    """Type codes after the record (+0x21): low 5 bits the type, 0x20 ByRef / result,
    0x40 array, 0x80 Optional. A class or UDT type carries more bytes: decoding stops there."""
    out = []
    raw = img.read(rec + 0x21, n)
    for c in raw:
        t = _CODES.get(c & 0x1F)
        if t is None:
            break
        out.append((t, c))
    return out


def _records(img, base: int, at: int, count: int, events: bool) -> list[ProcRecord]:
    """``count`` slots of the table; empty slots are skipped."""
    out = []
    table = img.u32(base + at)
    if not table or not img.is_valid_va(table):
        return out
    for i in range(min(count, 1024)):
        rec = img.u32(table + 4 * i)
        if not rec:
            continue
        if not img.is_valid_va(rec):
            break
        head = img.u32(rec)
        vt = (head >> 16) & 0xFFFC
        dispid = img.u32(rec + 0x0C)
        if events and not 0 < dispid < 0x1000:
            break
        if not events and (dispid >> 16) & 0xF7FF != 0x6003:
            continue
        has_ret = (head >> 8) & 0xFF == 1
        n = max(((head & 0xFF) >> 2) - (1 if has_ret else 0), 0)
        names = []
        arr = img.u32(rec + 0x10)
        if arr and img.is_valid_va(arr):
            for k in range(min(n, 64)):
                p = img.u32(arr + 4 * k)
                if not p or not img.is_valid_va(p):
                    break
                nm = img.cstr(p, 256)
                if not nm or not (nm[0].isalpha() or nm[0] == "_") or not all(c.isalnum() or c == "_" for c in nm):
                    break
                names.append(nm)
        codes = _type_codes(img, rec, n + (1 if has_ret else 0))
        params = []
        for k in range(n):
            nm = names[k] if k < len(names) and len(names) == n else f"p{k + 1}"
            if k < len(codes):
                t, c = codes[k]
                params.append(ParamInfo(nm, t, bool(c & 0x20), bool(c & 0x40), bool(c & 0x80)))
            else:
                params.append(ParamInfo(nm))
        ret = None
        if has_ret and len(codes) == n + 1:
            t, c = codes[n]
            ret = t + ("()" if c & 0x40 else "")
        out.append(ProcRecord(vt, dispid, params, ret, head & 3, i))
    return out


def descriptor_tables(project, obj) -> tuple[list, list]:
    """(procedure records, event records) of an object: (vtable offset, DISPID, param names)."""
    cache = getattr(project, "_vbdec_desc", None)
    if cache is None:
        cache = {}
        project._vbdec_desc = cache
    key = id(obj)
    if key in cache:
        return cache[key]
    img = project.image
    funcs, events = [], []
    try:
        base = obj.info.lp_private_object if obj.info else 0
        if base and base != 0xFFFFFFFF and img.is_valid_va(base):
            funcs = _records(img, base, 0x18, len(obj.methods) + 4, False)
            n_events = img.u32(base + 0x10) >> 16
            events = _records(img, base, 0x24, n_events, True)
    except Exception:
        funcs, events = [], []
    cache[key] = (funcs, events)
    return cache[key]


def procedure_param_names(project, proc, method_vtable: int | None) -> list[str] | None:
    """Real parameter names of a public procedure, by its vtable offset."""
    if method_vtable is None:
        return None
    rec = procedure_record(project, proc, method_vtable)
    if rec is None or any(p.name == f"p{k + 1}" for k, p in enumerate(rec.params)):
        return None
    return [p.name for p in rec.params]


def procedure_record(project, proc, method_vtable: int | None = None) -> ProcRecord | None:
    """The record of a procedure, by its method index (the table's slot)."""
    funcs, _ = descriptor_tables(project, proc.obj)
    if proc.method_index is not None:
        rec = next((r for r in funcs if r.index == proc.method_index), None)
        if rec is not None:
            return rec
    if method_vtable is None:
        return None
    return next((r for r in funcs if r.vtable == method_vtable), None)


def implemented_interface(project, proc):
    """``Measure_Area`` in a class that implements Measure: (Measure object, its Area record)."""
    if "_" not in proc.name:
        return None
    iface, member = proc.name.split("_", 1)
    obj = next((o for o in project.objects if o.name == iface and o is not proc.obj), None)
    if obj is None:
        return None
    funcs, _ = descriptor_tables(project, obj)
    for m in obj.methods:
        if m.name == member:
            rec = next((r for r in funcs if r.index == m.index), None)
            if rec is not None:
                return obj, rec
    return None


def own_event_params(project, obj_name: str, index: int) -> list[str] | None:
    """Parameter names of event number ``index`` (from 1) of one of the project's objects."""
    obj = next((o for o in project.objects if o.name == obj_name), None)
    if obj is None:
        return None
    rec = own_event_record(project, obj, index)
    return [p.name for p in rec.params] if rec is not None else None


def own_event_record(project, obj, index: int) -> ProcRecord | None:
    _, events = descriptor_tables(project, obj)
    return next((r for r in events if r.dispid == index), None)


def dispid_vtables(project, obj_name: str, dispid: int) -> list[int]:
    """vtable offsets of the public procedures of one of the project's objects with ``dispid``."""
    obj = next((o for o in project.objects if o.name == obj_name), None)
    if obj is None:
        return []
    funcs, _ = descriptor_tables(project, obj)
    return [r.vtable for r in funcs if r.dispid == dispid]


def own_event_names(project, obj) -> list[str]:
    """Names of an object's events when there is no type library (a Standard EXE).

    The compiler writes the event names right after the object's last procedure name, one
    4-byte aligned string each, in declaration order; the private descriptor gives their
    count (+0x12)."""
    cache = getattr(project, "_vbdec_events", None)
    if cache is None:
        cache = {}
        project._vbdec_events = cache
    if id(obj) in cache:
        return cache[id(obj)]
    img, out = project.image, []
    try:
        base = obj.info.lp_private_object if obj.info else 0
        desc = obj.descriptor
        if base and base != 0xFFFFFFFF and img.is_valid_va(base) and desc.lp_method_names:
            count = img.u32(base + 0x10) >> 16
            ptrs = [img.u32(desc.lp_method_names + 4 * j) for j in range(min(desc.method_count, 4096))]
            ptrs = [p for p in ptrs if p and img.is_valid_va(p)]
            if 0 < count < 256 and ptrs:
                at = max(ptrs)
                for _ in range(count + 1):
                    name = img.cstr(at, 256)
                    if not name:
                        break
                    if at != max(ptrs):
                        if not (name[0].isalpha() and name.replace("_", "a").isalnum()):
                            out = []
                            break
                        out.append(name)
                    at = (at + len(name) + 1 + 3) & ~3
                if len(out) != count:
                    out = []
    except Exception:
        out = []
    cache[id(obj)] = out
    return out


def withevents_source(project, obj, handler: str):
    """``m_Source_Ticked`` (a WithEvents variable's handler): the project's object that
    declares that event, when only one does, and the event's number."""
    var_ev = handler.rsplit("_", 1)
    if len(var_ev) != 2:
        return None
    ev = var_ev[1]
    found = []
    for o in project.objects:
        if o is obj:
            continue
        names = event_names(project, o.name)
        if ev in names:
            found.append((o, names.index(ev) + 1))
    return found[0] if len(found) == 1 else None


def event_record_for(project, proc) -> ProcRecord | None:
    """The record of the event a handler answers: an event of one of the project's own
    UserControls placed on the designer, or of the class a WithEvents variable holds."""
    if "_" not in proc.name:
        return None
    import re

    from .events import EXTENDER_SLOTS

    ctl, ev = proc.name.rsplit("_", 1)
    host = hosted_class(proc.obj, ctl, project)
    obj = next((o for o in project.objects if o.name == host), None) if host else None
    if obj is None:
        src = withevents_source(project, proc.obj, proc.name)
        return own_event_record(project, src[0], src[1]) if src else None
    names = own_event_names(project, obj) or event_names(project, obj.name)
    m = re.fullmatch(r"Event(\d+)", ev)
    index = int(m.group(1)) - EXTENDER_SLOTS + 1 if m else (names.index(ev) + 1 if ev in names else None)
    return own_event_record(project, obj, index) if index else None


def signature_record(project, proc, method_vtable: int | None = None,
                     by_index: bool = True) -> tuple[ProcRecord, bool] | None:
    """(record, private) describing a procedure: an Implements procedure, a public procedure
    of the object, or an event handler of a project object's event."""
    impl = implemented_interface(project, proc)
    if impl:
        return impl[1], True
    if proc.is_event:
        rec = event_record_for(project, proc)
        return (rec, True) if rec else None
    if proc.name.startswith("Proc_"):
        return None
    if by_index:
        rec = procedure_record(project, proc, method_vtable)
    else:
        funcs, _ = descriptor_tables(project, proc.obj)
        rec = next((r for r in funcs if r.vtable == method_vtable), None) if method_vtable is not None else None
    return (rec, False) if rec else None


def stack_slots(p: ParamInfo) -> int:
    """4-byte stack slots a parameter takes in native code (ByVal Double 2, ByVal Variant 4)."""
    if p.byref or p.array or p.type is None:
        return 1
    return {"Double": 2, "Currency": 2, "Date": 2, "Variant": 4}.get(p.type, 1)


_CONTROL_GUIDS: dict[int, tuple[str, str]] | None = None


def _control_guids() -> dict[str, str]:
    global _CONTROL_GUIDS
    if _CONTROL_GUIDS is None:
        import csv
        import os

        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "vb6_control_guids.csv")
        table = {}
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.reader(ln for ln in fh if not ln.startswith("#")):
                if len(row) == 2 and row[0] != "guid":
                    table[row[0].upper()] = row[1]
        _CONTROL_GUIDS = table
    return _CONTROL_GUIDS


def class_of_guid(project, va: int) -> str | None:
    """The class a GUID at ``va`` names (``TypeOf c Is CommandButton``): a built-in control
    (its interfaces and coclass are numbered together, so the neighbours of a known GUID count),
    or one of the project's own objects."""
    import uuid

    try:
        raw = project.image.read(va, 16)
    except Exception:
        return None
    g = uuid.UUID(bytes_le=raw)
    text = str(g).upper()
    table = _control_guids()
    if text in table:
        return table[text]
    d1 = int(text[:8], 16)
    for k in range(4):
        cand = f"{(d1 & ~3) + k:08X}{text[8:]}"
        if cand in table:
            return table[cand]
    from .objcalls import _guid

    for o in project.objects:
        opt = o.optional
        if opt is not None and opt.lp_object_guid and _guid(project.image, opt.lp_object_guid) == text:
            return o.name
    return None
