"""Resources: PE resource section and form (.frx) data."""
import os
import struct

from vbdec.cli import main
from vbdec.resources import _bmp_file, _group_file, list_resources, sniff_image, string_table, version_info
from vbdec.vb6.project import open_file

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")


def test_sample_resources():
    p = open_file(os.path.join(SAMPLES, "PassGen.exe"))
    items = list_resources(p.image, p)
    by = {(r.type, r.name): r for r in items}
    grp = by[("Icon group", "1")]
    assert grp.kind == "image" and grp.ext == "ico"
    reserved, kind, count = struct.unpack_from("<HHH", grp.data, 0)
    assert (reserved, kind, count) == (0, 1, 3)
    for i in range(count):  # every directory entry points at its image inside the file
        size, off = struct.unpack_from("<II", grp.data, 6 + 16 * i + 8)
        assert off + size <= len(grp.data)
        assert struct.unpack_from("<I", grp.data, off)[0] == 40  # BITMAPINFOHEADER
    assert by[("Icon", "30002")].details["size"] == "32x32"
    info = version_info(p.image)
    assert info["ProductName"] == "PassGen" and info["FileVersion (binary)"] == "1.2.0.2"
    lst = by[("Form data", "frmPassGen.cmbPIM.List")]
    assert lst.text.splitlines()[:3] == ["128", "256", "512"]
    assert by[("Form data", "frmAbout.txtLicense.Text")].text.startswith("This is free and unencumbered")


def test_string_table_and_bitmap():
    raw = b""
    for i in range(16):
        s = "Hello" if i == 1 else "World!" if i == 15 else ""
        raw += struct.pack("<H", len(s)) + s.encode("utf-16-le")
    assert string_table(raw, 7) == [(97, "Hello"), (111, "World!")]
    dib = struct.pack("<IiiHHIIiiII", 40, 2, 2, 1, 8, 0, 4, 0, 0, 0, 0) + b"\0" * 1024 + b"\1\2\0\0\3\4\0\0"
    bmp = _bmp_file(dib)
    assert bmp[:2] == b"BM" and struct.unpack_from("<I", bmp, 10)[0] == 14 + 40 + 1024
    assert sniff_image(bmp) == "bmp"


def test_cursor_group():
    img = struct.pack("<HH", 3, 5) + struct.pack("<IiiHH", 40, 32, 64, 1, 1) + b"\0" * 32
    grp = struct.pack("<HHH", 0, 2, 1) + struct.pack("<HHHHIH", 32, 64, 1, 1, len(img), 7)
    cur = _group_file(grp, {"7": img}, 2)
    assert struct.unpack_from("<HHH", cur, 0) == (0, 2, 1)
    w, h, _c, _r, hx, hy, size, off = struct.unpack_from("<BBBBHHII", cur, 6)
    assert (hx, hy, size, off) == (3, 5, len(img) - 4, 22)


def test_sniff():
    assert sniff_image(b"\x89PNG\r\n\x1a\n....") == "png"
    assert sniff_image(b"GIF89a....") == "gif"
    assert sniff_image(b"RIFF\0\0\0\0WAVEfmt ") == "wav"
    assert sniff_image(b"hello") is None


def test_cli(tmp_path, capsys):
    exe = os.path.join(SAMPLES, "UUID2.exe")
    assert main(["resources", exe]) == 0
    assert "Icon group 1" in capsys.readouterr().out
    assert main(["resources", exe, "-o", str(tmp_path)]) == 0
    files = os.listdir(tmp_path)
    assert "Icon_group_1.ico" in files and any(f.startswith("Version") for f in files)
