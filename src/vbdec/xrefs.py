"""Cross-references and search over a whole program.

:class:`XrefIndex` walks every procedure once and records what it refers to:

* ``proc``    calls to the program's own procedures (``Form1.Command1_Click``)
* ``string``  string literals
* ``api``     runtime functions, ``Declare`` functions and other imports
* ``member``  properties and methods of controls, forms and classes
  (``Text1.Text``, ``Form1.Caption``; ``Me`` is shown as the object's name)
* ``global``  module-level variables (``g_4030A0``) and public variables

Each reference keeps the procedure and, where the code view has one, the
instruction address, so a viewer can jump to it. :meth:`XrefIndex.search`
finds text in names, strings, the assembly and the decompiled source;
:func:`find_bytes` finds a byte pattern (``"8B 45 ?? 50"``) in the file.
"""
from __future__ import annotations

import ast
import bisect
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .pe import PEError, PEImage
from .vb6.procedures import Procedure

KINDS = ("proc", "string", "api", "member", "global")
KIND_LABELS = {
    "proc": "Procedure",
    "string": "String",
    "api": "API / runtime",
    "member": "Member",
    "global": "Variable",
}
SCOPES = ("names", "strings", "code", "source")

_STRING = re.compile(r"^(['\"])(.*)\1$", re.DOTALL)
_CALL_IMM = re.compile(r"^0x([0-9a-f]+)$")
_ABS_MEM = re.compile(r"\[0x([0-9a-f]+)\]")
_GLOBAL = re.compile(r"\bg_[0-9A-F]+\b")
_MEMBER = re.compile(r"\b([A-Za-z_]\w*)(?:\(\d+\))?\.([A-Za-z_]\w*)")
_PCODE_STRING = re.compile(r'"((?:[^"]|"")*)"')


_QUALIFIED = re.compile(r"\b(\w+)\.(\w+)\b")
_WORD = re.compile(r"\b\w+\b")


@dataclass(frozen=True)
class Ref:
    kind: str  # one of KINDS
    target: str  # what is referred to: "Form1.Load", "Hello", "MsgBox", "Text1.Text"
    proc: Procedure  # where the reference is
    address: int | None = None  # instruction address; None: only seen in the decompiled source
    text: str = ""  # the assembly or source line

    @property
    def where(self) -> str:
        at = f" @ {self.address:08X}" if self.address is not None else ""
        return f"{self.proc.qualified_name}{at}"


@dataclass
class Hit:
    scope: str  # names / strings / code / source / bytes
    text: str
    proc: Procedure | None = None
    address: int | None = None
    line: int | None = None  # line number in the procedure's source (scope "source")

    @property
    def where(self) -> str:
        if self.proc is None:
            return f"{self.address:08X}" if self.address is not None else ""
        if self.address is not None:
            return f"{self.proc.qualified_name} @ {self.address:08X}"
        if self.line is not None:
            return f"{self.proc.qualified_name}, line {self.line}"
        return self.proc.qualified_name


@dataclass
class _ProcInfo:
    lines: list = field(default_factory=list)
    source: str = ""
    addresses: set = field(default_factory=set)
    has_source: bool = False


