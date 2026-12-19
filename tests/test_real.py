"""Regression tests against real compiled VB6 programs and their sources."""
import re
from pathlib import Path

import pytest

from vbdec.pe import PEImage
from vbdec.vb6.frm import write_frm
from vbdec.vb6.procedures import collect_procedures
from vbdec.vb6.project import load_project

SAMPLES = Path(__file__).parent / "samples"
FORMS = [
    ("UUID2", "frmUUID2"),
    ("UUID2", "frmAbout"),
    ("HexScroll", "FrmHex"),
    ("PassGen", "frmPassGen"),
]
# VB derives these from the client area and never stores them in the EXE.
DERIVED = {"ScaleHeight", "ScaleWidth"}


def _load(program):
    return load_project(PEImage.from_file(str(SAMPLES / f"{program}.exe")))


def _frm_text(path_or_text):
    text = path_or_text.read_text(encoding="latin-1") if isinstance(path_or_text, Path) else path_or_text
    return text.replace("\r\n", "\n").split("\nAttribute")[0]


def _tree(text):
    """(parent, name) -> count from Begin/End nesting."""
    rel, stack = {}, []
    for ln in text.split("\n"):
        s = ln.strip()
        m = re.match(r"Begin\s+(\S+)\s+(\S+)", s)
        if m and not s.startswith("BeginProperty"):
            key = (stack[-1] if stack else None, m.group(1), m.group(2))
            rel[key] = rel.get(key, 0) + 1
            stack.append(m.group(2))
        elif s == "End" and stack:
            stack.pop()
    return rel


def _props(text):
    out, stack = set(), []
    for ln in text.split("\n"):
        s = ln.strip()
        m = re.match(r"Begin\s+(\S+)\s+(\S+)", s)
        if m and not s.startswith("BeginProperty"):
            stack.append(m.group(2))
            continue
        if s == "End" and stack:
            stack.pop()
            continue
        m = re.match(r"(\w+)\s*=\s*(.*)$", s)
        if stack and m and m.group(1) not in DERIVED:
            v = m.group(2)
            if not v.startswith('"'):
                v = v.split("'")[0].strip()  # drop enum comments
            out.add((stack[-1], m.group(1), v))
    return out


@pytest.mark.parametrize("program,form", FORMS)
def test_form_matches_source(program, form):
    p = _load(program)
    obj = next(o for o in p.objects if o.name == form)
    ours, frx = write_frm(obj.name, obj.form)
    src = SAMPLES / f"{program}.{form}.frm"
    assert _tree(_frm_text(ours)) == _tree(_frm_text(src))
    assert _props(_frm_text(ours)) == _props(_frm_text(src))
    src_frx = SAMPLES / f"{program}.{form}.frx"
    if src_frx.exists():
        assert frx == src_frx.read_bytes()
    else:
        assert frx == b""


@pytest.mark.parametrize("program", ["UUID2", "HexScroll", "PassGen"])
def test_project_and_handlers(program):
    p = _load(program)
    assert p.is_native and p.vb_version == "VB6" and p.warnings == []
    assert all(o.form is not None for o in p.objects)  # every object is a form
    handlers = {x.name for x in collect_procedures(p)}
    sources = set()
    for f in SAMPLES.glob(f"{program}.*.frm"):
        sources |= set(re.findall(r"Private Sub (\w+?_\w+)\(", f.read_text(encoding="latin-1")))
    named = {n for n in handlers if "_Event" not in n}
    assert named == handlers  # every handler got its real event name
    forms_with_source = {f.name.split(".")[1] for f in SAMPLES.glob(f"{program}.*.frm")}
    ours = [x for x in collect_procedures(p) if x.obj.name in forms_with_source]
    assert {x.name for x in ours if x.is_event} == sources
    # every other Sub/Function is found too (through the method link table), with its
    # real name where the program keeps it
    others = set()
    for f in SAMPLES.glob(f"{program}.*.frm"):
        others |= set(re.findall(r"^(?:Private |Public )?(?:Sub|Function) (\w+)\(",
                                 f.read_text(encoding="latin-1"), re.M))
    others -= sources
    rest = [x.name for x in ours if not x.is_event]
    assert len(rest) == len(others)
    assert {n for n in rest if not n.startswith("Proc_")} <= others
