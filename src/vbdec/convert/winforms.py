"""Turn a decoded VB form into a WinForms ``.Designer.cs`` file.

VB positions are in twips (15 per pixel at 96 DPI); WinForms uses pixels.
Event procedures found in the converted code are wired up here with small
lambdas that turn WinForms event arguments into the VB parameters
(``KeyAscii``, ``KeyCode``/``Shift``, ``Cancel``, ...).
"""
from __future__ import annotations

from ..vb6.forms import Font, FormControl, FormData
from .csharp import INDENT, WINFORMS, ModuleConverter, ProcInfo, cs_string

TWIPS = 15
MENU_HEIGHT = 24

SYSTEM_COLORS = [
    "ScrollBar", "Desktop", "ActiveCaption", "InactiveCaption", "Menu", "Window", "WindowFrame",
    "MenuText", "WindowText", "ActiveCaptionText", "ActiveBorder", "InactiveBorder", "AppWorkspace",
    "Highlight", "HighlightText", "Control", "ControlDark", "GrayText", "ControlText",
    "InactiveCaptionText", "ControlLightLight", "ControlDarkDark", "ControlLight", "InfoText", "Info",
]


def color(value: int) -> str:
    value &= 0xFFFFFFFF
    if value & 0x80000000:
        idx = value & 0xFF
        if idx < len(SYSTEM_COLORS):
            return f"SystemColors.{SYSTEM_COLORS[idx]}"
    return f"ColorTranslator.FromOle(0x{value & 0xFFFFFF:06X})"


def font(f: Font) -> str:
    styles = []
    if f.weight >= 600:
        styles.append("FontStyle.Bold")
    if f.italic:
        styles.append("FontStyle.Italic")
    if f.underline:
        styles.append("FontStyle.Underline")
    if f.strikethrough:
        styles.append("FontStyle.Strikeout")
    style = " | ".join(styles) or "FontStyle.Regular"
    return f"new Font({cs_string(f.name)}, {f.size:g}F, {style})"


def _shortcut(code: int) -> str | None:
    if 1 <= code <= 26:
        return f"Keys.Control | Keys.{chr(ord('A') + code - 1)}"
    if 27 <= code <= 38:
        return f"Keys.F{code - 26}"
    if 39 <= code <= 50:
        return f"Keys.Control | Keys.F{code - 38}"
    if 51 <= code <= 62:
        return f"Keys.Shift | Keys.F{code - 50}"
    if 63 <= code <= 74:
        return f"Keys.Shift | Keys.Control | Keys.F{code - 62}"
    return None


def _field_name(c: FormControl) -> str:
    return c.name if c.array_index is None else f"{c.name}_{c.array_index}"


# VB event -> (WinForms event, how to build the VB arguments). Per control type where it differs.
_EVENTS = {
    ("*", "click"): "Click",
    ("CheckBox", "click"): "CheckStateChanged",
    ("OptionButton", "click"): "CheckedChanged",
    ("ComboBox", "click"): "SelectedIndexChanged",
    ("ListBox", "click"): "SelectedIndexChanged",
    ("*", "dblclick"): "DoubleClick",
    ("TextBox", "change"): "TextChanged",
    ("ComboBox", "change"): "TextChanged",
    ("HScrollBar", "change"): "ValueChanged",
    ("VScrollBar", "change"): "ValueChanged",
    ("HScrollBar", "scroll"): "Scroll",
    ("VScrollBar", "scroll"): "Scroll",
    ("Timer", "timer"): "Tick",
    ("*", "gotfocus"): "Enter",
    ("*", "lostfocus"): "Leave",
    ("*", "keydown"): "KeyDown",
    ("*", "keyup"): "KeyUp",
    ("*", "keypress"): "KeyPress",
    ("*", "mousedown"): "MouseDown",
    ("*", "mouseup"): "MouseUp",
    ("*", "mousemove"): "MouseMove",
    ("*", "resize"): "Resize",
    ("*", "paint"): "Paint",
    ("Form", "load"): "Load",
    ("Form", "activate"): "Activated",
    ("Form", "deactivate"): "Deactivate",
    ("Form", "unload"): "FormClosing",
    ("Form", "queryunload"): "FormClosing",
    ("Form", "terminate"): "FormClosed",
}

