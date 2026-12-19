"""Project files in the viewer: renames, comments and saved patches (File / Edit menus)."""
from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QFileDialog,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QTreeWidgetItemIterator,
)

from ..vb6.procedures import Procedure
from ..workspace import EXTENSION, Workspace, WorkspaceError, default_project_path

if TYPE_CHECKING:
    from .app import MainWindow

ROLE = Qt.ItemDataRole.UserRole
_WORD = re.compile(r"[A-Za-z_]\w*")


class ProjectController:
    def __init__(self, win: MainWindow):
        self.win = win
        self.ws: Workspace | None = None
        self._saved_patches: list = []

        fm = win.menuBar().actions()[0].menu()  # File
        first = fm.actions()[1] if len(fm.actions()) > 1 else None
        self.save_act = QAction("&Save project", win, shortcut=QKeySequence.StandardKey.Save)
        self.save_act.triggered.connect(self.save)
        save_as = QAction("Save project &as…", win)
        save_as.triggered.connect(self.save_as)
        for act in (self.save_act, save_as):
            fm.insertAction(first, act)
        fm.insertSeparator(first)

        mb = win.menuBar()
        em = QMenu("&Edit", win)
        mb.insertMenu(mb.actions()[1], em)
        for text, key, slot in (
            ("Rename…", "N", self.rename_dialog),
            ("Comment on line…", ";", self.comment_dialog),
            ("Comment on procedure…", "Ctrl+;", self.proc_comment_dialog),
        ):
            act = QAction(text, win)
            act.setShortcut(QKeySequence(key))
            act.triggered.connect(slot)
            em.addAction(act)

    # ---- state ------------------------------------------------------------------------
    def loaded(self, exe_path: str, ws: Workspace | None) -> None:
        """A program was opened (with its project file, if it came from one)."""
        if ws is None:
            ws = Workspace(exe=os.path.abspath(exe_path))
            proj = default_project_path(exe_path)
            if os.path.exists(proj):
                try:
                    found = Workspace.load(proj)
                    if found.matches(exe_path):
                        ws = found
                except WorkspaceError:
                    pass
        self.ws = ws
        if self.win.sources is not None:
            self.win.sources.workspace = ws
        if ws.patches and self.win.patch.patcher is not None:
            failed = ws.apply_patches(self.win.patch.patcher, self.win.project)
            self.win.patch.reload()
            if failed:
                QMessageBox.warning(self.win, "Some patches were not applied", "\n".join(failed[:20]))
        self._saved_patches = list(ws.patches)
        ws.dirty = False
        self.refresh_tree()
        self.win.rebuild_csharp()
        self._title()

    def dirty(self) -> bool:
        if self.ws is None:
            return False
        return self.ws.dirty or self._patches() != self._saved_patches

    def _patches(self) -> list:
        p = self.win.patch.patcher
        return Workspace.patches_from(p) if p is not None else []

    def _title(self) -> None:
        w = self.win
        if w.project is None or self.ws is None:
            return
        name = os.path.basename(self.ws.path) if self.ws.path else (w.project.name or "")
        w.setWindowTitle(f"vbdec - {name}{' *' if self.ws.dirty else ''}")

    # ---- saving -----------------------------------------------------------------------
    def save(self) -> bool:
        if self.ws is None:
            return False
        if not self.ws.path:
            return self.save_as()
        return self._write(self.ws.path)

    def save_as(self) -> bool:
        if self.ws is None or self.win.project is None:
            return False
        start = self.ws.path or default_project_path(self.ws.exe or "project")
        path, _ = QFileDialog.getSaveFileName(self.win, "Save vbdec project", start,
                                              f"vbdec project (*{EXTENSION})")
        return bool(path) and self._write(path)

    def _write(self, path: str) -> bool:
        ws = self.ws
        ws.patches = self._patches()
        ws.typelib = self.win.typelib_path
        try:
            path = ws.save(path)
        except OSError as exc:
            QMessageBox.critical(self.win, "Cannot save project", str(exc))
            return False
        self._saved_patches = list(ws.patches)
        self._title()
        self.win.statusBar().showMessage(f"Saved project {path}")
        return True

    def maybe_save(self) -> bool:
        """Before closing or opening another file; False cancels."""
        if not self.dirty():
            return True
        ans = QMessageBox.question(
            self.win, "Unsaved project",
            "Save your renames, comments and patches to a project file?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel)
        if ans == QMessageBox.StandardButton.Save:
            return self.save()
        return ans == QMessageBox.StandardButton.Discard

    # ---- editing ----------------------------------------------------------------------
    def rename_dialog(self) -> None:
        w, ws = self.win, self.ws
        if ws is None or w.project is None:
            return
        target = self._rename_target()
        if target is None:
            w.statusBar().showMessage("Put the cursor on a name (procedure, variable) or select a procedure")
            return
        kind, proc, old = target
        shown = ws.proc_name(proc) if kind == "proc" else old
        new, ok = QInputDialog.getText(w, "Rename", f"New name for {shown} (empty: back to the original):",
                                       QLineEdit.EchoMode.Normal, shown)
        if not ok:
            return
        try:
            if kind == "proc":
                ws.rename_proc(proc, new.strip() or proc.name)
            else:
                ws.rename(ws.original_name(old, proc), new.strip(), proc)
        except WorkspaceError as exc:
            QMessageBox.warning(w, "Rename", str(exc))
            return
        self.changed()

    def _rename_target(self):
        """("proc", proc, name) or ("name", context proc, word) for what is selected."""
        w, ws = self.win, self.ws
        focus = w.focusWidget()
        if focus is w.tree or w.tabs.currentWidget() not in (w.source, w.asm):
            item = w.tree.currentItem()
            data = item.data(0, ROLE) if item else None
            if data and data[0] == "proc":
                return "proc", data[1], data[1].name
        view = w.source if w.tabs.currentWidget() is w.source else w.asm
        word = self._word(view)
        if not word:
            return None
        cur = w.current_proc()
        for pr in w.procs:  # a procedure, by its shown name
            if word == ws.proc_name(pr) and (cur is None or pr.obj is cur.obj or pr is cur):
                return "proc", pr, pr.name
        return "name", cur, word

    def comment_dialog(self) -> None:
        w, ws = self.win, self.ws
        if ws is None:
            return
        addr = w.assembly_cursor_address()
        if addr is None:
            if w.tabs.currentWidget() is w.source or w.focusWidget() is w.tree:
                self.proc_comment_dialog()
                return
            w.statusBar().showMessage("Put the cursor on an Assembly line to comment it")
            return
        text, ok = QInputDialog.getText(w, "Comment", f"Comment at {addr:08X} (empty removes it):",
                                        QLineEdit.EchoMode.Normal, ws.comment(addr))
        if ok:
            ws.set_comment(addr, text)
            self.changed(focus=addr)

    def proc_comment_dialog(self) -> None:
        w, ws = self.win, self.ws
        pr = w.current_proc()
        if ws is None or pr is None:
            return
        old = ws.proc_comments.get(f"{pr.address:08X}", "")
        text, ok = QInputDialog.getMultiLineText(w, "Procedure comment",
                                                 f"Comment on {pr.obj.name}.{ws.proc_name(pr)}:", old)
        if ok:
            ws.set_proc_comment(pr, text)
            self.changed()

    def changed(self, focus: int | None = None) -> None:
        """Show the edit everywhere: tree, Source, Assembly and C#."""
        w = self.win
        self.refresh_tree()
        w.rebuild_csharp()
        pr = w.current_proc()
        if pr is not None:
            bar = w.source.verticalScrollBar().value()
            w._show_proc(pr)
            w.source.verticalScrollBar().setValue(bar)
            if focus is not None:
                w.refresh_assembly(focus)
        self._title()

    def refresh_tree(self) -> None:
        w, ws = self.win, self.ws
        if ws is None:
            return
        it = QTreeWidgetItemIterator(w.tree)
        while it.value():
            item = it.value()
            data = item.data(0, ROLE)
            if data and data[0] == "proc":
                pr: Procedure = data[1]
                new = ws.proc_name(pr)
                item.setText(0, new)
                item.setToolTip(0, f"originally {pr.name}" if new != pr.name else "")
            it += 1

    @staticmethod
    def _word(view) -> str:
        cur = view.textCursor()
        if cur.hasSelection():
            text = cur.selectedText().strip()
            return text if _WORD.fullmatch(text) else ""
        text, pos = cur.block().text(), cur.positionInBlock()
        for m in _WORD.finditer(text):
            if m.start() <= pos <= m.end():
                return m.group(0)
        return ""
