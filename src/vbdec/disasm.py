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
    table: list | None = None  # jump table targets (Select Case), for "jmp [reg*4 + table]"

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
        from .native.runtime import import_name

        for entry in getattr(img.pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            dll = entry.dll.decode("latin-1") if entry.dll else ""
            for imp in entry.imports:
                name = imp.name.decode("latin-1") if imp.name else None
                self.imports[imp.address] = import_name(dll, name, imp.ordinal)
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
        self.error_handlers = {}
        self._walk(todo, lines, targets, lo, hi)
        # On Error GoTo handlers are only reached through the runtime's exception
        # handler; their addresses are in the procedure's VB info block.
        for idx, addr in self._vb_error_handlers(lines, start).items():
            if lo <= addr < hi and addr not in lines:
                targets.add(addr)
                self.error_handlers[idx] = addr
                self._walk([addr], lines, targets, lo, hi)
            elif addr in lines:
                self.error_handlers[idx] = addr
        out = [lines[a] for a in sorted(lines)]
        for ln in out:
            ln.label = ln.address in targets
        return out

    def _walk(self, todo: list[int], lines: dict, targets: set, lo: int, hi: int) -> None:
        while todo and len(lines) < MAX_INSNS:
            pc = todo.pop()
            prev = None
            hist: list = []
            while lo <= pc < hi and pc not in lines and len(lines) < MAX_INSNS:
                code = self.img.read(pc, 16)
                insn = next(self.cs.disasm(code, pc, 1), None)
                if insn is None:
                    lines[pc] = Line(pc, code[:1], "db", f"{code[0]:#04x}")
                    break
                lines[pc] = Line(pc, bytes(insn.bytes), insn.mnemonic, insn.op_str, self._comment(insn))
                is_jump = insn.group(capstone.CS_GRP_JUMP)
                if is_jump and insn.mnemonic == "jmp" and prev is not None and prev.mnemonic == "push":
                    # VB's "push continuation / jmp cleanup ... ret": the cleanup returns to
                    # the pushed address, where the procedure's epilogue is
                    try:
                        cont = int(prev.operands, 16)
                    except ValueError:
                        cont = None
                    if cont is not None and lo <= cont < hi:
                        targets.add(cont)
                        todo.append(cont)
                hist = (hist + [lines[pc]])[-6:]
                if is_jump and insn.mnemonic == "jmp" and insn.operands and \
                        insn.operands[0].type == x86.X86_OP_MEM:
                    mem = insn.operands[0].mem
                    if mem.base == 0 and mem.index != 0 and mem.scale == 4 and mem.disp:
                        table = self._jump_table(mem.disp & 0xFFFFFFFF, hist, lo, hi)
                        if table:  # Select Case jump table
                            lines[pc].table = table
                            for t in table:
                                targets.add(t)
                                todo.append(t)
                prev = lines[pc]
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

    def _jump_table(self, table: int, hist: list, lo: int, hi: int) -> list[int]:
        """Entries of a jump table; ``cmp reg, N`` before it bounds it to N + 1 entries."""
        count = None
        for ln in reversed(hist[:-1]):
            if ln.mnemonic == "cmp":
                try:
                    count = int(ln.operands.split(",")[1].strip(), 0) + 1
                except ValueError:
                    pass
                break
        if count is None or not 0 < count <= 1024:
            return []
        out = []
        try:
            for i in range(count):
                t = self.img.u32(table + 4 * i)
                if not lo <= t < hi:
                    return []
                out.append(t)
        except PEError:
            return []
        return out

    def _vb_error_handlers(self, lines: dict, start: int) -> dict[int, int]:
        """On Error handler index -> address, from the info block the prologue stores
        (``mov dword ptr [ebp - N], info``); flag 0x10 means it has a handler table."""
        out: dict[int, int] = {}
        for addr in sorted(lines)[:30]:
            ln = lines[addr]
            if ln.mnemonic != "mov" or not ln.operands.startswith("dword ptr [ebp - "):
                continue
            src = ln.operands.split(", ")[-1]
            if not src.startswith("0x"):
                continue
            info = int(src, 16)
            try:
                if not self.img.u32(info) & 0x10:
                    return out
                table = self.img.u32(info + 0x10)
                count = self.img.u32(table)
                for k in range(1, min(count, 64) + 1):
                    out[k] = self.img.u32(table + 4 + 4 * k)
            except PEError:
                pass
            return out
        return out


def hexdump(img: PEImage, start: int, size: int, width: int = 16) -> list[Line]:
    out = []
    data = img.read(start, size)
    for off in range(0, len(data), width):
        chunk = data[off : off + width]
        out.append(Line(start + off, chunk, "db", " ".join(f"{b:02X}" for b in chunk)))
    return out
