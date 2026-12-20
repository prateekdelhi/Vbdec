"""Recover the control tree and properties of compiled VB5/VB6 forms.

Layout of a form's data (reached through ``GuiTableEntry.lp_form_data``)::

    GuiObjectInfo (0x5D bytes, last field = stream length)
    control block (the form itself)
    0xFF <scope bytes>
    control block
    0xFF <scope bytes>
    ...
    0xFF 0x04                       end of form

Control block::

    +0  u16  Length (low 16 bits only; counts the block and its 0xFF)
    +2  u8   unknown
    +3  u8   flags (0x80 = element of a control array)
    plain   : +4 u8 id, +5 u16 n, +7 name[n], u8 ?, u8 cType, properties...
    array   : +5 u16 Index, +7 u16 n, +9 name[n], u8 ?, u8 cType, properties...
    external (cType 255): a string with the ProgID precedes the properties

Scope bytes after 0xFF: 01 = the control just read opens a child list,
02/03 = next sibling, each further 02/03 closes one level, 05 = menus follow,
04 = end of form. A menu that has items (marked by property 7) opens them with
a single 02. Checked against the .frm sources of real programs: every control
lands under the right parent.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

from ..pe import PEError, PEImage
from .formprops import (
    BOOL,
    CLIENT,
    COLOR,
    CTYPE_EXTERNAL,
    CTYPE_MENU,
    FLAGS,
    FONT,
    I16,
    I32,
    LIST,
    PICTURE,
    POS,
    PROPERTY_TABLE,
    WSTR,
    SCALEMODE,
    SINGLE,
    SKIP1,
    STR,
    STR_COMBO_TEXT,
    U8,
    U16,
    control_type_name,
)
from .structures import GuiObjectInfo

SEP = 0xFF
SCOPE_OPEN = 0x01
SCOPE_02 = 0x02
SCOPE_03 = 0x03
SCOPE_END = 0x04
SCOPE_MENU = 0x05
MAX_CONTROLS = 20000


class FormError(Exception):
    pass


@dataclass
class FrxItem:
    offset: int
    data: bytes  # bytes exactly as they go into the .frx


@dataclass
class Font:
    name: str
    size: float
    charset: int
    weight: int
    italic: bool
    underline: bool
    strikethrough: bool


@dataclass
class FormProperty:
    name: str
    kind: str
    value: Any
    frx: FrxItem | None = None
    va: int | None = None  # where the encoded value sits in the image (for patching)
    size: int = 0  # encoded size in bytes


@dataclass
class FormControl:
    name: str
    ctype: int
    offset: int  # VA of the block
    length: int
    prog_id: str | None = None  # for external (OCX) controls
    array_index: int | None = None
    control_id: int | None = None
    properties: list[FormProperty] = field(default_factory=list)
    unparsed: bytes = b""  # property bytes after the first unknown opcode
    unparsed_opcode: int | None = None
    markers: set[str] = field(default_factory=set)  # e.g. "<submenu>"
    children: list[FormControl] = field(default_factory=list)

    @property
    def type_name(self) -> str:
        if self.ctype == CTYPE_EXTERNAL:
            return self.prog_id or "Unknown.Control"
        return "VB." + control_type_name(self.ctype)

    @property
    def is_menu(self) -> bool:
        return self.ctype == CTYPE_MENU

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()

    def prop(self, name: str) -> Any:
        for p in self.properties:
            if p.name == name:
                return p.value
        return None


@dataclass
class FormData:
    root: FormControl
    frx: list[FrxItem]
    header: GuiObjectInfo
    warnings: list[str] = field(default_factory=list)
    form_va: int = 0  # GuiObjectInfo header; the control stream follows it
    gui_entry_va: int = 0  # GuiTable entry that points at form_va

    @property
    def frx_bytes(self) -> bytes:
        return b"".join(i.data for i in self.frx)


# ---------------------------------------------------------------------------


class _Reader:
    def __init__(self, data: bytes, base_va: int):
        self.data = data
        self.base = base_va
        self.pos = 0

    def need(self, n: int) -> None:
        if self.pos + n > len(self.data):
            raise FormError(f"stream overrun at {self.va:#x}")

    @property
    def va(self) -> int:
        return self.base + self.pos

    def u8(self) -> int:
        self.need(1)
        v = self.data[self.pos]
        self.pos += 1
        return v

    def unpack(self, fmt: str):
        size = struct.calcsize("<" + fmt)
        self.need(size)
        v = struct.unpack_from("<" + fmt, self.data, self.pos)
        self.pos += size
        return v if len(v) > 1 else v[0]

    def take(self, n: int) -> bytes:
        self.need(n)
        b = self.data[self.pos : self.pos + n]
        self.pos += n
        return b

    def vbstr(self) -> str:
        """u16 length, text, NUL. ASCII normally; UTF-16 if the ASCII reading
        does not land on the terminating NUL."""
        n = self.unpack("H")
        p, d = self.pos, self.data
        if p + n < len(d) and d[p + n] == 0 and 0 not in d[p : p + n]:
            return self.take(n + 1)[:-1].decode("latin-1")
        if self.pos + 2 * n + 1 < len(self.data) and self.data[self.pos + 2 * n] == 0:
            return self.take(2 * n + 1)[:-1].decode("utf-16-le", errors="replace")
        raise FormError(f"bad string at {self.va - 2:#x}")


class _FrxWriter:
    def __init__(self) -> None:
        self.items: list[FrxItem] = []
        self.cursor = 0

    def add(self, data: bytes) -> FrxItem:
        item = FrxItem(self.cursor, data)
        self.items.append(item)
        self.cursor += len(data)
        return item


def _num(v: float):
    """A Single as VB writes it in a .frm: whole numbers without a fraction."""
    v = float(f"{v:.7g}")
    return int(v) if v.is_integer() else v


def _user_scale(ctl: FormControl) -> None:
    """ScaleWidth / ScaleHeight from the twips-per-unit factors of a user scale and the
    client area (a form's ClientWidth, or a control's size inside its 3D border)."""
    fx = next((p for p in ctl.properties if p.name == "<twips_x>"), None)
    fy = next((p for p in ctl.properties if p.name == "<twips_y>"), None)
    if fx is None or fy is None:
        return
    border = 0 if ctl.prop("BorderStyle") == 0 else 60
    cw = ctl.prop("ClientWidth") or ((ctl.prop("Width") or 0) - border)
    ch = ctl.prop("ClientHeight") or ((ctl.prop("Height") or 0) - border)
    at = ctl.properties.index(fx)
    ctl.properties = [p for p in ctl.properties if p.name not in ("<twips_x>", "<twips_y>")]
    if fx.value and fy.value and cw > 0 and ch > 0:
        ctl.properties[at:at] = [FormProperty("ScaleWidth", SINGLE, _num(cw / fx.value)),
                                 FormProperty("ScaleHeight", SINGLE, _num(ch / fy.value))]


def _read_value(r: _Reader, kind: str, frx: _FrxWriter) -> tuple[Any, FrxItem | None]:
    if kind == U8 or kind == SKIP1:
        return r.u8(), None
    if kind == BOOL:
        return (r.u8() != 0), None
    if kind == I16:
        return r.unpack("h"), None
    if kind in (U16, FLAGS):
        return r.unpack("H"), None
    if kind == I32:
        return r.unpack("i"), None
    if kind == COLOR:
        return r.unpack("I"), None
    if kind == SINGLE:
        return r.unpack("f"), None
    if kind == STR:
        return r.vbstr(), None
    if kind == WSTR:
        n = r.unpack("H")
        return r.take(2 * n).decode("utf-16-le", errors="replace"), None
    if kind == POS:
        vals = r.unpack("4h")
        if vals[0] == -32768:
            r.pos -= 6  # escape: the four values are i32, starting 2 bytes in
            vals = r.unpack("4i")
        return dict(zip(("Left", "Top", "Width", "Height"), vals)), None
    if kind == CLIENT:
        vals = r.unpack("4i")
        return dict(zip(("ClientLeft", "ClientTop", "ClientWidth", "ClientHeight"), vals)), None
    if kind == SCALEMODE:
        mode = r.u8()
        out: dict[str, Any] = {"ScaleMode": mode}
        if mode == 0:  # a user scale: a pad byte, then ScaleLeft, ScaleTop and twips per unit (x, y)
            r.u8()
            left, top, fx, fy = r.unpack("4f")
            out.update({"ScaleLeft": _num(left), "ScaleTop": _num(top), "<twips_x>": fx, "<twips_y>": fy})
        return out, None
    if kind == FONT:
        _u0, charset, _u2, style, weight, size = r.unpack("BBBBHI")
        name = r.take(r.u8()).decode("latin-1")
        return Font(name, size / 10000, charset, weight, bool(style & 2), bool(style & 4), bool(style & 8)), None
    if kind == PICTURE:
        start = r.pos
        n = r.unpack("I")
        if n == 0xFFFFFFFF:
            return None, None
        r.take(n)
        item = frx.add(r.data[start : r.pos])
        return f"<picture {n - 8} bytes>", item
    if kind == LIST:
        start = r.pos
        count = r.unpack("H")
        if count:  # longest item's length; an empty list stores only its count
            r.unpack("H")
        items = [r.take(r.unpack("H")).decode("latin-1") for _ in range(count)]
        item = frx.add(r.data[start : r.pos])
        return items, item
    raise FormError(f"unknown payload kind {kind}")


def _parse_properties(ctl: FormControl, r: _Reader, end: int, frx: _FrxWriter) -> None:
    _parse_property_stream(ctl, r, end, frx)
    _user_scale(ctl)


def _parse_property_stream(ctl: FormControl, r: _Reader, end: int, frx: _FrxWriter) -> None:
    table = PROPERTY_TABLE.get(ctl.ctype, {})
    while r.pos < end:
        start = r.pos
        op = r.u8()
        spec = table.get(op)
        if spec is None:
            ctl.unparsed_opcode = op
            ctl.unparsed = r.data[start:end]
            r.pos = end
            return
        name, kind = spec
        if kind == STR_COMBO_TEXT:
            if ctl.prop("Style") == 2:  # drop-down list: no text stored
                continue
            kind = STR
        value_va = r.va
        try:
            value, item = _read_value(r, kind, frx)
        except FormError:
            ctl.unparsed_opcode = op
            ctl.unparsed = r.data[start:end]
            r.pos = end
            return
        if r.pos > end:
            ctl.unparsed_opcode = op
            ctl.unparsed = r.data[start:end]
            r.pos = end
            return
        if name == "<index>":
            if ctl.array_index is None:
                ctl.array_index = value
            continue
        if name == "<flags>":
            if value & 0x20:
                ctl.properties.append(FormProperty("AutoRedraw", BOOL, True))
            continue
        size = r.va - value_va
        if isinstance(value, dict):  # composite (position, client area, scale)
            for k, v in value.items():
                if k == "ScaleMode" and v == 1:
                    continue  # twips: the default, VB does not write it
                ctl.properties.append(FormProperty(k, kind, v, None, value_va, size))
            continue
        if kind == STR and isinstance(value, str) and ("\r" in value or "\n" in value):
            # A .frm line cannot hold line breaks: VB keeps such text in the .frx,
            # with a u16 length for TextBox.Text and a u32 length otherwise.
            raw = value.encode("latin-1", errors="replace")
            if name == "Text" and len(raw) < 0xFF:
                head = bytes([len(raw)])
            elif name == "Text" and len(raw) < 0x10000:
                head = b"\xff" + struct.pack("<H", len(raw))
            else:
                head = struct.pack("<I", len(raw))
            item = frx.add(head + raw)
        if name.startswith("<"):
            ctl.markers.add(name)
            continue
        ctl.properties.append(FormProperty(name, kind, value, item, value_va, size))


OCX_SIGNATURE = b"\x21\x43\x34\x12"  # 0x12344321


def _parse_external(ctl: FormControl, blob: bytes, frx: _FrxWriter) -> None:
    """An OCX control's data is its own persisted stream: keep it whole in the
    .frx, and read the extent/version header VB writes around it."""
    at = blob.find(OCX_SIGNATURE)
    if at >= 0 and at + 0x18 <= len(blob):
        _sig, _res, ext_x, ext_y, _r2, version = struct.unpack_from("<6I", blob, at)
        ctl.properties.append(FormProperty("_ExtentX", I32, ext_x))
        ctl.properties.append(FormProperty("_ExtentY", I32, ext_y))
        ctl.properties.append(FormProperty("_Version", I32, version))
    if blob:
        item = frx.add(struct.pack("<I", len(blob)) + blob)
        ctl.properties.append(FormProperty("OleObjectBlob", "blob", f"<{len(blob)} bytes>", item))


def _sep_offset(data: bytes, start: int, length: int, stream_end: int) -> int:
    """Find the separator of a block; ``Length`` keeps only its low 16 bits."""

    def ok(p: int) -> bool:
        return p + 1 < len(data) and data[p] == SEP and 1 <= data[p + 1] <= 5

    # Length counts the block and its 0xFF, so the 0xFF sits at start + Length - 1.
    cands = [start + length - 1 + k * 0x10000 for k in range(256)]
    cands = [p for p in cands if p < stream_end]
    if cands and ok(cands[0]):
        return cands[0]
    hits = [p for p in cands[1:] if ok(p)]
    if len(hits) == 1:
        return hits[0]
    raise FormError(f"no scope separator after the control block at offset {start:#x}")


def _read_block(r: _Reader, stream_end: int, frx: _FrxWriter) -> tuple[FormControl, int]:
    start = r.pos
    va = r.va
    length = r.unpack("H")
    sep = _sep_offset(r.data, start, length, stream_end)
    _unknown = r.u8()
    flags = r.u8()
    array_index = control_id = None
    if flags == 0x80:
        r.u8()  # selector byte, constant per array group
        array_index = r.unpack("H")
    else:
        control_id = r.u8()
    name = r.take(r.unpack("H")).decode("latin-1")
    r.u8()  # unknown
    ctype = r.u8()
    ctl = FormControl(name=name, ctype=ctype, offset=va, length=sep - start,
                      array_index=array_index, control_id=control_id)
    if ctype == CTYPE_EXTERNAL:
        ctl.prog_id = r.vbstr()
        _parse_external(ctl, r.data[r.pos : sep], frx)
        r.pos = sep
        return ctl, sep
    _parse_properties(ctl, r, sep, frx)
    r.pos = sep
    return ctl, sep


def parse_form_stream(data: bytes, base_va: int) -> tuple[FormControl, list[FrxItem], list[str]]:
    """Parse a control stream (``data`` starts at the first control block)."""
    r = _Reader(data, base_va)
    frx = _FrxWriter()
    warnings: list[str] = []
    stack: list[FormControl] = []
    root: FormControl | None = None
    count = 0
    while True:
        if count > MAX_CONTROLS:
            raise FormError("too many controls; stream looks corrupt")
        ctl, _sep = _read_block(r, len(data), frx)
        count += 1
        if root is None:
            root = ctl
        elif stack:
            stack[-1].children.append(ctl)
        else:
            raise FormError(f"control {ctl.name} has no parent (nesting rule failed)")
        if ctl.unparsed and ctl.ctype != CTYPE_EXTERNAL:  # OCX data is opaque by design
            warnings.append(
                f"{ctl.name}: stopped at unknown property opcode {ctl.unparsed_opcode} "
                f"({len(ctl.unparsed)} bytes kept raw)"
            )

        if r.u8() != SEP:
            raise FormError(f"expected 0xFF at {r.va - 1:#x}")
        run = [r.u8()]
        while (
            run[-1] != SCOPE_END
            and r.pos < len(data)
            and data[r.pos] in (SCOPE_02, SCOPE_03, SCOPE_END, SCOPE_MENU)
            and not _looks_like_block(data, r.pos)
        ):
            run.append(r.u8())
        ended = run[-1] == SCOPE_END
        scope = [b for b in run if b not in (SCOPE_END, SCOPE_MENU)] or [b for b in run if b == SCOPE_MENU]
        if not scope:
            break
        first = scope[0]
        if first == SCOPE_OPEN:
            stack.append(ctl)
        elif first == SCOPE_02 and len(scope) == 1 and ctl.is_menu and "<submenu>" in ctl.markers:
            stack.append(ctl)  # a menu with a submenu opens its first child
        elif first in (SCOPE_02, SCOPE_03, SCOPE_MENU):
            pops = len(scope) - 1  # every 02/03 after the first closes a level (05 marks a menu)
            if pops > len(stack):
                raise FormError(f"scope separator after {ctl.name} closes more levels than are open")
            if pops:
                del stack[-pops:]
        else:
            raise FormError(f"unknown scope byte {first:#x} after {ctl.name}")
        if ended:
            break
    return _finish(root, frx, warnings, r)


def _looks_like_block(data: bytes, p: int) -> bool:
    """True if a control block plausibly starts at ``p`` (its separator lines up)."""
    if p + 2 > len(data):
        return False
    length = int.from_bytes(data[p : p + 2], "little")
    if length < 8:
        return False
    # the block's control name must be an identifier
    q = p + 4 + (3 if data[p + 3] == 0x80 else 1)
    if q + 2 > len(data):
        return False
    n = int.from_bytes(data[q : q + 2], "little")
    name = data[q + 2 : q + 2 + n]
    if not 0 < n <= 40 or len(name) != n or not (name[:1].isalpha() and
                                                 all(c == 0x5F or chr(c).isalnum() for c in name)):
        return False
    try:
        _sep_offset(data, p, length, len(data))
        return True
    except FormError:
        return False


def _finish(root, frx, warnings, r: _Reader):
    if root is None:
        raise FormError("empty form stream")
    if len(r.data) - r.pos > 8:  # a few padding bytes after 0xFF 0x04 are normal
        warnings.append(f"{len(r.data) - r.pos} bytes after the end of the form stream")
    return root, frx.items, warnings


def read_form(img: PEImage, form_va: int) -> FormData:
    hdr = GuiObjectInfo.parse(img.read(form_va, GuiObjectInfo.size()), form_va)
    start = form_va + GuiObjectInfo.size()
    n = hdr.properties_length
    if n <= 0 or n > 64 * 1024 * 1024:
        raise FormError(f"implausible form stream length {n}")
    try:
        data = img.read(start, n)
    except PEError as exc:
        raise FormError(str(exc)) from exc
    root, frx, warnings = parse_form_stream(data, start)
    return FormData(root=root, frx=frx, header=hdr, warnings=warnings, form_va=form_va)
