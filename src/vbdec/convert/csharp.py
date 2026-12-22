"""Translate VB6 source code into C#.

The translator works on VB text, so it serves the decompiler's reconstructed
source as well as real .frm/.bas/.cls files. It aims for C# that compiles and
keeps VB's behaviour where that is cheap:

* VB runtime functions map to .NET (``Len`` -> ``.Length``, ``Mid`` ->
  ``Strings.Mid`` from Microsoft.VisualBasic, ``MsgBox`` -> ``Interaction.MsgBox``).
* Controls map to WinForms (``Caption`` -> ``Text``, CheckBox ``Value`` ->
  ``CheckState``, ``AddItem`` -> ``Items.Add``).
* ``Variant``/``Object`` become ``dynamic`` (late binding, as in VB).
* ``On Error GoTo`` becomes try/catch, ``On Error Resume Next`` wraps each
  statement, and both fill ``Err`` so ``Err.Number`` keeps working.
* Mixed string/number comparisons go through ``Conversion.Val`` like VB's
  implicit conversion.

Anything it cannot translate is kept as a ``// TODO`` comment with the VB line.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .vbparse import ParseError, Parser, parse_expression, split_comment, split_statements, tokenize

INDENT = "    "

VB_TYPES = {
    "INTEGER": "int", "LONG": "int", "BYTE": "byte", "SINGLE": "float", "DOUBLE": "double",
    "CURRENCY": "decimal", "DECIMAL": "decimal", "STRING": "string", "BOOLEAN": "bool",
    "DATE": "DateTime", "VARIANT": "dynamic", "OBJECT": "dynamic", "COLLECTION": "Collection",
}
SUFFIX_TYPES = {"$": "string", "%": "int", "&": "int", "!": "float", "#": "double", "@": "decimal"}
DEFAULTS = {
    "int": "0", "byte": "0", "float": "0", "double": "0", "decimal": "0", "string": '""',
    "bool": "false", "DateTime": "DateTime.FromOADate(0)", "dynamic": "null", "object": "null",
}
NUMERIC = {"int", "byte", "float", "double", "decimal"}
CONVERT_TO = {
    "int": "Convert.ToInt32", "byte": "Convert.ToByte", "float": "Convert.ToSingle",
    "double": "Convert.ToDouble", "decimal": "Convert.ToDecimal", "string": "Convert.ToString",
    "bool": "Convert.ToBoolean", "DateTime": "Convert.ToDateTime",
}

# VB control -> WinForms class
WINFORMS = {
    "CommandButton": "Button", "Label": "Label", "TextBox": "TextBox", "CheckBox": "CheckBox",
    "OptionButton": "RadioButton", "Frame": "GroupBox", "ComboBox": "ComboBox",
    "ListBox": "ListBox", "HScrollBar": "HScrollBar", "VScrollBar": "VScrollBar",
    "Timer": "System.Windows.Forms.Timer", "PictureBox": "PictureBox", "Image": "PictureBox",
    "Menu": "ToolStripMenuItem", "DriveListBox": "ComboBox", "DirListBox": "ListBox",
    "FileListBox": "ListBox", "Form": "Form", "MDIForm": "Form",
}

CONSTANTS = {
    "vbcrlf": ('"\\r\\n"', "string"), "vbnewline": ('"\\r\\n"', "string"), "vbcr": ('"\\r"', "string"),
    "vblf": ('"\\n"', "string"), "vbtab": ('"\\t"', "string"), "vbnullstring": ('""', "string"),
    "vbnullchar": ('"\\0"', "string"), "vbback": ('"\\b"', "string"),
    "vbokonly": ("MsgBoxStyle.OkOnly", "MsgBoxStyle"), "vbokcancel": ("MsgBoxStyle.OkCancel", "MsgBoxStyle"),
    "vbabortretryignore": ("MsgBoxStyle.AbortRetryIgnore", "MsgBoxStyle"),
    "vbyesnocancel": ("MsgBoxStyle.YesNoCancel", "MsgBoxStyle"), "vbyesno": ("MsgBoxStyle.YesNo", "MsgBoxStyle"),
    "vbretrycancel": ("MsgBoxStyle.RetryCancel", "MsgBoxStyle"), "vbcritical": ("MsgBoxStyle.Critical", "MsgBoxStyle"),
    "vbquestion": ("MsgBoxStyle.Question", "MsgBoxStyle"), "vbexclamation": ("MsgBoxStyle.Exclamation", "MsgBoxStyle"),
    "vbinformation": ("MsgBoxStyle.Information", "MsgBoxStyle"),
    "vbdefaultbutton1": ("MsgBoxStyle.DefaultButton1", "MsgBoxStyle"),
    "vbdefaultbutton2": ("MsgBoxStyle.DefaultButton2", "MsgBoxStyle"),
    "vbdefaultbutton3": ("MsgBoxStyle.DefaultButton3", "MsgBoxStyle"),
    "vbsystemmodal": ("MsgBoxStyle.SystemModal", "MsgBoxStyle"),
    "vbok": ("MsgBoxResult.Ok", "MsgBoxResult"), "vbcancel": ("MsgBoxResult.Cancel", "MsgBoxResult"),
    "vbabort": ("MsgBoxResult.Abort", "MsgBoxResult"), "vbretry": ("MsgBoxResult.Retry", "MsgBoxResult"),
    "vbignore": ("MsgBoxResult.Ignore", "MsgBoxResult"), "vbyes": ("MsgBoxResult.Yes", "MsgBoxResult"),
    "vbno": ("MsgBoxResult.No", "MsgBoxResult"),
    "vbchecked": ("1", "int"), "vbunchecked": ("0", "int"), "vbgrayed": ("2", "int"),
    "vbmodal": ("1", "int"), "vbmodeless": ("0", "int"),
    "vbblack": ("0x0", "int"), "vbred": ("0xFF", "int"), "vbgreen": ("0xFF00", "int"),
    "vbyellow": ("0xFFFF", "int"), "vbblue": ("0xFF0000", "int"), "vbmagenta": ("0xFF00FF", "int"),
    "vbcyan": ("0xFFFF00", "int"), "vbwhite": ("0xFFFFFF", "int"),
    "vbbinarycompare": ("CompareMethod.Binary", "CompareMethod"),
    "vbtextcompare": ("CompareMethod.Text", "CompareMethod"),
}
_KEYS = {
    "back": "Back", "tab": "Tab", "return": "Return", "escape": "Escape", "space": "Space",
    "delete": "Delete", "insert": "Insert", "home": "Home", "end": "End", "left": "Left",
    "right": "Right", "up": "Up", "down": "Down", "pageup": "PageUp", "pagedown": "PageDown",
    "shift": "ShiftKey", "control": "ControlKey", "menu": "Menu", "pause": "Pause",
    "capital": "Capital", "clear": "Clear", "print": "Print", "snapshot": "Snapshot",
    "multiply": "Multiply", "add": "Add", "subtract": "Subtract", "divide": "Divide",
    "decimal": "Decimal", "separator": "Separator", "numlock": "NumLock", "scrolllock": "Scroll",
}


def _key_constant(name: str) -> str | None:
    m = re.fullmatch(r"vbkey(\w+)", name.lower())
    if not m:
        return None
    k = m.group(1)
    if k in _KEYS:
        return f"(int)Keys.{_KEYS[k]}"
    if re.fullmatch(r"[a-z]", k):
        return f"(int)Keys.{k.upper()}"
    if re.fullmatch(r"\d", k):
        return f"(int)Keys.D{k}"
    if re.fullmatch(r"f\d{1,2}", k):
        return f"(int)Keys.{k.upper()}"
    if re.fullmatch(r"numpad\d", k):
        return f"(int)Keys.NumPad{k[-1]}"
    return None


def cs_string(s: str) -> str:
    out = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 32 or ord(ch) > 126:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def map_type(vb: str | None) -> str:
    if not vb:
        return "dynamic"
    t = VB_TYPES.get(vb.upper())
    if t:
        return t
    t = vb.split(".")[-1]
    return WINFORMS.get(t, t)


def _base_name(name: str) -> tuple[str, str | None]:
    """``name$`` -> (``name``, ``string``)."""
    if name and name[-1] in SUFFIX_TYPES:
        return name[:-1], SUFFIX_TYPES[name[-1]]
    return name, None


# C# operator precedence (higher binds tighter)
P_ATOM, P_UNARY, P_MUL, P_ADD, P_REL, P_EQ, P_BAND, P_BXOR, P_BOR, P_LAND, P_LOR, P_COND = (
    20, 14, 13, 12, 10, 9, 8, 7, 6, 5, 4, 3)


@dataclass
class Expr:
    text: str
    type: str | None = None  # C# type when known, None = dynamic
    prec: int = P_ATOM

    def at(self, prec: int) -> str:
        return self.text if self.prec >= prec else f"({self.text})"


@dataclass
class Param:
    name: str
    type: str
    byval: bool = False
    optional: bool = False
    default: str | None = None
    paramarray: bool = False
    is_array: bool = False
    ref: bool = False


@dataclass
class ProcInfo:
    name: str
    kind: str  # Sub, Function, Property Get/Let/Set
    access: str
    params: list[Param]
    ret: str | None  # C# return type (None for Sub)
    body: list = field(default_factory=list)  # (code, comment) lines
    header_comment: str | None = None
    static: bool = False
    entry: bool = False  # a module's Sub Main

    @property
    def cs_name(self) -> str:
        if self.kind.startswith("Property"):
            return ("get_" if self.kind.endswith("Get") else "set_") + self.name
        if self.entry:
            return "SubMain"  # Program.Main is the C# entry point and calls it
        return self.name


@dataclass
class Var:
    name: str
    type: str
    kind: str  # local, param, field, const, control, form, proc, module
    is_array: bool = False
    dims: int = 1
    owner: str | None = None  # module that holds a public field/proc


# ---------------------------------------------------------------------------
# Project-wide symbols (forms, modules and their public members)


@dataclass
class ModuleSymbols:
    name: str
    kind: str  # Form, Module, Class
    controls: dict[str, str] = field(default_factory=dict)  # lower name -> VB control type
    control_arrays: set[str] = field(default_factory=set)
    public: dict[str, Var] = field(default_factory=dict)


@dataclass
class ProjectSymbols:
    modules: dict[str, ModuleSymbols] = field(default_factory=dict)

    def forms(self) -> dict[str, ModuleSymbols]:
        return {k: m for k, m in self.modules.items() if m.kind == "Form"}


def form_controls(form) -> tuple[dict[str, str], set[str]]:
    """Control name -> VB type name, from a decoded form tree."""
    ctls: dict[str, str] = {}
    arrays: set[str] = set()
    if form is None:
        return ctls, arrays
    for c in list(form.root.walk())[1:]:
        ctls[c.name.lower()] = c.type_name.split(".")[-1]
        if c.array_index is not None:
            arrays.add(c.name.lower())
    return ctls, arrays


# ---------------------------------------------------------------------------


def logical_lines(text: str) -> list[tuple[str, str | None]]:
    """Join ``_`` continuations; returns (code, comment) pairs."""
    out: list[tuple[str, str | None]] = []
    pending = ""
    for raw in text.replace("\r\n", "\n").split("\n"):
        code, comment = split_comment(raw)
        if code.endswith(" _") or code == "_":
            pending += code[:-1] + " "
            continue
        out.append(((pending + code).strip(), comment))
        pending = ""
    if pending:
        out.append((pending.strip(), None))
    return out


_DECL_RE = re.compile(r"(?i)^(public|private|global|dim|static|friend)\s+(?!sub\b|function\b|property\b|declare\b|const\b|type\b|enum\b|event\b|withevents\b)")
_PROC_RE = re.compile(
    r"(?i)^(?:(public|private|friend)\s+)?(static\s+)?(sub|function|property\s+get|property\s+let|property\s+set)\s+(\w+[$%&!#@]?)\s*(?:\((.*)\))?\s*(?:as\s+([\w.]+)(\(\))?)?\s*$")
_END_PROC_RE = re.compile(r"(?i)^end\s+(sub|function|property)\s*$")
_DECLARE_RE = re.compile(
    r'(?i)^(?:(public|private)\s+)?declare\s+(sub|function)\s+(\w+)\s+lib\s+"([^"]+)"\s*(?:alias\s+"([^"]+)")?\s*(?:\((.*)\))?\s*(?:as\s+(\w+))?\s*$')
_LABEL_RE = re.compile(r"^([A-Za-z_]\w*|\d+):(?!=)\s*(.*)$")
_STMT_KEYWORDS = {"else", "end", "exit", "loop", "next", "wend", "case", "do", "if"}


def parse_params(text: str | None) -> list[Param]:
    params: list[Param] = []
    if not text or not text.strip():
        return params
    depth, cur, parts = 0, "", []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    for part in parts:
        words = part.strip()
        p = Param("", "dynamic")
        while True:
            m = re.match(r"(?i)(optional|byval|byref|paramarray)\s+", words)
            if not m:
                break
            kw = m.group(1).lower()
            if kw == "optional":
                p.optional = True
            elif kw == "byval":
                p.byval = True
            elif kw == "paramarray":
                p.paramarray = True
            words = words[m.end():]
        m = re.match(r"(?i)(\w+[$%&!#@]?)\s*(\(\s*\))?\s*(?:as\s+([\w.]+))?\s*(?:=\s*(.+))?$", words)
        if not m:
            continue
        name, suffix_type = _base_name(m.group(1))
        p.name = name
        p.is_array = bool(m.group(2))
        p.type = map_type(m.group(3)) if m.group(3) else (suffix_type or "dynamic")
        p.default = m.group(4)
        params.append(p)
    return params


def parse_dim(text: str) -> list[tuple[str, str, bool, str | None, bool]]:
    """``a As Integer, b(10) As String, c As New Foo`` -> [(name, type, is_array, bounds, new)]."""
    out = []
    depth, cur, parts = 0, "", []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    for part in parts:
        m = re.match(r"(?i)\s*(?:withevents\s+)?(\w+[$%&!#@]?)\s*(?:\(([^)]*)\))?\s*(?:as\s+(new\s+)?([\w.]+)(?:\s*\*\s*\d+)?)?\s*$", part)
        if not m:
            continue
        name, suffix_type = _base_name(m.group(1))
        vbtype = m.group(4)
        cstype = map_type(vbtype) if vbtype else (suffix_type or "dynamic")
        out.append((name, cstype, m.group(2) is not None, m.group(2), bool(m.group(3))))
    return out


# ---------------------------------------------------------------------------


class ModuleConverter:
    def __init__(self, name: str, kind: str, vb_text: str, project: ProjectSymbols | None = None,
                 namespace: str = "VbProject"):
        self.name = name
        self.kind = kind  # Form, Module, Class
        self.namespace = namespace
        self.project = project or ProjectSymbols()
        me = self.project.modules.get(name.lower())
        if me is None:
            me = ModuleSymbols(name, kind)
            self.project.modules[name.lower()] = me
        self.me = me
        self.fields: list[tuple[str, str, list[str]]] = []  # (declaration, comment, leading comments)
        self.declares: list[str] = []
        self.procs: list[ProcInfo] = []
        self.header_comments: list[str] = []
        self.symbols: dict[str, Var] = {}
        self.extra_types: list[str] = []
        self.todo = 0
        self._parse_module(vb_text)

    # ---- pass 1: module structure -------------------------------------------------------
    def _parse_module(self, text: str) -> None:
        lines = logical_lines(text)
        i = 0
        pending_comments: list[str] = []
        in_attr_block = False
        while i < len(lines):
            code, comment = lines[i]
            i += 1
            low = code.lower()
            if low.startswith("version ") or low == "begin" or low.startswith("begin "):
                in_attr_block = True
                depth = 1 if low.startswith("begin") else 0
                while i < len(lines):  # skip the form designer block
                    c2 = lines[i][0].lower()
                    i += 1
                    if c2.startswith("begin"):
                        depth += 1
                    elif c2 == "end":
                        depth -= 1
                        if depth <= 0:
                            break
                continue
            if low.startswith("attribute ") or low.startswith("object ="):
                continue
            if low.startswith("option "):
                continue
            if not code:
                if comment is not None:
                    pending_comments.append(comment)
                elif pending_comments and pending_comments[-1] != "":
                    pending_comments.append("")
                continue
            m = _PROC_RE.match(code)
            if m:
                access, static, kind, pname, params, rtype, rarray = m.groups()
                kind = " ".join(w.capitalize() for w in kind.split())
                pname, suffix_type = _base_name(pname)
                ret = None
                if kind in ("Function", "Property Get"):
                    ret = map_type(rtype) if rtype else (suffix_type or "dynamic")
                    if rarray:
                        ret += "[]"
                proc = ProcInfo(pname, kind, (access or "Public").lower(), parse_params(params), ret,
                                header_comment=comment, static=bool(static),
                                entry=self.kind == "Module" and pname.lower() == "main")
                proc.leading = [c for c in pending_comments]
                pending_comments = []
                while i < len(lines) and not _END_PROC_RE.match(lines[i][0]):
                    proc.body.append(lines[i])
                    i += 1
                if i < len(lines):
                    proc.end_comment = lines[i][1]
                    i += 1
                self.procs.append(proc)
                continue
            m = _DECLARE_RE.match(code)
            if m:
                self._declare(m, comment)
                continue
            if re.match(r"(?i)^(public\s+|private\s+)?type\s+\w+", code):
                i = self._udt(lines, i - 1)
                continue
            if re.match(r"(?i)^(public\s+|private\s+)?enum\s+\w+", code):
                i = self._enum(lines, i - 1)
                continue
            m = re.match(r"(?i)^(?:(public|private|global)\s+)?const\s+(.+)$", code)
            if m:
                self._const(m.group(1), m.group(2), comment, pending_comments)
                pending_comments = []
                continue
            m = _DECL_RE.match(code)
            if m:
                public = m.group(1).lower() in ("public", "global")
                for name, cstype, is_array, bounds, new in parse_dim(code[m.end():]):
                    decl = self._declaration(name, cstype, is_array, bounds, new, "field")
                    self.fields.append((("public " if public else "private ")
                                        + ("static " if self.kind == "Module" else "") + decl,
                                        comment, pending_comments))
                    pending_comments = []
                    comment = None
                    v = Var(name, cstype, "field", is_array, owner=self.name)
                    self.symbols[name.lower()] = v
                    if public:
                        self.me.public[name.lower()] = v
                continue
            if re.match(r"(?i)^(public\s+)?event\s+", code):
                self.fields.append((f"// TODO event: {code}", comment, pending_comments))
                pending_comments = []
                continue
            self.fields.append((f"// TODO: {code}", comment, pending_comments))
            pending_comments = []
            self.todo += 1
        self.trailing_comments = pending_comments
        for proc in self.procs:
            v = Var(proc.name, proc.ret or "void", "proc", owner=self.name)
            v.proc = proc
            self.symbols.setdefault(proc.name.lower(), v)
            if proc.access != "private":
                self.me.public.setdefault(proc.name.lower(), v)

    def _declaration(self, name: str, cstype: str, is_array: bool, bounds: str | None, new: bool,
                     where: str) -> str:
        if is_array:
            dims = [b for b in (bounds or "").split(",")]
            rank = "[" + "," * (len(dims) - 1) + "]"
            if bounds and bounds.strip():
                sizes = []
                for b in dims:
                    m = re.match(r"(?i)\s*(.+?)\s+to\s+(.+)\s*$", b)
                    upper = m.group(2) if m else b
                    sizes.append(self._size_expr(upper))
                return f"{cstype}{rank} {name} = new {cstype}[{', '.join(sizes)}];"
            return f"{cstype}{rank} {name};"
        if new:
            return f"{cstype} {name} = new {cstype}();"
        if where == "field" and cstype not in DEFAULTS:
            return f"{cstype} {name};"
        return f"{cstype} {name} = {DEFAULTS.get(cstype, 'null')};"

    def _size_expr(self, upper: str) -> str:
        try:
            e = self.ex(parse_expression(upper))
        except ParseError:
            return f"{upper} + 1"
        if re.fullmatch(r"-?\d+", e.text):
            return str(int(e.text) + 1)
        return f"{self.coerce(e, 'int').at(P_ADD)} + 1"

    def _declare(self, m, comment) -> None:
        access, kind, name, lib, alias, params, rtype = m.groups()
        lib = lib if "." in lib else lib + ".dll"
        ps = parse_params(params)
        args = []
        for p in ps:
            t = p.type if p.type != "dynamic" else "IntPtr"
            if t == "string" and not p.byval:
                t = "System.Text.StringBuilder"
            args.append(("" if p.byval or t in ("string", "System.Text.StringBuilder") else "ref ") + f"{t} {p.name}")
        ret = "void" if kind.lower() == "sub" else map_type(rtype or "Long")
        entry = f', EntryPoint = "{alias}"' if alias else ""
        self.declares.append(f'[DllImport("{lib}"{entry})]')
        self.declares.append(f"{'public' if (access or '').lower() != 'private' else 'private'} static extern "
                             f"{ret} {name}({', '.join(args)});" + (f" //{comment}" if comment else ""))
        v = Var(name, ret, "proc", owner=self.name)
        v.proc = ProcInfo(name, "Declare", "public", ps, None if ret == "void" else ret)
        self.symbols[name.lower()] = v
        self.me.public[name.lower()] = v

    def _const(self, access, rest, comment, leading) -> None:
        for part in re.split(r",(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", rest):
            m = re.match(r"(?i)\s*(\w+[$%&!#@]?)\s*(?:as\s+(\w+))?\s*=\s*(.+)$", part)
            if not m:
                continue
            name, suffix = _base_name(m.group(1))
            try:
                e = self.ex(parse_expression(m.group(3)))
            except ParseError:
                e = Expr(m.group(3))
            t = map_type(m.group(2)) if m.group(2) else (suffix or e.type or "int")
            if t == "dynamic":
                t = e.type or "int"
            pub = (access or "").lower() in ("public", "global")
            self.fields.append(((("public " if pub else "private ") + f"const {t} {name} = "
                                 f"{self.coerce(e, t).text};"), comment, leading))
            comment, leading = None, []
            v = Var(name, t, "const", owner=self.name)
            self.symbols[name.lower()] = v
            if pub:
                self.me.public[name.lower()] = v

    def _udt(self, lines, i) -> int:
        m = re.match(r"(?i)^(?:(public|private)\s+)?type\s+(\w+)", lines[i][0])
        out = [f"public struct {m.group(2)}", "{"]
        i += 1
        while i < len(lines) and not re.match(r"(?i)^end\s+type", lines[i][0]):
            code, comment = lines[i]
            for name, t, is_array, bounds, _new in parse_dim(code):
                out.append(INDENT + "public " + (f"{t}[] {name};" if is_array else f"{t} {name};")
                           + (f" //{comment}" if comment else ""))
            i += 1
        out.append("}")
        self.extra_types.append("\n".join(out))
        return i + 1

    def _enum(self, lines, i) -> int:
        m = re.match(r"(?i)^(?:(public|private)\s+)?enum\s+(\w+)", lines[i][0])
        out = [f"public enum {m.group(2)}", "{"]
        i += 1
        while i < len(lines) and not re.match(r"(?i)^end\s+enum", lines[i][0]):
            code, comment = lines[i]
            if code:
                mm = re.match(r"(\w+)\s*(?:=\s*(.+))?$", code)
                if mm:
                    val = ""
                    if mm.group(2):
                        try:
                            val = " = " + self.ex(parse_expression(mm.group(2))).text
                        except ParseError:
                            val = f" = {mm.group(2)}"
                    out.append(f"{INDENT}{mm.group(1)}{val},")
                    self.symbols[mm.group(1).lower()] = Var(f"{m.group(2)}.{mm.group(1)}", "int", "const")
            i += 1
        out.append("}")
        self.extra_types.append("\n".join(out))
        return i + 1

    # ---- symbol lookup ------------------------------------------------------------------
    def lookup(self, name: str) -> Var | None:
        low = name.lower()
        if self.proc_locals is not None and low in self.proc_locals:
            return self.proc_locals[low]
        if low in self.symbols:
            return self.symbols[low]
        if low in self.me.controls:
            return Var(name, "ctl:" + self.me.controls[low], "control",
                       is_array=low in self.me.control_arrays)
        for mod in self.project.modules.values():
            if mod is self.me:
                continue
            if mod.kind == "Form" and mod.name.lower() == low:
                return Var(mod.name, "form:" + mod.name, "form")
        for mod in self.project.modules.values():
            if mod is self.me or mod.kind != "Module":
                continue
            if low in mod.public:
                v = mod.public[low]
                return Var(f"{mod.name}.{v.name}", v.type, v.kind, v.is_array, owner=mod.name)
        return None

    proc_locals: dict[str, Var] | None = None
    cur_proc: ProcInfo | None = None
    result_var: str | None = None
    with_stack: list[Expr] = []

    # ---- coercion -----------------------------------------------------------------------
    @staticmethod
    def coerce(e: Expr, to: str | None) -> Expr:
        t = e.type
        if to is None or to in ("dynamic", "object") or t == to:
            return e
        if to == "string":
            if t == "string":
                return e
            return Expr(f"Convert.ToString({e.text})", "string", P_ATOM)
        if to in NUMERIC:
            if t == "int" and to in ("double", "float", "decimal"):
                return e
            if t in NUMERIC and to == "double":
                return e
            if re.fullmatch(r"-?\d+", e.text) and to in ("int", "byte"):
                return e
            if t == "double" and to in ("int", "byte"):
                return Expr(f"{CONVERT_TO[to]}({e.text})", to)
            return Expr(f"{CONVERT_TO[to]}({e.text})", to)
        if to == "bool":
            return Expr(f"Convert.ToBoolean({e.text})", "bool")
        if to == "DateTime":
            return Expr(f"Convert.ToDateTime({e.text})", "DateTime")
        if to.startswith("ctl:") or to.startswith("form:"):
            return e
        if t in ("dynamic", None):
            return e
        if to.endswith("[]") and (t or "").endswith("[]"):
            return e
        if to in ("MsgBoxStyle", "MsgBoxResult", "CompareMethod") and t in NUMERIC:
            return Expr(f"({to}){e.at(P_UNARY)}", to, P_UNARY)
        return e

    def cond(self, node) -> str:
        e = self.ex(node)
        if e.type == "bool":
            return e.text
        return f"Convert.ToBoolean({e.text})"

    # ---- expressions ----------------------------------------------------------------------
    def ex(self, n) -> Expr:
        kind = n[0]
        if kind == "num":
            return self._num(n[1])
        if kind == "str":
            return Expr(cs_string(n[1]), "string")
        if kind == "bool":
            return Expr("true" if n[1] else "false", "bool")
        if kind == "nothing":
            return Expr("null", None)
        if kind == "date":
            return Expr(f"DateTime.Parse({cs_string(n[1])})", "DateTime")
        if kind == "me":
            return Expr("this", "form:" + self.name if self.kind == "Form" else self.name)
        if kind == "paren":
            inner = self.ex(n[1])
            return Expr(f"({inner.text})", inner.type)
        if kind == "id":
            return self._ident(n[1])
        if kind == "with":
            base = self.with_stack[-1] if self.with_stack else Expr("/* With */ null", None)
            return self._member(base, n[1], ("with",))
        if kind == "mem":
            return self._member(self.ex(n[1]), n[2], n[1])
        if kind == "call":
            return self._call(n[1], n[2])
        if kind == "bin":
            return self._binary(n[1], n[2], n[3])
        if kind == "un":
            a = self.ex(n[2])
            if n[1] == "NOT":
                if a.type == "bool":
                    return _negate(a)
                return Expr(f"~{self.coerce(a, 'int').at(P_UNARY)}", "int", P_UNARY)
            return Expr(f"-{a.at(P_UNARY)}", a.type, P_UNARY)
        if kind == "named":
            v = self.ex(n[2])
            return Expr(f"{n[1]}: {v.text}", v.type, P_ATOM)
        if kind == "new":
            return Expr(f"new {map_type(n[1])}()", map_type(n[1]))
        if kind == "typeof":
            return Expr(f"{self.ex(n[1]).at(P_REL)} is {map_type(n[2])}", "bool", P_REL)
        if kind == "addressof":
            return Expr(n[1], None)
        raise ParseError(f"cannot translate {n!r}")

    def _num(self, text: str) -> Expr:
        t = text
        if t[:2].lower() == "&h":
            v = t[2:].rstrip("&")
            num = int(v, 16)
            if len(v) <= 4 and not t.endswith("&") and num >= 0x8000:
                num -= 0x10000  # VB Integer hex literal is signed
                return Expr(str(num), "int", P_UNARY)
            if num >= 0x80000000:
                return Expr(f"unchecked((int)0x{v.upper()})", "int")
            return Expr(f"0x{v.upper()}", "int")
        if t[:2].lower() == "&o":
            return Expr(str(int(t[2:].rstrip("&"), 8)), "int")
        suffix = t[-1] if t[-1] in "%&!#@" else ""
        body = t[:-1] if suffix else t
        if suffix == "#":
            return Expr(body if ("." in body or "e" in body.lower()) else body + ".0", "double")
        if suffix == "!":
            return Expr(body + "f", "float")
        if suffix == "@":
            return Expr(body + "m", "decimal")
        if "." in body or "e" in body.lower():
            if body.startswith("."):
                body = "0" + body
            return Expr(body, "double")
        if int(body) > 0x7FFFFFFF:
            return Expr(body + "L", "long")
        return Expr(body, "int")

    def _ident(self, name: str) -> Expr:
        base, suffix = _base_name(name)
        low = base.lower()
        if self.result_var and self.cur_proc and low == self.cur_proc.name.lower():
            return Expr(self.result_var, self.cur_proc.ret)
        v = self.lookup(base)
        if v is not None:
            if v.kind == "proc":
                return self._proc_call(v, [])
            if v.kind == "form":
                return Expr(f"{v.name}.Default", v.type)
            return Expr(v.name, v.type)
        if low in CONSTANTS:
            text, t = CONSTANTS[low]
            return Expr(text, t)
        key = _key_constant(low)
        if key:
            return Expr(key, "int", P_UNARY)
        fn = BUILTINS.get(low)
        if fn is not None:
            return fn(self, [])
        return Expr(base, None)

    # ---- members --------------------------------------------------------------------------
    def _ctl_type(self, e: Expr) -> str | None:
        if e.type and e.type.startswith("ctl:"):
            return e.type[4:]
        if e.type and e.type.startswith("form:"):
            return "Form"
        return None

    def _member(self, base: Expr, name: str, base_node) -> Expr:
        low = name.lower()
        if base_node and base_node[0] == "id":
            bl = base_node[1].lower()
            if bl == "app" and self.lookup("App") is None:
                return APP_MEMBERS.get(low, Expr(f"/* App.{name} */ null", None))
            if bl == "err" and self.lookup("Err") is None:
                return Expr(f"Information.Err().{name[0].upper() + name[1:]}" + ("()" if low in ("clear", "raise") else ""),
                            {"number": "int", "description": "string", "source": "string"}.get(low))
            if bl == "clipboard" and low == "gettext":
                return Expr("Clipboard.GetText()", "string")
            if bl == "screen":
                if low == "width":
                    return Expr("Screen.PrimaryScreen.Bounds.Width * 15", "int", P_MUL)
                if low == "height":
                    return Expr("Screen.PrimaryScreen.Bounds.Height * 15", "int", P_MUL)
        if base.type and base.type.startswith("form:"):
            other = self.project.modules.get(base.type[5:].lower())
            if other is not None and low in other.controls:
                return Expr(f"{base.at(P_ATOM)}.{name}", "ctl:" + other.controls[low])
            if other is not None and other is not self.me and low in other.public:
                v = other.public[low]
                if v.kind != "proc":
                    return Expr(f"{base.at(P_ATOM)}.{v.name}", v.type)
        ctl = self._ctl_type(base)
        if ctl:
            mapped = CONTROL_PROPS.get((ctl, low)) or CONTROL_PROPS.get(("*", low))
            if mapped:
                text, t = mapped
                return Expr(text.replace("{0}", base.at(P_ATOM)), t,
                            P_UNARY if text.startswith("(") and "{0}" in text and text.startswith("(int)") else P_ATOM)
            return Expr(f"{base.at(P_ATOM)}.{name}", None)
        if base.type == "object":
            return Expr(f"((dynamic){base.text}).{name}", None)
        return Expr(f"{base.at(P_ATOM)}.{name}", None)

    # ---- calls ------------------------------------------------------------------------------
    def _args(self, args) -> list[Expr]:
        return [self.ex(a) if a is not None else Expr("Type.Missing", None) for a in args]

    def _proc_call(self, v: Var, args, as_statement: bool = False) -> Expr:
        proc: ProcInfo = v.proc
        out = []
        for i, a in enumerate(args):
            if i < len(proc.params):
                p = proc.params[i]
                if p.paramarray:
                    out += [self.ex(x).text for x in args[i:] if x is not None]
                    break
                if a is None:
                    out.append("default")
                    continue
                e = self.ex(a)
                if p.ref:
                    out.append(f"ref {e.text}")
                else:
                    out.append(self.coerce(e, p.type).text)
            elif a is not None:
                out.append(self.ex(a).text)
        name = v.name if v.name.split(".")[-1] == proc.cs_name else v.name.rsplit(".", 1)[0] + "." + proc.cs_name if "." in v.name else proc.cs_name
        return Expr(f"{name}({', '.join(out)})", proc.ret)

    def _call(self, target, args) -> Expr:
        if target[0] == "id":
            base, _ = _base_name(target[1])
            low = base.lower()
            if self.result_var and self.cur_proc and low == self.cur_proc.name.lower() and not args:
                return Expr(self.result_var, self.cur_proc.ret)
            v = self.lookup(base)
            if v is not None:
                if v.kind == "proc":
                    return self._proc_call(v, args)
                if v.is_array or (v.type or "").endswith("[]"):
                    idx = ", ".join(self.coerce(e, "int").text for e in self._args(args))
                    et = v.type[:-2] if (v.type or "").endswith("[]") else v.type
                    if v.kind == "control":
                        et = v.type
                    return Expr(f"{v.name}[{idx}]", et)
                if v.type in (None, "dynamic", "object", "Collection"):
                    idx = ", ".join(e.text for e in self._args(args))
                    return Expr(f"{v.name}[{idx}]", None)
            fn = BUILTINS.get(low)
            if fn is not None:
                return fn(self, args)
            return Expr(f"{base}({', '.join(e.text for e in self._args(args))})", None)
        if target[0] in ("mem", "with"):
            base_node = target[1] if target[0] == "mem" else ("with",)
            base = self.ex(base_node) if target[0] == "mem" else (
                self.with_stack[-1] if self.with_stack else Expr("null"))
            name = target[2] if target[0] == "mem" else target[1]
            ctl = self._ctl_type(base)
            low = name.lower()
            if ctl:
                m = CONTROL_METHODS.get((ctl, low)) or CONTROL_METHODS.get(("*", low))
                if m:
                    return m(self, base, self._args(args))
            if base_node[0] == "id" and base_node[1].lower() == "err" and self.lookup("Err") is None:
                return Expr(f"Information.Err().{name}({', '.join(e.text for e in self._args(args))})")
            if base_node[0] == "id" and base_node[1].lower() == "clipboard":
                a = self._args(args)
                if low == "settext":
                    return Expr(f"Clipboard.SetText({self.coerce(a[0], 'string').text})", "void")
                if low == "clear":
                    return Expr("Clipboard.Clear()", "void")
                if low == "gettext":
                    return Expr("Clipboard.GetText()", "string")
            if base.type and base.type.startswith("form:") and low in ("show", "hide"):
                a = self._args(args)
                if low == "show" and a and a[0].text not in ("0", "vbModeless"):
                    return Expr(f"{base.at(P_ATOM)}.ShowDialog()", "void")
                return Expr(f"{base.at(P_ATOM)}.{name.capitalize()}()", "void")
            mod = self.project.modules.get(base.text.lower()) if base_node[0] == "id" else None
            if mod is not None and name.lower() in mod.public and mod.public[name.lower()].kind == "proc":
                v = mod.public[name.lower()]
                if not hasattr(v, "proc"):
                    return Expr(f"{mod.name}.{v.name}({', '.join(e.text for e in self._args(args))})")
                q = Var(f"{mod.name}.{v.name}", v.type, "proc")
                q.proc = v.proc
                return self._proc_call(q, args)
            if mod is None and base.type == "object":
                b = f"((dynamic){base.text})"
            else:
                b = base.at(P_ATOM)
            return Expr(f"{b}.{name}({', '.join(e.text for e in self._args(args))})", None)
        e = self.ex(target)
        return Expr(f"{e.at(P_ATOM)}[{', '.join(x.text for x in self._args(args))}]", None)

    # ---- operators --------------------------------------------------------------------------
    def _binary(self, op, an, bn) -> Expr:
        if op == "&":
            a, b = self.ex(an), self.ex(bn)
            if a.type != "string" and b.type != "string":
                a = self.coerce(a, "string")
            return Expr(f"{a.at(P_ADD)} + {b.at(P_ADD + 1)}", "string", P_ADD)
        if op in ("=", "<>", "<", ">", "<=", ">="):
            return self._compare(op, an, bn)
        if op == "IS":
            a, b = self.ex(an), self.ex(bn)
            return Expr(f"{a.at(P_EQ)} == {b.at(P_EQ + 1)}", "bool", P_EQ)
        if op == "LIKE":
            a, b = self.ex(an), self.ex(bn)
            return Expr(f"LikeOperator.LikeString({self.coerce(a, 'string').text}, "
                        f"{self.coerce(b, 'string').text}, CompareMethod.Binary)", "bool")
        if op in ("AND", "OR", "XOR"):
            a, b = self.ex(an), self.ex(bn)
            if a.type == "bool" and b.type == "bool":
                sym, prec = {"AND": ("&&", P_LAND), "OR": ("||", P_LOR), "XOR": ("^", P_BXOR)}[op]
                return Expr(f"{a.at(prec)} {sym} {b.at(prec + 1)}", "bool", prec)
            if a.type == "MsgBoxStyle" or b.type == "MsgBoxStyle":
                return Expr(f"{a.at(P_BOR)} | {b.at(P_BOR + 1)}", "MsgBoxStyle", P_BOR)
            sym, prec = {"AND": ("&", P_BAND), "OR": ("|", P_BOR), "XOR": ("^", P_BXOR)}[op]
            a, b = self.coerce(a, "int"), self.coerce(b, "int")
            return Expr(f"{a.at(prec)} {sym} {b.at(prec + 1)}", "int", prec)
        if op == "EQV":
            a, b = self.ex(an), self.ex(bn)
            return Expr(f"{a.at(P_EQ)} == {b.at(P_EQ + 1)}", "bool", P_EQ)
        if op == "IMP":
            return Expr(f"!{self.ex(an).at(P_UNARY)} || {self.ex(bn).at(P_LOR + 1)}", "bool", P_LOR)
        a, b = self.ex(an), self.ex(bn)
        if op == "^":
            return Expr(f"Math.Pow({self.coerce(a, 'double').text}, {self.coerce(b, 'double').text})", "double")
        if op in ("\\", "MOD"):
            if a.type not in ("int", "byte"):
                a = self.coerce(a, "int")
            if b.type not in ("int", "byte"):
                b = self.coerce(b, "int")
            sym = "/" if op == "\\" else "%"
            return Expr(f"{a.at(P_MUL)} {sym} {b.at(P_MUL + 1)}", "int", P_MUL)
        if (a.type == "MsgBoxStyle" or b.type == "MsgBoxStyle") and op == "+":
            return Expr(f"{a.at(P_BOR)} | {b.at(P_BOR + 1)}", "MsgBoxStyle", P_BOR)
        # arithmetic: strings take part as numbers, like VB
        if op != "+" or (a.type == "string") != (b.type == "string"):
            if a.type == "string":
                a = Expr(f"Conversion.Val({a.text})", "double")
            if b.type == "string":
                b = Expr(f"Conversion.Val({b.text})", "double")
        t = self._arith_type(a.type, b.type)
        if op == "/":
            if a.type in ("int", "byte") and b.type in ("int", "byte"):
                a = Expr(f"(double){a.at(P_UNARY)}", "double", P_UNARY)
            t = "double" if t in ("int", "byte", "float") else t
        prec = P_MUL if op in ("*", "/") else P_ADD
        return Expr(f"{a.at(prec)} {op} {b.at(prec + 1)}", t, prec)

    @staticmethod
    def _arith_type(ta, tb):
        if ta is None or tb is None or ta == "dynamic" or tb == "dynamic":
            return None
        if ta == "string" and tb == "string":
            return "string"
        order = ["byte", "int", "long", "float", "double", "decimal"]
        if ta in order and tb in order:
            return order[max(order.index(ta), order.index(tb))] if "byte" not in (ta, tb) else "int"
        if "DateTime" in (ta, tb):
            return "DateTime"
        return None

    def _compare(self, op, an, bn) -> Expr:
        a, b = self.ex(an), self.ex(bn)
        csop = {"=": "==", "<>": "!="}.get(op, op)
        # x = True / x = False
        for x, y in ((a, b), (b, a)):
            if y.type == "bool" and y.text in ("true", "false") and op in ("=", "<>"):
                xb = x.text if x.type == "bool" else f"Convert.ToBoolean({x.text})"
                xp = x.prec if x.type == "bool" else P_ATOM
                positive = (y.text == "true") == (op == "=")
                if positive:
                    return Expr(xb, "bool", xp)
                return _negate(Expr(xb, "bool", xp))
        num = NUMERIC | {"long"}
        if a.type == "string" and b.type == "string":
            if op in ("=", "<>"):
                return Expr(f"{a.at(P_EQ)} {csop} {b.at(P_EQ + 1)}", "bool", P_EQ)
            return Expr(f"string.CompareOrdinal({a.text}, {b.text}) {csop} 0", "bool", P_REL)
        if a.type == "string" and b.type in num:
            a = Expr(f"Conversion.Val({a.text})", "double")
        elif b.type == "string" and a.type in num:
            b = Expr(f"Conversion.Val({b.text})", "double")
        elif a.type == "string" or b.type == "string":
            if b.text == "null" or a.text == "null":
                pass
            else:
                a, b = self.coerce(a, "string"), self.coerce(b, "string")
                if op not in ("=", "<>"):
                    return Expr(f"string.CompareOrdinal({a.text}, {b.text}) {csop} 0", "bool", P_REL)
        elif a.type in (None, "dynamic", "object") and b.type in num:
            a = self.coerce(a, "double")
        elif b.type in (None, "dynamic", "object") and a.type in num:
            b = self.coerce(b, "double")
        # decimal (Currency) does not mix with double / float in C#
        if "decimal" in (a.type, b.type) and {a.type, b.type} & {"double", "float"}:
            a, b = (self.coerce(a, "decimal") if a.type != "decimal" else a,
                    self.coerce(b, "decimal") if b.type != "decimal" else b)
        prec = P_EQ if csop in ("==", "!=") else P_REL
        return Expr(f"{a.at(prec)} {csop} {b.at(prec + 1)}", "bool", prec)

    # ---- statements -------------------------------------------------------------------------
    def _convert_proc_safely(self, proc) -> list[str]:
        """convert_proc, or (when it fails) the procedure with an empty body and its VB code
        as comments, so one procedure never stops the whole C# export."""
        try:
            return self.convert_proc(proc)
        except Exception as exc:
            self.todo += 1
            body = proc.body
            proc.body = []
            try:
                out = self.convert_proc(proc)
            except Exception:
                out = [f"// {proc.name}: could not translate ({type(exc).__name__}: {exc})"]
                return out + [f"// {code}" for code, _c in body if code]
            finally:
                proc.body = body
            k = out.index("{") + 1 if "{" in out else len(out)
            note = [INDENT + f"// TODO: could not translate this procedure ({type(exc).__name__}: {exc})"]
            note += [INDENT + f"// {code}" for code, _c in body if code]
            return out[:k] + note + out[k:]

    def convert_proc(self, proc: ProcInfo) -> list[str]:
        self.cur_proc = proc
        self.proc_locals = {}
        self.with_stack = []
        self.result_var = None
        self._label_n = 0
        is_event = self.is_event_proc(proc.name)
        # parameters: ByRef ones that the body assigns become 'ref' in event handlers
        assigned = self._assigned_names(proc)
        for p in proc.params:
            if is_event and not p.byval and p.name.lower() in assigned:
                p.ref = True
            self.proc_locals[p.name.lower()] = Var(p.name, p.type + ("[]" if p.is_array else ""), "param")
        hoisted: list[str] = []
        for code, _c in proc.body:
            for stmt in self._split(code):
                m = re.match(r"(?i)^(dim|static)\s+(.+)$", stmt)
                if not m:
                    continue
                for name, t, is_array, bounds, new in parse_dim(m.group(2)):
                    if name.lower() in self.proc_locals:
                        continue
                    self.proc_locals[name.lower()] = Var(name, t + ("[]" if is_array and not (bounds or "").count(",") else ""), "local", is_array)
                    hoisted.append(self._declaration(name, t, is_array, bounds, new, "local"))
        if proc.ret is not None:
            rv = "result"
            while rv in self.proc_locals or rv in self.symbols:
                rv += "_"
            self.result_var = rv
            hoisted.insert(0, f"{proc.ret} {rv} = {DEFAULTS.get(proc.ret, 'default')};")
        access = "private" if proc.access == "private" or is_event else "public"
        static = "static " if self.kind == "Module" else ""
        ret = proc.ret or "void"
        ps = []
        notes = []
        for p in proc.params:
            t = p.type + ("[]" if p.is_array else "")
            if p.paramarray:
                ps.append(f"params object[] {p.name}")
                continue
            s = ("ref " if p.ref else "") + f"{t} {p.name}"
            if p.optional:
                d = "default"
                if p.default:
                    try:
                        d = self.coerce(self.ex(parse_expression(p.default)), t).text
                    except ParseError:
                        d = "default"
                s += f" = {d}"
            ps.append(s)
            if not p.byval and not p.ref and p.name.lower() in assigned:
                notes.append(f"// '{p.name}' was ByRef in VB: changes are not passed back to the caller.")
        out = [f"// {c}".rstrip() if c else "" for c in getattr(proc, "leading", [])]
        head = f"{access} {static}{ret} {proc.cs_name}({', '.join(ps)})"
        out.append(head + (f" //{proc.header_comment}" if proc.header_comment else ""))
        out.append("{")
        body: list[str] = [INDENT + n for n in notes] + [INDENT + h for h in hoisted]
        if hoisted:
            body.append("")
        self._out = body
        self._blocks: list[dict] = [{"kind": "proc"}]
        self._resume_next = False
        self._emit_lines(proc.body)
        while len(self._blocks) > 1:
            blk = self._blocks.pop()
            self._close_block(blk)
        if self.result_var:
            self._emit(f"return {self.result_var};")
        out += body
        if getattr(proc, "end_comment", None):
            out.append(INDENT + f"//{proc.end_comment}")
        out.append("}")
        self.cur_proc = None
        self.proc_locals = None
        return out

    def is_event_proc(self, name: str) -> bool:
        if "_" not in name:
            return False
        obj = name.rsplit("_", 1)[0].lower()
        if self.kind == "Form" and obj in ("form", "mdiform"):
            return True
        if self.kind == "Class" and obj == "class":
            return True
        return obj in self.me.controls

    def _assigned_names(self, proc: ProcInfo) -> set[str]:
        names: set[str] = set()
        for code, _c in proc.body:
            for stmt in self._split(code):
                m = re.match(r"(?i)^(?:set\s+|let\s+)?([A-Za-z_]\w*)\s*=", stmt)
                if m:
                    names.add(m.group(1).lower())
                m = re.match(r"(?i)^for\s+([A-Za-z_]\w*)\s*=", stmt)
                if m:
                    names.add(m.group(1).lower())
                m = re.match(r"(?i)^if\s+.*\bthen\s+(?:set\s+)?([A-Za-z_]\w*)\s*=", stmt)
                if m:
                    names.add(m.group(1).lower())
        return names

    def _split(self, code: str) -> list[str]:
        if not code:
            return []
        if re.match(r"(?i)^if\b.*\bthen\s+\S", code):
            return [code]
        m = _LABEL_RE.match(code)
        if m and m.group(1).lower() not in _STMT_KEYWORDS:
            return [m.group(1) + ":"] + self._split(m.group(2))
        return split_statements(code)

    def _depth(self) -> int:
        return sum(b.get("w", 1) for b in self._blocks)

    def _top(self) -> str:
        """Indentation of the line that opened the innermost block."""
        return INDENT * (self._depth() - self._blocks[-1].get("w", 1))

    def _emit(self, text: str, comment: str | None = None) -> None:
        line = INDENT * self._depth() + text
        if comment is not None:
            line += ("  " if text else "") + "//" + comment
        self._out.append(line.rstrip() if text or comment is not None else "")

    def _emit_lines(self, lines) -> None:
        for code, comment in lines:
            if not code:
                if comment is not None:
                    self._emit("", comment)
                else:
                    self._out.append("")
                continue
            stmts = self._split(code)
            for k, stmt in enumerate(stmts):
                self._statement(stmt, comment if k == len(stmts) - 1 else None)

    def _statement(self, stmt: str, comment: str | None = None) -> None:
        try:
            self._statement_inner(stmt, comment)
        except Exception as exc:  # one statement the translator can't handle never stops the file
            self.todo += 1
            self._emit(f"// TODO: {stmt}", f" ({exc})" if not comment else comment)

    def _simple(self, text: str, comment: str | None) -> None:
        """A plain statement; wrapped when 'On Error Resume Next' is active."""
        if self._resume_next:
            self._emit(f"try {{ {text} }} catch (Exception ex) {{ ProjectData.SetProjectError(ex); }}", comment)
        else:
            self._emit(text, comment)

    def _statement_inner(self, stmt: str, comment: str | None) -> None:
        low = stmt.lower()
        first = low.split()[0] if low.split() else ""
        m = re.match(r"^([A-Za-z_]\w*|\d+):$", stmt)
        if m:
            label = m.group(1)
            for blk in reversed(self._blocks):
                if blk["kind"] == "try" and blk["label"].lower() == label.lower():
                    while self._blocks[-1] is not blk:
                        self._close_block(self._blocks.pop())
                    self._blocks.pop()
                    while self._out and not self._out[-1].strip():
                        self._out.pop()
                    self._emit("}")
                    self._emit("catch (Exception ex)", comment)
                    self._emit("{")
                    self._blocks.append({"kind": "catch"})
                    self._emit("ProjectData.SetProjectError(ex);")
                    return
            name = label if not label.isdigit() else f"line{label}"
            self._out.append(self._top() + f"{name}:" + (f" //{comment}" if comment else ""))
            return
        if re.match(r"(?i)^(dim|static)\s", stmt):
            if comment is not None:
                self._emit("", comment)
            for name, t, is_array, bounds, new in parse_dim(stmt.split(None, 1)[1]):
                if new and not is_array:
                    pass  # created where it is declared (hoisted)
            return
        if first == "if":
            return self._if(stmt, comment)
        if re.match(r"(?i)^elseif\b", stmt):
            m = re.match(r"(?i)^elseif\s+(.+?)\s+then$", stmt)
            self._dedent_to("if")
            self._out.append(self._top() + "}")
            self._out.append(self._top() + f"else if ({self.cond(parse_expression(m.group(1)))})"
                             + (f" //{comment}" if comment else ""))
            self._out.append(self._top() + "{")
            return
        if low == "else":
            self._dedent_to("if")
            self._out.append(self._top() + "}")
            self._out.append(self._top() + "else" + (f" //{comment}" if comment else ""))
            self._out.append(self._top() + "{")
            return
        if re.match(r"(?i)^end\s*if$", stmt):
            self._dedent_to("if")
            self._blocks.pop()
            self._emit("}", comment)
            return
        if re.match(r"(?i)^select\s+case\s", stmt):
            return self._select(stmt[len("select case"):].strip(), comment)
        if re.match(r"(?i)^case\b", stmt):
            return self._case(stmt[4:].strip(), comment)
        if re.match(r"(?i)^end\s+select$", stmt):
            blk = self._dedent_to("select")
            self._blocks.pop()
            self._close_block(blk, comment)
            return
        if first == "for":
            return self._for(stmt, comment)
        if first == "next":
            blk = self._dedent_to("for")
            self._blocks.pop()
            self._close_block(blk, comment)
            return
        if first == "do":
            m = re.match(r"(?i)^do\s+(while|until)\s+(.+)$", stmt)
            if m:
                c = self.cond(parse_expression(m.group(2)))
                c = c if m.group(1).lower() == "while" else f"!({c})"
                self._emit(f"while ({c})", comment)
                self._blocks.append({"kind": "loop", "do": False})
            else:
                self._emit("do", comment)
                self._blocks.append({"kind": "loop", "do": True})
            self._emit_open()
            return
        if first == "loop":
            blk = self._dedent_to("loop")
            self._blocks.pop()
            m = re.match(r"(?i)^loop\s+(while|until)\s+(.+)$", stmt)
            if blk.get("do"):
                if m:
                    c = self.cond(parse_expression(m.group(2)))
                    c = c if m.group(1).lower() == "while" else f"!({c})"
                else:
                    c = "true"
                self._emit(f"}} while ({c});", comment)
            else:
                self._emit("}", comment)
            self._after_loop(blk)
            return
        if first == "while":
            self._emit(f"while ({self.cond(parse_expression(stmt[5:].strip()))})", comment)
            self._blocks.append({"kind": "loop", "do": False})
            self._emit_open()
            return
        if first == "wend":
            blk = self._dedent_to("loop")
            self._blocks.pop()
            self._emit("}", comment)
            self._after_loop(blk)
            return
        if first == "with":
            self.with_stack.append(self.ex(parse_expression(stmt[4:].strip())))
            self._blocks.append({"kind": "with"})
            if comment is not None:
                self._emit("", comment)
            return
        if re.match(r"(?i)^end\s+with$", stmt):
            self._dedent_to("with")
            self._blocks.pop()
            self.with_stack.pop()
            return
        if first == "exit":
            what = low.split()[1] if len(low.split()) > 1 else ""
            if what in ("sub", "property") or (what == "function" and not self.result_var):
                self._emit("return;", comment)
            elif what == "function":
                self._emit(f"return {self.result_var};", comment)
            else:
                kind = "for" if what == "for" else "loop"
                in_switch = False
                for blk in reversed(self._blocks):
                    if blk["kind"] == "select" and blk.get("switch"):
                        in_switch = True
                    if blk["kind"] == kind:
                        break
                if in_switch:
                    self._label_n += 1
                    blk.setdefault("end_label", f"exit_{kind}_{self._label_n}")
                    self._emit(f"goto {blk['end_label']};", comment)
                else:
                    self._emit("break;", comment)
            return
        if first == "on" and re.match(r"(?i)^on\s+error\s", stmt):
            return self._on_error(stmt, comment)
        if first == "on":  # On x GoTo / GoSub
            self._emit(f"// TODO: {stmt} (no C# equivalent)", comment)
            self.todo += 1
            return
        if first == "error" and len(stmt.split()) > 1:
            e = self.ex(parse_expression(stmt.split(None, 1)[1]))
            self._simple(f"Information.Err().Raise({self.coerce(e, 'int').text});", comment)
            return
        if first == "resume":
            self._emit(f"// TODO: {stmt} (no C# equivalent)", comment)
            self.todo += 1
            return
        if first == "goto":
            self._emit(f"goto {stmt.split()[1]};", comment)
            return
        if low == "end":
            self._simple("Environment.Exit(0);", comment)
            return
        if first == "call":
            return self._call_statement(stmt[4:].strip(), comment)
        if first in ("set", "let") and "=" in stmt:
            stmt = stmt.split(None, 1)[1]
        if first == "unload":
            target = stmt.split(None, 1)[1].strip()
            e = self.ex(parse_expression(target))
            self._simple(f"{e.at(P_ATOM)}.Close();", comment)
            return
        if first == "load":
            e = self.ex(parse_expression(stmt.split(None, 1)[1]))
            self._simple(f"_ = {e.text};", comment)
            return
        if first == "randomize":
            self._simple("VBMath.Randomize();", comment)
            return
        if low == "beep":
            self._simple("Interaction.Beep();", comment)
            return
        if low == "doevents":
            self._simple("Application.DoEvents();", comment)
            return
        if first == "erase":
            for name in stmt.split(None, 1)[1].split(","):
                e = self.ex(parse_expression(name.strip()))
                self._simple(f"Array.Clear({e.text});", comment)
            return
        if first == "redim":
            return self._redim(stmt, comment)
        if first == "raiseevent":
            event = re.match(r"\s*(\w+)", stmt.split(None, 1)[1]).group(1)
            if self.lookup(event) is None:  # an event the module does not declare
                self.todo += 1
                self._emit(f"// TODO: {stmt}", comment)
                return
            e = self.ex(parse_expression(stmt.split(None, 1)[1]))
            self._simple(f"{e.text.replace('(', '?.Invoke(', 1) if '(' in e.text else e.text + '?.Invoke()'};", comment)
            return
        if first in ("open", "close", "print", "input", "line", "get", "put", "write", "seek",
                     "lock", "unlock", "name", "kill", "mkdir", "rmdir", "chdir", "filecopy",
                     "gosub", "return", "stop", "lset", "rset", "mid", "date", "time", "sendkeys",
                     "savesetting", "deletesetting", "appactivate"):
            special = self._misc_statement(first, stmt)
            if special:
                self._simple(special, comment)
                return
            self.todo += 1
            self._emit(f"// TODO: {stmt}", comment)
            return
        m = re.match(r"(?i)^(?:([\w.()]+)\.)?Move\s+(.+)$", stmt)
        if m:
            target = self.ex(parse_expression(m.group(1))).at(P_ATOM) if m.group(1) else "this"
            args = Parser(tokenize(m.group(2))).args(None)
            for prop, a in zip(("Left", "Top", "Width", "Height"), args):
                if a is not None:
                    self._simple(f"{target}.{prop} = (int)({self.ex(a).text}) / 15;", comment)
                    comment = None
            return
        self._assign_or_call(stmt, comment)

    def _misc_statement(self, first, stmt) -> str | None:
        rest = stmt.split(None, 1)[1] if len(stmt.split(None, 1)) > 1 else ""
        args = Parser(tokenize(rest)).args(None) if rest else []
        a = [self.ex(x).text if x is not None else "default" for x in args]
        simple = {"kill": "FileSystem.Kill", "mkdir": "FileSystem.MkDir", "rmdir": "FileSystem.RmDir",
                  "chdir": "FileSystem.ChDir", "filecopy": "FileSystem.FileCopy",
                  "savesetting": "Interaction.SaveSetting", "deletesetting": "Interaction.DeleteSetting",
                  "appactivate": "Interaction.AppActivate", "sendkeys": "SendKeys.Send"}
        if first in simple:
            return f"{simple[first]}({', '.join(a)});"
        if first == "stop":
            return "System.Diagnostics.Debugger.Break();"
        return None

    def _emit_open(self) -> None:
        self._out.append(self._top() + "{")

    def _dedent_to(self, kind: str) -> dict:
        while len(self._blocks) > 1 and self._blocks[-1]["kind"] != kind:
            blk = self._blocks.pop()
            self._close_block(blk)
        if self._blocks[-1]["kind"] != kind:
            raise ParseError(f"no open {kind} block")
        return self._blocks[-1]

    def _close_block(self, blk: dict, comment: str | None = None) -> None:
        k = blk["kind"]
        if k == "with":
            self.with_stack.pop()
            return
        if k == "select":
            if blk.get("switch"):
                if blk.get("case_open"):
                    self._blocks.append(blk)
                    self._emit("break;")
                    self._blocks.pop()
                self._emit("}", comment)
            else:
                if blk.get("case_open"):
                    self._emit("}", comment)
                if blk.get("temp"):
                    self._blocks.append({"kind": "x"})
                    self._blocks.pop()
                    self._emit("}")
            self._after_loop(blk)
            return
        if k in ("try", "catch"):
            if k == "try":
                self._emit("}")
                self._emit("catch (Exception ex) { ProjectData.SetProjectError(ex); }")
            else:
                self._emit("}")
            return
        self._emit("}", comment)
        if k in ("for", "loop"):
            self._after_loop(blk)

    def _after_loop(self, blk: dict) -> None:
        if blk.get("end_label"):
            self._emit(f"{blk['end_label']}: ;")

    def _if(self, stmt: str, comment) -> None:
        m = re.match(r"(?i)^if\s+(.+?)\s+then\s*(.*)$", stmt)
        if not m:
            raise ParseError("bad If")
        cond_text, rest = m.group(1), m.group(2)
        # a 'Then' inside a string would confuse the regex: parse the condition properly
        p = Parser(tokenize(stmt[2:]))
        cond_node = p.expr()
        if not p.accept("Then"):
            raise ParseError("bad If")
        rest = stmt[2:]
        rest_toks = p.t[p.i:]
        cond = self.cond(cond_node)
        if not rest_toks:
            self._emit(f"if ({cond})", comment)
            self._blocks.append({"kind": "if"})
            self._emit_open()
            return
        # single-line If: find 'Else' outside strings at top level
        tail = self._tail_text(stmt, p)
        then_part, else_part = self._split_else(tail)
        then_stmts = split_statements(then_part)
        else_stmts = split_statements(else_part) if else_part is not None else []
        if len(then_stmts) == 1 and not else_stmts and not self._resume_next:
            saved = self._out
            self._out = []
            blocks = self._blocks
            self._blocks = [{"kind": "proc"}]
            self._statement(then_stmts[0])
            inner = self._out
            self._out, self._blocks = saved, blocks
            if len(inner) == 1 and not inner[0].strip().startswith("//"):
                self._emit(f"if ({cond}) {inner[0].strip()}", comment)
                return
        self._emit(f"if ({cond})", comment)
        self._blocks.append({"kind": "if"})
        self._emit_open()
        for s in then_stmts:
            self._statement(s)
        if else_part is not None:
            self._out.append(self._top() + "}")
            self._out.append(self._top() + "else")
            self._out.append(self._top() + "{")
            for s in else_stmts:
                self._statement(s)
        self._blocks.pop()
        self._emit("}")

    @staticmethod
    def _tail_text(stmt: str, p: Parser) -> str:
        # rebuild the text after 'Then' from the original string: locate the token-level 'Then'
        in_str = False
        depth = 0
        i = 0
        while i < len(stmt):
            ch = stmt[i]
            if ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif depth == 0 and stmt[i:i + 4].lower() == "then" and (i == 0 or not stmt[i - 1].isalnum()) \
                        and (i + 4 >= len(stmt) or not (stmt[i + 4].isalnum() or stmt[i + 4] == "_")):
                    return stmt[i + 4:].strip()
            i += 1
        return ""

    @staticmethod
    def _split_else(text: str) -> tuple[str, str | None]:
        in_str = False
        for i in range(len(text)):
            ch = text[i]
            if ch == '"':
                in_str = not in_str
            elif not in_str and text[i:i + 4].lower() == "else" and (i == 0 or not text[i - 1].isalnum()) \
                    and (i + 4 >= len(text) or not text[i + 4].isalnum()):
                return text[:i].strip(), text[i + 4:].strip()
        return text, None

    def _select(self, subject: str, comment) -> None:
        node = parse_expression(subject)
        e = self.ex(node)
        blk = {"kind": "select", "case_open": False}
        cases = self._peek_cases()
        literal = all(c is not None for c in cases) and e.type in ("int", "string") and cases
        if literal:
            want = "num" if e.type == "int" else "str"
            literal = all(all(item[0] == want or (want == "num" and item[0] == "un" and item[2][0] == "num")
                              for item in c) for c in cases if c != "else")
        if literal:
            blk["switch"] = True
            blk["w"] = 2
            self._emit(f"switch ({e.text})", comment)
            self._blocks.append(blk)
            self._emit_open()
            return
        simple = node[0] in ("id", "mem", "me")
        if simple:
            blk["subject"] = node
        else:
            self._label_n += 1
            tmp = f"select{self._label_n}"
            self.proc_locals[tmp] = Var(tmp, e.type or "dynamic", "local")
            blk["subject"] = ("id", tmp)
            blk["temp"] = True
            self._emit("{", comment)
            self._blocks.append({"kind": "selscope"})
            self._emit(f"{'var' if e.type else 'dynamic'} {tmp} = {e.text};")
            self._blocks.pop()
            comment = None
        blk["first"] = True
        self._blocks.append(blk)
        if comment is not None:
            self._emit("", comment)

    def _peek_cases(self):
        """Look ahead in the current procedure for this Select's Case items."""
        body = self.cur_proc.body
        # find our position: the first unprocessed Select in the body is not tracked, so scan all
        # Case lines of the innermost Select that follows the current output point
        idx = getattr(self, "_select_scan", 0)
        out = []
        depth = 0
        started = False
        for j in range(idx, len(body)):
            for stmt in self._split(body[j][0]):
                low = stmt.lower()
                if re.match(r"(?i)^select\s+case\s", stmt):
                    if not started:
                        started = True
                        self._select_scan = j + 1
                        depth = 1
                        continue
                    depth += 1
                elif re.match(r"(?i)^end\s+select$", stmt) and started:
                    depth -= 1
                    if depth == 0:
                        return out
                elif started and depth == 1 and re.match(r"(?i)^case\b", stmt):
                    rest = stmt[4:].strip()
                    if rest.lower() == "else":
                        out.append("else")
                        continue
                    if re.search(r"(?i)\bto\b|^is\b", rest):
                        out.append(None)
                        continue
                    try:
                        items = Parser(tokenize(rest)).args(None)
                    except ParseError:
                        out.append(None)
                        continue
                    out.append(items)
        return out

    def _case(self, rest: str, comment) -> None:
        blk = self._dedent_to("select")
        if blk.get("switch"):
            if blk["case_open"]:
                self._emit("break;")
            blk["case_open"] = True
            if rest.lower() == "else":
                self._out.append(self._top() + INDENT + "default:" + (f"  //{comment}" if comment else ""))
                return
            labels = [self.ex(x).text for x in Parser(tokenize(rest)).args(None)]
            self._out.append(self._top() + INDENT
                             + " ".join(f"case {lbl}:" for lbl in labels) + (f"  //{comment}" if comment else ""))
            return
        subj = blk["subject"]
        ind = self._top()
        if rest.lower() == "else":
            head = "else"
        else:
            conds = []
            p = Parser(tokenize(rest))
            while True:
                if p.accept("Is"):
                    op = p.next().text
                    conds.append(self._compare(op, subj, p.expr()).text)
                else:
                    lo = p.expr()
                    if p.accept("To"):
                        hi = p.expr()
                        conds.append(f"{self._compare('>=', subj, lo).text} && {self._compare('<=', subj, hi).text}")
                    else:
                        conds.append(self._compare("=", subj, lo).text)
                if not p.accept(","):
                    break
            c = " || ".join(f"({x})" if len(conds) > 1 and "&&" in x else x for x in conds)
            head = ("if" if blk["first"] else "else if") + f" ({c})"
        if blk["case_open"]:
            self._out.append(ind + "}")
            head = head if head.startswith("else") or blk["first"] else head
        blk["first"] = False
        blk["case_open"] = True
        self._out.append(ind + head + (f"  //{comment}" if comment else ""))
        self._out.append(ind + "{")

    def _for(self, stmt: str, comment) -> None:
        m = re.match(r"(?i)^for\s+each\s+(\w+)\s+in\s+(.+)$", stmt)
        if m:
            var = self.ex(("id", m.group(1)))
            coll = self.ex(parse_expression(m.group(2)))
            tmp = f"{m.group(1)}_"
            self._emit(f"foreach (var {tmp} in {coll.text})", comment)
            self._blocks.append({"kind": "for"})
            self._emit_open()
            self._emit(f"{var.text} = {tmp};")
            return
        p = Parser(tokenize(stmt[3:]))
        var_node = p.postfix(p.primary())
        p.expect("=")
        start = p.expr()
        p.expect("To")
        end = p.expr()
        step = None
        if p.accept("Step"):
            step = p.expr()
        var = self.ex(var_node)
        t = var.type if var.type in NUMERIC else None
        s = self.coerce(self.ex(start), t)
        e = self.coerce(self.ex(end), t)
        if step is None:
            cond, inc = f"{var.text} <= {e.at(P_REL + 1)}", f"{var.text}++"
        else:
            st = self.ex(step)
            if re.fullmatch(r"-\d+(\.\d+)?", st.text):
                cond = f"{var.text} >= {e.at(P_REL + 1)}"
                inc = f"{var.text}--" if st.text == "-1" else f"{var.text} -= {st.text[1:]}"
            elif re.fullmatch(r"\d+(\.\d+)?", st.text):
                cond = f"{var.text} <= {e.at(P_REL + 1)}"
                inc = f"{var.text}++" if st.text == "1" else f"{var.text} += {st.text}"
            else:
                cond = f"({st.text} >= 0 ? {var.text} <= {e.at(P_REL + 1)} : {var.text} >= {e.at(P_REL + 1)})"
                inc = f"{var.text} += {st.text}"
        self._emit(f"for ({var.text} = {s.text}; {cond}; {inc})", comment)
        self._blocks.append({"kind": "for"})
        self._emit_open()

    def _on_error(self, stmt: str, comment) -> None:
        low = " ".join(stmt.lower().split())
        if low == "on error resume next":
            self._resume_next = True
            self._emit("// On Error Resume Next: each statement below catches its own error", comment)
            return
        if low in ("on error goto 0", "on error goto -1"):
            self._resume_next = False
            if comment is not None:
                self._emit("", comment)
            return
        m = re.match(r"(?i)^on\s+error\s+goto\s+(\w+)$", stmt)
        if m:
            self._resume_next = False
            self._emit("try", comment)
            self._blocks.append({"kind": "try", "label": m.group(1)})
            self._emit_open()
            return
        self.todo += 1
        self._emit(f"// TODO: {stmt}", comment)

    def _redim(self, stmt: str, comment) -> None:
        m = re.match(r"(?i)^redim\s+(preserve\s+)?(\w+)\s*\((.+)\)\s*(?:as\s+(\w+))?$", stmt)
        if not m:
            raise ParseError("bad ReDim")
        preserve, name, bounds, vbtype = m.groups()
        v = self.lookup(name)
        t = map_type(vbtype) if vbtype else ((v.type or "dynamic").rstrip("[]") if v else "dynamic")
        if v is None:
            self.proc_locals[name.lower()] = Var(name, t + "[]", "local", True)
            self._emit(f"{t}[] {name};")
        sizes = []
        for b in bounds.split(","):
            mm = re.match(r"(?i)\s*(.+?)\s+to\s+(.+)\s*$", b)
            sizes.append(self._size_expr(mm.group(2) if mm else b))
        target = v.name if v else name
        if preserve and len(sizes) == 1:
            self._simple(f"Array.Resize(ref {target}, {sizes[0]});", comment)
        else:
            self._simple(f"{target} = new {t}[{', '.join(sizes)}];", comment)

    def _call_statement(self, rest: str, comment) -> None:
        node = parse_expression(rest)
        if node[0] in ("id", "mem", "with"):
            node = ("call", node, [])
        self._simple(self._as_statement(self.ex(node)), comment)

    @staticmethod
    def _as_statement(e: Expr) -> str:
        text = e.text
        if not text.endswith(")") and not text.endswith("]"):
            text += "()"
        if re.match(r"^[\w.]+$", text):
            text += "()"
        # a bare value (cast, property, operator) is not a statement in C#
        if not text.endswith(")") or re.match(r"^\((int|double|bool|string|object|dynamic|float)\)", text) \
                or (text.startswith("(") and _matching_paren(text, 0) == len(text) - 1):
            return f"_ = {text};"
        return text + ";"

    def _assign_or_call(self, stmt: str, comment) -> None:
        toks = tokenize(stmt)
        p = Parser(toks)
        lhs = p.postfix(p.primary())
        if p.accept("="):
            rhs = p.expr()
            if not p.at_end():
                raise ParseError(f"unexpected {p.peek().text!r}")
            return self._assign(lhs, rhs, comment)
        # call statement without parentheses: target args, args...
        if p.at_end():
            if lhs[0] == "call":
                self._simple(self._as_statement(self.ex(lhs)), comment)
            else:
                self._simple(self._as_statement(self.ex(("call", lhs, []))), comment)
            return
        p = Parser(toks)
        target = p.primary()
        while True:
            tok = p.peek()
            if tok is not None and tok.text in (".", "!") and not tok.space_before:
                p.i += 1
                target = ("mem", target, p.ident())
                continue
            if tok is not None and tok.text == "(" and not tok.space_before:
                save = p.i
                p.i += 1
                args = p.args(")")
                nxt = p.peek()
                if nxt is not None and nxt.text in (".", "!") and not nxt.space_before:
                    target = ("call", target, args)
                    continue
                if nxt is None:
                    self._simple(self._as_statement(self.ex(("call", target, args))), comment)
                    return
                p.i = save
            break
        args = p.args(None)
        self._simple(self._as_statement(self.ex(("call", target, args))), comment)

    def _assign(self, lhs, rhs, comment) -> None:
        # property setters that differ in WinForms
        if lhs[0] in ("mem", "with"):
            base = self.ex(lhs[1]) if lhs[0] == "mem" else (self.with_stack[-1] if self.with_stack else Expr("null"))
            name = (lhs[2] if lhs[0] == "mem" else lhs[1]).lower()
            ctl = self._ctl_type(base)
            if ctl:
                setter = CONTROL_SETTERS.get((ctl, name)) or CONTROL_SETTERS.get(("*", name))
                if setter:
                    text, t = setter
                    val = self.coerce(self.ex(rhs), t)
                    v = val.text if text.endswith(" = {v}") else val.at(P_UNARY)  # a cast or an operator follows
                    self._simple(text.replace("{0}", base.at(P_ATOM)).replace("{v}", v) + ";", comment)
                    return
        if lhs[0] == "call" and lhs[1][0] in ("mem", "with"):
            base = self.ex(lhs[1][1]) if lhs[1][0] == "mem" else self.with_stack[-1]
            name = (lhs[1][2] if lhs[1][0] == "mem" else lhs[1][1]).lower()
            ctl = self._ctl_type(base)
            if ctl in ("ListBox", "FileListBox", "DirListBox") and name == "selected":
                idx = self.coerce(self.ex(lhs[2][0]), "int").text
                self._simple(f"{base.at(P_ATOM)}.SetSelected({idx}, {self.coerce(self.ex(rhs), 'bool').text});", comment)
                return
        target = self.ex(lhs)
        value = self.ex(rhs)
        if target.text == "this" or target.text.endswith(".Default"):
            raise ParseError("assignment to a form")
        if target.type and not target.type.startswith(("ctl:", "form:")):
            value = self.coerce(value, target.type)
        self._simple(f"{target.text} = {value.text};", comment)

    # ---- output -----------------------------------------------------------------------------
    def class_source(self, designer: bool = False) -> str:
        """The whole module as a C# file."""
        out = [
            "using System;",
            "using System.Drawing;",
            "using System.Runtime.InteropServices;",
            "using System.Windows.Forms;",
            "using Microsoft.VisualBasic;",
            "using Microsoft.VisualBasic.CompilerServices;",
            "",
            f"namespace {self.namespace}",
            "{",
        ]
        for t in self.extra_types:
            out += [INDENT + ln for ln in t.split("\n")] + [""]
        if self.kind == "Form":
            out.append(f"{INDENT}public partial class {self.name} : Form")
        elif self.kind == "Module":
            out.append(f"{INDENT}public static class {self.name}")
        else:
            out.append(f"{INDENT}public class {self.name}")
        out.append(INDENT + "{")
        body: list[str] = []
        if self.kind == "Form":
            body += [
                f"// VB gives every form a default instance ({self.name}.Show): this keeps that working.",
                f"private static {self.name} defaultInstance;",
                f"public static {self.name} Default",
                "{",
                f"{INDENT}get",
                f"{INDENT}{{",
                f"{INDENT * 2}if (defaultInstance == null || defaultInstance.IsDisposed)",
                f"{INDENT * 3}defaultInstance = new {self.name}();",
                f"{INDENT * 2}return defaultInstance;",
                f"{INDENT}}}",
                "}",
                "",
                f"public {self.name}()",
                "{",
                f"{INDENT}InitializeComponent();",
                "}",
                "",
            ]
        body += self.declarations()
        for proc in self.procs:
            body += self._convert_proc_safely(proc) + [""]
        for c in getattr(self, "trailing_comments", []):
            body.append(f"// {c}".rstrip() if c else "")
        while body and body[-1] == "":
            body.pop()
        out += [(INDENT * 2 + ln) if ln else "" for ln in body]
        out += [INDENT + "}", "}"]
        return "\n".join(out) + "\n"

    def declarations(self) -> list[str]:
        body: list[str] = []
        for decl, comment, leading in self.fields:
            body += [f"// {c}".rstrip() if c else "" for c in leading]
            body.append(decl + (f" //{comment}" if comment else ""))
        if self.fields:
            body.append("")
        if self.declares:
            body += self.declares + [""]
        return body

    def procedure_source(self, name: str) -> str:
        for proc in self.procs:
            if proc.name.lower() == name.lower():
                return "\n".join(self._convert_proc_safely(proc)) + "\n"
        raise KeyError(name)