_MOUSE_BUTTON = "(e.Button == MouseButtons.Left ? 1 : e.Button == MouseButtons.Right ? 2 : e.Button == MouseButtons.Middle ? 4 : 0)"
_SHIFT_STATE = "((Control.ModifierKeys & Keys.Shift) != 0 ? 1 : 0) | ((Control.ModifierKeys & Keys.Control) != 0 ? 2 : 0) | ((Control.ModifierKeys & Keys.Alt) != 0 ? 4 : 0)"


def _wire(target: str, ctl_type: str, event: str, proc: ProcInfo, index: int | None) -> list[str]:
    ev = _EVENTS.get((ctl_type, event)) or _EVENTS.get(("*", event))
    if ev is None:
        return [f"// TODO: wire {proc.name} (no WinForms event for VB '{event}')"]
    params = list(proc.params)
    pre, post, args = [], [], []
    if index is not None and params and params[0].name.lower() == "index":
        args.append(str(index))
        params = params[1:]
    values = {
        "keycode": "(int)e.KeyCode", "shift": "(e.Shift ? 1 : 0) | (e.Control ? 2 : 0) | (e.Alt ? 4 : 0)",
        "keyascii": "(int)e.KeyChar", "cancel": "0", "unloadmode": "0",
        "button": _MOUSE_BUTTON, "x": "e.X * 15f", "y": "e.Y * 15f",
    }
    if event in ("mousedown", "mouseup", "mousemove"):
        values["shift"] = _SHIFT_STATE
    for p in params:
        key = p.name.lower()
        val = values.get(key, "default")
        if p.ref:
            cast = f"({p.type})" if p.type not in ("int", "dynamic") and val != "default" else ""
            pre.append(f"{p.type} {p.name} = {cast}{val};")
            args.append(f"ref {p.name}")
            if key == "keyascii":
                post.append(f"if ({p.name} == 0) e.Handled = true; else e.KeyChar = (char){p.name};")
            elif key == "keycode":
                post.append(f"if ({p.name} == 0) e.SuppressKeyPress = true;")
            elif key == "cancel":
                post.append(f"e.Cancel = {p.name} != 0;")
        else:
            if p.type == "float" and val.endswith("15f"):
                args.append(val)
            elif p.type not in ("int", "dynamic") and val != "default":
                args.append(f"({p.type})({val})")
            else:
                args.append(val)
    call = f"{proc.cs_name}({', '.join(args)});"
    guard = f"if ({target}.Checked) " if ev == "CheckedChanged" else ""
    if not pre and not post:
        return [f"{target}.{ev} += (s, e) => {guard}{call}"]
    lines = [f"{target}.{ev} += (s, e) =>", "{"]
    lines += [INDENT + x for x in pre]
    lines.append(INDENT + guard + call)
    lines += [INDENT + x for x in post]
    lines.append("};")
    return lines


