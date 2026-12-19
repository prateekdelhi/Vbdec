"""Tiny declarative helper for little-endian binary structures."""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, ClassVar

_FORMATS = {
    "u8": "B",
    "u16": "H",
    "u32": "I",
    "i16": "h",
    "i32": "i",
}


class StructError(ValueError):
    """Raised when a structure cannot be decoded."""


@dataclass
class Field:
    name: str
    kind: str  # u8/u16/u32/i16/i32, "bytes:N", "str:N" (fixed, NUL-padded ANSI), "guid"


class BinStruct:
    """Base class: subclasses define FIELDS and get a parsed attribute per field.

    Example::

        class Foo(BinStruct):
            FIELDS = [("magic", "str:4"), ("count", "u16")]
    """

    FIELDS: ClassVar[list[tuple[str, str]]] = []
    _fmt: ClassVar[str | None] = None
    _kinds: ClassVar[list[tuple[str, str]]] = []

    def __init__(self, values: dict[str, Any], address: int = 0):
        self._values = values
        self.address = address
        for k, v in values.items():
            setattr(self, k, v)

    @classmethod
    def _compile(cls) -> str:
        if cls.__dict__.get("_fmt") is None:
            parts = ["<"]
            for _name, kind in cls.FIELDS:
                if kind in _FORMATS:
                    parts.append(_FORMATS[kind])
                elif kind == "guid":
                    parts.append("16s")
                elif kind.startswith(("bytes:", "str:")):
                    parts.append(f"{int(kind.split(':')[1])}s")
                else:
                    raise StructError(f"unknown field kind {kind!r}")
            cls._fmt = "".join(parts)
        return cls._fmt  # type: ignore[return-value]

    @classmethod
    def size(cls) -> int:
        return struct.calcsize(cls._compile())

    @classmethod
    def parse(cls, data: bytes, address: int = 0):
        fmt = cls._compile()
        need = struct.calcsize(fmt)
        if len(data) < need:
            raise StructError(f"{cls.__name__}: need {need} bytes, got {len(data)}")
        raw = struct.unpack_from(fmt, data, 0)
        values: dict[str, Any] = {}
        for (name, kind), val in zip(cls.FIELDS, raw):
            if kind.startswith("str:"):
                val = val.split(b"\0", 1)[0].decode("latin-1")
            elif kind == "guid":
                val = format_guid(val)
            values[name] = val
        return cls(values, address)

    def as_dict(self) -> dict[str, Any]:
        return dict(self._values)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        inner = ", ".join(
            f"{k}={v:#x}" if isinstance(v, int) else f"{k}={v!r}" for k, v in self._values.items()
        )
        return f"{type(self).__name__}({inner})"


def format_guid(raw: bytes) -> str:
    d1, d2, d3 = struct.unpack_from("<IHH", raw, 0)
    rest = raw[8:16]
    return "{%08X-%04X-%04X-%s-%s}" % (d1, d2, d3, rest[:2].hex().upper(), rest[2:].hex().upper())
