"""P-Code disassembler.

A P-Code procedure's instructions run from ``body_start`` up to its
ProcDscInfo. Each instruction is an opcode byte (or a lead byte 0xFB-0xFF and
an opcode byte), then its operands. Operands that index the object's constant
pool (strings, called procedures, runtime imports, ``Declare``s, interface
IIDs) are resolved and shown by name.
"""
from __future__ import annotations

import re
import struct
import uuid
from dataclasses import dataclass, field

from ..pe import PEError, PEImage
from .opcodes import LEAD_BYTES, Opcode, table

MAX_PROC_BYTES = 0x10000


TERMINATORS = frozenset({"return", "branch", "return_gosub", "resume", "raise", "end"})


class PCodeError(Exception):
    pass


@dataclass
class PoolEntry:
    kind: str  # null, string, procedure, import, declare, object, guid, address
    va: int
    text: str = ""  # display: the string, the procedure's name, "kernel32!Sleep", ...
    target: int = 0  # procedure: ProcDscInfo VA; object: ObjectInfo VA


@dataclass
class PInsn:
    address: int
    offset: int  # from the start of the procedure's code
    op: Opcode
    size: int
    args: list = field(default_factory=list)  # one value per operand ("%v"/"%x" give a pair)
    pool: dict = field(default_factory=dict)  # operand position -> PoolEntry
    targets: list[int] = field(default_factory=list)  # jump targets (code offsets)
    label: bool = False  # something jumps here

    @property
    def mnemonic(self) -> str:
        return self.op.mnemonic

    def operand_text(self, frame_name=None) -> str:
        parts = []
        frame_name = frame_name or frame_label
        for i, (fmt, val) in enumerate(zip(self.op.operands, self.args)):
            ent = self.pool.get(i)
            if fmt == "%a":
                parts.append(frame_name(val))
            elif fmt in ("%s", "%c"):
                parts.append(_pool_text(ent, val))
            elif fmt == "%l":
                parts.append(f"loc_{val:04X}")
            elif fmt == "%v":
                off, idx = val
                parts.append(f"[{ent.text if ent and ent.text else f'iid#{idx}'}+0x{off:X}]")
            elif fmt == "%x":
                idx, nbytes = val
                parts.append(_pool_text(ent, idx) + (f", {nbytes} bytes" if nbytes else ""))
            elif fmt in ("%1", "%2", "%4"):
                parts.append(_literal(val, fmt))
            elif fmt == "%L":
                parts.append("[" + ", ".join(f"loc_{t:04X}" for t in val) + "]")
            elif fmt == "%F":
                parts.append(", ".join(frame_name(v) for v in val))
            elif fmt == "%N":
                parts.append("names(" + ", ".join(_pool_text(self.pool.get(("N", k)), v) for k, v in enumerate(val)) + ")")
            elif fmt == "%D":
                parts.append("dispids(" + ", ".join(f"0x{v:X}" for v in val) + ")")
            else:
                parts.append(str(val))
        return ", ".join(parts)

    def text(self, frame_name=None) -> str:
        ops = self.operand_text(frame_name)
        return f"{self.mnemonic:<20} {ops}".rstrip()


def frame_label(off: int) -> str:
    if off < 0:
        return f"var_{-off:X}"
    return f"arg_{off:X}"


def _literal(val: int, fmt: str) -> str:
    bits = {"%1": 8, "%2": 16, "%4": 32}[fmt]
    signed = val - (1 << bits) if val >= 1 << (bits - 1) else val
    if -0x100 < signed < 0x100:
        return str(signed)
    return f"0x{val:X}"


def _pool_text(ent: PoolEntry | None, idx: int) -> str:
    if ent is None:
        return f"pool#{idx}"
    if ent.kind == "string":
        return '"' + ent.text.replace('"', '""').replace("\r", "\\r").replace("\n", "\\n") + '"'
    if ent.text:
        return ent.text
    return f"pool#{idx}(0x{ent.va:08X})"


