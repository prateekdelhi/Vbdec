"""Packer detection and unpacking a UPX copy."""
import os
import shutil
import subprocess

import pytest

from vbdec.cli import main
from vbdec.packers import detect, detect_file, entropy, unpack_upx, unpacked_name, upx_path
from vbdec.pe import PEImage
from vbdec.vb6.project import open_file

SAMPLES = os.path.join(os.path.dirname(__file__), "samples")
PASSGEN = os.path.join(SAMPLES, "PassGen.exe")


@pytest.mark.parametrize("rel", ["PassGen.exe", "UUID2.exe", "pcode/flow/flow.exe"])
def test_plain_vb_programs(rel):
    path = os.path.join(SAMPLES, rel)
    p = open_file(path)
    r = detect(p.image, p)
    assert not r.packed and r.packers == [] and r.score == 0
    assert r.compiler == f"Visual Basic 6 ({p.code_type})"


def test_entropy():
    assert entropy(b"") == 0 and entropy(b"\0" * 100) == 0
    assert entropy(bytes(range(256)) * 4) == pytest.approx(8.0)


def test_section_name_and_stub(tmp_path):
    data = bytearray(open(PASSGEN, "rb").read())
    img = PEImage(bytes(data))
    off = img.pe.sections[0].get_file_offset()
    data[off:off + 8] = b"UPX0\0\0\0\0"
    r = detect(PEImage(bytes(data)))
    assert r.packers == ["UPX"] and r.packed and "upx -d" in r.advice


@pytest.fixture(scope="module")
def upx_packed(tmp_path_factory):
    if upx_path() is None:
        pytest.skip("UPX is not installed")
    d = tmp_path_factory.mktemp("upx")
    src = d / "PassGen.exe"
    shutil.copy(PASSGEN, src)
    out = d / "PassGen.packed.exe"
    subprocess.run([upx_path(), "-q", "-o", str(out), str(src)], check=True, capture_output=True)
    return out


def test_upx_detected_and_unpacked(upx_packed, capsys):
    r = detect_file(str(upx_packed))
    assert r.packers == ["UPX"] and r.entropy["UPX1"] > 7.2
    assert main(["info", str(upx_packed)]) == 1
    assert "packed with UPX" in capsys.readouterr().err
    out = unpacked_name(str(upx_packed))
    assert out.endswith(".unpacked.exe")
    unpack_upx(str(upx_packed), out)
    p = open_file(out)
    assert p.name == "PassGen" and not detect(p.image, p).packed
    with pytest.raises(RuntimeError):
        unpack_upx(str(upx_packed), out)  # never overwrites
    with pytest.raises(RuntimeError):
        unpack_upx(str(upx_packed), str(upx_packed))
    assert unpacked_name(str(upx_packed)) != out


def test_cli_detect(capsys):
    assert main(["detect", PASSGEN]) == 0
    assert "not packed" in capsys.readouterr().out
