"""Project files (``.vbdproj``): your work on a program, saved next to it.

A project file keeps what you add to a decompiled program, so it can be
reopened later or shared:

* renamed procedures (``Proc_0_93`` -> ``ResetTimer``)
* renamed variables: locals of one procedure (``var_8C``, ``p1``), fields of
  one object (``m_34``) and module-level variables of the program (``g_41F40C``)
* comments on procedures and on single instructions
* the patches made so far (bytes, strings, form properties)
* the type library used to name control members

It is JSON and refers to the program by path and SHA-256. The program itself
is never changed by a project file.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field

FORMAT = "vbdec-project"
VERSION = 1
EXTENSION = ".vbdproj"

_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,254}$")
VB_KEYWORDS = {
    k.lower() for k in ["And", "As", "Boolean", "ByRef", "Byte", "ByVal", "Call", "Case", "Const", "Currency", "Date", "Declare", "Dim", "Do", "Double", "Each", "Else", "ElseIf", "End", "Enum", "Erase", "Error", "Event", "Exit", "False", "For", "Function", "Get", "GoSub", "GoTo", "If", "Implements", "In", "Integer", "Is", "Let", "Lib", "Like", "Long", "Loop", "Me", "Mod", "New", "Next", "Not", "Nothing", "Object", "On", "Option", "Optional", "Or", "ParamArray", "Preserve", "Print", "Private", "Property", "Public", "RaiseEvent", "ReDim", "Resume", "Return", "Select", "Set", "Single", "Static", "Step", "Stop", "String", "Sub", "Then", "To", "True", "Type", "TypeOf", "Until", "Variant", "Wend", "While", "With", "WithEvents", "Xor"]
}


class WorkspaceError(Exception):
    pass


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def proc_key(proc) -> str:
    return f"{proc.address:08X}"


def check_name(name: str) -> str:
    """A valid VB identifier, or WorkspaceError."""
    name = name.strip()
    if not _IDENT.match(name):
        raise WorkspaceError(f"{name!r} is not a valid name: use letters, digits and _, starting with a letter")
    if name.lower() in VB_KEYWORDS:
        raise WorkspaceError(f"{name!r} is a Visual Basic keyword")
    return name


@dataclass
class Workspace:
    exe: str = ""  # path of the program, relative to the project file when saved
    sha256: str = ""
    proc_names: dict[str, str] = field(default_factory=dict)  # proc address -> new name
    names: dict[str, dict[str, str]] = field(default_factory=dict)  # scope -> {old: new}
    proc_comments: dict[str, str] = field(default_factory=dict)  # proc address -> text
    comments: dict[str, str] = field(default_factory=dict)  # instruction address -> text
    patches: list[dict] = field(default_factory=list)
    typelib: str | None = None
    path: str | None = None  # where this project file is (not saved)
    dirty: bool = False

    # ---- scopes -----------------------------------------------------------------------
    @staticmethod
    def proc_scope(proc) -> str:
        return f"proc:{proc_key(proc)}"

    @staticmethod
    def object_scope(obj_name: str) -> str:
        return f"object:{obj_name}"

    GLOBAL = "global"

    def scope_for(self, name: str, proc=None) -> str:
        """Where a renamed identifier applies: module variables to the whole program,
        object fields to their object, anything else to the procedure."""
        if re.fullmatch(r"g_[0-9A-F]+", name) or "." in name:
            return self.GLOBAL
        if proc is not None and (re.fullmatch(r"(m|field)_[0-9A-F]+", name)
                                 or name in {v.name for v in proc.obj.public_vars}):
            return self.object_scope(proc.obj.name)
        if proc is None:
            return self.GLOBAL
        return self.proc_scope(proc)

    # ---- edits ------------------------------------------------------------------------
    def rename_proc(self, proc, new: str) -> None:
        new = check_name(new)
        if new == proc.name:
            self.proc_names.pop(proc_key(proc), None)
        else:
            self.proc_names[proc_key(proc)] = new
        self.dirty = True

    def rename(self, old: str, new: str, proc=None, scope: str | None = None) -> str:
        """Rename an identifier; returns the scope used. An empty ``new`` (or the old
        name itself) removes the rename."""
        scope = scope or self.scope_for(old, proc)
        table = self.names.setdefault(scope, {})
        # renaming an already renamed name: edit the original entry
        for orig, cur in list(table.items()):
            if cur == old:
                old = orig
        if not new or new == old:
            table.pop(old, None)
        else:
            table[old] = check_name(new)
        if not table:
            self.names.pop(scope, None)
        self.dirty = True
        return scope

    def set_proc_comment(self, proc, text: str) -> None:
        self._set(self.proc_comments, proc_key(proc), text)

    def set_comment(self, address: int, text: str) -> None:
        self._set(self.comments, f"{address:08X}", text)

    def _set(self, table: dict, key: str, text: str) -> None:
        text = text.strip()
        if text:
            table[key] = text
        else:
            table.pop(key, None)
        self.dirty = True

    # ---- reading ----------------------------------------------------------------------
    def proc_name(self, proc) -> str:
        return self.proc_names.get(proc_key(proc), proc.name)

    def comment(self, address: int) -> str:
        return self.comments.get(f"{address:08X}", "")

    def original_name(self, name: str, proc=None) -> str:
        """The decompiler's name for a renamed identifier (``name`` itself otherwise)."""
        scopes = [self.GLOBAL]
        if proc is not None:
            scopes = [self.proc_scope(proc), self.object_scope(proc.obj.name), self.GLOBAL]
        for s in scopes:
            for old, new in self.names.get(s, {}).items():
                if new == name:
                    return old
        return name

    @property
    def empty(self) -> bool:
        return not (self.proc_names or self.names or self.proc_comments or self.comments or self.patches)

    # ---- applying to text -------------------------------------------------------------
    def apply(self, text: str, procs=(), proc=None, obj_name: str | None = None) -> str:
        """``text`` (VB source or an assembly line) with every rename applied.

        ``proc`` / ``obj_name`` say whose code it is, for local and object renames and
        for calls to procedures of the same object written without the object name."""
        if not self.proc_names and not self.names:
            return text
        own = obj_name or (proc.obj.name if proc is not None else None)
        subs: dict[str, str] = {}
        for p in procs:
            new = self.proc_names.get(proc_key(p))
            if not new:
                continue
            o = p.obj.name
            subs[f"{o}.{p.name}"] = f"{o}.{new}"
            if o == own:
                subs[p.name] = new
                subs[f"Me.{p.name}"] = f"Me.{new}"
        for scope, table in self.names.items():  # Form1.field from other objects
            if scope.startswith("object:"):
                o = scope[7:]
                for old, new in table.items():
                    subs[f"{o}.{old}"] = f"{o}.{new}"
        for scope in (self.GLOBAL, self.object_scope(own) if own else None,
                      self.proc_scope(proc) if proc is not None else None):
            if scope:
                subs.update(self.names.get(scope, {}))
        if not subs:
            return text
        keys = sorted(subs, key=len, reverse=True)
        rx = re.compile(r"(?<![\w.])(?:" + "|".join(re.escape(k) for k in keys) + r")(?!\w)")
        return _sub_outside_strings(rx, lambda m: subs[m.group(0)], text)

    def apply_procedure(self, text: str, proc, procs=()) -> str:
        """A procedure's decompiled source with renames and its comment."""
        out = self.apply(text, procs, proc)
        note = self.proc_comments.get(proc_key(proc))
        if note:
            lines = out.split("\n")
            at = next((i for i, ln in enumerate(lines)
                       if re.match(r"^(Public |Private |Friend )?(Static )?(Sub|Function|Property) ", ln)), 0)
            lines[at:at] = ["' " + ln for ln in note.splitlines()]
            out = "\n".join(lines)
        return out

    # ---- patches ----------------------------------------------------------------------
    @staticmethod
    def patches_from(patcher) -> list[dict]:
        out = []
        for e in patcher.edits:
            if e.kind == "bytes":
                out.append({"kind": "bytes", "address": f"{e.address:08X}", "bytes": e.new.hex(" ").upper(),
                            "description": e.description})
            elif e.kind == "string":
                out.append({"kind": "string", "address": f"{e.address:08X}", "text": e.new})
            elif e.kind == "property":
                ctl = e.control
                out.append({"kind": "property", "control": ctl.name, "index": ctl.array_index,
                            "property": e.prop.name, "value": _jsonable(e.new),
                            "form_va": f"{e.form.form_va:08X}"})
        return out

    def apply_patches(self, patcher, project) -> list[str]:
        """Record the saved patches in ``patcher``; returns the ones that could not be applied."""
        failed = []
        forms = [o.form for o in project.objects if o.form]
        for d in self.patches:
            try:
                if d["kind"] == "bytes":
                    patcher.patch_bytes(int(d["address"], 16), bytes.fromhex(d["bytes"]), d.get("description", ""))
                elif d["kind"] == "string":
                    patcher.set_string(int(d["address"], 16), d["text"])
                elif d["kind"] == "property":
                    form = next(f for f in forms if f"{f.form_va:08X}" == d.get("form_va")) if d.get("form_va") \
                        else forms[0]
                    ctl = next(c for c in form.root.walk()
                               if c.name == d["control"] and c.array_index == d.get("index"))
                    prop = next(p for p in ctl.properties if p.name == d["property"])
                    patcher.set_property(form, ctl, prop, d["value"])
                else:
                    raise WorkspaceError(f"unknown patch kind {d['kind']!r}")
            except Exception as exc:  # one bad entry must not lose the others
                failed.append(f"{d}: {exc}")
        return failed

    # ---- files ------------------------------------------------------------------------
    def to_dict(self, base_dir: str | None = None) -> dict:
        exe = self.exe
        if exe and base_dir:
            try:
                exe = os.path.relpath(exe, base_dir)
            except ValueError:  # another drive on Windows
                pass
        return {
            "format": FORMAT, "version": VERSION,
            "exe": exe.replace(os.sep, "/"), "sha256": self.sha256,
            "procedures": self.proc_names, "names": self.names,
            "procedure_comments": self.proc_comments, "comments": self.comments,
            "patches": self.patches, "typelib": self.typelib,
        }

    def save(self, path: str) -> str:
        if not path.lower().endswith(EXTENSION):
            path += EXTENSION
        if self.exe and not self.sha256 and os.path.exists(self.exe):
            self.sha256 = file_sha256(self.exe)
        data = self.to_dict(os.path.dirname(os.path.abspath(path)))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, path)
        self.path = path
        self.dirty = False
        return path

    @classmethod
    def load(cls, path: str) -> Workspace:
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError) as exc:
            raise WorkspaceError(f"cannot read {path}: {exc}") from exc
        if not isinstance(d, dict) or d.get("format") != FORMAT:
            raise WorkspaceError(f"{path} is not a vbdec project file")
        if int(d.get("version", 0)) > VERSION:
            raise WorkspaceError(f"{path} was written by a newer vbdec (version {d.get('version')})")
        exe = d.get("exe") or ""
        if exe and not os.path.isabs(exe):
            exe = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(path)), exe))
        ws = cls(
            exe=exe, sha256=d.get("sha256", ""),
            proc_names=dict(d.get("procedures") or {}),
            names={k: dict(v) for k, v in (d.get("names") or {}).items()},
            proc_comments=dict(d.get("procedure_comments") or {}),
            comments=dict(d.get("comments") or {}),
            patches=list(d.get("patches") or []),
            typelib=d.get("typelib"),
            path=path,
        )
        for new in list(ws.proc_names.values()) + [n for t in ws.names.values() for n in t.values()]:
            check_name(new)
        return ws

    def matches(self, exe_path: str) -> bool:
        """True when ``exe_path`` is the program this project was made for (or no hash is kept)."""
        return not self.sha256 or file_sha256(exe_path) == self.sha256

    @classmethod
    def for_program(cls, exe_path: str) -> Workspace:
        return cls(exe=os.path.abspath(exe_path), sha256=file_sha256(exe_path))


def default_project_path(exe_path: str) -> str:
    return os.path.splitext(exe_path)[0] + EXTENSION


def _jsonable(v):
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)


_STRING_LIT = re.compile(r'"(?:[^"\n]|"")*"')


def _sub_outside_strings(rx: re.Pattern, repl, text: str) -> str:
    """Replace outside VB string literals, so text the program shows is never changed."""
    out, pos = [], 0
    for m in _STRING_LIT.finditer(text):
        out.append(rx.sub(repl, text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(rx.sub(repl, text[pos:]))
    return "".join(out)
