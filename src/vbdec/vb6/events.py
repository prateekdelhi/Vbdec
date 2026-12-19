"""Event names by control class and event slot.

The slot of an event handler is the event's position in the control's events
interface (vtable offset 0x0C + 4 * slot). The table
(``data/vb6_events.csv``) lists the events interfaces of ``VB6.OLB`` and the
runtime's ``IClassModuleEvt``; it comes from the visualbasic-rs project
(Apache License 2.0, see ``data/NOTICE-visualbasic-rs.txt``). ``Extender`` is
the first 9 slots of a UserControl placed on a form; the control's own events
follow in declaration order.
"""
from __future__ import annotations

import csv
import os
from functools import lru_cache

from .formprops import CONTROL_TYPES as CTYPE_NAMES

EXTENDER_SLOTS = 9


@lru_cache(maxsize=1)
def _table() -> dict[str, dict[int, str]]:
    path = os.path.join(os.path.dirname(__file__), "..", "data", "vb6_events.csv")
    out: dict[str, dict[int, str]] = {}
    with open(path, encoding="utf-8") as fh:
        rows = (ln for ln in fh if not ln.startswith("#"))
        for row in csv.DictReader(rows):
            out.setdefault(row["control"], {})[int(row["slot"])] = row["name"]
    return out


def class_event(cls: str, slot: int) -> str | None:
    """Event ``slot`` of control class ``cls`` ("TextBox", "Form", "UserControl", "Class", ...)."""
    return _table().get(cls, {}).get(slot)


def event_name(ctype: int | str | None, slot: int, event_count: int | None = None) -> str | None:
    """Event name for a control type code (or class name) and slot."""
    cls = ctype if isinstance(ctype, str) else CTYPE_NAMES.get(ctype) if ctype is not None else None
    if cls is None:
        return None
    return class_event(cls, slot)


def hosted_event(own_events: list[str], slot: int) -> str | None:
    """A UserControl instance on its host: the extender's events, then the control's own."""
    if slot < EXTENDER_SLOTS:
        return class_event("Extender", slot)
    k = slot - EXTENDER_SLOTS
    return own_events[k] if k < len(own_events) else None
