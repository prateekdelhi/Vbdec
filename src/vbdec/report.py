"""Plain-text and JSON summaries of a parsed VB project."""
from __future__ import annotations

from typing import Any

from .vb6.project import VBProject


def project_to_dict(p: VBProject) -> dict[str, Any]:
    return {
        "name": p.name,
        "description": p.description,
        "exe_name": p.exe_name,
        "help_file": p.help_file,
        "path": p.path,
        "vb_version": p.vb_version,
        "runtime_dll": p.runtime_dll,
        "code_type": p.code_type,
        "header_va": p.header_va,
        "sub_main": p.header.lp_sub_main,
        "form_count": p.header.form_count,
        "objects": [
            {
                "index": o.index,
                "name": o.name,
                "kind": o.kind,
                "object_type": o.object_type,
                "methods": [
                    {"index": m.index, "name": m.name, "address": m.address} for m in o.methods
                ],
                "controls": [
                    {
                        "name": c.name,
                        "index": c.index,
                        "event_count": c.event_count,
                        "handlers": [{"event": h.index, "address": h.address} for h in c.handlers],
                    }
                    for c in o.controls
                ],
            }
            for o in p.objects
        ],
        "declares": [{"library": d.library, "function": d.function} for d in p.declares],
        "com_references": p.com_references,
        "warnings": p.warnings,
    }


def format_text(p: VBProject) -> str:
    lines = [
        f"Project      : {p.name}",
        f"Description  : {p.description}" if p.description else None,
        f"EXE name     : {p.exe_name}",
        f"Path         : {p.path}" if p.path else None,
        f"Runtime      : {p.vb_version} ({p.runtime_dll or 'runtime import not found'})",
        f"Code type    : {p.code_type}",
        f"VB header    : {p.header_va:#010x}",
        f"Sub Main     : {p.header.lp_sub_main:#010x}" if p.header.lp_sub_main else None,
        f"Objects      : {len(p.objects)}  (forms: {p.header.form_count})",
        "",
    ]
    for o in p.objects:
        lines.append(f"[{o.kind}] {o.name}  (type {o.object_type:#x})")
        for c in o.controls:
            lines.append(f"    control {c.name}  events={c.event_count} handlers={len(c.handlers)}")
            for h in c.handlers:
                lines.append(f"        event #{h.index:<3} -> {h.address:#010x}")
        for m in o.methods:
            label = m.name or f"<method {m.index}>"
            addr = f"{m.address:#010x}" if m.address else "-"
            lines.append(f"    {label:<32} {addr}")
    if p.declares:
        lines += ["", "Declares:"]
        lines += [f"    {d.function}  Lib \"{d.library}\"" for d in p.declares]
    if p.warnings:
        lines += ["", "Warnings:"] + [f"    {w}" for w in p.warnings]
    return "\n".join(line for line in lines if line is not None)