def _negate(e: Expr) -> Expr:
    """!(a == b) -> a != b, otherwise !x."""
    if e.prec == P_EQ and '"' not in e.text:
        for a, b in ((" == ", " != "), (" != ", " == ")):
            if e.text.count(a) == 1 and e.text.count(" == ") + e.text.count(" != ") == 1:
                return Expr(e.text.replace(a, b), "bool", P_EQ)
    return Expr(f"!{e.at(P_UNARY)}", "bool", P_UNARY)


def _matching_paren(text: str, i: int) -> int:
    depth, in_str = 0, False
    for j in range(i, len(text)):
        ch = text[j]
        if ch == '"' and (j == 0 or text[j - 1] != "\\"):
            in_str = not in_str
        elif not in_str and ch == "(":
            depth += 1
        elif not in_str and ch == ")":
            depth -= 1
            if depth == 0:
                return j
    return -1


# ---------------------------------------------------------------------------
# VB runtime library


def _fn(template: str, params: list[str | None], ret: str | None, defaults: list[str] | None = None):
    def build(conv: ModuleConverter, args) -> Expr:
        es = [conv.ex(a) if a is not None else None for a in args]
        texts = []
        for i, e in enumerate(es):
            t = params[i] if i < len(params) else None
            if e is None:
                texts.append(defaults[i] if defaults and i < len(defaults) and defaults[i] else "default")
                continue
            if e.text.startswith(("Type.Missing",)):
                texts.append("default")
                continue
            texts.append(conv.coerce(e, t).text)
        if "{*}" in template:
            return Expr(template.replace("{*}", ", ".join(texts)), ret)
        return Expr(template.format(*texts) if "{" in template else f"{template}({', '.join(texts)})", ret)
    return build