class PCodeDisassembler:
    def __init__(self, project, procs=None):
        self.project = project
        self.img: PEImage = project.image
        self.ops = table()
        self._imports = self._import_names()
        self._proc_names = {p.address: p for p in (procs or [])}
        self._objects = {o.info.address: o for o in project.objects if o.info}
        self._pool_cache: dict[tuple[int, int], PoolEntry] = {}

    # ---- constant pool ---------------------------------------------------------------
    def _import_names(self) -> dict[int, str]:
        from ..native.runtime import import_name

        out = {}
        for entry in getattr(self.img.pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            dll = entry.dll.decode("latin-1") if entry.dll else ""
            for imp in entry.imports:
                name = import_name(dll, imp.name.decode("latin-1") if imp.name else None, imp.ordinal)
                if name:
                    out[imp.address] = name
        return out

    def pool_base(self, obj) -> int:
        return obj.info.lp_constants if obj is not None and obj.info else 0

    def pool_entry(self, obj, index: int) -> PoolEntry:
        base = self.pool_base(obj)
        key = (base, index)
        if key not in self._pool_cache:
            self._pool_cache[key] = self._classify(base, index)
        return self._pool_cache[key]

    def _classify(self, base: int, index: int) -> PoolEntry:
        img = self.img
        try:
            va = img.u32(base + 4 * index)
        except PEError:
            return PoolEntry("address", 0, "?")
        if va == 0:
            return PoolEntry("null", 0, "Nothing")
        try:
            code = img.read(va, 20)
        except PEError:
            try:
                code = img.read(va, 14) + bytes(6)
            except PEError:
                return PoolEntry("address", va)
        if code[0] == 0xBA and code[5] == 0xB9 and code[10:12] == b"\xff\xe1":
            return self._procedure(va, struct.unpack_from("<I", code, 1)[0])
        if code[:10] == bytes([0xB8, 0, 0, 0, 0, 0x66, 0x3D, 0x33, 0xC0, 0xBA]):
            return self._procedure(va, struct.unpack_from("<I", img.read(va + 10, 4))[0])
        if code[:2] == b"\xff\x25":
            iat = struct.unpack_from("<I", code, 2)[0]
            return PoolEntry("import", va, self._imports.get(iat, f"import_{iat:08X}"))
        dec = self._declare(va, code)
        if dec:
            return PoolEntry("declare", va, dec)
        if va in self._objects:
            return PoolEntry("object", va, self._objects[va].name, va)
        cls = self._class_ref(va, code)
        if cls:
            return PoolEntry("class", va, cls)
        text = self._bstr(va)
        if text is not None:
            return PoolEntry("string", va, text)
        return PoolEntry("address", va)

    def _class_ref(self, va: int, code: bytes) -> str | None:
        """``{0, &CLSID, &IID, 0}``: a class that New creates (Collection, ...)."""
        from ..vb6.members_data import CLSIDS, IIDS

        zero, clsid_va, iid_va = struct.unpack_from("<III", code, 0)
        if zero or not (self.img.is_valid_va(clsid_va) and self.img.is_valid_va(iid_va)):
            return None
        try:
            clsid = str(uuid.UUID(bytes_le=self.img.read(clsid_va, 16))).upper()
            iid = str(uuid.UUID(bytes_le=self.img.read(iid_va, 16))).upper()
        except (PEError, ValueError):
            return None
        return CLSIDS.get(clsid) or IIDS.get(iid)

    def _procedure(self, va: int, dsc: int) -> PoolEntry:
        pr = self._proc_names.get(dsc)
        return PoolEntry("procedure", va, pr.qualified_name if pr else f"proc_{dsc:08X}", dsc)

    def _declare(self, va: int, code: bytes) -> str | None:
        at = 11 if code[0] == 0xA1 and code[5:11] == bytes([0x0B, 0xC0, 0x74, 0x02, 0xFF, 0xE0]) else 0
        if code[at] != 0x68:
            return None
        try:
            desc = struct.unpack_from("<I", code, at + 1)[0]
            lib, fn = self.img.u32(desc), self.img.u32(desc + 4)
            lib_s, fn_s = self._cstr(lib), self._cstr(fn)
        except (PEError, struct.error):
            return None
        if not fn_s:
            return None
        return f"{lib_s}!{fn_s}" if lib_s else fn_s

    def _cstr(self, va: int) -> str | None:
        try:
            raw = self.img.read(va, 128)
        except PEError:
            return None
        s = raw.split(b"\0", 1)[0]
        if not s or not all(32 <= c < 127 for c in s):
            return None
        return s.decode("ascii")

    def _bstr(self, va: int) -> str | None:
        try:
            n = self.img.u32(va - 4)
            if n % 2 or n > 0x10000:
                return None
            raw = self.img.read(va, n + 2)
        except PEError:
            return None
        if raw[-2:] != b"\0\0":
            return None
        text = raw[:-2].decode("utf-16-le", errors="replace")
        return text if all(ch.isprintable() or ch in "\r\n\t" for ch in text) else None

    def guid(self, obj, index: int) -> str | None:
        ent = self.pool_entry(obj, index)
        try:
            return str(uuid.UUID(bytes_le=self.img.read(ent.va, 16))).upper()
        except (PEError, ValueError):
            return None

    # ---- decoding --------------------------------------------------------------------
    def procedure(self, proc) -> list[PInsn]:
        if not proc.body_size or proc.body_size > MAX_PROC_BYTES:
            raise PCodeError(f"{proc.qualified_name}: no P-Code body")
        code = self.img.read(proc.body_start, proc.body_size)
        out: list[PInsn] = []
        pos = 0
        limit = len(code)
        furthest = 0
        while pos < limit:
            # The compiler pads each procedure to a multiple of four bytes,
            # usually with zeros: an all-zero tail is the end of the code.
            if not any(code[pos:limit]):
                break
            insn = self._decode(code[:limit], pos, proc)
            out.append(insn)
            pos += insn.size
            furthest = max([furthest, *(t for t in insn.targets if t < 0xFFFE)])
            # Fewer than four bytes after a terminator are padding unless a
            # jump reaches them.
            if insn.op.category in TERMINATORS and limit - pos < 4 and pos > furthest:
                break
        by_off = {i.offset: i for i in out}
        for i in out:
            for t in i.targets:
                if t in by_off:
                    by_off[t].label = True
        return out

    def _decode(self, code: bytes, pos: int, proc) -> PInsn:
        start = pos
        b = code[pos]
        tbl = LEAD_BYTES.get(b, 0)
        if tbl:
            pos += 1
            if pos >= len(code):
                raise PCodeError(f"{proc.qualified_name}+{start:#x}: truncated lead byte")
        op = self.ops.get((tbl, code[pos]))
        if op is None or not op.valid:
            raise PCodeError(f"{proc.qualified_name}+{start:#x}: invalid opcode {code[start:pos + 1].hex()}")
        pos += 1
        if op.size == -1:
            (n,) = struct.unpack_from("<H", code, pos)
            pos += 2
            end = pos + n
        else:
            end = start + (1 if tbl else 0) + op.size
        if end > len(code):
            raise PCodeError(f"{proc.qualified_name}+{start:#x}: {op.mnemonic} runs past the procedure")
        insn = PInsn(proc.body_start + start, start, op, end - start)
        for i, fmt in enumerate(op.operands):
            if fmt in ("%1", "%2", "%4", "%a", "%s", "%c", "%l"):
                width = {"%1": 1, "%4": 4}.get(fmt, 2)
                val = int.from_bytes(code[pos:pos + width], "little", signed=(fmt == "%a"))
                pos += width
                insn.args.append(val)
                if fmt in ("%s", "%c"):
                    insn.pool[i] = self.pool_entry(proc.obj, val)
                elif fmt == "%l":
                    insn.targets.append(val)
            elif fmt in ("%v", "%x"):
                a, c = struct.unpack_from("<HH", code, pos)
                pos += 4
                insn.args.append((a, c))
                if fmt == "%v":
                    g = self.guid(proc.obj, c)
                    insn.pool[i] = PoolEntry("guid", 0, self._iface_name(g) if g else "")
                else:
                    insn.pool[i] = self.pool_entry(proc.obj, a)
            elif fmt in ("%N", "%D", "%L", "%F"):
                width = 4 if fmt == "%D" else 2
                vals = []
                while pos + width <= end:
                    vals.append(int.from_bytes(code[pos:pos + width], "little", signed=(fmt == "%F")))
                    pos += width
                insn.args.append(vals)
                if fmt == "%L":
                    insn.targets.extend(vals)
                elif fmt == "%N":
                    for k, v in enumerate(vals):
                        insn.pool[("N", k)] = self.pool_entry(proc.obj, v)
        return insn

    def _iface_name(self, guid: str) -> str:
        from ..vb6.members_data import IIDS

        return IIDS.get(guid, "{" + guid + "}")


def pcode_lines(img: PEImage, proc, insns: list[PInsn]) -> list:
    """The instructions as :class:`vbdec.disasm.Line` rows for the Assembly view (absolute addresses)."""
    from ..disasm import Line

    out = []
    base = proc.body_start
    for ins in insns:
        try:
            raw = img.read(ins.address, ins.size)
        except PEError:
            raw = b""
        text = ins.operand_text()
        text = re.sub(r"\bloc_([0-9A-F]{4})\b", lambda m: f"loc_{base + int(m.group(1), 16):08X}", text)
        out.append(Line(ins.address, raw, ins.mnemonic, text, label=ins.label))
    return out

