import struct

import pytest

from vbbuilder import ControlSpec, ObjectSpec, block, build_vb6_exe, vbstr
from vbdec.pe import PEImage
from vbdec.vb6 import formprops
from vbdec.vb6.forms import FormError, parse_form_stream
from vbdec.vb6.frm import write_frm
from vbdec.vb6.project import load_project

FORM, CMD, FRAME, OPT, LIST, PIC, MENU, IMAGE, EXT = 13, 4, 3, 6, 8, 0, 19, 24, 255


def font(name="Tahoma", size=8.25, bold=False, italic=False):
    n = name.encode()
    return bytes([1, 0, 0, 2 if italic else 0]) + struct.pack("<HI", 700 if bold else 400, int(size * 10000)) \
        + bytes([len(n)]) + n


def sep(*scope):
    return bytes([0xFF, *scope])


def form_stream():
    form_props = (
        bytes([53]) + struct.pack("<4i", 60, 345, 4680, 3090)
        + bytes([64]) + font(bold=True)
        + bytes([70, 2])
    )
    lst = bytes([20]) + struct.pack("<HH", 2, 0) + b"".join(struct.pack("<H", len(t)) + t for t in (b"one", b"two"))
    return b"".join([
        block("Form1", FORM, form_props), sep(1),
        block("Command1", CMD, bytes([4]) + struct.pack("<4h", 120, 240, 1215, 495) + bytes([41, 1])), sep(3),
        block("Frame1", FRAME), sep(1),
        block("Option1", OPT, array_index=0), sep(3),
        block("Option1", OPT, array_index=1), sep(3, 3),
        block("List1", LIST, lst), sep(3),
        block("Picture1", PIC, bytes([0]) + struct.pack("<H", 0x20) + bytes([99, 1, 2, 3])), sep(3),
        block("Winsock1", EXT, b"\x21\x43\x34\x12" + b"\0" * 20, prog_id="MSWinsockLib.Winsock"), sep(3),
        block("mnuFile", MENU, bytes([6, 0xFF, 7, 0xFF])), sep(2),
        block("mnuOpen", MENU, bytes([8]) + struct.pack("<H", 15)), sep(2),
        block("mnuExit", MENU), sep(3, 2),
        block("mnuHelp", MENU), sep(4),
    ])


def names(ctl):
    return [ctl.name, [names(c) for c in ctl.children]] if ctl.children else ctl.name


def test_tree_shape():
    root, frx, warnings = parse_form_stream(form_stream(), 0x1000)
    assert names(root) == [
        "Form1",
        ["Command1", ["Frame1", ["Option1", "Option1"]], "List1", "Picture1", "Winsock1",
         ["mnuFile", ["mnuOpen", "mnuExit"]], "mnuHelp"],
    ]
    frame = root.children[1]
    assert [c.array_index for c in frame.children] == [0, 1]
    assert root.children[4].type_name == "MSWinsockLib.Winsock"
    assert len(warnings) == 1  # Picture1 stops at opcode 99


def test_properties():
    root, frx, _ = parse_form_stream(form_stream(), 0x1000)
    assert root.prop("ClientWidth") == 4680 and root.prop("ClientHeight") == 3090
    assert root.prop("StartUpPosition") == 2
    f = root.prop("Font")
    assert (f.name, f.size, f.weight) == ("Tahoma", 8.25, 700)
    cmd = root.children[0]
    assert (cmd.prop("Left"), cmd.prop("Top"), cmd.prop("Width"), cmd.prop("Height")) == (120, 240, 1215, 495)
    assert cmd.prop("Style") == 1
    lst = root.children[2]
    assert lst.prop("List") == ["one", "two"]
    pic = root.children[3]
    assert pic.prop("AutoRedraw") is True
    assert pic.unparsed_opcode == 99 and pic.unparsed == bytes([99, 1, 2, 3])
    assert root.children[5].children[0].prop("Shortcut") == 15
    assert [i.offset for i in frx] == [0, len(frx[0].data)]  # List1, then the Winsock blob
    ws = root.children[4]
    assert ws.prop("_ExtentX") == 0 and ws.prop("OleObjectBlob")


