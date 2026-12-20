"""Decompile P-Code procedures to Visual Basic.

P-Code is a stack machine: each instruction pops its operands from the
evaluation stack (or the x87 stack for Single/Double values) and pushes its
result. Running a basic block with VB expressions on the stack instead of
values rebuilds the statements. The opcode table (``data/pcode_opcodes.csv``)
says what every instruction pops, pushes, loads and stores; this module adds
what each one means in VB terms.

The compiler keeps intermediate values in frame temporaries (an object
returned by a property, a Variant built for a call, a string being
concatenated). Writes to a temporary are not shown: its value is used inline
where the temporary is read. Every other frame slot is a local variable or a
parameter.

Control flow is rebuilt with the native decompiler's structurer
(``If``/``Else``, ``Do`` loops) plus ``For``/``For Each`` loops, which P-Code
marks with their own instructions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..native import constants
from ..native.decompile import EVENT_PARAMS, _else_ifs, _locals
from ..native.expr import ATOM, Bin, Call, Const, Expr, Member, Name, Un, negate, strip
from ..native.lifter import _PURE_RTC, INDEXED, RTC_NAMES
from ..native.runtime import lookup as runtime_lookup
from ..native.structure import EXIT, Structurer
from ..vb6.members_data import BOOLEAN_PROPS
from ..vb6.objcalls import ObjectCallResolver
from ..vb6.procedures import Procedure
from .disasm import PCodeDisassembler, PCodeError, PInsn, frame_label

ME = Name("Me")

_BINOPS = {
    "Add": "+", "Sub": "-", "Mul": "*", "Div": "/", "IDv": "\\", "Mod": "Mod", "Pwr": "^", "Concat": "&",
    "And": "And", "Or": "Or", "Xor": "Xor", "Eqv": "Eqv", "Imp": "Imp",
    "Eq": "=", "Ne": "<>", "Lt": "<", "Gt": ">", "Le": "<=", "Ge": ">=", "Like": "Like", "ObjIs": "Is",
}
_BIN_RE = re.compile(r"^(Add|Sub|Mul|Div|IDv|Mod|Pwr|Concat|And|Or|Xor|Eqv|Imp|Eq|Ne|Lt|Gt|Le|Ge|Like)"
                     r"(Text)?(Cy|I2|I4|R4|R8|UI1|Var|Str|Bool|CyI2|CyR8|R8I2|R8R8|VarBool|StrBool)*$")
_FN_CONV = {"FnCBoolVar": "CBool", "FnCByteVar": "CByte", "FnCCurVar": "CCur", "FnCDateVar": "CDate",
            "FnCDblCy": "CDbl", "FnCDblR8": "CDbl", "FnCDblVar": "CDbl", "FnCIntVar": "CInt",
            "FnCLngVar": "CLng", "FnCSngCy": "CSng", "FnCSngI2": "CSng", "FnCSngI4": "CSng",
            "FnCSngStr": "CSng", "FnCSngVar": "CSng", "FnCStrVar": "CStr", "CSng": "CSng"}
_UNARY_FN = {"FnAbs": "Abs", "FnFix": "Fix", "FnInt": "Int", "FnSgn": "Sgn"}
# Where a procedure's result is kept, by its return instruction.
_RET_SLOTS = {"ExitProc": -0x88, "ExitProcI2": -0x86, "ExitProcR4": -0x88, "ExitProcR8": -0x8C,
              "ExitProcCy": -0x8C, "ExitProcStr": -0x88, "ExitProcUI1": -0x86}
_NO_ARGS = {"Erl", "Now", "Date", "Time", "Timer", "Command", "Command$", "CurDir", "FreeFile", "Date$", "Time$"}
_RUNTIME_NAMES = {"GetErl": "Erl", "ErrObj": "Err"}


@dataclass(eq=False)
class AdOf(Expr):
    """The address of a variable: shown as the variable (a ByRef argument)."""
    target: Expr
    slot: int | None = None

    @property
    def prec(self):
        return self.target.prec

    def children(self):
        return [self.target]

    def render(self) -> str:
        return self.target.render()


@dataclass
class _Block:
    start: int
    insns: list[PInsn]
    stmts: list[str] = field(default_factory=list)
    succs: list[int] = field(default_factory=list)
    cond: object = None
    exit: bool = False
    state: _State | None = None


@dataclass
class _State:
    stack: list = field(default_factory=list)  # (Expr, slots)
    fpu: list = field(default_factory=list)
    pr: Expr | None = None
    temps: dict = field(default_factory=dict)  # frame offset -> Expr held in a temporary

    def copy(self) -> _State:
        return _State(list(self.stack), list(self.fpu), self.pr, dict(self.temps))


def return_info(insns: list[PInsn]) -> tuple[int | None, int | None]:
    """(frame slot of the result, argument holding the result pointer) from the return instructions."""
    for ins in insns:
        m, a = ins.mnemonic, ins.args
        if m in _RET_SLOTS:
            return _RET_SLOTS[m], None
        try:
            if m == "ExitProcCbHresult":
                return _top(a[1]), a[0]
            if m == "ExitProcFrameCbHresult":
                return a[0] & ~1, a[1]
            if m == "ExitProcCb":
                return _top(a[0]), 0xC
            if m == "ExitProcFrameCb":
                return a[0] & ~1, 0xC
            if m == "ExitProcCbStack":
                return _top(a[0]), None
            if m == "ExitProcFrameCbStack":
                return a[0], None
        except IndexError:
            continue
    return None, None


def _top(nbytes: int) -> int:
    """The interpreter's own slots end at ebp-0x84; a result of ``nbytes`` sits just below."""
    return (-0x84 - nbytes) & ~1


