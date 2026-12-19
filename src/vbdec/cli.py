"""Command-line entry point: ``vbdec info FILE`` / ``vbdec gui [FILE]``."""
from __future__ import annotations

import argparse
import json
import sys

from .pe import PEError
from .report import format_text, project_to_dict
from .vb6.project import NotVBError, open_file


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="vbdec", description="Visual Basic 5/6 decompiler")
    sub = ap.add_subparsers(dest="cmd", required=True)
    info = sub.add_parser("info", help="show project structure of a VB5/6 binary")
    info.add_argument("file")
    info.add_argument("--json", action="store_true", help="output JSON")
    exp = sub.add_parser("export", help="write .vbp/.frm/.frx/.bas/.cls files")
    exp.add_argument("file")
    exp.add_argument("-o", "--out", required=True, help="output folder")
    exp.add_argument("--csharp", action="store_true", help="write a C# WinForms project instead")
    conv = sub.add_parser("convert", help="translate a VB6 source file (.frm/.bas/.cls) to C#")
    conv.add_argument("file")
    dis = sub.add_parser("disasm", help="print the annotated assembly (or P-Code) of procedures")
    dis.add_argument("file")
    dis.add_argument("name", nargs="?", default="", help="only procedures whose name contains this")
    dis.add_argument("--typelib", help="VB6.OLB (or another type library) to name every control member")
    dec = sub.add_parser("decompile", help="print the reconstructed VB source of procedures")
    dec.add_argument("file")
    dec.add_argument("name", nargs="?", default="", help="only procedures whose name contains this")
    dec.add_argument("--typelib", help="VB6.OLB (or another type library) to name every control member")
    gui = sub.add_parser("gui", help="open the graphical interface")
    gui.add_argument("file", nargs="?")
    args = ap.parse_args(argv)

    if args.cmd == "convert":
        from .convert.project import convert_source_file

        try:
            print(convert_source_file(args.file), end="")
        except OSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "gui":
        from .gui.app import run

        return run(args.file)

    try:
        project = open_file(args.file)
    except (OSError, PEError, NotVBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.cmd == "export":
        from .export import export_project
        from .vb6.procedures import collect_procedures
        from .vb6.source import SourceBuilder, object_sources

        procs = collect_procedures(project)
        sources = object_sources(SourceBuilder(project, procs))
        if args.csharp:
            from .convert.project import export_csharp

            for path in export_csharp(project, procs, args.out, sources):
                print(path)
            return 0
        for path in export_project(project, args.out, sources):
            print(path)
        return 0
    if args.cmd == "disasm":
        return _disasm(project, args.name, args.typelib)
    if args.cmd == "decompile":
        return _decompile(project, args.name, args.typelib)
    if args.json:
        print(json.dumps(project_to_dict(project), indent=2))
    else:
        print(format_text(project))
    return 0


def _decompile(project, name: str, typelib: str | None) -> int:
    from .vb6.members import MemberTables
    from .vb6.procedures import collect_procedures
    from .vb6.source import SourceBuilder

    tables = MemberTables.builtin()
    if typelib:
        tables.add_typelib(typelib)
    procs = collect_procedures(project)
    builder = SourceBuilder(project, procs, tables)
    shown = 0
    for obj in project.objects:
        chosen = [p for p in builder.object_procedures(obj) if name.lower() in p.qualified_name.lower()]
        if not chosen:
            continue
        print(f"' ===== {obj.name} =====")
        if not name:
            print(builder.object_code(obj))
        else:
            for pr in chosen:
                print(builder.procedure(pr))
        shown += len(chosen)
    if not shown:
        print(f"error: no procedure matches {name!r}", file=sys.stderr)
        return 1
    return 0


def _disasm(project, name: str, typelib: str | None) -> int:
    from .disasm import Disassembler
    from .vb6.members import MemberTables
    from .vb6.objcalls import ObjectCallResolver
    from .vb6.procedures import collect_procedures

    if not project.is_native:
        return _disasm_pcode(project, name)
    tables = MemberTables.builtin()
    if typelib:
        tables.add_typelib(typelib)
    procs = collect_procedures(project)
    calls = ObjectCallResolver(project, procs, tables)
    dis = Disassembler(project.image)
    shown = 0
    for pr in procs:
        if name.lower() not in pr.qualified_name.lower():
            continue
        try:
            lines = dis.procedure(pr.address)
        except PEError as exc:
            print(f"; {pr.qualified_name}: {exc}")
            continue
        notes = calls.resolve(pr, lines)
        print(f"\n; ---- {pr.qualified_name} ----")
        for ln in lines:
            if ln.label:
                print(f"loc_{ln.address:08X}:")
            note = notes.get(ln.address)
            print(f"  {ln.address:08X}  {ln.text(note.text if note and note.shown else '')}")
        shown += 1
    if not shown:
        print(f"error: no procedure matches {name!r}", file=sys.stderr)
        return 1
    return 0


def _disasm_pcode(project, name: str) -> int:
    from .pcode.disasm import PCodeDisassembler, PCodeError
    from .vb6.procedures import collect_procedures

    procs = collect_procedures(project)
    dis = PCodeDisassembler(project, procs)
    shown = 0
    for pr in procs:
        if pr.kind != "pcode" or name.lower() not in pr.qualified_name.lower():
            continue
        print(f"\n; ---- {pr.qualified_name} (P-Code) ----")
        try:
            insns = dis.procedure(pr)
        except PCodeError as exc:
            print(f"; {exc}")
            continue
        for ins in insns:
            if ins.label:
                print(f"loc_{ins.offset:04X}:")
            print(f"  {ins.address:08X}  {ins.offset:04X}  {ins.text()}")
        shown += 1
    if not shown:
        print(f"error: no procedure matches {name!r}", file=sys.stderr)
        return 1
    return 0

