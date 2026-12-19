"""Search menu and References tab: cross-references and search over the whole program."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..vb6.procedures import Procedure
from ..vb6.source import procedure_source
from ..xrefs import KIND_LABELS, SCOPES, Hit, Ref, XrefIndex, find_bytes, find_text

if TYPE_CHECKING:
    from .app import MainWindow

ROLE = Qt.ItemDataRole.UserRole
MODES = ("Text", "Regular expression", "Byte pattern (hex, ?? = any)", "Text in file bytes (ANSI / UTF-16)")


class SearchDialog(QDialog):
    def __init__(self, parent, query: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Find in program")
        self.query = QLineEdit(query)
        self.mode = QComboBox()
        self.mode.addItems(MODES)
        self.case = QCheckBox("Match case")
        self.scopes = {s: QCheckBox(label) for s, label in (
            ("names", "Names"), ("strings", "Strings"), ("code", "Assembly / P-Code"), ("source", "Decompiled source"))}
        for c in self.scopes.values():
            c.setChecked(True)
        row = QHBoxLayout()
        for c in self.scopes.values():
            row.addWidget(c)
        scope_box = QWidget()
        scope_box.setLayout(row)
        form = QFormLayout()
        form.addRow("Find:", self.query)
        form.addRow("As:", self.mode)
        form.addRow("In:", scope_box)
        form.addRow("", self.case)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(buttons)

    def _mode_changed(self, i: int) -> None:
        text_search = i < 2
        for c in self.scopes.values():
            c.setEnabled(text_search)
        self.case.setEnabled(text_search)


class XrefController:
    def __init__(self, win: MainWindow):
        self.win = win
        self.index: XrefIndex | None = None
        self.view = QTreeWidget()
        self.view.setHeaderLabels(["Kind", "Where", "Line"])
        self.view.setRootIsDecorated(True)
        self.view.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.view.itemActivated.connect(self._open)
        self.heading = QLabel("Select something and press X for its references, or Ctrl+Shift+F to search.")
        self.heading.setWordWrap(True)
        self.panel = QWidget()
        lay = QVBoxLayout(self.panel)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.addWidget(self.heading)
        lay.addWidget(self.view, 1)
        win.tabs.addTab(self.panel, "References")

        m = win.menuBar().addMenu("&Search")
        for text, key, slot in (
            ("Find in program…", "Ctrl+Shift+F", self.search_dialog),
            ("References to selection", "X", self.refs_to_selection),
            ("What this procedure uses", "Ctrl+Shift+X", self.refs_from_current),
            (None, None, None),
            ("All procedures, strings, APIs and members", None, self.show_all_targets),
        ):
            if text is None:
                m.addSeparator()
                continue
            act = QAction(text, win)
            if key:
                act.setShortcut(QKeySequence(key))
                act.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            act.triggered.connect(slot)
            m.addAction(act)

    # ---- index ------------------------------------------------------------------------
    def project_loaded(self) -> None:
        self.index = None
        self.view.clear()

    def ensure_index(self) -> XrefIndex | None:
        w = self.win
        if w.project is None:
            return None
        if self.index is None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                w.statusBar().showMessage("Building cross-references…")
                self.index = XrefIndex(
                    w.project, w.procs,
                    lines_for=w._proc_lines,
                    notes_for=w.call_notes,
                    source_for=lambda pr: procedure_source(pr, w.sources),
                ).build(progress=lambda i, n: QApplication.processEvents() if i % 25 == 0 else None)
                w.statusBar().showMessage(f"{len(self.index.refs)} references in {len(w.procs)} procedures")
            finally:
                QApplication.restoreOverrideCursor()
        return self.index

    # ---- actions ----------------------------------------------------------------------
    def search_dialog(self) -> None:
        if self.ensure_index() is None:
            return
        sel = self._selected_word()
        dlg = SearchDialog(self.win, sel or "")
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.query.text():
            return
        q = dlg.query.text()
        mode = dlg.mode.currentIndex()
        try:
            if mode >= 2:
                img = self.win.project.image
                found = [(va, "") for va in find_bytes(img, q)] if mode == 2 else find_text(img, q)
                hits = [Hit("bytes", enc or q, self.index.proc_at(va), va) for va, enc in found]
            else:
                scopes = [s for s, c in dlg.scopes.items() if c.isChecked()] or list(SCOPES)
                hits = self.index.search(q, scopes, regex=mode == 1, case=dlg.case.isChecked())
        except (ValueError, re.error) as exc:
            self.win.statusBar().showMessage(f"Search: {exc}")
            return
        self.show_hits(f"{len(hits)} results for {q!r}", hits)

    def refs_to_selection(self) -> None:
        idx = self.ensure_index()
        if idx is None:
            return
        w = self.win
        kind, target = None, None
        focus = w.focusWidget()
        if focus is w.tree or (focus not in (w.source, w.asm) and w.tabs.currentWidget() not in (w.source, w.asm)):
            data = w.tree.currentItem().data(0, ROLE) if w.tree.currentItem() else None
            if data and data[0] == "proc":
                kind, target = "proc", data[1].qualified_name
            elif data and data[0] == "formctl":
                kind, target = "member", f"{data[1][1].name}."
            elif data and data[0] == "object":
                kind, target = None, f"{data[1].name}."
        elif w.tabs.currentWidget() is w.asm and (addr := w.assembly_cursor_address()) is not None:
            pr = w.current_proc()
            at = [r for r in idx.refs_from(pr) if r.address == addr] if pr else []
            pick = next((r for r in at if r.kind != "api"), at[0] if at else None)
            if pick is not None:
                kind, target = pick.kind, pick.target
        if target is None:
            target = self._selected_word()
        if not target:
            w.statusBar().showMessage("Select a procedure, control, string, API or member first")
            return
        refs = idx.refs_to(target, kind, exact=True) if kind else []
        if not refs:
            refs = idx.refs_to(target.rstrip("."), kind, exact=True) or idx.refs_to(target, kind, exact=False)
        shown = repr(target) if kind == "string" else target.rstrip(".")
        self.show_refs(f"{len(refs)} references to {shown}", refs)

    def refs_from_current(self) -> None:
        idx = self.ensure_index()
        pr = self.win.current_proc()
        if idx is None or pr is None:
            return
        refs = idx.refs_from(pr)
        callers = idx.callers(pr)
        self.show_refs(f"{pr.qualified_name}: called from {len({r.proc.qualified_name for r in callers})} "
                       f"procedures, uses {len({(r.kind, r.target) for r in refs})} things", refs,
                       callers=callers)

    def show_all_targets(self) -> None:
        idx = self.ensure_index()
        if idx is None:
            return
        self.view.clear()
        groups: dict[str, QTreeWidgetItem] = {}
        for kind, target, n in idx.targets():
            g = groups.get(kind)
            if g is None:
                g = groups[kind] = QTreeWidgetItem([KIND_LABELS[kind], "", ""])
                self.view.addTopLevelItem(g)
            item = QTreeWidgetItem(["", f"{n} references", repr(target) if kind == "string" else target])
            item.setData(0, ROLE, ("target", kind, target))
            g.addChild(item)
        for g in groups.values():
            g.setText(1, f"{g.childCount()} items")
        self.heading.setText("Everything the program refers to. Double-click an item for its references.")
        self.view.resizeColumnToContents(0)
        self.win.tabs.setCurrentWidget(self.panel)

    # ---- results ----------------------------------------------------------------------
    def show_refs(self, title: str, refs: list[Ref], callers: list[Ref] | None = None) -> None:
        self.view.clear()
        if callers is not None:
            top = QTreeWidgetItem(["Called from", f"{len(callers)}", ""])
            self.view.addTopLevelItem(top)
            for r in callers:
                top.addChild(self._ref_item(r, r.proc.qualified_name))
            top.setExpanded(True)
        groups: dict[tuple, QTreeWidgetItem] = {}
        for r in refs:
            key = (r.kind, r.target)
            g = groups.get(key)
            if g is None:
                label = repr(r.target) if r.kind == "string" else r.target
                g = groups[key] = QTreeWidgetItem([KIND_LABELS[r.kind], label, ""])
                g.setData(0, ROLE, ("target", r.kind, r.target))
                self.view.addTopLevelItem(g)
            g.addChild(self._ref_item(r))
        for g in groups.values():
            g.setText(2, f"{g.childCount()} references")
            g.setExpanded(len(groups) <= 3)
        self._finish(title)

    def show_hits(self, title: str, hits: list[Hit]) -> None:
        self.view.clear()
        for h in hits:
            item = QTreeWidgetItem([h.scope, h.where, h.text])
            item.setData(0, ROLE, ("hit", h))
            self.view.addTopLevelItem(item)
        self._finish(title)

    def _ref_item(self, r: Ref, label: str | None = None) -> QTreeWidgetItem:
        item = QTreeWidgetItem(["", label or r.where, r.text.strip()])
        if label:
            item.setText(1, r.where)
        item.setData(0, ROLE, ("ref", r))
        return item

    def _finish(self, title: str) -> None:
        self.heading.setText(title + "   (double-click a row to go there)")
        for c in (0, 1):
            self.view.resizeColumnToContents(c)
        self.win.tabs.setCurrentWidget(self.panel)

    def _open(self, item: QTreeWidgetItem, _col: int = 0) -> None:
        data = item.data(0, ROLE)
        if not data:
            return
        if data[0] == "target":
            refs = self.index.refs_to(data[2], data[1]) if self.index else []
            if item.childCount() == 0:  # from the list of everything: show its references
                shown = repr(data[2]) if data[1] == "string" else data[2]
                self.show_refs(f"{len(refs)} references to {shown}", refs)
            return
        if data[0] == "ref":
            r: Ref = data[1]
            self.go(r.proc, r.address, r.text)
        elif data[0] == "hit":
            h: Hit = data[1]
            if h.proc is None and h.address is not None:
                self.win.statusBar().showMessage(f"{h.address:08X} is not in a procedure's code")
                return
            if h.proc is not None:
                self.go(h.proc, h.address, h.text if h.scope == "source" else "", h.line)

    def go(self, pr: Procedure, address: int | None, text: str = "", line: int | None = None) -> None:
        w = self.win
        if address is not None:
            w.show_procedure(pr, address)
            return
        w.show_procedure(pr)
        w.tabs.setCurrentWidget(w.source)
        doc = w.source.document()
        block = None
        if line is not None:
            block = doc.findBlockByNumber(line - 1)
        elif text:
            found = doc.find(text.strip())
            block = found.block() if not found.isNull() else None
        if block is not None and block.isValid():
            cur = QTextCursor(block)
            cur.select(QTextCursor.SelectionType.LineUnderCursor)
            w.source.setTextCursor(cur)
            w.source.centerCursor()

    # ---- helpers ----------------------------------------------------------------------
    def _selected_word(self) -> str:
        w = self.win
        for view in (w.source, w.asm):
            if w.tabs.currentWidget() is view or view.hasFocus():
                cur = view.textCursor()
                if cur.hasSelection():
                    return cur.selectedText().strip()
                text = cur.block().text()
                pos = cur.positionInBlock()
                # a string literal under the cursor
                for m in re.finditer(r'"((?:[^"]|"")*)"|\'((?:[^\'\\]|\\.)*)\'', text):
                    if m.start() <= pos <= m.end():
                        return (m.group(1) or "").replace('""', '"') if m.group(1) is not None else m.group(2)
                for m in re.finditer(r"[A-Za-z_][\w.]*", text):
                    if m.start() <= pos <= m.end():
                        return m.group(0)
        return ""
