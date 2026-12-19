"""Command-line entry point: ``vbdec info FILE`` / ``vbdec gui [FILE]``."""
from __future__ import annotations

import argparse
import json
import re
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
    exp.add_argument("--project", help="a .vbdproj project file: its renames and comments go into the code")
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
    dec.add_argument("--project", help="a .vbdproj project file: show its renames and comments")
    df = sub.add_parser("diff", help="compare two builds of a program: procedures, forms, strings, bytes")
    df.add_argument("file", help="the old build")
    df.add_argument("new", help="the new build")
    df.add_argument("--brief", action="store_true", help="list what changed, without the source diffs")
    det = sub.add_parser("detect", help="tell whether a program is packed or protected, and what compiled it")
    det.add_argument("file")
    rs = sub.add_parser("resources", help="list the program's resources, or save them to a folder")
    rs.add_argument("file")
    rs.add_argument("-o", "--out", help="save every resource (icons as .ico, bitmaps as .bmp, ...) here")
    xr = sub.add_parser("xrefs", help="list what refers to a procedure, string, API, member or variable")
    xr.add_argument("file")
    xr.add_argument("name", nargs="?", default="",
                    help="target (part of its name); without it, every target with its reference count")
    xr.add_argument("--kind", choices=["proc", "string", "api", "member", "global"], help="only this kind")
    xr.add_argument("--from", dest="from_proc", metavar="PROC",
                    help="instead: everything the procedures whose name contains PROC refer to")
    se = sub.add_parser("search", help="search names, strings, assembly and decompiled source; or bytes")
    se.add_argument("file")
    se.add_argument("query")
    se.add_argument("--regex", action="store_true", help="the query is a regular expression")
    se.add_argument("--case", action="store_true", help="match case")
    se.add_argument("--in", dest="scopes", default="names,strings,code,source",
                    help="comma-separated: names, strings, code, source (default: all)")
    se.add_argument("--hex", action="store_true", help="the query is a byte pattern, e.g. '8B 45 ?? 50'")
    se.add_argument("--raw", action="store_true", help="find the text in the file's bytes (ANSI and UTF-16)")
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

    ws = None
    if args.file.lower().endswith(".vbdproj") or getattr(args, "project", None):
        from .workspace import Workspace, WorkspaceError

        try:
            ws = Workspace.load(args.project or args.file)
        except WorkspaceError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.file.lower().endswith(".vbdproj"):
            args.file = ws.exe
        if not ws.matches(args.file):
            print(f"warning: {args.file} is not the program this project was made for "
                  "(its SHA-256 differs); renames may not fit", file=sys.stderr)
    if args.cmd == "detect":
        return _detect(args.file)
    if args.cmd == "diff":
        return _diff(args.file, args.new, args.brief)
    try:
        project = open_file(args.file)
    except NotVBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        _explain_not_vb(args.file)
        return 1
    except (OSError, PEError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.cmd == "export":
        from .export import export_project
        from .vb6.procedures import collect_procedures
        from .vb6.source import SourceBuilder, object_sources

        procs = collect_procedures(project)
        builder = SourceBuilder(project, procs)
        builder.workspace = ws
        sources = object_sources(builder)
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
        return _decompile(project, args.name, args.typelib or (ws.typelib if ws else None), ws)
    if args.cmd == "resources":
        return _resources(project, args.out)
    if args.cmd == "xrefs":
        return _xrefs(project, args.name, args.kind, args.from_proc)
    if args.cmd == "search":
        return _search(project, args)
    from .packers import detect

    report = detect(project.image, project)
    if args.json:
        d = project_to_dict(project)
        d["protection"] = {"verdict": report.verdict, "packers": report.packers, "compiler": report.compiler,
                           "entropy": report.entropy, "overlay": report.overlay,
                           "findings": [f.what for f in report.findings]}
        print(json.dumps(d, indent=2))
    else:
        print(format_text(project))
        print("\nProtection\n" + report.text())
    return 0


def _decompile(project, name: str, typelib: str | None, ws=None) -> int:
    from .vb6.members import MemberTables
    from .vb6.procedures import collect_procedures
    from .vb6.source import SourceBuilder

    tables = MemberTables.builtin()
    if typelib:
        tables.add_typelib(typelib)
    procs = collect_procedures(project)
    builder = SourceBuilder(project, procs, tables)
    builder.workspace = ws
    shown = 0
    for obj in project.objects:
        chosen = [p for p in builder.object_procedures(obj) if name.lower() in p.qualified_name.lower()
                  or (ws is not None and name and name.lower() in f"{obj.name}.{ws.proc_name(p)}".lower())]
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



def _index(project):
    from .vb6.procedures import collect_procedures
    from .xrefs import XrefIndex

    return XrefIndex(project, collect_procedures(project)).build()


def _xrefs(project, name: str, kind: str | None, from_proc: str | None) -> int:
    from .xrefs import KIND_LABELS

    idx = _index(project)
    if from_proc is not None:
        procs = [p for p in idx.procs if from_proc.lower() in p.qualified_name.lower()]
        if not procs:
            print(f"error: no procedure matches {from_proc!r}", file=sys.stderr)
            return 1
        for pr in procs:
            print(f"; ---- {pr.qualified_name} refers to ----")
            seen = set()
            for r in idx.refs_from(pr, kind):
                if (r.kind, r.target) not in seen:
                    seen.add((r.kind, r.target))
                    print(f"  {KIND_LABELS[r.kind]:<14} {_show(r.target, r.kind)}")
            callers = idx.callers(pr)
            print(f"; called from: {', '.join(sorted({r.proc.qualified_name for r in callers})) or '(nothing: event or entry point)'}")
        return 0
    if not name:
        for k, t, n in idx.targets(kind):
            print(f"{KIND_LABELS[k]:<14} {n:5}  {_show(t, k)}")
        return 0
    refs = idx.refs_to(name, kind, exact=True) or idx.refs_to(name, kind, exact=False)
    if not refs:
        print(f"error: nothing refers to {name!r}", file=sys.stderr)
        return 1
    last = None
    for r in refs:
        if (r.kind, r.target) != last:
            last = (r.kind, r.target)
            print(f"; ---- {KIND_LABELS[r.kind]} {_show(r.target, r.kind)} ----")
        print(f"  {r.where:<44} {r.text.strip()}")
    return 0


def _show(target: str, kind: str) -> str:
    return repr(target) if kind == "string" else target


def _search(project, args) -> int:
    from .xrefs import find_bytes, find_text

    if args.hex or args.raw:
        try:
            found = [(va, "") for va in find_bytes(project.image, args.query)] if args.hex else \
                find_text(project.image, args.query)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        idx = _index(project)
        for va, enc in found:
            pr = idx.proc_at(va)
            print(f"{va:08X}  {enc:<6} {pr.qualified_name if pr else ''}".rstrip())
        if not found:
            print("no match", file=sys.stderr)
            return 1
        return 0
    try:
        hits = _index(project).search(args.query, [s.strip() for s in args.scopes.split(",")],
                                      regex=args.regex, case=args.case)
    except re.error as exc:  # a bad regular expression
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for h in hits:
        print(f"{h.scope:<8} {h.where:<44} {h.text}")
    if not hits:
        print("no match", file=sys.stderr)
        return 1
    return 0


def _resources(project, out: str | None) -> int:
    from .resources import list_resources, save_all

    items = list_resources(project.image, project)
    if out:
        for path in save_all(items, out):
            print(path)
        return 0
    for r in items:
        where = f"{r.address:08X}" if r.address is not None else "  (.frx)"
        print(f"{where}  {len(r.raw):7}  {r.kind:<6} {r.label}")
        if r.kind == "text" and r.type in ("Version", "String table"):
            for line in r.text.splitlines():
                print(f"{'':27}{line}")
    if not items:
        print("no resources")
    return 0


def _detect(path: str) -> int:
    from .packers import detect

    try:
        from .pe import PEImage

        img = PEImage.from_file(path)
    except (OSError, PEError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    project = None
    try:
        project = open_file(path)
    except (NotVBError, PEError):
        pass
    print(detect(img, project).text())
    return 0


def _explain_not_vb(path: str) -> None:
    """Why a file has no VB header: packed, or made by another compiler."""
    from .packers import detect_file

    try:
        report = detect_file(path)
    except (OSError, PEError):
        return
    if report.packed or report.compiler:
        print(report.text(), file=sys.stderr)


def _diff(old_path: str, new_path: str, brief: bool) -> int:
    """Exit code 0: the same, 1: different, 2: error (like diff)."""
    from .diff import diff_projects

    try:
        old, new = open_file(old_path), open_file(new_path)
    except (OSError, PEError, NotVBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    report = diff_projects(old, new)
    print(report.text(unified=not brief))
    return 0 if report.identical else 1
