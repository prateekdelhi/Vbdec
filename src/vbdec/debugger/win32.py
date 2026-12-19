"""Windows debug engine for 32-bit VB programs (ctypes over the Win32 debug API).

Works from 32-bit Python and from 64-bit Python (WOW64 thread contexts).

The debug loop runs on its own thread, because Windows only delivers debug
events to the thread that started or attached to the process. The UI talks to
it through thread-safe calls; memory and register reads are allowed whenever
the target is stopped.
"""
from __future__ import annotations

import ctypes
import queue
import struct
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Callable

if sys.platform != "win32":  # pragma: no cover - import guard
    raise ImportError("the live debugger needs Windows")

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
IS_64BIT_PYTHON = ctypes.sizeof(ctypes.c_void_p) == 8

# ---- constants -----------------------------------------------------------------
DEBUG_ONLY_THIS_PROCESS = 0x2
CREATE_NEW_CONSOLE = 0x10
INFINITE = 0xFFFFFFFF
DBG_CONTINUE = 0x00010002
DBG_EXCEPTION_NOT_HANDLED = 0x80010001

EXCEPTION_DEBUG_EVENT = 1
CREATE_THREAD_DEBUG_EVENT = 2
CREATE_PROCESS_DEBUG_EVENT = 3
EXIT_THREAD_DEBUG_EVENT = 4
EXIT_PROCESS_DEBUG_EVENT = 5
LOAD_DLL_DEBUG_EVENT = 6
UNLOAD_DLL_DEBUG_EVENT = 7
OUTPUT_DEBUG_STRING_EVENT = 8

EXCEPTION_BREAKPOINT = 0x80000003
EXCEPTION_SINGLE_STEP = 0x80000004
STATUS_WX86_BREAKPOINT = 0x4000001F
STATUS_WX86_SINGLE_STEP = 0x4000001E
BREAKPOINT_CODES = (EXCEPTION_BREAKPOINT, STATUS_WX86_BREAKPOINT)
SINGLE_STEP_CODES = (EXCEPTION_SINGLE_STEP, STATUS_WX86_SINGLE_STEP)

CONTEXT_I386_FULL = 0x10007  # CONTEXT_i386 | CONTROL | INTEGER | SEGMENTS
TRAP_FLAG = 0x100


# ---- structures (native layout of the debugger process) --------------------------
class FLOATING_SAVE_AREA(ctypes.Structure):
    _fields_ = [("ControlWord", wintypes.DWORD), ("StatusWord", wintypes.DWORD),
                ("TagWord", wintypes.DWORD), ("ErrorOffset", wintypes.DWORD),
                ("ErrorSelector", wintypes.DWORD), ("DataOffset", wintypes.DWORD),
                ("DataSelector", wintypes.DWORD), ("RegisterArea", ctypes.c_byte * 80),
                ("Cr0NpxState", wintypes.DWORD)]


class CONTEXT32(ctypes.Structure):
    """x86 CONTEXT, identical to WOW64_CONTEXT."""

    _fields_ = [("ContextFlags", wintypes.DWORD),
                ("Dr0", wintypes.DWORD), ("Dr1", wintypes.DWORD), ("Dr2", wintypes.DWORD),
                ("Dr3", wintypes.DWORD), ("Dr6", wintypes.DWORD), ("Dr7", wintypes.DWORD),
                ("FloatSave", FLOATING_SAVE_AREA),
                ("SegGs", wintypes.DWORD), ("SegFs", wintypes.DWORD),
                ("SegEs", wintypes.DWORD), ("SegDs", wintypes.DWORD),
                ("Edi", wintypes.DWORD), ("Esi", wintypes.DWORD), ("Ebx", wintypes.DWORD),
                ("Edx", wintypes.DWORD), ("Ecx", wintypes.DWORD), ("Eax", wintypes.DWORD),
                ("Ebp", wintypes.DWORD), ("Eip", wintypes.DWORD), ("SegCs", wintypes.DWORD),
                ("EFlags", wintypes.DWORD), ("Esp", wintypes.DWORD), ("SegSs", wintypes.DWORD),
                ("ExtendedRegisters", ctypes.c_byte * 512)]


ULONG_PTR = ctypes.c_size_t


class EXCEPTION_RECORD(ctypes.Structure):
    pass


