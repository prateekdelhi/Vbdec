"""Compare two builds of a VB program.

:func:`diff_projects` lines up two programs and reports what changed:

* procedures added, removed and changed, matched by object and name; a change
  is judged on the decompiled source, with addresses that move between builds
  (``g_41F40C``, ``loc_…``) left out, and shown as a unified diff,
* forms: controls added or removed and properties that changed,
* string literals, ``Declare`` functions, resources and version information,
* for two files of the same layout (e.g. an original and a patched copy), the
  exact byte ranges that differ and the procedure each one is in.
"""
from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass, field

from .vb6.procedures import Procedure, collect_procedures
from .vb6.source import SourceBuilder

_VOLATILE = [
    (re.compile(r"\bg_[0-9A-F]{5,8}\b"), "g_?"),
    (re.compile(r"\bloc_[0-9A-F]{4,8}\b"), "loc_?"),
    (re.compile(r"\bL[0-9A-F]{2,8}\b"), "L?"),
    (re.compile(r"0x[0-9a-fA-F]{6,8}\b"), "0x?"),
    (re.compile(r"^' .*\(\w+ code at 0x[0-9a-f]+\)$", re.M), ""),
]


def normalize(text: str) -> str:
    """Source text without what moves between two builds of the same code."""
    for rx, rep in _VOLATILE:
        text = rx.sub(rep, text)
    return "\n".join(ln.rstrip() for ln in text.strip().splitlines())


@dataclass
class ProcChange:
    name: str  # Object.Procedure
    status: str  # added / removed / changed / same
    old: Procedure | None = None
    new: Procedure | None = None
    old_text: str = ""
    new_text: str = ""

    def unified(self, context: int = 3) -> str:
        a, b = self.old_text.splitlines(), self.new_text.splitlines()
        return "\n".join(difflib.unified_diff(a, b, f"old/{self.name}", f"new/{self.name}", n=context,
                                              lineterm=""))

    @property
    def stats(self) -> tuple[int, int]:
        plus = minus = 0
        for ln in difflib.ndiff(self.old_text.splitlines(), self.new_text.splitlines()):
            plus += ln.startswith("+ ")
            minus += ln.startswith("- ")
        return plus, minus


@dataclass
class ByteRange:
    address: int
    old: bytes
    new: bytes
    where: str = ""  # procedure or section


@dataclass
class DiffReport:
    old_name: str
    new_name: str
    info: list[tuple[str, str, str]] = field(default_factory=list)  # (field, old, new)
    objects_added: list[str] = field(default_factory=list)
    objects_removed: list[str] = field(default_factory=list)
    procs: list[ProcChange] = field(default_factory=list)
    controls: list[tuple[str, str]] = field(default_factory=list)  # (status, "Form.Control : Type")
    properties: list[tuple[str, str, str]] = field(default_factory=list)  # ("Form.Ctl.Prop", old, new)
    strings_added: list[str] = field(default_factory=list)
    strings_removed: list[str] = field(default_factory=list)
    declares_added: list[str] = field(default_factory=list)
    declares_removed: list[str] = field(default_factory=list)
    resources: list[tuple[str, str]] = field(default_factory=list)  # (status, label)
    bytes: list[ByteRange] = field(default_factory=list)
    same_layout: bool = False

    def changed(self, status: str) -> list[ProcChange]:
        return [p for p in self.procs if p.status == status]

    @property
    def identical(self) -> bool:
        return not (self.info or self.objects_added or self.objects_removed or self.changed("added")
                    or self.changed("removed") or self.changed("changed") or self.controls or self.properties
                    or self.strings_added or self.strings_removed or self.declares_added
                    or self.declares_removed or self.resources or self.bytes)

    def summary(self) -> str:
        n = {s: len(self.changed(s)) for s in ("changed", "added", "removed", "same")}
        parts = [f"{n['changed']} procedures changed, {n['added']} added, {n['removed']} removed, "
                 f"{n['same']} the same"]
        if self.controls or self.properties:
            parts.append(f"{len(self.controls)} controls added/removed, {len(self.properties)} properties changed")
        if self.strings_added or self.strings_removed:
            parts.append(f"{len(self.strings_added)} strings added, {len(self.strings_removed)} removed")
        if self.resources:
            parts.append(f"{len(self.resources)} resources differ")
        if self.same_layout:
            parts.append(f"{len(self.bytes)} byte ranges differ")
        return "; ".join(parts)

    def text(self, unified: bool = True) -> str:
        out = [f"--- {self.old_name}", f"+++ {self.new_name}", self.summary(), ""]
        if self.identical:
            out.append("The two programs are the same.")
            return "\n".join(out)
        for f, a, b in self.info:
            out.append(f"{f}: {a!r} -> {b!r}")
        for o in self.objects_added:
            out.append(f"+ object {o}")
        for o in self.objects_removed:
            out.append(f"- object {o}")
        for status, label in self.controls:
            out.append(f"{'+' if status == 'added' else '-'} control {label}")
        for name, a, b in self.properties:
            out.append(f"~ {name}: {a} -> {b}")
        for d in self.declares_added:
            out.append(f"+ declare {d}")
        for d in self.declares_removed:
            out.append(f"- declare {d}")
        for s in self.strings_added:
            out.append(f"+ string {s!r}")
        for s in self.strings_removed:
            out.append(f"- string {s!r}")
        for status, label in self.resources:
            out.append(f"{ {'added': '+', 'removed': '-'}.get(status, '~')} resource {label}")
        for p in self.changed("added"):
            out.append(f"+ procedure {p.name}")
        for p in self.changed("removed"):
            out.append(f"- procedure {p.name}")
        for p in self.changed("changed"):
            plus, minus = p.stats
            out.append(f"~ procedure {p.name}  (+{plus} -{minus} lines)")
        for r in self.bytes:
            out.append(f"~ bytes {r.address:08X} {r.where}: {r.old.hex(' ').upper()} -> {r.new.hex(' ').upper()}")
        if unified:
            for p in self.changed("changed"):
                out += ["", p.unified()]
        return "\n".join(out)