def _method(name: str, ret: str | None, param: str | None = "string", fallback: str | None = None):
    """``LCase(s)`` -> ``s.ToLower()`` when s is a string, else a VB runtime call."""
    def build(conv: ModuleConverter, args) -> Expr:
        e = conv.ex(args[0])
        if e.type == "string":
            return Expr(f"{e.at(P_ATOM)}.{name}", ret)
        if fallback:
            return Expr(f"{fallback}({e.text})", ret)
        return Expr(f"{conv.coerce(e, param).at(P_ATOM)}.{name}", ret)
    return build


def _iif(conv: ModuleConverter, args) -> Expr:
    c = conv.cond(args[0])
    a, b = conv.ex(args[1]), conv.ex(args[2])
    if a.type == b.type and a.type is not None:
        return Expr(f"{c} ? {a.at(P_COND + 1)} : {b.at(P_COND + 1)}", a.type, P_COND)
    if "string" in (a.type, b.type):
        return Expr(f"{c} ? {conv.coerce(a, 'string').at(P_COND + 1)} : {conv.coerce(b, 'string').at(P_COND + 1)}",
                    "string", P_COND)
    return Expr(f"{c} ? (dynamic){a.at(P_UNARY)} : {b.at(P_COND + 1)}", None, P_COND)


