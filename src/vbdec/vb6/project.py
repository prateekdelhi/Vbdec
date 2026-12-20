"""Locate and parse the VB5/VB6 project structures inside a PE image."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..binstruct import StructError
from ..pe import PEError, PEImage
from .forms import FormData, FormError, read_form
from .structures import (
    EXTERNAL_TYPE_COM,
    EXTERNAL_TYPE_DECLARE,
    OBJ_HAS_OPTIONAL_INFO,
    VB_MAGIC,
    ControlInfo,
    ExternalDeclare,
    ExternalTableEntry,
    GuiTableEntry,
    ObjectInfo,
    ObjectTable,
    OptionalObjectInfo,
    ProjectInfo,
    PublicObjectDescriptor,
    VBHeader,
    classify_object,
)

RUNTIME_DLLS = ("msvbvm60.dll", "msvbvm50.dll")
EVENT_TABLE_HEADER = 0x18  # null, lpControlInfo, lpObjectInfo, QueryInterface, AddRef, Release
EVENT_TABLE_HEADER_COM = 0x28  # ...plus the four IDispatch slots
CONTROL_TYPE_COM = 0x2E

# Sanity limits so corrupt / hostile files can't make us loop forever.
MAX_OBJECTS = 4096
MAX_METHODS = 8192
MAX_CONTROLS = 8192
MAX_EVENTS = 1024


class NotVBError(Exception):
    """The file is a valid PE but not a VB5/VB6 compiled binary."""


@dataclass
class VBMethod:
    index: int
    name: str | None
    address: int


@dataclass
class VBEventHandler:
    index: int
    address: int  # address of the event stub
    stub_kind: str = "unknown"  # "native", "pcode" or "unknown"
    target: int = 0  # native: handler code; pcode: entry of ObjectInfo.lpMethods
    method_index: int | None = None  # index into the object's method table, when known


@dataclass
class VBControl:
    name: str
    index: int
    control_type: int
    event_count: int
    handlers: list[VBEventHandler] = field(default_factory=list)
    info: ControlInfo | None = None


@dataclass
class VBObject:
    index: int
    name: str
    kind: str
    object_type: int
    descriptor: PublicObjectDescriptor
    info: ObjectInfo | None
    optional: OptionalObjectInfo | None
    methods: list[VBMethod] = field(default_factory=list)
    controls: list[VBControl] = field(default_factory=list)
    form: FormData | None = None
    public_vars: list[VBPublicVar] = field(default_factory=list)


@dataclass
class VBPublicVar:
    """A ``Public`` variable of a form, class or module (its name survives compilation)."""

    name: str
    dispid: int  # position among the object's public variables (its get/let link pair)
    offset: int  # where it lives in the object's instance data (Me + offset)
    type_code: int

    @property
    def type_name(self) -> str:
        return PUBLIC_VAR_TYPES.get(self.type_code, "")


# Type codes of public variable records (the same codes as the procedure records' parameter
# types). Other types (a class, a UDT) are shown without "As".
PUBLIC_VAR_TYPES = {0x03: "Boolean", 0x05: "Byte", 0x06: "Integer", 0x08: "Long", 0x0A: "Single",
                    0x0B: "Double", 0x0C: "Date", 0x0D: "Currency", 0x0F: "Variant", 0x10: "String",
                    0x1B: "Object"}


@dataclass
class VBDeclare:
    library: str
    function: str


@dataclass
class VBProject:
    image: PEImage
    header_va: int
    header: VBHeader
    project_info: ProjectInfo
    object_table: ObjectTable
    runtime_dll: str | None
    name: str
    description: str
    exe_name: str
    help_file: str
    path: str
    objects: list[VBObject] = field(default_factory=list)
    gui_table: list[GuiTableEntry] = field(default_factory=list)
    declares: list[VBDeclare] = field(default_factory=list)
    com_references: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def is_native(self) -> bool:
        return self.project_info.lp_native_code != 0

    @property
    def code_type(self) -> str:
        return "Native code" if self.is_native else "P-Code"

    @property
    def vb_version(self) -> str:
        if self.runtime_dll and "50" in self.runtime_dll:
            return "VB5"
        return "VB6"


# ---------------------------------------------------------------------------
# locating the header
# ---------------------------------------------------------------------------

def _looks_like_header(img: PEImage, va: int) -> bool:
    try:
        if img.read(va, 4) != VB_MAGIC.encode():
            return False
        hdr = VBHeader.parse(img.read(va, VBHeader.size()), va)
        return img.is_valid_va(hdr.lp_project_info)
    except (PEError, StructError):
        return False


def find_vb_header(img: PEImage) -> int:
    """Return the VA of the VBHeader.

    Standard VB entry point is ``push offset VBHeader; call ThunRTMain``.
    Falls back to scanning sections for the ``VB5!`` signature.
    """
    try:
        ep = img.read(img.entry_point, 10)
        if ep[0] == 0x68 and ep[5] == 0xE8:
            va = int.from_bytes(ep[1:5], "little")
            if _looks_like_header(img, va):
                return va
    except PEError:
        pass

    magic = VB_MAGIC.encode()
    for sec in img.sections:
        if not sec.raw_size:
            continue
        blob = img.data[sec.raw_offset : sec.raw_offset + sec.raw_size]
        pos = blob.find(magic)
        while pos >= 0:
            va = sec.va + pos
            if _looks_like_header(img, va):
                return va
            pos = blob.find(magic, pos + 1)
    raise NotVBError("no VB5/VB6 header found (not a VB5/VB6 compiled binary)")


def _runtime_dll(img: PEImage) -> str | None:
    for dll in img.imports():
        if dll.lower() in RUNTIME_DLLS:
            return dll
    return None


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def _safe_cstr(img: PEImage, va: int, warnings: list[str], what: str) -> str:
    if not va:
        return ""
    try:
        return img.cstr(va)
    except PEError as exc:
        warnings.append(f"{what}: {exc}")
        return ""


def _parse(img: PEImage, cls, va: int):
    return cls.parse(img.read(va, cls.size()), va)


def load_project(img: PEImage) -> VBProject:
    warnings: list[str] = []
    hdr_va = find_vb_header(img)
    hdr = _parse(img, VBHeader, hdr_va)
    pinfo = _parse(img, ProjectInfo, hdr.lp_project_info)
    otable = _parse(img, ObjectTable, pinfo.lp_object_table)

    def hdr_str(off: int, what: str) -> str:
        return _safe_cstr(img, hdr_va + off, warnings, what) if off else ""

    name = hdr_str(hdr.off_project_name, "project name")
    if not name and otable.lp_project_name:
        name = _safe_cstr(img, otable.lp_project_name, warnings, "project name")

    path = pinfo.path_information.decode("utf-16-le", errors="replace").split("\0", 1)[0]

    project = VBProject(
        image=img,
        header_va=hdr_va,
        header=hdr,
        project_info=pinfo,
        object_table=otable,
        runtime_dll=_runtime_dll(img),
        name=name,
        description=hdr_str(hdr.off_project_description, "project description"),
        exe_name=hdr_str(hdr.off_project_exe_name, "exe name"),
        help_file=hdr_str(hdr.off_project_help_file, "help file"),
        path=path,
        warnings=warnings,
    )

    _parse_objects(project)
    _parse_gui_table(project)
    _parse_externals(project)
    return project


def _parse_objects(project: VBProject) -> None:
    img, ot, warnings = project.image, project.object_table, project.warnings
    count = ot.total_objects
    if count > MAX_OBJECTS:
        warnings.append(f"object count {count} looks corrupt; truncating to {MAX_OBJECTS}")
        count = MAX_OBJECTS
    size = PublicObjectDescriptor.size()
    for i in range(count):
        va = ot.lp_object_array + i * size
        try:
            desc = _parse(img, PublicObjectDescriptor, va)
        except (PEError, StructError) as exc:
            warnings.append(f"object #{i}: cannot read descriptor: {exc}")
            continue
        obj = VBObject(
            index=i,
            name=_safe_cstr(img, desc.lp_object_name, warnings, f"object #{i} name") or f"Object{i}",
            kind=classify_object(desc.object_type),
            object_type=desc.object_type,
            descriptor=desc,
            info=None,
            optional=None,
        )
        try:
            _parse_object_body(project, obj)
        except (PEError, StructError) as exc:
            warnings.append(f"object {obj.name}: {exc}")
        project.objects.append(obj)


def _method_name(img: PEImage, ptr: int) -> str | None:
    """A public procedure name, or None (private procedures have no name entry)."""
    if not ptr or not img.is_valid_va(ptr):
        return None
    try:
        name = img.cstr(ptr, 256)
    except PEError:
        return None
    return name if name and (name[0].isalpha() or name[0] == "_") and name.replace("_", "a").isalnum() else None


def _parse_object_body(project: VBProject, obj: VBObject) -> None:
    img, warnings = project.image, project.warnings
    desc = obj.descriptor
    if desc.lp_object_info:
        obj.info = _parse(img, ObjectInfo, desc.lp_object_info)
        if desc.object_type & OBJ_HAS_OPTIONAL_INFO:
            obj.optional = _parse(img, OptionalObjectInfo, desc.lp_object_info + ObjectInfo.size())

    # Method names (public descriptor) and method addresses (object info).
    names: list[str | None] = []
    n_names = min(desc.method_count, MAX_METHODS)
    if desc.lp_method_names and n_names:
        for j in range(n_names):
            ptr = img.u32(desc.lp_method_names + 4 * j)
            names.append(_method_name(img, ptr))

    addrs: list[int] = []
    if obj.info and obj.info.lp_methods and img.is_valid_va(obj.info.lp_methods):
        n_addr = min(obj.info.method_count, MAX_METHODS)
        addrs = [img.u32(obj.info.lp_methods + 4 * j) for j in range(n_addr)]

    method_addrs = {a: j for j, a in enumerate(addrs) if a}
    for j in range(max(len(names), len(addrs))):
        obj.methods.append(
            VBMethod(
                index=j,
                name=names[j] if j < len(names) else None,
                address=addrs[j] if j < len(addrs) else 0,
            )
        )

    obj.public_vars = _public_vars(img, obj)

    if obj.optional and obj.optional.lp_controls and obj.optional.control_count:
        n_ctl = obj.optional.control_count
        if n_ctl > MAX_CONTROLS:
            warnings.append(f"{obj.name}: control count {n_ctl} looks corrupt")
            n_ctl = MAX_CONTROLS
        csize = ControlInfo.size()
        for k in range(n_ctl):
            cinfo = _parse(img, ControlInfo, obj.optional.lp_controls + k * csize)
            ctl = VBControl(
                name=_safe_cstr(img, cinfo.lp_name, warnings, f"{obj.name} control name") or f"Control{k}",
                index=cinfo.index,
                control_type=cinfo.control_type,
                event_count=cinfo.event_count,
                info=cinfo,
            )
            if cinfo.lp_event_table and img.is_valid_va(cinfo.lp_event_table):
                hdr = EVENT_TABLE_HEADER_COM if cinfo.control_type == CONTROL_TYPE_COM else EVENT_TABLE_HEADER
                for e in range(min(cinfo.event_count, MAX_EVENTS)):
                    addr = img.u32(cinfo.lp_event_table + hdr + 4 * e)
                    if addr:
                        ctl.handlers.append(_decode_stub(img, e, addr, method_addrs))
            obj.controls.append(ctl)


def _public_vars(img: PEImage, obj: VBObject) -> list[VBPublicVar]:
    """Public variables, from the private object descriptor.

    The descriptor holds the variable count at +0x10 and, at +0x20, an array of
    pointers (one per variable, in declaration order) to 28-byte records:
    ``name*, 0, 0, dispid, flags, offset, type``."""
    out: list[VBPublicVar] = []
    try:
        if obj.info is None or not obj.info.lp_private_object or not img.is_valid_va(obj.info.lp_private_object):
            return out
        base = obj.info.lp_private_object
        count, table = img.u32(base + 0x10), img.u32(base + 0x20)
        if not 0 < count <= 4096 or not img.is_valid_va(table):
            return out
        for i in range(count):
            rec = img.u32(table + 4 * i)
            if not img.is_valid_va(rec):
                break
            dispid = img.u32(rec + 12)
            if dispid >> 16 != 0x4003:
                break
            name = _method_name(img, img.u32(rec)) or f"Var{i + 1}"
            out.append(VBPublicVar(name, dispid & 0xFFFF, img.u32(rec + 20), img.u32(rec + 24)))
    except PEError:
        return []
    return out


def _decode_stub(img: PEImage, index: int, stub: int, method_addrs: dict[int, int]) -> VBEventHandler:
    """Decode an event stub.

    native: ``81 6C 24 04 imm32 / E9 rel32`` (sub [esp+4], imm; jmp handler)
    p-code: ``B8 imm32 / 66 3D 33 C0 / BA method / 68 engine / C3``
    """
    h = VBEventHandler(index=index, address=stub)
    try:
        code = img.read(stub, 17)
    except PEError:
        return h
    if code[:4] == b"\x81\x6c\x24\x04" and code[8] == 0xE9:
        h.stub_kind = "native"
        h.target = (stub + 13 + int.from_bytes(code[9:13], "little", signed=True)) & 0xFFFFFFFF
        h.method_index = method_addrs.get(h.target)
    elif code[0] == 0xB8 and code[5:9] == b"\x66\x3d\x33\xc0" and code[9] == 0xBA:
        h.stub_kind = "pcode"
        h.target = int.from_bytes(code[10:14], "little")
        h.method_index = method_addrs.get(h.target)
    return h


def _parse_gui_table(project: VBProject) -> None:
    img, hdr = project.image, project.header
    if not hdr.lp_gui_table or not hdr.form_count:
        return
    va = hdr.lp_gui_table
    for i in range(min(hdr.form_count, MAX_OBJECTS)):
        try:
            entry = _parse(img, GuiTableEntry, va)
        except (PEError, StructError) as exc:
            project.warnings.append(f"GUI table entry #{i}: {exc}")
            break
        project.gui_table.append(entry)
        _attach_form(project, i, entry)
        va += entry.struct_size or GuiTableEntry.size()


def _attach_form(project: VBProject, i: int, entry: GuiTableEntry) -> None:
    if not entry.lp_form_data:
        return
    try:
        form = read_form(project.image, entry.lp_form_data)
        form.gui_entry_va = entry.address
    except (FormError, PEError, StructError) as exc:
        project.warnings.append(f"form #{i}: {exc}")
        return
    # GuiTable.object_id is the index of the form's object; fall back to the name.
    target = None
    if entry.object_id < len(project.objects):
        cand = project.objects[entry.object_id]
        if cand.name == form.root.name or cand.kind != "Module":
            target = cand
    if target is None or target.name != form.root.name:
        target = next((o for o in project.objects if o.name == form.root.name), target)
    if target is None:
        project.warnings.append(f"form #{i} ({form.root.name}): no matching object")
        return
    target.form = form
    # PropertyPage and UserDocument share an object type; the designer's own type tells them apart
    designer = {20: "MDIForm", 40: "UserControl", 41: "PropertyPage", 42: "UserDocument"}.get(form.root.ctype)
    if designer and target.kind in ("Form", "UserControl", "UserDocument", "PropertyPage"):
        target.kind = designer if designer != "MDIForm" else target.kind
    project.warnings += [f"{target.name}: {w}" for w in form.warnings]


def _parse_externals(project: VBProject) -> None:
    img, pinfo = project.image, project.project_info
    if not pinfo.lp_external_table or not pinfo.external_count:
        return
    for i in range(min(pinfo.external_count, MAX_METHODS)):
        try:
            ent = _parse(img, ExternalTableEntry, pinfo.lp_external_table + 8 * i)
            if ent.type == EXTERNAL_TYPE_DECLARE and ent.lp_data:
                dec = _parse(img, ExternalDeclare, ent.lp_data)
                project.declares.append(
                    VBDeclare(
                        library=_safe_cstr(img, dec.lp_library, project.warnings, "declare lib"),
                        function=_safe_cstr(img, dec.lp_function, project.warnings, "declare fn"),
                    )
                )
            elif ent.type == EXTERNAL_TYPE_COM:
                project.com_references += 1
        except (PEError, StructError) as exc:
            project.warnings.append(f"external #{i}: {exc}")


def open_file(path: str) -> VBProject:
    return load_project(PEImage.from_file(path))
