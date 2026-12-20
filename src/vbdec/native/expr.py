"""VB expressions built while lifting native code, rendered with VB precedence."""
from __future__ import annotations

from dataclasses import dataclass, field

# VB operator precedence (higher binds tighter)
PREC = {
    "^": 14, "*": 12, "/": 12, "\\": 11, "Mod": 10, "+": 9, "-": 9, "&": 8,
    "=": 7, "<>": 7, "<": 7, ">": 7, "<=": 7, ">=": 7, "Like": 7, "Is": 7,
    "And": 5, "Or": 4, "Xor": 3, "Eqv": 2, "Imp": 1,
}
COMPARE = {"=", "<>", "<", ">", "<=", ">="}
NEGATE = {"=": "<>", "<>": "=", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
SWAP = {"=": "=", "<>": "<>", "<": ">", ">": "<", "<=": ">=", ">=": "<="}
ATOM = 20


class Expr:
    prec = ATOM
    effect = False  # has side effects (a call)

    def render(self) -> str:
        raise NotImplementedError

    def children(self) -> list["Expr"]:
        return []

    def __str__(self) -> str:
        return self.render()


_CONTROL = {"\r\n": "vbCrLf", "\r": "vbCr", "\n": "vbLf", "\t": "vbTab", "\0": "vbNullChar"}


def _string_literal(text: str) -> str:
    """``"a" & vbCrLf & "b"``: VB string literals cannot hold control characters."""
    parts, cur, i = [], "", 0
    while i < len(text):
        ch = text[i]
        if ord(ch) < 32:
            if cur:
                parts.append('"' + cur.replace('"', '""') + '"')
                cur = ""
            if text.startswith("\r\n", i):
                parts.append(_CONTROL["\r\n"])
                i += 2
                continue
            parts.append(_CONTROL.get(ch, f"Chr({ord(ch)})"))
        else:
            cur += ch
        i += 1
    if cur or not parts:
        parts.append('"' + cur.replace('"', '""') + '"')
    return " & ".join(parts)


@dataclass(eq=False)
class Const(Expr):
    value: object  # int, float, str, bool, None (Nothing), "missing"

    def render(self) -> str:
        v = self.value
        if v is True:
            return "True"
        if v is False:
            return "False"
        if v is None:
            return "Nothing"
        if isinstance(v, str):
            return _string_literal(v)
        if isinstance(v, float):
            return repr(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)
        if isinstance(v, int) and (v > 0xFFFF or v < -0x8000) and v & 0xFFFF0000 not in (0, 0xFFFF0000):
            return f"&H{v & 0xFFFFFFFF:X}"
        return str(v)

    @property
    def prec(self):  # negative numbers need brackets after a binary operator
        return 13 if isinstance(self.value, (int, float)) and not isinstance(self.value, bool) and self.value < 0 \
            else ATOM


@dataclass(eq=False)
class Name(Expr):
    text: str

    def render(self) -> str:
        return self.text


@dataclass(eq=False)
class Addr(Expr):
    """Address of a frame slot (``lea reg, [ebp-x]``)."""
    off: int

    def render(self) -> str:
        return f"VarPtr({slot_name(self.off)})"


@dataclass(eq=False)
class ArgPtr(Expr):
    """A ByRef parameter: the pointer itself."""
    name: str

    def render(self) -> str:
        return f"VarPtr({self.name})"


@dataclass(eq=False)
class Bin(Expr):
    op: str
    a: Expr
    b: Expr

    @property
    def prec(self):
        return PREC.get(self.op, 7)

    @property
    def effect(self):
        return self.a.effect or self.b.effect

    def children(self):
        return [self.a, self.b]

    def render(self) -> str:
        p = self.prec
        left = self.a.render()
        if self.a.prec < p:
            left = f"({left})"
        right = self.b.render()
        if self.b.prec <= p and not (self.op in ("&", "+", "*", "And", "Or") and isinstance(self.b, Bin)
                                     and self.b.op == self.op):
            if self.b.prec < p or self.op in ("-", "/", "\\", "^", "Mod") or self.op in COMPARE:
                right = f"({right})"
        return f"{left} {self.op} {right}"


@dataclass(eq=False)
class Un(Expr):
    op: str  # "Not" or "-"
    a: Expr

    @property
    def prec(self):
        return 6 if self.op == "Not" else 13

    @property
    def effect(self):
        return self.a.effect

    def children(self):
        return [self.a]

    def render(self) -> str:
        inner = self.a.render()
        if self.a.prec < self.prec:
            inner = f"({inner})"
        return f"Not {inner}" if self.op == "Not" else f"-{inner}"


@dataclass(eq=False)
class Call(Expr):
    func: str
    args: list[Expr] = field(default_factory=list)
    effect: bool = True

    def children(self):
        return list(self.args)

    def render(self) -> str:
        return f"{self.func}({', '.join(a.render() for a in self.args)})" if self.args or self.effect \
            else self.func


@dataclass(eq=False)
class Member(Expr):
    """``obj.name`` or ``obj.name(args)``; obj None means a global (App, Clipboard)."""
    obj: Expr | None
    name: str
    args: list[Expr] = field(default_factory=list)
    effect: bool = True

    def children(self):
        return ([self.obj] if self.obj is not None else []) + list(self.args)

    def render(self) -> str:
        if self.obj is not None and not self.name:  # control array element: Text1(i)
            base = self.obj.render()
        else:
            base = f"{self.obj.render()}.{self.name}" if self.obj is not None else self.name
        if self.args:
            base += f"({', '.join(a.render() for a in self.args)})"
        return base


class Def:
    """One value written to a frame slot or produced by a call.

    It is shown inline at its single use, or as ``name = value`` when used more
    than once, or as a statement when unused but with side effects."""

    __slots__ = ("key", "expr", "uses", "inline", "name", "prologue", "pinned")

    def __init__(self, key, expr: Expr, name: str, prologue: bool = False):
        self.key = key
        self.expr = expr
        self.uses = 0
        self.inline = False
        self.name = name
        self.prologue = prologue
        self.pinned = False  # must be printed as an assignment (a real variable)


@dataclass(eq=False)
class Ref(Expr):
    d: Def

    @property
    def prec(self):
        return self.d.expr.prec if self.d.inline else ATOM

    @property
    def effect(self):
        return self.d.expr.effect if self.d.inline else False

    def children(self):
        return [self.d.expr] if self.d.inline else []

    def render(self) -> str:
        return self.d.expr.render() if self.d.inline else self.d.name


def slot_name(off: int) -> str:
    return f"var_{-off:X}" if off < 0 else f"arg_{off:X}"


def strip(e: Expr) -> Expr:
    """Follow inlined references to the expression itself."""
    while isinstance(e, Ref) and e.d.inline:
        e = e.d.expr
    return e


def peek(e):
    """The expression behind any reference (used while lifting, before inlining is decided)."""
    seen = 0
    while isinstance(e, Ref) and seen < 1000:
        e = e.d.expr
        seen += 1
    return e


def _negates_cleanly(e) -> bool:
    s = strip(e)
    if isinstance(s, Bin) and s.op in NEGATE:
        return True
    if isinstance(s, Un) and s.op == "Not":
        return True
    if isinstance(s, Call) and s.func.startswith("Is"):
        return True  # IsNull(x) and friends: Not IsNull(x)
    if isinstance(s, Bin) and s.op in ("And", "Or"):
        return _negates_cleanly(s.a) and _negates_cleanly(s.b)
    return False


def negate(e: Expr) -> Expr:
    s = strip(e)
    if isinstance(s, Bin) and s.op in NEGATE:
        return Bin(NEGATE[s.op], s.a, s.b)
    if isinstance(s, Bin) and s.op in ("And", "Or") and _negates_cleanly(s):
        return Bin("Or" if s.op == "And" else "And", negate(s.a), negate(s.b))
    if isinstance(s, Un) and s.op == "Not":
        return s.a
    if isinstance(s, Const) and isinstance(s.value, bool):
        return Const(not s.value)
    return Un("Not", e)


def is_zero(e: Expr) -> bool:
    s = strip(e)
    return isinstance(s, Const) and s.value in (0, False) and s.value is not None


def walk(e: Expr):
    yield e
    for c in e.children():
        yield from walk(c)
