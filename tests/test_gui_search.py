"""Search menu in the window: the index is built and searched on a worker thread."""
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from vbdec.gui import xrefpanel  # noqa: E402
from vbdec.gui.app import MainWindow  # noqa: E402
from vbdec.xrefs import XrefIndex  # noqa: E402

SAMPLES = Path(__file__).parent / "samples"


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def wait(app, cond, seconds=60):
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, "timed out"
        app.processEvents()
        time.sleep(0.01)


def opened(app, name):
    w = MainWindow()
    w.load(str(SAMPLES / name))
    wait(app, lambda: not w.loader.busy and w.project is not None)
    return w


def run_search(app, w, monkeypatch, query, scopes=("names", "strings", "code", "source"), mode=0):
    def fake_exec(dlg):
        dlg.query.setText(query)
        dlg.mode.setCurrentIndex(mode)
        for s, box in dlg.scopes.items():
            box.setChecked(s in scopes)
        return QtWidgets.QDialog.DialogCode.Accepted

    monkeypatch.setattr(xrefpanel.SearchDialog, "exec", fake_exec)
    w.xrefs.view.clear()
    w.xrefs.search_dialog()
    wait(app, lambda: not w.task.busy and w.xrefs.view.topLevelItemCount() > 0)
    return w.xrefs.heading.text()


def test_search_runs_in_background(app, monkeypatch):
    w = opened(app, "PassGen.exe")
    assert w.xrefs.index is None
    title = run_search(app, w, monkeypatch, "clipboard")
    assert w.xrefs.ready(need_source=True)
    assert "results for 'clipboard'" in title
    scopes = {w.xrefs.view.topLevelItem(i).text(0) for i in range(w.xrefs.view.topLevelItemCount())}
    assert {"strings", "code", "source"} <= scopes
    # names alone need no index; bytes search works without one too
    w.xrefs.index = None
    assert "results" in run_search(app, w, monkeypatch, "cmdCopy", scopes=("names",))
    assert w.xrefs.index is None
    assert "results" in run_search(app, w, monkeypatch, "55 8B EC", mode=2)
    # references to a procedure from the tree
    w.xrefs.view.clear()
    w.xrefs.refs_from_current()  # nothing shown yet: no crash
    pr = next(p for p in w.procs if p.qualified_name == "frmPassGen.cmdCopy_Click")
    w.show_procedure(pr)
    w.xrefs.refs_from_current()
    wait(app, lambda: not w.task.busy and w.xrefs.view.topLevelItemCount() > 0)
    assert "uses" in w.xrefs.heading.text()
    w.close()


def test_index_build_can_be_cancelled(app, monkeypatch):
    w = opened(app, "PassGen.exe")
    slow = XrefIndex.build

    def build(self, progress=None):
        def step(i, n):
            time.sleep(0.05)
            progress(i, n)
        return slow(self, step)

    monkeypatch.setattr(XrefIndex, "build", build)
    got = []
    w.xrefs.with_index(got.append)
    assert w.task.busy
    w._cancel_load()
    wait(app, lambda: not w.task.busy)
    assert not got and not w.xrefs.ready()
    w.close()


def test_tree_filter(app):
    w = opened(app, "PassGen.exe")
    w._apply_filter("cmdcopy")
    shown = [label for item, label, _o in w._filter_rows if not item.isHidden()]
    assert "cmdcopy_click" in shown and "cmdcopy : vb.commandbutton" in shown
    # only matches, and the form that holds the matching button
    assert all("cmdcopy" in s for s in shown if s != "frmpassgen : vb.form")
    w._apply_filter("")
    assert all(not item.isHidden() for item, _l, _o in w._filter_rows)
    w.close()
