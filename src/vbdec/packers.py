"""Packer, protector and compiler detection.

A packed program keeps its real code compressed or encrypted on disk and only
unpacks it in memory when it runs, so a decompiler sees the packer, not the VB
program. :func:`detect` looks at the file without running it:

* section names packers leave behind (``UPX0``, ``.aspack``, ``.MPRESS1``, ...),
* the first bytes at the entry point (each packer's stub starts the same way),
* entropy: compressed or encrypted data is close to 8 bits per byte,
* the import table: a packed file imports little more than ``LoadLibrary`` /
  ``GetProcAddress`` / ``VirtualProtect``,
* sections that are empty on disk but large in memory, an entry point outside
  the first section, data appended after the last section (an overlay).

It also says what produced the file when it is not packed: Visual Basic 5/6
(native or P-Code) by its runtime import and ``push VBHeader / call ThunRTMain``
entry, or another compiler.
"""
from __future__ import annotations

import math
import re
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass, field

from .pe import PEError, PEImage

# section name -> packer / protector
SECTION_NAMES = {
    "UPX0": "UPX", "UPX1": "UPX", "UPX2": "UPX", "UPX!": "UPX",
    ".aspack": "ASPack", ".adata": "ASPack", "ASPack": "ASPack",
    ".MPRESS1": "MPRESS", ".MPRESS2": "MPRESS",
    "PEC2": "PECompact", "PEC2TO": "PECompact", "PECompact2": "PECompact", "pec1": "PECompact",
    ".petite": "Petite", "petite": "Petite",
    ".nsp0": "NsPack", ".nsp1": "NsPack", ".nsp2": "NsPack", "nsp0": "NsPack", "nsp1": "NsPack",
    ".vmp0": "VMProtect", ".vmp1": "VMProtect", ".vmp2": "VMProtect",
    ".themida": "Themida", ".winlice": "WinLicense",
    ".enigma1": "Enigma Protector", ".enigma2": "Enigma Protector",
    ".packed": "RLPack", ".RLPack": "RLPack",
    ".spack": "Simple Pack", ".svkp": "SVKP", ".perplex": "Perplex PE-Protector",
    ".yP": "Y0da Protector", ".y0da": "Y0da Protector",
    "MEW": "MEW", ".MaskPE": "MaskPE", ".ccg": "CCG", ".charmve": "PIN tool",
    "kkrunchy": "kkrunchy", ".neolite": "NeoLite", ".neolit": "NeoLite",
    "PELOCKnt": "PELock", ".shrink1": "Shrinker", ".WWPACK": "WWPack32", ".WWP32": "WWPack32",
    "ProCrypt": "ProCrypt", ".sforce3": "StarForce", ".securom": "SecuROM", ".boom": "The Boomerang",
    ".ASPack": "ASPack", "BitArts": "Crunch", ".gentee": "Gentee installer", "Themida": "Themida",
}

# entry point signatures: (packer, hex with ?? wildcards)
EP_SIGNATURES = [
    ("UPX", "60 BE ?? ?? ?? ?? 8D BE ?? ?? ?? ?? 57"),
    ("UPX", "60 BE ?? ?? ?? ?? 8D BE ?? ?? ?? ?? C7 87"),
    ("ASPack", "60 E8 03 00 00 00 E9 EB"),
    ("ASPack", "60 E8 00 00 00 00 5D 81 ED ?? ?? ?? ?? B8"),
    ("PECompact", "B8 ?? ?? ?? ?? 50 64 FF 35 00 00 00 00 64 89 25 00 00 00 00 33 C0 89 08 50 45 43 6F 6D 70 61 63 74"),
    ("PECompact", "B8 ?? ?? ?? ?? 50 64 FF 35 00 00 00 00 64 89 25 00 00 00 00 33 C0 89 08"),
    ("MPRESS", "60 E8 00 00 00 00 58 05 ?? ?? 00 00 8B 30"),
    ("MPRESS", "60 E8 00 00 00 00 58 05"),
    ("FSG", "87 25 ?? ?? ?? ?? 61 94 55 A4 B6 80 FF 13"),
    ("FSG", "BB D0 01 40 00 BF 00 10 40 00 BE"),
    ("Petite", "B8 ?? ?? ?? ?? 66 9C 60 50"),
    ("NsPack", "9C 60 E8 00 00 00 00 5D B8 07 00 00 00"),
    ("MEW", "E9 ?? ?? ?? FF 0C ?? 00"),
    ("RLPack", "60 E8 00 00 00 00 8B 2C 24 83 C4 04"),
    ("Upack", "BE 88 01 ?? ?? AD 8B F8 95"),
    ("tElock", "E9 ?? ?? FF FF 00 00 00 ?? ?? ?? ?? ?? ?? ?? ?? 00 00 00 00 00 00 00 00"),
    ("PEtite", "B8 ?? ?? ?? ?? 6A 00 68 ?? ?? ?? ?? 64 FF 35 00 00 00 00 64 89 25"),
    ("ExeStealth", "EB 00 60 EB 00 E8 00 00 00 00 5D 81 ED"),
    ("Yoda's Crypter", "55 8B EC 53 56 57 60 E8 00 00 00 00 5D 81 ED"),
    ("PE-Armor", "60 E8 00 00 00 00 5D 81 ED ?? ?? ?? ?? 8D B5"),
]

