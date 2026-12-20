"""Debugger UI: Debug menu, toolbar, and Locals / Watch / Registers / Call stack /
Breakpoints / Output panels."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QDockWidget,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from ..debugger import AVAILABLE, create_debugger
from ..debugger.session import Session
from ..debugger.watch import WatchError, evaluate

if TYPE_CHECKING:
    from .app import MainWindow

REG_ORDER = ("eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp", "eip", "eflags")


class _Bridge(QObject):
    """Carries debugger-thread callbacks onto the UI thread."""

    stopped = Signal(object)
    running = Signal()
    exited = Signal(int)
    log = Signal(str)
    loaded = Signal(int)


def _table(headers: list[str], stretch: int = -1) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().hide()
    t.horizontalHeader().setSectionResizeMode(stretch % len(headers), QHeaderView.ResizeMode.Stretch)
    t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    return t


def _fill(t: QTableWidget, rows: list[list[str]]) -> None:
    t.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            t.setItem(r, c, QTableWidgetItem(text))
    t.resizeColumnsToContents()


class DebugController:
    def __init__(self, win: "MainWindow"):
        self.win = win
        self.dbg = None
        self.session: Session | None = None
        self.stop_info = None
        self.breakpoints: set[int] = set()  # static addresses
        self.watches: list[str] = []
        self.bridge = _Bridge()
        self.bridge.stopped.connect(self._on_stopped)
        self.bridge.running.connect(self._on_running)
        self.bridge.exited.connect(self._on_exit)
        self.bridge.log.connect(self._log)
        self.bridge.loaded.connect(self._on_loaded)
        self._build_panels()
        self._build_actions()
        self._update_actions()

    # ---- UI construction -------------------------------------------------------------
    def _dock(self, title: str, widget: QWidget, area) -> QDockWidget:
        d = QDockWidget(title, self.win)
        d.setObjectName(title)
        d.setWidget(widget)
        self.win.addDockWidget(area, d)
        return d

    def _build_panels(self) -> None:
        B = Qt.DockWidgetArea.BottomDockWidgetArea
        R = Qt.DockWidgetArea.RightDockWidgetArea
        self.locals = _table(["Name", "Value", "Type", "Address"], stretch=1)
        self.locals.cellDoubleClicked.connect(self._watch_from_locals)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.watch_input = QLineEdit(placeholderText="var_C8, g_5B79444, [ebp-0x24] as String, eax …")
        self.watch_input.returnPressed.connect(self._add_watch)
        add = QPushButton("Add")
        add.clicked.connect(self._add_watch)
        rem = QPushButton("Remove")
        rem.clicked.connect(self._remove_watch)
        row.addWidget(self.watch_input)
        row.addWidget(add)
        row.addWidget(rem)
        self.watch = _table(["Expression", "Value", "Type", "Address"], stretch=1)
        lay.addLayout(row)
        lay.addWidget(self.watch)
        self.regs = _table(["Register", "Value", "Points to", "Hex"], stretch=2)
        self.stack = _table(["Address", "Where"])
        self.stack.cellDoubleClicked.connect(self._goto_stack)
        self.bp_table = _table(["Address", "Where"])
        self.bp_table.cellDoubleClicked.connect(self._goto_bp)
        self.output = QPlainTextEdit(readOnly=True)
        self.docks = [
            self._dock("Locals", self.locals, B),
            self._dock("Watch", w, B),
            self._dock("Call stack", self.stack, B),
            self._dock("Registers", self.regs, R),
            self._dock("Breakpoints", self.bp_table, R),
            self._dock("Debug output", self.output, B),
        ]
        self.win.tabifyDockWidget(self.docks[0], self.docks[1])
        self.win.tabifyDockWidget(self.docks[1], self.docks[2])
        self.win.tabifyDockWidget(self.docks[2], self.docks[5])
        self.win.tabifyDockWidget(self.docks[3], self.docks[4])
        self.docks[0].raise_()
        for d in self.docks:
            d.hide()

    def _act(self, text: str, key: str | None, slot) -> QAction:
        a = QAction(text, self.win)
        if key:
            a.setShortcut(QKeySequence(key))
        a.triggered.connect(slot)
        return a

    def _build_actions(self) -> None:
        self.a_start = self._act("&Start / Continue", "F5", self.start_or_continue)
        self.a_attach = self._act("&Attach to process…", None, self.attach)
        self.a_pause = self._act("&Pause", "Ctrl+Alt+Break", self.pause)
        self.a_stop = self._act("S&top", "Shift+F5", self.stop)
        self.a_step = self._act("Step &into", "F11", self.step)
        self.a_over = self._act("Step &over", "F10", self.step_over)
        self.a_out = self._act("Step o&ut", "Shift+F11", self.step_out)
        self.a_cursor = self._act("&Run to cursor", "Ctrl+F10", self.run_to_cursor)
        self.a_bp = self._act("Toggle &breakpoint", "F9", self.toggle_breakpoint)
        self.a_panels = self._act("Show debug &panels", None, self.show_panels)
        m = self.win.menuBar().addMenu("&Debug")
        for a in (self.a_start, self.a_attach, self.a_pause, self.a_stop):
            m.addAction(a)
        m.addSeparator()
        for a in (self.a_step, self.a_over, self.a_out, self.a_cursor, self.a_bp):
            m.addAction(a)
        m.addSeparator()
        m.addAction(self.a_panels)
        tb = QToolBar("Debug", self.win)
        tb.setObjectName("DebugToolbar")
        for a in (self.a_start, self.a_pause, self.a_stop, self.a_step, self.a_over, self.a_out, self.a_cursor,
                  self.a_bp):
            tb.addAction(a)
        self.win.addToolBar(tb)

    def show_panels(self) -> None:
        for d in self.docks:
            d.show()
        self.docks[0].raise_()

    # ---- state ---------------------------------------------------------------------------
    @property
    def live(self) -> bool:
        return self.dbg is not None and self.dbg.h_process is not None

    @property
    def stopped(self) -> bool:
        return self.live and self.stop_info is not None

    def _update_actions(self) -> None:
        self.a_attach.setEnabled(not self.live)
        self.a_pause.setEnabled(self.live and not self.stopped)
        self.a_stop.setEnabled(self.live)
        self.a_step.setEnabled(self.stopped)
        self.a_over.setEnabled(self.stopped)
        self.a_out.setEnabled(self.stopped)
        self.a_cursor.setEnabled(self.stopped)
        self.a_start.setText("&Continue" if self.live else "&Start")

    def project_loaded(self) -> None:
        if self.live:
            self.stop()
        self.session = Session(self.win.project, self.win.procs)
        self.breakpoints.clear()
        self._refresh_bps()

    def _need_windows(self) -> bool:
        if AVAILABLE:
            return True
        QMessageBox.information(
            self.win, "Live debugging",
            "Live debugging runs on Windows, where the VB program itself runs.\n\n"
            "Install vbdec on that PC (pip install -e .[gui]) and use Debug > Start there.")
        return False

    def _new_debugger(self):
        from ..debugger.win32 import Callbacks

        b = self.bridge
        return create_debugger(Callbacks(
            on_stop=b.stopped.emit, on_running=b.running.emit, on_exit=b.exited.emit,
            on_log=b.log.emit, on_loaded=b.loaded.emit))

    # ---- commands --------------------------------------------------------------------------
    def start_or_continue(self) -> None:
        if self.stopped:
            self.stop_info = None
            self.dbg.resume()
            return
        if self.live or not self.win.project or not self._need_windows():
            return
        path = self.win.project.image.path
        if not path or not os.path.exists(path):
            QMessageBox.warning(self.win, "Start", "Open the program from disk first.")
            return
        args, ok = QInputDialog.getText(self.win, "Start", "Command-line arguments (optional):")
        if not ok:
            return
        self.dbg = self._new_debugger()
        for a in self.breakpoints:
            self.dbg.set_breakpoint(self.session.to_runtime(a))
        self.show_panels()
        self._log(f"Starting {path}")
        self.dbg.start(path, args, cwd=os.path.dirname(path))
        self._update_actions()

    def attach(self) -> None:
        if self.live or not self.win.project or not self._need_windows():
            return
        pid, ok = QInputDialog.getInt(self.win, "Attach", "Process ID of the running program:", 0, 1)
        if not ok:
            return
        self.dbg = self._new_debugger()
        for a in self.breakpoints:
            self.dbg.set_breakpoint(self.session.to_runtime(a))
        self.show_panels()
        self._log(f"Attaching to process {pid}")
        self.dbg.attach(pid)
        self._update_actions()

    def pause(self) -> None:
        if self.live and not self.stopped:
            self.dbg.pause()

    def stop(self) -> None:
        if self.live:
            self.stop_info = None
            self.dbg.stop()

    def step(self) -> None:
        if self.stopped:
            self.stop_info = None
            self.dbg.step_into()

    def step_over(self) -> None:
        """Like Step into, but a call runs to the instruction after it."""
        if not self.stopped:
            return
        nxt = self.session.next_after_call(self.session.to_static(self.stop_info.address))
        self.stop_info = None
        if nxt is None:
            self.dbg.step_into()
        else:
            self.dbg.run_to(self.session.to_runtime(nxt))

    def step_out(self) -> None:
        """Run until the current procedure returns to its caller."""
        if not self.stopped:
            return
        try:
            regs = self.dbg.registers(self.stop_info.thread_id)
        except OSError as exc:
            self._log(f"Cannot read the registers: {exc}")
            return
        ret = self.session.return_address(regs, self.dbg)
        if not ret:
            self.win.statusBar().showMessage("No caller found: use Continue")
            return
        self.stop_info = None
        self.dbg.run_to(ret)

    def run_to_cursor(self) -> None:
        addr = self.win.assembly_cursor_address()
        if self.stopped and addr is not None:
            self.stop_info = None
            self.dbg.run_to(self.session.to_runtime(addr))

    def toggle_breakpoint(self) -> None:
        addr = self.win.assembly_cursor_address()
        if addr is None:
            proc = self.win.current_proc()
            if proc is None or proc.kind != "native":
                self.win.statusBar().showMessage("Select a native procedure or an Assembly line first")
                return
            addr = proc.address
        if addr in self.breakpoints:
            self.breakpoints.discard(addr)
            if self.live:
                self.dbg.remove_breakpoint(self.session.to_runtime(addr))
        else:
            self.breakpoints.add(addr)
            if self.live:
                self.dbg.set_breakpoint(self.session.to_runtime(addr))
        self._refresh_bps()
        self.win.refresh_assembly()

    # ---- events from the debugger ----------------------------------------------------------
    def _log(self, text: str) -> None:
        self.output.appendPlainText(text)

    def _on_loaded(self, base: int) -> None:
        if self.session:
            self.session.set_runtime_base(base)
            if self.session.delta:
                self._log(f"Program loaded at {base:#010x} (relocated by {self.session.delta:#x})")

    def _on_running(self) -> None:
        self.stop_info = None
        self.win.statusBar().showMessage("Running…")
        self._update_actions()

    def _on_exit(self, code: int) -> None:
        self._log(f"Program exited with code {code}")
        self.stop_info = None
        self.dbg = None
        self.win.current_ip = None
        self.win.refresh_assembly()
        self.win.statusBar().showMessage(f"Program exited ({code})")
        self._update_actions()

    def _on_stopped(self, info) -> None:
        self.stop_info = info
        if not self.docks[0].isVisible():
            self.show_panels()
        static = self.session.to_static(info.address)
        where = self.session.label(static)
        self.win.statusBar().showMessage(f"Stopped ({info.reason}) at {where}  {info.detail}")
        self._log(f"Stopped: {info.reason} at {info.address:#010x}  {where}  {info.detail}")
        self.win.current_ip = static
        proc = self.session.proc_at(static)
        if proc:
            self.win.show_procedure(proc)
        self.refresh_views()
        self._update_actions()
        self.win.raise_()
        self.win.activateWindow()

    # ---- panels -------------------------------------------------------------------------------
    def refresh_views(self) -> None:
        if not self.stopped:
            return
        try:
            regs = self.dbg.registers(self.stop_info.thread_id)
        except OSError as exc:
            self._log(f"Cannot read registers: {exc}")
            return
        _fill(self.regs, [[r[0], r[2], r[3], r[1]] for r in self.session.register_rows(regs, self.dbg)])
        proc = self.session.proc_at(self.session.to_static(regs["eip"]))
        if proc:
            rows = self.session.variables(proc, regs, self.dbg)
            _fill(self.locals, [[v.name, v.value, v.vbtype, f"{v.address:08X}"] for v in rows])
            self.docks[0].setWindowTitle(f"Locals - {proc.qualified_name}")
        else:
            _fill(self.locals, [])
            self.docks[0].setWindowTitle("Locals")
        self._stack_rows = self.session.call_stack(regs, self.dbg)
        _fill(self.stack, [[f"{e.address:08X}", e.label] for e in self._stack_rows])
        self._refresh_watches(regs, proc)

    def _refresh_watches(self, regs=None, proc=None) -> None:
        rows = []
        frame = self.session.frame(proc) if (self.session and proc) else None
        for expr in self.watches:
            if not self.stopped or regs is None:
                rows.append([expr, "<not stopped>", "", ""])
                continue
            try:
                r = evaluate(expr, regs, self.dbg, frame)
                rows.append([expr, r.value, r.vbtype, f"{r.address:08X}" if r.address is not None else ""])
            except (WatchError, KeyError) as exc:
                rows.append([expr, f"<{exc}>", "", ""])
        _fill(self.watch, rows)

    def _add_watch(self) -> None:
        expr = self.watch_input.text().strip()
        if expr:
            self.watches.append(expr)
            self.watch_input.clear()
            self.refresh_views() if self.stopped else self._refresh_watches()

    def _remove_watch(self) -> None:
        rows = sorted({i.row() for i in self.watch.selectedIndexes()}, reverse=True)
        for r in rows:
            if r < len(self.watches):
                del self.watches[r]
        self.refresh_views() if self.stopped else self._refresh_watches()

    def _watch_from_locals(self, row: int, _col: int) -> None:
        item = self.locals.item(row, 0)
        if item:
            self.watches.append(item.text())
            self.docks[1].raise_()
            self.refresh_views()

    def _refresh_bps(self) -> None:
        s = self.session
        _fill(self.bp_table, [[f"{a:08X}", s.label(a) if s else ""] for a in sorted(self.breakpoints)])

    def _goto_bp(self, row: int, _col: int) -> None:
        addr = sorted(self.breakpoints)[row]
        proc = self.session.proc_at(addr) if self.session else None
        if proc:
            self.win.show_procedure(proc, focus=addr)

    def _goto_stack(self, row: int, _col: int) -> None:
        e = self._stack_rows[row]
        static = self.session.to_static(e.address)
        proc = self.session.proc_at(static)
        if proc:
            self.win.show_procedure(proc, focus=static)