def _isnull(conv: ModuleConverter, args) -> Expr:
    e = conv.ex(args[0])
    if e.type in NUMERIC or e.type == "bool":
        return Expr("false", "bool")
    return Expr(f"{e.at(P_EQ)} == null", "bool", P_EQ)


def _msgbox(conv: ModuleConverter, args) -> Expr:
    es = [conv.ex(a) if a is not None else None for a in args]
    prompt = es[0].text if es else '""'
    style = conv.coerce(es[1], "MsgBoxStyle").text if len(es) > 1 and es[1] is not None else "MsgBoxStyle.OkOnly"
    parts = [prompt, style]
    if len(es) > 2 and es[2] is not None:
        parts.append(es[2].text)
    return Expr(f"Interaction.MsgBox({', '.join(parts)})", "MsgBoxResult")


def _len(conv: ModuleConverter, args) -> Expr:
    e = conv.ex(args[0])
    if e.type == "string":
        return Expr(f"{e.at(P_ATOM)}.Length", "int")
    return Expr(f"Strings.Len({conv.coerce(e, 'string').text})", "int")


def _replace(conv: ModuleConverter, args) -> Expr:
    es = [conv.coerce(conv.ex(a), "string") for a in args[:3]]
    if len(args) == 3:
        return Expr(f"{es[0].at(P_ATOM)}.Replace({es[1].text}, {es[2].text})", "string")
    rest = [conv.ex(a).text if a is not None else "default" for a in args[3:]]
    return Expr(f"Strings.Replace({', '.join(e.text for e in es + [Expr(r) for r in rest])})", "string")


