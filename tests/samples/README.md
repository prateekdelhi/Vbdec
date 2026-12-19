# Real VB6 test programs

Small programs by Jigsy1 (UUID2, Hex Scroll, PassGen), released into the
public domain (Unlicense, see the license text inside `frmAbout`). The native
code builds and the original `.frm`/`.frx` sources come from the test corpus of
[DeForm6](https://github.com/Stiven-Gjekaj/DeForm6).

`<Program>.<Form>.frm` / `.frx` are the original sources that `test_real.py`
compares the recovered forms against.

The EXEs are only parsed by the tests, never run.

## P-Code samples (`pcode/`)

`controls`, `flow`, `calls` and `hello` are P-Code test programs with their
original `.bas`/`.cls`/`.frm` sources, taken from the test fixtures of
[visualbasic-rs](https://github.com/BinFlip/visualbasic-rs), Copyright
ATRAPS LLC, Apache License 2.0 (`pcode/LICENSE`, `pcode/NOTICE`). They are
parsed only, never run.
