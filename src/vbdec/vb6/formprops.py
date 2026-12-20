"""Control type codes and the built-in property opcode table for compiled forms.

In the compiled form stream every property is ``u8 opcode`` + payload, and the
opcode is per control type: it is the property's member id in the VB runtime
type library minus 0x10000. The payload width follows from the property's type.

Only opcodes that are documented with confidence are listed here. A full table
can be derived from a VB6.OLB the user owns (planned). When the walker meets an
opcode it does not know, it stops decoding that control's properties and keeps
the remaining bytes raw; the control tree itself does not depend on this table.
"""
from __future__ import annotations

# Payload kinds understood by the property reader.
U8 = "u8"            # enum or byte
BOOL = "bool"        # 1 byte, 0xFF = True
I16 = "i16"
U16 = "u16"
I32 = "i32"
COLOR = "color"      # u32 OLE_COLOR
SINGLE = "single"
STR = "str"          # u16 len, text, NUL
WSTR = "wstr"        # u16 length in characters, UTF-16 text (Tag)
POS = "pos"          # Left/Top/Width/Height: 4 x i16, or 0x8000 escape + 4 x i32
FONT = "font"
PICTURE = "picture"  # u32 len (-1 = none) + blob; goes to the .frx
LIST = "list"        # u16 count, u16, items (u16 len + text); goes to the .frx
CLIENT = "client"    # ClientLeft/Top/Width/Height: 4 x i32
SCALEMODE = "scalemode"  # u8 mode; mode 0 (User) is followed by 4 x i32
FLAGS = "flags"      # u16 flag word (0x20 = AutoRedraw)
SKIP1 = "skip1"      # 1 byte, no .frm line

CONTROL_TYPES = {
    0: "PictureBox",
    1: "Label",
    2: "TextBox",
    3: "Frame",
    4: "CommandButton",
    5: "CheckBox",
    6: "OptionButton",
    7: "ComboBox",
    8: "ListBox",
    9: "HScrollBar",
    10: "VScrollBar",
    11: "Timer",
    13: "Form",
    16: "DriveListBox",
    17: "DirListBox",
    18: "FileListBox",
    19: "Menu",
    20: "MDIForm",
    22: "Shape",
    23: "Line",
    24: "Image",
    37: "Data",
    38: "OLE",
    40: "UserControl",
    41: "PropertyPage",
    42: "UserDocument",
}
CTYPE_FORM = 13
CTYPE_MENU = 19
CTYPE_MDIFORM = 20
CTYPE_EXTERNAL = 255

STR_COMBO_TEXT = "combo_text"  # string, absent when the combo box Style is 2

# Opcodes measured on real compiled programs against their .frm sources
# (public-domain UUID2, Hex Scroll and PassGen), plus documented ones.
_FORM = {
    0: ("<flags>", FLAGS),
    1: ("Caption", STR),
    10: ("WindowState", U8),
    11: ("MousePointer", U8),
    25: ("ScaleMode", SCALEMODE),
    27: ("DrawStyle", U8),
    29: ("FillStyle", U8),
    31: ("DrawMode", U8),
    34: ("BorderStyle", U8),
    35: ("Icon", PICTURE),
    36: ("LinkTopic", STR),
    37: ("LinkMode", U8),
    38: ("MaxButton", BOOL),
    49: ("KeyPreview", BOOL),
    53: ("<client>", CLIENT),
    61: ("LockControls", BOOL),
    62: ("NegotiateMenus", BOOL),
    64: ("Font", FONT),
    65: ("Appearance", U8),
    70: ("StartUpPosition", U8),
    71: ("OLEDropMode", U8),
    73: ("PaletteMode", U8),
    98: ("<skip98>", SKIP1),
    99: ("<skip99>", SKIP1),
}

