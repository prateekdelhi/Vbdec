"""Built-in member data for VB6's own objects.

Every entry was measured on compiled programs whose source code is known
(the samples in ``tests/samples``): the offset of each ``call [vtable+N]``
was matched to the statement that produced it. Members that the samples
never use are not listed; a type library (``VB6.OLB`` from your own Visual
Basic 6 installation) fills those in when it is loaded.

Entries are ``offset: (name, kind)`` with kind ``get``, ``let``, ``set`` or
``method``.
"""

# Interface IIDs that the compiler passes to __vbaHresultCheckObj. Control
# interfaces are also derived from each program's own control GUIDs.
IIDS: dict[str, str] = {
    "FCFB3D22-A0FA-1068-A738-08002B3371B5": "Global",
    "33AD4F49-6699-11CF-B70C-00AA0060D393": "Clipboard",
    "33AD4F79-6699-11CF-B70C-00AA0060D393": "App",
    "A4C466B8-499F-101B-BB78-00AA00383CBB": "ErrObject",
    "A4C46780-499F-101B-BB78-00AA00383CBB": "Collection",
}

# Classes created with New: CLSID -> name.
CLSIDS: dict[str, str] = {
    "A4C4671C-499F-101B-BB78-00AA00383CBB": "Collection",
}

# IUnknown + IDispatch, shared by every interface.
COMMON: dict[int, tuple[str, str]] = {
    0x00: ("QueryInterface", "method"),
    0x04: ("AddRef", "method"),
    0x08: ("Release", "method"),
    0x0C: ("GetTypeInfoCount", "method"),
    0x10: ("GetTypeInfo", "method"),
    0x14: ("GetIDsOfNames", "method"),
    0x18: ("Invoke", "method"),
}

