"""Native code decompiled back to Visual Basic, checked against the samples' own source code."""
import os

import pytest

from vbdec.native.constants import key_name, msgbox_style
from vbdec.native.decompile import _else_ifs, _for_loops
from vbdec.native.expr import Const
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file
from vbdec.vb6.source import SourceBuilder, object_sources

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")


@pytest.fixture(scope="module")
def built():
    out = {}
    for stem in ("UUID2", "HexScroll", "PassGen"):
        p = open_file(os.path.join(SAMPLES, f"{stem}.exe"))
        procs = collect_procedures(p)
        out[stem] = (SourceBuilder(p, procs), procs)
    return out


def code(built, stem, name):
    builder, procs = built[stem]
    matches = [pr for pr in procs if pr.qualified_name == name]
    assert matches, name
    return builder.procedure(matches[0])


def lines(text):
    return [ln.strip() for ln in text.splitlines()]


@pytest.mark.parametrize("stem", ["UUID2", "HexScroll", "PassGen"])
def test_every_procedure_decompiles(built, stem):
    builder, procs = built[stem]
    for pr in procs:
        text = builder.procedure(pr)
        assert "could not decompile" not in text, pr.qualified_name
        assert "' call [" not in text, pr.qualified_name  # every call is named
        stripped = text.replace('"?"', "")
        assert "?" not in stripped, (pr.qualified_name, text)


def test_hexscroll_matches_source(built):
    load = lines(code(built, "HexScroll", "FrmHex.Form_Load"))
    assert 'Me.Caption = Me.Caption & " v" & App.Major & "." & App.Minor & "." & App.Revision' in load
    upd = lines(code(built, "HexScroll", "FrmHex.Proc_0_0"))
    assert "Me.BackColor = RGB(p1, p2, p3)" in upd
    assert ('TxtHex.Text = "#" & IIf(Len(Hex(p1)) <= 1, "0" & Hex(p1), Hex(p1)) & IIf(Len(Hex(p2)) <= 1, '
            '"0" & Hex(p2), Hex(p2)) & IIf(Len(Hex(p3)) <= 1, "0" & Hex(p3), Hex(p3))') in upd
    red = lines(code(built, "HexScroll", "FrmHex.TxtRed_Change"))
    assert 'If TxtRed.Text <> "" And IsNumeric(TxtRed.Text) And Not IsNull(TxtRed.Text) Then' in red
    assert "If TxtRed.Text <= 255 And TxtRed.Text >= 0 Then" in red
    key = lines(code(built, "HexScroll", "FrmHex.Form_KeyDown"))
    assert "If KeyCode = vbKeyF5 Then" in key


def test_uuid2_make_uuid(built):
    text = code(built, "UUID2", "frmUUID2.Proc_0_10")
    ls = lines(text)
    assert "For var_28 = 0 To 31" in ls and "Next" in ls
    assert "Select Case Int(Val(Val(Rnd * 6) + 1))" in ls
    assert "var_1C = var_1C & Mid(var_20, Int(Val(Val(Rnd * Len(var_20)) + 1)), 1)" in ls
    assert "If var_28 = 7 Or var_28 = 11 Or var_28 = 15 Or var_28 = 19 Then" in ls
    assert "If chkHyphens.Value = 1 Then" in ls
    assert 'var_1C = ""' in ls


def test_uuid2_error_handling_and_objects(built):
    reg = lines(code(built, "UUID2", "frmUUID2.isRegKey"))
    assert reg[:7] == [
        "Public Function isRegKey(inputKey As String) As Variant", "Dim var_24, var_38", 'Set var_24 = CreateObject("WScript.Shell")',
        "On Error Resume Next", "isRegKey = False", "var_38 = var_24.RegRead(inputKey)", "If Err.Number = 0 Then"]
    assert 'ElseIf var_38 = "" Then' in reg
    assert 'ElseIf InStr(Err.Description, "Unable") <> 0 Then' in reg
    assert "Err.Clear" in reg
    menu = lines(code(built, "UUID2", "frmUUID2.menuSave_Click"))
    # the object is created before the test, not moved into the If
    assert menu.index('Set var_18 = CreateObject("WScript.Shell")') < menu.index("If isRegKey(ourPath) = True Then")
    save = lines(code(built, "UUID2", "frmUUID2.saveToRegistry"))
    assert 'var_28.RegWrite ourPath & "useUppercase", chkUpper.Value, "REG_DWORD"' in save
    copy = lines(code(built, "UUID2", "frmUUID2.cmdCopy_Click"))
    assert copy[1] == "On Error GoTo ErrHandler"
    assert 'MsgBox "Failed to copy to clipboard.", vbExclamation, "Error"' in copy


