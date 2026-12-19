"""Source view of a procedure.

Body decompilation (P-Code and native) is the next phase; until then the view
shows the procedure declaration and where its code lives.
"""
from __future__ import annotations

from .procedures import Procedure


def procedure_source(proc: Procedure) -> str:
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
