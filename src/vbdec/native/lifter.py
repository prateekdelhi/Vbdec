"""Lift a native VB6 procedure from x86 to VB statements.

Each basic block is executed symbolically: registers, frame slots, the push
stack and the FPU stack hold VB expressions instead of numbers. Calls to the
VB runtime are turned into operators and functions using their signatures
(``runtime.py``); vtable calls are named by :mod:`vbdec.vb6.objcalls`.
Values written to frame slots become definitions that are later shown inline
(a temporary used once) or as assignments (a real variable). Reference
counting, error checks and ``__vbaNew2`` blocks leave no statements, so the
structurer sees only the program's own control flow.
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field

from ..disasm import Line
from ..pe import PEError
from ..vb6.members_data import BOOLEAN_PROPS
from . import constants, runtime
from .expr import (COMPARE, SWAP, Addr, Bin, Call, Const, Def, Expr, Member, Name, Ref, Un, negate, peek,
                   slot_name)
from .expr import peek as strip  # while lifting, look through every reference

_REG32 = {"eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp"}
_SUB = {"ax": "eax", "al": "eax", "ah": "eax", "bx": "ebx", "bl": "ebx", "bh": "ebx", "cx": "ecx", "cl": "ecx",
        "ch": "ecx", "dx": "edx", "dl": "edx", "dh": "edx", "si": "esi", "di": "edi", "bp": "ebp", "sp": "esp"}
_MEM = re.compile(r"^(?:(byte|word|dword|qword|tbyte) ptr )?\[([^\]]+)\]$")
_JCC = {"je": "=", "jz": "=", "jne": "<>", "jnz": "<>", "jl": "<", "jge": ">=", "jg": ">", "jle": "<=",
        "jb": "<", "jae": ">=", "ja": ">", "jbe": "<=", "js": "<", "jns": ">="}
_SETCC = {"sete": "=", "setne": "<>", "setl": "<", "setge": ">=", "setg": ">", "setle": "<=", "setb": "<",
          "setae": ">=", "seta": ">", "setbe": "<="}
_FREE = {"__vbaFreeStr", "__vbaFreeObj", "__vbaFreeVar", "__vbaFreeVarg"}
_FREE_LIST = {"__vbaFreeStrList", "__vbaFreeObjList", "__vbaFreeVarList"}
_IGNORE = {"__vbaHresultCheckObj", "__vbaNew2", "__vbaChkstk", "__vbaExitProc", "__vbaSetSystemError",
           "__vbaErrorOverflow", "__vbaFPException", "__vbaGenerateBoundsError", "__vbaExceptHandler"}
VARIANT_MISSING = 0x80020004

# Variant / string operators of the runtime
_VAR_BINOP = {"Add": "+", "Sub": "-", "Mul": "*", "Div": "/", "Idiv": "\\", "Mod": "Mod", "Pow": "^",
              "Cat": "&", "And": "And", "Or": "Or", "Xor": "Xor", "Eqv": "Eqv", "Imp": "Imp",
              "CmpEq": "=", "CmpNe": "<>", "CmpLt": "<", "CmpLe": "<=", "CmpGt": ">", "CmpGe": ">=",
              "TstEq": "=", "TstNe": "<>", "TstLt": "<", "TstLe": "<=", "TstGt": ">", "TstGe": ">=",
              "Like": "Like"}

# rtc* runtime functions -> VB names (others: the name without "rtc")
RTC_NAMES = {
    "rtcMsgBox": "MsgBox", "rtcInputBox": "InputBox", "rtcCreateObject": "CreateObject",
    "rtcCreateObject2": "CreateObject", "rtcGetObject": "GetObject", "rtcLowerCaseVar": "LCase",
    "rtcLowerCaseBstr": "LCase$", "rtcUpperCaseVar": "UCase", "rtcUpperCaseBstr": "UCase$",
    "rtcHexVarFromVar": "Hex", "rtcHexBstrFromVar": "Hex$", "rtcOctVarFromVar": "Oct",
    "rtcIsNull": "IsNull", "rtcIsNumeric": "IsNumeric", "rtcIsEmpty": "IsEmpty", "rtcIsDate": "IsDate",
    "rtcIsArray": "IsArray", "rtcIsObject": "IsObject", "rtcIsMissing": "IsMissing", "rtcRgb": "RGB",
    "rtcRandomNext": "Rnd", "rtcRandomize": "Randomize", "rtcR8ValFromBstr": "Val", "rtcMidCharVar": "Mid",
    "rtcMidCharBstr": "Mid$", "rtcLeftCharVar": "Left", "rtcLeftCharBstr": "Left$", "rtcRightCharVar": "Right",
    "rtcRightCharBstr": "Right$", "rtcImmediateIf": "IIf", "rtcErrObj": "Err", "rtcStrReverse": "StrReverse",
    "rtcVarBstrFromAnsi": "Chr", "rtcBstrFromAnsi": "Chr$", "rtcAnsiValueBstr": "Asc", "rtcGetTimer": "Timer",
    "rtcTrimVar": "Trim", "rtcTrimBstr": "Trim$", "rtcLeftTrimVar": "LTrim", "rtcRightTrimVar": "RTrim",
    "rtcSpaceVar": "Space", "rtcSpaceBstr": "Space$", "rtcStringVar": "String", "rtcReplace": "Replace",
    "rtcSplit": "Split", "rtcJoin": "Join", "rtcInStrRev": "InStrRev", "rtcStrConvVar2": "StrConv",
    "rtcGetDateVar": "Date", "rtcGetTimeVar": "Time", "rtcGetPresentDate": "Now", "rtcShell": "Shell",
    "rtcDoEvents": "DoEvents", "rtcBeep": "Beep", "rtcCommandVar": "Command", "rtcCommandBstr": "Command$",
    "rtcEnvironVar": "Environ", "rtcEnvironBstr": "Environ$", "rtcDir": "Dir", "rtcFileLen": "FileLen",
    "rtcFreeFile": "FreeFile", "rtcEndOfFile": "EOF", "rtcFileLength": "LOF", "rtcKillFiles": "Kill",
    "rtcGetSetting": "GetSetting", "rtcSaveSetting": "SaveSetting", "rtcDeleteSetting": "DeleteSetting",
    "rtcAbsVar": "Abs", "rtcFixVar": "Fix", "rtcIntVar": "Int", "rtcSgn": "Sgn", "rtcSqr": "Sqr",
    "rtcTypeName": "TypeName", "rtcVarType": "VarType", "rtcFormatVar": "Format", "rtcLenCharVar": "Len",
    "rtcStrFromVar": "Str", "rtcCurrentDir": "CurDir", "rtcSendKeys": "SendKeys", "rtcAppActivate": "AppActivate",
    "rtcChangeDir": "ChDir", "rtcMakeDir": "MkDir", "rtcRemoveDir": "RmDir", "rtcFileCopy": "FileCopy",
    "rtcFileDateTime": "FileDateTime", "rtcGetFileAttr": "GetAttr", "rtcSetFileAttr": "SetAttr",
    "rtcTimer": "Timer", "rtcHexVarFromVar2": "Hex", "rtcCVarBstr": "CVar",
}
_RESULT_PARAMS = {"presult", "presult_", "result", "retval", "pResult", "pRetVar", "pdst"}
_EFFECT_FREE = {"&", "+", "-", "*", "/", "\\", "Mod", "^", "And", "Or", "Xor", "Eqv", "Imp", "Like"} | COMPARE
_PURE_RTC = {"Err", "LCase", "UCase", "LCase$", "UCase$", "Hex", "Hex$", "Oct", "IsNull", "IsNumeric", "IsEmpty",
             "IsDate", "IsArray", "IsObject", "IsMissing", "RGB", "Val", "Mid", "Mid$", "Left", "Left$", "Right",
             "Right$", "IIf", "StrReverse", "Chr", "Chr$", "Asc", "Trim", "Trim$", "LTrim", "RTrim", "Space",
             "Space$", "String", "Replace", "Split", "Join", "InStr", "InStrRev", "StrConv", "Abs", "Fix", "Int",
             "Sgn", "Sqr", "TypeName", "VarType", "Format", "Len", "Str", "CStr", "CLng", "CInt", "CDbl",
             "CBool", "CByte", "CSng", "CVar", "CDate", "CCur"}


@dataclass
class Stmt:
    kind: str  # def, assign, expr, raw
    d: Def | None = None
    target: Expr | None = None
    value: Expr | None = None
    text: str = ""
    is_set: bool = False


@dataclass
class Block:
    start: int
    lines: list[Line]
    stmts: list[Stmt] = field(default_factory=list)
    succs: list[int] = field(default_factory=list)  # [taken, fallthrough] for a condition
    cond: Expr | None = None  # condition of the jump to succs[0]
    exit: bool = False  # Exit Sub / End of the procedure
    reads_up: set = field(default_factory=set)  # slots read before being written in this block
    writes: set = field(default_factory=set)
    handler: int | None = None  # On Error GoTo index whose handler starts here
    switch: Expr | None = None  # Select Case: the selector; succs are the case targets in order
    case_base: int = 0  # value of the first table entry
    default: int | None = None  # Case Else target


@dataclass
class Signature:
    params: list[str]
    is_function: bool = False
    ret_slot: int | None = None
    record: object = None  # vbdec.vb6.components.ProcRecord when the object describes it
    decl: list | None = None  # ParamInfo per VB parameter (for the header), with the record
    has_me: bool = True  # False for a standard module's procedure: no object pointer first
    eax_return: bool = False  # a module Function returns its value in eax, not through a parameter


class _Mem:
    """What is known about a frame slot / the stack."""


@dataclass(eq=False)
class _StackVar:
    """A Variant passed by value: 16 bytes copied onto the stack."""
    src: int | None = None  # the frame slot it was copied from
    fields: dict = field(default_factory=dict)  # offset -> value, when built in place


@dataclass
class _State:
    regs: dict = field(default_factory=dict)
    mem: dict = field(default_factory=dict)  # ebp offset -> Expr
    var: dict = field(default_factory=dict)  # ebp offset -> Expr: a whole Variant value
    origin: dict = field(default_factory=dict)  # reg -> ebp offset it was loaded from
    stack: list = field(default_factory=list)  # (generation, value)
    fpu: list = field(default_factory=list)
    flags: tuple | None = None
    gen: int = 0
    negated: dict = field(default_factory=dict)
    path: tuple | None = None  # (branch block, condition, taken?) of the last branch on this path
    merged: int | None = None  # a branch whose two paths were merged into a boolean value here

    def copy(self) -> "_State":
        return _State(dict(self.regs), dict(self.mem), dict(self.var), dict(self.origin), list(self.stack),
                      list(self.fpu), self.flags, self.gen, {}, self.path)

    @staticmethod
    def meet(states: list["_State"], reads_first=None) -> "_State":
        """Join the states of a block's predecessors. ``reads_first(off)`` says whether the
        block reads frame slot ``off`` before writing it (a temporary built by a diamond)."""
        if not states:
            return _State()
        if len(states) == 1:
            return states[0].copy()
        first, rest = states[0], states[1:]

        def common(attr):
            d = getattr(first, attr)
            return {k: v for k, v in d.items() if all(_same(getattr(s, attr).get(k), v) for s in rest)}

        st = _State(common("regs"), common("mem"), common("var"), common("origin"))
        if len(states) == 1:
            st.path = first.path
        # "x = cond ? 1 : 0" diamonds: a VB boolean made from the branch condition
        if len(states) == 2 and first.path and rest[0].path and first.path[0] == rest[0].path[0] \
                and first.path[2] != rest[0].path[2]:
            taken = first if first.path[2] else rest[0]
            other = rest[0] if taken is first else first
            cond = first.path[1]
            for attr in ("regs", "mem"):
                keep = getattr(st, attr)
                for k, v in getattr(taken, attr).items():
                    w = getattr(other, attr).get(k)
                    if k in keep or w is None:
                        continue
                    tv, ov = _bool_const(v), _bool_const(w)
                    if attr == "mem" and reads_first is not None and not reads_first(k):
                        continue  # "If c Then x = 1" on a variable read later: keep the If
                    if tv is not None and ov is not None and tv != ov:
                        keep[k] = cond if tv else negate(cond)
                    elif isinstance(peek(v), Const) and isinstance(peek(w), Const) and attr == "mem":
                        keep[k] = Call("IIf", [cond, peek(v), peek(w)], effect=False)
                    else:
                        continue
                    st.merged = first.path[0]
        # a variable with different values on different paths is a real variable
        for attr in ("mem", "var"):
            keep = getattr(st, attr)
            for k, v in getattr(first, attr).items():
                if k in keep or not all(k in getattr(s, attr) for s in rest):
                    continue  # agreed, or dead (freed) on some path
                # different values on different paths: a real variable, if it is read later
                keep[k] = Phi([getattr(s, attr)[k] for s in states])
        if all(len(s.stack) == len(first.stack) for s in rest):
            st.stack = list(first.stack)
        return st


@dataclass
class Import:
    name: str


@dataclass(eq=False)
class Phi:
    """A slot that holds different values depending on the path taken."""
    values: list

    def pin(self) -> None:
        for v in self.values:
            if isinstance(v, Phi):
                v.pin()
            elif isinstance(v, Ref) and not v.d.prologue:
                v.d.pinned = True


@dataclass(eq=False)
class FieldAddr:
    """Address of a module-level variable (``lea reg, [Me + off]``)."""
    name: str


@dataclass
class FpuFlags:
    a: object = None
    b: object = None


@dataclass
class VTable:
    obj: object


class Lifter:
    def __init__(self, img, imports: dict[int, str], notes: dict, signature_of, strings, proc_name: str,
                 params: list[str], ret_slot: int | None = None, field_names: dict[int, str] | None = None):
        self.img = img
        self.field_names = field_names or {}
        self.imports = imports
        self.notes = notes  # address -> CallInfo from ObjectCallResolver
        self.signature_of = signature_of  # Procedure -> Signature
        self.strings = strings  # Disassembler (string_at)
        self.proc_name = proc_name
        self.params = params
        self.has_me = True  # set False for a standard module's procedure
        self.class_names: dict[int, str] = {}  # ObjectInfo address -> class name (for New)
        self.ret_slot = ret_slot
        self.defs: list[Def] = []
        self.slot_defs: dict[int, int] = {}
        self.freed_in_body: set[int] = set()
        self.tmp_count = 0
        self.prologue = True
        self.handlers: dict[int, int] = {}
        self.cur: Block | None = None

    # ---- naming ------------------------------------------------------------------------
    def field_name(self, off: int) -> str:
        """A module-level variable of the form/class at ``Me + off``."""
        return self.field_names.get(off) or _field_name(off)

    def slot_label(self, off: int) -> str:
        if self.ret_slot is not None and off == self.ret_slot:
            return self.proc_name
        first = 0xC if self.has_me else 8
        if off >= first and (off - first) // 4 < len(self.params) and off % 4 == 0:
            return self.params[(off - first) // 4]
        if off == 8 and self.has_me:
            return "Me"
        return slot_name(off)

    def new_def(self, key, expr: Expr, name: str | None = None) -> Def:
        if name is None:
            self.tmp_count += 1
            name = f"tmp{self.tmp_count}"
        d = Def(key, expr, name, prologue=self.prologue and isinstance(expr, Const))
        self.defs.append(d)
        return d

    # ---- operands ------------------------------------------------------------------------
    @staticmethod
    def reg(op: str) -> str | None:
        op = op.strip()
        if op in _REG32:
            return op
        return _SUB.get(op)

    def parse_mem(self, op: str):
        """-> ('ebp', off, size) | ('abs', addr, size) | ('reg', reg, off, size) | None"""
        m = _MEM.match(op.strip())
        if not m:
            return None
        size = {"byte": 1, "word": 2, "dword": 4, "qword": 8, "tbyte": 10}.get(m.group(1) or "dword", 4)
        inner = m.group(2).replace(" ", "")
        mm = re.match(r"^(e[a-ds][xpi]|e[sd]i|ebp|esp)(?:([+-])(0x[0-9a-f]+|\d+))?$", inner)
        if mm:
            off = int(mm.group(3), 0) * (-1 if mm.group(2) == "-" else 1) if mm.group(3) else 0
            if mm.group(1) == "ebp":
                return ("ebp", off, size)
            return ("reg", mm.group(1), off, size)
        mm = re.match(r"^(0x[0-9a-f]+)$", inner)
        if mm:
            return ("abs", int(mm.group(1), 16), size)
        return ("complex", inner, size)

    def read(self, st: _State, op: str):
        op = op.strip()
        r = self.reg(op)
        if r:
            return st.regs.get(r)
        if re.match(r"^-?(0x[0-9a-f]+|\d+)$", op):
            v = int(op, 0) & 0xFFFFFFFF
            return Const(v - (1 << 32) if v & 0x80000000 else v)
        m = self.parse_mem(op)
        if m is None:
            return None
        if m[0] == "ebp":
            return self.read_slot(st, m[1])
        if m[0] == "abs":
            addr = m[1]
            if addr in self.imports:
                return Import(self.imports[addr])
            return Name(f"g_{addr:X}")
        if m[0] == "reg":
            base = st.regs.get(m[1])
            return self.deref(st, base, m[2], m[3])
        return None

    def read_slot(self, st: _State, off: int):
        if self.cur is not None and off not in self.cur.writes:
            self.cur.reads_up.add(off)
        if off in st.mem:
            v = st.mem[off]
            if isinstance(v, Phi):
                v.pin()
                return Name(self.slot_label(off))
            return v
        if off == 8 and self.has_me:
            return Name("Me")
        return Name(self.slot_label(off))

    def deref(self, st: _State, base, off: int, size: int):
        if isinstance(base, Addr):
            return self.read_slot(st, base.off + off)
        if isinstance(base, FieldAddr):
            return Name(base.name) if off == 0 else None
        if _is_me(base) and off >= 0x30:
            return Name(self.field_name(off))  # a module-level variable of the form/class
        if isinstance(base, (Name, Ref)) and off == 0:
            s = strip(base)
            if isinstance(s, Name) and s.text in self.params:
                return s  # ByRef parameter
        if isinstance(base, (Name, Ref, Member, Call)) and off == 0 and size == 4:
            return VTable(base)
        if isinstance(base, (Name, Ref, Member)) and off != 0:
            return None
        return None

    # ---- variants ------------------------------------------------------------------------
    def variant(self, st: _State, e) -> Expr | None:
        """The value of the Variant at address ``e`` (``None`` when it is a missing argument)."""
        if isinstance(e, _StackVar):
            if e.src is not None:
                return self.variant(st, Addr(e.src))
            vt = peek(e.fields.get(0))
            if isinstance(vt, Const) and isinstance(vt.value, int):
                kind = vt.value & 0xFFF
                val = e.fields.get(8)
                if vt.value & 0x4000:
                    return self.deref_value(st, val)
                if kind == 0xA:
                    return None
                if kind == 0xB and isinstance(peek(val), Const):
                    return Const(peek(val).value != 0)
                return self.str_arg(val) if kind == 8 else self.value(val)
            return Name("?")
        if not isinstance(e, Addr):
            return self.value(e)
        off = e.off
        if off in st.var:
            v = st.var[off]
            if isinstance(v, Phi):
                v.pin()
                return Name(self.slot_label(off))
            return v
        if isinstance(st.mem.get(off), Phi) or isinstance(st.mem.get(off + 8), Phi):
            for k in (off, off + 8):
                if isinstance(st.mem.get(k), Phi):
                    st.mem[k].pin()
            return Name(self.slot_label(off + 8) if not isinstance(st.mem.get(off), Phi) else self.slot_label(off))
        vt = strip(st.mem.get(off)) if off in st.mem else None
        if isinstance(vt, Const) and isinstance(vt.value, int):
            kind = vt.value & 0xFFFF
            val = st.mem.get(off + 8)
            if kind & 0x4000:  # ByRef: the value is the address of the variable
                val = strip(val) if isinstance(val, Expr) else val
                return self.value(self.deref(st, val, 0, 4) if not isinstance(val, Addr) else self.read_slot(st, val.off))
            kind &= 0xFFF
            if kind == 0xA and isinstance(strip(val), Const) and strip(val).value in (VARIANT_MISSING, -2147352572):
                return None
            if kind == 0xB and isinstance(strip(val), Const):
                return Const(strip(val).value != 0)
            if kind == 1:
                return Name("Null")
            if kind == 0:
                return Name("Empty")
            if val is not None:
                return self.str_arg(val) if kind == 8 else self.value(val)
        return Name(self.slot_label(off))

    def value(self, e) -> Expr:
        if e is None:
            return Name("?")
        if isinstance(e, Addr):
            return Name(self.slot_label(e.off))
        if isinstance(e, FieldAddr):
            return Name(e.name)
        if isinstance(e, (VTable, FpuFlags)):
            return Name("?")
        if isinstance(e, Phi):
            e.pin()
            return Name("?")
        if isinstance(e, Import):
            return Name(e.name)
        if isinstance(e, _StackVar):
            return Name("?")
        if isinstance(e, Const) and isinstance(e.value, int) and e.value > 0x400000 and self.img.is_valid_va(e.value):
            s = self.strings.string_at(e.value)
            if s is not None:
                return Const(s)
        return e

    def is_variant(self, st: _State, a: Addr) -> bool:
        return a.off in st.var or (isinstance(strip(st.mem.get(a.off)), Const) and a.off + 8 in st.mem)

    def str_arg(self, e) -> Expr:
        """A String argument; an address in the image is a literal (possibly empty)."""
        v = self.value(e)
        p = peek(v)
        if isinstance(p, Const) and isinstance(p.value, int) and p.value > 0x400000 and self.img.is_valid_va(p.value):
            try:
                if self.img.u32(p.value - 4) == 0 and self.img.read(p.value, 2) == b"\0\0":
                    return Const("")
            except PEError:
                pass
            text = self.strings.string_at(p.value)
            if text is not None:
                return Const(text)
        return v

    def deref_value(self, st: _State, e) -> Expr:
        """A ByRef argument: the variable it points to."""
        if isinstance(e, Addr):
            if self.is_variant(st, e):
                v = self.variant(st, e)
                return v if v is not None else Name("?")
            return self.value(self.read_slot(st, e.off))
        return self.value(e)

    # ---- writes --------------------------------------------------------------------------
    def write_slot(self, st: _State, blk: Block, off: int, value, size: int = 4) -> None:
        st.var.pop(off, None)
        if isinstance(value, Name) and value.text == self.slot_label(off):
            st.mem[off] = value  # a loop counter saved back to its own slot
            return
        if not isinstance(value, Expr):
            st.mem.pop(off, None)
            if isinstance(value, (Addr, Import, VTable, FieldAddr)):
                st.mem[off] = value
            return
        if off == 8:
            return
        d = self.new_def(("slot", off), value, self.slot_label(off))
        blk.writes.add(off)
        if off >= 0xC:  # writing a parameter slot directly
            d.pinned = True
        if not d.prologue:
            self.slot_defs[off] = self.slot_defs.get(off, 0) + 1
        blk.stmts.append(Stmt("def", d))
        st.mem[off] = Ref(d)

    def write_var(self, st: _State, blk: Block, addr, value: Expr) -> None:
        """A runtime function stored a whole Variant at ``addr``."""
        if isinstance(addr, Addr):
            d = self.new_def(("slot", addr.off), value, self.slot_label(addr.off))
            blk.writes.add(addr.off)
            self.slot_defs[addr.off] = self.slot_defs.get(addr.off, 0) + 1
            blk.stmts.append(Stmt("def", d))
            st.var[addr.off] = Ref(d)
            st.mem.pop(addr.off, None)
            st.mem.pop(addr.off + 8, None)
        elif isinstance(strip(addr) if isinstance(addr, Expr) else None, Name):
            blk.stmts.append(Stmt("assign", target=strip(addr), value=value))
        else:
            blk.stmts.append(Stmt("expr", value=value))

    def result(self, st: _State, blk: Block, expr: Expr) -> Ref:
        d = self.new_def(("call",), expr)
        blk.stmts.append(Stmt("def", d))
        return Ref(d)

    # ---- the block executor ------------------------------------------------------------
    def run_block(self, st: _State, blk: Block) -> None:
        self.cur = blk
        for ln in blk.lines:
            try:
                self.step(st, blk, ln)
            except (PEError, ValueError, IndexError, struct.error):
                st.regs.pop("eax", None)

    def step(self, st: _State, blk: Block, ln: Line) -> None:
        mn, ops = ln.mnemonic, ln.operands
        parts = [p.strip() for p in _split_ops(ops)]
        if mn == "push":
            v = self.read(st, parts[0])
            st.stack.append((st.gen, v))
            return
        if mn == "pop":
            if st.stack:
                st.stack.pop()
            r = self.reg(parts[0])
            if r:
                st.regs.pop(r, None)
            return
        if mn in ("mov", "movsx", "movzx"):
            self.mov(st, blk, parts[0], parts[1], ln)
            return
        if mn == "lea":
            r = self.reg(parts[0])
            m = self.parse_mem(parts[1])
            if r and m and m[0] == "ebp":
                st.regs[r] = Addr(m[1])
            elif r and m and m[0] == "reg" and _is_me(st.regs.get(m[1])) and m[2] >= 0x30:
                st.regs[r] = FieldAddr(self.field_name(m[2]))
            elif r and m and m[0] == "reg" and isinstance(st.regs.get(m[1]), Addr):
                st.regs[r] = Addr(st.regs[m[1]].off + m[2])
            elif r:
                st.regs.pop(r, None)
            st.origin.pop(r, None)
            return
        if mn == "xor" and parts[0] == parts[1]:
            r = self.reg(parts[0])
            if r:
                st.regs[r] = Const(0)
                st.origin.pop(r, None)
            return
        if mn in ("cmp", "test"):
            a, b = self.read(st, parts[0]), self.read(st, parts[1])
            if (parts[0] in _SUB and parts[0].endswith("x") or parts[0].startswith("word")) and \
                    isinstance(b, Const) and b.value == 0xFFFF:
                b = Const(-1)
            if mn == "test":
                if parts[0] == parts[1]:
                    b = Const(0)
                elif parts[0] == "al" and isinstance(st.regs.get("eax"), FpuFlags):
                    st.flags = ("fpexc",)  # floating point exception check
                    return
                elif parts[0] == "ah" and isinstance(st.regs.get("eax"), FpuFlags):
                    st.flags = ("fpu", st.regs["eax"], b.value if isinstance(b, Const) else 0)
                    return
                elif isinstance(a, Expr) and isinstance(b, Expr) and _is_bool(a) and _is_bool(b):
                    st.flags = ("cmp", Bin("And", a, b), Const(0))
                    return
            st.flags = ("cmp", a, b)
            return
        if mn == "fnstsw":
            st.regs["eax"] = FpuFlags(*st.flags[1:]) if st.flags and st.flags[0] == "fcom" else FpuFlags()
            return
        if mn == "sahf":
            return
        if mn in _SETCC:
            r = self.reg(parts[0])
            if r:
                st.regs[r] = self.condition(st.flags, _SETCC[mn])
            return
        r0 = self.reg(parts[0]) if parts else None
        cur = st.regs.get(r0) if r0 else None
        if mn == "sbb" and r0 and len(parts) > 1 and self.reg(parts[1]) == r0 and st.negated.get(r0) is not None:
            x = st.negated.pop(r0)  # neg r / sbb r, r: r = (x <> 0)
            px = strip(x)
            if isinstance(px, Call) and px.func == "__StrCmp":
                st.regs[r0] = Bin("<>", px.args[0], px.args[1])
            elif _is_bool(x):
                st.regs[r0] = x
            else:
                st.regs[r0] = Bin("<>", self.value(x), Const(0))
            return
        if mn == "neg" and r0 and isinstance(cur, Expr):
            pc = strip(cur)
            if isinstance(pc, Bin) and pc.op == "+" and isinstance(strip(pc.b), Const) and strip(pc.b).value == 1 \
                    and _is_bool(pc.a):
                st.regs[r0] = negate(pc.a)  # inc / neg of a VB boolean: Not
                return
            st.negated[r0] = cur
            if _is_bool(cur):
                return  # VB booleans are 0 / -1
            st.regs[r0] = Un("-", self.value(cur))
            return
        if mn == "not" and r0 and isinstance(cur, Expr) and _is_bool(cur):
            st.regs[r0] = negate(cur)
            return
        if mn in ("add", "sub", "imul", "and", "or", "xor", "shl", "sar", "shr", "inc", "dec", "neg", "not",
                  "adc", "sbb", "cdq", "idiv", "div"):
            self.arith(st, blk, mn, parts)
            return
        if mn == "call":
            self.call(st, blk, ln, parts[0])
            st.gen += 1
            for r in ("ecx", "edx"):
                st.regs.pop(r, None)
                st.origin.pop(r, None)
            return
        if mn.startswith("f"):
            self.fpu(st, blk, mn, parts)
            return
        if mn in ("nop", "fnclex", "wait", "cld", "int3", "leave") or mn.startswith("j") or mn.startswith("ret"):
            return
        if parts and self.reg(parts[0]):
            st.regs.pop(self.reg(parts[0]), None)

    def mov(self, st: _State, blk: Block, dst: str, src: str, ln: Line) -> None:
        r = self.reg(dst)
        if dst.startswith("dword ptr fs:") or src.startswith("dword ptr fs:"):
            if r:
                st.regs.pop(r, None)
            return
        if r:
            v = self.read(st, src)
            if v is None:
                st.regs.pop(r, None)
            else:
                st.regs[r] = v
            m = self.parse_mem(src)
            if m and m[0] == "ebp":
                st.origin[r] = m[1]
            else:
                st.origin.pop(r, None)
            return
        m = self.parse_mem(dst)
        if m is None:
            return
        v = self.read(st, src)
        if src.strip() == "esp":
            st.stack.clear()  # mov [ebp-x], esp: the prologue saves the stack pointer
            return
        if m[0] == "ebp":
            if src.strip() in ("esp",):
                return
            if isinstance(v, Const) and isinstance(v.value, int):
                v = self.value(v) if m[2] == 4 and v.value > 0x400000 else v
            self.write_slot(st, blk, m[1], v, m[2])
            return
        if m[0] == "reg":
            base = st.regs.get(m[1])
            if isinstance(base, _StackVar):
                src_reg = self.reg(src)
                if m[2] == 0:
                    base.src = st.origin.get(src_reg) if src_reg else None
                base.fields[m[2]] = v
                if m[2] == 8 and src_reg and st.origin.get(src_reg) is None:
                    base.src = None  # the value was not copied from the same slot
                return
            if isinstance(base, Addr):
                self.write_slot(st, blk, base.off + m[2], v, m[3])
                return
            if (_is_me(base) and m[2] >= 0x30) or (isinstance(base, FieldAddr) and m[2] == 0):
                if isinstance(v, Expr) and not self.prologue:
                    name = base.name if isinstance(base, FieldAddr) else self.field_name(m[2])
                    blk.stmts.append(Stmt("assign", target=Name(name), value=self.value(v)))
                return
            s = strip(base) if isinstance(base, Expr) else None
            if isinstance(s, Name) and s.text in self.params and m[2] == 0 and v is not None:
                if not self.prologue:
                    blk.stmts.append(Stmt("assign", target=s, value=self.value(v)))
                return
            if base is not None and isinstance(s, Name) and m[2] == 0 and isinstance(v, Expr) \
                    and self.ret_ptr_param(s.text):
                return
            return
        if m[0] == "abs" and isinstance(v, Expr) and not self.prologue:
            blk.stmts.append(Stmt("assign", target=Name(f"g_{m[1]:X}"), value=self.value(v)))

    def ret_ptr_param(self, name: str) -> bool:
        return False

    def arith(self, st: _State, blk: Block, mn: str, parts: list[str]) -> None:
        dst = parts[0] if parts else ""
        r = self.reg(dst)
        if r == "esp":
            if mn == "sub" and len(parts) > 1:
                n = self.read(st, parts[1])
                if isinstance(n, Const) and isinstance(n.value, int) and n.value % 16 == 0 and 0 < n.value <= 0x100:
                    for _ in range(n.value // 16):  # room for Variants passed by value
                        st.stack.append((st.gen, _StackVar()))
                    st.regs["esp"] = st.stack[-1][1]
                elif isinstance(n, Const) and n.value == 8:  # room for a Double
                    st.stack.append((st.gen, None))
            return
        if r is None:
            m = self.parse_mem(dst)
            if m and m[0] == "ebp" and len(parts) > 1:
                a = self.read_slot(st, m[1])
                b = self.read(st, parts[1])
                op = {"add": "+", "sub": "-", "imul": "*"}.get(mn)
                if op and isinstance(a, Expr) and isinstance(b, Expr):
                    self.write_slot(st, blk, m[1], Bin(op, self.value(a), self.value(b)))
            elif m and m[0] == "ebp" and mn in ("inc", "dec"):
                a = self.read_slot(st, m[1])
                if isinstance(a, Expr):
                    self.write_slot(st, blk, m[1], Bin("+" if mn == "inc" else "-", self.value(a), Const(1)))
            return
        a = st.regs.get(r)
        b = self.read(st, parts[1]) if len(parts) > 1 else None
        if mn == "and" and isinstance(b, Const) and b.value in (-2, 0xFFFFFFFE) and r in ("eax", "esi", "edi", "ebx"):
            return  # Me = Me And Not 1 (prologue)
        if mn == "and" and isinstance(b, Const) and b.value == 1 and self.prologue:
            st.regs.pop(r, None)
            return
        if r == "eax" and mn == "mov" and parts[0] == "esp":
            return
        if not isinstance(a, Expr) or (len(parts) > 1 and not isinstance(b, Expr)) and mn not in ("inc", "dec",
                                                                                                 "neg", "not"):
            if not (isinstance(a, Addr) and mn in ("add", "sub") and isinstance(b, Const)):
                st.regs.pop(r, None)
                return
        if isinstance(a, Addr) and isinstance(b, Const) and isinstance(b.value, int):
            st.regs[r] = Addr(a.off + (b.value if mn == "add" else -b.value))
            return
        a, b = self.value(a), self.value(b) if b is not None else None
        if mn == "add":
            st.regs[r] = Bin("+", a, b)
        elif mn == "sub":
            st.regs[r] = Bin("-", a, b)
        elif mn == "imul":
            if len(parts) == 3:
                c = self.read(st, parts[2])
                st.regs[r] = Bin("*", self.value(b), self.value(c))
            else:
                st.regs[r] = Bin("*", a, b)
        elif mn == "inc":
            # -1/0 + 1 = 0/1: the opposite truth value (sbb r, r / inc r)
            st.regs[r] = negate(a) if _is_bool(a) else Bin("+", a, Const(1))
        elif mn == "dec":
            st.regs[r] = Bin("-", a, Const(1))
        elif mn == "neg":
            st.regs[r] = Un("-", a)
        elif mn == "not":
            st.regs[r] = Un("Not", a)
        elif mn == "and":
            st.regs[r] = Bin("And", a, b)
        elif mn == "or":
            if isinstance(b, Const) and b.value == -1:
                st.regs[r] = Const(-1)
            else:
                st.regs[r] = Bin("Or", a, b)
        elif mn == "xor":
            st.regs[r] = Bin("Xor", a, b)
        elif mn in ("shl", "sar", "shr") and isinstance(b, Const) and isinstance(b.value, int):
            st.regs[r] = Bin("*" if mn == "shl" else "\\", a, Const(1 << b.value))
        else:
            st.regs.pop(r, None)
        st.origin.pop(r, None)

    # ---- conditions --------------------------------------------------------------------
    def condition(self, flags, rel: str) -> Expr:
        if not flags:
            return Name("?")
        if flags[0] == "fpu":
            return self.fpu_condition(flags, rel)
        _, a, b = flags
        a = self.value(a) if a is not None else Name("?")
        b = self.value(b) if b is not None else Name("?")
        sa = strip(a)
        if isinstance(sa, Call) and sa.func == "__StrCmp" and is_zero(b):
            return _compare(sa.args[0], rel, sa.args[1])
        if is_zero(b) and _is_bool(a):
            if rel in ("=",):
                return negate(a)
            if rel in ("<>", "<"):
                return a
        if isinstance(strip(b), Const) and strip(b).value == -1 and _is_bool_name(a):
            b = Const(True)
        return _compare(a, rel, b)

    def fpu_condition(self, flags, rel: str) -> Expr:
        _, fl, mask = flags
        a, b = (fl.a, fl.b) if isinstance(fl, FpuFlags) else (None, None)
        a = a if isinstance(a, Expr) else Name("?")
        b = b if isinstance(b, Expr) else Name("?")
        # fcom sets C0 (0x01) when st0 < src and C3 (0x40) when equal
        zero = rel == "="  # je: none of the mask bits set
        if mask == 0x41:
            return _compare(a, ">" if zero else "<=", b)
        if mask == 0x01:
            return _compare(a, ">=" if zero else "<", b)
        if mask == 0x40:
            return _compare(a, "<>" if zero else "=", b)
        if mask == 0x05:
            return _compare(a, ">=" if zero else "<", b)
        if mask == 0x44:
            return _compare(a, "<>" if zero else "=", b)
        return Name("?")

    def selector(self, st: _State, ln: Line) -> tuple[Expr, int]:
        """``jmp [reg*4 + table]``: the Select Case expression and the value of entry 0."""
        m = re.match(r"^dword ptr \[(e\w\w)\*4", ln.operands)
        v = st.regs.get(m.group(1)) if m else None
        if not isinstance(v, Expr):
            return Name("?"), 0
        p = peek(v)
        if isinstance(p, Bin) and p.op in ("+", "-") and isinstance(peek(p.b), Const) \
                and isinstance(peek(p.b).value, int):
            k = peek(p.b).value
            return p.a, (k if p.op == "-" else -k)
        return v, 0

    def branch(self, st: _State, mn: str) -> Expr | None:
        if mn in ("jo", "jno", "jp", "jnp", "jpe", "jpo"):
            return None
        if st.flags and st.flags[0] == "fpexc":
            return None
        rel = _JCC.get(mn)
        if rel is None:
            return Name("?")
        return self.condition(st.flags, rel)

    # ---- FPU ---------------------------------------------------------------------------
    def fpu_operand(self, st: _State, op: str) -> Expr:
        m = self.parse_mem(op)
        if m is None:
            mm = re.match(r"^st\((\d)\)$", op)
            if mm and int(mm.group(1)) < len(st.fpu):
                return st.fpu[-1 - int(mm.group(1))]
            return Name("?")
        if m[0] == "ebp":
            return self.value(self.read_slot(st, m[1]))
        if m[0] == "abs":
            try:
                if m[2] == 8:
                    v = struct.unpack("<d", self.img.read(m[1], 8))[0]
                elif m[2] == 4 and op.startswith("dword"):
                    v = struct.unpack("<f", self.img.read(m[1], 4))[0]
                elif m[2] == 2:
                    v = struct.unpack("<h", self.img.read(m[1], 2))[0]
                else:
                    v = struct.unpack("<f", self.img.read(m[1], 4))[0]
                return Const(float(v))
            except PEError:
                return Name(f"g_{m[1]:X}")
        if m[0] == "reg":
            v = self.deref(st, st.regs.get(m[1]), m[2], m[3])
            return self.value(v) if isinstance(v, Expr) else Name("?")
        return Name("?")

    def fpu(self, st: _State, blk: Block, mn: str, parts: list[str]) -> None:
        f = st.fpu
        if mn in ("fld", "fild"):
            f.append(self.fpu_operand(st, parts[0]))
        elif mn == "fld1":
            f.append(Const(1))
        elif mn == "fldz":
            f.append(Const(0))
        elif mn in ("fstp", "fst", "fistp", "fist"):
            v = f[-1] if f else Name("?")
            if mn in ("fstp", "fistp") and f:
                f.pop()
            m = self.parse_mem(parts[0]) if parts else None
            if m and m[0] == "ebp":
                self.write_slot(st, blk, m[1], v, m[2])
            elif m and m[0] == "reg" and m[1] == "esp" and m[2] == 0 and st.stack:
                st.stack[-1] = (st.stack[-1][0], v)  # a Single/Double argument
        elif mn in ("fadd", "fsub", "fmul", "fdiv", "fsubr", "fdivr", "faddp", "fsubp", "fmulp", "fdivp",
                    "fsubrp", "fdivrp", "fiadd", "fisub", "fimul", "fidiv"):
            base = mn.rstrip("p").replace("fi", "f")
            op = {"fadd": "+", "fsub": "-", "fmul": "*", "fdiv": "/", "fsubr": "-", "fdivr": "/"}[base]
            rev = base in ("fsubr", "fdivr")
            if len(parts) == 2:  # fxxx st(i), st(0) or st(0), st(i)
                a = self.fpu_operand(st, parts[0])
                b = self.fpu_operand(st, parts[1])
                if mn.endswith("p") and f:
                    f.pop()
                    if f:
                        f[-1] = Bin(op, b, a) if not rev else Bin(op, a, b)
                elif f:
                    f[-1] = Bin(op, a, b) if not rev else Bin(op, b, a)
            elif parts and parts[0]:
                b = self.fpu_operand(st, parts[0])
                if f:
                    f[-1] = Bin(op, f[-1], b) if not rev else Bin(op, b, f[-1])
            elif len(f) >= 2:
                b = f.pop()
                f[-1] = Bin(op, f[-1], b) if not rev else Bin(op, b, f[-1])
        elif mn == "fchs" and f:
            f[-1] = Un("-", f[-1])
        elif mn in ("fcom", "fcomp", "fcompp", "fucom", "fucomp", "fucompp", "ficom", "ficomp"):
            a = f[-1] if f else Name("?")
            b = self.fpu_operand(st, parts[0]) if parts and parts[0] else (f[-2] if len(f) > 1 else Name("?"))
            st.flags = ("fcom", a, b)
            if mn.endswith("pp"):
                del f[-2:]
            elif mn.endswith("p") and f:
                f.pop()
        elif mn == "fxch" and len(f) >= 2:
            f[-1], f[-2] = f[-2], f[-1]
        elif mn in ("fnclex", "fwait", "fninit"):
            pass
        elif mn == "fistp" and f:
            f.pop()

    # ---- calls -------------------------------------------------------------------------
    def pop_args(self, st: _State, n: int) -> list:
        """The top ``n`` pushed values, first parameter first."""
        out = []
        for _ in range(n):
            out.append(st.stack.pop()[1] if st.stack else None)
        return out

    def call(self, st: _State, blk: Block, ln: Line, op: str) -> None:
        tgt = self.read(st, op) if not op.startswith("0x") else None
        name = None
        if isinstance(tgt, Import):
            name = tgt.name
        elif ln.comment and not op.startswith("dword ptr [e"):
            name = ln.comment
        info = self.notes.get(ln.address)
        if info is not None and info.invoke == "runtime":
            name, info = info.member, None
        if name == "__vbaChkstk" and not self.prologue:
            self.arith(st, blk, "sub", ["esp", "eax"])  # stack room for Variants passed by value
            return
        if name and name not in ("?",) and not (info is not None and info.invoke not in ("runtime",)):
            self.prologue = False if name not in ("__vbaChkstk",) else self.prologue
            self.runtime_call(st, blk, name)
            return
        if info is not None:
            if info.invoke != "control" and not (info.member in ("AddRef", "Release", "QueryInterface")):
                self.prologue = False
            self.object_call(st, blk, info)
            return
        # unknown call: take this call's pushes
        if re.match(r"^dword ptr \[e\w\w \+ [48]\]$", op):  # AddRef / Release
            st.stack = [(g, v) for g, v in st.stack if g != st.gen]
            st.regs.pop("eax", None)
            return
        args = [v for g, v in st.stack if g == st.gen]
        st.stack = [(g, v) for g, v in st.stack if g != st.gen]
        st.regs.pop("eax", None)
        if not self.prologue:
            target = op if op.startswith("0x") else f"[{op}]"
            blk.stmts.append(Stmt("raw", text=f"' call {target}"))
            st.regs["eax"] = Name("?")
        del args

    def object_call(self, st: _State, blk: Block, info) -> None:
        count = None  # how many values the call takes from the stack, when known
        if info.procedure is not None:
            sig = self.signature_of(info.procedure)
            if sig is not None:
                count = (1 if sig.has_me else 0) + len(sig.params) + \
                    (1 if sig.is_function and not sig.eax_return else 0)
        elif info.nargs is not None:
            count = 1 + info.nargs  # the interface gives the parameters
        elif info.invoke in ("get", "let", "set", "control"):
            count = 2 if info.invoke != "control" else 1
            if info.invoke != "control":
                count += INDEXED.get(info.member, 0)  # an indexed property: List(i), Selected(i)
        if count is not None and count <= len(st.stack):
            params = self.pop_args(st, count)  # this, then the arguments in order
        else:
            mine = [v for g, v in st.stack if g == st.gen]
            st.stack = [(g, v) for g, v in st.stack if g != st.gen]
            params = list(reversed(mine))
        callee = self.signature_of(info.procedure) if info.procedure is not None else None
        args = params if callee is not None and not callee.has_me and count is not None else params[1:]
        st.regs.pop("eax", None)
        if info.invoke == "control":
            st.regs["eax"] = Name(info.text)
            return
        if info.member in ("AddRef", "Release", "QueryInterface"):
            return
        obj = None if info.target in ("Global", "") else Name(info.target)
        if info.target == "?" and params:
            obj = self.deref_value(st, params[0]) or obj  # the object expression itself (p1, ...)
        if "(?)" in info.target and params:
            item = self._array_item(params[0])  # Text1(Index).SetFocus: the element's real index
            if item is not None:
                obj = item
        if info.procedure is not None:
            sig = self.signature_of(info.procedure)
            vals = args
            out = None
            if sig is not None and sig.is_function and not sig.eax_return and vals:
                out, vals = vals[-1], vals[:-1]
            if sig is not None and len(vals) > len(sig.params):
                vals = vals[:len(sig.params)]
            argx = [self.deref_value(st, a) for a in vals]
            target = info.procedure.name if info.target == "Me" else f"{info.target}.{info.procedure.name}"
            expr = Call(target, argx)
            if sig is not None and sig.is_function and sig.eax_return:
                st.regs["eax"] = self.result(st, blk, expr)  # Set rs = OpenRs(sql)
            elif out is not None:
                self.write_var(st, blk, out, expr)
            else:
                blk.stmts.append(Stmt("expr", value=Call("Call " + target, argx)))
            return
        if info.invoke == "get":
            expr = Member(obj, info.member, self.member_args(st, args[:-1]), effect=False)
            out = args[-1] if args else None
            if isinstance(out, Addr):
                if out.off in st.var or True:
                    d = self.new_def(("slot", out.off), expr, self.slot_label(out.off))
                    blk.writes.add(out.off)
                    self.slot_defs[out.off] = self.slot_defs.get(out.off, 0) + 1
                    blk.stmts.append(Stmt("def", d))
                    st.mem[out.off] = Ref(d)
                    st.var[out.off] = Ref(d)
            else:
                st.regs["eax"] = self.result(st, blk, expr)
            return
        if info.invoke in ("let", "set"):
            idx = self.member_args(st, args[:-1]) if len(args) > 1 else []
            value = self.value(args[-1]) if args else Name("?")
            if isinstance(args[-1] if args else None, _StackVar):
                value = self.variant(st, args[-1])
            target = Member(obj, info.member, idx)
            if info.member in BOOLEAN_PROPS and isinstance(strip(value), Const) and strip(value).value in (0, -1):
                value = Const(strip(value).value == -1)
            blk.stmts.append(Stmt("assign", target=target, value=value, is_set=info.invoke == "set"))
            return
        # method or unknown member
        name = info.member or info.text.split(".")[-1]
        if info.retval and args and isinstance(args[-1], Addr):
            out = args[-1]  # x = obj.Method(...): the result is written through the last parameter
            expr = Member(obj, name, self.member_args(st, args[:-1]))
            d = self.new_def(("slot", out.off), expr, self.slot_label(out.off))
            blk.writes.add(out.off)
            self.slot_defs[out.off] = self.slot_defs.get(out.off, 0) + 1
            blk.stmts.append(Stmt("def", d))
            st.mem[out.off] = Ref(d)
            st.var[out.off] = Ref(d)
            return
        blk.stmts.append(Stmt("expr", value=Member(obj, name, self.member_args(st, args))))

    @staticmethod
    def _array_item(v) -> Expr | None:
        """The ``Text1(i)`` expression a value holds, if it is a control array element."""
        e = v
        while isinstance(e, Ref):
            if isinstance(e.d.expr, Member) and not e.d.expr.name and e.d.expr.obj is not None:
                return e.d.expr
            e = e.d.expr if isinstance(e.d.expr, Ref) else None
        if isinstance(e, Member) and not e.name and e.obj is not None:
            return e
        return None

    def member_args(self, st: _State, args: list) -> list[Expr]:
        """Arguments of a COM member call; omitted optional arguments are left empty."""
        argx = []
        for a in args:
            if isinstance(a, _StackVar) or (isinstance(a, Addr) and self.is_variant(st, a)):
                argx.append(self.variant(st, a))
            else:
                v = self.deref_value(st, a)
                if isinstance(peek(v), Const) and isinstance(peek(v).value, int) and peek(v).value > 0x400000:
                    v = self.str_arg(v)  # a String literal passed by address
                argx.append(v)
        while argx and argx[-1] is None:
            argx.pop()
        return [x if x is not None else Name("") for x in argx]

    def runtime_call(self, st: _State, blk: Block, name: str) -> None:
        f = runtime.lookup(name)
        if f is None and name in _KNOWN:
            f = _KNOWN[name]
        regs = st.regs
        ecx, edx = regs.get("ecx"), regs.get("edx")
        regs.pop("eax", None)
        if f is None:
            mine = [v for g, v in st.stack if g == st.gen]
            st.stack = [(g, v) for g, v in st.stack if g != st.gen]
            if not name.startswith("#") and not name.startswith("_adj"):
                blk.stmts.append(Stmt("expr", value=Call(name, [self.value(v) for v in reversed(mine)])))
            return
        n_stack = len(f.stack_params)
        if f.variadic:
            fixed = self.pop_args(st, n_stack)
            count = fixed[-1] if fixed else None
            extra_n = strip(count).value if isinstance(count, Expr) and isinstance(strip(count), Const) else 0
            extra = self.pop_args(st, extra_n if isinstance(extra_n, int) and 0 <= extra_n < 64 else 0)
            args = fixed + extra
        else:
            args = self.pop_args(st, n_stack)
        if f.conv == "fastcall":
            args = [ecx, edx][:max(len(f.params), 0)] + args
        self.runtime_semantics(st, blk, name, f, args, ecx, edx)

    def runtime_semantics(self, st, blk, name, f, args, ecx, edx) -> None:
        regs = st.regs
        if name in _IGNORE:
            return
        if name in _FREE:
            if isinstance(ecx, Addr):
                self.freed_in_body.add(ecx.off)
                st.mem.pop(ecx.off, None)
                st.var.pop(ecx.off, None)
            return
        if name in _FREE_LIST:
            for a in args[1:]:
                if isinstance(a, Addr):
                    self.freed_in_body.add(a.off)
                    st.mem.pop(a.off, None)
                    st.var.pop(a.off, None)
            return
        if name == "__vbaNew" and args:
            # New <class>: the argument is the class's ObjectInfo
            a = strip(args[0]) if isinstance(args[0], Expr) else None
            cls = self.class_names.get(a.value) if isinstance(a, Const) and isinstance(a.value, int) else None
            regs["eax"] = Name(f"New {cls}") if cls else Call("New", [args[0]])
            return
        if name == "__vbaCastObj" and len(args) >= 1:
            v = self.value(args[0])
            regs["eax"] = Name("Nothing") if isinstance(strip(v), Const) and strip(v).value == 0 else v
            return
        if name in ("__vbaStrMove", "__vbaStrCopy", "__vbaObjSet", "__vbaObjSetAddref", "__vbaStrVarMove") and \
                name != "__vbaStrVarMove":
            if name.startswith("__vbaObjSet"):
                dst, src = args[0], args[1]
            else:
                dst, src = ecx, edx
            src = self.str_arg(src) if name == "__vbaStrCopy" else self.value(src)
            if isinstance(dst, Addr):
                self.write_slot(st, blk, dst.off, src)
                if name.startswith("__vbaObjSet") and blk.stmts and blk.stmts[-1].kind == "def":
                    blk.stmts[-1].is_set = True
                regs["eax"] = st.mem[dst.off]
            else:
                s = strip(dst) if isinstance(dst, Expr) else None
                if isinstance(dst, FieldAddr):
                    s = Name(dst.name)
                if isinstance(s, Name) and (s.text in self.params or isinstance(dst, FieldAddr)):
                    blk.stmts.append(Stmt("assign", target=s, value=src, is_set=name.startswith("__vbaObjSet")))
                regs["eax"] = src
            return
        if name in ("__vbaVarMove", "__vbaVarCopy", "__vbaVarDup", "__vbaVarZero", "__vbaVargVarMove",
                    "__vbaVargVarCopy"):
            src = self.variant(st, edx) if name != "__vbaVarZero" else Name("Empty")
            if isinstance(ecx, Addr):
                if ecx.off in (self.ret_slot,) or ecx.off >= 0xC:
                    pass
                self.write_var(st, blk, ecx, src if src is not None else Name("Empty"))
            else:
                s = strip(ecx) if isinstance(ecx, Expr) else None
                if isinstance(ecx, FieldAddr):
                    s = Name(ecx.name)
                if isinstance(s, Name) and (s.text in self.params or isinstance(ecx, FieldAddr)):
                    blk.stmts.append(Stmt("assign", target=s, value=src or Name("Empty")))
            regs["eax"] = ecx
            return
        if name in ("__vbaVarVargNofree", "__vbaVargVar"):
            regs["eax"] = edx if edx is not None else ecx  # the (ByRef) Variant argument itself
            return
        if name == "__vbaOnError":
            n = strip(args[0]) if args and isinstance(args[0], Expr) else None
            v = n.value if isinstance(n, Const) else None
            if v == -1:
                text = "On Error Resume Next"
            elif v == 0:
                text = "On Error GoTo 0"
            elif isinstance(v, int):
                text = f"On Error GoTo ErrHandler{v if v != 1 else ''}"
            else:
                text = "On Error GoTo ErrHandler"
            blk.stmts.append(Stmt("raw", text=text))
            return
        if name == "__vbaEnd":
            blk.stmts.append(Stmt("raw", text="End"))
            return
        if name in ("__vbaResume",):
            blk.stmts.append(Stmt("raw", text="Resume"))
            return
        if name == "__vbaErrorOverflow":
            return
        m = re.match(r"^__vba(Var|Str)(\w+)$", name)
        if m and m.group(2) in _VAR_BINOP:
            op = _VAR_BINOP[m.group(2)]
            if m.group(1) == "Var" and m.group(2).startswith("Tst"):  # right operand pushed last
                a, b = self.variant(st, args[1]), self.variant(st, args[0])
                regs["eax"] = Bin(op, a or Name("?"), b or Name("?"))
            elif m.group(1) == "Var":
                a, b = self.variant(st, args[2]), self.variant(st, args[1])
                self.write_var(st, blk, args[0], Bin(op, a or Name("?"), b or Name("?")))
                regs["eax"] = args[0]
            else:  # __vbaStrCat: the left operand is pushed first
                regs["eax"] = self.result(st, blk, Bin(op, self.str_arg(args[1]), self.str_arg(args[0])))
            return
        if name in ("__vbaStrCmp", "__vbaStrComp"):
            a, b = (args[1], args[0]) if name == "__vbaStrCmp" else (args[2], args[1])
            regs["eax"] = Call("__StrCmp", [self.str_arg(a), self.str_arg(b)], effect=False)
            return
        if name in ("__vbaVarNot", "__vbaVarNeg", "__vbaVarAbs", "__vbaVarInt", "__vbaVarFix"):
            v = self.variant(st, args[1]) or Name("?")
            e = {"__vbaVarNot": Un("Not", v), "__vbaVarNeg": Un("-", v), "__vbaVarAbs": Call("Abs", [v], False),
                 "__vbaVarInt": Call("Int", [v], False), "__vbaVarFix": Call("Fix", [v], False)}[name]
            self.write_var(st, blk, args[0], e)
            regs["eax"] = args[0]
            return
        if name in ("__vbaLenBstr", "__vbaLenBstrB"):
            regs["eax"] = Call("Len", [self.value(args[0])], False)
            return
        if name == "__vbaLenVar":
            self.write_var(st, blk, args[0], Call("Len", [self.variant(st, args[1]) or Name("?")], False))
            regs["eax"] = args[0]
            return
        if name == "__vbaInStr":
            # pushed: start, string to search, text to find, compare mode
            mode, search, src, start = args[0], args[1], args[2], args[3]
            a = [self.str_arg(src), self.str_arg(search)]
            mode_v = strip(self.value(mode))
            text_mode = not (isinstance(mode_v, Const) and mode_v.value == 0)
            if text_mode or not (isinstance(strip(self.value(start)), Const) and strip(self.value(start)).value == 1):
                a.insert(0, self.value(start))
            if text_mode:
                a.append(Name("vbTextCompare") if isinstance(mode_v, Const) and mode_v.value == 1 else self.value(mode))
            regs["eax"] = Call("InStr", a, False)
            return
        if name in ("__vbaObjVar", "__vbaObjVarAddref"):
            regs["eax"] = self.variant(st, args[0]) or Name("?")
            return
        if name in ("__vbaLateMemCall", "__vbaLateIdCall", "__vbaLateMemCallLd", "__vbaVarLateMemCallLd",
                    "__vbaLateMemCallSt", "__vbaLateMemSt", "__vbaVarLateMemSt", "__vbaLateMemNamedCall"):
            self.late_call(st, blk, name, args)
            return
        if name in ("__vbaFPInt",):
            if st.fpu:
                st.fpu[-1] = Call("Int", [st.fpu[-1]], False)
            return
        if name in ("__vbaFpI4", "__vbaFpI2", "__vbaR8IntI2", "__vbaR8IntI4", "__vbaFpUI1", "__vbaFpR4",
                    "__vbaFpR8"):
            v = st.fpu.pop() if st.fpu else Name("?")
            if name in ("__vbaR8IntI2", "__vbaR8IntI4"):
                v = Call("Int", [v], False)
            regs["eax"] = v
            return
        if re.match(r"^__vba(I2|I4|UI1|R4|R8|Bool|Str|Cy|Date|Var)(I2|I4|UI1|R4|R8|Bool|Str|Var|VarVal|VarMove|"
                    r"VarCopy|Cy|Date|VarNull|Obj|ErrVar)$", name):
            src = args[-1] if args else None
            if src is not None and (name.endswith("Var") or name.endswith("VarNull") or name.endswith("VarMove")
                                    or name.endswith("VarVal") or name.endswith("VarCopy")):
                v = self.variant(st, src) or Name("?")
            else:
                v = self.value(src)
            if f.ret in ("double", "float"):
                st.fpu.append(v)
            elif name.startswith("__vbaStrVarVal") and isinstance(args[0], Addr):
                self.write_slot(st, blk, args[0].off, v)
                regs["eax"] = st.mem[args[0].off]
            else:
                regs["eax"] = v
            return
        if name.startswith("rtc") or name in ("GetMem2", "GetMem4", "PutMem2", "PutMem4", "GetMemStr",
                                              "PutMemStr"):
            self.rtc_call(st, blk, name, f, args)
            return
        # anything else: show the call
        regs["eax"] = self.result(st, blk, Call(name, [self.value(a) for a in args]))

    def rtc_call(self, st, blk, name, f, args) -> None:
        vb = RTC_NAMES.get(name, name[3:] if name.startswith("rtc") else name)
        params = list(f.params)
        out = None
        vals = []
        for (ptype, pname), a in zip(params, args):
            if out is None and pname in _RESULT_PARAMS and ptype in ("VariantPtr", "BstrPtr") and not vals:
                out = a
                continue
            if ptype == "VariantPtr":
                vals.append(self.variant(st, a))
            elif ptype == "Bstr":
                vals.append(self.str_arg(a))
            else:
                vals.append(self.value(a))
        while vals and (vals[-1] is None or (name.startswith("rtcCreateObject") and is_zero(vals[-1]))):
            vals.pop()
        vals = [v if v is not None else Name("") for v in vals]
        if vb == "MsgBox" and len(vals) > 1 and isinstance(strip(vals[1]), Const) \
                and isinstance(strip(vals[1]).value, int) and not isinstance(strip(vals[1]).value, bool):
            style = constants.msgbox_style(strip(vals[1]).value)
            if style:
                vals[1] = Name(style)
        expr = Call(vb, vals, effect=vb not in _PURE_RTC)
        if out is not None:
            self.write_var(st, blk, out, expr)
            st.regs["eax"] = out
        elif f.ret in ("float", "double"):
            if vb == "Rnd" and not vals:
                expr = Call("Rnd", [], effect=False)
                expr.effect = False
            st.fpu.append(expr)
        elif f.ret == "void":
            blk.stmts.append(Stmt("expr", value=expr))
        else:
            st.regs["eax"] = self.result(st, blk, expr)

    def late_call(self, st, blk, name, args) -> None:
        def wide(a):
            v = strip(a) if isinstance(a, Expr) else None
            if isinstance(v, Const) and isinstance(v.value, int):
                try:
                    raw = self.img.read(v.value, 128)
                    end = 0
                    while end + 1 < len(raw) and raw[end:end + 2] != b"\0\0":
                        end += 2
                    return raw[:end].decode("utf-16-le", errors="replace")
                except PEError:
                    return "?"
            if isinstance(v, Const) and isinstance(v.value, str):
                return v.value
            return "?"

        if name in ("__vbaLateMemCall", "__vbaLateIdCall", "__vbaLateMemSt", "__vbaLateMemCallSt"):
            obj, member, rest = args[0], wide(args[1]), args[3:] if len(args) > 3 else []
            target = self.value(obj)
            vals = [self.variant(st, a) if isinstance(a, _StackVar) else self.value(a) for a in rest][::-1]
            if name in ("__vbaLateMemSt",):
                blk.stmts.append(Stmt("assign", target=Member(target, member), value=vals[0] if vals else Name("?")))
            else:
                blk.stmts.append(Stmt("expr", value=Member(target, member, [v or Name("?") for v in vals])))
            return
        # ...Ld: result Variant, object Variant, name, argc, args
        out, obj, member = args[0], args[1], wide(args[2])
        rest = args[4:] if len(args) > 4 else []
        target = self.variant(st, obj) if isinstance(obj, Addr) else self.value(obj)
        vals = [self.variant(st, a) if isinstance(a, _StackVar) else self.value(a) for a in rest][::-1]
        self.write_var(st, blk, out, Member(target, member, [v or Name("?") for v in vals]))
        st.regs["eax"] = out


# Properties that take an index: List(i), Selected(i), ...
INDEXED = {"": 1, "GetText": 1, "List": 1, "Selected": 1, "ItemData": 1, "TextMatrix": 2, "ColWidth": 1, "RowHeight": 1,
           "ListImages": 1, "Panels": 1, "Buttons": 1, "Nodes": 1, "ListItems": 1, "ColumnHeaders": 1}

_KNOWN = {
    "__vbaHresultCheckObj": runtime.RuntimeFunc("__vbaHresultCheckObj", 0, "stdcall", "Hresult", False,
                                                (("Hresult", "hr"), ("VoidPtr", "obj"), ("GuidPtr", "iid"),
                                                 ("int32", "offset"))),
    "__vbaNew2": runtime.RuntimeFunc("__vbaNew2", 0, "stdcall", "void", False,
                                     (("VoidPtr", "desc"), ("VoidPtr", "pvar"))),
}


def _is_me(v) -> bool:
    p = peek(v) if isinstance(v, Expr) else None
    return isinstance(p, Name) and p.text == "Me"


def _field_name(off: int) -> str:
    return f"m_{off:X}"


def _const_int(v):
    p = peek(v) if isinstance(v, Expr) else None
    if isinstance(p, Const) and isinstance(p.value, int) and not isinstance(p.value, bool):
        return p.value - (1 << 32) if p.value >= 0x80000000 else p.value
    return None


def _bool_const(v):
    """True/False for a constant 1/-1/0 (a VB boolean being built), else None."""
    p = peek(v) if isinstance(v, Expr) else None
    if isinstance(p, Const) and not isinstance(p.value, bool) and p.value in (0, 1, -1):
        return p.value != 0
    return None


def _same(a, b) -> bool:
    if a is b:
        return True
    if a is None or b is None or type(a) is not type(b):
        return False
    if isinstance(a, Import):
        return a.name == b.name
    if isinstance(a, Addr):
        return a.off == b.off
    if isinstance(a, Const):
        return a.value == b.value and type(a.value) is type(b.value)
    if isinstance(a, Name):
        return a.text == b.text
    if isinstance(a, Ref):
        return a.d is b.d
    return False


def _split_ops(ops: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in ops:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out


def is_zero(e) -> bool:
    s = peek(e)
    return isinstance(s, Const) and not isinstance(s.value, bool) and s.value == 0


def _compare(a: Expr, rel: str, b: Expr) -> Expr:
    if isinstance(strip(a), Const) and not isinstance(strip(b), Const):
        a, b, rel = b, a, SWAP[rel]
    pb = strip(b)
    pa = strip(a)
    if isinstance(pa, Name) and isinstance(pb, Const) and isinstance(pb.value, int) and not isinstance(pb.value, bool):
        key = constants.key_name(pa.text, pb.value)
        if key:
            return Bin(rel, a, Name(key))
    if isinstance(pb, Const) and rel in ("=", "<>") and _is_bool(a) and not isinstance(strip(a), Const):
        if pb.value is True or pb.value == -1:
            return a if rel == "=" else negate(a)
        if pb.value is False or pb.value == 0:
            return negate(a) if rel == "=" else a
    return Bin(rel, a, b)


def _is_bool(e: Expr) -> bool:
    s = strip(e)
    if isinstance(s, Bin) and (s.op in COMPARE or (s.op in ("And", "Or", "Xor") and _is_bool(s.a) and _is_bool(s.b))):
        return True
    if isinstance(s, Un) and s.op == "Not":
        return True
    if isinstance(s, Call) and s.func in ("IsNull", "IsNumeric", "IsEmpty", "IsDate", "IsArray", "IsObject",
                                          "IsMissing", "EOF"):
        return True
    if isinstance(s, Const) and isinstance(s.value, bool):
        return True
    return _is_bool_name(e)


def _is_bool_name(e: Expr) -> bool:
    s = strip(e)
    return isinstance(s, Member) and s.name in BOOLEAN_PROPS