def _cast_fn(to: str):
    def build(conv: ModuleConverter, args) -> Expr:
        e = conv.ex(args[0])
        if e.type == to:
            return e
        return Expr(f"{CONVERT_TO[to]}({e.text})", to)
    return build


def _ubound(conv: ModuleConverter, args) -> Expr:
    e = conv.ex(args[0])
    if len(args) > 1:
        dim = conv.ex(args[1]).text
        return Expr(f"{e.at(P_ATOM)}.GetUpperBound({dim} - 1)", "int")
    return Expr(f"{e.at(P_ATOM)}.GetUpperBound(0)", "int")


def _array(conv: ModuleConverter, args) -> Expr:
    return Expr("new object[] { " + ", ".join(conv.ex(a).text for a in args) + " }", "object[]")


def _chr(conv: ModuleConverter, args) -> Expr:
    e = conv.ex(args[0])
    if re.fullmatch(r"\d+", e.text):
        return Expr(cs_string(chr(int(e.text))), "string")
    return Expr(f"Strings.Chr({conv.coerce(e, 'int').text}).ToString()", "string")


def _nullary(text: str, t: str | None):
    return lambda conv, args: Expr(text, t)


BUILTINS = {
    "len": _len,
    "lcase": _method("ToLower()", "string", fallback="Strings.LCase"),
    "ucase": _method("ToUpper()", "string", fallback="Strings.UCase"),
    "trim": _method("Trim()", "string", fallback="Strings.Trim"),
    "ltrim": _method("TrimStart()", "string", fallback="Strings.LTrim"),
    "rtrim": _method("TrimEnd()", "string", fallback="Strings.RTrim"),
    "left": _fn("Strings.Left", ["string", "int"], "string"),
    "right": _fn("Strings.Right", ["string", "int"], "string"),
    "mid": _fn("Strings.Mid", ["string", "int", "int"], "string"),
    "instr": _fn("Strings.InStr", [None, None, None, None], "int"),
    "instrrev": _fn("Strings.InStrRev", ["string", "string", "int", None], "int"),
    "strreverse": _fn("Strings.StrReverse", ["string"], "string"),
    "replace": _replace,
    "space": _fn("new string(' ', {0})", ["int"], "string"),
    "string": _fn("Strings.StrDup", ["int", None], "string"),
    "strcomp": _fn("Strings.StrComp", ["string", "string", None], "int"),
    "strconv": _fn("Strings.StrConv", ["string", None, None], "string"),
    "split": _fn("Strings.Split", ["string", "string", "int", None], "string[]"),
    "join": _fn("Strings.Join", [None, "string"], "string"),
    "format": _fn("Strings.Format", [None, "string"], "string"),
    "chr": _chr, "chrw": _chr,
    "asc": _fn("Strings.Asc", ["string"], "int"), "ascw": _fn("Strings.AscW", ["string"], "int"),
    "hex": _fn("Conversion.Hex", [None], "string"), "oct": _fn("Conversion.Oct", [None], "string"),
    "str": _fn("Conversion.Str", [None], "string"),
    "val": _fn("Conversion.Val", [None], "double"),
    "int": _fn("Conversion.Int", ["double"], "double"),
    "fix": _fn("Conversion.Fix", ["double"], "double"),
    "cint": _cast_fn("int"), "clng": _cast_fn("int"), "cbyte": _cast_fn("byte"),
    "csng": _cast_fn("float"), "cdbl": _cast_fn("double"), "ccur": _cast_fn("decimal"),
    "cdec": _cast_fn("decimal"), "cstr": _cast_fn("string"), "cbool": _cast_fn("bool"),
    "cdate": _cast_fn("DateTime"), "cvar": lambda conv, a: Expr(f"(object){conv.ex(a[0]).at(P_UNARY)}", "object", P_UNARY),
    "isnumeric": _fn("Information.IsNumeric", [None], "bool"),
    "isdate": _fn("Information.IsDate", [None], "bool"),
    "isarray": _fn("Information.IsArray", [None], "bool"),
    "isobject": _fn("({0} is object)", [None], "bool"),
    "isnull": _isnull, "isempty": _isnull, "ismissing": _isnull,
    "abs": _fn("Math.Abs", [None], None), "sqr": _fn("Math.Sqrt", ["double"], "double"),
    "sin": _fn("Math.Sin", ["double"], "double"), "cos": _fn("Math.Cos", ["double"], "double"),
    "tan": _fn("Math.Tan", ["double"], "double"), "atn": _fn("Math.Atan", ["double"], "double"),
    "exp": _fn("Math.Exp", ["double"], "double"), "log": _fn("Math.Log", ["double"], "double"),
    "sgn": _fn("Math.Sign", ["double"], "int"), "round": _fn("Math.Round", ["double", "int"], "double"),
    "rnd": _nullary("VBMath.Rnd()", "float"),
    "now": _nullary("DateTime.Now", "DateTime"), "date": _nullary("DateTime.Today", "DateTime"),
    "time": _nullary("DateTime.Now", "DateTime"), "timer": _nullary("DateAndTime.Timer", "double"),
    "year": _fn("DateAndTime.Year", ["DateTime"], "int"), "month": _fn("DateAndTime.Month", ["DateTime"], "int"),
    "day": _fn("DateAndTime.Day", ["DateTime"], "int"), "hour": _fn("DateAndTime.Hour", ["DateTime"], "int"),
    "minute": _fn("DateAndTime.Minute", ["DateTime"], "int"),
    "second": _fn("DateAndTime.Second", ["DateTime"], "int"),
    "weekday": _fn("DateAndTime.Weekday", ["DateTime"], "int"),
    "dateadd": _fn("DateAndTime.DateAdd", ["string", "double", None], "DateTime"),
    "datediff": _fn("DateAndTime.DateDiff", ["string", None, None], "long"),
    "dateserial": _fn("DateAndTime.DateSerial", ["int", "int", "int"], "DateTime"),
    "timeserial": _fn("DateAndTime.TimeSerial", ["int", "int", "int"], "DateTime"),
    "rgb": _fn("Information.RGB", ["int", "int", "int"], "int"),
    "qbcolor": _fn("Information.QBColor", ["int"], "int"),
    "iif": _iif,
    "choose": _fn("Interaction.Choose({*})", ["double"], "object"),
    "switch": _fn("Interaction.Switch({*})", [], "object"),
    "erl": _nullary("Information.Erl()", "int"),
    "msgbox": _msgbox,
    "inputbox": _fn("Interaction.InputBox", ["string", "string", "string", "int", "int"], "string"),
    "shell": _fn("Interaction.Shell", ["string", None, None, None], "int"),
    "createobject": _fn("Interaction.CreateObject", ["string", None], "object"),
    "getobject": _fn("Interaction.GetObject", [None, None], "object"),
    "environ": _fn("Interaction.Environ", [None], "string"),
    "command": _nullary("Interaction.Command()", "string"),
    "getsetting": _fn("Interaction.GetSetting", ["string", "string", "string", "string"], "string"),
    "dir": _fn("FileSystem.Dir", [None, None], "string"),
    "filelen": _fn("FileSystem.FileLen", ["string"], "long"),
    "curdir": _nullary("FileSystem.CurDir()", "string"),
    "doevents": _nullary("Application.DoEvents()", "void"),
    "ubound": _ubound,
    "lbound": lambda conv, a: Expr("0", "int"),
    "array": _array,
    "typename": _fn("Information.TypeName", [None], "string"),
    "vartype": _fn("(int)Information.VarType({0})", [None], "int"),
    "err": _nullary("Information.Err()", "ErrObject"),
}

