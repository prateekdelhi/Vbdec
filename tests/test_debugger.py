"""Debugger logic that does not need Windows: values, frames, watches, call stack."""
import struct
from pathlib import Path

import pytest

from vbdec.debugger.frame import analyse_frame
from vbdec.debugger.session import Session
from vbdec.debugger.values import read_value
from vbdec.debugger.watch import WatchError, evaluate
from vbdec.disasm import Line
from vbdec.pe import PEImage
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import load_project

SAMPLES = Path(__file__).parent / "samples"


class FakeMemory:
    def __init__(self):
        self.mem: dict[int, int] = {}

    def put(self, addr, data: bytes):
        for i, b in enumerate(data):
            self.mem[addr + i] = b

    def read(self, addr, size):
        try:
            return bytes(self.mem[addr + i] for i in range(size))
        except KeyError:
            raise OSError(f"unmapped {addr:#x}") from None


def bstr(mem, addr, text):
    raw = text.encode("utf-16-le")
    mem.put(addr - 4, struct.pack("<I", len(raw)) + raw + b"\0\0")
    return addr


def test_values():
    m = FakeMemory()
    m.put(0x1000, struct.pack("<i", -5))
    assert read_value(m, 0x1000, "Long") == "-5"
    m.put(0x1010, struct.pack("<h", -1))
    assert read_value(m, 0x1010, "Boolean") == "True"
    m.put(0x1020, struct.pack("<d", 2.5))
    assert read_value(m, 0x1020, "Double") == "2.5"
    m.put(0x1030, struct.pack("<I", bstr(m, 0x2004, 'say "hi"')))
    assert read_value(m, 0x1030, "String") == '"say ""hi"""'
    m.put(0x1040, struct.pack("<I", 0))
    assert read_value(m, 0x1040, "String") == "vbNullString"
    assert read_value(m, 0x1040, "Object") == "Nothing"
    # a Long that actually points at a string shows the string
    m.put(0x1044, struct.pack("<I", bstr(m, 0x404004, "hidden text")))
    assert read_value(m, 0x1044, "Long") == '"hidden text"'
    m.put(0x404100, b"ANSI text\0")
    m.put(0x1048, struct.pack("<I", 0x404100))
    assert read_value(m, 0x1048, "Long") == '"ANSI text" (ANSI)'
    m.put(0x104C, struct.pack("<I", 0x2A41F80))
    assert read_value(m, 0x104C, "Object") == "(object)"
    # Variant holding a String, a Long, and Empty
    m.put(0x1050, struct.pack("<HHHHI", 8, 0, 0, 0, bstr(m, 0x3004, "abc")) + b"\0" * 4)
    assert read_value(m, 0x1050, "Variant") == '"abc"  (String)'
    m.put(0x1060, struct.pack("<HHHHi", 3, 0, 0, 0, 42) + b"\0" * 4)
    assert read_value(m, 0x1060, "Variant") == "42  (Long)"
    m.put(0x1070, b"\0" * 16)
    assert read_value(m, 0x1070, "Variant") == "Empty"
    m.put(0x1080, struct.pack("<d", 45000.5))
    assert read_value(m, 0x1080, "Date") == "2023-03-15 12:00:00"
    assert read_value(m, 0x9999, "Long").startswith("<unreadable")


def L(addr, mnem, ops, comment=""):
    return Line(addr, b"", mnem, ops, comment)


def test_frame_types_from_runtime_calls():
    lines = [
        L(1, "push", "ebp"), L(2, "mov", "ebp, esp"),
        L(3, "mov", "dword ptr [ebp - 0xc8], 0"),
        L(4, "mov", "eax, dword ptr [ebp + 8]"),
        L(5, "mov", "ecx, dword ptr [ebp + 0xc]"),
        L(6, "lea", "edx, [ebp - 0x24]"), L(7, "call", "dword ptr [0x401010]", "__vbaFreeStr"),
        L(8, "lea", "ecx, [ebp - 0x40]"), L(9, "call", "dword ptr [0x401014]", "__vbaFreeVar"),
        L(10, "mov", "eax, dword ptr [0x405000]"),
        L(11, "mov", "word ptr [ebp - 0x10], ax"),
    ]
    fr = analyse_frame(lines, 0x400000, 0x410000)
    byname = {s.name: s.vbtype for s in fr.all()}
    assert byname["var_C8"] == "Long"
    assert byname["var_24"] == "String"
    assert byname["var_40"] == "Variant"
    assert byname["var_10"] == "Integer"
    assert byname["Me"] == "Object" and byname["arg_C"] == "Long"
    assert byname["g_405000"] == "Long"
    assert [s.name for s in fr.locals] == ["var_10", "var_24", "var_40", "var_C8"]


