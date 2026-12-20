"""Glue between a parsed project and a running process: where are we, what are
the variables, what is the call stack. Independent of the debug engine so it
can be tested without Windows."""
from __future__ import annotations

import bisect

import struct
from dataclasses import dataclass

from ..disasm import Disassembler, Line
from ..pe import PEError
from ..vb6.procedures import Procedure
from ..vb6.project import VBProject
from .frame import Frame, Slot, analyse_frame
from . import values as _values
from .values import Memory, describe_pointer, read_value

MAX_STACK = 64


@dataclass
class StackEntry:
    address: int
    frame_ebp: int
    label: str


@dataclass
class VarRow:
    name: str
    vbtype: str
    address: int
    value: str
    kind: str  # "arg", "local", "global"


class Session:
    def __init__(self, project: VBProject, procedures: list[Procedure]):
        self.project = project
        self.procs = [p for p in procedures if p.kind == "native"]
        self.disasm = Disassembler(project.image) if project.is_native else None
        self.delta = 0  # runtime base - preferred base (if the loader relocated the EXE)
        self._lines: dict[int, list[Line]] = {}
        self._frames: dict[int, Frame] = {}
        self._ranges: list[tuple[int, int, Procedure]] | None = None
        img = project.image
        self._lo = img.image_base
        self._hi = img.image_base + img.pe.OPTIONAL_HEADER.SizeOfImage

    # ---- address mapping --------------------------------------------------------------
    def set_runtime_base(self, base: int) -> None:
        self.delta = (base - self.project.image.image_base) if base else 0

    def to_runtime(self, static: int) -> int:
        return (static + self.delta) & 0xFFFFFFFF

    def to_static(self, runtime: int) -> int:
        return (runtime - self.delta) & 0xFFFFFFFF

    # ---- procedures ---------------------------------------------------------------------
    def lines(self, proc: Procedure) -> list[Line]:
        if proc.address not in self._lines:
            try:
                self._lines[proc.address] = self.disasm.procedure(proc.address) if self.disasm else []
            except PEError:
                self._lines[proc.address] = []
        return self._lines[proc.address]

    def frame(self, proc: Procedure) -> Frame:
        if proc.address not in self._frames:
            self._frames[proc.address] = analyse_frame(
                self.lines(proc), self._lo, self._hi, has_me=proc.obj.kind != "Module"
            )
        return self._frames[proc.address]

    def proc_at(self, static_addr: int) -> Procedure | None:
        """The procedure whose code holds ``static_addr``.

        Only the procedures starting just below the address are disassembled (and
        cached): large programs have tens of thousands of procedures, and going
        through all of them would hold up the window for minutes."""
        if self._ranges is None:
            self._ranges = sorted(((p.address, 0, p) for p in self.procs), key=lambda r: r[0])
            self._starts = [r[0] for r in self._ranges]
        k = bisect.bisect_right(self._starts, static_addr)
        best = None
        for lo, _hi, p in reversed(self._ranges[max(0, k - 8):k]):  # code can sit after a later start
            ls = self.lines(p)
            if ls and ls[0].address <= static_addr < ls[-1].address + len(ls[-1].raw) and \
                    (best is None or lo > best[0]):
                best = (lo, p)
        return best[1] if best else None

    def next_after_call(self, static_addr: int) -> int | None:
        """For Step over: the address after the ``call`` at ``static_addr`` (None: not a call)."""
        p = self.proc_at(static_addr)
        if p is None:
            return None
        for ln in self.lines(p):
            if ln.address == static_addr:
                return ln.address + len(ln.raw) if ln.mnemonic == "call" else None
        return None

    def return_address(self, regs: dict[str, int], mem: Memory) -> int | None:
        """For Step out: where the current procedure returns to (runtime address)."""
        static = self.to_static(regs["eip"])
        p = self.proc_at(static)
        try:
            if p is not None and static == p.address:  # before push ebp
                return struct.unpack("<I", mem.read(regs["esp"], 4))[0]
            if p is not None and static == p.address + 1:  # after push ebp, before mov ebp, esp
                return struct.unpack("<I", mem.read(regs["esp"] + 4, 4))[0]
            return struct.unpack("<I", mem.read(regs["ebp"] + 4, 4))[0]
        except OSError:
            return None

    def label(self, static_addr: int) -> str:
        p = self.proc_at(static_addr)
        if p:
            return f"{p.qualified_name} + {static_addr - p.address:#x}"
        if self._lo <= static_addr < self._hi:
            return f"{static_addr:#010x} (program)"
        return f"{static_addr:#010x} (runtime or system DLL)"

    # ---- variables ----------------------------------------------------------------------
    def register_rows(self, regs: dict[str, int], mem: Memory) -> list[list[str]]:
        """Register, hex, decimal, and what it points to (text or code location)."""
        rows = []
        for r in ("eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp", "eip", "eflags"):
            v = regs[r]
            signed = v - 0x100000000 if v >= 0x80000000 else v
            if r == "eip":
                points = self.label(self.to_static(v))
            elif r == "eflags":
                points = " ".join(f for f, bit in (("CF", 0), ("ZF", 6), ("SF", 7), ("OF", 11)) if v >> bit & 1)
            else:
                points = _values.object_names.get(v) or describe_pointer(mem, v) or ""
            rows.append([r, f"{v:08X}", str(signed), points])
        return rows

    def variables(self, proc: Procedure, regs: dict[str, int], mem: Memory) -> list[VarRow]:
        fr = self.frame(proc)
        if proc.obj.kind != "Module" and fr.args and fr.args[0].name == "Me":
            try:
                me = struct.unpack("<I", mem.read(regs["ebp"] + 8, 4))[0]
                _values.object_names[me] = f"{proc.obj.name} ({proc.obj.kind})"
            except OSError:
                pass
        rows = []
        for kind, slots in (("arg", fr.args), ("local", fr.locals), ("global", fr.globals)):
            for s in slots:
                rows.append(self._row(s, kind, regs, mem))
        return rows

    def _row(self, s: Slot, kind: str, regs: dict[str, int], mem: Memory) -> VarRow:
        addr = self.to_runtime(s.offset) if s.is_global else s.address(regs["ebp"])
        return VarRow(s.name, s.vbtype, addr, read_value(mem, addr, s.vbtype), kind)

    # ---- call stack ---------------------------------------------------------------------
    def call_stack(self, regs: dict[str, int], mem: Memory) -> list[StackEntry]:
        out = [StackEntry(regs["eip"], regs["ebp"], self.label(self.to_static(regs["eip"])))]
        ebp = regs["ebp"]
        seen = set()
        for _ in range(MAX_STACK):
            if not ebp or ebp in seen:
                break
            seen.add(ebp)
            try:
                prev_ebp, ret = struct.unpack("<II", mem.read(ebp, 8))
            except OSError:
                break
            if not ret:
                break
            out.append(StackEntry(ret, prev_ebp, self.label(self.to_static(ret))))
            if prev_ebp <= ebp:
                break
            ebp = prev_ebp
        return out