EXCEPTION_RECORD._fields_ = [
    ("ExceptionCode", wintypes.DWORD), ("ExceptionFlags", wintypes.DWORD),
    ("ExceptionRecord", ctypes.c_void_p), ("ExceptionAddress", ctypes.c_void_p),
    ("NumberParameters", wintypes.DWORD), ("ExceptionInformation", ULONG_PTR * 15),
]


class EXCEPTION_DEBUG_INFO(ctypes.Structure):
    _fields_ = [("ExceptionRecord", EXCEPTION_RECORD), ("dwFirstChance", wintypes.DWORD)]


class CREATE_THREAD_DEBUG_INFO(ctypes.Structure):
    _fields_ = [("hThread", wintypes.HANDLE), ("lpThreadLocalBase", ctypes.c_void_p),
                ("lpStartAddress", ctypes.c_void_p)]


class CREATE_PROCESS_DEBUG_INFO(ctypes.Structure):
    _fields_ = [("hFile", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
                ("hThread", wintypes.HANDLE), ("lpBaseOfImage", ctypes.c_void_p),
                ("dwDebugInfoFileOffset", wintypes.DWORD), ("nDebugInfoSize", wintypes.DWORD),
                ("lpThreadLocalBase", ctypes.c_void_p), ("lpStartAddress", ctypes.c_void_p),
                ("lpImageName", ctypes.c_void_p), ("fUnicode", wintypes.WORD)]


class EXIT_PROCESS_DEBUG_INFO(ctypes.Structure):
    _fields_ = [("dwExitCode", wintypes.DWORD)]


class LOAD_DLL_DEBUG_INFO(ctypes.Structure):
    _fields_ = [("hFile", wintypes.HANDLE), ("lpBaseOfDll", ctypes.c_void_p),
                ("dwDebugInfoFileOffset", wintypes.DWORD), ("nDebugInfoSize", wintypes.DWORD),
                ("lpImageName", ctypes.c_void_p), ("fUnicode", wintypes.WORD)]


class OUTPUT_DEBUG_STRING_INFO(ctypes.Structure):
    _fields_ = [("lpDebugStringData", ctypes.c_void_p), ("fUnicode", wintypes.WORD),
                ("nDebugStringLength", wintypes.WORD)]


class _DEBUG_EVENT_UNION(ctypes.Union):
    _fields_ = [("Exception", EXCEPTION_DEBUG_INFO), ("CreateThread", CREATE_THREAD_DEBUG_INFO),
                ("CreateProcessInfo", CREATE_PROCESS_DEBUG_INFO),
                ("ExitProcess", EXIT_PROCESS_DEBUG_INFO), ("LoadDll", LOAD_DLL_DEBUG_INFO),
                ("DebugString", OUTPUT_DEBUG_STRING_INFO), ("_pad", ctypes.c_byte * 160)]


class DEBUG_EVENT(ctypes.Structure):
    _fields_ = [("dwDebugEventCode", wintypes.DWORD), ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD), ("u", _DEBUG_EVENT_UNION)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD), ("dwXSize", wintypes.DWORD),
                ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD),
                ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def _proto(name, res, *args):
    fn = getattr(kernel32, name)
    fn.restype = res
    fn.argtypes = list(args)
    return fn


CreateProcessW = _proto("CreateProcessW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR,
                        ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
                        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(STARTUPINFOW),
                        ctypes.POINTER(PROCESS_INFORMATION))
