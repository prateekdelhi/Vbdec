"""Compare tab: what changed between the open program and another build of it."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QColor, QFont, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..diff import DiffReport, ProcChange, diff_projects
from ..pe import PEError
from ..vb6.project import NotVBError, open_file
from ..xrefs import XrefIndex

if TYPE_CHECKING:
    from .app import MainWindow

ROLE = Qt.ItemDataRole.UserRole


class DiffHighlighter(QSyntaxHighlighter):
    def __init__(self, doc):
        super().__init__(doc)
        self.fmt = {}
        for key, color in (("+", "#1a7f37"), ("-", "#cf222e"), ("@", "#8250df"), ("~", "#9a6700")):
            f = QTextCharFormat()
            f.setForeground(QColor(color))
            self.fmt[key] = f
        self.bold = QTextCharFormat()
        self.bold.setFontWeight(QFont.Weight.Bold)

    def highlightBlock(self, text: str) -> None:  # noqa: N802 (Qt name)
        if text.startswith(("+++", "---")):
            self.setFormat(0, len(text), self.bold)
        elif text[:1] in self.fmt:
            self.setFormat(0, len(text), self.fmt[text[:1]])


class DiffController:
    def __init__(self, win: MainWindow):
        self.win = win
        self.report: DiffReport | None = None
        self.other = None
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Change", "Detail"])
        self.tree.currentItemChanged.connect(self._select)
        self.tree.itemActivated.connect(self._open)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.view = QPlainTextEdit(readOnly=True)
        self.view.setFont(mono)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.hl = DiffHighlighter(self.view.document())
        self.heading = QLabel("File > Compare with another build… shows what changed between two versions "
                              "of a program (or between a program and its patched copy).")
        self.heading.setWordWrap(True)
        split = QSplitter()
        split.addWidget(self.tree)
        split.addWidget(self.view)
        split.setSizes([380, 700])
        self.panel = QWidget()
        lay = QVBoxLayout(self.panel)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.addWidget(self.heading)
        lay.addWidget(split, 1)
        win.tabs.addTab(self.panel, "Compare")

        act = QAction("Compare with another build…", win)
        act.triggered.connect(self.compare_dialog)
        fm = win.menuBar().actions()[0].menu()
        fm.insertAction(fm.actions()[-2] if len(fm.actions()) >= 2 else None, act)

    def project_loaded(self) -> None:
        self.report = None
        self.other = None
        self.tree.clear()
        self.view.clear()

    def compare_dialog(self) -> None:
        w = self.win
        if w.project is None:
            return
        path, _ = QFileDialog.getOpenFileName(w, "Compare with another build", os.path.dirname(w.project.image.path
                                                                                              or ""),
                                              "VB binaries (*.exe *.dll *.ocx);;All files (*)")
        if path:
            self.compare(path)

    def compare(self, path: str) -> DiffReport | None:
        w = self.win
        try:
            other = open_file(path)
        except (OSError, PEError, NotVBError) as exc:
            QMessageBox.critical(w, "Cannot compare", str(exc))
            return None
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            w.statusBar().showMessage("Comparing…")
            self.report = diff_projects(w.project, other, old_procs=w.procs, old_sources=w.sources)
            self.other = other
            w.statusBar().showMessage(self.report.summary())
        finally:
            QApplication.restoreOverrideCursor()
        self._fill()
        return self.report

    def _fill(self) -> None:
        r = self.report
        self.tree.clear()
        self.heading.setText(f"{os.path.basename(r.old_name)}  →  {os.path.basename(r.new_name)}:  {r.summary()}")
        top = QTreeWidgetItem(["Overview", "everything, as text"])
        top.setData(0, ROLE, ("all",))
        self.tree.addTopLevelItem(top)

        def group(title: str, rows: list[tuple[str, str, object]]) -> None:
            if not rows:
                return
            g = QTreeWidgetItem([f"{title} ({len(rows)})", ""])
            self.tree.addTopLevelItem(g)
            for a, b, data in rows:
                it = QTreeWidgetItem([a, b])
                if data is not None:
                    it.setData(0, ROLE, data)
                g.addChild(it)
            g.setExpanded(len(rows) <= 30)

        group("Procedures changed", [(p.name, "+{} -{} lines".format(*p.stats), ("proc", p))
                                     for p in r.changed("changed")])
        group("Procedures added", [(p.name, "", ("proc", p)) for p in r.changed("added")])
        group("Procedures removed", [(p.name, "", ("proc", p)) for p in r.changed("removed")])
        group("Program", [(f, f"{a} → {b}", None) for f, a, b in r.info]
              + [(f"+ {o}", "object added", None) for o in r.objects_added]
              + [(f"- {o}", "object removed", None) for o in r.objects_removed])
        group("Controls", [(label, status, None) for status, label in r.controls])
        group("Properties", [(name, f"{a} → {b}", None) for name, a, b in r.properties])
        group("Strings", [(repr(s), "added", None) for s in r.strings_added]
              + [(repr(s), "removed", None) for s in r.strings_removed])
        group("Declares", [(d, "added", None) for d in r.declares_added]
              + [(d, "removed", None) for d in r.declares_removed])
        group("Resources", [(label, status, None) for status, label in r.resources])
        group("Bytes", [(f"{b.address:08X}", f"{b.where}: {b.old.hex(' ').upper()} → {b.new.hex(' ').upper()}",
                         ("bytes", b)) for b in r.bytes])
        self.tree.resizeColumnToContents(0)
        self.tree.setCurrentItem(top)
        self.win.tabs.setCurrentWidget(self.panel)

    def _select(self, item, _prev=None) -> None:
        data = item.data(0, ROLE) if item is not None else None
        if not data or self.report is None:
            return
        if data[0] == "all":
            self.view.setPlainText(self.report.text())
        elif data[0] == "proc":
            p: ProcChange = data[1]
            if p.status == "changed":
                self.view.setPlainText(p.unified(context=1000))
            else:
                sign = "+" if p.status == "added" else "-"
                text = p.new_text if p.status == "added" else p.old_text
                self.view.setPlainText("\n".join(sign + ln for ln in text.splitlines()))

    def _open(self, item, _col=0) -> None:
        """Double-click: go to the procedure (or patched bytes) in the open program."""
        data = item.data(0, ROLE)
        if not data:
            return
        if data[0] == "proc" and data[1].old is not None:
            self.win.show_procedure(data[1].old)
        elif data[0] == "bytes":
            x = self.win.xrefs
            idx = x.index if x.ready() else (XrefIndex(self.win.project, self.win.procs) if self.win.project else None)
            pr = idx.proc_at(data[1].address) if idx else None
            if pr is not None:
                ln = idx.line_at(pr, data[1].address) if idx.built else None
                self.win.show_procedure(pr, ln.address if ln is not None else data[1].address)
            else:
                self.win.statusBar().showMessage(f"{data[1].address:08X} is not in a procedure's code "
                                                 f"({data[1].where})")
