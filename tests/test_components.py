"""UserControls, property pages, OCX projects and ActiveX classes.

The programs and their sources are test fixtures of the ``visualbasic`` Rust
crate (Apache License 2.0, see ``samples/pcode/NOTICE``). They are only parsed,
never run.
"""
import os

import pytest

from vbdec.export import export_project, project_type
from vbdec.vb6.components import event_declarations, event_names
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import open_file
from vbdec.vb6.source import SourceBuilder, object_sources

PCODE = os.path.join(os.path.dirname(__file__), "samples", "pcode")


def project(name, ext="exe"):
    return open_file(os.path.join(PCODE, name, f"{name}.{ext}"))


@pytest.fixture(scope="module")
def ocx():
    return project("ocx", "ocx")


@pytest.fixture(scope="module")
def ocx_code(ocx):
    return object_sources(SourceBuilder(ocx, collect_procedures(ocx)))


def lines(text):
    return [ln.strip() for ln in text.splitlines()]


def test_designer_kinds(ocx):
    kinds = {o.name: o.kind for o in ocx.objects}
    assert kinds == {"Knob": "UserControl", "Panel": "UserControl",
                     "KnobPage": "PropertyPage"}
    forms = {o.name: o.kind for o in project("forms").objects}
    assert forms["Gauge"] == "UserControl" and forms["Board"] == "Form"


def test_event_names_from_typelib(ocx):
    assert event_names(ocx, "Knob") == ["Turned", "Reset"]
    assert "Public Event Turned(ByVal Position As Long, ByVal Delta As Double)" in event_declarations(ocx, "Knob")


def test_usercontrol_code(ocx_code):
    knob = lines(ocx_code["Knob"])
    for want in ["Private Sub UserControl_Click()", "Private Sub UserControl_Resize()",
                 "Readout.Width = UserControl.ScaleWidth", "UserControl.Refresh",
                 "RaiseEvent Reset", 'PropertyChanged "Position"',
                 "Public Property Let Position(ByVal p As Long)", "RaiseEvent Turned(p, p - var_88)"]:
        assert want in knob, want


def test_hosted_usercontrol_events(ocx_code):
    panel = lines(ocx_code["Panel"])
    for want in ["Private Sub Knob1_Turned(ByVal Position As Long, ByVal Delta As Double)",
                 "Private Sub Knob2_Turned(Index As Integer, ByVal Position As Long, ByVal Delta As Double)", "Private Sub Knob1_Reset()",
                 "Private Sub Knob1_GotFocus()", "Knob2(Index).Zero",
                 "Turns = m_3C + Knob2.Count",
                 'RaiseEvent Summary("turned " & Position & " by " & Delta)']:
        assert want in panel, want


def test_property_page_code(ocx_code):
    page = lines(ocx_code["KnobPage"])
    for want in ["Changed = True", "Changed = False", "For Each var_88 In SelectedControls",
                 "PositionText.Text = CStr(SelectedControls(0).Position)",
                 "Private Sub PropertyPage_ApplyChanges()"]:
        assert want in page, want


def test_line_method():
    p = project("forms")
    gauge = object_sources(SourceBuilder(p, collect_procedures(p)))["Gauge"]
    assert "UserControl.Line (0, 0)-(ScaleWidth * m_3C / 100, ScaleHeight), &HFF0000, BF" in lines(gauge)


def test_ocx_export(ocx, tmp_path):
    assert project_type(ocx) == "Control"
    files = {os.path.basename(f) for f in export_project(ocx, str(tmp_path))}
    assert {"Knob.ctl", "Panel.ctl", "KnobPage.pag"} <= files
    vbp = next(f for f in files if f.endswith(".vbp"))
    text = (tmp_path / vbp).read_text()
    assert "Type=Control" in text and "UserControl=Knob.ctl" in text
    assert "PropertyPage=KnobPage.pag" in text
    assert (tmp_path / "Knob.ctl").read_text().startswith("VERSION 5.00\nBegin VB.UserControl Knob")


def test_class_attributes(tmp_path):
    p = project("server")
    assert project_type(p) == "OleExe"
    export_project(p, str(tmp_path))
    multi = (tmp_path / "Multi.cls").read_text()
    assert "Attribute VB_Exposed = True" in multi and "Attribute VB_Creatable = True" in multi
    assert "Attribute VB_GlobalNameSpace = True" in (tmp_path / "GlobalMulti.cls").read_text()
    assert "Attribute VB_Exposed = False" in (tmp_path / "Hidden.cls").read_text()


