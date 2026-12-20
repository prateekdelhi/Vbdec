# vbdec

An original decompiler for Visual Basic 5/6 executables (EXE, DLL, OCX), written in Python with a PySide6 UI.

## Status

**Phase 1 (done):** PE loading, VB header detection, project info, object table,
forms / modules / classes, method names and addresses, form controls and their
event handler addresses (native and P-Code stubs decoded), `Declare` imports.
CLI and desktop viewer.

**Phase 2 (done for the controls tested so far):** compiled form recovery.

* Full control tree (nesting, control arrays, menus, OCX controls), properties,
  `.frm` / `.frx` / `.bas` / `.cls` / `.vbp` export, form layout preview.
* Checked against real programs (`tests/samples`): for 4 forms with 183
  controls and properties, the recovered `.frm` matches the original source
  line for line (apart from `ScaleWidth`/`ScaleHeight`, which VB recomputes),
  and the `.frx` files are byte-identical. Every event handler gets its real
  name (`cmdGenerate_Click`, `Form_Load`, ...).
* Property opcodes are measured, not guessed. An opcode outside the table stops
  decoding for that control only, and its bytes are kept and reported.

**Code view:** procedures per object, native x86 disassembly (Capstone) with
runtime/API names and string literals, P-Code disassembly.

**Native code decompiled to VB:** the **Source** tab shows each native
procedure as Visual Basic: `If`/`ElseIf`/`Else`, `Select Case`, `For`/`Next`
(also counters the compiler kept in a register), `Do`/`Loop`, `Exit Do`/`For`,
`On Error GoTo`/`Resume Next` with the handler labels, string concatenation,
`IIf`, `Mid`/`Len`/`Val`/`Rnd` and the other runtime functions,
late-bound calls (`CreateObject("WScript.Shell").RegRead(...)`), `Set` for
objects, the `Err` object, `vbKey*`/`MsgBox` constants, `vbCrLf`, and the real
names of `Public` variables (`frmPassGen.useExclamation`). Parameters,
function results and locals get stable names (`p1`, `var_28`); private
procedures that the compiler left unnamed are `Proc_0_10`. On the three sample
programs most procedures come out as their original source apart from
variable names, and the C# translation of the decompiled code compiles.
`vbdec decompile Program.exe` prints the same; `vbdec export` writes it into
the `.frm`/`.bas`/`.cls` files.

**P-Code disassembled and decompiled:** programs compiled to P-Code get the
same Source / Assembly / C# tabs. The disassembler covers every opcode table
(about 1,500 opcodes) and decodes all 431 procedures of the P-Code test
programs. The decompiler runs VB's stack machine and rebuilds `For`/`Next`,
`For Each`, `Do`/`Loop`, `If`/`ElseIf`, `GoSub`, `On Error`/`Resume`,
`Exit For`/`Do`/`Sub`, file I/O (`Open`, `Print #`, `Input #`, `Get`/`Put`,
`Line Input`), `ReDim`/`Erase`, `New` (including `Collection`), class
properties and methods (also through an `Implements` interface), control
properties, `Declare` calls, ParamArray arguments and `Sub Main`. Functions,
Subs and Property Get/Let are told apart, with the right parameters. Not done
yet: `Select Case` (shown as `If`/`GoTo`), UserControl members, control-array
calls.

**Named object calls (native code):** the Assembly tab names what each
`call [eax+N]` does: `chkAutomatic.Value`, `tmrAutomatic.Enabled = True`,
`Clipboard.SetText`, `App.Major`, `Me.Caption = …`, `frmSpecial.Visible = True`,
calls to the program's own procedures (`Me.isRegKey`) and to the public
variables of other forms. vbdec follows `Me`, control accessors, form default
instances and VB's global object through each procedure and also uses the
interface IID that the compiler passes to `__vbaHresultCheckObj`. The built-in
member table covers what the sample programs use; to name every member of
every control, load the `VB6.OLB` from your own Visual Basic 6 installation
(**File > Load VB6 type library**, or `vbdec disasm --typelib VB6.OLB`).
vbdec does not ship that file.

**Cross-references and search:** the **Search** menu and the **References**
tab. Press **X** on a procedure, control, string, API call or member (in the
tree, the Assembly tab or the Source tab) to list every place that uses it;
double-click a row to jump there. **Ctrl+Shift+X** lists what the current
procedure calls and uses and who calls it. **Ctrl+Shift+F** searches names,
string literals, the assembly / P-Code and the decompiled source (plain text
or a regular expression), or the file's bytes: a hex pattern with `??`
wildcards, or text stored as ANSI or UTF-16. **Search > All procedures,
strings, APIs and members** lists everything the program refers to with its
reference count. The first of these builds the cross-reference index in the
background (status bar: progress, time, **Cancel**); on a program with 20,000
procedures that takes about two minutes, and the window stays usable. Names
are found at once without it. On programs over 3,000 procedures, searching
the decompiled source is off by default because it decompiles every
procedure first. **Export** and **Export C#** also run in the background.

