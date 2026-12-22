"""VB6 -> C# translation."""
import glob
import os
import shutil
import subprocess

import pytest

from vbdec.convert.csharp import ModuleConverter, ModuleSymbols, ProjectSymbols
from vbdec.convert.project import ProjectConverter, convert_source_text, decompiled_sources
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")


def cs(code: str, kind: str = "Module", controls: dict | None = None) -> str:
    symbols = ProjectSymbols()
    ms = ModuleSymbols("M", kind)
    ms.controls = controls or {}
    symbols.modules["m"] = ms
    return ModuleConverter("M", kind, code, symbols).class_source()


def body(code: str, **kw) -> str:
    out = cs("Sub T()\n" + code + "\nEnd Sub\n", **kw)
    start = out.index("void T()")
    return out[start:]


def test_expressions():
    b = body('Dim s As String, n As Integer\ns = "a" & n & vbCrLf\nn = Len(s) Mod 3\nIf s <> "" And n > 2 Then n = 0')
    assert 's = "a" + n + "\\r\\n";' in b
    assert "n = s.Length % 3;" in b
    assert 'if (s != "" && n > 2) n = 0;' in b


def test_string_number_comparison_uses_val():
    b = body('Dim s As String\nIf s > 5 Then s = ""', controls={})
    assert "Conversion.Val(s) > 5" in b


def test_loops_and_select():
    b = body("Dim i As Integer, t As Long\nFor i = 10 To 1 Step -2\n  t = t + i\nNext i\n"
             "Select Case t\n  Case 1, 2\n    t = 0\n  Case Else\n    t = 1\nEnd Select\n"
             "Do While t < 5\n  t = t + 1\nLoop")
    assert "for (i = 10; i >= 1; i -= 2)" in b
    assert "case 1: case 2:" in b and "default:" in b
    assert "while (t < 5)" in b


def test_select_with_ranges_becomes_if_chain():
    b = body("Dim v As Integer\nSelect Case v\n  Case 1 To 5\n    v = 0\n  Case Is > 10\n    v = 1\nEnd Select")
    assert "if (v >= 1 && v <= 5)" in b
    assert "else if (v > 10)" in b


def test_function_result_and_exit():
    out = cs("Function F(x As Integer) As Integer\n  If x = 0 Then Exit Function\n  F = x * 2\nEnd Function\n")
    assert "public static int F(int x)" in out
    assert "if (x == 0) return result;" in out
    assert "result = x * 2;" in out


def test_on_error_goto_becomes_try_catch():
    b = body('On Error GoTo fail\nx = 1\nExit Sub\nfail:\nMsgBox "e", vbCritical')
    assert "try" in b and "catch (Exception ex)" in b
    assert "ProjectData.SetProjectError(ex);" in b
    assert 'Interaction.MsgBox("e", MsgBoxStyle.Critical)' in b


def test_controls_map_to_winforms():
    b = body('chk.Value = 1\nlbl.Caption = "x"\nlst.AddItem "a"\nlst.Clear',
             kind="Form", controls={"chk": "CheckBox", "lbl": "Label", "lst": "ListBox"})
    assert "chk.CheckState = (CheckState)1;" in b
    assert 'lbl.Text = "x";' in b
    assert 'lst.Items.Add("a");' in b
    assert "lst.Items.Clear();" in b


def test_call_without_parentheses_and_late_binding():
    b = body('Dim o As Object\nSet o = CreateObject("WScript.Shell")\no.Run "notepad", 1')
    assert 'o = Interaction.CreateObject("WScript.Shell");' in b
    assert 'o.Run("notepad", 1);' in b


@pytest.mark.parametrize("frm", sorted(glob.glob(os.path.join(SAMPLES, "*.frm"))))
def test_real_sources_translate_without_todo(frm):
    with open(frm, encoding="latin-1") as fh:
        text = fh.read()
    out, name = convert_source_text(text, frm)
    assert f"class {name} : Form" in out
    assert "TODO" not in out


