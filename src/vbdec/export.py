"""Write a recovered project to a folder: .vbp, .frm/.frx, .bas and .cls files."""
from __future__ import annotations

import os
import re

from .vb6.frm import write_frm
from .vb6.project import VBObject, VBProject

_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def _safe(name: str) -> str:
    return _SAFE.sub("_", name) or "unnamed"


def _crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _handler_notes(obj: VBObject) -> list[str]:
    notes = []
    for c in obj.controls:
        for h in c.handlers:
            if h.method_index is not None:
                m = obj.methods[h.method_index]
                target = f"method #{h.method_index}" + (f" ({m.name})" if m.name else "")
            elif h.target:
                target = f"{h.stub_kind} code at {h.target:#010x}"
            else:
                target = f"stub at {h.address:#010x}"
            notes.append(f"{c.name} event slot {h.index} -> {target}")
    return notes


def _method_notes(obj: VBObject) -> list[str]:
    out = []
    for m in obj.methods:
        label = m.name or f"<private method {m.index}>"
        out.append(f"'   {label}" + (f"  @ {m.address:#010x}" if m.address else ""))
    return out


def export_project(project: VBProject, out_dir: str, sources: dict[str, str] | None = None) -> list[str]:
    """Write the project; returns the list of files written.

    ``sources`` maps object names to decompiled VB code (``vb6.source.object_sources``);
    objects without code get a list of their procedures instead."""
    sources = sources or {}
    os.makedirs(out_dir, exist_ok=True)
    written: list[str] = []
    vbp = ["Type=Exe"]

    def put(name: str, data: bytes | str) -> None:
        path = os.path.join(out_dir, name)
        mode = "wb" if isinstance(data, bytes) else "w"
        kw = {} if isinstance(data, bytes) else {"encoding": "latin-1", "errors": "replace", "newline": ""}
        with open(path, mode, **kw) as fh:
            fh.write(data)
        written.append(path)

    for obj in project.objects:
        base = _safe(obj.name)
        if obj.form is not None:
            text, frx = write_frm(obj.name, obj.form, _handler_notes(obj))
            if sources.get(obj.name):
                text += "Option Explicit\r\n\r\n" + _crlf(sources[obj.name])
            elif obj.methods:
                text += "\r\n' Procedures:\r\n" + "\r\n".join(_method_notes(obj)) + "\r\n"
            put(f"{base}.frm", text)
            if frx:
                put(f"{base}.frx", frx)
            vbp.append(f"Form={base}.frm")
        elif obj.kind == "Module":
            body = [f'Attribute VB_Name = "{obj.name}"']
            if sources.get(obj.name):
                put(f"{base}.bas", "\r\n".join(body) + "\r\n" + _crlf(sources[obj.name]))
            else:
                body.append("' Procedures (code recovery comes in a later phase):")
                put(f"{base}.bas", "\r\n".join(body + _method_notes(obj)) + "\r\n")
            vbp.append(f"Module={obj.name}; {base}.bas")
        elif obj.kind == "Class":
            body = [
                "VERSION 1.0 CLASS", "BEGIN", "  MultiUse = -1  'True", "END",
                f'Attribute VB_Name = "{obj.name}"',
            ]
            if sources.get(obj.name):
                put(f"{base}.cls", "\r\n".join(body) + "\r\n" + _crlf(sources[obj.name]))
            else:
                body.append("' Procedures (code recovery comes in a later phase):")
                put(f"{base}.cls", "\r\n".join(body + _method_notes(obj)) + "\r\n")
            vbp.append(f"Class={obj.name}; {base}.cls")
        else:
            vbp.append(f"' {obj.kind} {obj.name} not exported yet")

    name = project.name or "Project1"
    vbp += [
        f'Name="{name}"',
        f'ExeName32="{project.exe_name or name}.exe"',
    ]
    if project.description:
        vbp.append(f'Description="{project.description}"')
    if project.header.lp_sub_main:
        vbp.append('Startup="Sub Main"')
    vbp.append(f"CompilationType={0 if project.is_native else -1}")  # 0 = native, -1 = P-Code
    put(f"{_safe(name)}.vbp", "\r\n".join(vbp) + "\r\n")
    return written