def test_passgen_loops(built):
    copy = lines(code(built, "PassGen", "frmPassGen.cmdCopy_Click"))
    assert "For var_20 = 0 To lstPasswords.ListCount - 1" in copy
    assert "If lstPasswords.Selected(var_20) Then" in copy
    assert "Clipboard.SetText Clipboard.GetText & lstPasswords.List(var_20) & vbCrLf" in copy
    sel = lines(code(built, "PassGen", "frmPassGen.cmdSelect_Click"))
    assert "For i = 0 To lstPasswords.ListCount - 1" in sel  # a counter that only lives in a register
    assert "lstPasswords.Selected(i) = True" in sel
    load = lines(code(built, "PassGen", "frmPassGen.Form_Load"))
    assert "For var_1C = 1 To maxPassCount" in load
    assert "cmbNumber.AddItem var_1C" in load


def test_passgen_make_pass(built):
    ls = lines(code(built, "PassGen", "frmPassGen.Proc_0_94"))
    assert "Randomize Timer()" in ls
    assert 'If chkSpecialChars.Value = 1 And (Not IsNull(specialString) Or specialString <> "") Then' in ls
    assert 'If p2 = "Rand" Then' in ls  # "If c Then x = 1" stays an If
    assert "For var_34 = 0 To p1 - 1" in ls
    assert "For var_38 = 0 To p2 - 1" in ls
    assert "p2 = Int(Val(minPassLen + Val(Rnd * Val(maxPassLen - Val(minPassLen - 1)))))" in ls
    assert "var_20 = var_20 & var_30" in ls  # the loop-carried string is not folded to ""


def test_passgen_public_variables(built):
    builder, _ = built["PassGen"]
    p = builder.project
    form = next(o for o in p.objects if o.name == "frmPassGen")
    assert [(v.name, v.offset, v.type_name) for v in form.public_vars[:3]] == [
        ("specialString", 0x34, "String"), ("useExclamation", 0x38, "Integer"), ("useQuote", 0x3A, "Integer")]
    src = object_sources(builder)["frmPassGen"]
    assert src.startswith("Public specialString As String\nPublic useExclamation As Integer\n")
    special = lines(code(built, "PassGen", "frmSpecial.Form_Load"))
    assert "chkExclamation.Value = IIf(frmPassGen.useExclamation = 1, 1, 0)" in special
    hot = lines(code(built, "PassGen", "frmPassGen.menuHotkeys_Click"))
    assert hot[1] == ('MsgBox "F5  - Generate (new) password(s)" & vbCrLf & "Del - Clear the password list" '
                      '& vbCrLf & vbCrLf & "Esc - Close (sub)forms or end program", vbInformation, "Hotkeys"')


def test_procedures_with_names_from_link_order(built):
    _, procs = built["PassGen"]
    names = {pr.qualified_name for pr in procs}
    # public procedures come first in the link table, private ones after
    assert {"frmPassGen.addLenNumbers", "frmPassGen.makeSpecialString", "frmPassGen.isBool",
            "frmPassGen.isRegKey", "frmPassGen.saveToRegistry"} <= names
    assert "Tmr" not in code(built, "PassGen", "frmPassGen.isRegKey")
    assert "CreateObject" in code(built, "PassGen", "frmPassGen.isRegKey")


def test_for_loop_rewrite():
    src = ["    n = 0", "    limit = Len(s) - 1", "    Do", "        If limit < n Then Exit Do",
           "        If x Then Exit Do", "        Debug.Print n", "        n = 1 + n", "    Loop"]
    assert _for_loops(src) == ["    limit = Len(s) - 1", "    For n = 0 To limit", "        If x Then Exit For",
                               "        Debug.Print n", "    Next"]
    down = ["i = 10", "Do", "    If i < 1 Then Exit Do", "    Print i", "    i = i - 1", "Loop"]
    assert _for_loops(down) == ["For i = 10 To 1 Step -1", "    Print i", "Next"]
    other = ["i = 0", "Do", "    If i > 3 Then Exit Do", "    i = i + 2", "    i = i * 3", "Loop"]
    assert _for_loops(other) == other  # the last line is not a step


def test_else_if_rewrite():
    src = ["If a Then", "    x = 1", "Else", "    If b Then", "        x = 2", "    Else", "        x = 3",
           "    End If", "End If"]
    assert _else_ifs(src) == ["If a Then", "    x = 1", "ElseIf b Then", "    x = 2", "Else", "    x = 3", "End If"]
    keep = ["If a Then", "Else", "    If b Then", "        x = 2", "    End If", "    y = 1", "End If"]
    assert _else_ifs(keep) == keep


def test_constants():
    assert key_name("KeyCode", 116) == "vbKeyF5"
    assert key_name("KeyCode", 65) == "vbKeyA"
    assert key_name("KeyAscii", 65) is None  # a character, not a key
    assert key_name("KeyAscii", 13) == "vbKeyReturn"
    assert msgbox_style(48) == "vbExclamation"
    assert msgbox_style(4 + 32) == "vbQuestion + vbYesNo"
    assert msgbox_style(0) == "vbOKOnly"
    assert msgbox_style(7) is None
    assert Const("a\r\nb\t").render() == '"a" & vbCrLf & "b" & vbTab'
    assert Const('say "hi"').render() == '"say ""hi"""'
    assert Const("").render() == '""'
