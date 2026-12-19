"""Edit a compiled VB5/6 program and write the result as a new EXE.

Supported edits:

* form and control properties (captions, text, positions, sizes, colours,
  enabled/visible, timer intervals, ...): the form's control stream is
  re-encoded; when its size changes it moves to a new section and the GUI
  table is pointed at the new copy;
* VB string literals used by the code: rewritten in place when the new text
  fits, otherwise placed in the new section and every reference is updated;
* raw byte patches in the code, plus two helpers: NOP an instruction and
  invert / force a conditional jump.

The original file is never modified: :meth:`Patcher.save` refuses to write
over it.
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field

import pefile

from .pe import PEError, PEImage
from .vb6.formprops import BOOL, CLIENT, COLOR, FLAGS, I16, I32, POS, SINGLE, SKIP1, STR, U8, U16
from .vb6.forms import FormControl, FormData, FormProperty

SECTION_NAME = b".vbdec\0\0"
SECTION_FLAGS = 0x40000040  # initialized data, readable
GUI_ENTRY_FORM_DATA = 0x48  # GuiTableEntry.lp_form_data
GUI_INFO_STREAM_LEN = 0x59  # GuiObjectInfo.properties_length
GUI_INFO_SIZE = 0x5D

EDITABLE_KINDS = {U8, SKIP1, BOOL, I16, U16, FLAGS, I32, COLOR, SINGLE, STR, POS, CLIENT}
_POS_ORDER = ("Left", "Top", "Width", "Height")
_CLIENT_ORDER = ("ClientLeft", "ClientTop", "ClientWidth", "ClientHeight")


class PatchError(Exception):
    pass


def _align(v: int, a: int) -> int:
    return (v + a - 1) // a * a


@dataclass
class Edit:
    kind: str  # "bytes", "string", "property"
    address: int
    description: str
    old: object = None
    new: object = None
    # property edits
    form: FormData | None = None
    control: FormControl | None = None
    prop: FormProperty | None = None


@dataclass
class _FormEdits:
    form: FormData
    edits: list[Edit] = field(default_factory=list)


def is_editable(prop: FormProperty) -> bool:
    return prop.va is not None and prop.kind in EDITABLE_KINDS and not prop.name.startswith("_")


def string_literal(img: PEImage, va: int) -> str | None:
    """The VB string literal at ``va`` (UTF-16 text, its byte length in the dword before)."""
    try:
        n = img.u32(va - 4)
        if not 0 < n <= 0x10000 or n % 2:
            return None
        raw = img.read(va, n + 2)
    except PEError:
        return None
    if raw[-2:] != b"\0\0":
        return None
    return raw[:-2].decode("utf-16-le", errors="replace")


class Patcher:
    def __init__(self, img: PEImage):
        self.img = img
        self.edits: list[Edit] = []

    # ---- recording edits -----------------------------------------------------------------
    def _file_backed(self, va: int, size: int) -> None:
        try:
            off = self.img.va_to_offset(va)
        except PEError as exc:
            raise PatchError(str(exc)) from exc
        if off + size > len(self.img.data):
            raise PatchError(f"{va:#x} is not stored in the file")

    def patch_bytes(self, va: int, new: bytes, description: str = "") -> Edit:
        self._file_backed(va, len(new))
        old = self.current_bytes(va, len(new))
        self.edits = [e for e in self.edits if not (e.kind == "bytes" and e.address == va and len(e.new) == len(new))]
        edit = Edit("bytes", va, description or f"bytes at {va:08X}: {old.hex(' ').upper()} -> {new.hex(' ').upper()}",
                    old, bytes(new))
        self.edits.append(edit)
        return edit

    def current_bytes(self, va: int, size: int) -> bytes:
        """Bytes at ``va`` with the byte patches made so far applied."""
        data = bytearray(self.img.read(va, size))
        for e in self.edits:
            if e.kind != "bytes":
                continue
            for i, b in enumerate(e.new):
                if va <= e.address + i < va + size:
                    data[e.address + i - va] = b
        return bytes(data)

    def nop(self, va: int, size: int) -> Edit:
        return self.patch_bytes(va, b"\x90" * size, f"NOP {size} byte(s) at {va:08X}")

    def invert_jump(self, va: int, raw: bytes) -> Edit:
        """jz <-> jnz (any Jcc and its opposite)."""
        if len(raw) == 2 and 0x70 <= raw[0] <= 0x7F:
            new = bytes([raw[0] ^ 1, raw[1]])
        elif len(raw) == 6 and raw[0] == 0x0F and 0x80 <= raw[1] <= 0x8F:
            new = bytes([0x0F, raw[1] ^ 1]) + raw[2:]
        else:
            raise PatchError("not a conditional jump")
        return self.patch_bytes(va, new, f"invert jump at {va:08X}")

    def force_jump(self, va: int, raw: bytes) -> Edit:
        """Make a conditional jump always jump."""
        if len(raw) == 2 and 0x70 <= raw[0] <= 0x7F:
            new = b"\xEB" + raw[1:]
        elif len(raw) == 6 and raw[0] == 0x0F and 0x80 <= raw[1] <= 0x8F:
            new = b"\x90\xE9" + raw[2:]  # NOP + JMP rel32 ends where the Jcc ended: same target
        else:
            raise PatchError("not a conditional jump")
        return self.patch_bytes(va, new, f"always jump at {va:08X}")

    def set_string(self, va: int, text: str) -> Edit:
        old = string_literal(self.img, va)
        if old is None:
            raise PatchError(f"no VB string literal at {va:#x}")
        self.edits = [e for e in self.edits if not (e.kind == "string" and e.address == va)]
        edit = Edit("string", va, f"string at {va:08X}: {old!r} -> {text!r}", old, text)
        self.edits.append(edit)
        return edit

    def set_property(self, form: FormData, ctl: FormControl, prop: FormProperty, value) -> Edit:
        if not is_editable(prop):
            raise PatchError(f"{prop.name} cannot be edited")
        value = self._check_value(prop, value)
        original = next((e.old for e in self.edits if e.kind == "property" and e.prop is prop), prop.value)
        self.edits = [e for e in self.edits if not (e.kind == "property" and e.prop is prop)]
        edit = Edit("property", prop.va, f"{ctl.name}.{prop.name}: {original!r} -> {value!r}",
                    original, value, form, ctl, prop)
        if value != original:
            self.edits.append(edit)
        return edit

    def remove(self, edit: Edit) -> None:
        self.edits = [e for e in self.edits if e is not edit]

    @staticmethod
    def _check_value(prop: FormProperty, value):
        k = prop.kind
        if k == STR:
            return str(value)
        if k == BOOL:
            if isinstance(value, str):
                v = value.strip().lower()
                if v in ("true", "-1", "1", "yes"):
                    return True
                if v in ("false", "0", "no"):
                    return False
                raise PatchError(f"{prop.name} must be True or False")
            return bool(value)
        if k == SINGLE:
            return float(value)
        try:
            v = int(str(value).strip().rstrip("&").replace("&H", "0x").replace("&h", "0x"), 0) \
                if isinstance(value, str) else int(value)
        except ValueError as exc:
            raise PatchError(f"{prop.name} needs a number") from exc
        limits = {U8: (0, 255), SKIP1: (0, 255), I16: (-32768, 32767), U16: (0, 65535), FLAGS: (0, 65535),
                  COLOR: (0, 0xFFFFFFFF), I32: (-2**31, 2**31 - 1), CLIENT: (-2**31, 2**31 - 1),
                  POS: (-2**31, 2**31 - 1)}
        lo, hi = limits.get(k, (-2**31, 2**31 - 1))
        if not lo <= v <= hi:
            raise PatchError(f"{prop.name} must be between {lo} and {hi}")
        return v

    # ---- building ------------------------------------------------------------------------
    def build(self) -> bytes:
        data = bytearray(self.img.data)
        pe = self.img.pe
        sec_align = pe.OPTIONAL_HEADER.SectionAlignment
        last = max(pe.sections, key=lambda s: s.VirtualAddress)
        new_rva = _align(last.VirtualAddress + max(last.Misc_VirtualSize, last.SizeOfRawData), sec_align)
        extra = bytearray()

        def alloc(blob: bytes) -> int:
            while len(extra) % 4:
                extra.append(0)
            va = self.img.image_base + new_rva + len(extra)
            extra.extend(blob)
            return va

        def write(va: int, blob: bytes) -> None:
            off = self.img.va_to_offset(va)
            data[off:off + len(blob)] = blob

        for e in self.edits:
            if e.kind == "bytes":
                write(e.address, e.new)
        self._apply_strings(data, write, alloc)
        self._apply_forms(write, alloc)
        if extra:
            data = self._add_section(data, new_rva, bytes(extra))
        out = pefile.PE(data=bytes(data), fast_load=True)
        if out.OPTIONAL_HEADER.CheckSum:
            out.OPTIONAL_HEADER.CheckSum = out.generate_checksum()
            data = bytearray(out.write())
        return bytes(data)

    def _apply_strings(self, data: bytearray, write, alloc) -> None:
        for e in self.edits:
            if e.kind != "string":
                continue
            raw = e.new.encode("utf-16-le")
            old_len = len(e.old.encode("utf-16-le"))
            if len(raw) <= old_len:
                write(e.address - 4, struct.pack("<I", len(raw)) + raw + b"\0" * (old_len - len(raw) + 2))
                continue
            new_va = alloc(struct.pack("<I", len(raw)) + raw + b"\0\0") + 4
            refs = self.references(e.address)
            if not refs:
                raise PatchError(f"no code refers to the string at {e.address:#x}, so it cannot be moved")
            for ref in refs:
                write(ref, struct.pack("<I", new_va))

    def references(self, va: int) -> list[int]:
        """Addresses of 4-byte values equal to ``va`` inside the image's sections."""
        needle = struct.pack("<I", va)
        out = []
        for s in self.img.sections:
            raw = self.img.data[s.raw_offset:s.raw_offset + s.raw_size]
            at = raw.find(needle)
            while at >= 0:
                out.append(s.va + at)
                at = raw.find(needle, at + 1)
        return [r for r in out if not (va - 4 <= r < va)]

    def _apply_forms(self, write, alloc) -> None:
        groups: dict[int, _FormEdits] = {}
        for e in self.edits:
            if e.kind == "property":
                groups.setdefault(id(e.form), _FormEdits(e.form)).edits.append(e)
        for g in groups.values():
            form = g.form
            start = form.form_va + GUI_INFO_SIZE
            n = form.header.properties_length
            stream = bytearray(self.img.read(start, n))
            delta_total = 0
            # later positions first, so earlier offsets stay valid
            by_value: dict[int, list[Edit]] = {}
            for e in g.edits:
                by_value.setdefault(e.prop.va, []).append(e)
            for va in sorted(by_value, reverse=True):
                edits = by_value[va]
                prop, ctl = edits[0].prop, edits[0].control
                at = va - start
                old = bytes(stream[at:at + prop.size])
                new = self._encode(prop, old, edits, ctl)
                stream[at:at + prop.size] = new
                delta = len(new) - len(old)
                if delta:
                    blk = ctl.offset - start
                    length = struct.unpack_from("<H", stream, blk)[0]
                    struct.pack_into("<H", stream, blk, (length + delta) & 0xFFFF)
                    delta_total += delta
            if not delta_total:
                write(start, bytes(stream))
                continue
            header = bytearray(self.img.read(form.form_va, GUI_INFO_SIZE))
            struct.pack_into("<I", header, GUI_INFO_STREAM_LEN, len(stream))
            new_va = alloc(bytes(header) + bytes(stream) + b"\0" * 8)
            if not form.gui_entry_va:
                raise PatchError("the form's GUI table entry is unknown")
            write(form.gui_entry_va + GUI_ENTRY_FORM_DATA, struct.pack("<I", new_va))

    def _encode(self, prop: FormProperty, old: bytes, edits: list[Edit], ctl: FormControl) -> bytes:
        k = prop.kind
        if k in (POS, CLIENT):
            order = _POS_ORDER if k == POS else _CLIENT_ORDER
            values = {p.name: p.value for p in ctl.properties if p.va == prop.va}
            for e in edits:
                values[e.prop.name] = e.new
            vals = [int(values.get(n, 0)) for n in order]
            if k == CLIENT:
                return struct.pack("<4i", *vals)
            if len(old) == 8 and all(-32767 <= v <= 32767 for v in vals):
                return struct.pack("<4h", *vals)
            return b"\x00\x80" + struct.pack("<4i", *vals)
        v = edits[-1].new
        if k == STR:
            utf16 = len(old) >= 3 and len(old) == 2 + 2 * struct.unpack_from("<H", old)[0] + 1
            if utf16:
                raw = v.encode("utf-16-le")
                return struct.pack("<H", len(v)) + raw + b"\0"
            raw = v.encode("latin-1", errors="replace")
            if len(raw) > 0xFFFF:
                raise PatchError("text too long")
            return struct.pack("<H", len(raw)) + raw + b"\0"
        if k == BOOL:
            return bytes([0xFF if v else 0])
        fmt = {U8: "B", SKIP1: "B", I16: "h", U16: "H", FLAGS: "H", I32: "i", COLOR: "I", SINGLE: "f"}[k]
        return struct.pack("<" + fmt, v)

    def _add_section(self, data: bytearray, rva: int, payload: bytes) -> bytearray:
        pe = pefile.PE(data=bytes(data), fast_load=True)
        file_align = pe.OPTIONAL_HEADER.FileAlignment
        sec_align = pe.OPTIONAL_HEADER.SectionAlignment
        table = pe.sections[-1].get_file_offset() + 40
        opt = pe.OPTIONAL_HEADER.get_file_offset()
        self._move_bound_imports(pe, data, table, opt)
        if table + 40 > pe.OPTIONAL_HEADER.SizeOfHeaders or any(data[table:table + 40]):
            raise PatchError("no room in the PE header for a new section")
        raw_off = _align(len(data), file_align)
        raw_size = _align(len(payload), file_align)
        header = struct.pack("<8sIIIIIIHHI", SECTION_NAME, len(payload), rva, raw_size, raw_off,
                             0, 0, 0, 0, SECTION_FLAGS)
        data[table:table + 40] = header
        nsec_off = pe.FILE_HEADER.get_file_offset() + 2
        struct.pack_into("<H", data, nsec_off, pe.FILE_HEADER.NumberOfSections + 1)
        struct.pack_into("<I", data, opt + 56, _align(rva + len(payload), sec_align))  # SizeOfImage
        struct.pack_into("<I", data, opt + 8, pe.OPTIONAL_HEADER.SizeOfInitializedData + raw_size)
        data.extend(b"\0" * (raw_off - len(data)))
        data.extend(payload + b"\0" * (raw_size - len(payload)))
        return data

    @staticmethod
    def _move_bound_imports(pe, data: bytearray, table: int, opt: int) -> None:
        """The linker puts the bound-import table right after the section headers:
        shift it 40 bytes to make room for one more header. Its contents use
        offsets relative to its own start, so moving it whole keeps it valid."""
        dirs = pe.OPTIONAL_HEADER.DATA_DIRECTORY
        if len(dirs) <= 11 or not dirs[11].Size or dirs[11].VirtualAddress != table:
            return
        size = dirs[11].Size
        end = table + size
        if end + 40 > pe.OPTIONAL_HEADER.SizeOfHeaders or any(data[end:end + 40]):
            return
        blob = bytes(data[table:end])
        data[table:end + 40] = b"\0" * 40 + blob
        struct.pack_into("<I", data, opt + 96 + 11 * 8, table + 40)

    # ---- saving --------------------------------------------------------------------------
    def save(self, path: str) -> str:
        """Write the patched program to ``path`` (never over the original)."""
        src = self.img.path
        if src and os.path.exists(path) and os.path.samefile(src, path):
            raise PatchError("choose a new file name: the original EXE is never overwritten")
        blob = self.build()
        PEImage(blob)  # must still load
        with open(path, "wb") as fh:
            fh.write(blob)
        return path


def default_output_name(path: str) -> str:
    stem, ext = os.path.splitext(path)
    out = f"{stem}_patched{ext or '.exe'}"
    n = 2
    while os.path.exists(out):
        out = f"{stem}_patched{n}{ext or '.exe'}"
        n += 1
    return out