PROPERTY_TABLE: dict[int, dict[int, tuple[str, str]]] = {
    13: _FORM,
    20: dict(_FORM),
    4: {  # CommandButton
        1: ("Caption", STR),
        4: ("<pos>", POS),
        10: ("MousePointer", U8),
        17: ("TabIndex", I16),
        22: ("DragMode", U8),
        29: ("Font", FONT),
        31: ("Appearance", U8),
        38: ("OLEDropMode", U8),
        41: ("Style", U8),
    },
    1: {  # Label
        1: ("Caption", STR),
        4: ("ForeColor", COLOR),
        5: ("<pos>", POS),
        11: ("MousePointer", U8),
        18: ("TabIndex", I16),
        19: ("BorderStyle", U8),
        20: ("Alignment", U8),
        26: ("DragMode", U8),
        31: ("BackStyle", U8),
        37: ("Font", FONT),
        39: ("Appearance", U8),
        42: ("ToolTipText", STR),
        43: ("OLEDropMode", U8),
    },
    2: {  # TextBox
        4: ("<pos>", POS),
        11: ("Text", STR),
        18: ("TabIndex", I16),
        23: ("MultiLine", BOOL),
        24: ("ScrollBars", U8),
        36: ("Alignment", U8),
        45: ("Locked", BOOL),
    },
    3: {  # Frame
        1: ("Caption", STR),
        5: ("<pos>", POS),
        18: ("TabIndex", I16),
    },
    5: {  # CheckBox
        1: ("Caption", STR),
        5: ("<pos>", POS),
        18: ("TabIndex", I16),
        19: ("Value", U8),
        37: ("ToolTipText", STR),
    },
    7: {  # ComboBox
        1: ("Style", U8),
        5: ("<pos>", POS),
        12: ("Text", STR_COMBO_TEXT),
        19: ("TabIndex", I16),
        22: ("List", LIST),
        33: ("ItemData", LIST),
    },
    8: {  # ListBox
        4: ("<pos>", POS),
        10: ("MousePointer", U8),
        17: ("TabIndex", I16),
        20: ("List", LIST),
        24: ("DragMode", U8),
        29: ("MultiSelect", U8),
        33: ("ItemData", LIST),
        39: ("Font", FONT),
        44: ("Appearance", U8),
        49: ("OLEDragMode", U8),
        50: ("OLEDropMode", U8),
        51: ("Style", U8),
    },
    9: {  # HScrollBar
        2: ("<pos>", POS),
        9: ("TabIndex", I16),
        11: ("Max", I16),
    },
    11: {  # Timer
        2: ("Enabled", BOOL),
        3: ("Interval", I32),
        7: ("Left", I32),
        8: ("Top", I32),
    },
    0: {0: ("<flags>", FLAGS)},  # PictureBox
    19: {  # Menu
        3: ("Caption", STR),
        6: ("<separator>", SKIP1),
        7: ("<submenu>", SKIP1),  # set on a menu that has child items
        8: ("Shortcut", U16),
    },
}


_SER_KINDS = {1: STR, 2: I16, 3: I32, 4: BOOL, 5: COLOR, 6: U8, 7: SINGLE, 13: WSTR, 20: FONT, 21: PICTURE}
_FORM_LIKE = {13, 20, 40, 41, 42}  # Form, MDIForm and the other designers


def _runtime_table(cname: str) -> dict[int, tuple[str, str]]:
    """Opcodes from the runtime's property descriptor tables (``data/vb6_control_properties.csv``,
    from the visualbasic-rs project, Apache License 2.0): index -> (name, payload kind) for
    the serialised properties whose payload width follows from their type."""
    import csv
    import os

    path = os.path.join(os.path.dirname(__file__), "..", "data", "vb6_control_properties.csv")
    out: dict[int, tuple[str, str]] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for row in csv.DictReader(ln for ln in fh if not ln.startswith("#")):
                if row["control_type"] != cname or row["status"] != "active" or row["name"] in ("_", "Name"):
                    continue
                idx, ser, cb = int(row["index"]), int(row["ser_type"]), int(row["callback_bytes"])
                if row["name"] == "Bounds":
                    out[idx] = ("<pos>", POS)
                elif row["name"] == "ClientSize":
                    out[idx] = ("<client>", CLIENT)
                elif row["name"] == "ScaleMode" and cb:
                    out[idx] = ("ScaleMode", SCALEMODE)
                elif row["name"] == "Index":
                    out[idx] = ("<index>", I16)  # array element number, kept in array_index
                elif ser in (8, 10) and not cb:
                    out[idx] = (row["name"], I32)  # Line X1/Y1/X2/Y2
                elif ser in _SER_KINDS:
                    out[idx] = (row["name"], _SER_KINDS[ser])
    except OSError:
        return {}
    return out


def _complete_tables() -> None:
    """Measured opcodes win; the runtime's tables fill in the rest (UserControl,
    PropertyPage and UserDocument come only from there)."""
    for ctype, cname in CONTROL_TYPES.items():
        table = _runtime_table(cname)
        if not table:
            continue
        if ctype in _FORM_LIKE:
            table[0] = ("<flags>", FLAGS)
        table.update(PROPERTY_TABLE.get(ctype, {}))
        PROPERTY_TABLE[ctype] = table


_complete_tables()


def control_type_name(ctype: int) -> str:
    return CONTROL_TYPES.get(ctype, f"Unknown{ctype}")
