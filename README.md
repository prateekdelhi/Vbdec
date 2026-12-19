# vbdec

An original decompiler for Visual Basic 5/6 executables (EXE, DLL, OCX), written in Python with a PySide6 UI.

## Status

**Phase 1 (done):** PE loading, VB header detection, project info, object table,
forms / modules / classes, method names and addresses, form controls and their
event handler addresses, `Declare` imports. CLI and desktop viewer.

Roadmap:

| Phase | Scope |
|-------|-------|
| 1 | PE + VB header / project / object parsing |
| 2 | Form and control property recovery, `.frm` / `.frx` export |
| 3 | P-Code disassembler (all opcode tables) |
| 4 | P-Code to VB source decompiler |
| 5 | Native code analysis (x86 via Capstone) |
| 6 | Search, xrefs, renaming, `.vbp` project export, plugin API |

## Install

```bash
pip install -e '.[gui,dev]'
```

## Use

```bash
vbdec info Program.exe          # text summary
vbdec info --json Program.exe   # machine-readable
vbdec gui Program.exe           # desktop viewer (or: vbdec gui)
```

## Layout

```
src/vbdec/
  pe.py              PE image wrapper (VA-based reads, imports)
  binstruct.py       declarative little-endian struct decoder
  vb6/structures.py  VB5/6 runtime structure layouts
  vb6/project.py     header discovery and project/object/control parsing
  report.py          text + JSON output
  cli.py             command-line entry point
  gui/app.py         PySide6 main window
tests/
  vbbuilder.py       builds synthetic VB6-style PE files for tests
```

## Tests

```bash
pytest
```

The tests use synthetic binaries. Real VB6 sample programs (P-Code and native)
are needed to validate structure layouts against the real compiler output.

Only analyse binaries you own or are authorised to reverse engineer.

## License

MIT, see [LICENSE](LICENSE).
