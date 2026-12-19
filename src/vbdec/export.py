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


DESIGNERS = {  # kind -> (source extension, binary extension, .vbp key)
    "UserControl": ("ctl", "ctx", "UserControl"),
    "PropertyPage": ("pag", "pgx", "PropertyPage"),
    "UserDocument": ("dob", "dox", "UserDocument"),
}
OBJ_EXPOSED = 0x800  # object type bit: Public (an ActiveX project's exposed class or control)
OBJ_GLOBAL = 0x20000  # GlobalSingleUse / GlobalMultiUse


def project_type(project: VBProject) -> str:
    """The .vbp ``Type``: Exe, OleExe (ActiveX EXE), OleDll (ActiveX DLL) or Control (OCX)."""
    is_dll = bool(project.image.pe.FILE_HEADER.Characteristics & 0x2000)
    exposed = [o for o in project.objects if o.object_type & OBJ_EXPOSED]
    if is_dll:
        return "Control" if any(o.kind == "UserControl" for o in exposed) else "OleDll"
    return "OleExe" if exposed else "Exe"


def _creatable(project: VBProject, obj: VBObject) -> bool:
    """Public and creatable: the type library's coclass says (TYPEFLAG_FCANCREATE)."""
    if not obj.object_type & OBJ_EXPOSED:
        return False
    from .vb6.components import project_typelib

    lib = project_typelib(project)
    ti = lib.by_name().get(obj.name.lower()) if lib is not None else None
    return bool(ti.flags & 0x2) if ti is not None and ti.kind == "coclass" else True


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
            ext, bin_ext, key = DESIGNERS.get(obj.kind, ("frm", "frx", "Form"))
            attrs = None
            if obj.kind in DESIGNERS:
                attrs = {"GlobalNameSpace": False, "Creatable": True, "PredeclaredId": False,
                         "Exposed": bool(obj.object_type & OBJ_EXPOSED)}
            text, frx = write_frm(obj.name, obj.form, None if sources.get(obj.name) else _handler_notes(obj),
                                  bin_ext, attrs)
            if sources.get(obj.name):
                text += "Option Explicit\r\n\r\n" + _crlf(sources[obj.name])
            elif obj.methods:
                text += "\r\n' Procedures:\r\n" + "\r\n".join(_method_notes(obj)) + "\r\n"
            put(f"{base}.{ext}", text)
            if frx:
                put(f"{base}.{bin_ext}", frx)
            vbp.append(f"{key}={base}.{ext}")
        elif obj.kind == "Module":
            body = [f'Attribute VB_Name = "{obj.name}"']
            if sources.get(obj.name):
                put(f"{base}.bas", "\r\n".join(body) + "\r\n" + _crlf(sources[obj.name]))
            else:
                body.append("' Procedures (export with decompiled sources to get their code):")
                put(f"{base}.bas", "\r\n".join(body + _method_notes(obj)) + "\r\n")
            vbp.append(f"Module={obj.name}; {base}.bas")
        elif obj.kind == "Class":
            exposed = bool(obj.object_type & OBJ_EXPOSED)
            body = [
                "VERSION 1.0 CLASS", "BEGIN", "  MultiUse = -1  'True", "  Persistable = 0  'NotPersistable",
                "END",
                f'Attribute VB_Name = "{obj.name}"',
                f"Attribute VB_GlobalNameSpace = {bool(obj.object_type & OBJ_GLOBAL)}",
                f"Attribute VB_Creatable = {_creatable(project, obj)}",
                "Attribute VB_PredeclaredId = False",
                f"Attribute VB_Exposed = {exposed}",
            ]
            if sources.get(obj.name):
                put(f"{base}.cls", "\r\n".join(body) + "\r\n" + _crlf(sources[obj.name]))
            else:
                body.append("' Procedures (export with decompiled sources to get their code):")
                put(f"{base}.cls", "\r\n".join(body + _method_notes(obj)) + "\r\n")
            vbp.append(f"Class={obj.name}; {base}.cls")
        else:
            vbp.append(f"' {obj.kind} {obj.name} not exported yet")

    name = project.name or "Project1"
    ptype = project_type(project)
    vbp[0] = f"Type={ptype}"
    ext = {"Control": "ocx", "OleDll": "dll"}.get(ptype, "exe")
    if ptype != "Exe":
        vbp.insert(1, "Reference=*\\G{00020430-0000-0000-C000-000000000046}#2.0#0#"
                      "C:\\windows\\system32\\stdole2.tlb#OLE Automation")
    vbp += [
        f'Name="{name}"',
        f'ExeName32="{project.exe_name or name}.{ext}"',
    ]
    if project.description:
        vbp.append(f'Description="{project.description}"')
    if project.header.lp_sub_main:
        vbp.append('Startup="Sub Main"')
    elif ptype != "Exe":
        vbp.append('Startup="(None)"')
    vbp.append(f"CompilationType={0 if project.is_native else -1}")  # 0 = native, -1 = P-Code
    put(f"{_safe(name)}.vbp", "\r\n".join(vbp) + "\r\n")
    return written
