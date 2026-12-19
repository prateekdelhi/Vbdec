"""Resources of a program: the PE resource section and the binary data of forms.

:func:`list_resources` returns every resource with a ready-to-use form of it:

* icons and cursors as ``.ico`` / ``.cur`` files (a group with all its images),
* bitmaps as ``.bmp`` files,
* string tables, version information, manifests and other text as text,
* images and text kept in custom resources (``CUSTOM`` / ``.res`` data),
* form data from the ``.frx`` part (pictures, icons, list items, long text).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .pe import PEImage

RT_NAMES = {
    1: "Cursor", 2: "Bitmap", 3: "Icon", 4: "Menu", 5: "Dialog", 6: "String table", 7: "Font directory",
    8: "Font", 9: "Accelerators", 10: "Raw data", 11: "Message table", 12: "Cursor group", 14: "Icon group",
    16: "Version", 17: "Dialog include", 19: "Plug and play", 20: "VxD", 21: "Animated cursor",
    22: "Animated icon", 23: "HTML", 24: "Manifest",
}

IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png"), (b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"\xff\xd8\xff", "jpg"),
    (b"BM", "bmp"), (b"\x00\x00\x01\x00", "ico"), (b"\x00\x00\x02\x00", "cur"),
    (b"\xd7\xcd\xc6\x9a", "wmf"), (b"\x01\x00\x00\x00", "emf"), (b"RIFF", "riff"),
)


@dataclass
class Resource:
    type: str  # "Icon group", "Bitmap", "CUSTOM", "Form data", ...
    name: str  # "30001", "#1", "frmMain.Picture1.Picture"
    lang: int | None
    raw: bytes  # the resource exactly as stored
    kind: str = "binary"  # image / text / binary
    ext: str = "bin"  # file extension for saving ``data``
    data: bytes = b""  # what to save: a complete .ico/.bmp/... file, or the raw bytes
    text: str = ""  # for kind "text": what to show
    address: int | None = None  # virtual address of the raw bytes
    details: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        lang = f" [{self.lang}]" if self.lang else ""
        return f"{self.type} {self.name}{lang}"

    @property
    def file_name(self) -> str:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in f"{self.type}_{self.name}")
        lang = f"_{self.lang}" if self.lang else ""
        return f"{safe}{lang}.{self.ext}"


def sniff_image(data: bytes) -> str | None:
    """File type of an image (or sound) by its first bytes."""
    for magic, ext in IMAGE_MAGIC:
        if data.startswith(magic):
            if ext == "emf" and data[40:44] != b" EMF":
                continue
            if ext == "riff":
                return "wav" if data[8:12] == b"WAVE" else "avi" if data[8:12] == b"AVI " else None
            if ext == "bmp" and (len(data) < 14 or struct.unpack_from("<I", data, 2)[0] > len(data) + 16):
                continue
            return ext
    return None


def _entries(img: PEImage):
    """(type id or name, name, lang, raw bytes, VA) for every leaf of the resource tree."""
    root = getattr(img.pe, "DIRECTORY_ENTRY_RESOURCE", None)
    if root is None:
        return
    for t in root.entries:
        tkey = t.id if t.name is None else str(t.name)
        for n in t.directory.entries if hasattr(t, "directory") else []:
            nkey = f"{n.id}" if n.name is None else str(n.name)
            for leaf in n.directory.entries if hasattr(n, "directory") else []:
                d = leaf.data.struct
                va = img.image_base + d.OffsetToData
                try:
                    raw = img.read(va, d.Size)
                except Exception:  # a broken entry: skip it, keep the rest
                    continue
                yield tkey, nkey, leaf.id, raw, va


def list_resources(img: PEImage, project=None) -> list[Resource]:
    leaves = list(_entries(img))
    by_type: dict = {}
    for tkey, nkey, lang, raw, va in leaves:
        by_type.setdefault(tkey, {})[nkey] = (raw, va, lang)
    icons = {k: v[0] for k, v in by_type.get(3, {}).items()}
    cursors = {k: v[0] for k, v in by_type.get(1, {}).items()}
    out: list[Resource] = []
    for tkey, nkey, lang, raw, va in leaves:
        tname = RT_NAMES.get(tkey, str(tkey)) if isinstance(tkey, int) else tkey
        r = Resource(tname, nkey, lang, raw, address=va, data=raw)
        try:
            _decode(r, tkey, nkey, icons, cursors, img)
        except (struct.error, ValueError, IndexError) as exc:
            r.kind, r.ext, r.data = "binary", "bin", raw
            r.details["error"] = str(exc)
        out.append(r)
    if project is not None:
        out += form_resources(project)
    return out


def _decode(r: Resource, tkey, nkey, icons: dict, cursors: dict, img: PEImage) -> None:
    raw = r.raw
    if tkey == 14:  # icon group -> .ico
        r.kind, r.ext, r.data = "image", "ico", _group_file(raw, icons, 1)
        r.details["images"] = struct.unpack_from("<H", raw, 4)[0]
    elif tkey == 12:  # cursor group -> .cur
        r.kind, r.ext, r.data = "image", "cur", _group_file(raw, cursors, 2)
    elif tkey == 3:  # one icon image
        r.kind, r.ext, r.data = "image", "ico", _single_icon(raw)
        w, h = _dib_size(raw)
        r.details["size"] = f"{w}x{h}"
    elif tkey == 1:  # one cursor image: hotspot first
        r.kind, r.ext, r.data = "image", "cur", _single_icon(raw[4:], hotspot=struct.unpack_from("<HH", raw, 0))
    elif tkey == 2:  # bitmap: a DIB without its file header
        r.kind, r.ext, r.data = "image", "bmp", _bmp_file(raw)
    elif tkey == 6:
        r.kind, r.ext = "text", "txt"
        r.text = "\n".join(f"{sid}\t{s}" for sid, s in string_table(raw, int(nkey)))
        r.data = r.text.encode("utf-8")
    elif tkey == 16:
        r.kind, r.ext = "text", "txt"
        r.text = version_text(img)
        r.data = r.text.encode("utf-8")
    elif tkey in (23, 24) or _is_text(raw):
        r.kind, r.ext = "text", "xml" if tkey == 24 else "html" if tkey == 23 else "txt"
        r.text = _as_text(raw)
    else:
        ext = sniff_image(raw)
        if ext:
            r.kind = "image" if ext not in ("wav", "avi") else "binary"
            r.ext = ext


def _dib_size(dib: bytes) -> tuple[int, int]:
    if dib.startswith(b"\x89PNG"):
        return struct.unpack(">II", dib[16:24])
    w, h = struct.unpack_from("<ii", dib, 4)
    return w, abs(h) // 2


def _group_file(grp: bytes, images: dict, kind: int) -> bytes:
    """GRPICONDIR + RT_ICON images -> an .ico (kind 1) / .cur (kind 2) file."""
    _res, _typ, count = struct.unpack_from("<HHH", grp, 0)
    entries, blobs = [], []
    for i in range(count):
        w, h, colors, _r, planes, bits, size, nid = struct.unpack_from("<BBBBHHIH", grp, 6 + 14 * i)
        blob = images.get(str(nid))
        if blob is None:
            continue
        if kind == 2:  # cursor image: hotspot in front, height doubled in the group entry
            planes, bits = struct.unpack_from("<HH", blob, 0)
            blob = blob[4:]
            h = h // 2 if h else h
        entries.append((w, h, colors, planes, bits, len(blob)))
        blobs.append(blob)
    head = struct.pack("<HHH", 0, kind, len(blobs))
    offset = 6 + 16 * len(blobs)
    dirs = b""
    for (w, h, colors, planes, bits, size) in entries:
        dirs += struct.pack("<BBBBHHII", w & 0xFF, h & 0xFF, colors, 0, planes, bits, size, offset)
        offset += size
    return head + dirs + b"".join(blobs)


def _single_icon(dib: bytes, hotspot: tuple[int, int] | None = None) -> bytes:
    w, h = _dib_size(dib)
    bits = struct.unpack_from("<H", dib, 14)[0] if not dib.startswith(b"\x89PNG") else 32
    planes_or_x, bits_or_y = hotspot if hotspot else (1, bits)
    return struct.pack("<HHH", 0, 2 if hotspot else 1, 1) + struct.pack(
        "<BBBBHHII", w & 0xFF, h & 0xFF, 0, 0, planes_or_x, bits_or_y, len(dib), 22) + dib


def _bmp_file(dib: bytes) -> bytes:
    hdr = struct.unpack_from("<I", dib, 0)[0]
    bits = struct.unpack_from("<H", dib, 14)[0]
    colors = struct.unpack_from("<I", dib, 32)[0] if hdr >= 40 else 0
    compression = struct.unpack_from("<I", dib, 16)[0] if hdr >= 40 else 0
    if bits <= 8:
        palette = (colors or (1 << bits)) * (4 if hdr >= 40 else 3)
    else:
        palette = colors * 4 + (12 if compression == 3 and hdr == 40 else 0)
    off = 14 + hdr + palette
    return b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, off) + dib


def string_table(raw: bytes, block: int) -> list[tuple[int, str]]:
    """RT_STRING block ``block`` -> (string id, text); ids are (block - 1) * 16 + i."""
    out, pos = [], 0
    for i in range(16):
        if pos + 2 > len(raw):
            break
        n = struct.unpack_from("<H", raw, pos)[0]
        pos += 2
        if n:
            out.append(((block - 1) * 16 + i, raw[pos:pos + 2 * n].decode("utf-16-le", errors="replace")))
            pos += 2 * n
    return out


def version_text(img: PEImage) -> str:
    pe = img.pe
    lines = []
    fixed = getattr(pe, "VS_FIXEDFILEINFO", None)
    if fixed:
        f = fixed[0]
        lines.append(f"FileVersion (binary)\t{f.FileVersionMS >> 16}.{f.FileVersionMS & 0xFFFF}."
                     f"{f.FileVersionLS >> 16}.{f.FileVersionLS & 0xFFFF}")
        lines.append(f"ProductVersion (binary)\t{f.ProductVersionMS >> 16}.{f.ProductVersionMS & 0xFFFF}."
                     f"{f.ProductVersionLS >> 16}.{f.ProductVersionLS & 0xFFFF}")
    for fi in getattr(pe, "FileInfo", []) or []:
        for entry in fi:
            for st in getattr(entry, "StringTable", []) or []:
                for k, v in st.entries.items():
                    lines.append(f"{_s(k)}\t{_s(v)}")
            for var in getattr(entry, "Var", []) or []:
                for k, v in var.entry.items():
                    lines.append(f"{_s(k)}\t{v}")
    return "\n".join(lines)


def version_info(img: PEImage) -> dict[str, str]:
    return dict(ln.split("\t", 1) for ln in version_text(img).splitlines() if "\t" in ln)


def _s(v) -> str:
    return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)


def _is_text(raw: bytes) -> bool:
    if not raw or sniff_image(raw):
        return False
    sample = raw[:512]
    if sample[:2] in (b"\xff\xfe", b"\xfe\xff") or sample[:3] == b"\xef\xbb\xbf":
        return True
    printable = sum(32 <= b < 127 or b in (9, 10, 13) for b in sample)
    return printable / len(sample) > 0.95


def _as_text(raw: bytes) -> str:
    if raw[:2] == b"\xff\xfe":
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw[:3] == b"\xef\xbb\xbf":
        raw = raw[3:]
    return raw.decode("utf-8", errors="replace").rstrip("\0")


# ---- form data (.frx) -------------------------------------------------------------------
def form_resources(project) -> list[Resource]:
    """Pictures, icons, lists and long text that forms keep in their .frx part."""
    out = []
    for obj in project.objects:
        if not obj.form:
            continue
        for ctl in obj.form.root.walk():
            label = f"{obj.name}.{ctl.name}" + (f"({ctl.array_index})" if ctl.array_index is not None else "")
            for prop in ctl.properties:
                if prop.frx is None:
                    continue
                blob = prop.frx.data
                r = Resource("Form data", f"{label}.{prop.name}", None, blob, data=blob)
                img_at = next((i for i in range(0, min(len(blob), 24)) if sniff_image(blob[i:])), None)
                if img_at is not None:
                    r.data = blob[img_at:]
                    r.kind, r.ext = "image", sniff_image(r.data) or "bin"
                elif isinstance(prop.value, list):
                    r.kind, r.ext = "text", "txt"
                    r.text = "\n".join(str(x) for x in prop.value)
                    r.data = r.text.encode("utf-8")
                elif isinstance(prop.value, str) and prop.value:
                    r.kind, r.ext = "text", "txt"
                    r.text = prop.value
                    r.data = r.text.encode("utf-8")
                else:
                    r.ext = "frx"
                out.append(r)
    return out


def save_all(resources: list[Resource], folder: str) -> list[str]:
    import os

    os.makedirs(folder, exist_ok=True)
    written, used = [], set()
    for r in resources:
        name = r.file_name
        base, ext = os.path.splitext(name)
        k = 1
        while name.lower() in used:
            k += 1
            name = f"{base}_{k}{ext}"
        used.add(name.lower())
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(r.data if r.kind != "text" or not r.text else r.text.encode("utf-8"))
        written.append(path)
    return written
