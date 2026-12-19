"""Reader for MSFT-format COM type libraries (.tlb, .olb, or a TYPELIB resource in a DLL).

Only what the decompiler needs: every interface with its GUID, name and
members (name, vtable offset, get/put/method, parameter names). That turns
``call [eax+0xA4]`` on a TextBox into ``Text1.Text = ...``.

Layout reference: the documented MSFT format as implemented by Wine
(dlls/oleaut32/typelib.h). Point the decompiler at a type library you have a
licence for (for example VB6.OLB from a Visual Basic 6 installation); none is
shipped with vbdec.
"""
from __future__ import annotations

import struct
import uuid
from dataclasses import dataclass, field

MSFT_MAGIC = b"MSFT"
TKIND = {0: "enum", 1: "record", 2: "module", 3: "interface", 4: "dispatch", 5: "coclass", 6: "alias",
         7: "union"}
INVOKE = {1: "method", 2: "get", 4: "let", 8: "set"}
TYPEFLAG_FDUAL = 0x40
TYPEINFO_SIZE = 0x64


class TypeLibError(Exception):
    pass


@dataclass
class Member:
    name: str
    memid: int
    vtable_offset: int
    invoke: str  # method / get / let / set
    params: list[str] = field(default_factory=list)
    param_types: list[int | None] = field(default_factory=list)  # VARTYPE of simple ByVal params
    param_refs: list[int | None] = field(default_factory=list)  # VARTYPE a ByRef param points at
    ret_type: int | None = None  # VARTYPE of the [retval] parameter (a Function's result)


@dataclass
class TypeInfo:
    name: str
    kind: str
    guid: str  # upper-case, no braces
    flags: int
    vtable_size: int
    members: list[Member] = field(default_factory=list)
    base: str | None = None  # name of the base interface, when known

    def member_at(self, offset: int, invoke: str | None = None) -> Member | None:
        best = None
        for m in self.members:
            if m.vtable_offset == offset:
                if invoke is None or m.invoke == invoke:
                    return m
                best = best or m
        return best


@dataclass
class TypeLib:
    name: str
    guid: str
    types: list[TypeInfo]

    def by_guid(self) -> dict[str, TypeInfo]:
        return {t.guid: t for t in self.types if t.guid}

    def by_name(self) -> dict[str, TypeInfo]:
        return {t.name.lower(): t for t in self.types}


def _guid(raw: bytes) -> str:
    return str(uuid.UUID(bytes_le=raw)).upper()


def extract_typelib(data: bytes) -> bytes:
    """Raw MSFT data from a .tlb/.olb file or from the TYPELIB resource of a PE file."""
    if data[:4] == MSFT_MAGIC:
        return data
    if data[:2] == b"MZ":
        import pefile

        try:
            pe = pefile.PE(data=data, fast_load=True)
            pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        except pefile.PEFormatError as exc:
            raise TypeLibError(f"not a valid DLL/OCX: {exc}") from exc
        root = getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)
        for entry in root.entries if root else []:
            if entry.name is not None and str(entry.name).upper() == "TYPELIB":
                for sub in entry.directory.entries:
                    for lang in sub.directory.entries:
                        d = lang.data.struct
                        blob = pe.get_data(d.OffsetToData, d.Size)
                        if blob[:4] == MSFT_MAGIC:
                            return blob
    raise TypeLibError("no MSFT type library found (SLTG and other formats are not supported)")


class _Reader:
    def __init__(self, data: bytes):
        self.d = data

    def i32(self, off: int) -> int:
        return struct.unpack_from("<i", self.d, off)[0]

    def u32(self, off: int) -> int:
        return struct.unpack_from("<I", self.d, off)[0]

    def i16(self, off: int) -> int:
        return struct.unpack_from("<h", self.d, off)[0]


def parse_typelib(data: bytes) -> TypeLib:
    try:
        return _parse(extract_typelib(data))
    except (struct.error, IndexError, ValueError) as exc:
        raise TypeLibError(f"damaged type library: {exc}") from exc