def _form_controls(project) -> dict[str, tuple[str, dict]]:
    out = {}
    for o in project.objects:
        if not o.form:
            continue
        for ctl in o.form.root.walk():
            key = f"{o.name}.{ctl.name}" + (f"({ctl.array_index})" if ctl.array_index is not None else "")
            props = {}
            for p in ctl.properties:
                v = p.value
                if p.frx is not None:
                    v = "frx:" + hashlib.sha1(p.frx.data).hexdigest()[:12]
                props[p.name] = v
            out[key] = (ctl.type_name, props)
    return out


def _strings(builder: SourceBuilder, procs) -> set[str]:
    out = set()
    for pr in procs:
        try:
            text = builder.procedure(pr)
        except Exception:  # a procedure that does not decompile has no strings to compare
            continue
        for m in re.finditer(r'"((?:[^"\n]|"")*)"', text):
            out.add(m.group(1).replace('""', '"'))
    return out


def _short(v) -> str:
    s = repr(v) if isinstance(v, str) else str(v)
    return s if len(s) <= 60 else s[:57] + "..."


def diff_projects(old, new, old_procs=None, new_procs=None, old_sources=None, new_sources=None) -> DiffReport:
    old_procs = old_procs if old_procs is not None else collect_procedures(old)
    new_procs = new_procs if new_procs is not None else collect_procedures(new)
    ob = old_sources or SourceBuilder(old, old_procs)
    nb = new_sources or SourceBuilder(new, new_procs)
    r = DiffReport(old.image.path or old.name, new.image.path or new.name)

    for f in ("name", "description", "exe_name", "code_type", "vb_version"):
        a, b = getattr(old, f), getattr(new, f)
        if a != b:
            r.info.append((f, str(a), str(b)))
    from .resources import list_resources, version_info

    va, vb = version_info(old.image), version_info(new.image)
    for k in sorted(set(va) | set(vb)):
        if va.get(k) != vb.get(k):
            r.info.append((f"version {k}", va.get(k, ""), vb.get(k, "")))

    on, nn = {o.name: o for o in old.objects}, {o.name: o for o in new.objects}
    r.objects_added = sorted(set(nn) - set(on))
    r.objects_removed = sorted(set(on) - set(nn))

    # procedures, by name; several with the same name (Property Get/Let) in order
    def keyed(procs):
        out, seen = {}, {}
        for p in sorted(procs, key=lambda p: (p.obj.name, p.address)):
            k = p.qualified_name
            seen[k] = seen.get(k, 0) + 1
            out[k if seen[k] == 1 else f"{k} #{seen[k]}"] = p
        return out

    op, np_ = keyed(old_procs), keyed(new_procs)
    for k in sorted(set(op) | set(np_), key=str.lower):
        a, b = op.get(k), np_.get(k)
        ta = ob.procedure(a) if a else ""
        tb = nb.procedure(b) if b else ""
        if a is None:
            r.procs.append(ProcChange(k, "added", None, b, "", tb))
        elif b is None:
            r.procs.append(ProcChange(k, "removed", a, None, ta, ""))
        else:
            status = "same" if normalize(ta) == normalize(tb) else "changed"
            r.procs.append(ProcChange(k, status, a, b, ta, tb))

    oc, nc = _form_controls(old), _form_controls(new)
    for k in sorted(set(nc) - set(oc)):
        r.controls.append(("added", f"{k} : {nc[k][0]}"))
    for k in sorted(set(oc) - set(nc)):
        r.controls.append(("removed", f"{k} : {oc[k][0]}"))
    for k in sorted(set(oc) & set(nc)):
        pa, pb = oc[k][1], nc[k][1]
        for name in sorted(set(pa) | set(pb)):
            if pa.get(name) != pb.get(name):
                r.properties.append((f"{k}.{name}", _short(pa.get(name, "(default)")),
                                     _short(pb.get(name, "(default)"))))

    sa, sb = _strings(ob, old_procs), _strings(nb, new_procs)
    r.strings_added, r.strings_removed = sorted(sb - sa), sorted(sa - sb)
    da = {f'{d.function} Lib "{d.library}"' for d in old.declares}
    db = {f'{d.function} Lib "{d.library}"' for d in new.declares}
    r.declares_added, r.declares_removed = sorted(db - da), sorted(da - db)

    def res_map(p):
        try:
            return {(x.type, x.name, x.lang): hashlib.sha1(x.raw).hexdigest() for x in list_resources(p.image)}
        except Exception:  # unreadable resources: nothing to compare
            return {}

    ra, rb = res_map(old), res_map(new)
    for k in sorted(set(ra) | set(rb), key=str):
        label = f"{k[0]} {k[1]}" + (f" [{k[2]}]" if k[2] else "")
        if k not in ra:
            r.resources.append(("added", label))
        elif k not in rb:
            r.resources.append(("removed", label))
        elif ra[k] != rb[k]:
            r.resources.append(("changed", label))

    r.same_layout = _same_layout(old.image, new.image)
    if r.same_layout:
        r.bytes = byte_ranges(old.image, new.image, old_procs)
    return r


