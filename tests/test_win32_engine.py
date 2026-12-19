"""The live debugger's Windows engine, on a real 32-bit process (Windows only).

The target is Windows' own 32-bit ``cmd.exe`` (``cmd /c exit 7``): it is started
under the debugger, stopped at its entry point by a breakpoint, stepped once,
then run to its end.
"""
import os
import queue
import struct
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the live debugger needs Windows")

CMD32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "SysWOW64", "cmd.exe")


def test_breakpoint_step_and_exit():
    if not os.path.exists(CMD32):
        pytest.skip("no 32-bit cmd.exe (SysWOW64)")
    from vbdec.debugger.win32 import Callbacks, Win32Debugger

    events: queue.Queue = queue.Queue()
    cb = Callbacks(on_stop=lambda info: events.put(("stop", info)),
                   on_exit=lambda code: events.put(("exit", code)))
    dbg = Win32Debugger(cb)
    dbg.start(CMD32, "/c exit 7", stop_at_entry=True)

    kind, info = events.get(timeout=30)
    assert kind == "stop" and info.reason == "entry"
    # the entry point, from the PE header in the process's memory
    base = dbg.image_base
    assert base and dbg.read(base, 2) == b"MZ"
    pe = base + struct.unpack("<I", dbg.read(base + 0x3C, 4))[0]
    assert dbg.read(pe, 4) == b"PE\0\0"
    entry = base + struct.unpack("<I", dbg.read(pe + 0x28, 4))[0]

    dbg.set_breakpoint(entry)
    dbg.resume()
    kind, info = events.get(timeout=30)
    assert (kind, info.reason, info.address) == ("stop", "breakpoint", entry)
    regs = dbg.registers(info.thread_id)
    assert regs["eip"] == entry and regs["esp"] != 0

    dbg.step_into()
    kind, info = events.get(timeout=30)
    assert kind == "stop" and info.reason == "step" and info.address != entry

    dbg.remove_breakpoint(entry)
    dbg.resume()
    kind, code = events.get(timeout=30)
    while kind == "stop":  # a later loader break: keep going
        dbg.resume()
        kind, code = events.get(timeout=30)
    assert (kind, code) == ("exit", 7)
