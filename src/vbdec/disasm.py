"""x86 disassembly of native VB procedures, annotated with runtime/API names."""
from __future__ import annotations

from dataclasses import dataclass

import capstone
from capstone import x86

from .pe import PEError, PEImage

MAX_INSNS = 20000
# runtime functions that never return: code after a call to them belongs elsewhere
NORETURN = {"__vbaErrorOverflow", "__vbaGenerateBoundsError", "__vbaFPException"}
MAX_SPAN = 0x40000


@dataclass
class Line:
    address: int
    raw: bytes
    mnemonic: str
    operands: str
    comment: str = ""
    label: bool = False  # address is a branch target

    def text(self, note: str = "") -> str:
        """The instruction with its comment; ``note`` (e.g. a named object call) is appended."""
        s = f"{self.mnemonic} {self.operands}".strip()
        comment = f"{self.comment}  {note}" if self.comment and note else (self.comment or note)
        return f"{s:<44}; {comment}" if comment else s


class Disassembler:
    def __init__(self, img: PEImage):
        self.img = img
        self.cs = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_32)
        self.cs.detail = True
        self.imports: dict[int, str] = {}
        for entry in getattr(img.pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            for imp in entry.imports:
                name = imp.name.decode("latin-1") if imp.name else f"#{imp.ordinal}"
                self.imports[imp.address] = name
        self._thunks: dict[int, str | None] = {}

    # ---- naming helpers ------------------------------------------------------
    def thunk_name(self, va: int) -> str | None:
        """Name of an import reached through ``jmp [iat]`` at ``va``."""
        if va in self._thunks:
            return self._thunks[va]
        name = None
        try:
            code = self.img.read(va, 6)
            if code[:2] == b"\xff\x25":
                name = self.imports.get(int.from_bytes(code[2:6], "little"))
        except PEError:
            pass
        self._thunks[va] = name
        return name

    def string_at(self, va: int) -> str | None:
        """A VB string literal (UTF-16, length dword in front) at ``va``."""
        if not self.img.is_valid_va(va - 4):
            return None
        try:
            n = int.from_bytes(self.img.read(va - 4, 4), "little")
            if not 0 < n <= 512 or n % 2:
                return None
            raw = self.img.read(va, n + 2)
        except PEError:
            return None
        if raw[-2:] != b"\0\0":
            return None
        s = raw[:-2].decode("utf-16-le", errors="replace")
        if all(ch.isprintable() or ch in "\r\n\t" for ch in s):
            return s
        return None

    def _comment(self, insn) -> str:
        for op in insn.operands:
            if op.type == x86.X86_OP_MEM and op.mem.base == 0 and op.mem.index == 0:
                name = self.imports.get(op.mem.disp & 0xFFFFFFFF)
                if name:
                    return name
            if op.type == x86.X86_OP_IMM:
                val = op.imm & 0xFFFFFFFF
                if insn.group(capstone.CS_GRP_CALL) or insn.group(capstone.CS_GRP_JUMP):
                    name = self.thunk_name(val)
                    if name:
                        return name
                elif val > self.img.image_base:
                    s = self.string_at(val)
                    if s is not None:
                        return repr(s)
        return ""

    # ---- disassembly ---------------------------------------------------------
    def procedure(self, start: int) -> list[Line]:
        """Recursive-descent disassembly of the function at ``start``."""
        sec = self.img.section_for(start)
        if sec is None:
            raise PEError(f"{start:#x} is not in any section")
        lo, hi = start, min(sec.va + max(sec.virtual_size, sec.raw_size), start + MAX_SPAN)
        todo = [start]
        lines: dict[int, Line] = {}
        targets: set[int] = set()
        while todo and len(lines) < MAX_INSNS:
            pc = todo.pop()
            while lo <= pc < hi and pc not in lines and len(lines) < MAX_INSNS:
                code = self.img.read(pc, 16)
                insn = next(self.cs.disasm(code, pc, 1), None)
                if insn is None:
                    lines[pc] = Line(pc, code[:1], "db", f"{code[0]:#04x}")
                    break
                lines[pc] = Line(pc, bytes(insn.bytes), insn.mnemonic, insn.op_str, self._comment(insn))
                is_jump = insn.group(capstone.CS_GRP_JUMP)
                if is_jump and insn.operands and insn.operands[0].type == x86.X86_OP_IMM:
                    tgt = insn.operands[0].imm & 0xFFFFFFFF
                    if lo <= tgt < hi:
                        targets.add(tgt)
                        todo.append(tgt)
                if insn.group(capstone.CS_GRP_RET) or (is_jump and insn.mnemonic == "jmp"):
                    break
                if insn.group(capstone.CS_GRP_CALL) and lines[pc].comment in NORETURN:
                    break
                pc += insn.size
        out = [lines[a] for a in sorted(lines)]
        for ln in out:
            ln.label = ln.address in targets
        return out


def hexdump(img: PEImage, start: int, size: int, width: int = 16) -> list[Line]:
    out = []
    data = img.read(start, size)
    for off in range(0, len(data), width):
        chunk = data[off : off + width]
        out.append(Line(start + off, chunk, "db", " ".join(f"{b:02X}" for b in chunk)))
    return out
