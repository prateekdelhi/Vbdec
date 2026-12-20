"""Open a program on a worker thread, so the window keeps responding.

Large programs can take a while: every procedure is decompiled for the Source
and C# tabs, and native code is disassembled to find its string literals. The
worker does all of that without touching any widget and reports what it is
doing; the window shows that in its status bar and takes the finished result.
"""

from __future__ import annotations

import gc
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, Signal


# Above this many procedures the code is decompiled when it is shown, not while opening
# (about 30 ms a procedure: 20,000 procedures would take ten minutes).
LAZY_LIMIT = 3000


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
    lazy: bool = False  # too many procedures to decompile up front: done when each is shown
    warnings: list[str] = field(default_factory=list)  # parts that failed but did not stop the load
    error: Exception | None = None
    seconds: float = 0.0


def object_counts(project) -> dict[str, int]:
    forms = sum(1 for o in project.objects if o.form is not None)
    return {"objects": len(project.objects), "forms": forms}


def native_strings(project, procs, disasm, step: Callable[[int, str], None] | None = None) -> dict[int, set[str]]:
    """String literals used by native procedures: address -> procedures that use it."""
    from ..patch import string_literal

    found: dict[int, set[str]] = {}
    if not (project.is_native and disasm):
        return found
    is_string: dict[int, bool] = {}
    for i, pr in enumerate(procs):
        if step:
            step(i, pr.qualified_name)
        try:
            imms = disasm.flow_refs(pr.address)[1]
        except Exception:  # a procedure that does not decode has no strings to list
            continue
        for va in imms:
            ok = is_string.get(va)
            if ok is None:
                ok = is_string[va] = (disasm.string_at(va) is not None
                                      and string_literal(project.image, va) is not None)
            if ok:
                found.setdefault(va, set()).add(pr.qualified_name)
    return found


def make_converter(project, procs, sources, lazy: bool):
    """The C# translator; for large programs each object is translated when first shown."""
    from ..convert.project import ProjectConverter, decompiled_sources

    try:
        if lazy and sources is not None:
            objs = {o.name: o for o in project.objects}
            return ProjectConverter(project, lambda name: sources.object_code(objs[name]))
        return ProjectConverter(project, decompiled_sources(project, procs, sources))
    except Exception:  # never block loading on the translator
        return None


def load_project(path: str, typelib: str | None = None, report: Callable[[Progress], None] | None = None,
                 cancel: threading.Event | None = None) -> LoadResult:
    """Everything the window needs about a program; no Qt widgets are touched."""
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
        res.procs = procs = collect_procedures(
            p, lambda done, total: say("Finding procedures in native code", done, total))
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
        res.lazy = len(procs) > LAZY_LIMIT
        if res.sources is not None and not res.lazy:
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
        res.cs_conv = make_converter(p, procs, res.sources, res.lazy)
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
        gc.disable()  # see _TaskWorker.run
        try:
            res = load_project(self.path, self.typelib, self._report, self.cancel)
        except Cancelled:
            res = None
        finally:
            gc.freeze()  # what the job made stays out of later collections
            gc.enable()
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


def settle_memory() -> None:
    """Keep what is loaded out of later garbage collections: a large program has millions
    of objects, and walking them all would pause the window for seconds each time."""
    gc.freeze()


class _TaskWorker(QObject):
    progress = Signal(object)  # Progress
    finished = Signal(object)  # (ok, result or exception); None when cancelled

    def __init__(self, fn: Callable):
        super().__init__()
        self.fn = fn
        self.cancel = threading.Event()
        self._last = 0.0

    def say(self, stage: str, done: int = 0, total: int = 0, detail: str = "") -> None:
        """Called by the task: reports progress and stops it when Cancel was pressed."""
        if self.cancel.is_set():
            raise Cancelled()
        now = time.monotonic()
        if done == 0 or now - self._last >= 0.05:
            self._last = now
            self.progress.emit(Progress(stage, done, total, detail))

    def run(self) -> None:
        # Jobs make millions of small objects; Python's full garbage collection would walk
        # them all every few seconds and stop the window meanwhile.  None of them form
        # cycles, so collection waits until the job is done (see :func:`settle_memory`).
        gc.disable()
        try:
            out = (True, self.fn(self.say))
        except Cancelled:
            out = None
        except Exception as exc:  # shown to the user by the window
            out = (False, exc)
        finally:
            gc.freeze()  # what the job made stays out of later collections
            gc.enable()
        self.finished.emit(out)


class BackgroundTask(QObject):
    """Runs one long job (building the search index, searching …) on its own thread.

    ``start(fn)`` calls ``fn(say)`` on the worker thread; ``fn`` must not touch widgets
    and calls ``say(stage, done, total, detail)`` now and then.  ``finished`` gets
    ``(True, result)``, ``(False, exception)`` or ``None`` when cancelled.
    """

    progress = Signal(object)
    finished = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread: QThread | None = None
        self._worker: _TaskWorker | None = None

    @property
    def busy(self) -> bool:
        return self._thread is not None

    def start(self, fn: Callable) -> None:
        assert not self.busy
        th = QThread()
        wk = _TaskWorker(fn)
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
        if self._thread is not None:
            self.cancel()
            self._thread.quit()
            self._thread.wait()

    def _done(self, out) -> None:
        th = self._thread
        self._thread = self._worker = None
        if th is not None:
            th.quit()
            th.wait()
            th.deleteLater()
        self.finished.emit(out)
