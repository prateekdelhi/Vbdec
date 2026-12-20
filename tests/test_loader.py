"""Opening a program off the GUI thread: stages, progress and cancelling."""

import os
import threading

import pytest

pytest.importorskip("PySide6")

from vbdec.gui.loader import Cancelled, load_project  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")


def test_load_reports_progress():
    seen = []
    res = load_project(os.path.join(SAMPLES, "PassGen.exe"), report=seen.append)
    assert res.error is None and res.project is not None
    stages = [p.stage for p in seen]
    for want in ["Reading the program", "Finding procedures", "Decompiling", "Translating to C#"]:
        assert want in stages, want
    dec = [p for p in seen if p.stage == "Decompiling"]
    assert dec[-1].total == len(res.procs) and dec[-1].counts["forms"] >= 1
    assert res.sources is not None and res.cs_conv is not None
    assert len(res.sources._cache) == len(res.procs)  # all decompiled up front


def test_load_can_be_cancelled():
    stop = threading.Event()

    def report(p):
        if p.stage == "Decompiling":
            stop.set()

    with pytest.raises(Cancelled):
        load_project(os.path.join(SAMPLES, "PassGen.exe"), report=report, cancel=stop)


def test_load_error_is_returned():
    res = load_project(os.path.join(SAMPLES, "README.md"))
    assert res.error is not None
