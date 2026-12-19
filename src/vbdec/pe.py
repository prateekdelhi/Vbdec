"""PE image wrapper with virtual-address based reads (built on pefile)."""
from __future__ import annotations

from dataclasses import dataclass

import pefile


class PEError(Exception):
    pass


@dataclass
class Section:
    name: str
    va: int
    virtual_size: int
    raw_offset: int
    raw_size: int
    characteristics: int


class PEImage:
    """A loaded PE file. All addresses taken by read helpers are absolute VAs."""

    def __init__(self, data: bytes, path: str | None = None):
        self.path = path
        self.data = data
        try:
            self.pe = pefile.PE(data=data, fast_load=True)
            self.pe.parse_data_directories(
                directories=[
                    pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
                    pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"],
                ]
            )
        except pefile.PEFormatError as exc:
            raise PEError(f"not a valid PE file: {exc}") from exc
        if self.pe.FILE_HEADER.Machine != pefile.MACHINE_TYPE["IMAGE_FILE_MACHINE_I386"]:
            raise PEError("VB6 binaries are 32-bit x86; this file targets another machine")
        self.image_base: int = self.pe.OPTIONAL_HEADER.ImageBase
        self.entry_point: int = self.image_base + self.pe.OPTIONAL_HEADER.AddressOfEntryPoint
        self.sections = [
            Section(
                name=s.Name.rstrip(b"\0").decode("latin-1"),
                va=self.image_base + s.VirtualAddress,
                virtual_size=s.Misc_VirtualSize,
                raw_offset=s.PointerToRawData,
                raw_size=s.SizeOfRawData,
                characteristics=s.Characteristics,
            )
            for s in self.pe.sections
        ]

    @classmethod
    def from_file(cls, path: str) -> "PEImage":
        with open(path, "rb") as fh:
            return cls(fh.read(), path)

    # ---- address helpers -------------------------------------------------
    def is_valid_va(self, va: int) -> bool:
        if va < self.image_base:
            return False
        rva = va - self.image_base
        if rva < self.pe.OPTIONAL_HEADER.SizeOfHeaders:
            return True
        return any(s.va <= va < s.va + max(s.virtual_size, s.raw_size) for s in self.sections)

    def section_for(self, va: int) -> Section | None:
        for s in self.sections:
            if s.va <= va < s.va + max(s.virtual_size, s.raw_size):
                return s
        return None

    def va_to_offset(self, va: int) -> int:
        try:
            return self.pe.get_offset_from_rva(va - self.image_base)
        except pefile.PEFormatError as exc:
            raise PEError(f"address {va:#x} is not backed by file data") from exc

    def read(self, va: int, size: int) -> bytes:
        if not self.is_valid_va(va):
            raise PEError(f"invalid address {va:#x}")
        data = self.pe.get_data(va - self.image_base, size)
        if len(data) < size:
            data = data + b"\0" * (size - len(data))  # zero-filled virtual tail (.bss)
        return data

    def u32(self, va: int) -> int:
        return int.from_bytes(self.read(va, 4), "little")

    def u16(self, va: int) -> int:
        return int.from_bytes(self.read(va, 2), "little")

    def cstr(self, va: int, max_len: int = 1024) -> str:
        """Read a NUL-terminated ANSI string."""
        out = bytearray()
        chunk = 64
        while len(out) < max_len:
            block = self.read(va + len(out), chunk)
            idx = block.find(b"\0")
            if idx >= 0:
                out += block[:idx]
                break
            out += block
        return out[:max_len].decode("latin-1")

    def wstr(self, va: int, max_chars: int = 1024) -> str:
        raw = self.read(va, max_chars * 2)
        for i in range(0, len(raw) - 1, 2):
            if raw[i] == 0 and raw[i + 1] == 0:
                raw = raw[:i]
                break
        return raw.decode("utf-16-le", errors="replace")

    # ---- imports ---------------------------------------------------------
    def imports(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for entry in getattr(self.pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            dll = entry.dll.decode("latin-1")
            names = []
            for imp in entry.imports:
                if imp.name:
                    names.append(imp.name.decode("latin-1"))
                else:
                    names.append(f"#{imp.ordinal}")
            result[dll] = names
        return result

    def import_address(self, dll: str, name: str) -> int | None:
        """VA of the IAT slot for an imported function."""
        for entry in getattr(self.pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            if entry.dll.decode("latin-1").lower() != dll.lower():
                continue
            for imp in entry.imports:
                if imp.name and imp.name.decode("latin-1") == name:
                    return imp.address
        return None
