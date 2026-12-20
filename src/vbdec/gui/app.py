"""PySide6 desktop UI.

Left: the project tree (forms, modules, classes, their procedures and the form
designs). Right: tabs for the selected item - Source, Assembly, Form layout,
Form source, C# (VB and its C# translation side by side) and raw Details.
"""
from __future__ import annotations

import gc
import os
import re
import sys
from typing import Any

from PySide6.QtCore import QElapsedTimer, Qt, QTimer
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QFont,
    QIcon,
    QKeySequence,
    QPalette,
    QPen,
    QSyntaxHighlighter,
    QTextCharFormat,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGraphicsScene,
    QGraphicsView,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QTreeWidgetItemIterator,
    QVBoxLayout,
    QWidget,
)

from ..convert.project import ProjectConverter, convert_source_text, export_csharp
from ..disasm import Disassembler, hexdump
from ..vb6.members import MemberTables
from ..export import export_project
from ..pe import PEError
from ..vb6.forms import FormControl
from ..vb6.frm import write_frm
from ..vb6.procedures import Procedure
from ..vb6.project import NotVBError, VBObject, VBProject
from .loader import BackgroundTask, LoadResult, ProjectLoader, make_converter, settle_memory
from ..vb6.source import SourceBuilder, procedure_source
from .csharp_view import CS_KEYWORDS, CSharpPane
from .debugpanel import DebugController
from .patchpanel import PatchController
from .diffpanel import DiffController
from .projectpanel import ProjectController
from .resourcepanel import ResourceController
from .xrefpanel import XrefController

ROLE = Qt.ItemDataRole.UserRole
TWIPS_PER_PIXEL = 15
CONTAINERS = {"VB.Form", "VB.MDIForm", "VB.Frame", "VB.PictureBox", "VB.UserControl"}
KIND_ORDER = ["Form", "UserControl", "PropertyPage", "UserDocument", "Module", "Class"]
KIND_FOLDERS = {
    "Form": "Forms",
    "UserControl": "User Controls",
    "PropertyPage": "Property Pages",
    "UserDocument": "User Documents",
    "Module": "Modules",
    "Class": "Classes",
}

THEMES = {
    "Light": {
        "window": "#f6f7f9", "base": "#ffffff", "text": "#1d2330", "alt": "#eef1f5",
        "accent": "#1f4fd1", "keyword": "#1f4fd1", "comment": "#5b8a3a", "string": "#b4532a",
        "number": "#9a3ab4", "address": "#8a93a3", "label": "#c0392b",
    },
    "Dark": {
        "window": "#1e2127", "base": "#16181d", "text": "#d7dae0", "alt": "#252932",
        "accent": "#6ea8ff", "keyword": "#6ea8ff", "comment": "#7fb36a", "string": "#e5a86b",
        "number": "#c792ea", "address": "#6b7385", "label": "#ff7b72",
    },
}

VB_KEYWORDS = (
    "Public Private Friend Sub Function Property Get Let Set End If Then Else ElseIf For Each "
    "Next To Step Do Loop While Wend Until Select Case Dim ReDim As ByVal ByRef Optional New "
    "Nothing True False And Or Not Xor Mod Call Exit GoTo On Error Resume With Static Const "
    "Integer Long String Boolean Byte Single Double Currency Date Variant Object Attribute "
    "Begin BeginProperty EndProperty VERSION"
).split()


def _fmt(v: Any) -> str:
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:#x}" if v > 9 else str(v)
    if isinstance(v, bytes):
        return v[:48].hex(" ") + (" …" if len(v) > 48 else "")
    return str(v)


def _fmt_char(color: str, bold: bool = False, italic: bool = False) -> QTextCharFormat:
    f = QTextCharFormat()
    f.setForeground(QColor(color))
    if bold:
        f.setFontWeight(QFont.Weight.Bold)
    f.setFontItalic(italic)
    return f


class _Highlighter(QSyntaxHighlighter):
    def __init__(self, doc, theme: dict[str, str]):
        super().__init__(doc)
        self.rules: list = []
        self.set_theme(theme)

    def make_rules(self, t: dict[str, str]) -> list:
        raise NotImplementedError

    def set_theme(self, t: dict[str, str]) -> None:
        self.rules = self.make_rules(t)
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        for rx, fmt in self.rules:
            for m in rx.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), fmt)


class VBHighlighter(_Highlighter):
    def make_rules(self, t):
        return [
            (re.compile(r"\b(" + "|".join(VB_KEYWORDS) + r")\b"), _fmt_char(t["keyword"])),
            (re.compile(r"\b\d+(\.\d+)?\b|&H[0-9A-Fa-f]+"), _fmt_char(t["number"])),
            (re.compile(r'"[^"]*"'), _fmt_char(t["string"])),
            (re.compile(r"'.*$"), _fmt_char(t["comment"], italic=True)),
        ]


class CSharpHighlighter(_Highlighter):
    def make_rules(self, t):
        return [
            (re.compile(r"\b(" + "|".join(CS_KEYWORDS) + r")\b"), _fmt_char(t["keyword"])),
            (re.compile(r"\b\d+(\.\d+)?[fdm]?\b|\b0x[0-9A-Fa-f]+\b"), _fmt_char(t["number"])),
            (re.compile(r'"(?:[^"\\]|\\.)*"'), _fmt_char(t["string"])),
            (re.compile(r"//.*$"), _fmt_char(t["comment"], italic=True)),
        ]