class XrefIndex:
    """References of every procedure of a project, built once on :meth:`build`.

    ``lines_for(proc)`` gives a procedure's code rows (:class:`vbdec.disasm.Line`),
    ``notes_for(proc, lines)`` the named object calls of native code and
    ``source_for(proc)`` its decompiled VB. Each defaults to building its own.
    """

    def __init__(self, project, procs: list[Procedure], *,
                 lines_for: Callable | None = None, notes_for: Callable | None = None,
                 source_for: Callable | None = None, sources=None, resolver=None,
                 lite: bool = False, with_source: bool = True):
        """``lite``: native code is read with :meth:`Disassembler.lite_procedure` (fast).
        ``with_source=False`` leaves the decompiled source out of the index (large
        programs: decompiling every procedure takes long); :meth:`ensure_source` adds it."""
        self.lite = lite
        self.with_source = with_source
        self._seen: set = set()
        self.project = project
        self.procs = procs
        self._lines_for = lines_for
        self._notes_for = notes_for
        self._source_for = source_for
        self._sources = sources
        self._resolver = resolver
        self._dis = None
        self._pdis = None
        self.refs: list[Ref] = []
        self.by_target: dict[tuple[str, str], list[Ref]] = {}
        self.by_proc: dict[int, list[Ref]] = {}
        self.has_source = False
        self.info: dict[int, _ProcInfo] = {}
        self.errors: dict[str, str] = {}
        self._built = False

    # ---- building -----------------------------------------------------------------
    def build(self, progress: Callable[[int, int], None] | None = None) -> XrefIndex:
        if self._built:
            return self
        p = self.project
        self._by_addr = {pr.address: pr for pr in self.procs}
        self._controls = self._control_names()
        self._objects = {o.name for o in p.objects}
        self._declares = {d.function for d in getattr(p, "declares", [])}
        self._publics = {o.name: {v.name for v in o.public_vars} for o in p.objects}
        if self._resolver is None and self._notes_for is None:
            try:
                from .vb6.members import MemberTables
                from .vb6.objcalls import ObjectCallResolver

                self._resolver = ObjectCallResolver(p, self.procs, MemberTables.builtin())
            except Exception:  # names of object calls are a help only
                self._resolver = None
        if p.is_native and self._dis is None:
            from .disasm import Disassembler

            self._dis = Disassembler(p.image)
        if not p.is_native and self._pdis is None:
            from .pcode.disasm import PCodeDisassembler

            self._pdis = PCodeDisassembler(p, self.procs)
        for i, pr in enumerate(self.procs):
            if progress:
                progress(i, len(self.procs))
            info = _ProcInfo()
            self.info[id(pr)] = info
            try:
                info.lines = list(self._lines(pr))
            except Exception as exc:  # one bad procedure never stops the index
                self.errors[pr.qualified_name] = f"code: {exc}"
            info.addresses = {ln.address for ln in info.lines}
            if pr.kind == "native":
                self._native_refs(pr, info)
            else:
                self._pcode_refs(pr, info)
            if self.with_source:
                self._add_source(pr, info)
        self._built = True
        self.has_source = self.with_source
        return self

    def _add_source(self, pr: Procedure, info: _ProcInfo) -> None:
        try:
            info.source = self._source(pr)
        except Exception as exc:
            self.errors[pr.qualified_name] = f"source: {exc}"
        self._source_refs(pr, info, members=pr.kind != "native")
        info.has_source = True

    def ensure_source(self, progress: Callable[[int, int], None] | None = None) -> None:
        """Decompile the procedures not decompiled yet (for source search on large programs)."""
        self.build()
        for i, pr in enumerate(self.procs):
            if progress:
                progress(i, len(self.procs))
            info = self.info[id(pr)]
            if not info.has_source:
                self._add_source(pr, info)
        self.has_source = True

    def _add(self, ref: Ref) -> None:
        key = (ref.kind, ref.target)
        dup = (key, id(ref.proc), ref.address, ref.text)
        if dup in self._seen:
            return
        self._seen.add(dup)
        self.by_target.setdefault(key, []).append(ref)
        self.refs.append(ref)
        self.by_proc.setdefault(id(ref.proc), []).append(ref)

    def _control_names(self) -> set[str]:
        names = set()
        for o in self.project.objects:
            if o.form:
                for ctl in o.form.root.walk():
                    names.add(ctl.name)
        return names

    def _lines(self, pr: Procedure):
        if self._lines_for is not None:
            return self._lines_for(pr)
        if pr.kind == "native":
            if self._dis is None:
                from .disasm import Disassembler

                self._dis = Disassembler(self.project.image)
            return self._dis.lite_procedure(pr.address) if self.lite else self._dis.procedure(pr.address)
        if pr.kind == "pcode":
            from .pcode.disasm import PCodeDisassembler, pcode_lines

            if self._pdis is None:
                self._pdis = PCodeDisassembler(self.project, self.procs)
            return pcode_lines(self.project.image, pr, self._pdis.procedure(pr))
        return []

    def _source(self, pr: Procedure) -> str:
        if self._source_for is not None:
            return self._source_for(pr)
        if self._sources is None:
            from .vb6.source import SourceBuilder

            self._sources = SourceBuilder(self.project, self.procs, resolver=self._resolver)
        return self._sources.procedure(pr)

    def _notes(self, pr: Procedure, lines) -> dict:
        if self._notes_for is not None:
            return self._notes_for(pr, lines) or {}
        if self._resolver is None:
            return {}
        try:
            return self._resolver.resolve(pr, lines)
        except Exception:
            return {}

    def _member_target(self, pr: Procedure, obj: str, member: str) -> str:
        return f"{pr.obj.name if obj == 'Me' else obj}.{member}"

    def _native_refs(self, pr: Procedure, info: _ProcInfo) -> None:
        notes = self._notes(pr, info.lines)
        iat = set(self._dis.imports) if self._dis is not None else set()
        for ln in info.lines:
            text = ln.text()
            note = notes.get(ln.address)
            if note is not None:
                if note.procedure is not None:
                    self._add(Ref("proc", note.procedure.qualified_name, pr, ln.address, ln.text(note.text)))
                elif note.member and note.target and note.shown and note.invoke != "runtime":
                    self._add(Ref("member", self._member_target(pr, note.target, note.member), pr,
                                  ln.address, ln.text(note.text)))
            if ln.mnemonic in ("call", "jmp") and (m := _CALL_IMM.match(ln.operands)):
                callee = self._by_addr.get(int(m.group(1), 16))
                if callee is not None and callee is not pr:
                    self._add(Ref("proc", callee.qualified_name, pr, ln.address, text))
            c = ln.comment
            if c:
                sm = _STRING.match(c)
                if sm:
                    try:
                        s = ast.literal_eval(c)  # repr() of a str, made by the disassembler
                    except (ValueError, SyntaxError):
                        s = sm.group(2)
                    self._add(Ref("string", s, pr, ln.address, text))
                elif re.match(r"^[\w.!@]+$", c):
                    self._add(Ref("api", c.split("!")[-1], pr, ln.address, text))
            for m in _ABS_MEM.finditer(ln.operands):
                addr = int(m.group(1), 16)
                if addr not in iat and self.project.image.is_valid_va(addr):
                    self._add(Ref("global", f"g_{addr:X}", pr, ln.address, text))

    def _pcode_refs(self, pr: Procedure, info: _ProcInfo) -> None:
        pdis = self._pdis
        insns = []
        if pdis is not None:
            try:
                insns = pdis.procedure(pr)
            except Exception:
                insns = []
        by_addr = {ln.address: ln for ln in info.lines}
        for ins in insns:
            ln = by_addr.get(ins.address)
            text = ln.text() if ln is not None else ins.text()
            for ent in ins.pool.values():
                if ent is None:
                    continue
                if ent.kind == "string":
                    self._add(Ref("string", ent.text, pr, ins.address, text))
                elif ent.kind == "procedure":
                    callee = self._by_addr.get(ent.target)
                    name = callee.qualified_name if callee is not None else ent.text
                    if name:
                        self._add(Ref("proc", name, pr, ins.address, text))
                elif ent.kind in ("import", "declare") and ent.text:
                    self._add(Ref("api", ent.text.split("!")[-1], pr, ins.address, text))
        if not insns:  # rows from elsewhere (e.g. a cache): strings and calls from their text
            for ln in info.lines:
                text = ln.text()
                for s in _PCODE_STRING.findall(ln.operands):
                    self._add(Ref("string", s.replace('""', '"'), pr, ln.address, text))

    def _source_refs(self, pr: Procedure, info: _ProcInfo, members: bool) -> None:
        lines = info.source.splitlines()
        mine = self.by_proc.get(id(pr), [])
        seen_api = {r.target for r in mine if r.kind == "api"}
        seen_global = {r.target for r in mine if r.kind == "global"}
        for n, line in enumerate(lines, 1):
            body = line.strip()
            if not body or body.startswith("'"):
                continue
            code = _PCODE_STRING.sub('""', body)
            for g in _GLOBAL.findall(code):
                if g not in seen_global:
                    seen_global.add(g)
                    self._add(Ref("global", g, pr, None, body))
            if members:
                for obj, member in _MEMBER.findall(code):
                    if obj == "Me" or obj in self._controls or obj in self._objects or obj in ("App", "Screen",
                                                                                                "Err", "Clipboard",
                                                                                                "Printer"):
                        self._add(Ref("member", self._member_target(pr, obj, member), pr, None, body))
                for name in self._declares:
                    if name not in seen_api and re.search(rf"\b{re.escape(name)}\b", code):
                        self._add(Ref("api", name, pr, None, body))
            own = self._publics.get(pr.obj.name, set())
            found = set()
            for owner, v in _QUALIFIED.findall(code):
                if v in self._publics.get(owner, ()):
                    found.add((owner, v))
            if own:
                for w in _WORD.findall(code):
                    if w in own:
                        found.add((pr.obj.name, w))
            for owner, v in sorted(found):
                self._add(Ref("global", f"{owner}.{v}", pr, None, body))

    # ---- queries ------------------------------------------------------------------
    def targets(self, kind: str | None = None) -> list[tuple[str, str, int]]:
        """(kind, target, count) for every referred-to thing, sorted."""
        self.build()
        out = [(k, t, len(v)) for (k, t), v in self.by_target.items() if kind is None or k == kind]
        return sorted(out, key=lambda x: (KINDS.index(x[0]), x[1].lower()))

    def refs_to(self, target: str, kind: str | None = None, exact: bool = True) -> list[Ref]:
        """References to ``target`` (case-insensitive; ``exact=False`` matches a part of it)."""
        self.build()
        want = target.lower()
        out = []
        for (k, t), lst in self.by_target.items():
            if kind is not None and k != kind:
                continue
            if (t.lower() == want) if exact else (want in t.lower()):
                out.extend(lst)
        return sorted(out, key=lambda r: (r.proc.qualified_name, r.address or 0))

    def callers(self, proc: Procedure) -> list[Ref]:
        """Where ``proc`` is called from (also as an event handler it has none)."""
        return self.refs_to(proc.qualified_name, "proc")

    def refs_from(self, proc: Procedure, kind: str | None = None) -> list[Ref]:
        """Everything ``proc`` refers to."""
        self.build()
        return [r for r in self.by_proc.get(id(proc), []) if kind is None or r.kind == kind]

    def proc_at(self, address: int) -> Procedure | None:
        """The procedure whose code holds ``address``.  Before the index is built this
        is the nearest procedure that starts at or before it (no further than the next one)."""
        if not self._built:
            return self._proc_near(address)
        if getattr(self, "_ranges", None) is None:
            rows = []
            for pr in self.procs:
                if pr.kind == "pcode":
                    rows.append((pr.body_start, pr.body_start + pr.body_size, pr))
                else:
                    ls = self.info.get(id(pr), _ProcInfo()).lines
                    if ls:
                        rows.append((ls[0].address, ls[-1].address + max(1, len(ls[-1].raw)), pr))
            rows.sort(key=lambda r: r[0])
            self._ranges, self._starts = rows, [r[0] for r in rows]
        k = bisect.bisect_right(self._starts, address)
        for lo, hi, pr in reversed(self._ranges[max(0, k - 8):k]):
            if pr.kind == "pcode" and lo <= address < hi:
                return pr
            if lo <= address < hi and self.line_at(pr, address) is not None:
                return pr
        return None

    def _proc_near(self, address: int) -> Procedure | None:
        if getattr(self, "_near", None) is None:
            rows = sorted(((pr.body_start if pr.kind == "pcode" else pr.address), i)
                          for i, pr in enumerate(self.procs))
            self._near = ([a for a, _ in rows], [self.procs[i] for _, i in rows])
        starts, order = self._near
        k = bisect.bisect_right(starts, address) - 1
        if k < 0:
            return None
        pr = order[k]
        if pr.kind == "pcode":
            return pr if address < pr.body_start + pr.body_size else None
        nxt = starts[k + 1] if k + 1 < len(starts) else pr.address + 0x10000
        return pr if address < min(nxt, pr.address + 0x10000) else None

    def line_at(self, proc: Procedure, address: int):
        """The code row of ``proc`` that holds ``address`` (also inside an instruction)."""
        self.build()
        for ln in self.info.get(id(proc), _ProcInfo()).lines:
            if ln.address <= address < ln.address + max(1, len(ln.raw)):
                return ln
        return None

    def source(self, proc: Procedure) -> str:
        self.build()
        return self.info[id(proc)].source

    @property
    def built(self) -> bool:
        return self._built

    def search(self, query: str, scopes: Iterable[str] = SCOPES, regex: bool = False,
               case: bool = False, limit: int = 5000,
               progress: Callable[[int, int], None] | None = None) -> list[Hit]:
        """Text search: names (objects, procedures, controls, declares, variables), string
        literals, assembly lines and decompiled source lines.  Names alone need no index."""
        flags = 0 if case else re.IGNORECASE
        pat = re.compile(query if regex else re.escape(query), flags)
        scopes = set(scopes)
        if scopes - {"names"}:
            self.build()
        hits: list[Hit] = []

        def add(h: Hit) -> bool:
            hits.append(h)
            return len(hits) >= limit

        if "names" in scopes:
            for o in self.project.objects:
                if pat.search(o.name) and add(Hit("names", f"{o.kind} {o.name}")):
                    return hits
                if o.form:
                    for ctl in o.form.root.walk():
                        if pat.search(ctl.name) and add(Hit("names", f"control {o.name}.{ctl.name} : {ctl.type_name}")):
                            return hits
                for v in o.public_vars:
                    if pat.search(v.name) and add(Hit("names", f"variable {o.name}.{v.name}")):
                        return hits
            for pr in self.procs:
                if pat.search(pr.qualified_name) and add(Hit("names", f"procedure {pr.qualified_name}", pr, None)):
                    return hits
            for d in getattr(self.project, "declares", []):
                if pat.search(d.function) and add(Hit("names", f'declare {d.function} Lib "{d.library}"')):
                    return hits
        if "strings" in scopes:
            for (k, t), lst in sorted(self.by_target.items(), key=lambda x: x[0][1]):
                if k == "string" and pat.search(t):
                    for r in lst:
                        if add(Hit("strings", repr(t)[1:-1] if t else "", r.proc, r.address)):
                            return hits
        if "code" in scopes:
            for i, pr in enumerate(self.procs):
                if progress and i % 50 == 0:
                    progress(i, len(self.procs))
                for ln in self.info[id(pr)].lines:
                    t = ln.text()
                    if pat.search(t) and add(Hit("code", t, pr, ln.address)):
                        return hits
        if "source" in scopes:
            for i, pr in enumerate(self.procs):
                if progress and i % 50 == 0:
                    progress(i, len(self.procs))
                for n, line in enumerate((self.info[id(pr)].source or "").splitlines(), 1):
                    if pat.search(line) and add(Hit("source", line.strip(), pr, None, n)):
                        return hits
        return hits


