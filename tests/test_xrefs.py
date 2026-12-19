"""Cross-references and search on the real sample programs."""
from pathlib import Path

import pytest

from vbdec.cli import main
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file
from vbdec.xrefs import XrefIndex, find_bytes, find_text, parse_pattern

SAMPLES = Path(__file__).parent / "samples"
_cache: dict = {}


def index(rel: str) -> XrefIndex:
    if rel not in _cache:
        p = open_file(str(SAMPLES / rel))
        _cache[rel] = XrefIndex(p, collect_procedures(p)).build()
    return _cache[rel]


def test_native_callers_and_uses():
    x = index("PassGen.exe")
    assert not x.errors
    callers = {r.proc.qualified_name for r in x.refs_to("frmPassGen.isRegKey", "proc")}
    assert "frmPassGen.Form_Load" in callers
    copy = next(p for p in x.procs if p.qualified_name == "frmPassGen.cmdCopy_Click")
    uses = {(r.kind, r.target) for r in x.refs_from(copy)}
    assert ("string", " - Copied to clipboard") in uses
    assert ("member", "Clipboard.SetText") in uses
    assert ("member", "frmPassGen.Caption") in uses  # Me.Caption under the form's name
    assert ("api", "rtcMsgBox") in uses
    assert all(r.address is not None for r in x.refs_from(copy) if r.kind in ("string", "proc"))


def test_native_search_scopes():
    x = index("PassGen.exe")
    hits = x.search("clipboard")
    scopes = {h.scope for h in hits}
    assert {"strings", "code", "source"} <= scopes
    src = [h for h in hits if h.scope == "source" and "Clipboard.Clear" in h.text]
    assert src and src[0].line is not None
    assert x.search(r"cmd\w+_Click", ["names"], regex=True)
    assert not x.search("CLIPBOARD", ["source"], case=True)


def test_byte_and_text_search():
    x = index("PassGen.exe")
    img = x.project.image
    copy = next(p for p in x.procs if p.qualified_name == "frmPassGen.cmdCopy_Click")
    first = img.read(copy.address, 6)
    found = find_bytes(img, " ".join(f"{b:02X}" for b in first[:3]) + " ?? " + f"{first[4]:02X}")
    assert copy.address in found
    assert x.proc_at(copy.address) is copy
    assert any(enc == "UTF-16" for _, enc in find_text(img, "Copied to clipboard"))


@pytest.mark.parametrize("bad", ["", "8", "zz", "?? ??"])
def test_bad_patterns(bad):
    with pytest.raises(ValueError):
        parse_pattern(bad)


def test_pcode_refs():
    x = index("pcode/flow/flow.exe")
    assert not x.errors
    assert x.refs_to("two", "string")
    assert x.refs_to("rtcArray", "api")
    h = index("pcode/hello/hello.exe")
    main_proc = next(p for p in h.procs if p.is_main)
    assert [r.kind for r in h.refs_from(main_proc, "proc")] == ["proc"]
    c = index("pcode/controls/controls.exe")
    assert c.refs_to("Text1.Text", "member")


def test_cli(capsys):
    exe = str(SAMPLES / "PassGen.exe")
    assert main(["xrefs", exe, "isRegKey"]) == 0
    assert "frmPassGen.Form_Load @" in capsys.readouterr().out
    assert main(["xrefs", exe, "--from", "cmdCopy_Click"]) == 0
    assert "Clipboard.SetText" in capsys.readouterr().out
    assert main(["search", exe, "Copied to", "--in", "strings"]) == 0
    assert main(["search", exe, "--hex", "FF 15 ?? ?? ?? 00"]) == 0
    assert main(["search", exe, "--hex", "zz"]) == 1
