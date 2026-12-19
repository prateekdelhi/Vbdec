from vbbuilder import ControlSpec, ObjectSpec, build_vb6_exe
from vbdec.disasm import Disassembler, hexdump
from vbdec.pe import PEImage
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import load_project
from vbdec.vb6.source import procedure_source


def project(native: bool):
    objs = [
        ObjectSpec("Form1", 0x18083, method_names=[None, "DoWork"],
                   controls=[ControlSpec("Command1", [0], stub="native" if native else "pcode")]),
        ObjectSpec("Module1", 0x18001, method_names=["Main"]),
    ]
    return load_project(PEImage(build_vb6_exe(objects=objs, native=native)))


def test_native_procedures_and_disassembly():
    p = project(native=True)
    procs = collect_procedures(p)
    names = [x.qualified_name for x in procs]
    assert "Form1.DoWork" in names and "Module1.Main" in names
    assert "Form1.Command1_Event0" in names
    d = Disassembler(p.image)
    main = next(x for x in procs if x.name == "Main")
    lines = d.procedure(main.address)
    text = [ln.text() for ln in lines]
    assert text[0] == "push ebp"
    assert any("ThunRTMain" in t for t in text)  # IAT call named
    assert any("'Hello0'" in t for t in text)  # string literal shown
    assert lines[-1].mnemonic == "ret"
    assert any(ln.label for ln in lines)  # branch target marked
    assert "Sub Main()" in procedure_source(main)


def test_pcode_procedures():
    p = project(native=False)
    procs = collect_procedures(p)
    work = next(x for x in procs if x.name == "DoWork")
    assert work.kind == "pcode" and work.body_size == 4 and work.arg_size == 4
    assert work.body_start == work.address - 4
    dump = hexdump(p.image, work.body_start, work.body_size)
    assert dump[0].operands == "F4 01 13 00"
    ev = next(x for x in procs if x.method_index == 0)
    assert ev.name == "Command1_Event0" and ev.is_event