# ---- byte patterns -----------------------------------------------------------------
def parse_pattern(text: str) -> list[int | None]:
    """``"8B 45 ?? 50"`` / ``"8b45??50"`` -> [0x8B, 0x45, None, 0x50]."""
    t = re.sub(r"[\s,]", "", text)
    if not t or len(t) % 2:
        raise ValueError("a byte pattern needs whole bytes, e.g. 8B 45 ?? 50")
    out: list[int | None] = []
    for i in range(0, len(t), 2):
        pair = t[i:i + 2]
        if pair in ("??", "**"):
            out.append(None)
        elif re.fullmatch(r"[0-9a-fA-F]{2}", pair):
            out.append(int(pair, 16))
        else:
            raise ValueError(f"not a hex byte: {pair!r}")
    if all(b is None for b in out):
        raise ValueError("a byte pattern needs at least one fixed byte")
    return out


def find_bytes(img: PEImage, pattern: str | list, limit: int = 5000) -> list[int]:
    """Virtual addresses where ``pattern`` occurs in the file's sections."""
    pat = parse_pattern(pattern) if isinstance(pattern, str) else pattern
    rx = re.compile(b"".join(b"." if b is None else re.escape(bytes([b])) for b in pat), re.DOTALL)
    out = []
    for sec in img.sections:
        try:
            data = img.read(sec.va, min(sec.raw_size, sec.virtual_size or sec.raw_size))
        except PEError:
            continue
        pos = 0
        while True:
            m = rx.search(data, pos)
            if not m:
                break
            out.append(sec.va + m.start())
            if len(out) >= limit:
                return out
            pos = m.start() + 1
    return out


def find_text(img: PEImage, text: str, limit: int = 5000) -> list[tuple[int, str]]:
    """Addresses of ``text`` stored as ANSI or as UTF-16 (how VB keeps its strings)."""
    out = []
    for enc in ("latin-1", "utf-16-le"):
        try:
            raw = text.encode(enc)
        except UnicodeEncodeError:
            continue
        for va in find_bytes(img, list(raw), limit):
            out.append((va, "UTF-16" if enc != "latin-1" else "ANSI"))
    return sorted(out)[:limit]