class DesignerWriter:
    def __init__(self, name: str, form: FormData, code: ModuleConverter | None, namespace: str):
        self.name = name
        self.form = form
        self.code = code
        self.namespace = namespace
        self.procs = {p.name.lower(): p for p in (code.procs if code else [])}
        self.root = form.root
        self.has_menu = any(c.is_menu for c in self.root.children)
        self.tooltips = any(c.prop("ToolTipText") for c in self.root.walk())
        self.wired: set[str] = set()

    # ---------------------------------------------------------------------------
    def source(self) -> str:
        fields: list[str] = []
        create: list[str] = []
        setup: list[str] = []
        layout: list[str] = []
        if self.tooltips:
            fields.append("private ToolTip toolTip1;")
            create.append("this.toolTip1 = new ToolTip(this.components);")
        if self.has_menu:
            fields.append("private MenuStrip menuStrip1;")
            create.append("this.menuStrip1 = new MenuStrip();")
        arrays: dict[str, list[FormControl]] = {}
        for c in list(self.root.walk())[1:]:
            vbtype = c.type_name.split(".")[-1]
            cls = self._class(c)
            fname = _field_name(c)
            if cls is None:
                fields.append(f"// {c.type_name} {fname}: not converted (no WinForms equivalent)")
                continue
            if c.is_menu and "<separator>" in c.markers:
                fields.append(f"internal ToolStripSeparator {fname};")
                create.append(f"this.{fname} = new ToolStripSeparator();")
                continue
            fields.append(f"internal {cls} {fname};")
            create.append(f"this.{fname} = new {cls}();")
            if c.array_index is not None:
                arrays.setdefault(c.name, []).append(c)
            setup += self._control(c, vbtype, cls, fname)
        for name, items in arrays.items():
            vbtype = items[0].type_name.split(".")[-1]
            cls = self._class(items[0])
            size = max(i.array_index for i in items) + 1
            fields.append(f"internal {cls}[] {name} = new {cls}[{size}];")
            layout += [f"this.{name}[{i.array_index}] = this.{_field_name(i)};" for i in items]
        form = self._form_setup()
        out = [
            "namespace " + self.namespace,
            "{",
            f"{INDENT}partial class {self.name}",
            f"{INDENT}{{",
            f"{INDENT * 2}private System.ComponentModel.IContainer components = null;",
            "",
        ]
        body = [
            "protected override void Dispose(bool disposing)",
            "{",
            f"{INDENT}if (disposing && components != null) components.Dispose();",
            f"{INDENT}base.Dispose(disposing);",
            "}",
            "",
            "private void InitializeComponent()",
            "{",
            f"{INDENT}this.components = new System.ComponentModel.Container();",
        ]
        body += [INDENT + x for x in create]
        body.append(f"{INDENT}this.SuspendLayout();")
        for x in setup:
            body.append(INDENT + x if x else "")
        body += [INDENT + x for x in layout]
        body.append("")
        body += [INDENT + x for x in form]
        body += [f"{INDENT}this.ResumeLayout(false);", f"{INDENT}this.PerformLayout();", "}", ""]
        body += fields
        out += [(INDENT * 2 + x) if x else "" for x in body]
        out += [f"{INDENT}}}", "}"]
        header = [
            "// Form layout converted from the compiled VB form by vbdec.",
            "using System;",
            "using System.Drawing;",
            "using System.Windows.Forms;",
            "",
        ]
        return "\n".join(header + out) + "\n"

    def _class(self, c: FormControl) -> str | None:
        vbtype = c.type_name.split(".")[-1]
        if not c.type_name.startswith("VB."):
            return None
        return WINFORMS.get(vbtype)

    def _parent_target(self, c: FormControl) -> str:
        parent = self._parent(c)
        if parent is None or parent is self.root:
            return "this"
        return f"this.{_field_name(parent)}"

    def _parent(self, c: FormControl) -> FormControl | None:
        for p in self.root.walk():
            if c in p.children:
                return p
        return None

    def _control(self, c: FormControl, vbtype: str, cls: str, fname: str) -> list[str]:
        t = f"this.{fname}"
        out = ["", f"// {fname}"]
        if c.is_menu:
            out += self._menu(c, t)
        else:
            x, y = c.prop("Left"), c.prop("Top")
            w, h = c.prop("Width"), c.prop("Height")
            if vbtype != "Timer":
                if x is not None and y is not None:
                    top = y // TWIPS + (MENU_HEIGHT if self.has_menu and self._parent(c) is self.root else 0)
                    out.append(f"{t}.Location = new Point({x // TWIPS}, {top});")
                if w is not None and h is not None:
                    out.append(f"{t}.Size = new Size({w // TWIPS}, {h // TWIPS});")
                out.append(f"{t}.Name = {cs_string(fname)};")
            out += self._properties(c, vbtype, t)
            if vbtype != "Timer":
                out.append(f"{self._parent_target(c)}.Controls.Add({t});")
        out += self._events(c, vbtype, t)
        return out

    def _properties(self, c: FormControl, vbtype: str, t: str) -> list[str]:
        out = []
        for p in c.properties:
            n, v = p.name, p.value
            if n in ("Left", "Top", "Width", "Height") or n.startswith("<"):
                continue
            if n == "Caption" and v is not None:
                out.append(f"{t}.Text = {cs_string(str(v))};")
            elif n == "Text" and v is not None and vbtype in ("TextBox", "ComboBox"):
                out.append(f"{t}.Text = {cs_string(str(v))};")
            elif n == "TabIndex":
                out.append(f"{t}.TabIndex = {v};")
            elif n == "Enabled":
                out.append(f"{t}.Enabled = {str(bool(v)).lower()};")
            elif n == "Visible":
                out.append(f"{t}.Visible = {str(bool(v)).lower()};")
            elif n == "Interval":
                out.append(f"{t}.Interval = {v};")
            elif n == "Value" and vbtype == "CheckBox":
                out.append(f"{t}.CheckState = (CheckState){v};")
            elif n == "Value" and vbtype == "OptionButton":
                out.append(f"{t}.Checked = {str(bool(v)).lower()};")
            elif n == "Value" and vbtype in ("HScrollBar", "VScrollBar"):
                out.append(f"{t}.Value = {v};")
            elif n == "Max" and vbtype in ("HScrollBar", "VScrollBar"):
                out.append(f"{t}.Maximum = {v};")
            elif n == "Min" and vbtype in ("HScrollBar", "VScrollBar"):
                out.append(f"{t}.Minimum = {v};")
            elif n == "MultiLine":
                out.append(f"{t}.Multiline = {str(bool(v)).lower()};")
            elif n == "ScrollBars" and vbtype == "TextBox":
                out.append(f"{t}.ScrollBars = ScrollBars.{['None', 'Horizontal', 'Vertical', 'Both'][v & 3]};")
            elif n == "Locked":
                out.append(f"{t}.ReadOnly = {str(bool(v)).lower()};")
            elif n == "Alignment" and vbtype == "Label":
                out.append(f"{t}.TextAlign = ContentAlignment.{['TopLeft', 'TopRight', 'TopCenter'][v % 3]};")
            elif n == "Alignment" and vbtype == "TextBox":
                out.append(f"{t}.TextAlign = HorizontalAlignment.{['Left', 'Right', 'Center'][v % 3]};")
            elif n == "Style" and vbtype == "ComboBox":
                style = ["DropDown", "Simple", "DropDownList"][v % 3]
                out.append(f"{t}.DropDownStyle = ComboBoxStyle.{style};")
            elif n == "MultiSelect" and vbtype == "ListBox":
                out.append(f"{t}.SelectionMode = SelectionMode.{['One', 'MultiSimple', 'MultiExtended'][v % 3]};")
            elif n == "List" and isinstance(v, list):
                items = ", ".join(cs_string(str(i)) for i in v)
                out.append(f"{t}.Items.AddRange(new object[] {{ {items} }});")
            elif n == "ToolTipText" and v:
                out.append(f"this.toolTip1.SetToolTip({t}, {cs_string(str(v))});")
            elif n == "ForeColor" and isinstance(v, int):
                out.append(f"{t}.ForeColor = {color(v)};")
            elif n == "BackColor" and isinstance(v, int):
                out.append(f"{t}.BackColor = {color(v)};")
            elif n == "BackStyle" and vbtype == "Label" and v == 0:
                out.append(f"{t}.BackColor = Color.Transparent;")
            elif n == "Font" and isinstance(v, Font):
                out.append(f"{t}.Font = {font(v)};")
            elif n == "BorderStyle" and vbtype == "Label" and v:
                out.append(f"{t}.BorderStyle = BorderStyle.FixedSingle;")
            elif n == "BorderStyle" and vbtype == "TextBox" and v == 0:
                out.append(f"{t}.BorderStyle = BorderStyle.None;")
        if vbtype in ("HScrollBar", "VScrollBar"):
            # VB: LargeChange/SmallChange default to 1 and Max defaults to 32767
            out.append(f"{t}.LargeChange = 1;")
            if c.prop("Max") is None:
                out.append(f"{t}.Maximum = 32767;")
        if vbtype == "Label":
            out.append(f"{t}.AutoSize = false;")
        return out

    def _menu(self, c: FormControl, t: str) -> list[str]:
        out = []
        cap = c.prop("Caption")
        if cap is not None:
            out.append(f"{t}.Text = {cs_string(str(cap))};")
        out.append(f"{t}.Name = {cs_string(_field_name(c))};")
        sc = c.prop("Shortcut")
        if isinstance(sc, int) and _shortcut(sc):
            out.append(f"{t}.ShortcutKeys = {_shortcut(sc)};")
        if c.prop("Checked"):
            out.append(f"{t}.Checked = true;")
        if c.prop("Enabled") is False:
            out.append(f"{t}.Enabled = false;")
        if c.prop("Visible") is False:
            out.append(f"{t}.Visible = false;")
        items = [f"this.{_field_name(k)}" for k in c.children if k.is_menu]
        if items:
            out.append(f"{t}.DropDownItems.AddRange(new ToolStripItem[] {{ {', '.join(items)} }});")
        return out

    def _events(self, c: FormControl, vbtype: str, t: str) -> list[str]:
        out = []
        prefix = c.name.lower() + "_"
        for low, proc in self.procs.items():
            if not low.startswith(prefix):
                continue
            event = low[len(prefix):]
            if "_" in event:
                continue
            self.wired.add(low)
            out += _wire(t, vbtype, event, proc, c.array_index)
        return out

    def _form_setup(self) -> list[str]:
        r = self.root
        out = ["// " + self.name]
        if self.has_menu:
            items = [f"this.{_field_name(k)}" for k in r.children if k.is_menu]
            out += [
                f"this.menuStrip1.Items.AddRange(new ToolStripItem[] {{ {', '.join(items)} }});",
                "this.menuStrip1.Name = \"menuStrip1\";",
                "this.Controls.Add(this.menuStrip1);",
                "this.MainMenuStrip = this.menuStrip1;",
            ]
        cw, ch = r.prop("ClientWidth"), r.prop("ClientHeight")
        out.append("this.AutoScaleMode = AutoScaleMode.Font;")
        if cw and ch:
            out.append(f"this.ClientSize = new Size({cw // TWIPS}, {ch // TWIPS + (MENU_HEIGHT if self.has_menu else 0)});")
        cap = r.prop("Caption")
        if cap is not None:
            out.append(f"this.Text = {cs_string(str(cap))};")
        out.append(f"this.Name = {cs_string(self.name)};")
        bs = r.prop("BorderStyle")
        if bs is not None:
            style = ["None", "FixedSingle", "Sizable", "FixedDialog", "FixedToolWindow", "SizableToolWindow"]
            if 0 <= bs < len(style):
                out.append(f"this.FormBorderStyle = FormBorderStyle.{style[bs]};")
        if r.prop("MaxButton") is False:
            out.append("this.MaximizeBox = false;")
        if r.prop("MinButton") is False:
            out.append("this.MinimizeBox = false;")
        if r.prop("KeyPreview"):
            out.append("this.KeyPreview = true;")
        sp = r.prop("StartUpPosition")
        if sp is not None:
            pos = {0: "Manual", 1: "CenterParent", 2: "CenterScreen", 3: "WindowsDefaultLocation"}.get(sp)
            if pos:
                out.append(f"this.StartPosition = FormStartPosition.{pos};")
        ws = r.prop("WindowState")
        if ws:
            out.append(f"this.WindowState = FormWindowState.{['Normal', 'Minimized', 'Maximized'][ws % 3]};")
        for n in ("ForeColor", "BackColor"):
            v = r.prop(n)
            if isinstance(v, int):
                out.append(f"this.{n} = {color(v)};")
        f = r.prop("Font")
        if isinstance(f, Font):
            out.append(f"this.Font = {font(f)};")
        if r.prop("Icon") is not None or any(p.name == "Icon" for p in r.properties):
            out.append("// Icon: stored in the .frx file (not converted)")
        for low, proc in self.procs.items():
            if low.startswith("form_") and "_" not in low[5:]:
                self.wired.add(low)
                out += _wire("this", "Form", low[5:], proc, None)
        return out


def designer_source(name: str, form: FormData, code: ModuleConverter | None = None,
                    namespace: str = "VbProject") -> str:
    return DesignerWriter(name, form, code, namespace).source()