class PCodeDecompiler:
    def __init__(self, project, procs: list[Procedure], tables=None, resolver: ObjectCallResolver | None = None):
        self.project = project
        self.procs = procs
        self.dis = PCodeDisassembler(project, procs)
        self.calls = resolver or ObjectCallResolver(project, procs, tables)
        self.tables = self.calls.tables
        self.by_dsc = {p.address: p for p in procs}
        self.arrays = self._control_arrays()
        self._params: dict[int, list[tuple[int, str]]] = {}
        self._insns: dict[int, list[PInsn]] = {}
        self._used: set[tuple[int, str]] | None = None  # (id(object), name) of procs whose result is used

    def _used_as_function(self, proc: Procedure) -> bool:
        """A procedure whose result a caller uses (``x = Proc_3()``) is a Function, even when its
        own code never sets the result or also reads it."""
        if self._used is None:
            self._used = set()  # while probing, the procedures' own code decides
            found = set()
            names = {}
            for p in self.procs:
                names.setdefault(id(p.obj), set()).add(p.name)
            for p in self.procs:
                if p.kind != "pcode":
                    continue
                try:
                    text = self.decompile(p)
                except Exception:
                    continue
                for line in text.splitlines()[1:]:
                    t = line.strip()
                    for m in re.finditer(r"(?<![\w.])(\w+)\(", t):
                        name = m.group(1)
                        if name in names.get(id(p.obj), ()) and m.start() > 0 \
                                and not t[:m.start()].endswith("Call "):
                            found.add((id(p.obj), name))
            self._used = found
        return (id(proc.obj), proc.name) in self._used

    def _control_arrays(self) -> set[str]:
        out = set()
        for obj in self.project.objects:
            if obj.form is not None:
                for c in obj.form.root.walk():
                    if c.array_index is not None:
                        out.add(f"{obj.name}.{c.name}".lower())
        return out

    def insns(self, proc: Procedure) -> list[PInsn]:
        if proc.address not in self._insns:
            self._insns[proc.address] = self.dis.procedure(proc)
        return self._insns[proc.address]

    # ---- signature -------------------------------------------------------------------------
    def params(self, proc: Procedure) -> list[tuple[int, str]]:
        """(frame offset, name) of each parameter."""
        if proc.address in self._params:
            return self._params[proc.address]
        end = 8 + max(proc.arg_size, 4)
        used: set[int] = set()
        try:
            for ins in self.insns(proc):
                for fmt, val in zip(ins.op.operands, ins.args):
                    if fmt == "%a" and isinstance(val, int) and 0xC <= val < end:
                        used.add(val)
        except PCodeError:
            pass
        try:
            hidden = return_info(self.insns(proc))[1]
        except PCodeError:
            hidden = None
        offs, off = [], 0xC
        while off < end:
            if off != hidden:
                offs.append(off)
            nxt = min((u for u in used if u > off), default=end)
            off = nxt if off in used else off + 4
        names: list[str] = []
        from ..vb6.components import implemented_interface

        impl = implemented_interface(self.project, proc)
        if impl and len(impl[1].params) == len(offs) and not any(
                p.name == f"p{k + 1}" for k, p in enumerate(impl[1].params)):
            names = [p.name for p in impl[1].params]
        elif proc.is_event and not impl:
            ev = proc.name.rsplit("_", 1)[-1]
            names = [p.split(" ")[0] for p in EVENT_PARAMS.get(ev, [])]
            from ..vb6.components import slot_bytes

            sig = self.hosted_signature(proc)
            is_array = f"{proc.obj.name}.{proc.name.rsplit('_', 1)[0]}".lower() in self.arrays
            if sig is not None:
                names = [n for n, _ in sig]
                # the declared types say where each argument sits
                offs, off = [], 0xC
                if is_array:
                    offs.append(off)
                    off += 4
                for _, vt in sig:
                    offs.append(off)
                    off += slot_bytes(vt)
            if is_array:
                names = ["Index"] + names
            if len(names) != len(offs):
                names = []
        if proc.is_event and not names:
            names = self._own_event_param_names(proc, offs)
        if not names and not proc.is_event:
            from ..vb6.components import procedure_param_names

            real = procedure_param_names(self.project, proc, self.vtable_of(proc))
            if real and len(real) == len(offs):
                names = real
        if not names:
            names = [f"p{i + 1}" for i in range(len(offs))]
        self._params[proc.address] = list(zip(offs, names))
        return self._params[proc.address]

    def vtable_of(self, proc: Procedure) -> int | None:
        lay = self.calls.layouts.get(id(proc.obj))
        if lay is None:
            return None
        return next((vt for vt, pr in lay.methods.items() if pr is proc), None)

    def _own_event_record(self, proc: Procedure):
        from ..vb6.components import hosted_class, own_event_record
        from ..vb6.events import EXTENDER_SLOTS

        ctl, ev = proc.name.rsplit("_", 1)
        host = hosted_class(proc.obj, ctl, self.project)
        obj = next((o for o in self.project.objects if o.name == host), None) if host else None
        if obj is None:
            from ..vb6.components import withevents_source

            src = withevents_source(self.project, proc.obj, proc.name)
            return own_event_record(self.project, src[0], src[1]) if src else None
        from ..vb6.components import own_event_names

        names = own_event_names(self.project, obj)
        m = re.fullmatch(r"Event(\d+)", ev)
        index = int(m.group(1)) - EXTENDER_SLOTS + 1 if m else (names.index(ev) + 1 if ev in names else None)
        return own_event_record(self.project, obj, index) if index else None

    def _own_event_param_names(self, proc: Procedure, offs: list[int]) -> list[str]:
        """``Gauge1_Event9``: event 1 of the project's own UserControl Gauge, whose records
        keep the parameter names even in a Standard EXE."""
        from ..vb6.components import hosted_class, own_event_params
        from ..vb6.events import EXTENDER_SLOTS

        ctl = proc.name.rsplit("_", 1)[0]
        rec = self._own_event_record(proc)
        if rec is None:
            return []
        names = [p.name for p in rec.params]
        if f"{proc.obj.name}.{ctl}".lower() in self.arrays:
            names = ["Index"] + names
        return names if len(names) == len(offs) else []

    def hosted_signature(self, proc: Procedure):
        """The declared parameters of an event of one of the project's own UserControls."""
        if not proc.is_event:
            return None
        from ..vb6.components import event_signature, hosted_class

        ctl, ev = proc.name.rsplit("_", 1)
        host = hosted_class(proc.obj, ctl, self.project)
        return event_signature(self.project, host, ev) if host else None

    def is_function(self, proc: Procedure, insns: list[PInsn]) -> bool:
        if proc.is_main:
            return False
        rets = {i.mnemonic for i in insns if i.op.category == "return"}
        if rets & {"ExitProcI2", "ExitProcR4", "ExitProcR8", "ExitProcCy", "ExitProcStr", "ExitProcUI1",
                   "ExitProcCbHresult", "ExitProcFrameCbHresult", "ExitProcCb", "ExitProcFrameCb",
                   "ExitProcCbStack", "ExitProcFrameCbStack"}:
            return True
        if "ExitProc" in rets:
            # the result slot is written, and never read as a local variable would be
            written = read = False
            for i in insns:
                for f, v in zip(i.op.operands, i.args):
                    if f == "%a" and v == -0x88:
                        mv = i.op.movement
                        if mv.startswith("ld") or mv.startswith("ad") or i.mnemonic == "ILdRf":
                            read = True
                        elif i.op.category.startswith("store") or mv.startswith("st") or mv.startswith("x:"):
                            written = True
            return written and not read
        return False

    def kind(self, proc: Procedure) -> str:
        """Sub, Function, Property Get / Let."""
        try:
            insns = self.insns(proc)
        except PCodeError:
            return "Sub"
        fn = self.is_function(proc, insns) or (not proc.is_main and not proc.is_event
                                                and self._used_as_function(proc))
        twins = [p for p in self.procs if p.obj is proc.obj and p.name == proc.name and p is not proc]
        from ..vb6.components import implemented_interface, procedure_record

        impl = implemented_interface(self.project, proc)
        if impl or (not proc.is_event and not proc.name.startswith("Proc_")):
            rec = impl[1] if impl else procedure_record(self.project, proc, self.vtable_of(proc))
            if rec is not None and rec.invoke:
                return {1: "Property Get", 2: "Property Let", 3: "Property Set"}.get(rec.invoke, "Property Get")
            if rec is not None and not twins:
                return "Function" if rec.returns or fn else "Sub"
        if twins:
            return "Property Get" if fn else "Property Let"
        return "Function" if fn else "Sub"

    def header(self, proc: Procedure, kind: str) -> str:
        scope = "Private" if proc.is_event or proc.name.startswith("Proc_") else "Public"
        params = [n for _, n in self.params(proc)]
        from ..vb6.components import implemented_interface as _impl

        if proc.is_event and not _impl(self.project, proc):
            from ..vb6.components import param_decl

            sig = self.hosted_signature(proc)
            own = self._own_event_record(proc) if sig is None else None
            if sig is not None:
                typed = [param_decl(n, vt) for n, vt in sig]
            elif own is not None:
                typed = [p.decl() for p in own.params]
            else:
                typed = EVENT_PARAMS.get(proc.name.rsplit("_", 1)[-1], [])
            if f"{proc.obj.name}.{proc.name.rsplit('_', 1)[0]}".lower() in self.arrays:
                typed = ["Index As Integer"] + typed
            if len(typed) == len(params):
                params = typed
        ret = ""
        from ..vb6.components import implemented_interface

        impl = implemented_interface(self.project, proc)
        if impl:
            scope = "Private"
        if impl or (not proc.is_event and scope == "Public"):
            from dataclasses import replace

            from ..vb6.components import member_signature, procedure_record

            rec = impl[1] if impl else procedure_record(self.project, proc, self.vtable_of(proc))
            sig = member_signature(self.project, proc.obj.name, proc.name, kind)
            if rec is not None and len(rec.params) == len(params):
                params = [replace(p, name=own).decl() for p, own in zip(rec.params, params)]
                if rec.returns and kind in ("Function", "Property Get"):
                    ret = f" As {rec.returns}"
            elif sig is not None:
                decl, rtype = sig
                if len(decl) == len(params):
                    params = [" ".join(x for x in (by, pname or own, f"As {t}" if t else "") if x)
                              for (by, pname, t), own in zip(decl, params)]
                if rtype and kind in ("Function", "Property Get"):
                    ret = f" As {rtype}"
        if not proc.is_event and all(" " not in p for p in params):
            params = self.typed_params(proc, params)
        if not ret and kind in ("Function", "Property Get"):
            t = self.result_type(proc)
            if t:
                ret = f" As {t}"
        return f"{scope} {kind} {proc.name}({', '.join(params)}){ret}"

    _LOAD_TYPES = {"FLdI2": "Integer", "FLdFPR4": "Single", "FLdFPR8": "Double", "FLdR8": "Currency",
                   "FLdUI1": "Byte", "FDupVar": "Variant"}

    def typed_params(self, proc: Procedure, params: list[str]) -> list[str]:
        """``ByVal n As Integer`` where the code reads the argument's value straight from the frame
        with a typed load (a 4-byte argument is read the same way for every type: left untyped)."""
        try:
            insns = self.insns(proc)
        except PCodeError:
            return params
        out = []
        for (off, _), name in zip(self.params(proc), params):
            kinds = {i.mnemonic for i in insns if any(f == "%a" and v == off for f, v in zip(i.op.operands, i.args))}
            types = {self._LOAD_TYPES.get(k) for k in kinds}
            t = types.pop() if len(types) == 1 else None
            out.append(f"ByVal {name} As {t}" if t else name)
        return out

    _STORE_TYPES = {"FStFPR8": "Double", "FStFPR4": "Single", "FStR8": "Currency", "FStUI1": "Byte",
                    "FStI2": "Integer", "FStR4": "Long", "FStVar": "Variant", "FStAd": "Object",
                    "FStAdFunc": "Object", "FStAdFuncNoPop": "Object"}

    def result_type(self, proc: Procedure) -> str | None:
        """A Function's type, from how its code stores the result."""
        try:
            insns = self.insns(proc)
        except PCodeError:
            return None
        slot, _ = return_info(insns)
        if slot is None:
            return None
        found = set()
        for k, i in enumerate(insns):
            if not any(f == "%a" and v == slot for f, v in zip(i.op.operands, i.args)):
                continue
            m = i.mnemonic
            if m.startswith("FStStr") or m == "FStStrCopy":
                found.add("String")
            elif m in self._STORE_TYPES:
                t = self._STORE_TYPES[m]
                prev = insns[k - 1].mnemonic if k else ""
                if t == "Integer" and re.match(r"^(Eq|Ne|Lt|Gt|Le|Ge|Not|And|Or|Xor|Like)", prev):
                    t = "Boolean"
                found.add(t)
            elif i.op.movement.startswith("ld") or i.op.movement.startswith("ad") or m == "ILdRf":
                continue
        return found.pop() if len(found) == 1 else None

    # ---- decompiling -----------------------------------------------------------------------
    def decompile(self, proc: Procedure) -> str:
        try:
            insns = self.insns(proc)
        except PCodeError as exc:
            kind = "Sub"
            return "\n".join([self.header(proc, kind), f"    ' could not read the P-Code: {exc}",
                              f"End {kind}"]) + "\n"
        kind = self.kind(proc)
        try:
            body = _ProcLifter(self, proc, insns, kind).run()
        except Exception as exc:  # never lose the whole view over one procedure
            body = [f"    ' could not decompile this procedure: {exc}"]
        end = kind.split()[0]
        return "\n".join([self.header(proc, kind)] + _locals(body) + body + [f"End {end}"]) + "\n"


