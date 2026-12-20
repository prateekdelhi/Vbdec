"""The live debugger on a real VB6 program (Windows only): UUID2.exe from the samples.

A breakpoint on Form_Load, Step over, Step out, a breakpoint on a function the
form calls (isRegKey) and its parameter's value, then Stop. This is the same
sequence as Debug > Start, F10, Shift+F11 and F9 in the window.
"""
import queue
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the live debugger needs Windows")

UUID2 = Path(__file__).parent / "samples" / "UUID2.exe"


def _next_stop(events, dbg, want=("breakpoint", "step")):
    """The next stop of the kinds wanted; loader breaks on the way are resumed."""
    for _ in range(20):
        kind, info = events.get(timeout=60)
        assert kind == "stop", (kind, info)
        if info.reason in want:
            return info
        dbg.resume()
    raise AssertionError("no stop")


def test_vb6_breakpoints_steps_and_locals():
    from vbdec.debugger.session import Session
    from vbdec.debugger.win32 import Callbacks, Win32Debugger
    from vbdec.vb6.procedures import collect_procedures
    from vbdec.vb6.project import open_file

    project = open_file(str(UUID2))
    procs = collect_procedures(project)
    by_name = {p.qualified_name: p for p in procs}
    load, is_reg = by_name["frmUUID2.Form_Load"], by_name["frmUUID2.isRegKey"]
    session = Session(project, procs)

    events: queue.Queue = queue.Queue()
    dbg = Win32Debugger(Callbacks(on_stop=lambda i: events.put(("stop", i)),
                                  on_exit=lambda c: events.put(("exit", c)),
                                  on_loaded=session.set_runtime_base))
    dbg.set_breakpoint(session.to_runtime(load.address))
    dbg.start(str(UUID2), "", cwd=str(UUID2.parent))
    try:
        info = _next_stop(events, dbg, ("breakpoint",))
        assert session.proc_at(session.to_static(info.address)) is load

        # Step over until a call has been stepped over: we stay in Form_Load
        stepped_call = False
        for _ in range(60):
            here = session.to_static(info.address)
            nxt = session.next_after_call(here)
            if nxt is None:
                dbg.step_into()
            else:
                dbg.run_to(session.to_runtime(nxt))
            info = _next_stop(events, dbg)
            assert session.proc_at(session.to_static(info.address)) is load
            if nxt is not None:
                assert session.to_static(info.address) == nxt
                stepped_call = True
                break
        assert stepped_call

        # a breakpoint on the function Form_Load calls; its parameter holds the registry path
        dbg.set_breakpoint(session.to_runtime(is_reg.address))
        dbg.resume()
        info = _next_stop(events, dbg, ("breakpoint",))
        assert session.proc_at(session.to_static(info.address)) is is_reg
        # past the prologue, so the frame is set up
        for _ in range(12):
            dbg.step_into()
            info = _next_stop(events, dbg)
        regs = dbg.registers(info.thread_id)
        values = " ".join(f"{v.name}={v.value}" for v in session.variables(is_reg, regs, dbg))
        assert "UUID2" in values, values
        stack = session.call_stack(regs, dbg)
        assert any("Form_Load" in e.label for e in stack[1:]), [e.label for e in stack]

        # Step out returns into Form_Load, after the call
        ret = session.return_address(regs, dbg)
        dbg.remove_breakpoint(session.to_runtime(is_reg.address))
        dbg.run_to(ret)
        info = _next_stop(events, dbg)
        assert session.proc_at(session.to_static(info.address)) is load
    finally:
        dbg.stop()
        for _ in range(20):
            kind, _info = events.get(timeout=60)
            if kind == "exit":
                break
            dbg.resume()
