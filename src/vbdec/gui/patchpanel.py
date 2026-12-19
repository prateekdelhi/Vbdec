"""Editing a compiled program and saving it as a new EXE.

* Details tab: property values of a selected control are editable (double-click).
* Strings tab: the program's string literals, editable.
* Patch menu: patch bytes / NOP / invert or force a jump at the Assembly cursor.
* Patches tab: the pending edits, and "Save as new EXE…".
"""
from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QBrush, QColor, QKeySequence
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QFileDialog,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..disasm import Disassembler
from ..patch import Patcher, PatchError, default_output_name, is_editable, string_literal
from ..pe import PEError, PEImage

if TYPE_CHECKING:  # pragma: no cover
    from .app import MainWindow

EDITED = QColor("#f6d77a")
ROLE = Qt.ItemDataRole.UserRole
PROP_ROW_START = 4  # Details rows of a control: Name, Type, Block, Index, then its properties


class PatchController:
    def __init__(self, win: "MainWindow"):
        self.win = win
        self.patcher: Patcher | None = None
        self.preview: Disassembler | None = None
        self._detail_rows: dict[int, tuple] = {}
        self._filling = False

        # ---- Strings tab
        self.strings = QTableWidget(0, 3)
        self.strings.setHorizontalHeaderLabels(["Address", "Text (double-click to edit)", "Used in"])
        self.strings.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.strings.verticalHeader().hide()
        self.strings.itemChanged.connect(self._string_edited)
        # ---- Patches tab
        self.list = QListWidget()
        self.summary = QLabel("No changes yet. Edit a control property (Details tab), a string (Strings tab) "
                              "or code (Patch menu on the Assembly tab).")
        self.summary.setWordWrap(True)
        save = QPushButton("Save as new EXE…")
        save.clicked.connect(self.save_dialog)
        remove = QPushButton("Undo selected change")
        remove.clicked.connect(self._remove_selected)
        self.patches = QWidget()
        lay = QVBoxLayout(self.patches)
        lay.addWidget(self.summary)
        lay.addWidget(self.list, 1)
        row = QHBoxLayout()
        row.addWidget(remove)
        row.addStretch(1)
        row.addWidget(save)
        lay.addLayout(row)
        win.tabs.addTab(self.strings, "Strings")
        win.tabs.addTab(self.patches, "Patches")

        # ---- Details editing
        f = win.fields
        f.setEditTriggers(QTableWidget.EditTrigger.DoubleClicked | QTableWidget.EditTrigger.EditKeyPressed)
        f.itemChanged.connect(self._detail_edited)

        # ---- menu
        m = win.menuBar().addMenu("&Patch")
        self.actions = []
        for text, key, slot in (
            ("Patch bytes at cursor…", "Ctrl+B", self.patch_bytes_dialog),
            ("NOP instruction at cursor", "Ctrl+Shift+N", self.nop_at_cursor),
            ("Invert jump at cursor (jz <-> jnz)", "Ctrl+J", self.invert_at_cursor),
            ("Always take jump at cursor", "Ctrl+Shift+J", self.force_at_cursor),
            (None, None, None),
            ("Show changes", None, lambda: win.tabs.setCurrentWidget(self.patches)),
            ("Save as new EXE…", "Ctrl+Shift+S", self.save_dialog),
        ):
            if text is None:
                m.addSeparator()
                continue
            act = QAction(text, win)
            if key:
                act.setShortcut(QKeySequence(key))
            act.triggered.connect(slot)
            m.addAction(act)
            self.actions.append(act)

    # ---------------------------------------------------------------------------------
    def project_loaded(self) -> None:
        self.patcher = Patcher(self.win.project.image)
        self.preview = None
        self._refresh_list()
        self._fill_strings()

    def _fill_strings(self) -> None:
        win = self.win
        found: dict[int, set[str]] = {}
        if win.project.is_native and win.disasm:
            for pr in win.procs:
                try:
                    lines = win.disasm.procedure(pr.address)
                except PEError:
                    continue
                for ln in lines:
                    if ln.comment[:1] not in ("'", '"'):
                        continue
                    for m in re.finditer(r"0x([0-9a-f]{6,8})", ln.operands):
                        va = int(m.group(1), 16)
                        if string_literal(win.project.image, va) is not None:
                            found.setdefault(va, set()).add(pr.qualified_name)
        self._filling = True
        self.strings.setRowCount(len(found))
        for r, va in enumerate(sorted(found)):
            a = QTableWidgetItem(f"{va:08X}")
            a.setFlags(a.flags() & ~Qt.ItemFlag.ItemIsEditable)
            t = QTableWidgetItem(string_literal(win.project.image, va))
            t.setData(ROLE, va)
            u = QTableWidgetItem(", ".join(sorted(found[va])))
            u.setFlags(u.flags() & ~Qt.ItemFlag.ItemIsEditable)
            for c, it in enumerate((a, t, u)):
                self.strings.setItem(r, c, it)
        self._filling = False
        self.strings.resizeColumnToContents(0)

    # ---- Details --------------------------------------------------------------------
    def decorate_details(self, owner, ctl) -> None:
        """Make the property rows of a control editable."""
        self._detail_rows = {}
        f = self.win.fields
        self._filling = True
        for r in range(f.rowCount()):
            for c in range(2):
                it = f.item(r, c)
                if it is not None:
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
        if owner is not None and owner.form is not None and self.patcher is not None:
            for i, prop in enumerate(ctl.properties):
                r = PROP_ROW_START + i
                it = f.item(r, 1)
                if it is None or not is_editable(prop):
                    continue
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
                it.setText(_plain(prop.value))
                it.setToolTip("Double-click to change")
                self._detail_rows[r] = (owner, ctl, prop)
                if any(e.kind == "property" and e.prop is prop for e in self.patcher.edits):
                    it.setBackground(QBrush(EDITED))
        self._filling = False

    def _detail_edited(self, item: QTableWidgetItem) -> None:
        if self._filling or item.column() != 1 or item.row() not in self._detail_rows:
            return
        owner, ctl, prop = self._detail_rows[item.row()]
        if item.text() == _plain(prop.value):
            return
        try:
            edit = self.patcher.set_property(owner.form, ctl, prop, item.text())
        except (PatchError, ValueError) as exc:
            QMessageBox.warning(self.win, "Cannot change property", str(exc))
            self._filling = True
            item.setText(_plain(prop.value))
            self._filling = False
            return
        prop.value = edit.new  # live preview in Form layout / Form source / C#
        self._filling = True
        item.setBackground(QBrush(EDITED))
        self._filling = False
        self._changed(edit.description)
        self.win._show_form(owner, ctl)

    # ---- Strings -------------------------------------------------------------------
    def _string_edited(self, item: QTableWidgetItem) -> None:
        if self._filling or item.column() != 1:
            return
        va = item.data(ROLE)
        try:
            edit = self.patcher.set_string(va, item.text())
        except PatchError as exc:
            QMessageBox.warning(self.win, "Cannot change string", str(exc))
            return
        if edit.old == edit.new:
            self.patcher.remove(edit)
        self._filling = True
        item.setBackground(QBrush(EDITED))
        self._filling = False
        self._changed(edit.description)

    # ---- code -------------------------------------------------------------------------
    def _cursor_line(self):
        win = self.win
        va = win.assembly_cursor_address()
        pr = win.current_proc()
        if va is None or pr is None:
            QMessageBox.information(win, "Patch", "Put the cursor on an instruction in the Assembly tab first.")
            return None
        for ln in win._proc_lines(pr):
            if ln.address == va:
                return ln
        return None

    def patch_bytes_dialog(self) -> None:
        ln = self._cursor_line()
        if ln is None or self.patcher is None:
            return
        cur = self.patcher.current_bytes(ln.address, len(ln.raw))
        text, ok = QInputDialog.getText(
            self.win, "Patch bytes", f"New bytes at {ln.address:08X} (hex; {ln.mnemonic} {ln.operands}):",
            text=cur.hex(" ").upper())
        if not ok:
            return
        try:
            new = bytes.fromhex(text.replace(",", " "))
            if not new:
                raise ValueError("no bytes")
            self._code_edit(self.patcher.patch_bytes(ln.address, new))
        except (ValueError, PatchError) as exc:
            QMessageBox.warning(self.win, "Cannot patch", str(exc))

    def nop_at_cursor(self) -> None:
        ln = self._cursor_line()
        if ln is not None and self.patcher is not None:
            self._code_edit(self.patcher.nop(ln.address, len(ln.raw)))

    def invert_at_cursor(self) -> None:
        self._jump(self.patcher.invert_jump if self.patcher else None)

    def force_at_cursor(self) -> None:
        self._jump(self.patcher.force_jump if self.patcher else None)

    def _jump(self, fn) -> None:
        ln = self._cursor_line()
        if ln is None or fn is None:
            return
        try:
            self._code_edit(fn(ln.address, self.patcher.current_bytes(ln.address, len(ln.raw))))
        except PatchError as exc:
            QMessageBox.warning(self.win, "Cannot patch", str(exc))

    def _code_edit(self, edit) -> None:
        self._rebuild_preview()
        self._changed(edit.description)
        self.win.refresh_assembly(edit.address)

    def _rebuild_preview(self) -> None:
        data = bytearray(self.win.project.image.data)
        img = self.win.project.image
        for e in self.patcher.edits:
            if e.kind == "bytes":
                off = img.va_to_offset(e.address)
                data[off:off + len(e.new)] = e.new
        self.preview = Disassembler(PEImage(bytes(data), img.path)) if any(
            e.kind == "bytes" for e in self.patcher.edits) else None
        self.win._asm_lines.clear()

    def reload(self) -> None:
        """Show edits recorded from outside (a project file's saved patches)."""
        self._rebuild_preview()
        self._refresh_list()
        self._fill_strings()

    def patched_addresses(self) -> set[int]:
        out: set[int] = set()
        for e in (self.patcher.edits if self.patcher else []):
            if e.kind == "bytes":
                out.update(range(e.address, e.address + len(e.new)))
        return out

    # ---- list / save --------------------------------------------------------------------
    def _changed(self, message: str) -> None:
        self._refresh_list()
        self.win.statusBar().showMessage(f"Changed: {message}  (save with Patch > Save as new EXE)")

    def _refresh_list(self) -> None:
        self.list.clear()
        edits = self.patcher.edits if self.patcher else []
        for e in edits:
            it = QListWidgetItem(e.description)
            it.setData(ROLE, e)
            self.list.addItem(it)
        if edits:
            self.summary.setText(f"{len(edits)} change(s). They are written to a new EXE; the original file is "
                                 "never changed.")
        idx = self.win.tabs.indexOf(self.patches)
        self.win.tabs.setTabText(idx, f"Patches ({len(edits)})" if edits else "Patches")

    def _remove_selected(self) -> None:
        it = self.list.currentItem()
        if it is None:
            return
        e = it.data(ROLE)
        self.patcher.remove(e)
        if e.kind == "property":
            e.prop.value = e.old
        if e.kind == "bytes":
            self._rebuild_preview()
            self.win.refresh_assembly()
        if e.kind == "string":
            self._fill_strings()
        self._refresh_list()
        self.win.statusBar().showMessage(f"Undone: {e.description}")

    def save_dialog(self) -> None:
        win = self.win
        if self.patcher is None:
            return
        if not self.patcher.edits:
            QMessageBox.information(win, "Save as new EXE", "There are no changes to save yet.")
            return
        src = win.project.image.path or "patched.exe"
        path, _ = QFileDialog.getSaveFileName(win, "Save patched program as", default_output_name(src),
                                              "Programs (*.exe *.dll *.ocx)")
        if not path:
            return
        try:
            self.patcher.save(path)
        except (PatchError, PEError, OSError) as exc:
            QMessageBox.critical(win, "Could not save", str(exc))
            return
        win.statusBar().showMessage(f"Saved {len(self.patcher.edits)} change(s) to {path}")
        if QMessageBox.question(win, "Saved", f"Saved as {os.path.basename(path)}.\n\nOpen the new file now?") \
                == QMessageBox.StandardButton.Yes:
            win.load(path)


def _plain(v) -> str:
    if isinstance(v, bool):
        return "True" if v else "False"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)