class _ProcLifter:
    def __init__(self, dec: PCodeDecompiler, proc: Procedure, insns: list[PInsn], kind: str):
        self.dec = dec
        self.proc = proc
        self.insns = insns
        self.kind = kind
        self.obj = proc.obj
        self.layout = dec.calls.layouts.get(id(proc.obj))
        self.param_names = dict(dec.params(proc))
        self.exit_word = kind.split()[0]
        self.ret_slot = return_info(insns)[0] if kind in ("Function", "Property Get") else None
        self.temps = self._find_temps()
        self.slot_cls: dict[int, str] = {}  # object variables: the class they hold
        self.fors: dict[int, str] = {}  # loop head node -> "For ..." line
        self.handlers: dict[int, int] = {}
        self.labels: set[int] = set()  # GoSub / Resume targets

    # ---- names --------------------------------------------------------------------------
    def slot_name(self, off: int) -> str:
        if off == 8:
            return "Me"
        if off in self.param_names:
            return self.param_names[off]
        if off == self.ret_slot:
            return self.proc.name
        return frame_label(off)

    def _find_temps(self) -> set[int]:
        """Frame slots the compiler uses for intermediate values."""
        temps: set[int] = set()
        reads: dict[int, int] = {}
        stores: set[int] = set()
        for ins in self.insns:
            op = ins.op
            mv = op.movement
            for fmt, val in zip(op.operands, ins.args):
                if fmt == "%F":
                    temps.update(val)
            if not ins.args or op.operands[:1] != ("%a",):
                continue
            off = ins.args[0]
            m = ins.mnemonic
            if m.startswith("FFree1") or m.startswith("LitVar") or m.startswith("PopTmpLdAd") \
                    or m in ("FStStrNoPop", "FStVarNoPop", "FStAdFuncNoPop", "FStAdNoPop", "FLdZeroAd") \
                    or (op.category in ("arith", "compare", "unary", "convert") and off < 0) \
                    or m.endswith("LdVar") and op.category == "call":
                temps.add(off)
            if mv.startswith("ld:f(") or mv.startswith("ldfp:f(") or mv.startswith("ad:f("):
                reads[off] = reads.get(off, 0) + 1
            if op.category == "store_frame":
                stores.add(off)
        # a Declare's result: stored, GetLastError, loaded again
        for i in range(len(self.insns) - 2):
            a, g, c = self.insns[i:i + 3]
            if g.mnemonic == "GetLastError" and a.op.category == "store_frame" and a.args and c.args \
                    and c.args[0] == a.args[0] and c.op.operands[:1] == ("%a",):
                temps.add(a.args[0])
        self.reads = reads
        self.stores = stores
        temps.discard(8)
        return {t for t in temps if t < 0 and t != self.ret_slot}


    def place(self, spec: str, ins: PInsn, st: _State) -> tuple[Expr, int | None]:
        """The variable a movement place names, and its frame slot when it is one."""
        a = [v for f, v in zip(ins.op.operands, ins.args) if f == "%a"]
        twos = [v for f, v in zip(ins.op.operands, ins.args) if f == "%2"]
        m = re.match(r"^(\w+)\(([^)]*)\)$", spec)
        kind, arg = (m.group(1), m.group(2)) if m else (spec, "")
        if kind == "f":
            off = a[1] if arg == "%a#2" and len(a) > 1 else (a[0] if arg.startswith("%a") and a else
                                                              _int(arg))
            return self.var(off), off
        if kind == "fi":
            off = a[0] if a else 0
            return self.var(off), off
        if kind == "m":
            off, fld = (a[0] if a else 0), (twos[0] if twos else 0)
            base = self.load_slot(st, off)
            return self.field(base, fld), None
        if kind == "pr":
            return self.field(st.pr if st.pr is not None else Name("?"), twos[0] if twos else 0), None
        if kind == "g":
            ent = ins.pool.get(ins.op.operands.index("%c")) if "%c" in ins.op.operands else None
            return Name(f"g_{ent.va:X}" if ent and ent.va else "g_?"), None
        if kind in ("w", "wi"):
            return Name(f"g_{twos[0] if twos else 0:X}"), None
        if kind == "s":
            return Name("?"), None
        return Name("?"), None

    def field(self, base: Expr, off: int) -> Expr:
        b = strip(base)
        if isinstance(b, Name) and b.text == "Me":
            if off == 0x10 and self.obj.kind in ("UserControl", "PropertyPage", "UserDocument"):
                n = Name(self.obj.kind)  # the designer's own object (UserControl.Refresh, ...)
                n.iface = self.obj.kind
                return n
            pub = next((v.name for v in self.obj.public_vars if v.offset == off), None)
            return Name(pub or f"m_{off:X}")
        return Member(b, f"field_{off:X}", effect=False)

    def load_slot(self, st: _State, off: int) -> Expr:
        if off in st.temps:
            return st.temps[off]
        return self.var(off)

    def var(self, off: int) -> Name:
        n = Name(self.slot_name(off))
        if off == 8:
            n.cls = self.obj.name
        elif off in self.slot_cls:
            n.cls = self.slot_cls[off]
        return n

    # ---- stack ----------------------------------------------------------------------------
    @staticmethod
    def push(st: _State, e: Expr, width: int = 1) -> None:
        st.stack.append((e, max(width, 1)))

    @staticmethod
    def pop(st: _State) -> Expr:
        return st.stack.pop()[0] if st.stack else Name("?")

    def pop_slots(self, st: _State, slots: int) -> list[Expr]:
        """Values making up ``slots`` stack slots, top first."""
        out, got = [], 0
        while got < slots and st.stack:
            e, w = st.stack.pop()
            out.append(e)
            got += w
        return out

    @staticmethod
    def fpop(st: _State) -> Expr:
        return st.fpu.pop() if st.fpu else Name("?")

    def pop_operands(self, st: _State, ins: PInsn) -> list[Expr]:
        """The popped values, top first, as the table's ``popped`` column lists them."""
        out = []
        for tok in ins.op.popped.split():
            if tok == "f":
                out.append(self.fpop(st))
            elif tok == "*":
                continue
            else:
                out.append(self.pop(st))
        return out

    # ---- driver ---------------------------------------------------------------------------
    def run(self) -> list[str]:
        blocks = self._blocks()
        order = sorted(blocks, key=lambda k: k if k >= 0 else -k - 0.5)
        entry = order[0]
        blocks[entry].state = _State()
        for start in order:
            b = blocks[start]
            st = (b.state or _State()).copy()
            self._lift_block(b, st)
            for s in b.succs:
                if s in blocks and blocks[s].state is None:
                    blocks[s].state = _State(list(st.stack), list(st.fpu), st.pr, dict(st.temps))
        return self._structure(blocks, entry)

    def _blocks(self) -> dict[int, _Block]:
        starts = {0}
        targets = set()
        for idx, ins in enumerate(self.insns):
            cat = ins.op.category
            nxt = ins.offset + ins.size
            if cat in ("branch", "branch_cond", "return", "raise", "end", "resume", "return_gosub", "gosub") \
                    or ins.mnemonic.startswith("For") or ins.mnemonic.startswith("Next"):
                starts.add(nxt)
            if ins.mnemonic.startswith("For") or ins.mnemonic.startswith("Next"):
                starts.add(ins.offset)
            for t in ins.targets:
                if t < 0xFFFE:
                    targets.add(t)
            if cat == "on_error" and ins.targets and 0 < ins.targets[0] < 0xFFFE:
                self.handlers[ins.targets[0]] = len(self.handlers) + 1
            if cat in ("gosub", "resume") or ins.mnemonic == "OnGosub":
                self.labels.update(t for t in ins.targets if 0 < t < 0xFFFE)
        starts |= targets
        offs = {i.offset for i in self.insns}
        starts = sorted(s for s in starts if s in offs)
        blocks: dict[int, _Block] = {}
        cur: list[PInsn] = []
        for ins in self.insns:
            if ins.offset in starts and cur:
                blocks[cur[0].offset] = _Block(cur[0].offset, cur)
                cur = []
            cur.append(ins)
        if cur:
            blocks[cur[0].offset] = _Block(cur[0].offset, cur)
        keys = sorted(blocks)
        for i, k in enumerate(keys):
            b = blocks[k]
            last = b.insns[-1]
            nxt = keys[i + 1] if i + 1 < len(keys) else None
            cat = last.op.category
            m = last.mnemonic
            if cat == "return" or cat == "end" or cat == "raise":
                b.exit = True
            elif cat == "branch":
                b.succs = [last.targets[0]] if last.targets else []
            elif cat == "branch_cond" and m.startswith("Branch"):
                b.succs = [last.targets[0], nxt] if nxt is not None else [last.targets[0]]
            elif m.startswith("For") and cat == "branch_cond":
                body = nxt
                exit_ = last.targets[0] if last.targets else nxt
                head = -(last.offset + 1)  # the synthetic test node
                b.succs = [head]
                blocks_head = _Block(head, [])
                blocks_head.succs = [exit_, body]
                blocks_head.cond = Const(True)
                blocks[head] = blocks_head
            elif m.startswith("Next") and cat == "branch_cond":
                body = last.targets[0] if last.targets else nxt
                for_ins = next((x for x in self.insns if x.mnemonic.startswith("For") and x.offset + x.size == body),
                               None)
                b.succs = [-(for_ins.offset + 1)] if for_ins is not None else [body, nxt]
                if for_ins is None and nxt is not None:
                    b.cond = Name("True")
            elif m == "OnGosub":
                b.succs = [nxt] if nxt is not None else []
            elif m == "OnGoto":
                b.succs = list(last.targets) + ([nxt] if nxt is not None else [])
            elif cat == "gosub" or cat == "resume" or cat == "return_gosub":
                b.succs = [nxt] if nxt is not None and cat != "return_gosub" else []
                if cat == "return_gosub":
                    b.exit = True
            elif nxt is not None:
                b.succs = [nxt]
            else:
                b.exit = True
        return blocks

    # ---- one block ------------------------------------------------------------------------
    def _lift_block(self, b: _Block, st: _State) -> None:
        for ins in b.insns:
            try:
                self.step(b, st, ins)
            except (IndexError, KeyError, TypeError, ValueError) as exc:
                b.stmts.append(f"' {ins.text(self.slot_name)}  ({exc})")

    def emit(self, b: _Block, text: str) -> None:
        b.stmts.append(text)

    def step(self, b: _Block, st: _State, ins: PInsn) -> None:
        op = ins.op
        m = ins.mnemonic
        cat = op.category
        mv = op.movement
        if cat in ("bos",) or m.startswith("FFree") or m in ("AryUnlock", "DestructOFrame", "DestructAnsiOFrame",
                                                             "DestructRecord", "SetLastError", "GetLastError"):
            return
        handler = getattr(self, "op_" + re.sub(r"\W", "_", m), None)
        if handler is not None:
            handler(b, st, ins)
            return
        if cat == "return":
            return
        if mv and not mv.startswith("x:") and "+" not in mv:
            if self.movement(b, st, ins, mv):
                return
        if mv.startswith("x:"):
            if self.x_movement(b, st, ins, mv):
                return
        bm = _BIN_RE.match(m)
        if (cat in ("arith", "compare") and bm) or m == "ObjIs":
            vals = self.pop_operands(st, ins)
            right, left = (vals + [Name("?"), Name("?")])[:2]
            opname = "Is" if m == "ObjIs" else _BINOPS[bm.group(1)]
            self.push_result(st, ins, Bin(opname, left, right))
            return
        if cat == "unary":
            vals = self.pop_operands(st, ins)
            v = vals[0] if vals else Name("?")
            for pre, fn in _UNARY_FN.items():
                if m.startswith(pre):
                    self.push_result(st, ins, Call(fn, [v], effect=False))
                    return
            if m.startswith("Not"):
                self.push_result(st, ins, negate(v) if isinstance(strip(v), Bin) and strip(v).op in
                                 ("=", "<>", "<", ">", "<=", ">=") else Un("Not", v))
            else:
                self.push_result(st, ins, Un("-", v))
            return
        if cat == "convert":
            vals = self.pop_operands(st, ins)
            v = vals[0] if vals else Name("?")
            if m in _FN_CONV:
                v = Call(_FN_CONV[m], [v], effect=False)
            elif not op.pushes and op.fpu_push == "0" and len(vals) == 2:
                return  # record/string conversions for a Declare call
            self.push_result(st, ins, v)
            return
        if cat == "call":
            self.call(b, st, ins)
            return
        # anything else: keep the stack balanced and show the instruction
        self.pop_operands(st, ins)
        for _ in range(op.pushes and 1):
            self.push(st, Name(f"{m}()"), op.pushes)
        if op.fpu_push == "1":
            st.fpu.append(Name(f"{m}()"))
        self.emit(b, f"' {ins.text(self.slot_name)}")

    def push_result(self, st: _State, ins: PInsn, e: Expr) -> None:
        op = ins.op
        if op.fpu_push == "1":
            st.fpu.append(e)
        else:
            self.push(st, e, op.pushes or 1)

    # ---- loads, stores, literals ----------------------------------------------------------
    def movement(self, b: _Block, st: _State, ins: PInsn, mv: str) -> bool:
        parts = mv.split(":")
        kind = parts[0]
        op = ins.op
        if kind in ("ld", "ldfp", "ad"):
            if parts[1] == "pop":
                v = self.pop(st)
                self.push_result(st, ins, v)
                return True
            if parts[1] in ("a1",) or parts[1].startswith("an(") or parts[1].startswith("ar("):
                target = self.array_place(st, ins, parts[1])
            else:
                target, slot = self.place(parts[1], ins, st)
                if slot is not None:
                    if kind == "ad":
                        held = st.temps.get(slot)
                        self.push(st, AdOf(held if held is not None else target, slot))
                        return True
                    target = self.load_slot(st, slot)
            if kind == "ad":
                self.push(st, AdOf(target))
            else:
                self.push_result(st, ins, target)
            return True
        if kind in ("st", "stfp"):
            if parts[1] in ("a1",) or parts[1].startswith("an("):
                target = self.array_place(st, ins, parts[1])  # the array and index are on top
                value = self.fpop(st) if kind == "stfp" else self.pop(st)
                self.assign(b, st, target, None, value)
                return True
            value = self.fpop(st) if kind == "stfp" else self.pop(st)
            if parts[1] == "pop":
                return False
            target, slot = self.place(parts[1], ins, st)
            self.assign(b, st, target, slot, value)
            return True
        if kind == "lit":
            vals = [v for f, v in zip(op.operands, ins.args) if f in ("%1", "%2", "%4")]
            self.push(st, self.literal(ins, vals, parts[1]), op.pushes)
            return True
        if kind == "litfp":
            vals = [v for f, v in zip(op.operands, ins.args) if f in ("%1", "%2", "%4")]
            st.fpu.append(self.literal(ins, vals, parts[1]))
            return True
        if kind == "const":
            self.push(st, Const(None) if ins.mnemonic == "LitNothing" else Const(0))
            return True
        if kind == "pool":
            ent = ins.pool.get(0)
            self.push(st, Const(ent.text) if ent is not None and ent.kind == "string" else
                      Name(ent.text if ent and ent.text else "?"))
            return True
        if kind == "var":
            # var:<vt>[=<data>]:<place>
            vt_data = parts[1]
            vt, _, data = vt_data.partition("=")
            vals = [v for f, v in zip(op.operands, ins.args) if f in ("%1", "%2", "%4")]
            if data == "lit":
                e = self.literal(ins, vals, {"2": "2s", "3": "4", "4": "4f", "5": "8f", "6": "8cy", "7": "8f",
                                             "17": "1"}.get(vt, "4"))
            elif data == "pool":
                ent = next((p for k, p in ins.pool.items() if isinstance(k, int)), None)
                e = Const(ent.text) if ent is not None and ent.kind == "string" else Name("?")
            elif vt == "11":
                e = Const(data == "-1")
            elif vt == "0":
                e = Name("Empty")
            elif vt == "1":
                e = Name("Null")
            elif vt == "10":
                e = Name("")  # an omitted optional argument
            else:
                e = Const(_int(data))
            slot = ins.args[0] if op.operands[:1] == ("%a",) else None
            if slot is not None:
                st.temps[slot] = e
            self.push(st, e)
            return True
        if kind in ("prn", "pr", "prad"):
            if parts[1].startswith("f(") or parts[1].startswith("fi("):
                target, slot = self.place(parts[1], ins, st)
                st.pr = self.load_slot(st, slot) if slot is not None else target
            elif parts[1] == "a1" or parts[1].startswith("an(") or parts[1].startswith("ar("):
                st.pr = self.array_place(st, ins, parts[1])
            elif parts[1].startswith("vobj(") or parts[1].startswith("vdisp("):
                st.pr = self.pop(st)
            else:
                st.pr, _ = self.place(parts[1], ins, st)
            return True
        if kind == "zero":
            target, slot = self.place(parts[1], ins, st)
            self.assign(b, st, target, slot, Const(0))
            return True
        return False

    def literal(self, ins: PInsn, vals: list[int], width: str) -> Expr:
        import struct

        if not vals:
            return Const(0)
        if width in ("1s", "1"):
            v = vals[0] & 0xFF
            return Const(v - 0x100 if width == "1s" and v >= 0x80 else v)
        if width in ("2s", "2", "2i"):
            v = vals[0] & 0xFFFF
            return Const(v - 0x10000 if v >= 0x8000 else v)
        if width == "4f":
            return Const(_float(struct.unpack("<f", struct.pack("<I", vals[0] & 0xFFFFFFFF))[0]))
        if width in ("8", "8f", "8cy"):
            lo = vals[0] & 0xFFFFFFFF
            hi = vals[1] & 0xFFFFFFFF if len(vals) > 1 else 0
            raw = struct.pack("<II", lo, hi)
            dbl = struct.unpack("<d", raw)[0]
            cy = struct.unpack("<q", raw)[0] / 10000
            if width == "8cy" or ins.mnemonic in ("LitCy", "LitVarCy"):
                # the same 8 bytes push a Currency or a Double by value: take the plainer number
                if ins.mnemonic == "LitCy" and hi and len(repr(dbl)) < len(repr(cy)) and 1e-300 < abs(dbl) < 1e300:
                    return Const(_float(dbl))
                return Const(_float(cy))
            return Const(_float(dbl))
        if width == "4s8":
            v = vals[0] & 0xFFFFFFFF
            return Const(v - (1 << 32) if v & 0x80000000 else v)
        if width == "4":
            if ins.mnemonic == "LitR4FP":
                return Const(_float(struct.unpack("<f", struct.pack("<I", vals[0] & 0xFFFFFFFF))[0]))
            v = vals[0] & 0xFFFFFFFF
            return Const(v - (1 << 32) if v & 0x80000000 else v)
        return Const(vals[0])

    def array_place(self, st: _State, ins: PInsn, spec: str) -> Expr:
        if spec == "a1":
            arr, idx = self.pop(st), self.pop(st)
            return Call(_strip_ad(arr).render(), [idx], effect=False)
        m = re.match(r"an\((%2)\)", spec)
        if m:
            dims = ins.args[ins.op.operands.index("%2")] if "%2" in ins.op.operands else 1
            arr = self.pop(st)
            idx = [self.pop(st) for _ in range(dims)]
            return Call(_strip_ad(arr).render(), idx, effect=False)
        rec = self.pop(st)
        return Member(_strip_ad(rec), "array", effect=False)

    def assign(self, b: _Block, st: _State, target: Expr, slot: int | None, value: Expr,
               is_set: bool = False) -> None:
        cls = getattr(strip(_strip_ad(value)), "cls", None)
        if slot is not None and cls:
            self.slot_cls[slot] = cls
        if slot is not None and slot in self.temps:
            st.temps[slot] = value
            return
        v = strip(value)
        if isinstance(target, Member) and target.name in BOOLEAN_PROPS and isinstance(v, Const) \
                and v.value in (0, -1):
            value = Const(v.value == -1)
        self.emit(b, f"{'Set ' if is_set else ''}{target.render()} = {value.render()}")

    def x_movement(self, b: _Block, st: _State, ins: PInsn, mv: str) -> bool:
        """Moves with side effects: object and Variant assignments, string copies."""
        parts = mv.split(":")
        effect, places = parts[1], parts[2:]
        if effect in ("set_obj", "set_obj_owned", "bstr_move", "bstr_copy", "var_let", "var_copy", "var_move",
                      "set_var9", "set_var9_owned", "set_var13", "set_var13_owned", "var_dup", "varg_let",
                      "set_varg9", "set_varg9_owned", "varg_copy", "set_varg13", "set_varg13_owned"):
            if places[0] == "pop":
                return False
            if places[0] == "a1" or places[0].startswith("an("):
                target = self.array_place(st, ins, places[0])
                self.assign(b, st, target, None, self.pop(st), is_set=effect.startswith("set_"))
                return True
            value = self.pop(st)
            target, slot = self.place(places[0], ins, st)
            self.assign(b, st, target, slot, value, is_set=effect.startswith("set_"))
            return True
        if effect in ("bstr_move_keep", "var_copy_keep", "set_obj_owned_keep", "set_obj_keep"):
            value = st.stack[-1][0] if st.stack else Name("?")
            target, slot = self.place(places[0], ins, st)
            self.assign(b, st, target, slot, value, is_set=effect.startswith("set_"))
            return True
        if effect in ("bstr_copy", "var_dup") and len(places) == 2:
            return False
        if effect in ("set_var_var", "set_var_var_move", "ary_copy", "ary_move", "ary_rec_copy", "ary_rec_move"):
            dst, value = self.pop(st), self.pop(st)
            self.emit(b, f"{'Set ' if effect.startswith('set') else ''}{_strip_ad(dst).render()} = {value.render()}")
            return True
        if effect in ("ad_varg", "ad_unref", "ld_varg", "var_index_ad", "var_index_copy"):
            if places and places[0] == "a1":
                self.push(st, AdOf(self.array_place(st, ins, "a1")))
                return True
            if places and places[0] == "pop":
                obj = self.pop(st)
                n = ins.args[ins.op.operands.index("%2")] if "%2" in ins.op.operands else 0
                idx = [self.pop(st) for _ in range(n)]
                self.push(st, Call(_strip_ad(obj).render(), idx, effect=False))
                return True
            target, slot = self.place(places[0], ins, st)
            self.push(st, AdOf(self.load_slot(st, slot) if slot is not None else target, slot))
            return True
        if effect in ("var_index_let", "var_index_set"):
            obj = self.pop(st)
            n = ins.args[0] if ins.args else 0
            idx = [self.pop(st) for _ in range(n)]
            value = self.pop(st)
            self.emit(b, f"{'Set ' if effect.endswith('set') else ''}"
                         f"{Call(_strip_ad(obj).render(), idx).render()} = {value.render()}")
            return True
        if effect == "zero_source":
            target, slot = self.place(places[0], ins, st)
            self.push(st, AdOf(self.load_slot(st, slot) if slot is not None else target, slot))
            return True
        if effect in ("bstr_from_fixed", "ary_from_var", "udt_from_var"):
            return False
        if effect == "late_get_pr":
            return False
        return False

    # ---- special opcodes -------------------------------------------------------------------
    def op_FLdPrThis(self, b, st, ins):
        st.pr = ME

    def op_PopAdLdVar(self, b, st, ins):
        self.push(st, _strip_ad(self.pop(st)), 4)

    def op_PopAdLd4(self, b, st, ins):
        self.push(st, _strip_ad(self.pop(st)))

    def op_PopAd(self, b, st, ins):
        v = self.pop(st)
        s = strip(_strip_ad(v))
        if s.effect:
            self.emit(b, _statement(s))

    def op_PopFPR4(self, b, st, ins):
        self.push(st, self.fpop(st))

    def op_PopFPR8(self, b, st, ins):
        self.push(st, self.fpop(st), 2)

    def op_FDupStr(self, b, st, ins):
        src, dst = ins.args[0], ins.args[1]
        self.assign(b, st, Name(self.slot_name(dst)), dst, self.load_slot(st, src))

    op_FDupVar = op_FDupStr

    def op_FStStrCopy(self, b, st, ins):
        self.assign(b, st, Name(self.slot_name(ins.args[0])), ins.args[0], self.pop(st))

    def _tmp_ld(self, b, st, ins):
        off = ins.args[0]
        if ins.op.fpu_pops:
            v = self.fpop(st)
        else:
            v = self.pop(st)
        st.temps[off] = v
        self.push(st, AdOf(v, off))

    op_PopTmpLdAd1 = op_PopTmpLdAd2 = op_PopTmpLdAd8 = op_PopTmpLdAdFPR4 = op_PopTmpLdAdFPR8 = _tmp_ld
    op_PopTmpLdAdStr = op_PopTmpLdAdVar = _tmp_ld

    def op_AddRef(self, b, st, ins):
        pass

    op_VerifyPVarObj = op_VerifyVarObj = op_FreeAdNoPop = op_FreeStrNoPop = op_FreeVarNoPop = op_AddRef
    op_ArrayRebase1Var = op_AryLock = op_AryDescTemp = op_CRefVarAry = op_AddRef

    def op_FnLenStr(self, b, st, ins):
        self.push(st, Call("Len", [self.pop(st)], effect=False))

    op_FnLenVar = op_FnLenStr

    def op_FnLenBStr(self, b, st, ins):
        self.push(st, Call("LenB", [self.pop(st)], effect=False))

    op_FnLenBVar = op_FnLenBStr

    def op_FnUBound(self, b, st, ins):
        dim, arr = self.pop(st), self.pop(st)
        self.push(st, Call("UBound", [_strip_ad(arr)] + ([] if _is_const(dim, 1) else [dim]), effect=False))

    def op_FnLBound(self, b, st, ins):
        dim, arr = self.pop(st), self.pop(st)
        self.push(st, Call("LBound", [_strip_ad(arr)] + ([] if _is_const(dim, 1) else [dim]), effect=False))

    def op_FnInStr4(self, b, st, ins, name="InStr"):
        vals = [self.pop(st) for _ in range(4)]  # top first: start, string1, string2, compare
        start, s1, s2, cmp = vals
        args = ([] if _is_const(start, 1) else [start]) + [s1, s2] + ([] if _is_const(cmp, 0) else [cmp])
        if not _is_const(start, 1) or len(args) > 3:
            args = [start, s1, s2] + ([] if _is_const(cmp, 0) else [cmp])
        self.push(st, Call(name, args, effect=False))

    def op_FnInStr4Var(self, b, st, ins):
        self.op_FnInStr4(b, st, ins)

    def op_FnInStrB4(self, b, st, ins):
        self.op_FnInStr4(b, st, ins, "InStrB")

    op_FnInStrB4Var = op_FnInStrB4

    def op_FnStrComp3(self, b, st, ins):
        a, c, mode = self.pop(st), self.pop(st), self.pop(st)
        self.push(st, Call("StrComp", [a, c] + ([] if _is_const(mode, 0) else [mode]), effect=False))

    op_FnStrComp3Var = op_FnStrComp3

    def op_MidStr(self, b, st, ins, name="Mid"):
        vals = [self.pop(st) for _ in range(4)]  # target, start, length, value
        target, start, length, value = vals
        args = [_strip_ad(target), start] + ([] if isinstance(strip(length), Name) and
                                             strip(length).text == "" else [length])
        self.emit(b, f"{name}({', '.join(a.render() for a in args)}) = {value.render()}")

    op_MidVar = op_MidStr

    def op_MidBStr(self, b, st, ins):
        self.op_MidStr(b, st, ins, "MidB")

    op_MidBVar = op_MidBStrB = op_MidBStr

    def op_New(self, b, st, ins):
        ent = ins.pool.get(0)
        name = ent.text if ent and ent.text else "Object"
        n = Name(f"New {name}")
        if ent is not None and ent.kind == "class":
            n.iface = name
        else:
            n.cls = name
        self.push(st, n)

    def op_NewIfNullPr(self, b, st, ins):
        v = _strip_ad(self.pop(st))
        ent = ins.pool.get(0)
        if ent is not None and ent.kind == "object" and ent.text:
            v = Name(ent.text)  # a form's default instance, or a class created on first use
            v.cls = ent.text
        st.pr = v

    def op_NewIfNullAd(self, b, st, ins):
        self.push(st, _strip_ad(self.pop(st)))

    op_NewIfNullRf = op_NewIfNullAd

    def op_LitStr(self, b, st, ins):
        ent = ins.pool.get(0)
        self.push(st, Const(ent.text) if ent is not None and ent.kind == "string" else Const(""))

    def op_ImpAdLdRf(self, b, st, ins):
        ent = ins.pool.get(0)
        self.push(st, AdOf(Name(f"g_{ent.va:X}" if ent and ent.va else "g_?")))

    def op_ILdRf(self, b, st, ins):
        off = ins.args[0]
        self.push(st, self.load_slot(st, off))

    def op_LdFrameRf(self, b, st, ins):
        off = ins.args[0]
        self.push(st, AdOf(self.load_slot(st, off), off))

    def op_CStr2Ansi(self, b, st, ins):
        # a String passed to a Declare: converted to ANSI in a temporary
        dst, src = self.pop(st), self.pop(st)
        if isinstance(dst, AdOf) and dst.slot is not None:
            st.temps[dst.slot] = _strip_ad(src)
            self.temps.add(dst.slot)

    op_CStrAry2Ansi = op_CStr2Ansi

    def op_CStr2Uni(self, b, st, ins):
        self.pop(st)
        self.pop(st)

    op_CStrAry2Uni = op_CStr2Uni

    def op_CRec2Ansi(self, b, st, ins):
        self.pop(st)
        self.pop(st)

    op_CRec2Uni = op_CRecAnsi2Uni = op_CRecUni2Ansi = op_CRec2Ansi

    def op_CVec2Var(self, b, st, ins):
        pass

    def op_CStr2Vec(self, b, st, ins):
        self.pop(st)

    op_CVar2Vec = op_CStr2Vec

    def op_FLdZeroAd(self, b, st, ins):
        off = ins.args[0]
        self.push(st, AdOf(self.load_slot(st, off), off))

    def op_ZeroRetVal(self, b, st, ins):
        pass

    op_ZeroRetValVar = op_ZeroRetVal

    def op_Between(self, b, st, ins):
        hi, lo, v = self.pop_operands(st, ins)[:3]
        self.push(st, Bin("And", Bin(">=", v, lo), Bin("<=", v, hi)))

    op_BetweenCy = op_BetweenI2 = op_BetweenI4 = op_BetweenR4 = op_BetweenStr = op_Between
    op_BetweenTextStr = op_BetweenTextVar = op_BetweenUI1 = op_BetweenVar = op_Between

    def op_CheckType(self, b, st, ins):
        v = self.pop(st)
        ent = ins.pool.get(0)
        name = ent.text if ent and ent.text else None
        if name is None and ent is not None and ent.va:
            from ..vb6.components import class_of_guid

            name = class_of_guid(self.dec.project, ent.va)
        self.push(st, Bin("Is", Call("TypeOf", [v], effect=False), Name(name or "?")))

    op_CheckTypeVar = op_CheckType

    # control flow
    def op_BranchF(self, b, st, ins):
        b.cond = negate(self.pop(st))

    op_BranchFVar = op_BranchFVarFree = op_BranchF

    def op_BranchT(self, b, st, ins):
        b.cond = self.pop(st)

    op_BranchTVar = op_BranchTVarFree = op_BranchT

    def op_Branch(self, b, st, ins):
        pass

    def _for(self, b, st, ins):
        m = ins.mnemonic
        vals = self.pop_operands(st, ins)
        step = None
        if m.startswith("ForStep"):
            step, end, var, start = (vals + [Name("?")] * 4)[:4]
        else:
            end, var, start = (vals + [Name("?")] * 3)[:3]
        line = f"For {_strip_ad(var).render()} = {start.render()} To {end.render()}"
        if step is not None and not _is_const(step, 1):
            line += f" Step {step.render()}"
        self.fors[-(ins.offset + 1)] = line

    def _for_each(self, b, st, ins):
        vals = self.pop_operands(st, ins)
        # Operands are popped top first: the loop variable was pushed last.
        var, coll = (vals + [Name("?")] * 2)[:2]
        self.fors[-(ins.offset + 1)] = f"For Each {_strip_ad(var).render()} In {_strip_ad(coll).render()}"

    def _next(self, b, st, ins):
        self.pop_operands(st, ins)

    def _exit_for(self, b, st, ins):
        pass

    for _t in ("ForCy", "ForI2", "ForI4", "ForR4", "ForR8", "ForStepCy", "ForStepI2", "ForStepI4", "ForStepR4",
               "ForStepR8", "ForStepUI1", "ForStepVar", "ForUI1", "ForVar"):
        locals()["op_" + _t] = _for
    for _t in ("ForEachAryVar", "ForEachCollAd", "ForEachCollObj", "ForEachCollVar", "ForEachVar", "ForEachVarFree"):
        locals()["op_" + _t] = _for_each
    for _t in ("NextEachAryVar", "NextEachCollAd", "NextEachCollObj", "NextEachCollVar", "NextEachVar", "NextI2",
               "NextI4", "NextR8", "NextStepCy", "NextStepI2", "NextStepI4", "NextStepR4", "NextStepR8",
               "NextStepUI1", "NextStepVar", "NextUI1"):
        locals()["op_" + _t] = _next
    for _t in ("ExitForAryVar", "ExitForCollObj", "ExitForVar"):
        locals()["op_" + _t] = _exit_for
    del _t

    def op_OnErrorGoto(self, b, st, ins):
        t = ins.targets[0] if ins.targets else ins.args[0]
        if t == 0xFFFF:
            self.emit(b, "On Error Resume Next")
        elif t in (0, 0xFFFE):
            self.emit(b, "On Error GoTo 0")
        else:
            self.emit(b, f"On Error GoTo ErrHandler{self.handlers.get(t, 1) if self.handlers.get(t, 1) != 1 else ''}")

    def op_Resume(self, b, st, ins):
        t = ins.args[0]
        self.emit(b, "Resume Next" if t == 0xFFFF else "Resume" if t == 0xFFFE else f"Resume L{t:X}")

    def op_Error(self, b, st, ins):
        self.emit(b, f"Error {self.pop(st).render()}")

    def op_End(self, b, st, ins):
        self.emit(b, "End")

    def op_Stop(self, b, st, ins):
        self.emit(b, "Stop")

    def op_Gosub(self, b, st, ins):
        self.emit(b, f"GoSub L{ins.targets[0]:X}")

    def op_Return(self, b, st, ins):
        self.pop(st)
        self.emit(b, "Return")

    def op_OnGoto(self, b, st, ins):
        v = self.pop(st)
        b.cond = ("switch", v, 1, len(ins.targets), True)

    def op_OnGosub(self, b, st, ins):
        v = self.pop(st)
        self.emit(b, f"On {v.render()} GoSub {', '.join(f'L{t:X}' for t in ins.targets)}")

    def op_ParmAry1St(self, b, st, ins):
        v = _strip_ad(self.pop(st))
        self.emit(b, f"{self.var(ins.args[0]).render()}({ins.args[1]}) = {v.render()}")

    def op_Erase(self, b, st, ins):
        self.emit(b, f"Erase {_strip_ad(self.pop(st)).render()}")

    op_EraseDestruct = op_EraseDestrKeepData = op_Erase

    def op_EraseNoPop(self, b, st, ins):
        self.emit(b, f"Erase {_strip_ad(st.stack[-1][0] if st.stack else Name('?')).render()}")

    def _redim(self, b, st, ins):
        arr = self.pop(st)
        dims = ins.args[0] if ins.args else 1
        if ins.mnemonic in ("Redim", "RedimPreserve"):
            dims = max(dims, 1)
        bounds = []
        for _ in range(dims):
            hi, lo = self.pop(st), self.pop(st)
            bounds.append(hi.render() if _is_const(lo, 0) else f"{lo.render()} To {hi.render()}")
        kw = "ReDim Preserve" if "Preserve" in ins.mnemonic else "ReDim"
        self.emit(b, f"{kw} {_strip_ad(arr).render()}({', '.join(reversed(bounds))})")

    op_Redim = op_RedimPreserve = op_RedimVar = op_RedimPreserveVar = _redim
    op_RedimVarUdt = op_RedimPreserveVarUdt = _redim

    # file i/o and Print
    def op_Close(self, b, st, ins):
        self.emit(b, f"Close #{self.pop(st).render()}")

    def op_CloseAll(self, b, st, ins):
        self.emit(b, "Close")

    def op_OpenFile(self, b, st, ins):
        vals = self.pop_operands(st, ins)
        mode = ins.args[0] if ins.args else 0
        modes = {1: "Input", 2: "Output", 4: "Random", 8: "Append", 0x20: "Binary"}
        reclen, num, name = (vals + [Name("?")] * 3)[:3]
        text = f"Open {name.render()} For {modes.get(mode & 0xFF, 'Random')} As #{num.render()}"
        if not _is_const(reclen, -1) and not _is_const(reclen, 0):
            text += f" Len = {reclen.render()}"
        self.emit(b, text)

    def _print_item(self, b, st, ins, sep):
        v = self.pop(st)
        self._print.append(v.render() + sep)

    def op_PrintChan(self, b, st, ins):
        self._print_target = f"Print #{self.pop(st).render()}, "
        self._print = []

    def op_WriteChan(self, b, st, ins):
        self._print_target = f"Write #{self.pop(st).render()}, "
        self._print = []

    def op_PrintObj(self, b, st, ins):
        self._print_target = f"{st.pr.render() + '.' if st.pr is not None and st.pr is not ME else ''}Print "
        self._print = []

    def op_PrintItemNL(self, b, st, ins):
        self._print_item(b, st, ins, "")
        self._flush_print(b)

    def op_PrintItemSemi(self, b, st, ins):
        self._print_item(b, st, ins, ";")

    def op_PrintItemComma(self, b, st, ins):
        self._print_item(b, st, ins, ",")

    def op_PrintNL(self, b, st, ins):
        self._flush_print(b)

    op_PrintEos = op_PrintNL

    def op_PrintComma(self, b, st, ins):
        getattr(self, "_print", []).append(",")

    def op_PrintSpc(self, b, st, ins):
        getattr(self, "_print", []).append(f"Spc({self.pop(st).render()});")

    def op_PrintTab(self, b, st, ins):
        getattr(self, "_print", []).append(f"Tab({self.pop(st).render()});")

    def _flush_print(self, b):
        items = " ".join(getattr(self, "_print", []))
        self.emit(b, (getattr(self, "_print_target", "Print ") + items).rstrip().rstrip(","))
        self._print = []

    def op_LineInputStr(self, b, st, ins):
        var, num = self.pop(st), self.pop(st)
        self.emit(b, f"Line Input #{num.render()}, {_strip_ad(var).render()}")

    op_LineInputVar = op_LineInputStr

    def op_Input(self, b, st, ins):
        self._input = [f"#{self.pop(st).render()}"]

    def op_InputDone(self, b, st, ins):
        items = getattr(self, "_input", ["#?"])
        self.emit(b, f"Input {items[0]}, {', '.join(items[1:])}")

    def _input_item(self, b, st, ins):
        getattr(self, "_input", ["#?"]).append(_strip_ad(self.pop(st)).render())

    for _t in ("Bool", "Cy", "Date", "I2", "I4", "R4", "R8", "Str", "UI1", "Var"):
        locals()["op_InputItem" + _t] = _input_item
    del _t

    def _rec(self, b, st, ins):
        vals = self.pop_operands(st, ins) + [Name("?")] * 3  # top first; the file number is deepest
        n = len(ins.op.popped.split())
        vals = vals[:n] if n else vals
        verb = "Get" if ins.mnemonic.startswith("Get") else "Put"
        if ins.mnemonic.endswith("4"):
            num, pos, var = vals[-1], vals[-2], vals[-3]
            where = "" if _is_const(pos, -1) or _is_const(pos, 0) else pos.render()
        else:
            num, var, where = vals[-1], vals[-2], ""
        self.emit(b, f"{verb} #{num.render()}, {where}, {_strip_ad(var).render()}")

    for _t in ("GetRec3", "GetRec4", "GetRecFxStr3", "GetRecFxStr4", "GetRecOwn3", "GetRecOwn4", "GetRecOwner3",
               "GetRecOwner4", "PutRec3", "PutRec4", "PutRecFxStr3", "PutRecFxStr4", "PutRecOwn3", "PutRecOwn4",
               "PutRecOwner3", "PutRecOwner4"):
        locals()["op_" + _t] = _rec
    del _t

    def _print_codes(self, ins: PInsn) -> list[int]:
        """The item list of a Print / Write / Input statement: a u16 count, then one byte per item
        (low 5 bits: the item's type; 0x20: Spc / Tab; 0x40: ';' after it; 0x80: the line ends)."""
        ent = ins.pool.get(0)
        if ent is None or not ent.va:
            return []
        try:
            n = int.from_bytes(self.dec.project.image.read(ent.va, 2), "little")
            return list(self.dec.project.image.read(ent.va + 2, n)) if 0 < n < 256 else []
        except Exception:
            return []

    def _io_list(self, st: _State, ins: PInsn, write: bool) -> str:
        parts = []
        for code in self._print_codes(ins):
            if code & 0x1F == 0 and code & 0x80 and not code & 0x20:
                break  # nothing but the line end
            v = _strip_ad(self.pop(st))
            if code & 0x20:
                text = f"{'Tab' if code & 1 else 'Spc'}({v.render()})"
            else:
                text = v.render()
            if code & 0x80:
                parts.append(text)
                break
            parts.append(text + (";" if code & 0x40 and not write else ","))
        out = " ".join(parts).rstrip(",")
        return out

    def op_PrintFile(self, b, st, ins):
        num = self.pop(st)
        items = self._io_list(st, ins, False)
        self.emit(b, f"Print #{num.render()}, {items}".rstrip())

    def op_WriteFile(self, b, st, ins):
        num = self.pop(st)
        items = self._io_list(st, ins, True)
        self.emit(b, f"Write #{num.render()}, {items}".rstrip())

    def op_PrintObject(self, b, st, ins):
        obj = _strip_ad(self.pop(st))
        items = self._io_list(st, ins, False)
        target = "Debug" if isinstance(obj, Const) else obj.render()
        self.emit(b, f"{target}.Print {items}".rstrip())

    def op_InputFile(self, b, st, ins):
        num = self.pop(st)
        vals = [_strip_ad(self.pop(st)).render() for _ in self._print_codes(ins)]
        self.emit(b, f"Input #{num.render()}, {', '.join(vals)}")

    def op_LdFixedStr(self, b, st, ins):
        self.push(st, _strip_ad(self.pop(st)))

    def op_StFixedStr(self, b, st, ins):
        dst, value = self.pop(st), self.pop(st)
        self.emit(b, f"{_strip_ad(dst).render()} = {value.render()}")

    op_StFixedStrFree = op_StFixedStr

    def op_StFixedStrR(self, b, st, ins):
        value, dst = self.pop(st), self.pop(st)
        self.emit(b, f"{_strip_ad(dst).render()} = {value.render()}")

    op_StFixedStrRFree = op_StFixedStrR

    def op_StLsetFixStr(self, b, st, ins):
        dst, value = self.pop(st), self.pop(st)
        self.emit(b, f"LSet {_strip_ad(dst).render()} = {value.render()}")

    def op_LockFile(self, b, st, ins):
        to, frm, num = (self.pop_operands(st, ins) + [Name("?")] * 3)[:3]
        verb = "Unlock" if ins.args and ins.args[0] & 1 else "Lock"
        rng = "" if _is_const(frm, 0) and _is_const(to, 0) else \
            f", {frm.render()}" if _is_const(to, 0) else f", {frm.render()} To {to.render()}"
        self.emit(b, f"{verb} #{num.render()}{rng}")

    def op_NameFile(self, b, st, ins):
        new, old = self.pop(st), self.pop(st)
        self.emit(b, f"Name {old.render()} As {new.render()}")

    def op_SeekFile(self, b, st, ins):
        num, pos = self.pop(st), self.pop(st)
        self.emit(b, f"Seek #{num.render()}, {pos.render()}")

    # ---- calls ----------------------------------------------------------------------------
    def call(self, b: _Block, st: _State, ins: PInsn) -> None:
        m = ins.mnemonic
        if m.startswith("ImpAdCall"):
            self.imp_call(b, st, ins)
        elif m.startswith("VCall") or m.startswith("ThisVCall"):
            self.vcall(b, st, ins)
        elif m.startswith("Late") or m.startswith("VarLate"):
            self.late_call(b, st, ins)
        elif m == "RaiseEvent":
            n = ins.args[1] if len(ins.args) > 1 else 0
            args = [_strip_ad(self.pop(st)) for _ in range(n)][::-1]  # pushed last to first
            from ..vb6.components import event_names

            names = event_names(self.dec.project, self.obj.name)
            k = ins.args[0]
            ev = names[k - 1] if 0 < k <= len(names) else f"Event{k:X}"
            self.emit(b, f"RaiseEvent {ev}" + (f"({', '.join(a.render() for a in args)})" if args else ""))
        else:
            self.pop_operands(st, ins)
            self.emit(b, f"' {ins.text(self.slot_name)}")

    def finish_call(self, b: _Block, st: _State, ins: PInsn, expr: Expr, is_function: bool,
                    statement: bool = False) -> None:
        op = ins.op
        if op.pushes:
            self.push(st, expr, op.pushes)
        elif op.fpu_push == "c" and is_function:
            st.fpu.append(expr)
        elif statement or expr.effect:
            self.emit(b, _statement(expr))

    def imp_call(self, b: _Block, st: _State, ins: PInsn) -> None:
        pos = ins.op.operands.index("%x")
        _, nbytes = ins.args[pos]
        ent = ins.pool.get(pos)
        args = self.pop_slots(st, nbytes // 4)
        if ent is None:
            self.finish_call(b, st, ins, Call("?", args), True, True)
            return
        if ent.kind == "procedure":
            pr = self.dec.by_dsc.get(ent.target)
            name = pr.name if pr is not None else ent.text.split(".")[-1]
            if pr is not None and pr.obj is not self.obj:
                name = f"{pr.obj.name}.{pr.name}"
            vals = [_byref(a) for a in args]
            is_fn = bool(ins.op.pushes) or ins.op.fpu_push == "c" and pr is not None and \
                self.dec.is_function(pr, self.dec.insns(pr)) if pr is not None else bool(ins.op.pushes)
            if ins.op.pushes or (pr is not None and is_fn):
                self.finish_call(b, st, ins, Call(name, vals), True)
            else:
                self.emit(b, f"Call {name}({', '.join(v.render() for v in vals)})" if vals else name)
            return
        if ent.kind == "declare":
            fn = ent.text.split("!")[-1]
            vals = [_byref(a) for a in args]
            if ins.op.pushes:
                self.finish_call(b, st, ins, Call(fn, vals), True)
            else:
                self.emit(b, f"{fn} {', '.join(v.render() for v in vals)}".rstrip())
            return
        if ent.kind == "import":
            self.runtime(b, st, ins, ent.text, args)
            return
        self.finish_call(b, st, ins, Call(ent.text or "?", args), True, True)

    def runtime(self, b: _Block, st: _State, ins: PInsn, name: str, args: list[Expr]) -> None:
        f = runtime_lookup(name)
        vb = RTC_NAMES.get(name, name.removeprefix("rtc"))
        params = list(f.params) if f is not None else []
        out = None
        vals: list[Expr] = []
        for i, a in enumerate(args):
            ptype, pname = params[i] if i < len(params) else ("", "")
            if i == 0 and pname in ("presult", "retval", "pResult", "pRetVar", "result", "pdst") and \
                    ptype in ("VariantPtr", "BstrPtr") and isinstance(a, AdOf):
                out = a
                continue
            vals.append(_strip_ad(a))
        while vals and isinstance(strip(vals[-1]), Name) and strip(vals[-1]).text == "":
            vals.pop()
        if vb == "MsgBox" and len(vals) > 1 and isinstance(strip(vals[1]), Const) \
                and isinstance(strip(vals[1]).value, int) and not isinstance(strip(vals[1]).value, bool):
            style = constants.msgbox_style(strip(vals[1]).value)
            if style:
                vals[1] = Name(style)
        vb = vb.removeprefix("__vba")
        vb = _RUNTIME_NAMES.get(vb, vb)
        expr = Call(vb, vals, effect=vb not in _PURE_RTC and not (not vals and vb in _NO_ARGS))
        if vb == "Err":
            expr.iface = "ErrObject"
        ret = f.ret if f is not None else "int32"
        if out is not None:
            if out.slot is not None:
                st.temps[out.slot] = expr
            if ins.op.pushes:
                self.push(st, expr, ins.op.pushes)
            return
        if ret == "void" and not ins.op.pushes:
            self.emit(b, _statement(Call(vb, vals)))
            return
        if ret in ("float", "double") and ins.op.fpu_push == "c":
            st.fpu.append(expr)
            return
        if ins.op.pushes:
            self.push(st, expr, ins.op.pushes)
        else:
            self.emit(b, _statement(Call(vb, vals)))

    def vcall(self, b: _Block, st: _State, ins: PInsn) -> None:
        m = ins.mnemonic
        this = ME if m.startswith("This") else (st.pr if st.pr is not None else Name("?"))
        if "%v" in ins.op.operands:
            off, _ = ins.args[ins.op.operands.index("%v")]
            ent = ins.pool.get(ins.op.operands.index("%v"))
            iface = ent.text if ent is not None and ent.text and not ent.text.startswith("{") else ""
            iid = ent.text.strip("{}") if ent is not None and ent.text.startswith("{") else ""
            if not iface and iid:
                iface = self.dec.calls.iid_types.get(iid, "")
        else:
            off = ins.args[0]
            iface = iid = ""
        if not iface:
            iface = getattr(strip(this), "iface", "") or ""
        is_me = isinstance(strip(this), Name) and strip(this).text == "Me"
        lay = self.layout if is_me else self._layout_of(this)
        if iid and iid in self.dec.calls.iid_objects:  # a class's own interface
            lay = self.dec.calls.by_name.get(self.dec.calls.iid_objects[iid].lower(), lay)
        # control accessor of a form: Me.Text1
        if lay is not None and off in lay.controls and off < lay.controls_end:
            cname, ctype = lay.controls[off]
            ctl = Name(cname if is_me else f"{this.render()}.{cname}")
            ctl.iface = ctype
            if lay.obj.form is not None and any(c.name == cname and c.array_index is not None
                                                for c in lay.obj.form.root.walk()):
                ctl.iface = "ControlArray"  # the array object: Item(i), Count, LBound, UBound
                ctl.cls = ctype
            self.push(st, ctl, 1)
            return
        if lay is not None and off in lay.methods:
            pr = lay.methods[off]
            nparams = len(self.dec.params(pr))
            is_fn = self.dec.is_function(pr, self.dec.insns(pr)) if pr.kind == "pcode" else False
            args = [self.pop(st) for _ in range(min(nparams + (1 if is_fn and m.endswith("Hresult") else 0),
                                                    len(st.stack)))]
            out = None
            if is_fn and m.endswith("Hresult") and args:
                out, args = args[-1], args[:-1]
            target = pr.name if is_me else f"{this.render()}.{pr.name}"
            pkind = self.dec.kind(pr) if pr.kind == "pcode" else ""
            if pkind == "Property Let" and args:
                self.emit(b, f"{target} = {_byref(args[-1]).render()}" if len(args) == 1 else
                          f"{target}({', '.join(_byref(a).render() for a in args[:-1])}) = "
                          f"{_byref(args[-1]).render()}")
                return
            expr = Call(target, [_byref(a) for a in args])
            if pkind == "Property Get" and not args:
                expr = Call(target, [], effect=False)
            if out is not None and isinstance(out, AdOf):
                self.write_out(b, st, out, expr)
            elif ins.op.pushes or is_fn:
                self.finish_call(b, st, ins, expr, True)
            else:
                self.emit(b, f"Call {target}({', '.join(a.render() for a in expr.args)})" if expr.args
                          else target)
            return
        if lay is not None and off in lay.variables:
            vname, invoke = lay.variables[off]
            target = Name(vname if is_me else f"{this.render()}.{vname}")
            if invoke == "get":
                out = self.pop(st)
                self.write_out(b, st, out, target)
            else:
                value = _strip_ad(self.pop(st))
                self.emit(b, f"{'Set ' if invoke == 'set' else ''}{target.render()} = {value.render()}")
            return
        if not iface and lay is not None:
            iface = lay.base_iface
        member = self.dec.tables.member(iface, off) if iface else None
        obj = None if (isinstance(strip(this), Name) and strip(this).text in ("Global", "")) or iface == "Global" \
            else this
        if is_me and obj is not None:
            # a UserControl's / PropertyPage's own members are written without Me
            obj = None if iface in ("UserControl", "PropertyPage", "UserDocument") else ME
        if member is None:
            label = f"[{iface or 'vtable'}+0x{off:X}]"
            args = [self.pop(st) for _ in range(len(st.stack))]
            if m.endswith("Hresult") and args and self._is_out(args[-1]):
                out = args.pop()
                self.write_out(b, st, out, Member(obj, label, [_byref(a) for a in args], effect=False))
                return
            if ins.op.pushes:
                self.push(st, Member(obj, label, [_byref(a) for a in args]), ins.op.pushes)
            else:
                self.emit(b, _statement(Member(obj, label, [_byref(a) for a in args])))
            return
        name, invoke = member
        nidx = INDEXED.get(name, 0)
        ret_iface = self.dec.tables.returns(iface, off)
        if iface in ("ControlArray", "SelectedControls"):
            nidx = 1 if name == "Item" else 0
            ret_iface = getattr(strip(this), "cls", "") or ret_iface
        if invoke == "get":
            vals = [self.pop(st) for _ in range(min(nidx + (0 if ins.op.pushes else 1), len(st.stack)))]
            out = None if ins.op.pushes else (vals.pop() if vals else None)
            expr = Member(obj, name, [_byref(v) for v in vals], effect=False)
            if iface in ("ControlArray", "SelectedControls") and name == "Item" and obj is not None:
                expr = Call(obj.render(), [_byref(v) for v in vals], effect=False)  # Knob2(Index)
            if ret_iface:
                expr.iface = ret_iface
            if out is None:
                self.push(st, expr, ins.op.pushes or 1)
            else:
                self.write_out(b, st, out, expr)
            return
        if invoke in ("let", "set"):
            vals = [self.pop(st) for _ in range(min(nidx + 1, len(st.stack)))]
            value = _strip_ad(vals.pop()) if vals else Name("?")
            target = Member(obj, name, [_byref(v) for v in vals], effect=False)
            self.assign(b, st, target, None, value, is_set=invoke == "set")
            return
        args = [self.pop(st) for _ in range(len(st.stack))]
        out = None
        if args and m.endswith("Hresult") and isinstance(args[-1], AdOf) and args[-1].slot is not None \
                and args[-1].slot in self.temps and self._read_later(args[-1].slot) \
                and name not in ("Load", "Unload"):  # these take the object, they return nothing
            out = args.pop()
        if name == "Line" and len(args) == 6 and isinstance(strip(args[0]), Const) and out is None:
            # Line (x1, y1)-(x2, y2), color, BF: the first value holds the B / F flags
            flags = strip(args[0]).value
            x1, y1, x2, y2, color = (a.render() for a in args[1:])
            text = f"Line ({x1}, {y1})-({x2}, {y2})" + (f", {color}" if flags & 0x20 or color != "0" else "")
            text += ", BF" if flags & 6 == 6 else ", B" if flags & 2 else ""
            self.emit(b, f"{obj.render() + '.' if obj is not None else ''}{text}")
            return
        expr = Member(obj, name, [_byref(a) for a in args])
        if out is not None:
            self.write_out(b, st, out, expr)
        elif ins.op.pushes:
            self.push(st, expr, ins.op.pushes)
        else:
            self.emit(b, _statement(expr))

    def _is_out(self, e: Expr) -> bool:
        """The address of a temporary that a call writes its result to."""
        return isinstance(e, AdOf) and e.slot is not None and e.slot < 0 and e.slot != self.ret_slot and \
            (e.slot in self.temps or e.slot not in self.stores)

    def _read_later(self, slot: int) -> bool:
        return self.reads.get(slot, 0) > 1

    def _layout_of(self, this: Expr):
        s = strip(_strip_ad(this))
        cls = getattr(s, "cls", None)
        if cls:
            return self.dec.calls.by_name.get(cls.lower())
        if isinstance(s, Name):
            return self.dec.calls.by_name.get(s.text.lower())
        return None

    def write_out(self, b: _Block, st: _State, out: Expr, value: Expr) -> None:
        """A call's result, written through the out-parameter ``out``."""
        if isinstance(out, AdOf) and out.slot is not None:
            if out.slot in self.temps or (out.slot not in self.stores and out.slot < 0
                                          and out.slot != self.ret_slot):
                self.temps.add(out.slot)
                st.temps[out.slot] = value
                return
            self.emit(b, f"{self.slot_name(out.slot)} = {value.render()}")
            return
        self.emit(b, f"{_strip_ad(out).render()} = {value.render()}")

    def late_call(self, b: _Block, st: _State, ins: PInsn) -> None:
        m = ins.mnemonic
        ops = ins.op.operands
        if m.startswith("LateId"):
            name = f"[DispID 0x{ins.args[ops.index('%4')]:X}]" if "%4" in ops else "?"
            if "%4" in ops:
                name = self._dispid_name(ins.args[ops.index("%4")], st) or name
        else:
            ent = ins.pool.get(ops.index("%s")) if "%s" in ops else None
            name = ent.text if ent is not None and ent.text else self._wide_name(ins, ops)
        nargs = ins.args[ops.index("%2")] if "%2" in ops else 0
        if m.startswith("VarLate"):
            obj = _strip_ad(self.pop(st))
        else:
            obj = st.pr if st.pr is not None else Name("?")
        if m.endswith("St") or m.endswith("StAd"):
            value = self.pop(st)
            args = [self.pop(st) for _ in range(nargs)]
            target = Member(obj, name, args[::-1] if False else args, effect=False)
            self.emit(b, f"{'Set ' if m.endswith('StAd') else ''}{target.render()} = {value.render()}")
            return
        args = [self.pop(st) for _ in range(nargs)]
        expr = Member(obj, name, args)
        if m.endswith("LdVar") or m.endswith("LdRfVar"):
            slot = ins.args[0]
            st.temps[slot] = expr
            self.push(st, expr)
            return
        self.emit(b, _statement(expr))

    def _dispid_name(self, dispid: int, st: _State) -> str | None:
        """A DISPID on one of the project's own UserControls or classes (from its type library)."""
        from ..vb6.components import dispid_member

        obj = st.pr
        cls = getattr(strip(obj), "iface", "") if obj is not None else ""
        if not cls:
            return None
        found = dispid_member(self.dec.project, cls, dispid & 0xFFFFFFFF)
        if found:
            return found
        # no type library (a Standard EXE): the object's own procedure records
        from ..vb6.components import dispid_vtables

        lay = self.dec.calls.by_name.get(cls.lower())
        for vt in dispid_vtables(self.dec.project, cls, dispid & 0xFFFFFFFF) if lay else []:
            pr = lay.methods.get(vt)
            if pr is not None and not pr.name.startswith("Proc_"):
                return pr.name
        return None

    def _wide_name(self, ins: PInsn, ops) -> str:
        idx = ins.args[ops.index("%s")] if "%s" in ops else None
        if idx is None:
            return "?"
        va = self.dec.dis.pool_entry(self.obj, idx).va
        try:
            raw = self.dec.project.image.read(va, 128)
        except Exception:
            return "?"
        end = 0
        while end + 1 < len(raw) and raw[end:end + 2] != b"\0\0":
            end += 2
        try:
            return raw[:end].decode("utf-16-le") or "?"
        except UnicodeDecodeError:
            return "?"

    # ---- structure ------------------------------------------------------------------------
    def _structure(self, blocks: dict[int, _Block], entry: int) -> list[str]:
        succs: dict[int, list[int]] = {}
        conds: dict[int, object] = {}
        stmts: dict[int, list[str]] = {}
        for k, b in blocks.items():
            stmts[k] = list(b.stmts)
            if b.exit:
                succs[k] = [EXIT]
            else:
                succs[k] = [s if s in blocks else EXIT for s in b.succs]
            if b.cond is not None and len(succs[k]) >= 2:
                conds[k] = b.cond
            elif len(succs[k]) == 2 and succs[k][0] == succs[k][1]:
                succs[k] = succs[k][:1]
        for k in list(succs):
            if len(succs[k]) == 2 and k not in conds:
                succs[k] = succs[k][1:]
        # empty blocks that only pass control on are skipped
        keep = set(self.handlers) | set(self.labels) | set(self.fors) | {entry}

        def follow(n: int) -> int:
            seen = set()
            while n in succs and n not in keep and not stmts.get(n) and n not in conds and len(succs[n]) == 1 \
                    and n not in seen:
                seen.add(n)
                n = succs[n][0]
            return n

        for k in list(succs):
            succs[k] = [follow(x) for x in succs[k]]
        _select_cases(succs, conds, stmts, entry, keep)
        st = _ForStructurer(succs, conds, stmts, entry, self.exit_word, self.fors)
        out = st.render()
        handlers = sorted(self.handlers.items(), key=lambda kv: kv[1])
        for addr, idx in handlers:
            if addr not in blocks or addr in st.emitted:
                continue
            if out and out[-1].strip() != f"Exit {self.exit_word}":
                out.append(f"    Exit {self.exit_word}")
            out.append("")
            out.append(f"ErrHandler{idx if idx != 1 else ''}:")
            out.extend(st.render_from(addr))
        for addr in sorted(self.labels):
            if addr not in blocks or addr in st.emitted:
                continue
            if out and out[-1].strip() not in (f"Exit {self.exit_word}", "Return"):
                out.append(f"    Exit {self.exit_word}")
            out.append("")
            out.append(f"L{addr:X}:")
            out.extend(st.render_from(addr))
        out = _do_loops(_else_ifs(out))
        out = _byval_copies(out, set(self.param_names.values()))
        out = _param_arrays(out)
        while out and out[-1].strip() == f"Exit {self.exit_word}" and _indent(out[-1]) == 4:
            out.pop()
        return [ln for ln in out if ln is not None]


class _ForStructurer(Structurer):
    """The structurer with For loops: a loop head node whose line is known."""

    def __init__(self, succs, conds, stmts, entry, exit_word, fors: dict[int, str]):
        self.fors = fors
        super().__init__(succs, conds, stmts, entry, exit_word)

    def _emit(self, n, stop, loop, out, depth):
        pad = "    " * depth
        guard = 0
        while n != stop:
            guard += 1
            if guard > 10000:
                return
            if n in self.fors and n in self.loops and (loop is None or loop[0] != n) and n not in self.emitted:
                follow = self._follow(n)
                self.emitted.add(n)
                out.append(f"\0label {n}")
                out.append(f"{pad}{self.fors[n]}")
                body = self.succs[n][1] if len(self.succs[n]) > 1 else self.succs[n][0]
                inner: list[str] = []
                self._emit(body, n, (n, follow), inner, depth + 1)
                out.extend(_exit_for(inner, depth + 1))
                out.append(f"{pad}Next")
                n = follow
                continue
            if n in self.fors and loop is not None and loop[0] == n:
                return
            nxt = self._step(n, stop, loop, out, depth)
            if nxt is None:
                return
            n = nxt

    def _step(self, n, stop, loop, out, depth):
        """Emit node ``n`` like :meth:`Structurer._emit` and return the next node (None: done)."""
        pad = "    " * depth
        if n == EXIT:
            out.append(f"{pad}Exit {self.exit_word}")
            return None
        if loop is not None:
            head, follow = loop
            if n == head:
                return None
            if n == follow:
                out.append(f"{pad}Exit Do")
                return None
        if n in self.emitted:
            self.labels.add(n)
            out.append(f"{pad}GoTo L{n:X}")
            return None
        if n in self.loops and (loop is None or loop[0] != n):
            follow = self._follow(n)
            out.append(f"{pad}Do")
            self._emit_loop_body(n, (n, follow), out, depth + 1)
            out.append(f"{pad}Loop")
            return follow
        self.emitted.add(n)
        out.append(f"\0label {n}")
        out.extend(pad + s for s in self.stmts.get(n, []))
        ss = self.succs.get(n, [])
        sw = self.conds.get(n)
        if isinstance(sw, tuple) and sw[0] == "switch":
            return self._emit_switch(n, sw, loop, out, depth)
        if isinstance(sw, tuple) and sw[0] == "select":
            return self._emit_select(n, sw, loop, out, depth)
        if len(ss) == 2:
            taken, fall = ss
            cond = self.conds.get(n)
            if loop is not None and loop[1] in (taken, fall) and taken != fall:
                # a jump out of the loop: Exit Do / Exit For
                out.append(f"{pad}If {cond if taken == loop[1] else negate(cond)} Then Exit Do")
                return fall if taken == loop[1] else taken
            if taken == EXIT and fall != EXIT:
                out.append(f"{pad}If {cond} Then Exit {self.exit_word}")
                return fall
            if fall == EXIT and taken != EXIT:
                out.append(f"{pad}If {negate(cond)} Then Exit {self.exit_word}")
                return taken
            join = self.ipdom.get(n, EXIT)
            if loop is not None and join not in self.loops.get(loop[0], set()) and join != loop[1]:
                join = loop[1] if loop[1] in (taken, fall) else join
            if fall == join:
                out.append(f"{pad}If {cond} Then")
                self._emit(taken, join, loop, out, depth + 1)
            elif taken == join:
                out.append(f"{pad}If {negate(cond)} Then")
                self._emit(fall, join, loop, out, depth + 1)
            else:
                out.append(f"{pad}If {negate(cond)} Then")
                self._emit(fall, join, loop, out, depth + 1)
                out.append(f"{pad}Else")
                self._emit(taken, join, loop, out, depth + 1)
            out.append(f"{pad}End If")
            return join
        return ss[0] if ss else EXIT


    def _emit_select(self, n, sw, loop, out, depth):
        pad = "    " * depth
        _, subject, cases, default = sw
        join = self.ipdom.get(n, EXIT)
        if loop is not None and join not in self.loops.get(loop[0], set()) and join != loop[1]:
            join = loop[1] if loop[1] in [t for _, t in cases] + [default] else join
        out.append(f"{pad}Select Case {subject}")
        for labels, target in cases:
            out.append(f"{pad}    Case {', '.join(labels)}")
            if target != join:
                self._emit(target, join, loop, out, depth + 2)
        if default is not None and default != join:
            out.append(f"{pad}    Case Else")
            self._emit(default, join, loop, out, depth + 2)
        out.append(f"{pad}End Select")
        return join


_CASE_OPS = {"=", "<>", "<", ">", "<=", ">="}


def _case_label(cond: Expr) -> tuple[str, str] | None:
    """``(subject, label)`` of a test that a ``Case`` item compiles to: ``s = v`` -> ``v``,
    ``s >= a And s <= b`` -> ``a To b``, ``s > v`` -> ``Is > v``."""
    c = strip(cond)
    if not isinstance(c, Bin):
        return None
    if c.op in _CASE_OPS:
        a = c.a.render()
        if not isinstance(strip(c.b), Const):
            return None
        v = c.b.render()
        return a, (v if c.op == "=" else f"Is {c.op} {v}")
    if c.op == "And":
        lo, hi = strip(c.a), strip(c.b)
        if isinstance(lo, Bin) and isinstance(hi, Bin) and lo.op == ">=" and hi.op == "<=" \
                and isinstance(strip(lo.b), Const) and isinstance(strip(hi.b), Const) \
                and lo.a.render() == hi.a.render():
            return lo.a.render(), f"{lo.b.render()} To {hi.b.render()}"
    return None


def _select_cases(succs, conds, stmts, entry, keep) -> None:
    """Chains of tests of one value (``If s = 1 ... ElseIf s >= 4 And s <= 9 ...``), the
    code ``Select Case s`` compiles to, become one ``("select", ...)`` node: its successors
    are the case bodies in order (and ``Case Else``), the inner test nodes are dropped."""
    preds: dict[int, list[int]] = {}
    for k, ss in succs.items():
        for x in ss:
            preds.setdefault(x, []).append(k)

    def subject_of(n):
        c = conds.get(n)
        if c is None or isinstance(c, tuple) or len(succs.get(n, [])) != 2:
            return None
        taken, fall = succs[n]
        for cond, body in ((c, taken), (negate(c), fall)):
            lab = _case_label(cond)
            if lab:
                return lab[0]
        return None

    def match(n, subject, body):
        c = conds[n]
        cond = c if body == succs[n][0] else negate(c)
        lab = _case_label(cond)
        return lab[1] if lab and lab[0] == subject else None

    def inner_test(n, subject, prev):
        return (n in conds and not stmts.get(n) and n not in keep and preds.get(n) == [prev]
                and subject_of(n) == subject)

    done: set[int] = set()
    for head in sorted(succs):
        if head in done or head not in conds:
            continue
        subject = subject_of(head)
        if subject is None:
            continue
        items: list[tuple[str, int]] = []
        chain = [head]
        cur, default = head, None
        while True:
            taken, fall = succs[cur]
            nxt = [x for x in (taken, fall) if x != cur and inner_test(x, subject, cur)]
            if len(nxt) == 1:
                body = fall if nxt[0] == taken else taken
            else:
                # the last test: the case body follows it, the jump goes past it
                nxt, body = [], fall
            label = match(cur, subject, body)
            if label is None:
                if len(chain) == 1:
                    break
                default = cur
                chain.pop()
                break
            items.append((label, body))
            if not nxt:
                default = taken
                break
            cur = nxt[0]
            if cur in chain:
                break
            chain.append(cur)
        if len(items) < 2:
            continue
        # consecutive tests that share a body are one Case with several items
        cases: list[tuple[list[str], int]] = []
        for label, body in items:
            if cases and cases[-1][1] == body:
                cases[-1][0].append(label)
            else:
                cases.append(([label], body))
        targets = [t for _, t in cases]
        if len(set(targets)) != len(targets) or default in chain:
            continue
        subj, copied = subject, False
        # ``var_A8 = p2`` just before: the copy VB makes of the Select Case value
        body_lines = stmts.get(head, [])
        m = re.match(rf"^({re.escape(subject)}) = (.+)$", body_lines[-1]) if body_lines else None
        if m and re.fullmatch(r"var_[0-9A-F]+", subject):
            others = [ln for k, ls in stmts.items() for ln in (ls if k != head else ls[:-1])]
            others += [c.render() for k, c in conds.items() if k not in chain and not isinstance(c, tuple)]
            copied = not any(re.search(rf"\b{subject}\b", ln) for ln in others)
        if not copied and len(items) < 3 and not any(len(lbls) > 1 for lbls, _ in cases):
            continue
        if copied:
            subj = m.group(2)
            stmts[head] = body_lines[:-1]
        for n in chain[1:]:
            succs.pop(n, None)
            conds.pop(n, None)
            stmts.pop(n, None)
        done.update(chain)
        succs[head] = targets + ([default] if default is not None else [])
        conds[head] = ("select", subj, cases, default)


def _byval_copies(lines: list[str], params: set[str]) -> list[str]:
    """``var_8C = p1`` at the start: the local copy VB makes of a ByVal String / Variant /
    object parameter. The local is shown under the parameter's name."""
    out = list(lines)
    i = 0
    while i < len(out):
        m = re.match(r"^    (?:Set )?(var_[0-9A-F]+) = (\w+)$", out[i])
        if not m or m.group(2) not in params:
            break
        local, param = m.group(1), m.group(2)
        text = "\n".join(out[:i] + out[i + 1:])
        if re.search(rf"\b{param}\b", text):
            i += 1
            continue
        del out[i]
        out = [re.sub(rf"\b{local}\b", param, ln) for ln in out]
    return out


def _param_arrays(lines: list[str]) -> list[str]:
    """``ReDim t(n)`` / ``t(0) = a`` ... / ``Erase t`` before a call: the temporary array VB
    builds for a ParamArray argument. It is folded back into ``f(a, b, ...)``."""
    out = list(lines)
    i = 0
    while i < len(out):
        m = re.match(r"^(\s*)ReDim (var_[0-9A-F]+)\((\d+)\)$", out[i] or "")
        if not m:
            i += 1
            continue
        pad, name, top = m.group(1), m.group(2), int(m.group(3))
        vals, j = [], i + 1
        for k in range(top + 1):
            e = re.match(rf"^{re.escape(pad)}{name}\({k}\) = (.+)$", out[j] if j < len(out) else "")
            if not e:
                break
            vals.append(e.group(1))
            j += 1
        if len(vals) != top + 1 or j >= len(out) or out[j] != f"{pad}Erase {name}":
            i += 1
            continue
        use = j + 1
        if use >= len(out) or len(re.findall(rf"\b{name}\b", out[use] or "")) != 1:
            i += 1
            continue
        later = [ln for ln in out[use + 1:]]
        # a later ParamArray may reuse the same temporary: its own lines don't count
        kept, skip = [], False
        for k, ln in enumerate(later):
            if ln and re.match(rf"^\s*ReDim {name}\(\d+\)$", ln):
                skip = True
            if not skip:
                kept.append(ln)
            elif ln and ln.strip() == f"Erase {name}":
                skip = "use"
                continue
            if skip == "use":
                skip = False
        rest = "\n".join(ln for ln in out[:i] + kept if ln and not ln.lstrip().startswith("Dim "))
        if re.search(rf"\b{name}\b", rest):
            i += 1
            continue
        out[use] = re.sub(rf"\b{name}\b", lambda _m: ", ".join(vals), out[use])
        del out[i:use]
        out = [_drop_dim(ln, name) for ln in out]
    return out


def _drop_dim(line: str | None, name: str) -> str | None:
    if not line or not line.lstrip().startswith("Dim "):
        return line
    pad = line[: len(line) - len(line.lstrip())]
    names = [n for n in line.lstrip()[4:].split(", ") if n != name]
    return f"{pad}Dim {', '.join(names)}" if names else None


def _exit_for(lines: list[str], depth: int) -> list[str]:
    """``Exit Do`` lines that leave this For loop (not an inner Do) become ``Exit For``."""
    out, nest = [], 0
    for ln in lines:
        t = ln.strip()
        if t == "Do" or t.startswith("Do ") or t.startswith("For "):
            nest += 1
        elif t == "Loop" or t.startswith("Loop ") or t == "Next" or t.startswith("Next "):
            nest -= 1
        elif nest == 0 and (t == "Exit Do" or t.endswith(" Then Exit Do")):
            ln = ln.replace("Exit Do", "Exit For")
        out.append(ln)
    return out


def _do_loops(lines: list[str]) -> list[str]:
    """``Do`` / ``If c Then Exit Do`` first becomes ``Do Until c``; a last one becomes ``Loop Until c``."""
    out = list(lines)
    for i in range(len(out) - 1):
        if out[i] is None or out[i].strip() != "Do":
            continue
        ind = _indent(out[i])
        nxt = out[i + 1]
        m = re.match(r"^If (.+) Then Exit Do$", nxt.strip()) if nxt is not None else None
        if m and _indent(nxt) == ind + 4:
            cond = m.group(1)
            neg = re.match(r"^Not \((.+)\)$", cond) or re.match(r"^Not (\w+)$", cond)
            out[i] = " " * ind + (f"Do While {neg.group(1)}" if neg else f"Do Until {cond}")
            out[i + 1] = None
            continue
        end = next((k for k in range(i + 1, len(out)) if out[k] is not None and _indent(out[k]) <= ind), None)
        if end is None or out[end].strip() != "Loop":
            continue
        prev = next((k for k in range(end - 1, i, -1) if out[k] is not None), None)
        if prev is None:
            continue
        m = re.match(r"^If (.+) Then Exit Do$", out[prev].strip())
        if m and _indent(out[prev]) == ind + 4:
            cond = m.group(1)
            neg = re.match(r"^Not \((.+)\)$", cond) or re.match(r"^Not (\w+)$", cond)
            out[end] = " " * ind + (f"Loop While {neg.group(1)}" if neg else f"Loop Until {cond}")
            out[prev] = None
    return [ln for ln in out if ln is not None]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _strip_ad(e: Expr) -> Expr:
    while isinstance(e, AdOf):
        e = e.target
    return e


def _byref(e: Expr) -> Expr:
    return _strip_ad(e)


def _is_const(e: Expr, value) -> bool:
    s = strip(_strip_ad(e))
    return isinstance(s, Const) and not isinstance(s.value, bool) and s.value == value


def _int(text: str) -> int:
    try:
        return int(text, 0)
    except ValueError:
        return 0


def _float(v: float):
    return int(v) if float(v).is_integer() and abs(v) < 1e15 else v


def _trim_missing(args: list[Expr]) -> list[Expr]:
    args = list(args)
    while args and isinstance(strip(_strip_ad(args[-1])), Name) and strip(_strip_ad(args[-1])).text == "":
        args.pop()
    return args


def _statement(e: Expr) -> str:
    s = strip(_strip_ad(e))
    if isinstance(s, (Call, Member)) and s.args:
        s.args = _trim_missing(s.args)
    if isinstance(s, Call):
        if s.func.startswith("Call "):
            return f"{s.func}({', '.join(a.render() for a in s.args)})" if s.args else s.func
        return f"{s.func} {', '.join(a.render() for a in s.args)}".rstrip()
    if isinstance(s, Member) and s.args:
        base = f"{s.obj.render()}.{s.name}" if s.obj is not None else s.name
        return f"{base} {', '.join(a.render() for a in s.args)}"
    return s.render()


__all__ = ["ATOM", "PCodeDecompiler"]
