"""The VB6 runtime (MSVBVM60.DLL) functions that native code calls.

Signatures come from ``data/msvbvm60_exports.csv``, taken from the
``visualbasic`` crate by BinFlip (https://github.com/BinFlip/visualbasic-rs,
Apache License 2.0, see ``data/LICENSE-visualbasic-rs.txt``). A few entries
are corrected below where the compiled code shows otherwise.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources


@dataclass(frozen=True)
class RuntimeFunc:
    name: str
    ordinal: int
    conv: str  # stdcall / cdecl / fastcall
    ret: str
    variadic: bool
    params: tuple[tuple[str, str], ...] = field(default_factory=tuple)  # (type, name)

    @property
    def stack_params(self) -> tuple[tuple[str, str], ...]:
        """Parameters passed on the stack (fastcall passes two in ecx/edx)."""
        return self.params[2:] if self.conv == "fastcall" else self.params


# Corrections, from the code the VB6 compiler emits.
_FIXES = {
    "rtcRandomNext": ("stdcall", "float", ["VariantPtr pvarSeed"]),
    "rtcGetTimer": ("stdcall", "float", []),
    "rtcHexVarFromVar": ("stdcall", "VariantPtr", ["VariantPtr presult", "VariantPtr pvar"]),
    "rtcLowerCaseVar": ("stdcall", "VariantPtr", ["VariantPtr presult", "VariantPtr psrc"]),
    "rtcUpperCaseVar": ("stdcall", "VariantPtr", ["VariantPtr presult", "VariantPtr psrc"]),
    "rtcImmediateIf": ("stdcall", "VariantPtr", ["VariantPtr presult", "VariantPtr condition",
                                                 "VariantPtr truePart", "VariantPtr falsePart"]),
    "rtcCreateObject2": ("stdcall", "VariantPtr", ["VariantPtr presult", "Bstr progId", "Bstr serverName"]),
    "rtcMidCharVar": ("stdcall", "VariantPtr", ["VariantPtr presult", "VariantPtr psrc", "int32 start",
                                                "VariantPtr pvarLength"]),
    "__vbaObjVar": ("stdcall", "IDispatchPtr", ["VariantPtr pvar"]),
    "__vbaVarVargNofree": ("fastcall", "VariantPtr", []),
    "__vbaVargVarMove": ("fastcall", "VariantPtr", []),
    "__vbaFPInt": ("cdecl", "float", []),
    "__vbaFpI4": ("cdecl", "int32", []),
    "__vbaFpI2": ("cdecl", "int16", []),
    "__vbaR8IntI2": ("cdecl", "int16", []),
    "__vbaR8IntI4": ("cdecl", "int32", []),
    # late-bound calls: the compiler pushes object, member name, argument count, then the arguments
    "__vbaLateMemCall": ("cdecl", "void", ["IUnknownPtr pObj", "VoidPtr pwszName", "uint32 argCount"]),
    "__vbaLateIdCall": ("cdecl", "void", ["IDispatchPtr pObj", "VoidPtr pwszName", "uint32 argCount"]),
    "__vbaLateMemCallLd": ("cdecl", "VariantPtr", ["VariantPtr pRetVar", "IUnknownPtr pObj", "VoidPtr pwszName",
                                                   "uint32 argCount"]),
    "__vbaLateIdCallLd": ("cdecl", "VariantPtr", ["VariantPtr pRetVar", "IDispatchPtr pObj", "VoidPtr pwszName",
                                                  "uint32 argCount"]),
    "__vbaVarLateMemCallLd": ("cdecl", "VariantPtr", ["VariantPtr pRetVar", "VariantPtr pObjVar",
                                                      "VoidPtr pwszName", "uint32 argCount"]),
    "__vbaVarLateMemCallLdRf": ("cdecl", "VariantPtr", ["VariantPtr pRetVar", "VariantPtr pObjVar",
                                                        "VoidPtr pwszName", "uint32 argCount"]),
    "__vbaLateMemSt": ("stdcall", "void", ["IUnknownPtr pObj", "VoidPtr pwszName", "Variant value"]),
    "__vbaVarLateMemSt": ("stdcall", "void", ["VariantPtr pObjVar", "VoidPtr pwszName", "Variant value"]),
}
_VARIADIC = {"__vbaLateMemCall", "__vbaLateIdCall", "__vbaLateMemCallLd", "__vbaLateIdCallLd",
             "__vbaVarLateMemCallLd", "__vbaVarLateMemCallLdRf"}


@lru_cache(maxsize=1)
def table() -> dict[str, RuntimeFunc]:
    text = resources.files("vbdec").joinpath("data/msvbvm60_exports.csv").read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    out: dict[str, RuntimeFunc] = {}
    for row in csv.reader(io.StringIO("\n".join(rows))):
        if len(row) < 6 or row[0] == "name":
            continue
        name, ordinal, conv, ret, variadic, params = row[:6]
        if name in _FIXES:
            conv, ret, plist = _FIXES[name]
        else:
            plist = [p for p in params.split(";") if p.strip()]
        parsed = tuple(tuple(p.strip().rsplit(" ", 1)) if " " in p.strip() else (p.strip(), "")
                       for p in plist)
        try:
            ordn = int(ordinal)
        except ValueError:
            ordn = 0
        out[name] = RuntimeFunc(name, ordn, conv, ret, variadic == "1" if name not in _FIXES else name in _VARIADIC,
                                parsed)
    for name, (conv, ret, plist) in _FIXES.items():
        if name not in out:
            out[name] = RuntimeFunc(name, 0, conv, ret, False, tuple(tuple(p.rsplit(" ", 1)) for p in plist))
    return out


@lru_cache(maxsize=1)
def by_ordinal() -> dict[int, str]:
    return {f.ordinal: f.name for f in table().values() if f.ordinal}


def lookup(name: str) -> RuntimeFunc | None:
    return table().get(name)


def import_name(dll: str, name: str | None, ordinal: int | None) -> str:
    """Display name of an import; MSVBVM60 ordinals become their rtc* names."""
    if name:
        return name
    if ordinal is not None and dll.lower().startswith("msvbvm"):
        return by_ordinal().get(ordinal, f"#{ordinal}")
    return f"#{ordinal}"