DebugActiveProcess = _proto("DebugActiveProcess", wintypes.BOOL, wintypes.DWORD)
DebugActiveProcessStop = _proto("DebugActiveProcessStop", wintypes.BOOL, wintypes.DWORD)
DebugSetProcessKillOnExit = _proto("DebugSetProcessKillOnExit", wintypes.BOOL, wintypes.BOOL)
DebugBreakProcess = _proto("DebugBreakProcess", wintypes.BOOL, wintypes.HANDLE)
WaitForDebugEvent = _proto("WaitForDebugEvent", wintypes.BOOL, ctypes.POINTER(DEBUG_EVENT), wintypes.DWORD)
ContinueDebugEvent = _proto("ContinueDebugEvent", wintypes.BOOL, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD)
ReadProcessMemory = _proto("ReadProcessMemory", wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p,
                           ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
WriteProcessMemory = _proto("WriteProcessMemory", wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p,
                            ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
FlushInstructionCache = _proto("FlushInstructionCache", wintypes.BOOL, wintypes.HANDLE,
                               ctypes.c_void_p, ctypes.c_size_t)
TerminateProcess = _proto("TerminateProcess", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
CloseHandle = _proto("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
if IS_64BIT_PYTHON:
    _GetCtx = _proto("Wow64GetThreadContext", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(CONTEXT32))
    _SetCtx = _proto("Wow64SetThreadContext", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(CONTEXT32))
else:
    _GetCtx = _proto("GetThreadContext", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(CONTEXT32))
    _SetCtx = _proto("SetThreadContext", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(CONTEXT32))


def _check(ok, what: str):
    if not ok:
        raise OSError(ctypes.get_last_error(), f"{what} failed (Windows error {ctypes.get_last_error()})")
    return ok


REG_NAMES = ("eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp", "eip", "eflags")


@dataclass
class StopInfo:
    thread_id: int
    address: int
    reason: str  # "breakpoint", "step", "pause", "exception", "entry"
    detail: str = ""


@dataclass
class Callbacks:
    on_stop: Callable[[StopInfo], None] = lambda info: None
    on_running: Callable[[], None] = lambda: None
    on_exit: Callable[[int], None] = lambda code: None
    on_log: Callable[[str], None] = lambda text: None
    on_loaded: Callable[[int], None] = lambda image_base: None


@dataclass
class _Bp:
    address: int
    original: int
    temporary: bool = False
    enabled: bool = True


class Win32Debugger:
    """Start or attach to a 32-bit process and debug it."""

    def __init__(self, callbacks: Callbacks | None = None):
        self.cb = callbacks or Callbacks()
        self.h_process = None
        self.pid = 0
        self.threads: dict[int, int] = {}
        self.image_base = 0
        self.stopped_thread: int | None = None
        self.main_thread: int | None = None
        self._bps: dict[int, _Bp] = {}
        self._pending: set[int] = set()  # breakpoints requested before the process exists
        self._commands: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._rearm: dict[int, int] = {}  # thread -> breakpoint address to restore after a step
        self._user_step: set[int] = set()
        self._initial_break_seen = False
        self._pause_requested = False
        self.running = False
        self._lock = threading.RLock()

    # ---- public API (any thread) --------------------------------------------------
    def start(self, path: str, args: str = "", cwd: str | None = None, stop_at_entry: bool = False) -> None:
        self._stop_at_entry = stop_at_entry
        self._thread = threading.Thread(target=self._run_start, args=(path, args, cwd), daemon=True)
        self._thread.start()

    def attach(self, pid: int) -> None:
        self._stop_at_entry = False
        self._thread = threading.Thread(target=self._run_attach, args=(pid,), daemon=True)
        self._thread.start()

    def set_breakpoint(self, address: int, temporary: bool = False) -> None:
        with self._lock:
            if self.h_process is None:
                self._pending.add(address)
                return
            self._insert(address, temporary)

    def remove_breakpoint(self, address: int) -> None:
        with self._lock:
            self._pending.discard(address)
            bp = self._bps.pop(address, None)
            if bp and self.h_process is not None:
                self._write(address, bytes([bp.original]))

    def breakpoints(self) -> list[int]:
        with self._lock:
            return sorted({a for a, b in self._bps.items() if not b.temporary} | self._pending)

    def resume(self) -> None:
        self._commands.put(("go", None))

    def step_into(self) -> None:
        self._commands.put(("step", None))

    def run_to(self, address: int) -> None:
        self.set_breakpoint(address, temporary=True)
        self.resume()

    def pause(self) -> None:
        if self.h_process is not None and self.running:
            self._pause_requested = True
            _check(DebugBreakProcess(self.h_process), "DebugBreakProcess")

    def stop(self) -> None:
        if self.h_process is not None:
            TerminateProcess(self.h_process, 1)
        self._commands.put(("go", None))

    def detach(self) -> None:
        self._commands.put(("detach", None))

    # ---- memory and registers (while stopped) -------------------------------------
    def read(self, address: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        if not ReadProcessMemory(self.h_process, ctypes.c_void_p(address), buf, size, ctypes.byref(got)) \
                or got.value != size:
            raise OSError(f"cannot read {size} bytes at {address:#010x}")
        data = bytearray(buf.raw)
        with self._lock:  # hide our int3 bytes from the caller
            for a, bp in self._bps.items():
                if address <= a < address + size:
                    data[a - address] = bp.original
        return bytes(data)

    def registers(self, thread_id: int | None = None) -> dict[str, int]:
        ctx = self._context(thread_id or self.stopped_thread)
        return {
            "eax": ctx.Eax, "ebx": ctx.Ebx, "ecx": ctx.Ecx, "edx": ctx.Edx, "esi": ctx.Esi,
            "edi": ctx.Edi, "ebp": ctx.Ebp, "esp": ctx.Esp, "eip": ctx.Eip, "eflags": ctx.EFlags,
        }

    # ---- internals ----------------------------------------------------------------
    def _context(self, tid: int | None) -> CONTEXT32:
        if tid is None or tid not in self.threads:
            raise OSError("no stopped thread")
        ctx = CONTEXT32()
        ctx.ContextFlags = CONTEXT_I386_FULL
        _check(_GetCtx(self.threads[tid], ctypes.byref(ctx)), "GetThreadContext")
        return ctx

    def _set_context(self, tid: int, ctx: CONTEXT32) -> None:
        _check(_SetCtx(self.threads[tid], ctypes.byref(ctx)), "SetThreadContext")

    def _raw_read(self, address: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        _check(ReadProcessMemory(self.h_process, ctypes.c_void_p(address), buf, size, ctypes.byref(got)),
               f"ReadProcessMemory {address:#x}")
        return buf.raw

    def _write(self, address: int, data: bytes) -> None:
        got = ctypes.c_size_t(0)
        _check(WriteProcessMemory(self.h_process, ctypes.c_void_p(address), data, len(data), ctypes.byref(got)),
               f"WriteProcessMemory {address:#x}")
        FlushInstructionCache(self.h_process, ctypes.c_void_p(address), len(data))

    def _insert(self, address: int, temporary: bool) -> None:
        if address in self._bps:
            self._bps[address].temporary &= temporary
            return
        original = self._raw_read(address, 1)[0]
        self._write(address, b"\xcc")
        self._bps[address] = _Bp(address, original, temporary)

    def _run_start(self, path: str, args: str, cwd: str | None) -> None:
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        pi = PROCESS_INFORMATION()
        cmd = ctypes.create_unicode_buffer(f'"{path}" {args}'.strip())
        try:
            _check(CreateProcessW(path, cmd, None, None, False, DEBUG_ONLY_THIS_PROCESS, None, cwd,
                                  ctypes.byref(si), ctypes.byref(pi)), "CreateProcess")
        except OSError as exc:
            self.cb.on_log(f"Cannot start {path}: {exc}")
            self.cb.on_exit(-1)
            return
        CloseHandle(pi.hThread)
        CloseHandle(pi.hProcess)
        self._loop()

    def _run_attach(self, pid: int) -> None:
        try:
            _check(DebugActiveProcess(pid), "DebugActiveProcess")
            DebugSetProcessKillOnExit(False)
        except OSError as exc:
            self.cb.on_log(f"Cannot attach to process {pid}: {exc}")
            self.cb.on_exit(-1)
            return
        self._loop()

    def _stop_and_wait(self, info: StopInfo) -> str:
        """Report a stop, then block until the UI says what to do next."""
        self.running = False
        self.stopped_thread = info.thread_id
        self.cb.on_stop(info)
        cmd, _arg = self._commands.get()
        if cmd == "step":
            self._user_step.add(info.thread_id)
            ctx = self._context(info.thread_id)
            ctx.EFlags |= TRAP_FLAG
            self._set_context(info.thread_id, ctx)
        self.running = True
        self.cb.on_running()
        return cmd

    def _on_breakpoint(self, ev: DEBUG_EVENT) -> int:
        tid = ev.dwThreadId
        addr = ev.u.Exception.ExceptionRecord.ExceptionAddress or 0
        with self._lock:
            bp = self._bps.get(addr)
        if bp is None:
            if not self._initial_break_seen:  # the loader's own break at startup
                self._initial_break_seen = True
                if self._stop_at_entry:
                    return self._after(self._stop_and_wait(StopInfo(tid, addr, "entry")))
                return DBG_CONTINUE
            if self._pause_requested:
                # DebugBreakProcess breaks in a helper thread: show the main thread instead.
                self._pause_requested = False
                main = self.main_thread if self.main_thread in self.threads else tid
                eip = self._context(main).Eip
                return self._after(self._stop_and_wait(StopInfo(main, eip, "pause")))
            return DBG_CONTINUE  # an int3 compiled into the program, or DebugBreak
        # Our breakpoint: rewind EIP, restore the byte, step once, then re-arm.
        ctx = self._context(tid)
        ctx.Eip = addr
        self._set_context(tid, ctx)
        with self._lock:
            self._write(addr, bytes([bp.original]))
            if bp.temporary:
                del self._bps[addr]
            else:
                self._rearm[tid] = addr
                ctx.EFlags |= TRAP_FLAG
                self._set_context(tid, ctx)
        return self._after(self._stop_and_wait(StopInfo(tid, addr, "breakpoint")))

    def _on_single_step(self, ev: DEBUG_EVENT) -> int:
        tid = ev.dwThreadId
        addr = self._rearm.pop(tid, None)
        if addr is not None:
            with self._lock:
                if addr in self._bps:
                    self._write(addr, b"\xcc")
        if tid in self._user_step:
            self._user_step.discard(tid)
            eip = self._context(tid).Eip
            return self._after(self._stop_and_wait(StopInfo(tid, eip, "step")))
        return DBG_CONTINUE

    def _after(self, cmd: str) -> int:
        if cmd == "detach":
            self._detach = True
        return DBG_CONTINUE

    def _loop(self) -> None:
        ev = DEBUG_EVENT()
        self._detach = False
        self.running = True
        self.cb.on_running()
        while True:
            if not WaitForDebugEvent(ctypes.byref(ev), 200):
                if self._detach:
                    break
                continue
            status = DBG_CONTINUE
            code = ev.dwDebugEventCode
            if code == CREATE_PROCESS_DEBUG_EVENT:
                info = ev.u.CreateProcessInfo
                self.h_process = info.hProcess
                self.pid = ev.dwProcessId
                self.threads[ev.dwThreadId] = info.hThread
                self.main_thread = ev.dwThreadId
                self.image_base = info.lpBaseOfImage or 0
                if info.hFile:
                    CloseHandle(info.hFile)
                self.cb.on_loaded(self.image_base)
                with self._lock:
                    for a in sorted(self._pending):
                        try:
                            self._insert(a, False)
                        except OSError as exc:
                            self.cb.on_log(f"Breakpoint at {a:#010x} not set: {exc}")
                    self._pending.clear()
            elif code == CREATE_THREAD_DEBUG_EVENT:
                self.threads[ev.dwThreadId] = ev.u.CreateThread.hThread
            elif code == EXIT_THREAD_DEBUG_EVENT:
                self.threads.pop(ev.dwThreadId, None)
            elif code == LOAD_DLL_DEBUG_EVENT:
                if ev.u.LoadDll.hFile:
                    CloseHandle(ev.u.LoadDll.hFile)
            elif code == OUTPUT_DEBUG_STRING_EVENT:
                ds = ev.u.DebugString
                try:
                    raw = self._raw_read(ds.lpDebugStringData, ds.nDebugStringLength * (2 if ds.fUnicode else 1))
                    text = raw.decode("utf-16-le" if ds.fUnicode else "latin-1", errors="replace")
                    self.cb.on_log(text.rstrip("\0\r\n"))
                except OSError:
                    pass
            elif code == EXCEPTION_DEBUG_EVENT:
                rec = ev.u.Exception.ExceptionRecord
                if rec.ExceptionCode in BREAKPOINT_CODES:
                    status = self._on_breakpoint(ev)
                elif rec.ExceptionCode in SINGLE_STEP_CODES:
                    status = self._on_single_step(ev)
                else:
                    first = bool(ev.u.Exception.dwFirstChance)
                    addr = rec.ExceptionAddress or 0
                    if not first:
                        self._stop_and_wait(StopInfo(ev.dwThreadId, addr, "exception",
                                                     f"unhandled exception {rec.ExceptionCode:#010x}"))
                    else:
                        self.cb.on_log(f"First-chance exception {rec.ExceptionCode:#010x} at {addr:#010x}")
                    status = DBG_EXCEPTION_NOT_HANDLED
            elif code == EXIT_PROCESS_DEBUG_EVENT:
                exit_code = ev.u.ExitProcess.dwExitCode
                ContinueDebugEvent(ev.dwProcessId, ev.dwThreadId, DBG_CONTINUE)
                self.running = False
                self.h_process = None
                self.cb.on_exit(exit_code)
                return
            ContinueDebugEvent(ev.dwProcessId, ev.dwThreadId, status)
            if self._detach:
                with self._lock:
                    for a, bp in list(self._bps.items()):
                        self._write(a, bytes([bp.original]))
                    self._bps.clear()
                DebugActiveProcessStop(self.pid)
                self.running = False
                self.h_process = None
                self.cb.on_exit(0)
                return


def u32(data: bytes) -> int:
    return struct.unpack("<I", data[:4])[0]