MEMBERS: dict[str, dict[int, tuple[str, str]]] = {
    # The global object behind Unload, App, Clipboard, ... (IUnknown only, no IDispatch)
    "Global": {
        0x0C: ("Load", "method"),
        0x10: ("Unload", "method"),
        0x14: ("App", "get"),
        0x1C: ("Clipboard", "get"),
    },
    "Form": {
        0x50: ("Caption", "get"),
        0x54: ("Caption", "let"),
        0x64: ("BackColor", "let"),
        0x1BC: ("Visible", "let"),
        0x1C0: ("Tag", "get"),
        0x1C4: ("Tag", "let"),
        0x80: ("Width", "get"),
        0x84: ("Width", "let"),
        0xB0: ("ActiveForm", "get"),  # MDIForm (same layout as Form)
        0x218: ("Controls", "get"),
        0x2A0: ("Refresh", "method"),
        0x2A4: ("Move", "method"),
        0x2B0: ("Show", "method"),
        0x2EC: ("Arrange", "method"),  # MDIForm
    },
    # measured on the visualbasic-rs docs fixture (Page.dob)
    "UserDocument": {
        0x100: ("ScaleWidth", "get"),
        0x308: ("Refresh", "method"),
        0x360: ("PropertyChanged", "method"),
    },
    # measured on the visualbasic-rs fixtures (ocx Knob / KnobPage, forms Gauge)
    "UserControl": {
        0xE4: ("CurrentX", "let"),
        0xEC: ("CurrentY", "let"),
        0x100: ("ScaleWidth", "get"),
        0x108: ("ScaleHeight", "get"),
        0x35C: ("Cls", "method"),
        0x360: ("Line", "method"),
        0x338: ("Refresh", "method"),
        0x390: ("PropertyChanged", "method"),
    },
    "PropertyPage": {
        0x54: ("Caption", "let"),
        0x2A0: ("SelectedControls", "get"),
        0x2AC: ("Changed", "let"),
    },
    # the object a form returns for a control array (recorded under the all-zero IID)
    "ControlArray": {
        0x40: ("Item", "get"),
        0x44: ("LBound", "get"),
        0x48: ("UBound", "get"),
        0x4C: ("Count", "get"),
    },
    "SelectedControls": {
        0x1C: ("Count", "get"),
        0x20: ("Item", "get"),
    },
    "Label": {
        0x50: ("Caption", "get"),
        0x54: ("Caption", "let"),
        0x80: ("Width", "get"),
        0x84: ("Width", "let"),
    },
    "CommandButton": {
        0x54: ("Caption", "let"),  # measured on the forms fixture (Board.frm)
        0x68: ("Left", "get"),
        0x6C: ("Left", "let"),
        0x70: ("Top", "get"),
        0x74: ("Top", "let"),
        0x80: ("Height", "get"),
        0x88: ("Enabled", "get"),
        0x8C: ("Enabled", "let"),
        0x94: ("Visible", "let"),
    },
    "Line": {
        0x70: ("X2", "get"),
        0x74: ("X2", "let"),
    },
    "CheckBox": {
        0x50: ("Caption", "get"),
        0x54: ("Caption", "let"),
        0xE0: ("Value", "get"),
        0xE4: ("Value", "let"),
        0x108: ("Tag", "get"),
        0x10C: ("Tag", "let"),
    },
    "TextBox": {
        0x7C: ("Width", "let"),  # measured on the docs fixture (Page.dob)
        0xA0: ("Text", "get"),
        0xA4: ("Text", "let"),
        0x114: ("SelStart", "let"),
        0x11C: ("SelLength", "let"),
        0x204: ("SetFocus", "method"),
    },
    "ComboBox": {
        0xA8: ("Text", "get"),
        0xAC: ("Text", "let"),
        0xE8: ("ListCount", "get"),
        0xF8: ("List", "get"),
        0x140: ("Tag", "get"),
        0x144: ("Tag", "let"),
        0x1E8: ("Clear", "method"),
        0x1EC: ("AddItem", "method"),
    },
    "ListBox": {
        0xD8: ("ListCount", "get"),
        0xE8: ("List", "get"),
        0x138: ("Selected", "get"),
        0x13C: ("Selected", "let"),
        0x140: ("SelCount", "get"),
        0x1E8: ("Clear", "method"),
        0x1EC: ("AddItem", "method"),
    },
    "HScrollBar": {
        0xB8: ("Value", "get"),
        0xBC: ("Value", "let"),
    },
    "Timer": {
        0x58: ("Enabled", "get"),
        0x5C: ("Enabled", "let"),
    },
    "Menu": {
        0x68: ("Checked", "get"),
        0x6C: ("Checked", "let"),
    },
    "Clipboard": {
        0x50: ("Clear", "method"),
        0x5C: ("GetText", "get"),  # a method that returns the text: an out parameter last
        0x60: ("SetText", "method"),
    },
    # VBA's Err object (rtcErrObj). Number, Description and Clear were measured;
    # the rest follow the interface's member order.
    "Collection": {
        0x1C: ("Item", "method"),
        0x20: ("Add", "method"),
        0x24: ("Count", "get"),
        0x28: ("Remove", "method"),
    },
    "ErrObject": {
        0x1C: ("Number", "get"),
        0x20: ("Number", "let"),
        0x24: ("Source", "get"),
        0x28: ("Source", "let"),
        0x2C: ("Description", "get"),
        0x30: ("Description", "let"),
        0x34: ("HelpFile", "get"),
        0x38: ("HelpFile", "let"),
        0x3C: ("HelpContext", "get"),
        0x40: ("HelpContext", "let"),
        0x44: ("Raise", "method"),
        0x48: ("Clear", "method"),
        0x4C: ("LastDllError", "get"),
    },
    "App": {
        0xB8: ("Major", "get"),
        0xC0: ("Minor", "get"),
        0xC8: ("Revision", "get"),
    },
}

# Members whose value is another object: (interface, offset) -> its interface.
OBJECT_RETURNS: dict[tuple[str, int], str] = {
    ("Global", 0x14): "App",
    ("Global", 0x1C): "Clipboard",
    ("PropertyPage", 0x2A0): "SelectedControls",
}

# Properties whose -1/0 values read better as True/False.
BOOLEAN_PROPS = {"Enabled", "Visible", "Checked", "Selected", "Locked", "TabStop", "Cancel", "Default",
                 "Changed", "AutoRedraw"}
