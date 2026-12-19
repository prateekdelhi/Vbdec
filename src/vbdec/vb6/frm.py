"""Write recovered forms as VB6 ``.frm`` source plus a ``.frx`` resource file."""
from __future__ import annotations

from typing import Any

from .formprops import BOOL
from .forms import Font, FormControl, FormData, FormProperty

INDENT = "   "


def _quote(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


def _shortcut(code: int) -> str:
    if 1 <= code <= 26:
        return "^" + chr(ord("A") + code - 1)
    return str(code)


def _fmt_number(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def _line(depth: int, name: str, value: str) -> str:
    return f"{INDENT * depth}{name:<16}=   {value}"


def _prop_lines(p: FormProperty, depth: int, frx_name: str) -> list[str]:
    v = p.value
    if p.frx is not None:
        return [_line(depth, p.name, f'"{frx_name}":{p.frx.offset:04X}')]
    if isinstance(v, Font):
        d = depth + 1
        out = [f"{INDENT * depth}BeginProperty Font "]
        out.append(_line(d, "Name", _quote(v.name)))
        out.append(_line(d, "Size", _fmt_number(round(v.size, 4))))
        out.append(_line(d, "Charset", str(v.charset)))
        out.append(_line(d, "Weight", str(v.weight)))
        for flag, on in (("Underline", v.underline), ("Italic", v.italic), ("Strikethrough", v.strikethrough)):
            out.append(_line(d, flag, "-1  'True" if on else "0   'False"))
        out.append(f"{INDENT * depth}EndProperty")
        return out
    if p.kind == BOOL or isinstance(v, bool):
        return [_line(depth, p.name, "-1  'True" if v else "0   'False")]
    if p.name == "Shortcut":
        return [_line(depth, p.name, _shortcut(v))]
    if isinstance(v, str):
        return [_line(depth, p.name, _quote(v))]
    if v is None:
        return []
    return [_line(depth, p.name, _fmt_number(v))]


def _control_lines(ctl: FormControl, depth: int, frx_name: str, notes: list[str]) -> list[str]:
    out = [f"{INDENT * depth}Begin {ctl.type_name} {ctl.name} "]
    d = depth + 1
    if ctl.array_index is not None:
        out.append(_line(d, "Index", str(ctl.array_index)))
    for p in ctl.properties:
        out += _prop_lines(p, d, frx_name)
    if ctl.unparsed:
        notes.append(
            f"{ctl.name}: {len(ctl.unparsed)} property bytes not decoded yet "
            f"(first opcode {ctl.unparsed_opcode})"
        )
    for c in ctl.children:
        out += _control_lines(c, d, frx_name, notes)
    out.append(f"{INDENT * depth}End")
    return out


def write_frm(name: str, form: FormData, handlers: list[str] | None = None) -> tuple[str, bytes]:
    """Return ``(frm_text, frx_bytes)`` for a recovered form called ``name``."""
    frx_name = f"{name}.frx"
    lines = ["VERSION 5.00"]
    notes: list[str] = []
    lines += _control_lines(form.root, 0, frx_name, notes)
    lines += [
        f'Attribute VB_Name = "{name}"',
        "Attribute VB_GlobalNameSpace = False",
        "Attribute VB_Creatable = False",
        "Attribute VB_PredeclaredId = True",
        "Attribute VB_Exposed = False",
    ]
    if notes:
        lines.append("")
        lines += [f"' vbdec: {n}" for n in notes]
    if handlers:
        lines.append("")
        lines.append("' Event handlers found in the binary (code recovery comes in a later phase):")
        lines += [f"'   {h}" for h in handlers]
    return "\r\n".join(lines) + "\r\n", form.frx_bytes