**Project files (`.vbdproj`):** your work on a program, kept in a file
next to it. **Edit > Rename** (**N**) renames a procedure (`Proc_0_93` ->
`RestartTimer`) or a variable under the cursor: locals such as `var_8C` and
`p1` in their procedure, fields (`m_34`) and public variables in their object,
module variables (`g_41F40C`) everywhere. **;** adds a comment to an
Assembly line, **Ctrl+;** to a procedure. Renames show up in the tree, the
Source, Assembly and C# tabs and in exports; string literals are never
touched. **File > Save project** (**Ctrl+S**) writes the renames, comments,
the patches made so far and the type library path to a JSON file that names
the program by relative path and SHA-256; opening the `.vbdproj` (or a
program with a matching `.vbdproj` beside it) restores everything. The CLI
reads it too: `vbdec decompile my.vbdproj`, `vbdec export Program.exe -o out
--project my.vbdproj`.

**Resources:** the **Resources** tab lists the program's icons, cursors,
bitmaps, string tables, version information, manifests and custom data, and
the data forms keep in their `.frx` part (pictures, list items, long text).
Images are shown (icons at their best size and colour depth), text as text
and anything else as hex. **Save selected** writes a ready-to-use file
(`.ico` with every image of the group, `.cur`, `.bmp`, `.png`, ...);
**File > Export resources** saves them all. CLI: `vbdec resources
Program.exe` lists them, `-o folder` saves them.

**Packer detection:** a packed program keeps its real code compressed until
it runs, so no decompiler can read it from the file. vbdec checks every file
(without running it) for packer section names and entry-point stubs (UPX,
ASPack, MPRESS, PECompact, FSG, Petite, NsPack, VMProtect, Themida, ...),
high-entropy sections, unpacker-only imports, empty-on-disk sections and
appended data, and says what compiled it (VB5/VB6 native or P-Code, .NET,
C/C++, Delphi). The verdict is in the **Summary** tab and in `vbdec info`;
`vbdec detect Program.exe` works on any PE file. When a file has no VB header
vbdec explains why, and for UPX it offers to unpack a copy
(`Program.unpacked.exe`, using your installed `upx`) and open that.

**Compare two builds:** **File > Compare with another build** (or
`vbdec diff old.exe new.exe`) lines up two versions of a program, or a
program and its patched copy, and lists procedures changed / added / removed
(judged on the decompiled source, ignoring addresses that move between
builds, and shown as a coloured unified diff), form controls and properties,
string literals, `Declare`s, resources and version information. For two files
with the same layout it also lists every differing byte range and the
procedure it is in; double-click one to jump to it. `vbdec diff` exits with 0
when the programs are the same and 1 when they differ.

**UserControls, OCX and ActiveX projects:** UserControls, property pages and
user documents are recognised in EXEs, OCXs and DLLs and get their own tree
groups. In P-Code the decompiler names the designer's own members
(`UserControl.Refresh`, `ScaleWidth`, `PropertyChanged "Value"`,
`Changed = True`, `SelectedControls(0)`, `Line (x1, y1)-(x2, y2), color, BF`),
control-array members (`Knob2(Index).Zero`, `Knob2.Count`), and `Class_`/
`UserControl_` events. Public events come from the component's type library:
`Public Event Turned(ByVal Position, ByVal Delta)`, `RaiseEvent Turned(...)`,
and a hosted control's handlers get their real names and parameters
(`Knob1_Turned(Position, Delta)`). Export writes `.ctl`/`.ctx`, `.pag`/`.pgx`
and `.dob`/`.dox`, classes with their instancing attributes (`VB_Exposed`,
`VB_Creatable`, `VB_GlobalNameSpace`), and a `.vbp` with the right project
type (Exe, OleExe, OleDll or Control). Form properties also cover `Tag` and
user-defined scales (`ScaleLeft`/`ScaleTop`/`ScaleWidth`/`ScaleHeight`).

