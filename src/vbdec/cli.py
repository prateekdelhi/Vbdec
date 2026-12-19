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

        if args.csharp:
            from .convert.project import export_csharp
            from .vb6.procedures import collect_procedures

            for path in export_csharp(project, collect_procedures(project), args.out):
                print(path)
            return 0
        for path in export_project(project, args.out):
            print(path)
        return 0
    if args.json:
        print(json.dumps(project_to_dict(project), indent=2))
    else:
        print(format_text(project))
    return 0
