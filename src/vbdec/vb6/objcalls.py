"""Name the COM calls in native VB code.

Native VB6 code reaches every object through its vtable::

    mov esi, [ebp+8]          ; Me
    mov eax, [esi]
    call [eax+0x31C]          ; Me's accessor for control #9   -> chkAutomatic
    push eax / push &tmp / call __vbaObjSet
    mov ecx, [edi]
    call [ecx+0xE0]           ; CheckBox member at 0xE0        -> chkAutomatic.Value (get)

This module follows registers and frame slots through a procedure (merging
what is known where branches meet), knows the layout of a form's vtable
(``_Form`` members, one accessor per control slot, then the get/let pairs of
public variables, then the procedures in source order) and uses member tables
(built in, or read from a type library) to name each call. When the object's
type is unknown, the interface IID that the compiler passes to
``__vbaHresultCheckObj`` after the call names it.
"""
from __future__ import annotations

import re
import struct
import uuid
from dataclasses import dataclass, field

from ..pe import PEError
from .members import DESIGNER_VTABLE_SIZE, FORM_VTABLE_SIZE, MemberTables
from .procedures import Procedure, accessor_links, method_links
from .project import VBObject, VBProject

CONTROL_SLOTS = 256  # accessor slots reserved after the _Form members
CLASS_BASE = 0x1C  # IUnknown + IDispatch

_REG = r"(e[a-d]x|e[sd]i|ebp|esp)"
_NUM = r"(0x[0-9a-f]+|\d+)"
_MOV_RR = re.compile(rf"^{_REG}, {_REG}$")
_MOV_RM = re.compile(rf"^{_REG}, dword ptr \[{_REG}\]$")
_MOV_R_SLOT = re.compile(rf"^{_REG}, dword ptr \[ebp ([+-]) {_NUM}\]$")
_MOV_SLOT_R = re.compile(rf"^dword ptr \[ebp ([+-]) {_NUM}\], {_REG}$")
_MOV_R_GLOBAL = re.compile(rf"^{_REG}, dword ptr \[{_NUM}\]$")
_LEA_SLOT = re.compile(rf"^{_REG}, \[ebp ([+-]) {_NUM}\]$")
_SLOT = re.compile(rf"^dword ptr \[ebp ([+-]) {_NUM}\]$")
_CALL_VT = re.compile(rf"^dword ptr \[{_REG}( \+ {_NUM})?\]$")
_CALL_IAT = re.compile(rf"^dword ptr \[{_NUM}\]$")
_IMM = re.compile(r"^(0x[0-9a-f]+|-?\d+)$")
_CLOBBER = {"xor", "sub", "add", "or", "and", "inc", "dec", "neg", "not", "pop", "imul", "shl", "shr", "sar",
            "movsx", "movzx", "sete", "setne", "sbb", "adc", "cdq", "xchg"}
_SUFFIX = {"let": " = {}", "set": " = {} (Set)"}


def _int(s: str) -> int:
    return int(s, 0)


def _signed(sign: str, num: str) -> int:
    return _int(num) * (1 if sign == "+" else -1)


# A control array: its accessor returns the array object, whose Item(Index) (vtable
# +0x40) gives the control. ITEM is the member name of that call: rendered Text1(i).
ARRAY_PREFIX = "ControlArray:"
ARRAY_ITEM = 0x40
ITEM = ""
UNKNOWN = "?"  # target of a call on an object the resolver could not follow


@dataclass(frozen=True)
class ObjRef:
    """What a register or frame slot holds."""

    kind: str  # me, obj, vt, ctlref, addr, imm, import
    name: str = ""  # display name: "Me", "chkAutomatic", "Clipboard"
    iface: str = ""  # interface for member lookup: "CheckBox", "Form", "Global"
    value: int = 0  # imm value / slot offset
    inner: ObjRef | None = None  # for vt: the object
    owner: str = ""  # the program's own object (form/class) whose vtable layout applies


