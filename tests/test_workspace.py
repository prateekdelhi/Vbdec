"""Project files: renames, comments and saved patches."""
import json
import os
import re

import pytest

from vbdec.cli import main
from vbdec.patch import Patcher, string_literal
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file
from vbdec.vb6.source import SourceBuilder, object_sources
from vbdec.workspace import Workspace, WorkspaceError, check_name

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")
PASSGEN = os.path.join(SAMPLES, "PassGen.exe")


@pytest.fixture(scope="module")
def passgen():
    p = open_file(PASSGEN)
    procs = collect_procedures(p)
    return p, procs, SourceBuilder(p, procs)


def named(procs, name):
    return next(x for x in procs if x.name == name)


def test_renames_and_comments_in_source(passgen):
    p, procs, b = passgen
    ws = Workspace.for_program(PASSGEN)
    copy, isreg, load = named(procs, "cmdCopy_Click"), named(procs, "isRegKey"), named(procs, "Form_Load")
    ws.rename_proc(isreg, "KeyExists")
    ws.rename("var_20", "idx", copy)
    assert ws.rename("ourPath", "RegPath", copy) == "object:frmPassGen"
    ws.set_proc_comment(copy, "Copies the selected passwords")
    b.workspace = ws
    try:
        text = b.procedure(copy)
        assert "For idx = 0 To lstPasswords.ListCount - 1" in text
        assert "var_20" not in text
        assert text.startswith("' Copies the selected passwords\nPrivate Sub cmdCopy_Click()")
        assert '" - Copied to clipboard"' in text  # strings are never renamed
        load_text = b.procedure(load)
        assert "KeyExists(RegPath)" in load_text and "isRegKey" not in load_text
        code = object_sources(b)["frmPassGen"]
        assert "Public RegPath As String" in code and "Public Function KeyExists(" in code
        assert ws.original_name("idx", copy) == "var_20"
        ws.rename("idx", "", copy)  # back to the original
        assert "For var_20 = 0" in b.procedure(copy)
    finally:
        b.workspace = None


def test_rename_scopes_do_not_leak(passgen):
    p, procs, b = passgen
    ws = Workspace()
    ws.rename("var_20", "idx", named(procs, "cmdCopy_Click"))
    other = next(x for x in procs if x.name != "cmdCopy_Click" and re.search(r"\bvar_20\b", b.raw_procedure(x)))
    b.workspace = ws
    try:
        assert "var_20" in b.procedure(other)
    finally:
        b.workspace = None
    assert ws.scope_for("g_41F40C", other) == "global"


@pytest.mark.parametrize("bad", ["", "1abc", "my name", "Dim", "a-b", "x" * 300])
def test_bad_names(bad):
    with pytest.raises(WorkspaceError):
        check_name(bad)


def test_save_and_load(tmp_path, passgen):
    p, procs, _ = passgen
    ws = Workspace.for_program(PASSGEN)
    ws.rename_proc(named(procs, "Proc_0_93"), "RestartTimer")
    ws.set_comment(0x410686, "error handler")
    path = ws.save(str(tmp_path / "pg"))
    assert path.endswith(".vbdproj") and not ws.dirty
    data = json.loads(open(path).read())
    same_drive = os.path.splitdrive(str(tmp_path))[0].lower() == os.path.splitdrive(PASSGEN)[0].lower()
    # relative to the project file, unless the two are on different drives (Windows)
    assert data["format"] == "vbdec-project" and os.path.isabs(data["exe"]) != same_drive
    back = Workspace.load(path)
    assert os.path.samefile(back.exe, PASSGEN) and back.matches(PASSGEN)
    assert back.proc_names == ws.proc_names and back.comment(0x410686) == "error handler"
    assert not back.matches(os.path.join(SAMPLES, "UUID2.exe"))
    (tmp_path / "bad.vbdproj").write_text('{"format": "other"}')
    with pytest.raises(WorkspaceError):
        Workspace.load(str(tmp_path / "bad.vbdproj"))


def test_patches_round_trip(tmp_path):
    p = open_file(os.path.join(SAMPLES, "UUID2.exe"))
    f = next(o for o in p.objects if o.name == "frmUUID2").form
    pt = Patcher(p.image)
    btn = next(c for c in f.root.walk() if c.name == "cmdGenerate")
    pt.set_property(f, btn, next(x for x in btn.properties if x.name == "Caption"), "&Go")
    pr = collect_procedures(p)[0]
    pt.nop(pr.address, 1)
    lit = next(va for va in range(p.image.image_base, p.image.image_base + 0x20000, 4)
               if p.image.is_valid_va(va - 4) and (s := string_literal(p.image, va)) and len(s) > 3)
    pt.set_string(lit, "Changed")
    ws = Workspace(patches=Workspace.patches_from(pt))
    path = ws.save(str(tmp_path / "u.vbdproj"))

    q = open_file(os.path.join(SAMPLES, "UUID2.exe"))
    pt2 = Patcher(q.image)
    assert Workspace.load(path).apply_patches(pt2, q) == []
    assert [(e.kind, e.address, e.new) for e in pt2.edits] == [(e.kind, e.address, e.new) for e in pt.edits]


def test_cli_uses_project(tmp_path, capsys, passgen):
    p, procs, _ = passgen
    ws = Workspace.for_program(PASSGEN)
    ws.rename_proc(named(procs, "isRegKey"), "KeyExists")
    path = ws.save(str(tmp_path / "pg.vbdproj"))
    assert main(["decompile", path, "KeyExists"]) == 0
    assert "Function KeyExists(" in capsys.readouterr().out
    assert main(["decompile", PASSGEN, "Form_Load", "--project", path]) == 0
    assert "KeyExists(" in capsys.readouterr().out
    out = tmp_path / "exp"
    assert main(["export", PASSGEN, "-o", str(out), "--project", path]) == 0
    frm = (out / "frmPassGen.frm").read_text(encoding="latin-1")
    assert "KeyExists" in frm and "isRegKey" not in frm