def _same_layout(a, b) -> bool:
    if a.image_base != b.image_base or len(a.sections) != len(b.sections):
        return False
    return all((x.va, x.raw_offset, x.raw_size) == (y.va, y.raw_offset, y.raw_size)
               for x, y in zip(a.sections, b.sections))


def byte_ranges(a, b, procs=(), limit: int = 2000) -> list[ByteRange]:
    """Differing byte ranges of two files with the same section layout (gaps of up to
    8 equal bytes are merged)."""
    out: list[ByteRange] = []
    for sec in a.sections:
        if not sec.raw_size:
            continue
        x = a.data[sec.raw_offset:sec.raw_offset + sec.raw_size]
        y = b.data[sec.raw_offset:sec.raw_offset + sec.raw_size]
        i, n = 0, min(len(x), len(y))
        while i < n:
            if x[i] == y[i]:
                i += 1
                continue
            j, last = i, i
            while j < n and j - last <= 8:
                if x[j] != y[j]:
                    last = j
                j += 1
            va = sec.va + i
            out.append(ByteRange(va, bytes(x[i:last + 1]), bytes(y[i:last + 1]), _where(va, procs, sec.name)))
            if len(out) >= limit:
                return out
            i = last + 1
    return out


def _where(va: int, procs, section: str) -> str:
    best = None
    for p in procs:
        if p.kind == "pcode" and p.body_start <= va < p.body_start + p.body_size:
            return p.qualified_name
        if p.kind == "native" and p.address <= va and (best is None or p.address > best.address):
            best = p
    if best is not None and va - best.address < 0x4000:
        return f"{best.qualified_name}+0x{va - best.address:X}"
    return section
