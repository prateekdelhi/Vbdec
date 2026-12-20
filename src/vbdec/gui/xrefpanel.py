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
from ..xrefs import KIND_LABELS, Hit, Ref, XrefIndex, find_bytes, find_text, parse_pattern
from .loader import LAZY_LIMIT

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
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.hide()
        form.addRow("", self.note)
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

    def large(self) -> bool:
        return len(self.win.procs) > LAZY_LIMIT

    def _new_index(self) -> XrefIndex:
        """An index with its own object-call resolver and decompiler, so it can be built
        on a worker thread while the window keeps using its own."""
        w = self.win
        p, procs = w.project, w.procs
        tables = w.calls.tables if w.calls is not None else None
        ws = w.project_ctl.ws
        idx = XrefIndex(p, procs, lite=self.large(), with_source=not self.large())

        def resolver():
            from ..vb6.members import MemberTables
            from ..vb6.objcalls import ObjectCallResolver
            from ..vb6.source import SourceBuilder

            try:
                idx._resolver = ObjectCallResolver(p, procs, tables or MemberTables.builtin())
            except Exception:  # names of object calls are a help only
                idx._resolver = None
            sb = SourceBuilder(p, procs, resolver=idx._resolver)
            sb.workspace = ws
            idx._sources = sb

        idx._prepare = resolver
        return idx

    def ready(self, need_source: bool = False) -> bool:
        idx = self.index
        return idx is not None and idx.built and (idx.has_source or not need_source)

    def with_index(self, cont, need_source: bool = False) -> None:
        """Call ``cont(index)`` once the index is built; builds it in the background first
        (with progress and Cancel in the status bar) when needed."""
        w = self.win
        if w.project is None:
            return
        if self.ready(need_source):
            cont(self.index)
            return
        if self.index is None:
            self.index = self._new_index()
        idx, project, procs = self.index, w.project, w.procs

        def job(say):
            prep = getattr(idx, "_prepare", None)
            if prep is not None:
                say("Preparing cross-references")
                prep()
                idx._prepare = None
            idx.build(progress=lambda i, n: say("Building cross-references", i, n, procs[i].qualified_name))
            if need_source and not idx.has_source:
                idx.ensure_source(progress=lambda i, n: say("Decompiling for source search", i, n,
                                                            procs[i].qualified_name))
            return idx

        def done(res):
            if w.project is not project or self.index is not res:
                return  # another program was opened meanwhile
            w.statusBar().showMessage(f"{len(res.refs)} references in {len(procs)} procedures", 8000)
            cont(res)

        w.run_task("Building cross-references…", job, done)

    def ensure_index(self) -> XrefIndex | None:
        """The index when it is built already, else None (and it starts building)."""
        if self.ready():
            return self.index
        self.with_index(lambda _idx: None)
        return None

    # ---- actions ----------------------------------------------------------------------
    def search_dialog(self) -> None:
        w = self.win
        if w.project is None:
            return
        if w.task.busy or w.loader.busy:
            w.statusBar().showMessage("Still busy: wait for the current job, or press Cancel", 6000)
            return
        sel = self._selected_word()
        dlg = SearchDialog(w, sel or "")
        if self.large() and not self.ready(need_source=True):
            src = dlg.scopes["source"]
            src.setChecked(False)
            src.setText("Decompiled source (slow: decompiles all procedures first)")
        if not self.ready():
            dlg.note.setText(f"The first search builds the cross-reference index of {len(w.procs):,} "
                             "procedures; you can keep working while it runs. Names alone are found at once.")
            dlg.note.show()
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.query.text():
            return
        q = dlg.query.text()
        mode = dlg.mode.currentIndex()
        scopes = [s for s, c in dlg.scopes.items() if c.isChecked()] or ["names", "strings", "code"]
        regex, case = mode == 1, dlg.case.isChecked()
        if mode < 2:
            try:
                if regex:
                    re.compile(q)
            except re.error as exc:
                w.statusBar().showMessage(f"Search: {exc}")
                return
        project = w.project
        title = f"results for {q!r}"

        def show(hits):
            if w.project is project:
                count = f"First {len(hits)}" if len(hits) >= 5000 else f"{len(hits)}"
                self.show_hits(f"{count} {title}", hits)

        if mode >= 2:
            idx = self.index or XrefIndex(project, w.procs)
            img = project.image

            def find(say):
                say("Searching the file")
                found = [(va, "") for va in find_bytes(img, q)] if mode == 2 else find_text(img, q)
                return [Hit("bytes", enc or q, idx.proc_at(va), va) for va, enc in found]

            try:
                if mode == 2:
                    parse_pattern(q)
            except ValueError as exc:
                w.statusBar().showMessage(f"Search: {exc}")
                return
            w.run_task(f"Searching for {q!r}…", find, show)
            return
        if set(scopes) == {"names"}:
            show((self.index or XrefIndex(project, w.procs)).search(q, scopes, regex=regex, case=case))
            return

        def search(idx):
            def job(say):
                return idx.search(q, scopes, regex=regex, case=case,
                                  progress=lambda i, n: say(f"Searching for {q!r}", i, n))

            w.run_task(f"Searching for {q!r}…", job, show)

        self.with_index(search, need_source="source" in scopes)

    def refs_to_selection(self) -> None:
        w = self.win
        if w.project is None:
            return
        # what is selected now: the index may take a while to build
        kind, target, addr, pr = None, None, None, None
        focus = w.focusWidget()
        if focus is w.tree or (focus not in (w.source, w.asm) and w.tabs.currentWidget() not in (w.source, w.asm)):
            data = w.tree.currentItem().data(0, ROLE) if w.tree.currentItem() else None
            if data and data[0] == "proc":
                kind, target = "proc", data[1].qualified_name
            elif data and data[0] == "formctl":
                kind, target = "member", f"{data[1][1].name}."
            elif data and data[0] == "object":
                kind, target = None, f"{data[1].name}."
        elif w.tabs.currentWidget() is w.asm:
            addr, pr = w.assembly_cursor_address(), w.current_proc()
        word = self._selected_word()
        if target is None and addr is None and not word:
            w.statusBar().showMessage("Select a procedure, control, string, API or member first")
            return

        def go(idx):
            nonlocal kind, target
            if target is None and addr is not None and pr is not None:
                at = [r for r in idx.refs_from(pr) if r.address == addr]
                pick = next((r for r in at if r.kind != "api"), at[0] if at else None)
                if pick is not None:
                    kind, target = pick.kind, pick.target
            if target is None:
                target = word
            if not target:
                w.statusBar().showMessage("Select a procedure, control, string, API or member first")
                return
            refs = idx.refs_to(target, kind, exact=True) if kind else []
            if not refs:
                refs = idx.refs_to(target.rstrip("."), kind, exact=True) or idx.refs_to(target, kind, exact=False)
            shown = repr(target) if kind == "string" else target.rstrip(".")
            self.show_refs(f"{len(refs)} references to {shown}", refs)

        self.with_index(go)

    def refs_from_current(self) -> None:
        pr = self.win.current_proc()
        if pr is None:
            return

        def go(idx):
            refs = idx.refs_from(pr)
            callers = idx.callers(pr)
            self.show_refs(f"{pr.qualified_name}: called from {len({r.proc.qualified_name for r in callers})} "
                           f"procedures, uses {len({(r.kind, r.target) for r in refs})} things", refs,
                           callers=callers)

        self.with_index(go)

    def show_all_targets(self) -> None:
        self.with_index(self._show_all_targets)

    def _show_all_targets(self, idx: XrefIndex) -> None:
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
            refs = self.index.refs_to(data[2], data[1]) if self.ready() else []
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