LOADER_IMPORTS = {"loadlibrarya", "loadlibraryw", "getprocaddress", "virtualprotect", "virtualalloc",
                  "exitprocess", "getmodulehandlea", "loadlibraryexa"}
VB_RUNTIMES = {"msvbvm60.dll": "Visual Basic 6", "msvbvm50.dll": "Visual Basic 5", "vb40032.dll": "Visual Basic 4"}

UNPACK_ADVICE = {
    "UPX": "UPX can unpack it: `upx -d program.exe -o unpacked.exe` (vbdec offers to do this when you open "
           "the file and UPX is installed). Then open the unpacked copy.",
    "ASPack": "Unpack it with an ASPack unpacker, or dump the running process after it has unpacked "
              "itself, then open the dump.",
    "MPRESS": "Unpack it with an MPRESS unpacker or a process dump, then open the result.",
    "PECompact": "Unpack it with a PECompact unpacker or a process dump, then open the result.",
}


@dataclass
class Finding:
    what: str
    weight: int  # how much it says the file is packed: 0 = information only


@dataclass
class PackerReport:
    packers: list[str] = field(default_factory=list)  # named packers / protectors
    compiler: str = ""  # "Visual Basic 6 (native code)", ...
    findings: list[Finding] = field(default_factory=list)
    entropy: dict[str, float] = field(default_factory=dict)  # section -> bits per byte
    overlay: int = 0  # bytes after the last section

    @property
    def score(self) -> int:
        return sum(f.weight for f in self.findings)

    @property
    def packed(self) -> bool:
        return bool(self.packers) or self.score >= 3

    @property
    def verdict(self) -> str:
        if self.packers:
            return "packed with " + " + ".join(self.packers)
        if self.packed:
            return "probably packed or encrypted (unknown packer)"
        return "not packed"

    @property
    def advice(self) -> str:
        for p in self.packers:
            if p in UNPACK_ADVICE:
                return UNPACK_ADVICE[p]
        if self.packed:
            return ("vbdec only reads what is stored in the file. Unpack it first (with the packer's own "
                    "unpacker, or by dumping the running process), then open the unpacked copy.")
        return ""

    def text(self) -> str:
        lines = [f"Verdict:  {self.verdict}"]
        if self.compiler:
            lines.append(f"Compiler: {self.compiler}")
        if self.entropy:
            lines.append("Entropy:  " + ", ".join(f"{k} {v:.2f}" for k, v in self.entropy.items())
                         + "  (8.00 = random; compressed or encrypted data is above ~7.2)")
        for f in self.findings:
            lines.append(f"  {'!' if f.weight else '-'} {f.what}")
        if self.advice:
            lines.append(f"What to do: {self.advice}")
        return "\n".join(lines)


def entropy(data: bytes) -> float:
    if not data:
        return 0.0
    n = len(data)
    counts: Counter = Counter()
    for i in range(0, n, 1 << 20):  # in pieces, so a GUI thread is not held up on large sections
        counts.update(data[i:i + (1 << 20)])
    return max(0.0, -sum(c / n * math.log2(c / n) for c in counts.values()))


def _pattern(sig: str) -> re.Pattern:
    parts = [b"." if t == "??" else re.escape(bytes([int(t, 16)])) for t in sig.split()]
    return re.compile(b"".join(parts), re.DOTALL)


_EP_RX = [(name, _pattern(sig)) for name, sig in EP_SIGNATURES]


