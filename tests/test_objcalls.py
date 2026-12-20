"""Naming of object calls in native code, checked against the samples' source code."""
import struct
import uuid
from pathlib import Path

import pytest

from vbdec.cli import main
from vbdec.disasm import Disassembler
from vbdec.typelib import TypeLibError, parse_typelib
from vbdec.vb6.members import MemberTables
from vbdec.vb6.objcalls import ObjectCallResolver
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file

SAMPLES = Path(__file__).parent / "samples"
_cache = {}


def _notes(program: str, name: str, tables=None) -> list[str]:
    if program not in _cache:
        p = open_file(SAMPLES / f"{program}.exe")
        procs = collect_procedures(p)
        _cache[program] = (p, procs, Disassembler(p.image))
    p, procs, dis = _cache[program]
    res = ObjectCallResolver(p, procs, tables)
    pr = next(x for x in procs if x.qualified_name == name)
    out = res.resolve(pr, dis.procedure(pr.address))
    return [ci.text for _, ci in sorted(out.items()) if ci.invoke not in ("runtime", "control")]


def test_controls_and_constants():
    # If chkAutomatic.Value = 1 Then tmrAutomatic.Enabled = True Else ... = False
    assert _notes("UUID2", "frmUUID2.chkAutomatic_Click") == [
        "chkAutomatic.Value", "tmrAutomatic.Enabled = True", "tmrAutomatic.Enabled = False"]


def test_global_objects_and_me():
    # Clipboard.Clear / Clipboard.SetText TxtHex.Text / Me.Caption = Me.Caption & ...
    notes = _notes("HexScroll", "FrmHex.CmdCopy_Click")
    for want in ("Clipboard.Clear", "TxtHex.Text", "Clipboard.SetText", "Me.Caption", "Me.Caption = …",
                 "tmrNoteClear.Enabled = True"):
        assert want in notes
    load = _notes("HexScroll", "FrmHex.Form_Load")
    assert ["App.Major", "App.Minor", "App.Revision"] == [n for n in load if n.startswith("App.")]
    assert "Me.Tag = …" in load


def test_own_procedures_by_vtable_slot():
    assert "Me.Proc_0_10" in _notes("UUID2", "frmUUID2.cmdGenerate_Click")  # makeUUID2
    assert "Me.isRegKey" in _notes("UUID2", "frmUUID2.menuSave_Click")


def test_other_forms_and_their_public_variables():
    # chkQuote_Click: frmPassGen.useQuote = chkQuote.Value (the 3rd public variable)
    assert _notes("PassGen", "frmSpecial.chkQuote_Click") == ["chkQuote.Value", "frmPassGen.useQuote = …"]
    # frmPassGen.cmdSpecial_Click: frmSpecial.Visible = True
    assert "frmSpecial.Visible = True" in _notes("PassGen", "frmPassGen.cmdSpecial_Click")


def test_string_constants_and_list_members():
    notes = _notes("PassGen", "frmPassGen.addLenNumbers")
    assert 'cmbLength.Tag = "16"' in notes
    assert "cmbLength.Clear" in notes and "cmbLength.AddItem" in notes
    copy = _notes("PassGen", "frmPassGen.cmdCopy_Click")
    for want in ("lstPasswords.SelCount", "lstPasswords.ListCount", "lstPasswords.Selected",
                 "lstPasswords.List", "Clipboard.GetText"):
        assert want in copy
    # the procedure ends at the call to __vbaErrorOverflow; cmdGenerate_Click is not part of it
    assert "chkUpperChars.Value" not in copy


@pytest.mark.parametrize("program", ["UUID2", "HexScroll", "PassGen"])
def test_every_object_call_is_named(program):
    p = open_file(SAMPLES / f"{program}.exe")
    procs = collect_procedures(p)
    res, dis = ObjectCallResolver(p, procs), Disassembler(p.image)
    unnamed = [ci.text for pr in procs for ci in res.resolve(pr, dis.procedure(pr.address)).values()
               if "[" in ci.text]
    assert unnamed == []


def test_cli_disasm(capsys):
    assert main(["disasm", str(SAMPLES / "UUID2.exe"), "chkAutomatic_Click"]) == 0
    out = capsys.readouterr().out
    assert "; tmrAutomatic.Enabled = True" in out and "frmUUID2.chkAutomatic_Click" in out


# ---- type libraries -----------------------------------------------------------------

