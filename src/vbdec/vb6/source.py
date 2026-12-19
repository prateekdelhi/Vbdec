"""Source view of procedures and whole objects.

Native procedures are decompiled to Visual Basic by ``vbdec.native``, P-Code
procedures by ``vbdec.pcode``.
"""
from __future__ import annotations

import re

from .procedures import Procedure


def procedure_source(proc: Procedure, builder: SourceBuilder | None = None) -> str:
    if builder is not None:
        return builder.procedure(proc)
    return _placeholder(proc)


def _placeholder(proc: Procedure) -> str:
    scope = "Private" if proc.is_event or proc.name.startswith("Proc_") else "Public"
    lines = [f"' {proc.qualified_name}  ({proc.kind} code at {proc.address:#010x})"]
    if proc.kind == "pcode":
        lines.append(f"' p-code body: {proc.body_size} bytes at {proc.body_start:#010x}, "
                     f"arguments: {proc.arg_size} bytes, frame: {proc.frame_size} bytes")
    lines += [
        f"{scope} Sub {proc.name}()",
        "    ' Body not decompiled yet: see the Assembly tab.",
        "End Sub",
    ]
    return "\n".join(lines) + "\n"


class SourceBuilder:
    """Reconstructed VB source for a project's procedures, cached per procedure."""

    def __init__(self, project, procs: list[Procedure], tables=None, resolver=None):
        self.project = project
        self.procs = procs
        self.native = None
        self.pcode = None
        if project.is_native:
            from ..native.decompile import NativeDecompiler

            self.native = NativeDecompiler(project, procs, tables, resolver)
        else:
            from ..pcode.decompile import PCodeDecompiler

            self.pcode = PCodeDecompiler(project, procs, tables, resolver)
        self._cache: dict[int, str] = {}
        self.workspace = None  # vbdec.workspace.Workspace: renames and comments, applied on output

    def procedure(self, proc: Procedure) -> str:
        text = self.raw_procedure(proc)
        if self.workspace is not None:
            text = self.workspace.apply_procedure(text, proc, self.procs)
        return text

    def raw_procedure(self, proc: Procedure) -> str:
        """The decompiler's output, without renames."""
        if proc.address not in self._cache:
            if proc.kind == "native" and self.native is not None:
                text = self.native.decompile(proc)
            elif proc.kind == "pcode" and self.pcode is not None:
                text = self.pcode.decompile(proc)
            else:
                text = _placeholder(proc)
            self._cache[proc.address] = text
        return self._cache[proc.address]

    def object_procedures(self, obj) -> list[Procedure]:
        """The object's procedures in the order the compiler laid them out (source order)."""
        return sorted((p for p in self.procs if p.obj is obj), key=lambda p: p.address)

    def object_code(self, obj) -> str:
        """Module-level declarations followed by every procedure of ``obj``."""
        texts = [self.procedure(p) for p in self.object_procedures(obj)]
        from .components import event_declarations

        from .components import implemented_interface

        impls = []
        for p in self.object_procedures(obj):
            found = implemented_interface(self.project, p)
            if found and found[0].name not in impls:
                impls.append(found[0].name)
        head = [f"Implements {name}" for name in impls]
        head += [f"Public {v.name}" + (f" As {v.type_name}" if v.type_name else "") for v in obj.public_vars]
        head += event_declarations(self.project, obj.name)
        fields = sorted(set(re.findall(r"\bm_[0-9A-F]+\b", "\n".join(self.raw_procedure(p) for p in self.object_procedures(obj)))),
                        key=lambda n: int(n[2:], 16))
        head += [f"Private {name}" for name in fields]
        head += self._withevents(obj)
        if self.workspace is not None:
            head = [self.workspace.apply(h, self.procs, obj_name=obj.name) for h in head]
        parts = (["\n".join(head) + "\n"] if head else []) + texts
        return "\n".join(parts)


    def _withevents(self, obj) -> list[str]:
        """``Private WithEvents m_Source As Source`` for the WithEvents variables found."""
        dec = self.pcode or self.native
        calls = getattr(dec, "calls", None)
        lay = calls.layouts.get(id(obj)) if calls is not None else None
        if lay is None:
            return []
        from .components import withevents_source

        out = []
        for name, invoke in [lay.variables[k] for k in sorted(lay.variables)]:
            if invoke != "set":
                continue
            src = next((withevents_source(self.project, obj, p.name) for p in self.procs
                        if p.obj is obj and p.name.startswith(name + "_")), None)
            out.append(f"Private WithEvents {name}" + (f" As {src[0].name}" if src else ""))
        return out


def object_sources(builder: SourceBuilder) -> dict[str, str]:
    """VB code per object name."""
    return {obj.name: builder.object_code(obj) for obj in builder.project.objects}