**C# conversion:** the **C#** tab shows the Visual Basic code and its C#
translation side by side, scrolled together. Forms become WinForms classes
(`Form.Designer.cs` with every control, menu, position and event wired up),
VB statements become C# (`Mid` -> `Strings.Mid`, `Caption` -> `Text`,
`On Error GoTo` -> `try`/`catch`, `Variant` -> `dynamic`). It works on the
decompiler's output and on real `.frm`/`.bas`/`.cls` files
(**File > Convert VB source file to C#**). The three sample programs, converted
with their original code, compile with the .NET 8 C# compiler.

**Edit and save as a new EXE:** change control properties (double-click a
value in **Details**: captions, text, position, size, colours, enabled,
visible, timer interval, ...), string literals (**Strings** tab) and code
(**Patch** menu on the Assembly tab: patch bytes, NOP, invert or force a
jump). **Patch > Save as new EXE** writes `Program_patched.exe`; the original
file is never overwritten. Text that grows moves to a new `.vbdec` section and
every pointer to it is updated. Only patch programs you own or are allowed to
modify.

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

**Windows, no Python needed:** download `vbdec-windows-x64.zip` from the
[Releases](https://github.com/prateekdelhi/Vbdec/releases) page (or the latest
**Windows build** run under Actions), unzip it and run `vbdec.exe` (the
desktop app; drop a VB5/VB6 `.exe`, `.dll` or `.ocx` on it, or use
**File > Open**). `vbdec-cli.exe` is the command line (`vbdec-cli info
Program.exe`, `vbdec-cli decompile Program.exe`, ...). Every push is built and
tested on Windows by `.github/workflows/windows.yml`, including the live
debugger engine on a real 32-bit process; a `v*` tag publishes a release.

From source (any OS; the live debugger needs Windows):

```bash
pip install -e '.[gui,dev]'
```

Build the Windows programs yourself:

```bat
pip install .[gui] pyinstaller
pyinstaller --onefile --windowed --name vbdec --icon packaging/vbdec.ico --collect-data vbdec packaging/vbdec_gui.py
pyinstaller --onefile --console --name vbdec-cli --icon packaging/vbdec.ico --collect-data vbdec --exclude-module PySide6 packaging/vbdec_cli.py
```

## Use

```bash
vbdec info Program.exe          # text summary
vbdec info --json Program.exe   # machine-readable
vbdec export Program.exe -o out # write .vbp/.frm/.frx/.bas/.cls
vbdec export --csharp Program.exe -o out  # C# WinForms project (.csproj)
vbdec convert Form1.frm         # translate VB6 source to C#
vbdec decompile Program.exe     # reconstructed VB source (native or P-Code)
vbdec decompile Program.exe cmdOK  # only procedures whose name contains cmdOK
vbdec disasm Program.exe cmdOK  # annotated x86 or P-Code of matching procedures
vbdec decompile Program.vbdproj  # with the renames and comments of a project file
vbdec resources Program.exe -o res  # icons (.ico), bitmaps, version, .frx data
vbdec diff old.exe new.exe      # what changed between two builds (--brief: no source diffs)
vbdec detect Program.exe        # packed? protected? which compiler?
vbdec xrefs Program.exe isRegKey  # every place that refers to isRegKey
vbdec xrefs Program.exe           # everything referred to, with counts
vbdec xrefs Program.exe --from cmdCopy_Click  # what a procedure uses, who calls it
vbdec search Program.exe clipboard          # names, strings, assembly, source
vbdec search Program.exe --hex "FF 15 ?? ?? 40 00"  # byte pattern
vbdec gui Program.exe           # desktop viewer (or: vbdec gui)
```

The desktop viewer opens programs in the background, so the window keeps
responding on large files. While it works, the status bar shows the current
step (reading, finding procedures, decompiling `n of N` with the procedure's
name, string literals, C#), the number of forms, objects and procedures, a
progress bar, the elapsed time and a Cancel button. Opening another file while
one is loading replaces it. Programs with more than 3,000 procedures open
without decompiling everything first: each procedure (and each object's C#)
is decompiled when you open it. A 92 MB program with 834 forms and 20,000
procedures opens in about half a minute.

## Live debugger (Windows)

Open a program, then use the **Debug** menu or toolbar:

| Key | Action |
|-----|--------|
| F5 | Start the program under the debugger / continue |
| Debug > Attach | Attach to a program that is already running (by process ID) |
| F9 | Toggle a breakpoint on the selected Assembly line, or on the selected procedure |
| F11 | Step one instruction |
| Ctrl+F10 | Run to the Assembly line under the cursor |
| Shift+F5 | Stop the program |

When the program stops, the panels show:

* **Locals**: the procedure's arguments (`Me`, `arg_C`, ...), local variables
  (`var_C8` = `[ebp-0xC8]`) and the globals it uses (`g_5B79444`), with values
  read as VB types. Types are inferred from the code (a slot freed with
  `__vbaFreeStr` is a String, with `__vbaFreeVar` a Variant, ...).
  Double-click a row to add it to the Watch list.
* **Watch**: any expression, re-read at every stop: `var_C8`,
  `g_5B79444`, `[ebp-0x24] as String`, `&H5B79444 as Long`, `eax`.
  Types: Byte, Boolean, Integer, Long, Single, Double, Currency, Date,
  String, Object, Variant, Pointer.
* **Call stack**, **Registers**, **Breakpoints** and **Debug output**
  (`OutputDebugString` text and exceptions).

The engine uses the Win32 debug API and works from 32-bit or 64-bit Python.
Native-code programs are supported; stepping through P-Code is not
supported yet. Only debug programs you own or may analyse.

## Layout

```
src/vbdec/
  pe.py              PE image wrapper (VA-based reads, imports)
  binstruct.py       declarative little-endian struct decoder
  vb6/structures.py  VB5/6 runtime structure layouts
  vb6/project.py     header discovery and project/object/control parsing
  vb6/forms.py       compiled form stream walker (control tree + properties)
  vb6/formprops.py   control type codes and property opcode table
  vb6/frm.py         .frm/.frx writer
  export.py          project export
  patch.py           edits to a compiled program, saved as a new EXE
  typelib.py         COM type library (MSFT) reader, e.g. for VB6.OLB
  vb6/objcalls.py    names object calls in native code (vtable tracking)
  native/            native code -> VB: runtime function table, expression
                     lifter, control-flow structuring, decompiler
  pcode/             P-Code: opcode table, disassembler, stack-machine
                     decompiler
  vb6/source.py      reconstructed source per procedure and per object
  vb6/members*.py    member tables: built in, or from a type library
  convert/           VB6 -> C#: parser, statement/expression translator,
                     WinForms designer writer, project (.csproj) export
  debugger/          live debugger: Win32 engine, VB value reader,
                     frame/locals analysis, watch expressions, session
  gui/debugpanel.py  debugger menu, toolbar and panels
  xrefs.py           cross-reference index, text and byte search
  resources.py       PE resources and .frx data, as ready-to-use files
  gui/resourcepanel.py  Resources tab
  diff.py            compare two builds: procedures, forms, strings, bytes
  gui/diffpanel.py   Compare tab
  packers.py         packer / protector / compiler detection, UPX unpacking
  workspace.py       project files: renames, comments, saved patches
  gui/projectpanel.py  Edit menu (rename, comment), Save project
  gui/xrefpanel.py   Search menu and References tab
  report.py          text + JSON output
  cli.py             command-line entry point
  gui/app.py         PySide6 main window
  gui/csharp_view.py side-by-side VB | C# tab
  gui/patchpanel.py  editing: Details/Strings editing, Patch menu, Patches tab
tests/
  vbbuilder.py       builds synthetic VB6-style PE files for tests
```

## Tests

```bash
pytest
```

The tests use synthetic binaries plus real VB6 programs in `tests/samples`
(native) and `tests/samples/pcode` (P-Code), each with its original source.

## Credits

The compiled-form layout follows the public format notes of
[DeForm6](https://github.com/Stiven-Gjekaj/DeForm6) (MIT), which consolidate
earlier community research (Semi VB Decompiler and others). No code was copied.

The MSVBVM60 export table (`src/vbdec/data/msvbvm60_exports.csv`: function
names, ordinals, calling conventions and parameters) comes from the
[`visualbasic`](https://github.com/BinFlip/visualbasic-rs) Rust crate,
version 0.2.1, Apache License 2.0 (copy in
`src/vbdec/data/LICENSE-visualbasic-rs.txt`). vbdec corrects some entries in
`native/runtime.py`. The P-Code opcode table (`src/vbdec/data/pcode_opcodes.csv`)
and the P-Code test programs in `tests/samples/pcode` (with their sources) come
from the same project, as do the event slot table
(`src/vbdec/data/vb6_events.csv`) and the runtime control property table
(`src/vbdec/data/vb6_control_properties.csv`, used for opcodes not measured on
real forms) and the control class GUID table (`src/vbdec/data/vb6_control_guids.csv`), Copyright ATRAPS LLC, Apache License 2.0; see
`src/vbdec/data/NOTICE-visualbasic-rs.txt` and `tests/samples/pcode/NOTICE`.
Control property slots are derived from that property table (`0x58 + 8 *
(index - 2)`, checked against every measured slot).

The ADO 2.x interface layouts (`src/vbdec/data/ado_members.csv`: Connection,
Recordset, Fields, Field, Command, Parameters …) are generated by
`tools/gen_ado_members.py` from `adoint_backcompat.h` of the mingw-w64 runtime
package (public domain), so database code reads as `rs.Fields("Amt").Value`
and `cn.Execute "…"`.

Only analyse binaries you own or are authorised to reverse engineer.

## License

MIT, see [LICENSE](LICENSE).