APP_MEMBERS = {
    "path": Expr("Application.StartupPath", "string"),
    "exename": Expr("System.IO.Path.GetFileNameWithoutExtension(Application.ExecutablePath)", "string"),
    "title": Expr("Application.ProductName", "string"),
    "productname": Expr("Application.ProductName", "string"),
    "companyname": Expr("Application.CompanyName", "string"),
    "major": Expr("System.Reflection.Assembly.GetExecutingAssembly().GetName().Version.Major", "int"),
    "minor": Expr("System.Reflection.Assembly.GetExecutingAssembly().GetName().Version.Minor", "int"),
    "revision": Expr("System.Reflection.Assembly.GetExecutingAssembly().GetName().Version.Build", "int"),
    "previnstance": Expr("(System.Diagnostics.Process.GetProcessesByName(System.Diagnostics.Process.GetCurrentProcess().ProcessName).Length > 1)", "bool"),
    "hinstance": Expr("Marshal.GetHINSTANCE(typeof(Program).Module)", None),
}

# reading control properties: (control, property) -> (C# with {0} = control, type)
CONTROL_PROPS = {
    ("*", "caption"): ("{0}.Text", "string"),
    ("*", "text"): ("{0}.Text", "string"),
    ("*", "enabled"): ("{0}.Enabled", "bool"),
    ("*", "visible"): ("{0}.Visible", "bool"),
    ("*", "tag"): ("{0}.Tag", "object"),
    ("*", "hwnd"): ("{0}.Handle.ToInt32()", "int"),
    ("*", "tabindex"): ("{0}.TabIndex", "int"),
    ("*", "forecolor"): ("ColorTranslator.ToOle({0}.ForeColor)", "int"),
    ("*", "backcolor"): ("ColorTranslator.ToOle({0}.BackColor)", "int"),
    ("*", "left"): ("({0}.Left * 15)", "int"),
    ("*", "top"): ("({0}.Top * 15)", "int"),
    ("*", "width"): ("({0}.Width * 15)", "int"),
    ("*", "height"): ("({0}.Height * 15)", "int"),
    ("*", "name"): ("{0}.Name", "string"),
    ("*", "tooltiptext"): ("toolTip1.GetToolTip({0})", "string"),
    ("*", "index"): ("(int){0}.Tag", "int"),
    ("CheckBox", "value"): ("(int){0}.CheckState", "int"),
    ("OptionButton", "value"): ("{0}.Checked", "bool"),
    ("HScrollBar", "value"): ("{0}.Value", "int"),
    ("VScrollBar", "value"): ("{0}.Value", "int"),
    ("HScrollBar", "max"): ("{0}.Maximum", "int"),
    ("VScrollBar", "max"): ("{0}.Maximum", "int"),
    ("HScrollBar", "min"): ("{0}.Minimum", "int"),
    ("VScrollBar", "min"): ("{0}.Minimum", "int"),
    ("Timer", "interval"): ("{0}.Interval", "int"),
    ("Menu", "checked"): ("{0}.Checked", "bool"),
    ("ListBox", "listindex"): ("{0}.SelectedIndex", "int"),
    ("ComboBox", "listindex"): ("{0}.SelectedIndex", "int"),
    ("ListBox", "listcount"): ("{0}.Items.Count", "int"),
    ("ComboBox", "listcount"): ("{0}.Items.Count", "int"),
    ("ListBox", "selcount"): ("{0}.SelectedItems.Count", "int"),
    ("ListBox", "text"): ("Convert.ToString({0}.SelectedItem)", "string"),
    ("TextBox", "selstart"): ("{0}.SelectionStart", "int"),
    ("TextBox", "sellength"): ("{0}.SelectionLength", "int"),
    ("TextBox", "seltext"): ("{0}.SelectedText", "string"),
    ("TextBox", "locked"): ("{0}.ReadOnly", "bool"),
    ("TextBox", "maxlength"): ("{0}.MaxLength", "int"),
    ("Form", "windowstate"): ("(int){0}.WindowState", "int"),
}
CONTROL_SETTERS = {
    ("CheckBox", "value"): ("{0}.CheckState = (CheckState){v}", "int"),
    ("*", "caption"): ("{0}.Text = {v}", "string"),
    ("*", "text"): ("{0}.Text = {v}", "string"),
    ("*", "forecolor"): ("{0}.ForeColor = ColorTranslator.FromOle({v})", "int"),
    ("*", "backcolor"): ("{0}.BackColor = ColorTranslator.FromOle({v})", "int"),
    ("*", "left"): ("{0}.Left = {v} / 15", "int"),
    ("*", "top"): ("{0}.Top = {v} / 15", "int"),
    ("*", "width"): ("{0}.Width = {v} / 15", "int"),
    ("*", "height"): ("{0}.Height = {v} / 15", "int"),
    ("*", "enabled"): ("{0}.Enabled = {v}", "bool"),
    ("*", "visible"): ("{0}.Visible = {v}", "bool"),
    ("*", "tooltiptext"): ("toolTip1.SetToolTip({0}, {v})", "string"),
    ("HScrollBar", "value"): ("{0}.Value = {v}", "int"),
    ("VScrollBar", "value"): ("{0}.Value = {v}", "int"),
    ("HScrollBar", "max"): ("{0}.Maximum = {v}", "int"),
    ("VScrollBar", "max"): ("{0}.Maximum = {v}", "int"),
    ("Timer", "interval"): ("{0}.Interval = {v}", "int"),
    ("OptionButton", "value"): ("{0}.Checked = {v}", "bool"),
    ("Menu", "checked"): ("{0}.Checked = {v}", "bool"),
    ("ListBox", "listindex"): ("{0}.SelectedIndex = {v}", "int"),
    ("ComboBox", "listindex"): ("{0}.SelectedIndex = {v}", "int"),
    ("TextBox", "selstart"): ("{0}.SelectionStart = {v}", "int"),
    ("TextBox", "sellength"): ("{0}.SelectionLength = {v}", "int"),
    ("TextBox", "seltext"): ("{0}.SelectedText = {v}", "string"),
    ("TextBox", "locked"): ("{0}.ReadOnly = {v}", "bool"),
    ("Form", "windowstate"): ("{0}.WindowState = (FormWindowState){v}", "int"),
}