def _typelib(iface: str, iid: str, members: list[tuple[str, int, int]]) -> bytes:
    """A minimal MSFT type library with one dual interface.

    members: (name, vtable offset, invkind) with invkind 1 method, 2 get, 4 let."""
    names = bytearray()

    def name(s: str) -> int:
        off = len(names)
        raw = s.encode()
        names.extend(struct.pack("<iii", -1, -1, len(raw)) + raw + b"\0" * (-len(raw) % 4))
        return off

    lib_name, t_name = name("VBTest"), name(iface)
    m_names = [name(n) for n, _, _ in members]
    guids = uuid.UUID(iid).bytes_le + b"\0" * 8
    recs = b"".join(struct.pack("<iiihhiii", 28, 0, 0, off, 0, kind << 3, 0, 0) for _, off, kind in members)
    funcs = struct.pack("<i", len(recs)) + recs
    funcs += b"".join(struct.pack("<I", 0x60020000 + i) for i in range(len(members)))
    funcs += b"".join(struct.pack("<i", n) for n in m_names)
    head = 0x54 + 4 + 15 * 16
    p_ti, p_guid = head, head + 0x64
    p_names = p_guid + len(guids)
    p_funcs = p_names + len(names)
    hdr = bytearray(0x54)
    hdr[0:4] = b"MSFT"
    struct.pack_into("<IiiiIi", hdr, 4, 0x00010002, -1, 0, 0, 0, 0)
    struct.pack_into("<i", hdr, 32, 1)
    struct.pack_into("<i", hdr, 56, lib_name)
    segs = [(p_ti, 0x64), (-1, 0), (-1, 0), (-1, 0), (-1, 0), (p_guid, len(guids)), (-1, 0), (p_names, len(names))]
    segs += [(-1, 0)] * (15 - len(segs))
    seg = b"".join(struct.pack("<iiii", o, n, -1, 0) for o, n in segs)
    ti = bytearray(0x64)
    struct.pack_into("<ii", ti, 0, 4, p_funcs)  # TKIND_DISPATCH
    struct.pack_into("<i", ti, 0x18, len(members))
    struct.pack_into("<iii", ti, 0x2C, 0, 0x40, t_name)  # dual
    struct.pack_into("<i", ti, 0x54, -1)
    return bytes(hdr) + struct.pack("<i", 0) + seg + bytes(ti) + guids + bytes(names) + funcs


def test_typelib_names_more_members(tmp_path):
    lib = _typelib("_CheckBox", "33AD4EF9-6699-11CF-B70C-00AA0060D393",
                   [("Caption", 0x50, 2), ("Caption", 0x54, 4), ("Refresh", 0x200, 1)])
    parsed = parse_typelib(lib)
    assert parsed.name == "VBTest"
    t = parsed.types[0]
    assert (t.name, t.kind, t.guid) == ("_CheckBox", "dispatch", "33AD4EF9-6699-11CF-B70C-00AA0060D393")
    assert [(m.name, m.vtable_offset, m.invoke) for m in t.members] == [
        ("Caption", 0x50, "get"), ("Caption", 0x54, "let"), ("Refresh", 0x200, "method")]
    path = tmp_path / "test.olb"
    path.write_bytes(lib)
    tables = MemberTables.with_typelib(str(path))
    assert tables.member("CheckBox", 0x200) == ("Refresh", "method")
    assert tables.member("CheckBox", 0xE0) == ("Value", "get")  # built-in entries stay
    assert "VBTest" in tables.source


def test_typelib_errors():
    with pytest.raises(TypeLibError):
        parse_typelib(b"not a type library")
    with pytest.raises(TypeLibError):
        parse_typelib(b"MSFT" + b"\x02\x00\x01\x00" + b"\xff" * 16)


def test_derived_property_slots_match_measured():
    """Property slots from the runtime's tables agree with every measured one."""
    from vbdec.vb6.members import derived_properties
    from vbdec.vb6.members_data import MEMBERS

    derived = derived_properties()
    checked = 0
    for ctl, table in MEMBERS.items():
        for off, (name, invoke) in table.items():
            if invoke in ("get", "let") and off in derived.get(ctl, {}) and name != "ActiveForm":  # MDIForm
                assert derived[ctl][off] == (name, invoke), (ctl, hex(off))
                checked += 1
    assert checked > 40
    assert derived["TextBox"][0x5C] == ("BackColor", "let")


def test_ado_tables():
    from vbdec.vb6.members import MemberTables

    t = MemberTables.builtin()
    assert t.member("Connection15", 0x40) == ("Execute", "method")
    assert t.arg_count("Connection15", 0x40) == (4, True)
    assert t.member("Recordset15", 0x54) == ("Fields", "get")
    assert t.returns("Recordset15", 0x54) == "Fields"
    assert t.member("Field20", 0x34) == ("Value", "get")
    assert t.iids["0000050E-0000-0010-8000-00AA006D2EA4"] == "Recordset15"