def detect(img: PEImage, project=None) -> PackerReport:
    """What protects and what made ``img``; ``project`` (a parsed VB project) adds the code type."""
    r = PackerReport()
    pe = img.pe
    secs = img.sections

    def add(what: str, weight: int = 0) -> None:
        r.findings.append(Finding(what, weight))

    # ---- section names
    for s in secs:
        name = SECTION_NAMES.get(s.name) or SECTION_NAMES.get(s.name.rstrip("\0"))
        if name and name not in r.packers:
            r.packers.append(name)
            add(f"section {s.name!r} is made by {name}", 3)
    # ---- entry point
    ep = img.entry_point
    ep_sec = img.section_for(ep)
    try:
        code = img.read(ep, 64)
    except PEError:
        code = b""
        add("the entry point is outside the file's data", 2)
    for name, rx in _EP_RX:
        if code and rx.match(code):
            if name not in r.packers:
                r.packers.append(name)
            add(f"the entry point starts like {name}'s unpacking stub", 3)
            break
    if ep_sec is not None and secs and ep_sec is not secs[0]:
        add(f"the entry point is in section {ep_sec.name!r}, not the first one", 1)
    if ep_sec is not None and ep_sec.characteristics & 0x80000000:  # writable code
        add(f"the entry point's section {ep_sec.name!r} is writable", 1)
    # ---- sections: entropy, empty on disk
    for s in secs:
        try:
            data = img.data[s.raw_offset:s.raw_offset + s.raw_size] if s.raw_size else b""
        except (ValueError, IndexError):
            data = b""
        e = entropy(data)
        r.entropy[s.name or "?"] = round(max(e, 0.0), 2)
        if len(data) >= 1024 and e > 7.2 and s.name != ".rsrc":
            add(f"section {s.name!r} has entropy {e:.2f}: compressed or encrypted", 2)
        if s.raw_size == 0 and s.virtual_size >= 0x4000:
            add(f"section {s.name!r} is empty in the file but {s.virtual_size:,} bytes in memory "
                "(filled when the program runs)", 1)
    # ---- imports
    dlls: dict[str, list[str]] = {}
    for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
        dll = (entry.dll or b"").decode("latin-1").lower()
        dlls[dll] = [(i.name or b"").decode("latin-1").lower() for i in entry.imports]
    total = sum(len(v) for v in dlls.values())
    if not dlls:
        add("no import table", 2)
    elif total <= 12 and any(n in LOADER_IMPORTS for v in dlls.values() for n in v):
        add(f"only {total} imports, mostly the ones an unpacker needs (LoadLibrary, GetProcAddress, ...)", 2)
    runtime = next((d for d in dlls if d in VB_RUNTIMES), None)
    # ---- what made it
    if runtime:
        kind = ""
        try:
            if code[:1] == b"\x68" and code[5:6] == b"\xE8":  # push VBHeader / call ThunRTMain
                hdr = int.from_bytes(code[1:5], "little")
                if img.read(hdr, 4) == b"VB5!":
                    kind = "found"
        except PEError:
            pass
        r.compiler = VB_RUNTIMES[runtime] + ("" if kind else " runtime is imported, but the VB start-up "
                                             "code is not at the entry point")
        if runtime and len(dlls[runtime]) <= 1 and not kind:
            add(f"{runtime} is imported with {len(dlls[runtime])} function(s); a VB program imports dozens", 1)
        if project is not None and kind:
            r.compiler += f" ({project.code_type})"
    elif any(d.startswith("mscoree") for d in dlls):
        r.compiler = ".NET (not Visual Basic 6)"
    elif any(re.match(r"msvcr\d+|vcruntime|ucrtbase|api-ms-win-crt", d) for d in dlls):
        r.compiler = "Microsoft C/C++ (not Visual Basic 6)"
    elif any(d.startswith("rtl") or d == "borlndmm.dll" for d in dlls):
        r.compiler = "Delphi / C++ Builder (not Visual Basic 6)"
    # ---- overlay
    end = max((s.raw_offset + s.raw_size for s in secs if s.raw_size), default=0)
    sec_dir = pe.OPTIONAL_HEADER.DATA_DIRECTORY[4] if len(pe.OPTIONAL_HEADER.DATA_DIRECTORY) > 4 else None
    if sec_dir is not None and sec_dir.VirtualAddress and sec_dir.VirtualAddress >= end:
        end_cert = sec_dir.VirtualAddress  # the signature (a file offset) is not an overlay
    else:
        end_cert = len(img.data)
    if end and end_cert > end:
        r.overlay = end_cert - end
        tail = img.data[end:end + 16]
        hint = " (a ZIP archive: self-extractor or installer?)" if tail.startswith(b"PK\x03\x04") else ""
        add(f"{r.overlay:,} bytes are appended after the last section{hint}", 0)
    return r


def detect_file(path: str) -> PackerReport:
    return detect(PEImage.from_file(path))


# ---- unpacking a copy ----------------------------------------------------------------------
def upx_path() -> str | None:
    return shutil.which("upx")


def unpack_upx(path: str, out_path: str) -> str:
    """Unpack a UPX-packed program into ``out_path`` with the installed ``upx`` (the program
    itself is not run). The original file is never changed."""
    import os

    exe = upx_path()
    if exe is None:
        raise RuntimeError("UPX is not installed (https://upx.github.io)")
    if os.path.abspath(out_path) == os.path.abspath(path):
        raise RuntimeError("the unpacked copy needs another file name")
    if os.path.exists(out_path):
        raise RuntimeError(f"{out_path} already exists")
    res = subprocess.run([exe, "-d", "-q", "-o", out_path, "--", path], capture_output=True, text=True,
                         timeout=120, check=False)
    if res.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError((res.stderr or res.stdout).strip() or f"upx failed ({res.returncode})")
    return out_path


def unpacked_name(path: str) -> str:
    import os

    base, ext = os.path.splitext(path)
    name, k = f"{base}.unpacked{ext or '.exe'}", 2
    while os.path.exists(name):
        name = f"{base}.unpacked{k}{ext or '.exe'}"
        k += 1
    return name
