"""Named VB constants for numbers the compiler folded in (key codes, MsgBox styles)."""

from __future__ import annotations

_KEYS = {
    1: "vbKeyLButton", 2: "vbKeyRButton", 3: "vbKeyCancel", 4: "vbKeyMButton", 8: "vbKeyBack", 9: "vbKeyTab",
    12: "vbKeyClear", 13: "vbKeyReturn", 16: "vbKeyShift", 17: "vbKeyControl", 18: "vbKeyMenu",
    19: "vbKeyPause", 20: "vbKeyCapital", 27: "vbKeyEscape", 32: "vbKeySpace", 33: "vbKeyPageUp",
    34: "vbKeyPageDown", 35: "vbKeyEnd", 36: "vbKeyHome", 37: "vbKeyLeft", 38: "vbKeyUp", 39: "vbKeyRight",
    40: "vbKeyDown", 41: "vbKeySelect", 42: "vbKeyPrint", 43: "vbKeyExecute", 44: "vbKeySnapshot",
    45: "vbKeyInsert", 46: "vbKeyDelete", 47: "vbKeyHelp", 144: "vbKeyNumlock", 145: "vbKeyScrollLock",
    106: "vbKeyMultiply", 107: "vbKeyAdd", 108: "vbKeySeparator", 109: "vbKeySubtract", 110: "vbKeyDecimal",
    111: "vbKeyDivide",
}
_KEYS.update({48 + i: f"vbKey{i}" for i in range(10)})
_KEYS.update({65 + i: f"vbKey{chr(65 + i)}" for i in range(26)})
_KEYS.update({96 + i: f"vbKeyNumpad{i}" for i in range(10)})
_KEYS.update({111 + i: f"vbKeyF{i}" for i in range(1, 17)})

# KeyAscii holds characters: only the control keys read better as names
_ASCII = {8: "vbKeyBack", 9: "vbKeyTab", 13: "vbKeyReturn", 27: "vbKeyEscape", 32: "vbKeySpace"}

_BUTTONS = {0: "vbOKOnly", 1: "vbOKCancel", 2: "vbAbortRetryIgnore", 3: "vbYesNoCancel", 4: "vbYesNo",
            5: "vbRetryCancel"}
_ICONS = {16: "vbCritical", 32: "vbQuestion", 48: "vbExclamation", 64: "vbInformation"}
_DEFAULTS = {256: "vbDefaultButton2", 512: "vbDefaultButton3", 768: "vbDefaultButton4"}
_MODAL = {4096: "vbSystemModal"}
_FLAGS = {16384: "vbMsgBoxHelpButton", 65536: "vbMsgBoxSetForeground", 524288: "vbMsgBoxRight",
          1048576: "vbMsgBoxRtlReading"}
RESULTS = {1: "vbOK", 2: "vbCancel", 3: "vbAbort", 4: "vbRetry", 5: "vbIgnore", 6: "vbYes", 7: "vbNo"}


def key_name(param: str, value: int) -> str | None:
    """The vbKey constant for a key event parameter compared with ``value``."""
    if param == "KeyCode":
        return _KEYS.get(value)
    if param == "KeyAscii":
        return _ASCII.get(value)
    return None


def msgbox_style(value: int) -> str | None:
    """``vbExclamation + vbYesNo`` for 52, or ``None`` if the number has unknown bits."""
    parts = []
    rest = value
    for table, mask in ((_ICONS, 0x70), (_BUTTONS, 0x0F), (_DEFAULTS, 0x300), (_MODAL, 0x3000)):
        part = rest & mask
        if part:
            if part not in table:
                return None
            parts.append(table[part])
            rest &= ~mask
    for bit, name in _FLAGS.items():
        if rest & bit:
            parts.append(name)
            rest &= ~bit
    if rest:
        return None
    return " + ".join(parts) if parts else "vbOKOnly"
