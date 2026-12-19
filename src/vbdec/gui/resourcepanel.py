"""Resources tab: icons, bitmaps, version, string tables, manifests and form data."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QAction, QFont, QImage, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..resources import Resource, list_resources, save_all

if TYPE_CHECKING:
    from .app import MainWindow

ROLE = Qt.ItemDataRole.UserRole


def hex_view(data: bytes, base: int = 0, limit: int = 64 * 1024) -> str:
    lines = []
    for off in range(0, min(len(data), limit), 16):
        chunk = data[off:off + 16]
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{base + off:08X}  {chunk.hex(' ').upper():<48}  {text}")
    if len(data) > limit:
        lines.append(f"... {len(data) - limit} more bytes (save the resource to see them all)")
    return "\n".join(lines)


def best_image(data: bytes) -> QImage:
    """The largest, most colourful image of an icon file (the first one is often 16-colour)."""
    pick = 0
    if data[:4] in (b"\0\0\1\0", b"\0\0\2\0") and len(data) >= 6:
        count = int.from_bytes(data[4:6], "little")
        best_key = None
        for i in range(count):
            e = data[6 + 16 * i: 22 + 16 * i]
            if len(e) < 16:
                break
            w, h = e[0] or 256, e[1] or 256
            bits = int.from_bytes(e[6:8], "little") if data[2] == 1 else 0
            key = (w * h, bits)
            if best_key is None or key > best_key:
                best_key, pick = key, i
    buf = QBuffer()
    buf.setData(QByteArray(data))
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buf)
    if pick:
        reader.jumpToImage(pick)
    img = reader.read()
    if img.isNull():
        img = QImage()
        img.loadFromData(data)
    return img


class ResourceController:
    def __init__(self, win: MainWindow):
        self.win = win
        self.items: list[Resource] = []
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Resource", "Size"])
        self.tree.currentItemChanged.connect(self._select)
        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.image = QLabel()
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        scroll = QScrollArea()
        scroll.setWidget(self.image)
        scroll.setWidgetResizable(True)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.text = QPlainTextEdit(readOnly=True)
        self.text.setFont(mono)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.stack = QStackedWidget()
        self.stack.addWidget(scroll)
        self.stack.addWidget(self.text)
        save_one = QPushButton("Save selected…")
        save_one.clicked.connect(self.save_selected)
        save_all_btn = QPushButton("Save all…")
        save_all_btn.clicked.connect(self.save_all_dialog)
        buttons = QHBoxLayout()
        buttons.addWidget(save_one)
        buttons.addWidget(save_all_btn)
        buttons.addStretch(1)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.info)
        rl.addWidget(self.stack, 1)
        rl.addLayout(buttons)
        split = QSplitter()
        split.addWidget(self.tree)
        split.addWidget(right)
        split.setSizes([320, 700])
        self.panel = split
        win.tabs.addTab(self.panel, "Resources")

        act = QAction("Export resources…", win)
        act.triggered.connect(self.save_all_dialog)
        fm = win.menuBar().actions()[0].menu()
        fm.insertAction(fm.actions()[-2] if len(fm.actions()) >= 2 else None, act)

    def project_loaded(self) -> None:
        self.tree.clear()
        self.items = []
        p = self.win.project
        try:
            self.items = list_resources(p.image, p)
        except Exception as exc:  # resources are extra: never block loading
            self.info.setText(f"Resources could not be read: {exc}")
            return
        groups: dict[str, QTreeWidgetItem] = {}
        for r in self.items:
            g = groups.get(r.type)
            if g is None:
                g = groups[r.type] = QTreeWidgetItem([r.type, ""])
                self.tree.addTopLevelItem(g)
            it = QTreeWidgetItem([r.name + (f"  [{r.lang}]" if r.lang else ""), f"{len(r.raw)}"])
            it.setData(0, ROLE, r)
            if r.kind == "image":
                pm = QPixmap.fromImage(best_image(r.data))
                if not pm.isNull():
                    it.setIcon(0, pm.scaled(16, 16, Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.SmoothTransformation))
            g.addChild(it)
        for g in groups.values():
            g.setText(1, f"{g.childCount()}")
            g.setExpanded(True)
        self.tree.resizeColumnToContents(0)
        idx = self.win.tabs.indexOf(self.panel)
        self.win.tabs.setTabText(idx, f"Resources ({len(self.items)})" if self.items else "Resources")
        self.info.setText(f"{len(self.items)} resources. Select one to see it." if self.items
                          else "This program has no resources.")

    def selected(self) -> Resource | None:
        it = self.tree.currentItem()
        return it.data(0, ROLE) if it is not None else None

    def _select(self, item, _prev=None) -> None:
        r: Resource | None = item.data(0, ROLE) if item is not None else None
        if r is None:
            return
        where = f" at {r.address:08X}" if r.address is not None else ""
        extra = "".join(f", {k} {v}" for k, v in r.details.items())
        self.info.setText(f"{r.label}: {r.kind}, {len(r.raw)} bytes{where}{extra}. Saved as .{r.ext}")
        if r.kind == "image":
            img = best_image(r.data)
            if not img.isNull():
                pm = QPixmap.fromImage(img)
                if pm.width() < 128:  # small icons: show them larger, without blurring
                    pm = pm.scaled(pm.width() * 4, pm.height() * 4, Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.FastTransformation)
                self.image.setPixmap(pm)
                self.info.setText(self.info.text() + f", {img.width()}x{img.height()} pixels")
                self.stack.setCurrentIndex(0)
                return
            self.info.setText(self.info.text() + " (this viewer cannot draw it; save it to open it elsewhere)")
        if r.kind == "text":
            self.text.setPlainText(r.text)
        else:
            self.text.setPlainText(hex_view(r.raw, r.address or 0))
        self.stack.setCurrentIndex(1)

    def save_selected(self) -> None:
        r = self.selected()
        if r is None:
            return
        path, _ = QFileDialog.getSaveFileName(self.win, "Save resource", r.file_name)
        if not path:
            return
        try:
            with open(path, "wb") as fh:
                fh.write(r.text.encode("utf-8") if r.kind == "text" and r.text else r.data)
        except OSError as exc:
            QMessageBox.critical(self.win, "Cannot save", str(exc))
            return
        self.win.statusBar().showMessage(f"Saved {path}")

    def save_all_dialog(self) -> None:
        if not self.items:
            self.win.statusBar().showMessage("No resources to save")
            return
        folder = QFileDialog.getExistingDirectory(self.win, "Save all resources to folder")
        if not folder:
            return
        try:
            files = save_all(self.items, folder)
        except OSError as exc:
            QMessageBox.critical(self.win, "Cannot save", str(exc))
            return
        self.win.statusBar().showMessage(f"Saved {len(files)} resources to {os.path.abspath(folder)}")