def test_designer_from_compiled_form():
    p = open_file(os.path.join(SAMPLES, "PassGen.exe"))
    conv = ProjectConverter(p, decompiled_sources(p, collect_procedures(p)))
    d = conv.designer("frmPassGen")
    assert 'this.cmdClose.Text = "&Close";' in d
    assert "this.cmbPIM.DropDownStyle = ComboBoxStyle.DropDownList;" in d
    assert "this.menuExit.ShortcutKeys = Keys.Control | Keys.E;" in d
    assert "this.tmrAutomatic.Interval = 60000;" in d
    assert "this.ClientSize = new Size(800, 328);" in d
    assert "this.cmdClose.Click += (s, e) => cmdClose_Click();" in d


def _real_project(stem, decompiled_only=False):
    p = open_file(os.path.join(SAMPLES, f"{stem}.exe"))
    src = decompiled_sources(p, collect_procedures(p))
    for f in [] if decompiled_only else glob.glob(os.path.join(SAMPLES, f"{stem}.*.frm")):
        with open(f, encoding="latin-1") as fh:
            src[f.split(".")[-2]] = fh.read()
    return ProjectConverter(p, src)


def test_event_parameters_become_ref_when_assigned():
    out = cs("Private Sub Form_KeyPress(KeyAscii As Integer)\n  KeyAscii = 0\nEnd Sub\n", kind="Form")
    assert "private void Form_KeyPress(ref int KeyAscii)" in out


WINDESKTOP = os.path.expanduser("~/.nuget/packages/microsoft.windowsdesktop.app.ref")


@pytest.mark.skipif(not shutil.which("dotnet") or not os.path.isdir(WINDESKTOP),
                    reason="needs the .NET SDK and the WinForms reference assemblies")
@pytest.mark.parametrize("decompiled_only", [False, True], ids=["source", "decompiled"])
@pytest.mark.parametrize("stem", ["UUID2", "HexScroll", "PassGen"])
def test_generated_csharp_compiles(stem, decompiled_only, tmp_path):
    """C# from the original .frm code, and C# from the code decompiled out of the EXE."""
    conv = _real_project(stem, decompiled_only)
    for name, text in conv.files().items():
        if not name.endswith(".csproj"):
            (tmp_path / name).write_text(text)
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


def test_call_to_module_procedure_by_module_name():
    """`Program.Helper x` from a form (EasySol's C# export stopped on this)."""
    p = open_file(os.path.join(SAMPLES, "pcode", "mdi", "mdi.exe"))
    src = {
        "Program": 'Attribute VB_Name = "Program"\nPublic Sub Helper(ByVal n As Long)\nEnd Sub\n',
        "Frame": 'Private Sub Form_Load()\n  Program.Helper 5\n  Program.Nothing_Here 1\nEnd Sub\n',
    }
    conv = ProjectConverter(p, src)
    out = conv.code("Frame")
    assert "Program.Helper(5);" in out
    files = conv.files()  # the whole export finishes
    assert "Frame.cs" in files


def test_one_bad_procedure_does_not_stop_the_export(monkeypatch):
    from vbdec.convert import csharp

    p = open_file(os.path.join(SAMPLES, "pcode", "mdi", "mdi.exe"))
    conv = ProjectConverter(p, {"Program": "Public Sub A()\n  x = 1\nEnd Sub\nPublic Sub B()\nEnd Sub\n"})
    real = csharp.ModuleConverter._emit_lines

    def boom(self, lines):
        if lines:
            raise RuntimeError("broken")
        return real(self, lines)

    monkeypatch.setattr(csharp.ModuleConverter, "_emit_lines", boom)
    out = conv.code("Program")
    assert "could not translate this procedure (RuntimeError: broken)" in out
    assert "// x = 1" in out and "void B()" in out
