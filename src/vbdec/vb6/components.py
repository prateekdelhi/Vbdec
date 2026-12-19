"""What an ActiveX project (OCX / ActiveX DLL / ActiveX EXE) says about its own objects.

Such a project embeds a type library (resource ``TYPELIB``): the default
interface ``_Knob`` of each public class or UserControl names its members by
DISPID, and the events interface ``__Knob`` names its events in declaration
order. A Standard EXE has no type library, so there these names are unknown.
"""
from __future__ import annotations

from ..typelib import TypeInfo, TypeLib, TypeLibError, parse_typelib

_CACHE: dict[int, TypeLib | None] = {}


def project_typelib(project) -> TypeLib | None:
    key = id(project)
    if key not in _CACHE:
        lib = None
        try:
            from ..resources import list_resources

            raw = next((r.raw for r in list_resources(project.image) if r.type == "TYPELIB"), None)
            if raw:
                lib = parse_typelib(raw)
        except (TypeLibError, ValueError, IndexError, KeyError):
            lib = None
        _CACHE[key] = lib
    return _CACHE[key]


def _info(project, name: str) -> TypeInfo | None:
    lib = project_typelib(project)
    return lib.by_name().get(name.lower()) if lib is not None else None


def event_names(project, obj_name: str) -> list[str]:
    """Declared events of a class or UserControl, in declaration order (by DISPID)."""
    ti = _info(project, f"__{obj_name}")
    if ti is None:
        return []
    return [m.name for m in sorted(ti.members, key=lambda m: m.memid)]


def dispid_member(project, obj_name: str, dispid: int) -> str | None:
    """Name of the member with ``dispid`` in the object's default interface."""
    ti = _info(project, f"_{obj_name}")
    if ti is None:
        return None
    return next((m.name for m in ti.members if m.memid == dispid), None)


def event_params(project, obj_name: str, event: str) -> list[str] | None:
    """Parameter names of a declared event, or None when unknown."""
    ti = _info(project, f"__{obj_name}")
    if ti is None:
        return None
    m = next((m for m in ti.members if m.name.lower() == event.lower()), None)
    return list(m.params) if m is not None else None


def event_declarations(project, obj_name: str) -> list[str]:
    """``Public Event Turned(ByVal Position, ByVal Delta)`` lines for an object's events."""
    ti = _info(project, f"__{obj_name}")
    if ti is None:
        return []
    out = []
    for m in sorted(ti.members, key=lambda m: m.memid):
        out.append(f"Public Event {m.name}(" + ", ".join(f"ByVal {p}" for p in m.params) + ")")
    return out


def hosted_class(obj, control_name: str, project) -> str | None:
    """The project's own UserControl that ``control_name`` on ``obj``'s designer is an instance of."""
    if obj.form is None:
        return None
    own = {o.name.lower(): o.name for o in project.objects}
    for c in obj.form.root.walk():
        if c.name == control_name and c.prog_id:
            return own.get(c.prog_id.rsplit(".", 1)[-1].lower())
    return None