def test_watch_expressions():
    m = FakeMemory()
    regs = {r: 0 for r in ("eax", "ebx", "ecx", "edx", "esi", "edi", "esp", "eip")}
    regs["ebp"] = 0x12F000
    m.put(0x12F000 - 0x24, struct.pack("<I", bstr(m, 0x505004, "WHITNEY")))
    m.put(0x5B79444, struct.pack("<i", 1234))
    fr = analyse_frame([L(1, "lea", "edx, [ebp - 0x24]"), L(2, "call", "x", "__vbaFreeStr")])
    assert evaluate("var_24", regs, m, fr).value == '"WHITNEY"'
    assert evaluate("[ebp-0x24] as String", regs, m, fr).value == '"WHITNEY"'
    assert evaluate("g_5B79444", regs, m, fr).value.startswith("1234")
    assert evaluate("&H5B79444 as Long", regs, m, fr).value.startswith("1234")
    assert evaluate("[0x5B79444]", regs, m, fr).address == 0x5B79444
    assert evaluate("ebp", regs, m, fr).value == str(0x12F000)
    regs["eax"] = 0x505004  # a register pointing at a string shows the text
    assert evaluate("eax", regs, m, fr).value == '"WHITNEY"'
    with pytest.raises(WatchError):
        evaluate("hello world", regs, m, fr)
    with pytest.raises(WatchError):
        evaluate("var_24 as Banana", regs, m, fr)


def test_session_on_real_program():
    p = load_project(PEImage.from_file(str(SAMPLES / "UUID2.exe")))
    s = Session(p, collect_procedures(p))
    click = next(x for x in s.procs if x.name == "cmdGenerate_Click")
    inside = s.lines(click)[5].address
    assert s.proc_at(inside) is click
    fr = s.frame(click)
    assert fr.args[0].name == "Me"
    assert any(v.vbtype in ("String", "Variant", "Object") for v in fr.locals)
    # call stack: two frames chained through EBP
    m = FakeMemory()
    m.put(0x12F000, struct.pack("<II", 0x12F100, inside))
    m.put(0x12F100, struct.pack("<II", 0, 0))
    regs = {"eip": s.lines(click)[0].address, "ebp": 0x12F000}
    st = s.call_stack(regs, m)
    # Me is shown by name
    m.put(0x12F008, struct.pack("<I", 0x2A41F80))
    rows = {v.name: v.value for v in s.variables(click, regs, m)}
    assert rows["Me"] == "frmUUID2 (Form)"
    full = dict(regs, eax=0x2A41F80, ebx=0, ecx=0, edx=0, esi=0, edi=0, esp=0, eflags=0x40)
    regrows = {r[0]: r for r in s.register_rows(full, m)}
    assert regrows["eax"][3] == "frmUUID2 (Form)" and regrows["eflags"][3] == "ZF"
    assert regrows["eip"][3].startswith("frmUUID2.cmdGenerate_Click")
    assert [e.label.split(" +")[0] for e in st] == ["frmUUID2.cmdGenerate_Click", "frmUUID2.cmdGenerate_Click"]
    # relocated image
    s.set_runtime_base(p.image.image_base + 0x10000)
    assert s.to_static(s.to_runtime(inside)) == inside


def test_session_navigation():
    """proc_at only disassembles nearby procedures; Step over / Step out targets."""
    from vbdec.vb6.project import open_file

    p = open_file(str(SAMPLES / "UUID2.exe"))
    procs = collect_procedures(p)
    s = Session(p, procs)
    load = next(x for x in procs if x.qualified_name == "frmUUID2.Form_Load")
    lines = s.lines(load)
    assert s.proc_at(lines[5].address) is load
    assert len(s._lines) <= 9  # not every procedure
    call = next(ln for ln in lines if ln.mnemonic == "call")
    assert s.next_after_call(call.address) == call.address + len(call.raw)
    assert s.next_after_call(lines[0].address) is None
    mem = FakeMemory()
    mem.put(0x1000, struct.pack("<I", 0x401234))
    mem.put(0x2004, struct.pack("<I", 0x405678))
    assert s.return_address({"eip": load.address, "esp": 0x1000, "ebp": 0}, mem) == 0x401234
    assert s.return_address({"eip": lines[5].address, "esp": 0, "ebp": 0x2000}, mem) == 0x405678