@dataclass
class CallInfo:
    address: int
    text: str  # e.g. "chkAutomatic.Value", "tmrNoteClear.Enabled = True"
    target: str = ""  # object name
    member: str = ""
    invoke: str = ""  # get / let / set / method
    procedure: Procedure | None = None  # a call to one of the program's own procedures
    nargs: int | None = None  # values the call pushes besides the object, when the interface says
    retval: bool = False  # the last of them receives the result (x = rs.GetRows(...))

    @property
    def shown(self) -> bool:
        """Worth a note in the Assembly view (control accessors are not)."""
        return self.invoke != "control"


@dataclass
class ObjectLayout:
    obj: VBObject
    kind: str  # Form / Class / ...
    controls: dict[int, tuple[str, str]] = field(default_factory=dict)  # vtable offset -> (name, type)
    methods: dict[int, Procedure] = field(default_factory=dict)  # vtable offset -> procedure
    variables: dict[int, tuple[str, str]] = field(default_factory=dict)  # vtable offset -> (name, get/let)
    var_classes: dict[str, str] = field(default_factory=dict)  # WithEvents variable -> the class it holds
    method_base: int = 0
    base_iface: str = "Form"
    controls_end: int = 0x6F8  # control accessors are below this offset
    arrays: set[str] = field(default_factory=set)  # control arrays (lower-case names)


@dataclass
class _State:
    regs: dict[str, ObjRef] = field(default_factory=dict)
    slots: dict[int, ObjRef] = field(default_factory=dict)
    stack: list = field(default_factory=list)

    def copy(self) -> _State:
        return _State(dict(self.regs), dict(self.slots), list(self.stack))

    @staticmethod
    def meet(states: list[_State]) -> _State:
        """Keep only what every incoming path agrees on."""
        if not states:
            return _State()
        first, rest = states[0], states[1:]
        regs = {k: v for k, v in first.regs.items() if all(s.regs.get(k) == v for s in rest)}
        slots = {k: v for k, v in first.slots.items() if all(s.slots.get(k) == v for s in rest)}
        return _State(regs, slots, [])


def _guid(img, va: int) -> str | None:
    try:
        return str(uuid.UUID(bytes_le=img.read(va, 16))).upper()
    except (PEError, ValueError):
        return None


def _iid_minus_one(guid: str) -> str:
    """A VB control's events IID is its interface IID + 1 (first field)."""
    d1 = int(guid[:8], 16)
    return f"{(d1 - 1) & 0xFFFFFFFF:08X}{guid[8:]}"


def describe(target: str, member: str, invoke: str, value: str | None = None) -> str:
    text = f"{target}.{member}" if target else member
    if invoke in _SUFFIX:
        text += _SUFFIX[invoke].format(value if value is not None else "…")
    return text


