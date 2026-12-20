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


# Properties added after VB5 sit outside the control's original interface, and so do the
# ones the runtime lists after them.
_LATE_PROPERTIES = {"CausesValidation", "DataMember", "DataFormat", "DataSource(obj)"}
_OBJECT_SER = {20, 21, 22, 25, 32}  # Font, Picture, objects: assigned with Set
_derived_cache: dict[str, dict[int, tuple[str, str]]] | None = None


def derived_properties() -> dict[str, dict[int, tuple[str, str]]]:
    """Property get/let slots from the runtime's property tables
    (``data/vb6_control_properties.csv``, visualbasic-rs, Apache License 2.0).

    A control's interface lists its properties in the runtime's table order, a get
    and a let slot each, from offset 0x50 for entry 1 (``0x58 + 8 * (index - 2)``);
    this matches every property measured on sample programs. Methods are not in the
    table, so they come only from measurements or a type library."""
    global _derived_cache
    if _derived_cache is None:
        import csv
        import os

        rows: dict[str, list[tuple[int, str, int]]] = {}
        path = os.path.join(os.path.dirname(__file__), "..", "data", "vb6_control_properties.csv")
        try:
            with open(path, encoding="utf-8") as fh:
                for r in csv.DictReader(ln for ln in fh if not ln.startswith("#")):
                    rows.setdefault(r["control_type"], []).append((int(r["index"]), r["name"], int(r["ser_type"])))
        except (OSError, ValueError, KeyError):
            rows = {}
        out: dict[str, dict[int, tuple[str, str]]] = {}
        for ctl, entries in rows.items():
            cut = min((i for i, n, _ in entries if n in _LATE_PROPERTIES), default=1 << 30)
            table: dict[int, tuple[str, str]] = {}
            for idx, name, ser in entries:
                if not 1 <= idx < cut or name in ("_", "Name", "ClientSize") or name.startswith("Extender"):
                    continue
                name = "Left" if name == "Bounds" else name
                off = 0x58 + 8 * (idx - 2)
                table[off] = (name, "get")
                table[off + 4] = (name, "set" if ser in _OBJECT_SER else "let")
            out[ctl] = table
        _derived_cache = out
    return {k: dict(v) for k, v in _derived_cache.items()}


def _add_ado(members: dict, iids: dict, returns: dict, counts: dict) -> None:
    """ADO 2.x (Connection, Recordset, Fields, Field, Command …) from
    ``data/ado_members.csv``: database code in VB programs is mostly ADO calls."""
    import csv
    import os

    path = os.path.join(os.path.dirname(__file__), "..", "data", "ado_members.csv")
    try:
        with open(path, encoding="utf-8") as fh:
            for r in csv.DictReader(ln for ln in fh if not ln.startswith("#")):
                off = int(r["offset"], 16)
                members.setdefault(r["interface"], {})[off] = (r["member"], r["invoke"])
                if r["iid"]:
                    iids.setdefault(r["iid"], r["interface"])
                if r["returns"]:
                    returns[(r["interface"], off)] = r["returns"]
                counts[(r["interface"], off)] = (int(r["nargs"]), r["retval"] == "1")
    except (OSError, KeyError, ValueError):
        pass


@dataclass
class MemberTables:
    members: dict[str, dict[int, tuple[str, str]]] = field(default_factory=dict)
    iids: dict[str, str] = field(default_factory=dict)  # interface IID -> interface name
    object_returns: dict[tuple[str, int], str] = field(default_factory=dict)  # member returning an object
    common: dict[int, tuple[str, str]] = field(default_factory=dict)
    booleans: set[str] = field(default_factory=set)
    source: str = "built-in"
    # (interface, offset) -> (values the call pushes, last parameter receives the result)
    arg_counts: dict[tuple[str, int], tuple[int, bool]] = field(default_factory=dict)

    @classmethod
    def builtin(cls) -> MemberTables:
        from .members_data import BOOLEAN_PROPS, COMMON, IIDS, MEMBERS, OBJECT_RETURNS

        members = derived_properties()
        for k, v in MEMBERS.items():  # measured entries win
            members.setdefault(k, {}).update(v)
        iids, returns, counts = dict(IIDS), dict(OBJECT_RETURNS), {}
        _add_ado(members, iids, returns, counts)
        return cls(
            members,
            iids,
            returns,
            dict(COMMON),
            set(BOOLEAN_PROPS),
            arg_counts=counts,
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

    def arg_count(self, iface: str, offset: int) -> tuple[int, bool] | None:
        return self.arg_counts.get((iface, offset))

    def returns(self, iface: str, offset: int) -> str | None:
        return self.object_returns.get((iface, offset))
