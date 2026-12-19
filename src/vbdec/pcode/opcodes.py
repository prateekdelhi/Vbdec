"""The P-Code instruction set: encoding and stack effects of each opcode.

The table (``data/pcode_opcodes.csv``) comes from the ``visualbasic`` Rust
crate (Apache License 2.0); it describes every handler in MSVBVM60.DLL.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

LEAD_BYTES = {0xFB: 1, 0xFC: 2, 0xFD: 3, 0xFE: 4, 0xFF: 5}  # first byte -> dispatch table


@dataclass(frozen=True)
class Opcode:
    table: int
    code: int
    size: int  # bytes after the lead byte, opcode included; -1 = u16 length + payload
    mnemonic: str
    operands: tuple[str, ...]  # "%a", "%2", "%l", ...
    pops: int
    pushes: int
    fpu_pops: int
    fpu_push: str  # "0", "1", "c"
    stack: str  # operand-dependent extra pops
    popped: str
    obj: str  # object register use: pr, me, tos, >pr:...
    movement: str
    category: str
    notes: str

    @property
    def valid(self) -> bool:
        return self.size != 0 and not self.mnemonic.startswith("InvalidExcode") and \
            not self.mnemonic.startswith("Lead")


def _int(text: str, default: int = 0) -> int:
    try:
        return int(text, 0)
    except ValueError:
        return default


@lru_cache(maxsize=1)
def table() -> dict[tuple[int, int], Opcode]:
    text = resources.files("vbdec").joinpath("data/pcode_opcodes.csv").read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    out = {}
    for r in csv.DictReader(io.StringIO("\n".join(rows))):
        op = Opcode(
            table=int(r["table"]), code=int(r["opcode"], 16), size=_int(r["size"]), mnemonic=r["mnemonic"],
            operands=tuple(r["operand_format"].split()), pops=_int(r["pops"]), pushes=_int(r["pushes"]),
            fpu_pops=_int(r["fpu_pops"]), fpu_push=r["fpu_push"] or "0", stack=r["stack"], popped=r["popped"],
            obj=r["object"], movement=r["movement"], category=r["category"], notes=r["notes"])
        out[(op.table, op.code)] = op
    return out
