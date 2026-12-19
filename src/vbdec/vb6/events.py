"""Event names by control type and event slot.

The slot of an event handler is the event's position in the control's events
interface. Only names confirmed on real compiled programs (matched against
their source) are listed; other slots keep a generic ``EventN`` name.
"""
from __future__ import annotations

from .formprops import CTYPE_FORM, CTYPE_MDIFORM

# Full events interface of a Form, in slot order (31 slots). Confirmed slots:
# Load (6), Unload (8), KeyDown (15), KeyPress (16), Terminate (24).
FORM_EVENTS = [
    "DragDrop", "DragOver", "LinkClose", "LinkError", "LinkExecute", "LinkOpen",
    "Load", "Resize", "Unload", "QueryUnload", "Activate", "Deactivate", "Click",
    "DblClick", "GotFocus", "KeyDown", "KeyPress", "KeyUp", "LostFocus", "MouseDown",
    "MouseMove", "MouseUp", "Paint", "Initialize", "Terminate", "OLECompleteDrag",
    "OLEDragDrop", "OLEDragOver", "OLEGiveFeedback", "OLESetData", "OLEStartDrag",
]

# Slots of intrinsic controls confirmed on real programs.
KNOWN_EVENTS: dict[int, dict[int, str]] = {
    1: {1: "Click"},    # Label (slot 0 is Change)
    2: {0: "Change"},   # TextBox
    4: {0: "Click"},    # CommandButton
    5: {0: "Click"},    # CheckBox
    9: {0: "Change"},   # HScrollBar
    11: {0: "Timer"},   # Timer
    19: {0: "Click"},   # Menu
}


def event_name(ctype: int | None, slot: int, event_count: int | None = None) -> str | None:
    if ctype in (CTYPE_FORM, CTYPE_MDIFORM) and (event_count in (None, len(FORM_EVENTS))):
        return FORM_EVENTS[slot] if slot < len(FORM_EVENTS) else None
    return KNOWN_EVENTS.get(ctype, {}).get(slot)
