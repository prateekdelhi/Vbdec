"""Member tables for VB's built-in objects: vtable offset -> (name, get/let/set/method).

The built-in tables (``members_data``) cover the members measured on sample
programs. A type library such as ``VB6.OLB`` from your own Visual Basic 6
installation can be merged in with :meth:`MemberTables.add_typelib` to name
every member; vbdec never ships that file.
"""
from __future__ import annotations

from dataclasses import dataclass, field

FORM_VTABLE_SIZE = 0x2F8  # size of the _Form interface; control accessors follow
# Size of each designer's built-in interface (cbSizeVft in VB6.OLB): its 256 control
# accessors follow, then the object's own methods (0x6F8 for a Form, 0x7A4 for a UserControl).
DESIGNER_VTABLE_SIZE = {"Form": 0x2F8, "MDIForm": 0x2F8, "UserControl": 0x3A4, "UserDocument": 0x370,
                        "PropertyPage": 0x310}


def _short(name: str) -> str:
    """``_CheckBox`` -> ``CheckBox`` (VB names its default interfaces with an underscore)."""
    return name[1:] if name.startswith("_") and len(name) > 1 else name


@dataclass
class MemberTables:
    members: dict[str, dict[int, tuple[str, str]]] = field(default_factory=dict)
    iids: dict[str, str] = field(default_factory=dict)  # interface IID -> interface name
    object_returns: dict[tuple[str, int], str] = field(default_factory=dict)  # member returning an object
    common: dict[int, tuple[str, str]] = field(default_factory=dict)
    booleans: set[str] = field(default_factory=set)
    source: str = "built-in"

    @classmethod
    def builtin(cls) -> MemberTables:
        from .members_data import BOOLEAN_PROPS, COMMON, IIDS, MEMBERS, OBJECT_RETURNS

        return cls(
            {k: dict(v) for k, v in MEMBERS.items()},
            dict(IIDS),
            dict(OBJECT_RETURNS),
            dict(COMMON),
            set(BOOLEAN_PROPS),
        )

    @classmethod
    def with_typelib(cls, path: str) -> MemberTables:
        tables = cls.builtin()
        tables.add_typelib(path)
        return tables

    def add_typelib(self, path: str) -> int:
        """Merge the interfaces of a type library (or a DLL/OCX that holds one).

        Returns the number of interfaces added. Type library entries win over
        the built-in ones."""
        from ..typelib import TYPEFLAG_FDUAL, load_typelib

        lib = load_typelib(path)
        added = 0
        for ti in lib.types:
            dual = ti.kind == "dispatch" and ti.flags & TYPEFLAG_FDUAL
            if not (ti.kind == "interface" or dual) or not ti.members:
                continue  # a pure dispinterface has no usable vtable
            name = _short(ti.name)
            table = self.members.setdefault(name, {})
            for m in ti.members:
                if m.vtable_offset >= 0:
                    table[m.vtable_offset] = (m.name, m.invoke)
            if ti.guid:
                self.iids[ti.guid] = name
            added += 1
        self.source = f"built-in + {lib.name or path}"
        return added

    def member(self, iface: str, offset: int) -> tuple[str, str] | None:
        hit = self.members.get(iface, {}).get(offset)
        if hit is None and (offset < 0x0C or iface not in ("Global",)):
            hit = self.common.get(offset)
        return hit

    def returns(self, iface: str, offset: int) -> str | None:
        return self.object_returns.get((iface, offset))
