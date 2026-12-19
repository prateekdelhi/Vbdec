"""Live debugging of VB programs (Windows only for the engine itself)."""
import sys

AVAILABLE = sys.platform == "win32"


def create_debugger(callbacks):
    if not AVAILABLE:
        raise RuntimeError("Live debugging needs Windows: run vbdec on the PC where the program runs.")
    from .win32 import Win32Debugger

    return Win32Debugger(callbacks)
