import json

import pytest

from vbbuilder import ControlSpec, ObjectSpec, build_vb6_exe
from vbdec.cli import main
from vbdec.pe import PEError, PEImage
from vbdec.vb6.project import NotVBError, find_vb_header, load_project

FORM = 0x18083
MODULE = 0x18001
CLASS = 0x118003
USERCONTROL = 0x1DA003


def sample(**kw) -> bytes:
    objects = [
        ObjectSpec(
            "Form1",
            FORM,
            method_names=[None, "DoWork"],
            controls=[
                ControlSpec("Command1", [None, 1, None]),
                ControlSpec("Text1", [None, 0, None, None], stub="native"),
            ],
        ),
        ObjectSpec("Module1", MODULE, method_names=["Main", "Helper"]),
        ObjectSpec("CWidget", CLASS, method_names=["Class_Initialize"]),
    ]
    kw.setdefault("objects", objects)
    return build_vb6_exe(**kw)


def test_finds_header_via_entry_point():
    img = PEImage(sample())
    va = find_vb_header(img)
    assert img.read(va, 4) == b"VB5!"


def test_finds_header_by_scan_when_entry_stub_missing():
    img = PEImage(sample(entry_stub=False))
    assert img.read(find_vb_header(img), 4) == b"VB5!"


def test_project_metadata():
    p = load_project(PEImage(sample(project_name="Calc", exe_name="calc", description="A calc")))
    assert p.name == "Calc"
    assert p.exe_name == "calc"
    assert p.description == "A calc"
    assert p.runtime_dll.upper() == "MSVBVM60.DLL"
    assert p.vb_version == "VB6"
    assert p.code_type == "P-Code"
    assert "VB98" in p.path
    assert p.warnings == []


def test_native_flag():
    assert load_project(PEImage(sample(native=True))).is_native


def test_objects_methods_and_controls():
    p = load_project(PEImage(sample()))
    assert [(o.name, o.kind) for o in p.objects] == [
        ("Form1", "Form"),
        ("Module1", "Module"),
        ("CWidget", "Class"),
    ]
    form = p.objects[0]
    assert [m.name for m in form.methods] == [None, "DoWork"]
    assert all(m.address for m in form.methods)
    assert [c.name for c in form.controls] == ["Command1", "Text1"]
    cmd = form.controls[0]
    assert cmd.event_count == 3
    (h,) = cmd.handlers
    assert (h.index, h.stub_kind, h.method_index) == (1, "pcode", 1)
    assert h.target == form.methods[1].address
    (n,) = form.controls[1].handlers
    assert (n.index, n.stub_kind, n.target) == (1, "native", form.methods[0].address)
    assert [m.name for m in p.objects[1].methods] == ["Main", "Helper"]
    assert p.objects[1].controls == []


def test_declares():
    p = load_project(PEImage(sample(declares=[("user32", "MessageBoxA"), ("kernel32", "Sleep")])))
    assert [(d.library, d.function) for d in p.declares] == [
        ("user32", "MessageBoxA"),
        ("kernel32", "Sleep"),
    ]


def test_non_vb_pe_rejected():
    data = bytearray(sample())
    idx = data.find(b"VB5!")
    data[idx : idx + 4] = b"XXXX"
    with pytest.raises(NotVBError):
        load_project(PEImage(bytes(data)))


def test_garbage_rejected():
    with pytest.raises(PEError):
        PEImage(b"hello world" * 100)


def test_cli_text_and_json(tmp_path, capsys):
    f = tmp_path / "a.exe"
    f.write_bytes(sample())
    assert main(["info", str(f)]) == 0
    out = capsys.readouterr().out
    assert "[Form] Form1" in out and "Command1" in out
    assert main(["info", "--json", str(f)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["objects"][1]["methods"][0]["name"] == "Main"


def test_cli_error_exit(tmp_path, capsys):
    f = tmp_path / "bad.exe"
    f.write_bytes(b"not a pe")
    assert main(["info", str(f)]) == 1
    assert "error" in capsys.readouterr().err


def test_object_kinds():
    from vbdec.vb6.structures import classify_object

    assert classify_object(USERCONTROL) == "UserControl"
    assert classify_object(0x158003) == "PropertyPage"
    assert classify_object(0x18061) == "Module"
    assert classify_object(0x180C3) == "Form"
