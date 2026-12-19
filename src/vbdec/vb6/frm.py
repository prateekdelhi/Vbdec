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


class _Frx:
    """Collects .frx items in the order the .frm refers to them."""

    def __init__(self, name: str):
        self.name = name
        self.parts: list[bytes] = []
        self.size = 0

    def ref(self, data: bytes) -> str:
        off = self.size
        self.parts.append(data)
        self.size += len(data)
        return f'"{self.name}":{off:04X}'


def _prop_lines(p: FormProperty, depth: int, frx: _Frx) -> list[str]:
    v = p.value
    if p.frx is not None:
        return [_line(depth, p.name, frx.ref(p.frx.data))]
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
    if p.kind == "color":
        return [_line(depth, p.name, f"&H{v:08X}&")]
    if p.name == "Shortcut":
        return [_line(depth, p.name, _shortcut(v))]
    if isinstance(v, str):
        return [_line(depth, p.name, _quote(v))]
    if v is None:
        return []
    return [_line(depth, p.name, _fmt_number(v))]


def _control_lines(ctl: FormControl, depth: int, frx: _Frx, notes: list[str]) -> list[str]:
    out = [f"{INDENT * depth}Begin {ctl.type_name} {ctl.name} "]
    d = depth + 1
    props = list(ctl.properties)
    if ctl.array_index is not None:
        props.append(FormProperty("Index", "i16", ctl.array_index))
    # VB writes properties in alphabetical order (OCX extent/version first).
    for p in sorted(props, key=lambda p: (not p.name.startswith("_"), p.name.lower())):
        out += _prop_lines(p, d, frx)
    if ctl.unparsed:
        notes.append(
            f"{ctl.name}: {len(ctl.unparsed)} property bytes not decoded yet "
            f"(first opcode {ctl.unparsed_opcode})"
        )
    for c in ctl.children:
        out += _control_lines(c, d, frx, notes)
    out.append(f"{INDENT * depth}End")
    return out


def write_frm(name: str, form: FormData, handlers: list[str] | None = None, frx_ext: str = "frx",
              attributes: dict[str, bool] | None = None) -> tuple[str, bytes]:
    """Return ``(frm_text, frx_bytes)`` for a recovered form called ``name`` (also a
    UserControl, PropertyPage or UserDocument: ``frx_ext`` ctx / pgx / dox)."""
    frx = _Frx(f"{name}.{frx_ext}")
    lines = ["VERSION 5.00"]
    notes: list[str] = []
    lines += _control_lines(form.root, 0, frx, notes)
    attrs = {"GlobalNameSpace": False, "Creatable": False, "PredeclaredId": True, "Exposed": False}
    attrs.update(attributes or {})
    lines.append(f'Attribute VB_Name = "{name}"')
    lines += [f"Attribute VB_{k} = {v}" for k, v in attrs.items()]
    if notes:
        lines.append("")
        lines += [f"' vbdec: {n}" for n in notes]
    if handlers:
        lines.append("")
        lines.append("' Event handlers found in the binary:")
        lines += [f"'   {h}" for h in handlers]
    return "\r\n".join(lines) + "\r\n", b"".join(frx.parts)
