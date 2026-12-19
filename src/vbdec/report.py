"""Plain-text and JSON summaries of a parsed VB project."""
from __future__ import annotations

from typing import Any

from .vb6.forms import Font, FormControl
from .vb6.project import VBProject


def _ctl_dict(c: FormControl) -> dict[str, Any]:
    props = {}
    for p in c.properties:
        v = p.value
        if isinstance(v, Font):
            v = vars(v)
        props[p.name] = v
    return {
        "name": c.name,
        "type": c.type_name,
        "index": c.array_index,
        "properties": props,
        "undecoded_bytes": len(c.unparsed),
        "children": [_ctl_dict(x) for x in c.children],
    }


def _tree_lines(c: FormControl, depth: int) -> list[str]:
    idx = f"({c.array_index})" if c.array_index is not None else ""
    geo = ""
    if c.prop("Width") is not None:
        geo = f"  [{c.prop('Left')},{c.prop('Top')} {c.prop('Width')}x{c.prop('Height')}]"
    out = [f"{'    ' * depth}{c.type_name} {c.name}{idx}{geo}"]
    for ch in c.children:
        out += _tree_lines(ch, depth + 1)
    return out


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
                "form": _ctl_dict(o.form.root) if o.form else None,
                "controls": [
                    {
                        "name": c.name,
                        "index": c.index,
                        "event_count": c.event_count,
                        "handlers": [
                            {"event": h.index, "stub": h.address, "kind": h.stub_kind,
                             "target": h.target, "method_index": h.method_index}
                            for h in c.handlers
                        ],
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
        if o.form:
            lines.append("    form layout:")
            lines += ["        " + ln for ln in _tree_lines(o.form.root, 0)]
        for c in o.controls:
            lines.append(f"    control {c.name}  events={c.event_count} handlers={len(c.handlers)}")
            for h in c.handlers:
                tgt = f" -> method #{h.method_index}" if h.method_index is not None else (
                    f" -> {h.target:#010x}" if h.target else "")
                lines.append(f"        event #{h.index:<3} stub {h.address:#010x} ({h.stub_kind}){tgt}")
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
