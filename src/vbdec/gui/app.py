"""PySide6 desktop UI: project tree on the left, details on the right."""
from __future__ import annotations

import sys
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QFont, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHeaderView,
    QMainWindow,
    QMessageBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QPlainTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
)

from ..pe import PEError
from ..report import format_text
from ..vb6.project import NotVBError, VBProject, open_file

ROLE = Qt.ItemDataRole.UserRole
KIND_ORDER = ["Form", "UserControl", "PropertyPage", "Module", "Class"]
KIND_FOLDERS = {
    "Form": "Forms",
    "UserControl": "User Controls",
    "PropertyPage": "Property Pages",
    "Module": "Modules",
    "Class": "Classes",
}


def _fmt(v: Any) -> str:
    if isinstance(v, int):
        return f"{v:#x}" if v > 9 else str(v)
    if isinstance(v, bytes):
        return v[:32].hex(" ") + (" …" if len(v) > 32 else "")
    return str(v)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.project: VBProject | None = None
        self.setWindowTitle("vbdec")
        self.resize(1200, 760)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Project", "Address"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.currentItemChanged.connect(self._on_select)

        self.fields = QTableWidget(0, 2)
        self.fields.setHorizontalHeaderLabels(["Field", "Value"])
        self.fields.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.fields.verticalHeader().hide()
        self.fields.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        self.summary = QPlainTextEdit(readOnly=True)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.summary.setFont(mono)

        self.tabs = QTabWidget()
        self.tabs.addTab(self.fields, "Details")
        self.tabs.addTab(self.summary, "Summary")

        split = QSplitter()
        split.addWidget(self.tree)
        split.addWidget(self.tabs)
        split.setSizes([400, 800])
        self.setCentralWidget(split)

        open_act = QAction("&Open…", self, shortcut=QKeySequence.StandardKey.Open)
        open_act.triggered.connect(self._open_dialog)
        quit_act = QAction("E&xit", self, shortcut=QKeySequence.StandardKey.Quit)
        quit_act.triggered.connect(self.close)
        menu = self.menuBar().addMenu("&File")
        menu.addAction(open_act)
        menu.addSeparator()
        menu.addAction(quit_act)
        self.statusBar().showMessage("Open a VB5/VB6 EXE, DLL or OCX (Ctrl+O)")

    # ---- loading ----------------------------------------------------------
    def _open_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open VB binary", "", "VB binaries (*.exe *.dll *.ocx);;All files (*)"
        )
        if path:
            self.load(path)

    def load(self, path: str) -> None:
        try:
            self.project = open_file(path)
        except (OSError, PEError, NotVBError) as exc:
            QMessageBox.critical(self, "Cannot open file", str(exc))
            return
        p = self.project
        self.setWindowTitle(f"vbdec - {p.name or path}")
        self.statusBar().showMessage(
            f"{p.vb_version} · {p.code_type} · {len(p.objects)} objects"
            + (f" · {len(p.warnings)} warnings" if p.warnings else "")
        )
        self.summary.setPlainText(format_text(p))
        self._populate_tree()

    def _populate_tree(self) -> None:
        p = self.project
        assert p is not None
        self.tree.clear()
        root = QTreeWidgetItem([f"{p.name} ({p.code_type})", f"{p.header_va:#010x}"])
        root.setData(0, ROLE, ("project", p))
        self.tree.addTopLevelItem(root)

        folders: dict[str, QTreeWidgetItem] = {}
        for kind in KIND_ORDER:
            objs = [o for o in p.objects if o.kind == kind]
            if not objs:
                continue
            folder = QTreeWidgetItem([KIND_FOLDERS[kind], ""])
            root.addChild(folder)
            folders[kind] = folder
            for o in objs:
                oi = QTreeWidgetItem([o.name, f"{o.descriptor.address:#010x}"])
                oi.setData(0, ROLE, ("object", o))
                folder.addChild(oi)
                if o.controls:
                    ctl_root = QTreeWidgetItem(["Controls", ""])
                    oi.addChild(ctl_root)
                    for c in o.controls:
                        ci = QTreeWidgetItem([c.name, ""])
                        ci.setData(0, ROLE, ("control", c))
                        ctl_root.addChild(ci)
                        for h in c.handlers:
                            hi = QTreeWidgetItem([f"{c.name} event #{h.index}", f"{h.address:#010x}"])
                            hi.setData(0, ROLE, ("handler", h))
                            ci.addChild(hi)
                for m in o.methods:
                    mi = QTreeWidgetItem(
                        [m.name or f"<method {m.index}>", f"{m.address:#010x}" if m.address else ""]
                    )
                    mi.setData(0, ROLE, ("method", m))
                    oi.addChild(mi)
        if p.declares:
            dec = QTreeWidgetItem(["Declares", ""])
            root.addChild(dec)
            for d in p.declares:
                dec.addChild(QTreeWidgetItem([f'{d.function} Lib "{d.library}"', ""]))
        root.setExpanded(True)
        for f in folders.values():
            f.setExpanded(True)
        self.tree.setCurrentItem(root)

    # ---- details ----------------------------------------------------------
    def _on_select(self, item: QTreeWidgetItem | None, _prev: Any = None) -> None:
        rows: list[tuple[str, Any]] = []
        data = item.data(0, ROLE) if item else None
        if data:
            kind, obj = data
            if kind == "project":
                p: VBProject = obj
                rows += [("Project name", p.name), ("Description", p.description),
                         ("EXE name", p.exe_name), ("Path", p.path),
                         ("Runtime", p.runtime_dll), ("Code type", p.code_type)]
                rows += [(f"VBHeader.{k}", v) for k, v in p.header.as_dict().items()]
                rows += [(f"ProjectInfo.{k}", v) for k, v in p.project_info.as_dict().items()
                         if k != "path_information"]
                rows += [(f"ObjectTable.{k}", v) for k, v in p.object_table.as_dict().items()]
            elif kind == "object":
                rows += [("Name", obj.name), ("Kind", obj.kind)]
                rows += [(f"Descriptor.{k}", v) for k, v in obj.descriptor.as_dict().items()]
                if obj.info:
                    rows += [(f"ObjectInfo.{k}", v) for k, v in obj.info.as_dict().items()]
                if obj.optional:
                    rows += [(f"Optional.{k}", v) for k, v in obj.optional.as_dict().items()]
            elif kind == "control":
                rows += [("Name", obj.name)]
                if obj.info:
                    rows += [(f"ControlInfo.{k}", v) for k, v in obj.info.as_dict().items()]
            elif kind in ("method", "handler"):
                rows += [(k, v) for k, v in vars(obj).items()]
        self.fields.setRowCount(len(rows))
        for r, (k, v) in enumerate(rows):
            self.fields.setItem(r, 0, QTableWidgetItem(k))
            self.fields.setItem(r, 1, QTableWidgetItem(_fmt(v)))
        self.fields.resizeColumnToContents(0)


def run(path: str | None = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    win = MainWindow()
    win.show()
    if path:
        win.load(path)
    return app.exec()