def _m(template: str, ret: str | None, params: list[str | None] = ()):
    def build(conv: ModuleConverter, base: Expr, args: list[Expr]) -> Expr:
        texts = [conv.coerce(a, params[i] if i < len(params) else None).text for i, a in enumerate(args)]
        return Expr(template.replace("{0}", base.at(P_ATOM)).replace("{*}", ", ".join(texts)), ret)
    return build


def _additem(conv, base, args):
    if len(args) > 1:
        return Expr(f"{base.at(P_ATOM)}.Items.Insert({conv.coerce(args[1], 'int').text}, {args[0].text})", "void")
    return Expr(f"{base.at(P_ATOM)}.Items.Add({args[0].text})", "int")


_LISTS = ("ListBox", "ComboBox", "FileListBox", "DirListBox", "DriveListBox")
CONTROL_METHODS = {
    ("*", "setfocus"): _m("{0}.Focus()", "bool"),
    ("*", "refresh"): _m("{0}.Refresh()", "void"),
    ("*", "zorder"): _m("{0}.BringToFront()", "void"),
    ("Form", "show"): _m("{0}.Show()", "void"),
    ("Form", "hide"): _m("{0}.Hide()", "void"),
    ("Form", "cls"): _m("{0}.Invalidate()", "void"),
    ("TextBox", "clear"): _m("{0}.Clear()", "void"),
}
for _c in _LISTS:
    CONTROL_METHODS[(_c, "additem")] = _additem
    CONTROL_METHODS[(_c, "removeitem")] = _m("{0}.Items.RemoveAt({*})", "void", ["int"])
    CONTROL_METHODS[(_c, "clear")] = _m("{0}.Items.Clear()", "void")
    CONTROL_METHODS[(_c, "list")] = _m("Convert.ToString({0}.Items[{*}])", "string", ["int"])
    CONTROL_METHODS[(_c, "selected")] = _m("{0}.GetSelected({*})", "bool", ["int"])
    CONTROL_METHODS[(_c, "itemdata")] = _m("0 /* ItemData({*}) */", "int", ["int"])


# ---------------------------------------------------------------------------


def convert_module(name: str, kind: str, vb_text: str, project: ProjectSymbols | None = None,
                   namespace: str = "VbProject") -> str:
    return ModuleConverter(name, kind, vb_text, project, namespace).class_source()