def test_position_escape_to_i32():
    props = bytes([4]) + struct.pack("<h", -32768) + struct.pack("<4i", 70000, 1, 2, 3)
    stream = block("F", FORM) + sep(1) + block("C", CMD, props) + sep(4)
    root, _, _ = parse_form_stream(stream, 0)
    c = root.children[0]
    assert (c.prop("Left"), c.prop("Height")) == (70000, 3)


def test_length_over_64k(monkeypatch):
    monkeypatch.setitem(formprops.PROPERTY_TABLE, IMAGE, {7: ("Picture", formprops.PICTURE)})
    img = b"BM" + b"\x11" * 0x10010
    blob = struct.pack("<I", len(img) + 8) + b"lt\0\0" + struct.pack("<I", len(img)) + img
    big = block("Image1", IMAGE, bytes([7]) + blob)
    assert len(big) > 0x10000
    truncated = struct.pack("<H", len(big) & 0xFFFF) + big[2:]
    stream = block("F", FORM) + sep(1) + truncated + sep(4)
    root, frx, _ = parse_form_stream(stream, 0)
    im = root.children[0]
    assert im.name == "Image1" and im.prop("Picture").startswith("<picture")
    assert frx[0].data[:4] == struct.pack("<I", len(img) + 8)
    assert len(frx[0].data) == len(img) + 12


def test_utf16_string():
    monkey = {12: ("Text", formprops.STR)}
    formprops.PROPERTY_TABLE.setdefault(2, {}).update(monkey)
    try:
        text = "héllo"
        props = bytes([12]) + struct.pack("<H", len(text)) + text.encode("utf-16-le") + b"\0"
        stream = block("F", FORM) + sep(1) + block("T", 2, props) + sep(4)
        root, _, _ = parse_form_stream(stream, 0)
        assert root.children[0].prop("Text") == text
    finally:
        formprops.PROPERTY_TABLE[2].pop(12)


def test_bad_stream_raises():
    with pytest.raises(FormError):
        parse_form_stream(b"\x30\x00garbage", 0)
    with pytest.raises(FormError):  # closes more levels than are open
        parse_form_stream(block("F", FORM) + sep(1) + block("A", CMD) + sep(3, 3, 3) + block("B", CMD) + sep(4), 0)


def test_frm_output():
    root, frx, warnings = parse_form_stream(form_stream(), 0x1000)
    from vbdec.vb6.forms import FormData
    from vbdec.vb6.structures import GuiObjectInfo

    fd = FormData(root, frx, GuiObjectInfo.parse(b"\0" * 93), warnings)
    text, frx_bytes = write_frm("Form1", fd, ["Command1 event #1 -> Sub DoWork"])
    assert text.startswith("VERSION 5.00\r\nBegin VB.Form Form1 \r\n")
    assert "   Begin VB.CommandButton Command1 \r\n" in text
    assert "      Begin VB.OptionButton Option1 \r\n         Index           =   1\r\n" in text
    assert '      List            =   "Form1.frx":0000\r\n' in text
    assert "      Shortcut        =   ^O\r\n" in text
    assert "   BeginProperty Font \r\n      Name            =   \"Tahoma\"" in text
    assert 'Attribute VB_Name = "Form1"' in text
    lines = [ln.strip() for ln in text.split("\r\n")]
    assert sum(ln.startswith("Begin ") for ln in lines) == lines.count("End") == 12
    assert frx_bytes == b"".join(i.data for i in frx)


def test_form_attached_to_project(tmp_path):
    data = build_vb6_exe(objects=[
        ObjectSpec("Form1", 0x18083, method_names=["Command1_Click"],
                   controls=[ControlSpec("Command1", [0])], form_stream=form_stream()),
        ObjectSpec("Module1", 0x18001, method_names=["Main"]),
    ])
    p = load_project(PEImage(data))
    form = p.objects[0].form
    assert form is not None and form.root.name == "Form1"
    assert p.objects[1].form is None
    from vbdec.cli import main

    out = tmp_path / "out"
    exe = tmp_path / "a.exe"
    exe.write_bytes(data)
    assert main(["export", str(exe), "-o", str(out)]) == 0
    frm = (out / "Form1.frm").read_text(encoding="latin-1")
    assert "Begin VB.CommandButton Command1" in frm
    assert (out / "Form1.frx").read_bytes() == form.frx_bytes
