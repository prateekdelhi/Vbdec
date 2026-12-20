"""Open a program on a worker thread, so the window keeps responding.

Large programs can take a while: every procedure is decompiled for the Source
and C# tabs, and native code is disassembled to find its string literals. The
worker does all of that without touching any widget and reports what it is
doing; the window shows that in its status bar and takes the finished result.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, Signal


class Cancelled(Exception):
    """The user stopped the load."""


@dataclass
class Progress:
    stage: str  # what is being done now
    done: int = 0  # items finished in this stage
    total: int = 0  # 0 = unknown (busy bar)
    detail: str = ""  # the item being worked on
    counts: dict[str, int] = field(default_factory=dict)  # forms, objects, procedures …


@dataclass
class LoadResult:
    path: str
    project: Any = None
    procs: list = field(default_factory=list)
    disasm: Any = None
    protection: Any = None
    protection_text: str = ""
    summary: str = ""
    calls: Any = None
    sources: Any = None
    cs_conv: Any = None
    strings: dict[int, set[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)  # parts that failed but did not stop the load
    error: Exception | None = None
    seconds: float = 0.0


def object_counts(project) -> dict[str, int]:
    forms = sum(1 for o in project.objects if o.form is not None)
    return {"objects": len(project.objects), "forms": forms}


def native_strings(project, procs, disasm, step: Callable[[int, str], None] | None = None) -> dict[int, set[str]]:
    """String literals used by native procedures: address -> procedures that use it."""
    from ..patch import string_literal
    from ..pe import PEError

    found: dict[int, set[str]] = {}
    if not (project.is_native and disasm):
        return found
    for i, pr in enumerate(procs):
        if step:
            step(i, pr.qualified_name)
        try:
            lines = disasm.procedure(pr.address)
        except PEError:
            continue
        for ln in lines:
            if ln.comment[:1] not in ("'", '"'):
                continue
            for m in re.finditer(r"0x([0-9a-f]{6,8})", ln.operands):
                va = int(m.group(1), 16)
                if string_literal(project.image, va) is not None:
                    found.setdefault(va, set()).add(pr.qualified_name)
    return found


def load_project(path: str, typelib: str | None = None, report: Callable[[Progress], None] | None = None,
                 cancel: threading.Event | None = None) -> LoadResult:
    """Everything the window needs about a program; no Qt widgets are touched."""
    from ..convert.project import ProjectConverter, decompiled_sources
    from ..disasm import Disassembler
    from ..packers import detect
    from ..report import format_text
    from ..vb6.members import MemberTables
    from ..vb6.objcalls import ObjectCallResolver
    from ..vb6.procedures import collect_procedures
    from ..vb6.project import open_file
    from ..vb6.source import SourceBuilder

    start = time.monotonic()
    res = LoadResult(path=path)
    counts: dict[str, int] = {}

    def say(stage: str, done: int = 0, total: int = 0, detail: str = "") -> None:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if report:
            report(Progress(stage, done, total, detail, dict(counts)))

    try:
        say("Reading the program")
        p = open_file(path)
        res.project = p
        counts.update(object_counts(p))
        say("Finding procedures")
        res.procs = procs = collect_procedures(p)
        counts["procedures"] = len(procs)
        res.disasm = Disassembler(p.image) if p.is_native else None
        say("Checking for packers")
        try:
            res.protection = detect(p.image, p)
            res.protection_text = "\n\nProtection\n" + res.protection.text()
        except Exception as exc:  # detection is extra information
            res.protection_text = f"\n\nProtection: not checked ({exc})"
        res.summary = format_text(p)
        say("Naming object calls")
        try:
            tables = MemberTables.builtin()
            if typelib:
                tables.add_typelib(typelib)
            res.calls = ObjectCallResolver(p, procs, tables)
        except Exception as exc:  # naming is a help, never a reason to fail loading
            res.warnings.append(f"Object calls are not named: {exc}")
        try:
            res.sources = SourceBuilder(p, procs, resolver=res.calls)
        except Exception as exc:
            res.warnings.append(f"Procedures are not decompiled: {exc}")
        if res.sources is not None:
            failed = 0
            for i, pr in enumerate(procs):
                say("Decompiling", i, len(procs), pr.qualified_name)
                try:
                    res.sources.raw_procedure(pr)  # cached for the Source and C# tabs
                except Cancelled:
                    raise
                except Exception:
                    failed += 1
            counts["decompiled"] = len(procs) - failed
        if p.is_native:
            res.strings = native_strings(p, procs, res.disasm,
                                         lambda i, name: say("Finding string literals", i, len(procs), name))
        say("Translating to C#", 0, 0)
        try:
            res.cs_conv = ProjectConverter(p, decompiled_sources(p, procs, res.sources))
        except Exception:  # never block loading on the translator
            res.cs_conv = None
    except Cancelled:
        raise
    except Exception as exc:
        res.error = exc
    res.seconds = time.monotonic() - start
    return res


class _Worker(QObject):
    progress = Signal(object)  # Progress
    finished = Signal(object)  # LoadResult, or None when cancelled

    def __init__(self, path: str, typelib: str | None):
        super().__init__()
        self.path = path
        self.typelib = typelib
        self.cancel = threading.Event()
        self._last = 0.0

    def _report(self, pr: Progress) -> None:
        # at most ~20 updates a second, but always the first item of a stage
        now = time.monotonic()
        if pr.done == 0 or now - self._last >= 0.05:
            self._last = now
            self.progress.emit(pr)

    def run(self) -> None:
        try:
            res = load_project(self.path, self.typelib, self._report, self.cancel)
        except Cancelled:
            res = None
        self.finished.emit(res)


class ProjectLoader(QObject):
    """Runs one load at a time on its own thread."""

    progress = Signal(object)
    finished = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread: QThread | None = None
        self._worker: _Worker | None = None

    @property
    def busy(self) -> bool:
        return self._thread is not None

    def start(self, path: str, typelib: str | None = None) -> None:
        assert not self.busy
        th = QThread()
        wk = _Worker(path, typelib)
        wk.moveToThread(th)
        th.started.connect(wk.run)
        wk.progress.connect(self.progress)
        wk.finished.connect(self._done)
        self._thread, self._worker = th, wk
        th.start()

    def cancel(self) -> None:
        if self._worker is not None:
            self._worker.cancel.set()

    def wait(self) -> None:
        """Stop and wait (used when the window closes)."""
        if self._thread is not None:
            self.cancel()
            self._thread.quit()
            self._thread.wait()

    def _done(self, res) -> None:
        th = self._thread
        self._thread = self._worker = None
        if th is not None:
            th.quit()
            th.wait()
            th.deleteLater()
        self.finished.emit(res)
