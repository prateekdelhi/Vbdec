"""Editing a compiled program and saving it as a new EXE."""
import os
import re

import pefile
import pytest

from vbdec.disasm import Disassembler
from vbdec.patch import Patcher, PatchError, default_output_name, string_literal
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")


def load(name="UUID2"):
    return open_file(os.path.join(SAMPLES, f"{name}.exe"))


def form(p, name):
    return next(o for o in p.objects if o.name == name).form


def prop(ctl, name):
    return next(x for x in ctl.properties if x.name == name)


def literals(p):
    d = Disassembler(p.image)
    out = {}
    for pr in collect_procedures(p):
        for ln in d.procedure(pr.address):
            m = re.search(r"0x([0-9a-f]+)", ln.operands)
            if m and string_literal(p.image, int(m.group(1), 16)) is not None:
                out[string_literal(p.image, int(m.group(1), 16))] = (int(m.group(1), 16), ln.address)
    return out


def test_form_properties_round_trip(tmp_path):
    p = load()
    f = form(p, "frmUUID2")
    pt = Patcher(p.image)
    pt.set_property(f, f.root, prop(f.root, "Caption"), "A much longer caption than before")
    btn = next(c for c in f.root.walk() if c.name == "cmdGenerate")
    pt.set_property(f, btn, prop(btn, "Caption"), "&Go")
    pt.set_property(f, btn, prop(btn, "Width"), 40000)  # needs the 32-bit position form
    tmr = next(c for c in f.root.walk() if c.name == "tmrAutomatic")
    pt.set_property(f, tmr, prop(tmr, "Interval"), "1234")
    out = tmp_path / "out.exe"
    pt.save(str(out))

    q = open_file(str(out))
    assert not q.warnings
    g = form(q, "frmUUID2")
    assert g.root.prop("Caption") == "A much longer caption than before"
    b2 = next(c for c in g.root.walk() if c.name == "cmdGenerate")
    assert b2.prop("Caption") == "&Go" and b2.prop("Width") == 40000 and b2.prop("Left") == btn.prop("Left")
    assert next(c for c in g.root.walk() if c.name == "tmrAutomatic").prop("Interval") == 1234
    # everything else is untouched
    names = lambda fd: [(c.name, [(x.name, x.value) for x in c.properties]) for c in fd.root.walk()]
    assert names(form(q, "frmAbout")) == names(form(p, "frmAbout"))
    assert len(list(g.root.walk())) == len(list(f.root.walk()))
    pe = pefile.PE(str(out))
    assert pe.sections[-1].Name.startswith(b".vbdec")
    assert pe.OPTIONAL_HEADER.SizeOfImage == pe.sections[-1].VirtualAddress + 0x1000
    assert [b.name for b in pe.DIRECTORY_ENTRY_BOUND_IMPORT] == [b"MSVBVM60.DLL"]


def test_same_size_edit_stays_in_place(tmp_path):
    p = load("HexScroll")
    f = form(p, "FrmHex")
    pt = Patcher(p.image)
    pt.set_property(f, f.root, prop(f.root, "ClientWidth"), 6000)
    out = tmp_path / "o.exe"
    pt.save(str(out))
    assert len(pefile.PE(str(out)).sections) == 3  # no new section needed
    assert form(open_file(str(out)), "FrmHex").root.prop("ClientWidth") == 6000


def test_string_literals(tmp_path):
    p = load()
    lits = literals(p)
    copied = next(k for k in lits if "Copied" in k)
    shell = "WScript.Shell"
    pt = Patcher(p.image)
    pt.set_string(lits[copied][0], copied + " (and this text is longer)")
    pt.set_string(lits[shell][0], "WScript.Shel")  # shorter: in place
    out = tmp_path / "s.exe"
    pt.save(str(out))
    q = open_file(str(out))
    new = literals(q)
    assert copied + " (and this text is longer)" in new
    assert new[copied + " (and this text is longer)"][1] == lits[copied][1]  # same instruction
    assert "WScript.Shel" in new and shell not in new


def test_code_patches(tmp_path):
    p = load()
    d = Disassembler(p.image)
    lines = [ln for pr in collect_procedures(p) for ln in d.procedure(pr.address)]
    jcc = next(ln for ln in lines if ln.mnemonic in ("je", "jne") and len(ln.raw) == 6)
    short = next(ln for ln in lines if ln.mnemonic in ("je", "jne") and len(ln.raw) == 2)
    call = next(ln for ln in lines if ln.mnemonic == "call")
    pt = Patcher(p.image)
    pt.invert_jump(jcc.address, jcc.raw)
    pt.force_jump(short.address, short.raw)
    pt.nop(call.address, len(call.raw))
    out = tmp_path / "c.exe"
    pt.save(str(out))
    q = open_file(str(out))
    img = q.image
    assert img.read(jcc.address, 6)[1] == jcc.raw[1] ^ 1
    assert img.read(short.address, 2) == b"\xEB" + short.raw[1:]
    assert img.read(call.address, len(call.raw)) == b"\x90" * len(call.raw)
    with pytest.raises(PatchError):
        pt.invert_jump(call.address, call.raw)


def test_force_long_jump_keeps_target():
    p = load()
    d = Disassembler(p.image)
    lines = [ln for pr in collect_procedures(p) for ln in d.procedure(pr.address)]
    jcc = next(ln for ln in lines if ln.mnemonic in ("je", "jne") and len(ln.raw) == 6)
    target = jcc.address + 6 + int.from_bytes(jcc.raw[2:], "little", signed=True)
    new = Patcher(p.image).force_jump(jcc.address, jcc.raw).new
    assert new[:2] == b"\x90\xE9"
    assert jcc.address + 6 + int.from_bytes(new[2:], "little", signed=True) == target


def test_never_overwrites_original(tmp_path):
    p = load()
    pt = Patcher(p.image)
    f = form(p, "frmUUID2")
    pt.set_property(f, f.root, prop(f.root, "Caption"), "x")
    with pytest.raises(PatchError):
        pt.save(os.path.join(SAMPLES, "UUID2.exe"))
    assert default_output_name(os.path.join(SAMPLES, "UUID2.exe")).endswith("UUID2_patched.exe")


def test_bad_values_rejected():
    p = load()
    f = form(p, "frmUUID2")
    tmr = next(c for c in f.root.walk() if c.name == "tmrAutomatic")
    with pytest.raises(PatchError):
        Patcher(p.image).set_property(f, tmr, prop(tmr, "Enabled"), "maybe")
    with pytest.raises(PatchError):
        Patcher(p.image).set_property(f, f.root, prop(f.root, "BorderStyle"), 999)
