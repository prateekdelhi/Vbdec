"""Side-by-side VB | C# view."""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

CS_KEYWORDS = (
    "public private protected internal static partial class struct enum void int double float "
    "bool string object dynamic decimal byte var new return if else for foreach in while do "
    "switch case default break continue goto try catch finally throw using namespace null true "
    "false this ref params get set const extern readonly override base is"
).split()


_VB_PROC = re.compile(r"(?i)^\s*(?:public\s+|private\s+|friend\s+)?(?:static\s+)?(?:sub|function|property\s+\w+)\s+(\w+)")
_VB_CTL = re.compile(r"(?i)^\s*begin\s+vb\.\w+\s+(\w+)")
_CS_PROC = re.compile(r"^\s*(?:public|private)\b[^=(]*?\s(?:get_|set_)?(\w+)\(")
_CS_CTL = re.compile(r"^\s*// (\w+)$")


def _code_view(font: QFont) -> QPlainTextEdit:
    v = QPlainTextEdit(readOnly=True)
    v.setFont(font)
    v.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    return v


class CSharpPane(QWidget):
    """Visual Basic on the left, the C# translation on the right, scrolled together."""

    def __init__(self, font: QFont, highlighters) -> None:
        super().__init__()
        vb_hl, cs_hl = highlighters
        self.vb = _code_view(font)
        self.cs = _code_view(font)
        self.vb_hl = vb_hl(self.vb.document())
        self.cs_hl = cs_hl(self.cs.document())

        self.vb_title = QLabel("Visual Basic")
        self.cs_title = QLabel("C#")
        for lbl in (self.vb_title, self.cs_title):
            f = lbl.font()
            f.setBold(True)
            lbl.setFont(f)
        self.sync = QCheckBox("Scroll together", checked=True)
        copy = QPushButton("Copy C#")
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.cs.toPlainText()))
        self.note = QLabel("")
        self.note.setStyleSheet("color: #8a93a3;")

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(self.vb_title)
        ll.addWidget(self.vb)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        head.addWidget(self.cs_title)
        head.addStretch(1)
        head.addWidget(self.sync)
        head.addWidget(copy)
        rl.addLayout(head)
        rl.addWidget(self.cs)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([500, 600])
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(split, 1)
        lay.addWidget(self.note, 0)

        self._syncing = False
        self._anchors: list[tuple[int, int]] = [(0, 0)]
        self.vb.verticalScrollBar().valueChanged.connect(lambda v: self._follow(self.vb, self.cs))
        self.cs.verticalScrollBar().valueChanged.connect(lambda v: self._follow(self.cs, self.vb))

    def _follow(self, src: QPlainTextEdit, dst: QPlainTextEdit) -> None:
        """Keep the same procedure (or control) at the top of both sides."""
        if self._syncing or not self.sync.isChecked():
            return
        line = src.verticalScrollBar().value()  # first visible line
        pairs = self._anchors if src is self.vb else [(b, a) for a, b in self._anchors]
        before = max((p for p in pairs if p[0] <= line), default=(0, 0))
        after = min((p for p in pairs if p[0] > line), default=None)
        if after is None or after[0] == before[0]:
            target = before[1] + (line - before[0])
        else:
            frac = (line - before[0]) / (after[0] - before[0])
            target = round(before[1] + frac * (after[1] - before[1]))
        self._syncing = True
        try:
            dst.verticalScrollBar().setValue(target)
        finally:
            self._syncing = False

    @staticmethod
    def _find_anchors(vb: str, cs: str) -> list[tuple[int, int]]:
        vb_marks: list[tuple[str, int]] = []
        for i, ln in enumerate(vb.split("\n")):
            m = _VB_PROC.match(ln) or _VB_CTL.match(ln)
            if m:
                vb_marks.append((m.group(1).lower(), i))
        cs_lines = cs.split("\n")
        cs_marks: dict[str, list[int]] = {}
        for i, ln in enumerate(cs_lines):
            m = _CS_PROC.match(ln) or _CS_CTL.match(ln)
            if m:
                cs_marks.setdefault(m.group(1).lower(), []).append(i)
        out = [(0, 0)]
        last = 0
        for name, i in vb_marks:
            for j in cs_marks.get(name, []):
                if j >= last:
                    out.append((i, j))
                    last = j
                    break
        return out

    def show_code(self, vb: str, cs: str, vb_title: str = "Visual Basic", cs_title: str = "C#",
                  note: str = "") -> None:
        self._anchors = self._find_anchors(vb, cs)
        self.vb.setPlainText(vb)
        self.cs.setPlainText(cs)
        self.vb_title.setText(vb_title)
        self.cs_title.setText(cs_title)
        todo = len(re.findall(r"// TODO", cs))
        extra = f"{todo} line(s) marked TODO need a manual look." if todo else ""
        self.note.setText("  ".join(x for x in (note, extra) if x))

    def set_theme(self, t: dict[str, str]) -> None:
        self.vb_hl.set_theme(t)
        self.cs_hl.set_theme(t)