class AsmHighlighter(_Highlighter):
    def make_rules(self, t):
        return [
            (re.compile(r"(?<=^.. )[0-9A-F]{8}"), _fmt_char(t["address"])),
            (re.compile(r"^\s*loc_[0-9A-F]+:"), _fmt_char(t["label"], bold=True)),
            (re.compile(r"^● "), _fmt_char("#d22", bold=True)),
            (re.compile(r"^=>.*$"), _fmt_char(t["label"], bold=True)),
            (re.compile(r"(?<=\s)(call|jmp|j[a-z]+|ret[n]?)\b"), _fmt_char(t["keyword"], bold=True)),
            (re.compile(r"\b0x[0-9a-f]+\b"), _fmt_char(t["number"])),
            (re.compile(r";.*$"), _fmt_char(t["comment"], italic=True)),
        ]


def _code_view(font: QFont) -> QPlainTextEdit:
    v = QPlainTextEdit(readOnly=True)
    v.setFont(font)
    v.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    return v


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.project: VBProject | None = None
        self.procs: list[Procedure] = []
        self.disasm: Disassembler | None = None
        self.theme_name = "Light"
        self.current_ip: int | None = None
        self._current_proc: Procedure | None = None
        self._asm_lines: dict = {}
        self.calls = None  # ObjectCallResolver for native code
        self.sources: SourceBuilder | None = None  # decompiled VB per procedure
        self.typelib_path: str | None = None
        self._notes: dict = {}
        self.setWindowTitle("vbdec")
        self.resize(1280, 800)

        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(10)

        # ---- left: project tree ------------------------------------------------
        self.filter = QLineEdit(placeholderText="Filter procedures and controls…")
        # filter after a short pause in typing: large programs have 100,000 tree rows
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(250)
        self._filter_timer.timeout.connect(lambda: self._apply_filter(self.filter.text()))
        self.filter.textChanged.connect(lambda _t: self._filter_timer.start())
        self._filter_rows: list | None = None  # (item, label, object item) of every procedure/control
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Project", "Address"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.currentItemChanged.connect(self._on_select)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(self.filter)
        ll.addWidget(self.tree)

        # ---- right: title + tabs -----------------------------------------------
        self.title = QLabel("Open a VB5/VB6 EXE, DLL or OCX (Ctrl+O)")
        tf = self.title.font()
        tf.setPointSize(tf.pointSize() + 3)
        tf.setBold(True)
        self.title.setFont(tf)
        self.title.setContentsMargins(8, 6, 8, 6)

        self.source = _code_view(mono)
        self.asm = _code_view(mono)
        self.frm_view = _code_view(mono)
        self.summary = _code_view(mono)
        self.scene = QGraphicsScene()
        self.layout_view = QGraphicsView(self.scene)
        self.fields = QTableWidget(0, 2)
        self.fields.setHorizontalHeaderLabels(["Field", "Value"])
        self.fields.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.fields.verticalHeader().hide()
        self.fields.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        self.vb_hl = [VBHighlighter(v.document(), THEMES["Light"]) for v in (self.source, self.frm_view)]
        self.asm_hl = AsmHighlighter(self.asm.document(), THEMES["Light"])
        self.cs_pane = CSharpPane(mono, (lambda d: VBHighlighter(d, THEMES["Light"]),
                                         lambda d: CSharpHighlighter(d, THEMES["Light"])))
        self.cs_conv: ProjectConverter | None = None
        self.lazy = False  # large program: code is decompiled when shown

        self.tabs = QTabWidget()
        self.tabs.addTab(self.source, "Source")
        self.tabs.addTab(self.asm, "Assembly")
        self.tabs.addTab(self.layout_view, "Form layout")
        self.tabs.addTab(self.frm_view, "Form source")
        self.tabs.addTab(self.cs_pane, "C#")
        self.tabs.addTab(self.fields, "Details")
        self.tabs.addTab(self.summary, "Summary")
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.title)
        rl.addWidget(self.tabs)

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([380, 900])
        self.setCentralWidget(split)

        # ---- menus ---------------------------------------------------------------
        open_act = QAction("&Open…", self, shortcut=QKeySequence.StandardKey.Open)
        open_act.triggered.connect(self._open_dialog)
        export_act = QAction("&Export project…", self, shortcut=QKeySequence("Ctrl+E"))
        export_act.triggered.connect(self._export_dialog)
        quit_act = QAction("E&xit", self, shortcut=QKeySequence.StandardKey.Quit)
        quit_act.triggered.connect(self.close)
        fm = self.menuBar().addMenu("&File")
        fm.addAction(open_act)
        fm.addAction(export_act)
        cs_export = QAction("Export as &C# project…", self)
        cs_export.triggered.connect(self._export_cs_dialog)
        fm.addAction(cs_export)
        cs_file = QAction("Convert VB source file to C#…", self)
        cs_file.triggered.connect(self._convert_file_dialog)
        fm.addAction(cs_file)
        tlb = QAction("Load VB6 &type library (VB6.OLB)…", self)
        tlb.setToolTip("Name every member of VB's controls using the VB6.OLB from your own VB6 installation")
        tlb.triggered.connect(self._typelib_dialog)
        fm.addAction(tlb)
        fm.addSeparator()
        fm.addAction(quit_act)
        vm = self.menuBar().addMenu("&View")
        group = QActionGroup(self)
        for name in THEMES:
            act = QAction(name, self, checkable=True, checked=name == self.theme_name)
            act.triggered.connect(lambda _=False, n=name: self.set_theme(n))
            group.addAction(act)
            vm.addAction(act)
        self.statusBar().showMessage("Ready")
        self._build_load_status()
        self.debug = DebugController(self)
        self.patch = PatchController(self)
        self.xrefs = XrefController(self)
        self.project_ctl = ProjectController(self)
        self.resources = ResourceController(self)
        self.compare = DiffController(self)
        self.set_theme(self.theme_name)

    # ---- theme -------------------------------------------------------------------
    def set_theme(self, name: str) -> None:
        self.theme_name = name
        t = THEMES[name]
        pal = QPalette()
        pal.setColor(QPalette.ColorRole.Window, QColor(t["window"]))
        pal.setColor(QPalette.ColorRole.Base, QColor(t["base"]))
        pal.setColor(QPalette.ColorRole.AlternateBase, QColor(t["alt"]))
        for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
            pal.setColor(role, QColor(t["text"]))
        pal.setColor(QPalette.ColorRole.Button, QColor(t["alt"]))
        pal.setColor(QPalette.ColorRole.Highlight, QColor(t["accent"]))
        pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
        app = QApplication.instance()
        if app:
            app.setPalette(pal)
        self.title.setStyleSheet(f"color: {t['accent']}; letter-spacing: 1px;")
        self.layout_view.setBackgroundBrush(QBrush(QColor(t["base"])))
        for hl in self.vb_hl:
            hl.set_theme(t)
        self.asm_hl.set_theme(t)
        self.cs_pane.set_theme(t)

    # ---- loading -----------------------------------------------------------------
    def _open_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open VB binary or vbdec project", "",
            "VB binaries and projects (*.exe *.dll *.ocx *.vbdproj);;vbdec projects (*.vbdproj);;All files (*)"
        )
        if path:
            self.load(path)

    def _export_sources(self, say) -> dict[str, str] | None:
        """VB code per object for an export, made on the worker thread with a decompiler of
        its own (the window keeps using its one meanwhile)."""
        from ..vb6.members import MemberTables
        from ..vb6.objcalls import ObjectCallResolver
        from ..vb6.source import SourceBuilder, object_sources

        p, procs = self.project, self.procs
        say("Preparing the decompiler")
        try:
            resolver = ObjectCallResolver(p, procs, self.calls.tables if self.calls else MemberTables.builtin())
        except Exception:  # names of object calls are a help only
            resolver = None
        sb = SourceBuilder(p, procs, resolver=resolver)
        sb.workspace = self.project_ctl.ws
        for i, pr in enumerate(procs):
            say("Decompiling", i, len(procs), pr.qualified_name)
            try:
                sb.raw_procedure(pr)
            except Exception:  # shown as a comment in the exported file
                pass
        say("Writing files")
        return object_sources(sb)

    def _export_dialog(self) -> None:
        if not self.project:
            return
        folder = QFileDialog.getExistingDirectory(self, "Export project to folder")
        if not folder:
            return
        project = self.project

        def job(say):
            return export_project(project, folder, self._export_sources(say))

        self.run_task("Exporting…", job,
                      lambda files: self.statusBar().showMessage(f"Exported {len(files)} files to {folder}"))

    def _export_cs_dialog(self) -> None:
        if not self.project:
            return
        folder = QFileDialog.getExistingDirectory(self, "Export C# project to folder")
        if not folder:
            return
        project, procs = self.project, self.procs

        def job(say):
            sources = self._export_sources(say)
            say("Translating to C#")
            return export_csharp(project, procs, folder, sources)

        self.run_task("Exporting C#…", job, lambda files: self.statusBar().showMessage(
            f"Wrote a C# WinForms project ({len(files)} files) to {folder}"))

    def _convert_file_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Convert VB source to C#", "", "VB source (*.frm *.bas *.cls *.ctl);;All files (*)")
        if path:
            self.convert_file(path)

    def convert_file(self, path: str) -> None:
        """Translate a VB6 source file (not a binary) and show it side by side."""
        try:
            with open(path, encoding="latin-1") as fh:
                text = fh.read()
        except OSError as exc:
            QMessageBox.critical(self, "Cannot open file", str(exc))
            return
        cs, name = convert_source_text(text, path)
        self.title.setText(f"CONVERTED SOURCE   {name}")
        self.cs_pane.show_code(text.replace("\r\n", "\n"), cs, f"Visual Basic  ({path.rsplit('/', 1)[-1]})", "C#")
        self.tabs.setCurrentWidget(self.cs_pane)

    def _show_cs_for_proc(self, pr: Procedure) -> None:
        if self.cs_conv is None:
            return
        vb = procedure_source(pr, self.sources)
        try:
            ws = self.project_ctl.ws
            cs = self.cs_conv.module(pr.obj.name).procedure_source(ws.proc_name(pr) if ws else pr.name)
        except Exception as exc:  # the translation must never break browsing
            cs = f"// could not translate: {exc}\n"
        self.cs_pane.show_code(vb, cs, f"Visual Basic  ({pr.qualified_name})", "C#")

    def _show_cs_for_object(self, obj: VBObject) -> None:
        if self.cs_conv is None:
            return
        vb_parts = []
        if obj.form is not None:
            vb_parts.append(write_frm(obj.name, obj.form)[0].replace("\r\n", "\n"))
        if self.sources is not None:
            vb_parts.append(self.sources.object_code(obj))
        else:
            vb_parts += [procedure_source(pr) for pr in self.procs if pr.obj is obj]
        try:
            cs = self.cs_conv.code(obj.name)
            designer = self.cs_conv.designer(obj.name)
            if designer:
                cs = f"// ===== {obj.name}.Designer.cs =====\n{designer}\n// ===== {obj.name}.cs =====\n{cs}"
        except Exception as exc:
            cs = f"// could not translate: {exc}\n"
        self.cs_pane.show_code("\n".join(vb_parts), cs, f"Visual Basic  ({obj.name})", "C#  (WinForms)")

    def load(self, path: str) -> None:
        from ..workspace import EXTENSION, Workspace, WorkspaceError

        if self.project is not None and not self.project_ctl.maybe_save():
            return
        ws = None
        if path.lower().endswith(EXTENSION):
            try:
                ws = Workspace.load(path)
            except WorkspaceError as exc:
                QMessageBox.critical(self, "Cannot open project", str(exc))
                return
            path = ws.exe
            if not os.path.exists(path):
                QMessageBox.critical(self, "Cannot open project", f"The program {path} is not there any more.")
                return
            if not ws.matches(path):
                QMessageBox.warning(self, "Different program",
                                    f"{path} has changed since this project was saved. Renames and "
                                    "patches may not fit.")
            if ws.typelib and os.path.exists(ws.typelib):
                self.typelib_path = ws.typelib
        self._start_load(path, ws)

    def _start_load(self, path: str, ws) -> None:
        self.task.cancel()  # a search still running belongs to the old program
        gc.unfreeze()  # the old program may be collected again (see settle_memory)
        if self.loader.busy:
            # a new choice replaces the load that is still running
            self.loader.cancel()
            self._queued_load = (path, ws)
            return
        self._pending = (path, ws)
        self._load_clock.start()
        self._load_label.setText(f"Opening {os.path.basename(path)}…")
        self._load_bar.setRange(0, 0)
        self._load_time.setText("0.0 s")
        for w in self._load_widgets:
            w.show()
        self._load_cancel.setEnabled(True)
        self._load_tick.start()
        self.statusBar().clearMessage()
        self.loader.start(path, self.typelib_path)

    # ---- loading status -------------------------------------------------------------
    def _build_load_status(self) -> None:
        sb = self.statusBar()
        self._load_label = QLabel()
        self._load_counts = QLabel()
        self._load_bar = QProgressBar()
        self._load_bar.setFixedWidth(220)
        self._load_bar.setTextVisible(True)
        self._load_time = QLabel()
        self._load_time.setMinimumWidth(60)
        self._load_cancel = QPushButton("Cancel")
        self._load_cancel.setFlat(True)
        self._load_cancel.clicked.connect(self._cancel_load)
        self._load_widgets = [self._load_label, self._load_counts, self._load_bar, self._load_time,
                              self._load_cancel]
        sb.addWidget(self._load_label, 1)
        for w in self._load_widgets[1:]:
            sb.addPermanentWidget(w)
        for w in self._load_widgets:
            w.hide()
        self._load_clock = QElapsedTimer()
        self._load_tick = QTimer(self)
        self._load_tick.setInterval(100)
        self._load_tick.timeout.connect(self._tick_load)
        self._pending = None
        self._queued_load = None
        self._closing = False
        self.loader = ProjectLoader(self)
        self.loader.progress.connect(self._on_load_progress)
        self.loader.finished.connect(self._on_loaded)
        self.task = BackgroundTask(self)  # long jobs after loading: search index, searches …
        self.task.progress.connect(self._on_load_progress)
        self.task.finished.connect(self._on_task_finished)
        self._task_done = None

    def run_task(self, title: str, fn, done) -> bool:
        """Run ``fn(say)`` on a worker thread with progress, time and Cancel in the status
        bar; ``done(result)`` runs here when it finishes.  False when something else runs."""
        if self.loader.busy or self.task.busy:
            self.statusBar().showMessage("Still busy: wait for the current job, or press Cancel", 6000)
            return False
        self._task_done = done
        self._load_clock.start()
        self._load_label.setText(title)
        self._load_counts.setText("")
        self._load_bar.setRange(0, 0)
        self._load_time.setText("0.0 s")
        for w in self._load_widgets:
            w.show()
        self._load_cancel.setEnabled(True)
        self._load_tick.start()
        self.statusBar().clearMessage()
        self.task.start(fn)
        return True

    def _on_task_finished(self, out) -> None:
        done, self._task_done = self._task_done, None
        if not self.loader.busy:
            self._end_load_status()
        if self._closing:
            return
        if out is None:
            self.statusBar().showMessage("Stopped", 6000)
            return
        ok, value = out
        settle_memory()
        if not ok:
            QMessageBox.warning(self, "vbdec", f"{type(value).__name__}: {value}")
            return
        if done is not None:
            done(value)

    def _tick_load(self) -> None:
        self._load_time.setText(f"{self._load_clock.elapsed() / 1000:.1f} s")

    def _cancel_load(self) -> None:
        if self.task.busy and not self.loader.busy:
            self._load_cancel.setEnabled(False)
            self._load_label.setText("Stopping…")
            self.task.cancel()
            return
        self._queued_load = None
        self._load_cancel.setEnabled(False)
        self._load_label.setText("Stopping…")
        self.loader.cancel()

    def _on_load_progress(self, pr) -> None:
        text = pr.stage
        if pr.total:
            text += f"  {pr.done + 1} of {pr.total}"
        if pr.detail:
            text += f"  ·  {pr.detail}"
        self._load_label.setText(text)
        c = pr.counts
        parts = []
        if "forms" in c:
            parts.append(f"{c['forms']} forms")
        if "objects" in c:
            parts.append(f"{c['objects']} objects")
        if "procedures" in c:
            parts.append(f"{c['procedures']} procedures")
        self._load_counts.setText("  ·  ".join(parts))
        if pr.total:
            self._load_bar.setRange(0, pr.total)
            self._load_bar.setValue(pr.done)
            self._load_bar.setFormat(f"{pr.stage}  %p%")
        else:
            self._load_bar.setRange(0, 0)  # busy

    def _end_load_status(self) -> None:
        self._load_tick.stop()
        for w in self._load_widgets:
            w.hide()

    def _on_loaded(self, res: LoadResult | None) -> None:
        pending, self._pending = self._pending, None
        if self._queued_load is not None:
            path, ws = self._queued_load
            self._queued_load = None
            self._end_load_status()
            self._start_load(path, ws)
            return
        self._end_load_status()
        if self._closing:
            return
        if res is None:
            self.statusBar().showMessage("Opening was cancelled", 8000)
            return
        path, ws = pending if pending else (res.path, None)
        exc = res.error
        if isinstance(exc, NotVBError):
            self._not_vb(path, exc)
            return
        if exc is not None:
            if isinstance(exc, (OSError, PEError)):
                QMessageBox.critical(self, "Cannot open file", str(exc))
            else:
                QMessageBox.critical(self, "Cannot open file", f"{type(exc).__name__}: {exc}")
            return
        self._apply_load(res, path, ws)

    def _apply_load(self, res: LoadResult, path: str, ws) -> None:
        self.project = p = res.project
        self.procs = res.procs
        self.disasm = res.disasm
        self.setWindowTitle(f"vbdec - {p.name or path}")
        self.protection = res.protection
        self.summary.setPlainText(res.summary + res.protection_text)
        self._asm_lines.clear()
        self._notes.clear()
        self.calls = res.calls
        self.sources = res.sources
        self.cs_conv = res.cs_conv
        self.lazy = res.lazy
        self.preloaded_strings = res.strings if p.is_native else None
        self.current_ip = None
        self.debug.project_loaded()
        self.patch.project_loaded()
        self.xrefs.project_loaded()
        self.resources.project_loaded()
        self.compare.project_loaded()
        self._populate_tree()
        self.project_ctl.loaded(path, ws)
        if self.sources is not None:
            self.sources.workspace = self.project_ctl.ws
        cw = self.project_ctl.ws
        if cw is not None and (cw.proc_names or cw.names or cw.proc_comments):
            self.rebuild_csharp()  # the translation should use the project's renames
        forms = sum(1 for o in p.objects if o.form is not None)
        msg = (f"{p.vb_version} · {p.code_type} · {forms} forms · {len(p.objects)} objects · "
               f"{len(self.procs)} procedures · opened in {res.seconds:.1f} s"
               + (f" · {len(p.warnings)} warnings" if p.warnings else ""))
        if res.warnings:
            msg += " · " + "; ".join(res.warnings)
        settle_memory()
        self.statusBar().showMessage(msg)

    def _populate_tree(self) -> None:
        p = self.project
        assert p is not None
        self.tree.clear()
        self._filter_rows = None
        root = QTreeWidgetItem([f"{p.name}  ({p.code_type})", f"{p.header_va:#010x}"])
        root.setData(0, ROLE, ("project", p))
        self.tree.addTopLevelItem(root)
        by_obj: dict[int, list[Procedure]] = {}
        for pr in self.procs:
            by_obj.setdefault(pr.obj.index, []).append(pr)

        for kind in KIND_ORDER:
            objs = [o for o in p.objects if o.kind == kind]
            if not objs:
                continue
            folder = QTreeWidgetItem([f"{KIND_FOLDERS[kind]} ({len(objs)})", ""])
            root.addChild(folder)
            folder.setExpanded(True)
            for o in objs:
                oi = QTreeWidgetItem([o.name, f"{o.descriptor.address:#010x}"])
                oi.setData(0, ROLE, ("object", o))
                folder.addChild(oi)
                if o.form:
                    design = QTreeWidgetItem(["Form design", ""])
                    design.setData(0, ROLE, ("object", o))
                    oi.addChild(design)
                    design.addChild(self._form_item(o, o.form.root))
                for pr in by_obj.get(o.index, []):
                    pi = QTreeWidgetItem([pr.name, f"{pr.address:#010x}"])
                    pi.setData(0, ROLE, ("proc", pr))
                    oi.addChild(pi)
        if p.declares:
            dec = QTreeWidgetItem([f"Declares ({len(p.declares)})", ""])
            root.addChild(dec)
            for d in p.declares:
                dec.addChild(QTreeWidgetItem([f'{d.function}  Lib "{d.library}"', ""]))
        root.setExpanded(True)
        self.tree.setCurrentItem(root)

    def _form_item(self, obj: VBObject, ctl: FormControl) -> QTreeWidgetItem:
        label = f"{ctl.name}({ctl.array_index})" if ctl.array_index is not None else ctl.name
        item = QTreeWidgetItem([f"{label} : {ctl.type_name}", f"{ctl.offset:#010x}"])
        item.setData(0, ROLE, ("formctl", (obj, ctl)))
        for c in ctl.children:
            item.addChild(self._form_item(obj, c))
        return item

    def _apply_filter(self, text: str) -> None:
        text = text.strip().lower()
        if self._filter_rows is None:
            rows = []
            it = QTreeWidgetItemIterator(self.tree)
            owner = None
            while it.value():
                item = it.value()
                data = item.data(0, ROLE)
                kind = data[0] if data else None
                if kind == "object" and item.text(0) != "Form design":
                    owner = item
                elif kind in ("proc", "formctl"):
                    rows.append((item, item.text(0).lower(), owner))
                it += 1
            self._filter_rows = rows
            self._filter_hidden: dict[int, bool] = {}
        self.tree.setUpdatesEnabled(False)
        try:
            shown_owner: dict[int, tuple] = {}
            for item, label, owner in self._filter_rows:
                hide = bool(text) and text not in label
                if self._filter_hidden.get(id(item), False) != hide:
                    item.setHidden(hide)
                    self._filter_hidden[id(item)] = hide
                if owner is not None:
                    prev = shown_owner.get(id(owner))
                    shown_owner[id(owner)] = (owner, (prev[1] if prev else False) or not hide)
            if text:  # a matching control inside a frame keeps its containers visible
                for item, label, owner in self._filter_rows:
                    if text in label:
                        parent = item.parent()
                        while parent is not None and parent is not owner and parent.isHidden():
                            parent.setHidden(False)
                            self._filter_hidden[id(parent)] = False
                            parent = parent.parent()
            for owner, any_shown in shown_owner.values():  # objects without a match go too
                hide = bool(text) and not any_shown and text not in owner.text(0).lower()
                if self._filter_hidden.get(id(owner), False) != hide:
                    owner.setHidden(hide)
                    self._filter_hidden[id(owner)] = hide
        finally:
            self.tree.setUpdatesEnabled(True)

    # ---- views ---------------------------------------------------------------------
    def _show_proc(self, pr: Procedure) -> None:
        self._current_proc = pr
        ws = self.project_ctl.ws
        name = f"{pr.obj.name}.{ws.proc_name(pr)}" if ws else pr.qualified_name
        self.title.setText(f"RECONSTRUCTED SOURCE   {name}")
        self.source.setPlainText(procedure_source(pr, self.sources))
        self._show_cs_for_proc(pr)
        self.refresh_assembly()

    def _proc_lines(self, pr: Procedure):
        if pr.address not in self._asm_lines:
            if pr.kind == "native" and self.patch.preview is not None:
                self._asm_lines[pr.address] = self.patch.preview.procedure(pr.address)
            elif pr.kind == "native" and self.debug.session:
                self._asm_lines[pr.address] = self.debug.session.lines(pr)
            elif pr.kind == "pcode":
                self._asm_lines[pr.address] = self._pcode_lines(pr)
            else:
                self._asm_lines[pr.address] = hexdump(self.project.image, pr.body_start, pr.body_size)
        return self._asm_lines[pr.address]

    def _pcode_lines(self, pr: Procedure):
        """The P-Code instructions; the raw bytes when they cannot be decoded."""
        from ..pcode.disasm import PCodeDisassembler, PCodeError, pcode_lines

        if getattr(self, "_pdis", None) is None or self._pdis.project is not self.project:
            self._pdis = PCodeDisassembler(self.project, self.procs)
        try:
            return pcode_lines(self.project.image, pr, self._pdis.procedure(pr))
        except PCodeError:
            return hexdump(self.project.image, pr.body_start, pr.body_size)

    def rebuild_csharp(self) -> None:
        self.cs_conv = make_converter(self.project, self.procs, self.sources, self.lazy)

    def _typelib_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Load VB6 type library", "", "Type libraries (*.olb *.tlb *.dll *.ocx);;All files (*)")
        if not path:
            return
        try:
            MemberTables().add_typelib(path)
        except Exception as exc:
            QMessageBox.critical(self, "Cannot read type library", str(exc))
            return
        self.typelib_path = path
        if self.project is not None and self.project.image.path:
            # decompile again with the new names, in the background like any open
            self._start_load(self.project.image.path, self.project_ctl.ws)
            return
        self.statusBar().showMessage(f"Member names from {path}")

    def call_notes(self, pr: Procedure, lines) -> dict:
        """address -> CallInfo for the object calls of a native procedure."""
        if self.calls is None or pr.kind != "native":
            return {}
        key = (pr.address, id(lines))
        if key not in self._notes:
            try:
                self._notes[key] = self.calls.resolve(pr, lines)
            except Exception:
                self._notes[key] = {}
        return self._notes[key]

    def refresh_assembly(self, focus: int | None = None) -> None:
        pr = self._current_proc
        if pr is None:
            return
        try:
            lines = self._proc_lines(pr)
        except PEError as exc:
            self.asm.setPlainText(f"; cannot read code: {exc}")
            return
        bps = self.debug.breakpoints
        out = []
        if pr.kind == "pcode":
            out.append(f"; P-Code: {pr.body_size} bytes at {pr.body_start:08X}, "
                       f"arguments {pr.arg_size} bytes, frame {pr.frame_size} bytes")
        target_line = None
        focus = focus if focus is not None else self.current_ip
        patched = self.patch.patched_addresses()
        notes = self.call_notes(pr, lines)
        ws = self.project_ctl.ws
        for ln in lines:
            if ln.label:
                out.append(f"   loc_{ln.address:08X}:")
            mark = "=>" if ln.address == self.current_ip else ("● " if ln.address in bps else "  ")
            if ln.address == focus:
                target_line = len(out)
            edited = "   ✎ patched" if ln.address in patched else ""
            text = ln.text(note.text if (note := notes.get(ln.address)) and note.shown else '')
            if ws is not None:
                text = ws.apply(text, self.procs, pr)
                if c := ws.comment(ln.address):
                    text = f"{text}   // {c}"
            out.append(f"{mark} {ln.address:08X}  {ln.raw.hex(' ').upper():<24.24}  {text}{edited}")
        bar = self.asm.verticalScrollBar().value()
        self.asm.setPlainText("\n".join(out))
        if target_line is not None:
            block = self.asm.document().findBlockByNumber(target_line)
            cur = self.asm.textCursor()
            cur.setPosition(block.position())
            self.asm.setTextCursor(cur)
            self.asm.centerCursor()
        else:
            self.asm.verticalScrollBar().setValue(bar)

    def current_proc(self) -> Procedure | None:
        return self._current_proc

    def assembly_cursor_address(self) -> int | None:
        if self.tabs.currentWidget() is not self.asm:
            return None
        text = self.asm.textCursor().block().text()
        m = re.match(r"^(?:=>|● |  ) ([0-9A-F]{8}) ", text)
        return int(m.group(1), 16) if m else None

    def show_procedure(self, pr: Procedure, focus: int | None = None) -> None:
        it = QTreeWidgetItemIterator(self.tree)
        while it.value():
            data = it.value().data(0, ROLE)
            if data and data[0] == "proc" and data[1] is pr:
                self.tree.blockSignals(True)
                self.tree.setCurrentItem(it.value())
                self.tree.blockSignals(False)
                break
            it += 1
        self._show_proc(pr)
        self.tabs.setCurrentWidget(self.asm)
        self.refresh_assembly(focus)

    def _show_form(self, obj: VBObject | None, selected: FormControl | None = None) -> None:
        self.scene.clear()
        if not obj or not obj.form:
            self.frm_view.setPlainText("")
            return
        text, _ = write_frm(obj.name, obj.form)
        self.frm_view.setPlainText(text.replace("\r\n", "\n"))
        root = obj.form.root
        w = (root.prop("ClientWidth") or 4800) / TWIPS_PER_PIXEL
        h = (root.prop("ClientHeight") or 3600) / TWIPS_PER_PIXEL
        self.scene.addRect(0, -24, w, 24, QPen(QColor("#2a4d9b")), QBrush(QColor("#3a6ad4")))
        cap = self.scene.addText(str(root.prop("Caption") or root.name))
        cap.setDefaultTextColor(QColor("white"))
        cap.setPos(4, -24)
        self.scene.addRect(0, 0, w, h, QPen(QColor("#555")), QBrush(QColor("#ece9d8")))
        self._draw_children(root, 0, 0, selected)

    def _draw_children(self, parent: FormControl, ox: float, oy: float, selected) -> None:
        for c in parent.children:
            if c.is_menu or c.prop("Width") is None:
                continue
            x = ox + (c.prop("Left") or 0) / TWIPS_PER_PIXEL
            y = oy + (c.prop("Top") or 0) / TWIPS_PER_PIXEL
            cw = c.prop("Width") / TWIPS_PER_PIXEL
            ch = (c.prop("Height") or 0) / TWIPS_PER_PIXEL
            pen = QPen(QColor("#d00" if c is selected else "#335"), 2 if c is selected else 1)
            self.scene.addRect(x, y, cw, ch, pen, QBrush(QColor(255, 255, 255, 170)))
            label = self.scene.addText(str(c.prop("Caption") or c.name))
            label.setDefaultTextColor(QColor("#222"))
            label.setPos(x + 1, y + 1)
            if c.type_name in CONTAINERS:
                self._draw_children(c, x, y, selected)

    def _on_select(self, item: QTreeWidgetItem | None, _prev: Any = None) -> None:
        rows: list[tuple[str, Any]] = []
        data = item.data(0, ROLE) if item else None
        if not data:
            return
        kind, obj = data
        if kind == "project":
            p: VBProject = obj
            self.title.setText(f"PROJECT   {p.name}")
            rows += [("Project name", p.name), ("Description", p.description),
                     ("EXE name", p.exe_name), ("Path", p.path),
                     ("Runtime", p.runtime_dll), ("Code type", p.code_type)]
            rows += [(f"VBHeader.{k}", v) for k, v in p.header.as_dict().items()]
            rows += [(f"ProjectInfo.{k}", v) for k, v in p.project_info.as_dict().items()
                     if k != "path_information"]
            rows += [(f"ObjectTable.{k}", v) for k, v in p.object_table.as_dict().items()]
            self.tabs.setCurrentWidget(self.summary)
        elif kind == "object":
            self.title.setText(f"{obj.kind.upper()}   {obj.name}")
            rows += [("Name", obj.name), ("Kind", obj.kind)]
            rows += [(f"Descriptor.{k}", v) for k, v in obj.descriptor.as_dict().items()]
            if obj.info:
                rows += [(f"ObjectInfo.{k}", v) for k, v in obj.info.as_dict().items()]
            if obj.optional:
                rows += [(f"Optional.{k}", v) for k, v in obj.optional.as_dict().items()]
            self._show_form(obj)
            self._show_cs_for_object(obj)
            if self.tabs.currentWidget() is not self.cs_pane:
                self.tabs.setCurrentWidget(self.layout_view if obj.form else self.fields)
        elif kind == "formctl":
            owner, ctl = obj
            self.title.setText(f"CONTROL   {owner.name}.{ctl.name}")
            rows += [("Name", ctl.name), ("Type", ctl.type_name), ("Block", ctl.offset),
                     ("Index", ctl.array_index)]
            rows += [(p.name, p.value if p.frx is None else f".frx @ {p.frx.offset:#06x}")
                     for p in ctl.properties]
            if ctl.unparsed:
                rows.append(("<undecoded>", ctl.unparsed))
            self._show_form(owner, ctl)
            if self.tabs.currentWidget() not in (self.layout_view, self.frm_view, self.fields):
                self.tabs.setCurrentWidget(self.layout_view)
        elif kind == "proc":
            pr: Procedure = obj
            rows += [(k, v) for k, v in vars(pr).items() if k != "obj"]
            self._show_proc(pr)
            if self.tabs.currentWidget() not in (self.source, self.asm, self.fields, self.cs_pane):
                self.tabs.setCurrentWidget(self.source)
        self.fields.blockSignals(True)
        self.fields.setRowCount(len(rows))
        for r, (k, v) in enumerate(rows):
            self.fields.setItem(r, 0, QTableWidgetItem(k))
            self.fields.setItem(r, 1, QTableWidgetItem(_fmt(v)))
        self.fields.blockSignals(False)
        self.fields.resizeColumnToContents(0)
        self.patch.decorate_details(*(obj if kind == "formctl" else (None, None)))


    def _not_vb(self, path: str, exc: Exception) -> None:
        """A file without a VB header: say whether it is packed, and offer to unpack UPX."""
        from ..packers import detect_file, unpack_upx, unpacked_name, upx_path

        try:
            report = detect_file(path)
        except (OSError, PEError):
            QMessageBox.critical(self, "Cannot open file", str(exc))
            return
        text = f"{exc}\n\n{report.text()}"
        if "UPX" in report.packers and upx_path():
            out = unpacked_name(path)
            ans = QMessageBox.question(
                self, "Packed program",
                f"{text}\n\nUnpack a copy with UPX to {os.path.basename(out)} and open it? "
                "The original file is not changed and the program is not run.")
            if ans == QMessageBox.StandardButton.Yes:
                try:
                    unpack_upx(path, out)
                except RuntimeError as err:
                    QMessageBox.critical(self, "UPX could not unpack it", str(err))
                    return
                self.load(out)
            return
        QMessageBox.warning(self, "Not a VB5/VB6 program" if not report.packed else "Packed program", text)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if self.project is not None and not self.project_ctl.maybe_save():
            event.ignore()
            return
        self._closing = True
        self._queued_load = None
        self.loader.wait()
        self.task.wait()
        super().closeEvent(event)


def run(path: str | None = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyle("Fusion")
    icon = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "vbdec.png")
    if os.path.exists(icon):
        app.setWindowIcon(QIcon(icon))
    win = MainWindow()
    win.show()
    if path:
        win.load(path)
    if os.environ.get("VBDEC_SELFTEST"):
        # build check: start, open the file in the background, show it, quit (exit code 0 when it loaded)
        def check() -> None:
            if win.loader.busy:
                QTimer.singleShot(250, check)
                return
            app.exit(0 if path is None or win.project is not None else 3)

        QTimer.singleShot(1500, check)
    return app.exec()
