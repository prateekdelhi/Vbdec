"""Comparing two builds of a program."""
import os

import pytest

from vbdec.cli import main
from vbdec.diff import diff_projects, normalize
from vbdec.patch import Patcher
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")
PASSGEN = os.path.join(SAMPLES, "PassGen.exe")


@pytest.fixture(scope="module")
def patched(tmp_path_factory):
    p = open_file(PASSGEN)
    pt = Patcher(p.image)
    f = next(o for o in p.objects if o.name == "frmPassGen").form
    c = next(c for c in f.root.walk() if c.name == "cmdCopy")
    pt.set_property(f, c, next(x for x in c.properties if x.name == "Caption"), "&Kopy")
    pt.set_string(0x4070AC, " - Copied to clipbrd")  # same length or shorter: stays in place
    pr = next(x for x in collect_procedures(p) if x.name == "Proc_0_93")
    pt.nop(pr.address + 0x30, 2)
    out = tmp_path_factory.mktemp("diff") / "PassGen.patched.exe"
    pt.save(str(out))
    return str(out)


def test_identical():
    r = diff_projects(open_file(PASSGEN), open_file(PASSGEN))
    assert r.identical and r.same_layout and not r.bytes
    assert "The two programs are the same." in r.text()


def test_patched_copy(patched):
    r = diff_projects(open_file(PASSGEN), open_file(patched))
    assert sorted(p.name for p in r.changed("changed")) == ["frmPassGen.Proc_0_93", "frmPassGen.cmdCopy_Click"]
    assert not r.changed("added") and not r.changed("removed")
    assert r.properties == [("frmPassGen.cmdCopy.Caption", "'C&opy'", "'&Kopy'")]
    assert r.strings_added == [" - Copied to clipbrd"] and r.strings_removed == [" - Copied to clipboard"]
    assert r.same_layout and any(b.where.startswith("frmPassGen.Proc_0_93") and b.new == b"\x90\x90"
                                 for b in r.bytes)
    copy = next(p for p in r.procs if p.name == "frmPassGen.cmdCopy_Click")
    u = copy.unified()
    assert '-        Me.Caption = Me.Caption & " - Copied to clipboard"' in u
    assert '+        Me.Caption = Me.Caption & " - Copied to clipbrd"' in u
    assert copy.stats == (1, 1)


def test_different_programs():
    r = diff_projects(open_file(PASSGEN), open_file(os.path.join(SAMPLES, "UUID2.exe")))
    assert r.objects_added and r.objects_removed and not r.same_layout
    assert ("name", "PassGen", "UUID2") in r.info


def test_normalize_ignores_moved_addresses():
    assert normalize("x = g_41F40C\nGoTo L1A2B") == normalize("x = g_41F50C\nGoTo L1A3B")
    assert normalize("x = 1") != normalize("x = 2")


def test_cli(patched, capsys):
    assert main(["diff", PASSGEN, PASSGEN]) == 0
    assert main(["diff", PASSGEN, patched, "--brief"]) == 1
    out = capsys.readouterr().out
    assert "~ procedure frmPassGen.cmdCopy_Click" in out and "@@" not in out
    assert main(["diff", PASSGEN, os.path.join(SAMPLES, "nope.exe")]) == 2