def _parse(data: bytes) -> TypeLib:
    r = _Reader(data)
    if r.u32(4) != 0x00010002:
        raise TypeLibError("unsupported MSFT version")
    posguid = r.i32(8)
    varflags = r.i32(20)
    n_types = r.i32(32)
    name_off = r.i32(56)
    header_size = 0x54 + (4 if varflags & 0x100 else 0)
    offsets_at = header_size
    seg_at = offsets_at + 4 * n_types
    segs = [(r.i32(seg_at + 16 * i), r.i32(seg_at + 16 * i + 4)) for i in range(15)]
    p_typeinfo, _, _, p_reftab, _, p_guidtab, _, p_names, p_strings, p_typdesc = (s[0] for s in segs[:10])

    def pointee(dt: int) -> int | None:
        """VARTYPE a VT_PTR type description points at (None when it is not a simple type)."""
        if dt < 0 or p_typdesc < 0:
            return None
        a, b = r.i32(p_typdesc + dt), r.i32(p_typdesc + dt + 4)
        if a & 0xFFFF != 26 or b >= 0:  # VT_PTR to a simple type only
            return None
        return b & 0x7FFF

    def name_at(off: int) -> str:
        if off < 0:
            return ""
        at = p_names + off
        n = r.i32(at + 8) & 0xFF
        return data[at + 12:at + 12 + n].decode("latin-1")

    def guid_at(off: int) -> str:
        if off < 0:
            return ""
        return _guid(data[p_guidtab + off:p_guidtab + off + 16])

    types: list[TypeInfo] = []
    base_hrefs: list[tuple[TypeInfo, int]] = []
    by_offset: dict[int, TypeInfo] = {}
    for i in range(n_types):
        at = p_typeinfo + TYPEINFO_SIZE * i
        typekind = r.i32(at)
        memoffset = r.i32(at + 4)
        c_element = r.i32(at + 0x18)
        n_funcs, n_vars = c_element & 0xFFFF, (c_element >> 16) & 0xFFFF
        t_guid = guid_at(r.i32(at + 0x2C))
        flags = r.i32(at + 0x30)
        t_name = name_at(r.i32(at + 0x34))
        c_impl = r.i16(at + 0x4C)
        vft = r.i16(at + 0x4E)
        datatype1 = r.i32(at + 0x54)
        ti = TypeInfo(t_name, TKIND.get(typekind & 0xF, "?"), t_guid, flags, vft)
        if n_funcs and memoffset > 0:
            ti.members = _functions(r, memoffset, n_funcs, n_vars, name_at, pointee)
        if c_impl and datatype1 >= 0:
            base_hrefs.append((ti, datatype1))
        types.append(ti)
        by_offset[TYPEINFO_SIZE * i] = ti
    # base interfaces: an href to a local type is its offset in the typeinfo table;
    # reftab entries (for coclasses) point at hrefs too.
    for ti, href in base_hrefs:
        if ti.kind in ("interface", "dispatch"):
            base = by_offset.get(href)
            if base is not None and base is not ti:
                ti.base = base.name
    return TypeLib(name_at(name_off), guid_at(posguid), types)


def _functions(r: _Reader, memoffset: int, n_funcs: int, n_vars: int, name_at, pointee=None) -> list[Member]:
    total = r.i32(memoffset)
    rec = memoffset + 4
    records = []
    for _ in range(n_funcs):
        size = r.i32(rec) & 0xFFFF
        if size <= 0:
            break
        records.append((rec, size))
        rec += size
    for _ in range(n_vars):  # skip variable records
        size = r.i32(rec) & 0xFFFF
        if size <= 0:
            break
        rec += size
    ids_at = memoffset + 4 + total
    names_at = ids_at + 4 * (n_funcs + n_vars)
    out = []
    for k, (at, size) in enumerate(records):
        vtoff = r.i16(at + 12) & 0xFFFF
        fkccic = r.i32(at + 16)
        n_args = r.i16(at + 20)
        invoke = INVOKE.get((fkccic >> 3) & 0xF, "method")
        memid = r.u32(ids_at + 4 * k)
        name = name_at(r.i32(names_at + 4 * k))
        params, types, refs, ret = [], [], [], None
        p_at = at + size - 12 * n_args
        for j in range(max(n_args, 0)):
            dt = r.i32(p_at + 12 * j)
            pname = name_at(r.i32(p_at + 12 * j + 4))
            pflags = r.i32(p_at + 12 * j + 8)
            ref = pointee(dt) if pointee else None
            if pflags & 0x8:  # PARAMFLAG_FRETVAL: the result, not a parameter in VB
                ret = ref
                continue
            params.append(pname)
            # a negative DataType is a simple type, its VARTYPE in the low word
            types.append(dt & 0x7FFF if dt < 0 else None)
            refs.append(ref)
        out.append(Member(name, memid, vtoff, invoke, params, types, refs, ret))
    return out


def load_typelib(path: str) -> TypeLib:
    with open(path, "rb") as fh:
        return parse_typelib(fh.read())
