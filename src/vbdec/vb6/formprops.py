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

_FORM = {
    0: ("<flags>", FLAGS),
    10: ("WindowState", U8),
    11: ("MousePointer", U8),
    25: ("ScaleMode", SCALEMODE),
    27: ("DrawStyle", U8),
    29: ("FillStyle", U8),
    31: ("DrawMode", U8),
    34: ("BorderStyle", U8),
    37: ("LinkMode", U8),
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
        4: ("<pos>", POS),
        10: ("MousePointer", U8),
        22: ("DragMode", U8),
        29: ("Font", FONT),
        31: ("Appearance", U8),
        38: ("OLEDropMode", U8),
        41: ("Style", U8),
    },
    1: {  # Label
        5: ("<pos>", POS),
        11: ("MousePointer", U8),
        19: ("BorderStyle", U8),
        20: ("Alignment", U8),
        26: ("DragMode", U8),
        31: ("BackStyle", U8),
        37: ("Font", FONT),
        39: ("Appearance", U8),
        43: ("OLEDropMode", U8),
    },
    5: {5: ("<pos>", POS)},  # CheckBox
    8: {  # ListBox
        4: ("<pos>", POS),
        10: ("MousePointer", U8),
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
    7: {  # ComboBox
        12: ("Text", STR),
        22: ("List", LIST),
        33: ("ItemData", LIST),
    },
    11: {  # Timer
        7: ("Left", I32),
        8: ("Top", I32),
    },
    0: {0: ("<flags>", FLAGS)},  # PictureBox
    19: {  # Menu
        6: ("<skip6>", SKIP1),
        7: ("<skip7>", SKIP1),
        8: ("Shortcut", U16),
    },
}


def control_type_name(ctype: int) -> str:
    return CONTROL_TYPES.get(ctype, f"Unknown{ctype}")
