"""Build small synthetic VB6-style PE files for tests.

These are not runnable programs; they only contain the PE headers, an import of
MSVBVM60.DLL!ThunRTMain, the standard VB entry stub and the VB structures the
parser reads.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

IMAGE_BASE = 0x400000
SECT_RVA = 0x1000
FILE_ALIGN = 0x200
SECT_ALIGN = 0x1000
HEADERS_SIZE = 0x400


def _guid(n: int) -> bytes:
    return struct.pack("<IHH8s", 0x11112222 + n, 0x3333, 0x4444, bytes(range(8)))


@dataclass
class ControlSpec:
    name: str
    # per event slot: None = no handler, int = index of the handling method
    events: list[int | None]
    stub: str = "pcode"  # "pcode" or "native"


@dataclass
class ObjectSpec:
    name: str
    object_type: int
    method_names: list[str | None] = field(default_factory=list)
    controls: list[ControlSpec] = field(default_factory=list)
    form_stream: bytes | None = None  # control stream for a form (see block())


def block(name: str, ctype: int, props: bytes = b"", array_index: int | None = None,
          prog_id: str | None = None, cid: int = 0) -> bytes:
    """One control block of a form stream, without its trailing separator."""
    n = name.encode("latin-1")
    if array_index is None:
        head = bytes([0, 0, cid]) + struct.pack("<H", len(n)) + n
    else:
        head = bytes([0, 0x80, 0x12]) + struct.pack("<H", array_index) + struct.pack("<H", len(n)) + n
    body = head + bytes([0, ctype])
    if prog_id is not None:
        body += vbstr(prog_id)
    body += props
    return struct.pack("<H", (len(body) + 3) & 0xFFFF) + body  # low 16 bits only, as VB does


def vbstr(s: str) -> bytes:
    b = s.encode("latin-1")
    return struct.pack("<H", len(b)) + b + b"\0"


class Section:
    def __init__(self) -> None:
        self.buf = bytearray()

    def va(self, off: int) -> int:
        return IMAGE_BASE + SECT_RVA + off

    def alloc(self, data: bytes, align: int = 4) -> int:
        while len(self.buf) % align:
            self.buf.append(0)
        off = len(self.buf)
        self.buf += data
        return self.va(off)

    def patch(self, va: int, data: bytes) -> None:
        off = va - self.va(0)
        self.buf[off : off + len(data)] = data

    def cstr(self, s: str) -> int:
        return self.alloc(s.encode("latin-1") + b"\0", 1)


def _method_body(s: "Section", iat: int, native: bool, j: int) -> int:
    """Native: a tiny real function. P-code: a body followed by its ProcDscInfo."""
    if native:
        text = f"Hello{j}".encode("utf-16-le")
        lit = s.alloc(struct.pack("<I", len(text)) + text + b"\0\0") + 4
        code = (b"\x55\x8b\xec\x68" + struct.pack("<I", lit) + b"\xff\x15" + struct.pack("<I", iat)
                + b"\x85\xc0\x74\x01\x40\x5d\xc2\x04\x00")
        return s.alloc(code, 16)
    body = bytes([0xF4, j & 0xFF, 0x13, 0x00])  # placeholder p-code
    s.alloc(body, 4)
    return s.alloc(struct.pack("<IHHH", 0, 4, 0x10, len(body)) + b"\0" * 6, 1)


def build_vb6_exe(
    project_name: str = "Project1",
    exe_name: str = "Project1",
    description: str = "",
    objects: list[ObjectSpec] | None = None,
    native: bool = False,
    declares: list[tuple[str, str]] | None = None,
    entry_stub: bool = True,
) -> bytes:
    objects = objects or []
    declares = declares or []
    s = Section()

    # --- imports: MSVBVM60.DLL!ThunRTMain -----------------------------------
    hint_name = s.alloc(struct.pack("<H", 0) + b"ThunRTMain\0", 2)
    ilt = s.alloc(struct.pack("<II", hint_name - IMAGE_BASE, 0))
    iat = s.alloc(struct.pack("<II", hint_name - IMAGE_BASE, 0))
    dll_name = s.cstr("MSVBVM60.DLL")
    import_dir = s.alloc(
        struct.pack("<IIIII", ilt - IMAGE_BASE, 0, 0, dll_name - IMAGE_BASE, iat - IMAGE_BASE)
        + b"\0" * 20
    )

    # --- entry point: push VBHeader / call ThunRTMain stub ---------------------
    ep = s.alloc(b"\0" * 10, 16)
    stub = s.alloc(b"\xff\x25" + struct.pack("<I", iat), 4)

    # --- strings, method names, controls ---------------------------------------
    obj_desc_size, obj_info_size, opt_size, ctl_size = 0x30, 0x38, 0x40, 0x28
    obj_array = s.alloc(b"\0" * (obj_desc_size * len(objects)))
    object_table = s.alloc(b"\0" * 0x54)
    project_info = s.alloc(b"\0" * 0x23C)

    for i, spec in enumerate(objects):
        desc_va = obj_array + i * obj_desc_size
        name_va = s.cstr(spec.name)
        name_ptrs = [s.cstr(n) if n else 0 for n in spec.method_names]
        names_va = s.alloc(struct.pack(f"<{len(name_ptrs)}I", *name_ptrs)) if name_ptrs else 0
        # fake method bodies: 0x10 bytes each
        method_addrs = [_method_body(s, iat, native, j) for j, _ in enumerate(spec.method_names)]
        methods_va = s.alloc(struct.pack(f"<{len(method_addrs)}I", *method_addrs)) if method_addrs else 0

        stub_engine = 0x401000
        has_opt = bool(spec.object_type & 0x02)
        info_va = s.alloc(b"\0" * (obj_info_size + (opt_size if has_opt else 0)))
        s.patch(
            info_va,
            struct.pack(
                "<HHIIIIIIIHHIHHIII",
                1, i, object_table, 0, 0, 0xFFFFFFFF, 0, desc_va, project_info,
                len(method_addrs), 0, methods_va, 0, 0, 0, 0, 0,
            ),
        )
        if has_opt and spec.controls:
            ctl_array = s.alloc(b"\0" * (ctl_size * len(spec.controls)))
            for k, c in enumerate(spec.controls):
                cname = s.cstr(c.name)
                slots = []
                for ev in c.events:
                    if ev is None:
                        slots.append(0)
                        continue
                    target = method_addrs[ev]
                    if c.stub == "native":
                        at = s.alloc(b"\0" * 13, 1)
                        rel = target - (at + 13)
                        s.patch(at, b"\x81\x6c\x24\x04" + struct.pack("<I", 0x3F) + b"\xe9" + struct.pack("<i", rel))
                    else:
                        at = s.alloc(b"\xb8" + struct.pack("<I", 0x3F) + b"\x66\x3d\x33\xc0\xba"
                                     + struct.pack("<I", target) + b"\x68" + struct.pack("<I", stub_engine)
                                     + b"\xc3", 1)
                    slots.append(at)
                ev_table = s.alloc(
                    struct.pack("<6I", 0, ctl_array + k * ctl_size, info_va, 0, 0, 0)
                    + struct.pack(f"<{len(slots)}I", *slots)
                )
                guid_va = s.alloc(_guid(k))
                s.patch(
                    ctl_array + k * ctl_size,
                    struct.pack("<HHHHIHHHHIIIII", 0x40, len(slots), 0x40, 0, guid_va, k, 0, 0, 0, 0,
                                ev_table, 0, cname, k),
                )
            opt = struct.pack(
                "<IIIIIIIIIIHHHHIIII",
                0, 0, 0, 0, 0, 0, 0, 0, len(spec.controls), ctl_array, 0, 0, 0, 0, 0, 0, 0, 0,
            )
            s.patch(info_va + obj_info_size, opt)

        s.patch(
            desc_va,
            struct.pack(
                "<12I", info_va, 0xFFFFFFFF, 0, 0, 0, 0, name_va,
                len(spec.method_names), names_va, 0, spec.object_type, 0,
            ),
        )

    # --- external table (Declare) ----------------------------------------------
    ext_table = 0
    if declares:
        entries = []
        for lib, fn in declares:
            data = s.alloc(struct.pack("<II", s.cstr(lib), s.cstr(fn)))
            entries.append(struct.pack("<II", 7, data))
        ext_table = s.alloc(b"".join(entries))

    gui_entries = []
    for i, spec in enumerate(objects):
        if spec.form_stream is None:
            continue
        goi = (struct.pack("<IB", 0x0031CCFF, 0) + _guid(i) + _guid(50 + i) + _guid(70 + i)
               + b"\0" * 36 + struct.pack("<I", len(spec.form_stream)))
        form_va = s.alloc(goi + spec.form_stream)
        gui_entries.append(struct.pack("<I", 0x50) + _guid(i) + b"\0" * 16
                           + struct.pack("<III", i, 0, 0) + _guid(i) + struct.pack("<IIII", 0, 0, form_va, 0))
    gui_table = s.alloc(b"".join(gui_entries)) if gui_entries else 0

    proj_name_va = s.cstr(project_name)
    s.patch(
        object_table,
        struct.pack("<6I", 0, 0, 0, 0, 0, 0) + _guid(99)
        + struct.pack("<HHHHIIIIIIIII", 0, len(objects), len(objects), len(objects), obj_array,
                      0, 0, 0, proj_name_va, 0x409, 0, 0, 2),
    )
    path = "C:\\Program Files\\Microsoft Visual Studio\\VB98\\VB6.OLB".encode("utf-16-le")
    s.patch(
        project_info,
        struct.pack("<9I", 0x1F4, object_table, 0, 0, 0, 0, 0, 0, 0x401000 if native else 0)
        + path.ljust(528, b"\0")
        + struct.pack("<II", ext_table, len(declares)),
    )

    # --- VB header + trailing strings -----------------------------------------
    hdr = s.alloc(b"\0" * 0x68)
    strings = {}
    for key, val in (("desc", description), ("exe", exe_name), ("help", ""), ("name", project_name)):
        strings[key] = (s.cstr(val) - hdr) if val else 0
    form_count = len(gui_entries)
    s.patch(
        hdr,
        b"VB5!" + struct.pack("<H", 0x2F) + b"*\0".ljust(14, b"\0") + b"~\0".ljust(14, b"\0")
        + struct.pack("<HII", 0x2E, 0x409, 0)
        + struct.pack("<IIIIII", 0, project_info, 0, 0, 0, 1)
        + struct.pack("<HHI", form_count, 0, 1)
        + struct.pack("<III", gui_table, 0, 0)
        + struct.pack("<IIII", strings["desc"], strings["exe"], strings["help"], strings["name"]),
    )
    if entry_stub:
        s.patch(ep, b"\x68" + struct.pack("<I", hdr) + b"\xe8" + struct.pack("<i", stub - (ep + 10)))
    else:
        s.patch(ep, b"\xc3")

    return _wrap_pe(bytes(s.buf), ep - IMAGE_BASE, import_dir - IMAGE_BASE)


def _wrap_pe(body: bytes, ep_rva: int, import_rva: int) -> bytes:
    raw_size = (len(body) + FILE_ALIGN - 1) // FILE_ALIGN * FILE_ALIGN
    virt_size = (len(body) + SECT_ALIGN - 1) // SECT_ALIGN * SECT_ALIGN
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)
    coff = struct.pack("<HHIIIHH", 0x14C, 1, 0, 0, 0, 0xE0, 0x10F)
    opt = struct.pack(
        "<HBBIIIIIIIIIHHHHHHIIIIHHIIIIII",
        0x10B, 6, 0, raw_size, 0, 0, ep_rva, SECT_RVA, SECT_RVA, IMAGE_BASE,
        SECT_ALIGN, FILE_ALIGN, 4, 0, 1, 0, 4, 0, 0,
        SECT_RVA + virt_size, HEADERS_SIZE, 0, 2, 0,
        0x100000, 0x1000, 0x100000, 0x1000, 0, 16,
    )
    dirs = bytearray(16 * 8)
    struct.pack_into("<II", dirs, 8, import_rva, 40)
    sect = struct.pack(
        "<8sIIIIIIHHI", b".text", len(body), SECT_RVA, raw_size, HEADERS_SIZE, 0, 0, 0, 0, 0xE0000020
    )
    headers = bytes(dos) + b"PE\0\0" + coff + opt + bytes(dirs) + sect
    headers = headers.ljust(HEADERS_SIZE, b"\0")
    return headers + body.ljust(raw_size, b"\0")
