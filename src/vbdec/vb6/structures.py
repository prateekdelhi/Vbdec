"""On-disk VB5/VB6 runtime structures.

Layouts follow the publicly documented VB5/6 internal structures (VBHeader,
ProjectInfo, ObjectTable, PublicObjectDescriptor, ObjectInfo, OptionalObjectInfo,
ControlInfo, GuiTable). All pointers are absolute virtual addresses.
"""
from __future__ import annotations

from ..binstruct import BinStruct

VB_MAGIC = "VB5!"


class VBHeader(BinStruct):
    FIELDS = [
        ("magic", "str:4"),
        ("runtime_build", "u16"),
        ("lang_dll", "str:14"),
        ("sec_lang_dll", "str:14"),
        ("runtime_revision", "u16"),
        ("lcid", "u32"),
        ("sec_lcid", "u32"),
        ("lp_sub_main", "u32"),
        ("lp_project_info", "u32"),
        ("mdl_int_ctls", "u32"),
        ("mdl_int_ctls2", "u32"),
        ("thread_flags", "u32"),
        ("thread_count", "u32"),
        ("form_count", "u16"),
        ("external_count", "u16"),
        ("thunk_count", "u32"),
        ("lp_gui_table", "u32"),
        ("lp_external_table", "u32"),
        ("lp_com_register_data", "u32"),
        ("off_project_description", "u32"),
        ("off_project_exe_name", "u32"),
        ("off_project_help_file", "u32"),
        ("off_project_name", "u32"),
    ]


class ProjectInfo(BinStruct):
    FIELDS = [
        ("version", "u32"),
        ("lp_object_table", "u32"),
        ("null1", "u32"),
        ("lp_code_start", "u32"),
        ("lp_code_end", "u32"),
        ("data_size", "u32"),
        ("lp_thread_space", "u32"),
        ("lp_vba_seh", "u32"),
        ("lp_native_code", "u32"),
        ("path_information", "bytes:528"),
        ("lp_external_table", "u32"),
        ("external_count", "u32"),
    ]


class ObjectTable(BinStruct):
    FIELDS = [
        ("lp_heap_link", "u32"),
        ("lp_exec_proj", "u32"),
        ("lp_project_info2", "u32"),
        ("reserved", "u32"),
        ("null1", "u32"),
        ("lp_project_object", "u32"),
        ("uuid_object", "guid"),
        ("compile_state", "u16"),
        ("total_objects", "u16"),
        ("compiled_objects", "u16"),
        ("objects_in_use", "u16"),
        ("lp_object_array", "u32"),
        ("ide_flag", "u32"),
        ("lp_ide_data", "u32"),
        ("lp_ide_data2", "u32"),
        ("lp_project_name", "u32"),
        ("lcid", "u32"),
        ("lcid2", "u32"),
        ("lp_ide_data3", "u32"),
        ("identifier", "u32"),
    ]


class PublicObjectDescriptor(BinStruct):
    FIELDS = [
        ("lp_object_info", "u32"),
        ("reserved", "u32"),
        ("lp_public_bytes", "u32"),
        ("lp_static_bytes", "u32"),
        ("lp_module_public", "u32"),
        ("lp_module_static", "u32"),
        ("lp_object_name", "u32"),
        ("method_count", "u32"),
        ("lp_method_names", "u32"),
        ("off_static_vars", "u32"),
        ("object_type", "u32"),
        ("null1", "u32"),
    ]


class ObjectInfo(BinStruct):
    FIELDS = [
        ("ref_count", "u16"),
        ("object_index", "u16"),
        ("lp_object_table", "u32"),
        ("lp_ide_data", "u32"),
        ("lp_private_object", "u32"),
        ("reserved", "u32"),
        ("null1", "u32"),
        ("lp_object", "u32"),
        ("lp_project_data", "u32"),
        ("method_count", "u16"),
        ("method_count2", "u16"),
        ("lp_methods", "u32"),
        ("constants", "u16"),
        ("max_constants", "u16"),
        ("lp_ide_data2", "u32"),
        ("lp_ide_data3", "u32"),
        ("lp_constants", "u32"),
    ]