def test_tag_and_user_scale(tmp_path):
    p = project("props")
    export_project(p, str(tmp_path))
    frm = (tmp_path / "Props.frm").read_text()
    assert 'Tag             =   "Tag47"' in frm
    for want in ["ScaleLeft       =   -10", "ScaleTop        =   20",
                 "ScaleWidth      =   30", "ScaleHeight     =   40"]:
        assert want in frm, want


def test_standard_exe_records():
    """No type library in a Standard EXE: names and types come from the object's records."""
    p = project("events")
    src = object_sources(SourceBuilder(p, collect_procedures(p)))
    source = lines(src["Source"])
    assert "Public Event Ticked(ByVal n As Long, ByVal ratio As Double, Cancel As Boolean)" in source
    assert "Public Event Named(ByVal s As String, ByVal v As Variant, ByVal o As Object)" in source
    assert "Public Function Run(ByVal steps As Long) As Long" in source
    assert "RaiseEvent Ticked(var_8C, var_8C / steps, var_8E)" in source
    listener = lines(src["Listener"])
    for want in ["Private WithEvents m_Source As Source", "Set m_Source = New Source",
                 "Listen = m_Source.Run(steps)", "Set m_Source = Nothing",
                 "Private Sub m_Source_Ticked(ByVal n As Long, ByVal ratio As Double, Cancel As Boolean)",
                 "Public Property Get Log() As String"]:
        assert want in listener, want
    ring = lines(src["Ring"])
    for want in ["Implements Measure", "Public Property Let Radius(ByVal r As Single)",
                 "Private Property Get Measure_Valid() As Boolean",
                 "Private Sub Measure_Resize(ByVal factor As Single)"]:
        assert want in ring, want
    forms = project("forms")
    fsrc = object_sources(SourceBuilder(forms, collect_procedures(forms)))
    board = lines(fsrc["Board"])
    for want in ["Public Sub Reset(ByVal start As Long)", "Gauge1.Value = start",
                 "Private Sub Gauge1_Changed(ByVal NewValue As Long)"]:
        assert want in board, want
    assert "RaiseEvent Changed(v)" in lines(fsrc["Gauge"])


def test_native_records():
    """The same records name native-code procedures, events, WithEvents and Implements."""
    p = project("events-native")
    src = object_sources(SourceBuilder(p, collect_procedures(p)))
    listener = lines(src["Listener"])
    for want in ["Private WithEvents m_Source As Source", "Public Function Listen(ByVal steps As Long) As Long",
                 "Set Me.m_Source = New Source", "Set Me.m_Source = Nothing", "Public Property Get Log() As String",
                 "Private Sub m_Source_Ticked(ByVal n As Long, ByVal ratio As Double, Cancel As Boolean)",
                 "If ratio > 0.5 Then"]:
        assert want in listener, want
    ring = lines(src["Ring"])
    for want in ["Implements Measure", "Public Property Let Radius(ByVal r As Single)",
                 "Public Property Get Radius() As Single", "Private Function Measure_Area() As Single",
                 "Private Property Get Measure_Valid() As Boolean"]:
        assert want in ring, want
    assert "Public Event Ticked(ByVal n As Long, ByVal ratio As Double, Cancel As Boolean)" in lines(src["Source"])


def test_three_new_github_examples():
    """MDI app, ActiveX DLL with a UserDocument, and a native module-only EXE."""
    mdi = project("mdi")
    src = object_sources(SourceBuilder(mdi, collect_procedures(mdi)))
    frame = lines(src["Frame"])
    for want in ["Me.Arrange 1", "If Me.ActiveForm Is Nothing Then Exit Function",
                 "Public Sub OpenChild(ByVal Title As String)", "Public Property Get Opened() As Long"]:
        assert want in frame, want
    assert "Load var_88" in lines(src["Program"])
    docs = project("docs", "dll")
    dsrc = object_sources(SourceBuilder(docs, collect_procedures(docs)))
    page = lines(dsrc["Page"])
    for want in ["Body.Width = UserDocument.ScaleWidth - 240", "UserDocument.Refresh",
                 "PropertyChanged \"Body\""]:
        assert want in page, want
    ledger = lines(dsrc["Ledger"])
    assert "Public Total As Currency" in ledger
    assert "Total = Total + Amount" in ledger
    native = project("flow-native")
    procs = [p for p in collect_procedures(native) if p.obj.name == "Program"]
    assert len(procs) == 25
