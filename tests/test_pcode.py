"""P-Code: disassembly and decompilation of real VB6 P-Code programs.

The programs and their sources are test fixtures of the ``visualbasic`` Rust
crate (Apache License 2.0, see ``samples/pcode/NOTICE``). They are only parsed,
never run.
"""
import os
import shutil
import subprocess

import pytest

from vbdec.convert.project import ProjectConverter, decompiled_sources
from vbdec.pcode.disasm import PCodeDisassembler, pcode_lines
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file
from vbdec.vb6.source import SourceBuilder, object_sources

PCODE = os.path.join(os.path.dirname(__file__), "samples", "pcode")
NAMES = ["controls", "flow", "calls", "hello"]


def load(name):
    p = open_file(os.path.join(PCODE, name, f"{name}.exe"))
    return p, collect_procedures(p)


def code(name) -> dict[str, str]:
    p, procs = load(name)
    return object_sources(SourceBuilder(p, procs))


def lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines()]


@pytest.mark.parametrize("name", NAMES)
def test_every_procedure_disassembles(name):
    p, procs = load(name)
    assert not p.is_native
    dis = PCodeDisassembler(p, procs)
    pcode = [pr for pr in procs if pr.kind == "pcode"]
    assert pcode
    for pr in pcode:
        insns = dis.procedure(pr)
        assert insns and insns[-1].op.category in ("return", "branch", "return_gosub", "resume", "raise", "end")
        assert sum(i.size for i in insns) <= pr.body_size
        rows = pcode_lines(p.image, pr, insns)
        assert [r.address for r in rows] == [i.address for i in insns]


def test_form_code_with_control_properties():
    src = lines(code("controls")["Form1"])
    assert "Text1.Text = UCase$(Text1.Text) & Len(Text1.Text)" in src
    assert "Text1.SetFocus" in src
    assert "Me.Caption = Text1.Text" in src
    assert "Command1.Enabled = Not Command1.Enabled" in src
    assert "Text1.SelLength = Len(Text1.Text)" in src
    assert "Me.Move 0, 0, 4800, 3600" in src


def test_sub_main_and_function():
    src = code("hello")["Module1"]
    assert "Public Sub Main()" in src
    assert "Proc_0 = p1 + p2" in src  # Function Add(a, b): Add = a + b
    assert "= Proc_0(2, 3)" in src


def test_control_flow():
    src = code("flow")["Program"]
    ls = lines(src)
    # For loops with Step and Exit For
    assert "For var_8C = p1 To 1 Step -1" in ls
    assert "If var_8C < 2 Then Exit For" in ls
    assert "For var_88 = 0 To 20 Step 3" in ls
    # Do loops, tested at the top and at the bottom
    assert any(ln.startswith("Do Until ") for ln in ls)
    assert any(ln.startswith("Loop Until ") for ln in ls)
    # For Each, GoSub, error handling
    assert any(ln.startswith("For Each ") for ln in ls)
    assert "GoSub L19" in ls and "L19:" in ls and "Return" in ls
    assert "On Error GoTo ErrHandler" in ls and "ErrHandler:" in ls
    assert "On Error Resume Next" in ls and "Resume Next" in ls
    assert "Err.Clear" in ls and "Err.Raise 11" in ls
    assert "Proc_18 = Erl" in ls
    assert "If Err.Number <> 0 Then" in ls
    # Select Case rebuilt from its comparisons
    assert 'If p3 = "x" Then' in ls
    for want in ["Select Case p1", "Case 1, 2, 3", "Case 4 To 9", "Case Is > 100",
                 "Case 10 To 20, 30, Is < 0", "Case Else", 'Case "a", "b"', 'Case "c" To "m"',
                 'Case Is >= "x"', 'Case "one", 2 To 3', "Case 1 To 2.5", "Case 11, 12", "End Select"]:
        assert want in ls, want
    assert "could not" not in src and "?" not in src.replace("'", "")


def test_class_calls():
    src = code("calls")
    main = lines(src["Program"])
    assert "Set var_88 = New Counter" in main
    assert "var_88.Value = 5" in main  # Property Let
    assert "var_8C = var_88.AddLong(1, 2)" in main
    assert "var_98 = var_88.ScaleBy(1.5)" in main
    assert "var_A8 = var_88.Money(3)" in main  # a Currency literal
    assert "Call var_88.Init(4)" in main or "Call var_11C.Init(4)" in main
    assert "var_8C = var_8C + var_118.Area()" in main  # through the Shape interface
    counter = src["Counter"]
    assert "Public Property Get Value() As Long" in counter
    assert "Public Property Let Value(ByVal v As Long)" in counter  # names and types from the records
    assert "Public Function AddLong(ByVal a As Long, ByVal b As Long) As Long" in counter
    assert "Public Function Describe(ByVal v As Variant, text As String) As Variant" in counter
    assert "Public Function Pick(Optional ByVal which As Integer) As Integer" in counter
    square = src["Square"]
    assert "Implements Shape" in square and "Private Function Shape_Area() As Long" in square
    assert "AddLong = a + b + Proc_12(1)" in counter  # a private method of the class


WINDESKTOP = os.path.expanduser("~/.nuget/packages/microsoft.windowsdesktop.app.ref")


@pytest.mark.skipif(not shutil.which("dotnet") or not os.path.isdir(WINDESKTOP),
                    reason="needs the .NET SDK and the WinForms reference assemblies")
@pytest.mark.parametrize("name", NAMES)
def test_decompiled_pcode_compiles_as_csharp(name, tmp_path):
    p, procs = load(name)
    conv = ProjectConverter(p, decompiled_sources(p, procs))
    for fname, text in conv.files().items():
        if not fname.endswith(".csproj"):
            (tmp_path / fname).write_text(text)
    version = sorted(os.listdir(WINDESKTOP))[-1]
    ref = os.path.join(WINDESKTOP, version, "ref", "net8.0")
    refs = "".join(f'<Reference Include="{os.path.join(ref, d)}" />'
                   for d in ("System.Windows.Forms.dll", "System.Windows.Forms.Primitives.dll",
                             "System.Drawing.Common.dll", "Microsoft.Win32.SystemEvents.dll"))
    (tmp_path / "t.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
        "<TargetFramework>net8.0</TargetFramework><Nullable>disable</Nullable>"
        f"<ImplicitUsings>disable</ImplicitUsings></PropertyGroup><ItemGroup>{refs}</ItemGroup></Project>")
    r = subprocess.run(["dotnet", "build", "-nologo", "-v", "q"], cwd=tmp_path, capture_output=True,
                       text=True, timeout=600, env={**os.environ, "DOTNET_CLI_TELEMETRY_OPTOUT": "1"})
    assert r.returncode == 0, r.stdout[-3000:]