class ObjectCallResolver:
    def __init__(self, project: VBProject, procs: list[Procedure], tables: MemberTables | None = None):
        self.project = project
        self.img = project.image
        self.tables = tables or MemberTables.builtin()
        self.imports = self._imports()
        self.iid_types: dict[str, str] = dict(self.tables.iids)
        self.by_info = {obj.info.address: obj for obj in project.objects if obj.info}
        self.by_address: dict[int, Procedure] = {pr.address: pr for pr in procs}
        self.layouts: dict[int, ObjectLayout] = {}
        for obj in project.objects:
            self.layouts[id(obj)] = self._layout(obj, procs)
        self.by_name = {lay.obj.name.lower(): lay for lay in self.layouts.values()}
        self.iid_objects: dict[str, str] = self._default_iids()
        self.gvars: dict[int, ObjRef] = self._scan_new2()
        from ..disasm import Disassembler

        self._strings = Disassembler(self.img)

    # ---- set-up ------------------------------------------------------------------------
    def _imports(self) -> dict[int, str]:
        from ..native.runtime import import_name

        out = {}
        for entry in getattr(self.img.pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            dll = entry.dll.decode("latin-1") if entry.dll else ""
            for imp in entry.imports:
                name = import_name(dll, imp.name.decode("latin-1") if imp.name else None, imp.ordinal)
                if name:
                    out[imp.address] = name
        return out

    def _default_iids(self) -> dict[str, str]:
        """The default interface IID of each class / form (OptionalObjectInfo +0x1C) -> object name."""
        out: dict[str, str] = {}
        for obj in self.project.objects:
            opt = obj.optional
            if opt is None or not opt.lp_object_guid2:
                continue
            try:
                ptr = self.img.u32(opt.lp_object_guid2)
            except PEError:
                continue
            guid = _guid(self.img, ptr) if ptr else None
            if guid:
                out.setdefault(guid, obj.name)
        return out

    def _layout(self, obj: VBObject, procs: list[Procedure]) -> ObjectLayout:
        kind = obj.kind if obj.kind in DESIGNER_VTABLE_SIZE else "Form" if obj.form is not None else obj.kind
        lay = ObjectLayout(obj, kind, base_iface=kind if kind in DESIGNER_VTABLE_SIZE else "")
        size = DESIGNER_VTABLE_SIZE.get(kind, FORM_VTABLE_SIZE)
        lay.controls_end = size + 4 * CONTROL_SLOTS
        types = {}
        if obj.form is not None:
            for c in obj.form.root.walk():
                types[c.name.lower()] = c.type_name.split(".")[-1]
        if obj.form is not None:
            lay.arrays = {c.name.lower() for c in obj.form.root.walk() if c.array_index is not None}
        used: set[int] = set()
        for c in obj.controls:
            ctype = types.get(c.name.lower(), "")
            if c.info.index != 0xFFFF:
                lay.controls[size + 4 * c.info.index] = (c.name, ctype)
                used.add(c.info.index)
            guid = _guid(self.img, c.info.lp_guid) if c.info.lp_guid else None
            if guid and ctype:
                self.iid_types.setdefault(_iid_minus_one(guid), ctype)
        if obj.form is not None and used:
            # windowless controls (Line, Shape) have no ControlInfo: they take the free
            # accessor slots, in the order the form lists them
            known = {c.name.lower() for c in obj.controls}
            missing = [c for c in list(obj.form.root.walk())[1:] if c.name.lower() not in known
                       and c.array_index is None]
            free = [i for i in range(1, max(used) + len(missing) + 1) if i not in used]
            for c, i in zip(missing, free):
                lay.controls[size + 4 * i] = (c.name, c.type_name.split(".")[-1])
        links = method_links(self.img, obj) if self.project.is_native else []
        skip = accessor_links(links, obj)
        lay.method_base = self._method_base(obj, kind, skip)
        names = {v.dispid: v.name for v in obj.public_vars}
        for i in range(skip):  # public variables: a get/let pair each
            lay.variables[lay.method_base + 4 * i] = (names.get(i // 2, f"Var{i // 2 + 1}"),
                                                      "get" if i % 2 == 0 else "let")
        mine = [pr for pr in procs if pr.obj is obj and pr.method_index is not None]
        if not self.project.is_native:
            # P-Code: the public procedures come first in the vtable, then the others
            # (private ones, interface implementations, events), each group in method order.
            from .components import descriptor_tables

            own = {o.name for o in self.project.objects}
            public = [pr for pr in mine if not pr.name.startswith("Proc_") and not pr.is_event
                      and pr.name.split("_", 1)[0] not in own]  # not an Implements procedure
            rest = [pr for pr in mine if pr not in public]
            public.sort(key=lambda p: p.method_index)
            records = {r.index: r for r in descriptor_tables(self.project, obj)[0]}
            first = next((records[p.method_index].vtable for p in public if p.method_index in records), None)
            if first is not None and kind not in DESIGNER_VTABLE_SIZE and kind != "Form":
                lay.method_base = first - 4 * next(i for i, p in enumerate(public) if p.method_index in records)
            for slot, pr in enumerate(public + sorted(rest, key=lambda p: p.method_index)):
                lay.methods[lay.method_base + 4 * slot] = pr
            # the records give the exact slot of each procedure they describe
            for pr in mine:
                rec = records.get(pr.method_index)
                if rec is not None and rec.vtable:
                    for k in [k for k, v in lay.methods.items() if v is pr]:
                        del lay.methods[k]
                    lay.methods[rec.vtable] = pr
            self._withevents_slots(obj, lay, mine)
            return lay
        for pr in mine:
            lay.methods[lay.method_base + 4 * pr.method_index] = pr
        self._withevents_slots(obj, lay, mine)
        return lay

    def _withevents_slots(self, obj: VBObject, lay: ObjectLayout, mine: list[Procedure]) -> None:
        """A ``WithEvents`` variable is read and set through three slots (get / let / set)
        after the procedures; its name is the prefix of its handlers (``m_Source_Ticked``)."""
        from .components import withevents_source

        controls = {"Class", "Form", "UserControl", "MDIForm", "PropertyPage", "UserDocument"}
        if obj.form is not None:
            controls |= {c.name for c in obj.form.root.walk()}
        order: list[str] = []
        for pr in sorted(mine, key=lambda p: p.method_index):
            if "_" not in pr.name or pr.name.startswith("Proc_"):
                continue
            var = pr.name.rsplit("_", 1)[0]
            if var in controls or var in order:
                continue
            src = withevents_source(self.project, obj, pr.name)
            if src:
                order.append(var)
                lay.var_classes[var] = src[0].name
        if not order or not lay.methods:
            return
        end = max(lay.methods) + 4
        for k, var in enumerate(order):
            for j, invoke in enumerate(("get", "let", "set")):
                lay.variables.setdefault(end + 12 * k + 4 * j, (var, invoke))

    def _method_base(self, obj: VBObject, kind: str, skip: int) -> int:
        """vtable offset of method link #0.

        Forms: after the _Form members and 256 control accessors (0x6F8). Otherwise
        derived from a public function descriptor (its vtable offset is stored)."""
        if kind in DESIGNER_VTABLE_SIZE:
            return DESIGNER_VTABLE_SIZE[kind] + 4 * CONTROL_SLOTS
        po = obj.info.lp_private_object if obj.info else 0
        if po:
            try:
                head = self.img.read(po, 0x40)
                count = struct.unpack_from("<H", head, 0x10)[0]
                arr = struct.unpack_from("<I", head, 0x18)[0]
                for i in range(min(count, 4096) if arr else 0):
                    desc = self.img.u32(arr + 4 * i)
                    if desc:
                        vt = struct.unpack_from("<H", self.img.read(desc, 4), 2)[0] & ~1
                        return vt - 4 * (skip + i)
            except PEError:
                pass
        return CLASS_BASE

    def _scan_new2(self) -> dict[int, ObjRef]:
        """``push gvar / push descriptor / call [__vbaNew2]`` anywhere in the code:
        the global variable holds that form's default instance (or the Global object)."""
        iat = next((a for a, n in self.imports.items() if n == "__vbaNew2"), None)
        out: dict[int, ObjRef] = {}
        if iat is None:
            return out
        needle = b"\xff\x15" + struct.pack("<I", iat)
        for sec in self.img.pe.sections:
            if not sec.Characteristics & 0x20000000:  # executable
                continue
            data = sec.get_data()
            pos = data.find(needle)
            while pos >= 0:
                if pos >= 10 and data[pos - 10] == 0x68 and data[pos - 5] == 0x68:
                    gvar = struct.unpack_from("<I", data, pos - 9)[0]
                    desc = struct.unpack_from("<I", data, pos - 4)[0]
                    out.setdefault(gvar, self._new2_ref(desc, gvar))
                pos = data.find(needle, pos + 1)
        return out

    def _new2_ref(self, desc: int, gvar: int | None = None) -> ObjRef:
        other = self.by_info.get(desc)
        if other is not None:
            iface = other.kind if other.kind in DESIGNER_VTABLE_SIZE else "Form" if other.form is not None else ""
            return ObjRef("obj", other.name, iface, owner=other.name)
        # another component's class (``Public cn As New ADODB.Connection``): the
        # descriptor points at its CLSID (+4) and default interface IID (+8)
        try:
            iid = _guid(self.img, self.img.u32(desc + 8))
        except PEError:
            iid = None
        iface = (self.iid_types.get(iid or "") or self.tables.iids.get(iid or "")) if iid else None
        if iface and iface != "Global" and gvar is not None:
            return ObjRef("obj", f"g_{gvar:X}", iface)
        return ObjRef("obj", "Global", "Global")

    # ---- analysis ------------------------------------------------------------------------
    def resolve(self, proc: Procedure, lines) -> dict[int, CallInfo]:
        """Annotations for the call instructions of ``proc`` (address -> CallInfo)."""
        lay = self.layouts.get(id(proc.obj))
        me = ObjRef("me", "Me", lay.base_iface if lay else "", owner=proc.obj.name)
        out: dict[int, CallInfo] = {}
        incoming: dict[int, list[_State]] = {}
        hresult_calls: set[int] = set()
        st = _State()
        falls_through = True

        def val(op: str) -> ObjRef | None:
            if op in st.regs:
                return st.regs[op]
            if _IMM.match(op):
                return ObjRef("imm", value=_int(op) & 0xFFFFFFFF)
            m = _SLOT.match(op)
            if m:
                off = _signed(*m.groups())
                return me if off == 8 else st.slots.get(off)
            return None

        for ln in lines:
            joins = incoming.pop(ln.address, [])
            if joins or not falls_through:
                st = _State.meet(([st] if falls_through else []) + joins)
            falls_through = True
            mn, ops = ln.mnemonic, ln.operands
            dst = ops.split(",")[0].strip()
            if mn.startswith("j") or mn.startswith("ret"):
                if re.match(r"^0x[0-9a-f]+$", ops) and _int(ops) > ln.address:
                    incoming.setdefault(_int(ops), []).append(st.copy())
                falls_through = mn not in ("jmp", "ret", "retn")
            elif mn == "mov":
                self._mov(ops, st, me)
            elif mn == "lea":
                m = _LEA_SLOT.match(ops)
                if m:
                    st.regs[m.group(1)] = ObjRef("addr", value=_signed(m.group(2), m.group(3)))
                else:
                    st.regs.pop(dst, None)
            elif mn == "and" and ops.endswith("0xfffffffe"):
                pass  # Me = Me And Not 1
            elif mn == "push":
                st.stack.append(val(ops))
            elif mn == "call":
                info = self._call(ln, ops, st, lay, hresult_calls)
                if info is not None:
                    out[ln.address] = info
                st.stack.clear()
                for r in ("ecx", "edx"):
                    st.regs.pop(r, None)
            elif mn in _CLOBBER:
                st.regs.pop(dst, None)
                if mn == "pop" and st.stack:
                    st.stack.pop()
        self._apply_hresult_checks(lines, out, hresult_calls)
        return out

    def _mov(self, ops: str, st: _State, me: ObjRef) -> None:
        def put(reg: str, ref: ObjRef | None) -> None:
            if ref is None:
                st.regs.pop(reg, None)
            else:
                st.regs[reg] = ref

        m = _MOV_R_SLOT.match(ops)
        if m:
            off = _signed(m.group(2), m.group(3))
            put(m.group(1), me if off == 8 else st.slots.get(off))
            return
        m = _MOV_SLOT_R.match(ops)
        if m:
            off = _signed(m.group(1), m.group(2))
            if m.group(3) in st.regs:
                st.slots[off] = st.regs[m.group(3)]
            else:
                st.slots.pop(off, None)
            return
        m = _MOV_RR.match(ops)
        if m:
            put(m.group(1), st.regs.get(m.group(2)))
            return
        m = _MOV_RM.match(ops)
        if m:
            src = st.regs.get(m.group(2))
            put(m.group(1), ObjRef("vt", inner=src) if src is not None and src.kind in ("me", "obj") else None)
            return
        m = _MOV_R_GLOBAL.match(ops)
        if m:
            addr = _int(m.group(2))
            if addr in self.imports:
                put(m.group(1), ObjRef("import", self.imports[addr]))
            else:
                put(m.group(1), self.gvars.get(addr))
            return
        dst = ops.split(",")[0].strip()
        m = _SLOT.match(dst)
        if m:
            st.slots.pop(_signed(*m.groups()), None)
        else:
            st.regs.pop(dst, None)

    def _call(self, ln, ops: str, st: _State, lay, hresult_calls: set[int]) -> CallInfo | None:
        regs, stack = st.regs, st.stack
        # runtime import: call [iat] or call reg (reg = mov reg, [iat])
        name = None
        m = _CALL_IAT.match(ops)
        if m:
            name = self.imports.get(_int(m.group(1)))
        elif ops in regs and regs[ops].kind == "import":
            name = regs[ops].name
        if name:
            regs.pop("eax", None)
            if name == "__vbaHresultCheckObj":
                hresult_calls.add(ln.address)
            elif name == "rtcErrObj":
                regs["eax"] = ObjRef("obj", "Err", "ErrObject")
            elif name in ("__vbaObjSet", "__vbaObjSetAddref") and len(stack) >= 2:
                obj, dest = stack[-2], stack[-1]
                if obj is not None and obj.kind == "ctlref":
                    obj = ObjRef("obj", obj.name, obj.iface, owner=obj.owner)
                if obj is not None and obj.kind in ("obj", "me"):
                    regs["eax"] = obj
                    if dest is not None and dest.kind == "addr":
                        st.slots[dest.value] = obj
            elif name == "__vbaNew2" and len(stack) >= 2:
                gvar, desc = stack[-2], stack[-1]
                if gvar is not None and gvar.kind == "imm" and desc is not None and desc.kind == "imm":
                    self.gvars.setdefault(gvar.value, self._new2_ref(desc.value, gvar.value))
            if not m:  # call reg: the disassembler cannot see which function this is
                return CallInfo(ln.address, name, "", name, "runtime")
            return None
        vt = regs.get(ops.split("[")[-1].split(" ")[0].rstrip("]")) if "[" in ops else None
        regs.pop("eax", None)
        # a direct call to one of our own procedures
        if _IMM.match(ops):
            pr = self.by_address.get(_int(ops) & 0xFFFFFFFF)
            if pr is not None:
                return CallInfo(ln.address, pr.qualified_name, pr.obj.name, pr.name, "method", pr)
            return None
        m = _CALL_VT.match(ops)
        if not m:
            return None
        off = _int(m.group(3) or "0")
        if vt is None or vt.kind != "vt" or vt.inner is None:
            if off > 0x18 and m.group(3):
                # an object we cannot follow (a parameter, an array element): a later
                # __vbaHresultCheckObj may still name the member from its interface IID
                return CallInfo(ln.address, f"{UNKNOWN}.[vtable+0x{off:X}]", UNKNOWN, "", "")
            return None
        target = vt.inner
        if target.owner and (lay is None or target.owner != lay.obj.name):
            lay = self.by_name.get(target.owner.lower())
        args = stack[:-1]  # stack[-1] is the object itself
        if target.owner and lay is not None:
            if off in lay.controls:
                cname, ctype = lay.controls[off]
                if cname.lower() in lay.arrays:
                    ctype = ARRAY_PREFIX + ctype  # the accessor gives the array; Item gives a control
                if target.kind != "me":
                    cname = f"{target.name}.{cname}"
                regs["eax"] = ObjRef("ctlref", cname, ctype)
                # the accessor itself is not shown (its use is); the decompiler needs it
                return CallInfo(ln.address, cname, cname, "", "control")
            if off in lay.methods:
                pr = lay.methods[off]
                return CallInfo(ln.address, f"{target.name}.{pr.name}", target.name, pr.name, "method", pr)
            if off in lay.variables:
                vname, invoke = lay.variables[off]
                value = self._value(args, invoke, vname)
                cls = lay.var_classes.get(vname)
                if cls and invoke == "get" and args and args[-1] is not None and args[-1].kind == "addr":
                    other = self.by_name.get(cls.lower())
                    st.slots[args[-1].value] = ObjRef("obj", vname, other.base_iface if other else "", owner=cls)
                return CallInfo(ln.address, describe(target.name, vname, invoke, value), target.name, vname, invoke)
        if off in (0x4, 0x8):
            return None  # AddRef / Release: reference counting, not program logic
        iface = target.iface
        if iface.startswith(ARRAY_PREFIX):
            if off != ARRAY_ITEM:
                return CallInfo(ln.address, f"{target.name}.[ControlArray+0x{off:X}]", target.name, "", "")
            # Item(Index, out control): stack = out, index, array
            index = args[-1] if args else None
            shown = str(index.value) if index is not None and index.kind == "imm" else "?"
            ref = ObjRef("obj", f"{target.name}({shown})", iface[len(ARRAY_PREFIX):])
            out = args[-2] if len(args) >= 2 else None
            if out is not None and out.kind == "addr":
                st.slots[out.value] = ref
            st.regs["eax"] = ref
            return CallInfo(ln.address, f"{target.name}({shown})", target.name, ITEM, "get")
        member = self.tables.member(iface, off) if iface else None
        if member is not None:
            return self._member_call(ln.address, target, iface, off, member, args, st)
        return CallInfo(ln.address, f"{target.name}.[{iface or 'vtable'}+0x{off:X}]", target.name, "", "")

    def _value(self, args: list, invoke: str, member: str) -> str | None:
        """The pushed value of a property assignment, when it is a constant."""
        if invoke not in ("let", "set") or not args:
            return None
        v = args[-1]
        if v is None or v.kind != "imm":
            return None
        n = v.value - (1 << 32) if v.value & 0x80000000 else v.value
        if self.img.is_valid_va(v.value):
            text = self._strings.string_at(v.value)
            if text is not None:
                return '"' + text.replace('"', '""') + '"'
        if member in self.tables.booleans and n in (0, -1):
            return "True" if n else "False"
        return str(n) if abs(n) < 0x10000 else f"&H{v.value:X}"

    def _member_call(self, address, target, iface, off, member, args, st) -> CallInfo:
        mname, invoke = member
        shown = "" if target.name == "Global" else target.name
        ci = CallInfo(address, describe(shown, mname, invoke, self._value(args, invoke, mname)),
                      target.name, mname, invoke)
        counted = self.tables.arg_count(iface, off)
        if counted:
            ci.nargs, ci.retval = counted
        ret = self.tables.returns(iface, off)
        if ret:
            ref = ObjRef("obj", f"{shown}.{mname}" if shown else mname, ret)
            st.regs["eax"] = ref
            out_param = args[-1] if args else None  # get: push &result / push obj / call
            if out_param is not None and out_param.kind == "addr":
                st.slots[out_param.value] = ref
        return ci

    def _apply_hresult_checks(self, lines, out: dict[int, CallInfo], hresult_calls: set[int]) -> None:
        """``push off / push &IID / push obj / push hr / call __vbaHresultCheckObj``:
        the IID names the interface of the call just made."""
        recent: list[int] = []
        for i, ln in enumerate(lines):
            if ln.mnemonic == "call" and _CALL_VT.match(ln.operands):
                recent.append(ln.address)
            if ln.address not in hresult_calls:
                continue
            pushes = [p for p in lines[max(0, i - 6):i] if p.mnemonic == "push"]
            if len(pushes) < 4:
                continue
            off_s, iid_s = pushes[-4].operands, pushes[-3].operands
            if not (_IMM.match(off_s) and _IMM.match(iid_s)):
                continue
            off, iid = _int(off_s), _guid(self.img, _int(iid_s))
            iface = self.iid_types.get(iid or "") or self.tables.iids.get(iid or "")
            if not iface:
                continue
            for addr in reversed(recent[-6:]):
                ci = out.get(addr)
                if ci is None or ci.member or ci.procedure is not None:
                    continue
                if ci.text.endswith(f"+0x{off:X}]"):
                    member = self.tables.member(iface, off)
                    if member:
                        mname, invoke = member
                        shown = "" if ci.target == "Global" else ci.target
                        ci.member, ci.invoke = mname, invoke
                        ci.text = describe(shown, mname, invoke)
                        counted = self.tables.arg_count(iface, off)
                        if counted:
                            ci.nargs, ci.retval = counted
                    else:
                        ci.text = f"{ci.target}.[{iface}+0x{off:X}]"
                    break