class OptionalObjectInfo(BinStruct):
    FIELDS = [
        ("object_gui_guids", "u32"),
        ("lp_object_guid", "u32"),
        ("null1", "u32"),
        ("lp_object_type_guids", "u32"),
        ("object_type_guid_count", "u32"),
        ("lp_controls2", "u32"),
        ("null2", "u32"),
        ("lp_object_guid2", "u32"),
        ("control_count", "u32"),
        ("lp_controls", "u32"),
        ("event_count", "u16"),
        ("pcode_count", "u16"),
        ("off_initialize_event", "u16"),
        ("off_terminate_event", "u16"),
        ("lp_events", "u32"),
        ("lp_basic_class_object", "u32"),
        ("null3", "u32"),
        ("lp_ide_data", "u32"),
    ]


class ControlInfo(BinStruct):
    FIELDS = [
        ("control_type", "u16"),  # 0x40 intrinsic sink, 0x2E COM (IDispatch) sink
        ("event_count", "u16"),
        ("flag_index_ref", "u16"),
        ("off_events", "u16"),
        ("lp_guid", "u32"),
        ("index", "u16"),
        ("unknown1", "u16"),
        ("unnamed_events", "u16"),
        ("flags", "u16"),
        ("null1", "u32"),
        ("lp_event_table", "u32"),
        ("lp_ide_data", "u32"),
        ("lp_name", "u32"),
        ("index_copy", "u32"),
    ]


class GuiTableEntry(BinStruct):
    FIELDS = [
        ("struct_size", "u32"),
        ("uuid_object_gui", "guid"),
        ("unknown1", "u32"),
        ("unknown2", "u32"),
        ("unknown3", "u32"),
        ("unknown4", "u32"),
        ("object_id", "u32"),
        ("unknown5", "u32"),
        ("ole_misc", "u32"),
        ("uuid_object", "guid"),
        ("unknown6", "u32"),
        ("unknown7", "u32"),
        ("lp_form_data", "u32"),
        ("unknown8", "u32"),
    ]


class ExternalTableEntry(BinStruct):
    FIELDS = [("type", "u32"), ("lp_data", "u32")]


class ExternalDeclare(BinStruct):
    """Data for a ``Declare Function ... Lib`` import (external table type 7)."""

    FIELDS = [("lp_library", "u32"), ("lp_function", "u32")]


# ---- object type flags ----------------------------------------------------
OBJ_HAS_OPTIONAL_INFO = 0x02
OBJ_HAS_DESIGNER = 0x80  # form

EXTERNAL_TYPE_DECLARE = 7
EXTERNAL_TYPE_COM = 6

# Observed values of PublicObjectDescriptor.object_type
KNOWN_OBJECT_TYPES = {
    **dict.fromkeys((0x18083, 0x180A3, 0x180C3), "Form"),
    **dict.fromkeys((0x18001, 0x18021, 0x18041, 0x18061), "Module"),
    **dict.fromkeys((0x18023, 0x18803, 0x118003, 0x118803, 0x138003), "Class"),
    **dict.fromkeys((0x1DA003, 0x1DA023, 0x1DA803), "UserControl"),
    0x158003: "PropertyPage",
    0x158803: "UserDocument",
}


def classify_object(object_type: int) -> str:
    if object_type in KNOWN_OBJECT_TYPES:
        return KNOWN_OBJECT_TYPES[object_type]
    if not object_type & OBJ_HAS_OPTIONAL_INFO:
        return "Module"
    if object_type & 0x080000:
        return "UserControl"
    if object_type & OBJ_HAS_DESIGNER:
        return "Form"
    return "Class"


class GuiObjectInfo(BinStruct):
    """Header in front of a form's control stream (at GuiTableEntry.lp_form_data).

    Note the single byte at 0x04: every later field sits at an odd offset.
    """

    FIELDS = [
        ("unknown1", "u32"),
        ("unknown2", "u8"),
        ("guid_object_gui", "guid"),
        ("uuid_unknown", "guid"),
        ("guid_events_iid", "guid"),
        ("unknown3", "bytes:36"),
        ("properties_length", "u32"),
    ]
