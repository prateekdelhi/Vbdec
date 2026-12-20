"""Convert a whole VB project (decompiled or from source) into a C# WinForms project."""
from __future__ import annotations

import re

from ..vb6.project import VBObject, VBProject
from .csharp import ModuleConverter, ModuleSymbols, ProjectSymbols, form_controls
from .winforms import designer_source

CSPROJ = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>WinExe</OutputType>
    <TargetFramework>net8.0-windows</TargetFramework>
    <UseWindowsForms>true</UseWindowsForms>
    <Nullable>disable</Nullable>
    <ImplicitUsings>disable</ImplicitUsings>
    <RootNamespace>{ns}</RootNamespace>
    <AssemblyName>{name}</AssemblyName>
    <Version>{version}</Version>
  </PropertyGroup>
</Project>
"""


def namespace_for(name: str) -> str:
    ns = re.sub(r"\W", "_", name or "VbProject")
    return ns if not ns[0].isdigit() else "_" + ns


def _kind(obj: VBObject) -> str:
    if obj.form is not None:
        return "Form"
    return "Module" if obj.kind == "Module" else "Class"


class ProjectConverter:
    """Holds the converters of every object so names resolve across forms and modules."""

    def __init__(self, project: VBProject, sources):
        """``sources``: VB text per object name, or a function that gives it on demand
        (large programs: each object is decompiled and translated when first shown)."""
        self.project = project
        self.namespace = namespace_for(project.name)
        self.symbols = ProjectSymbols()
        for obj in project.objects:
            ms = ModuleSymbols(obj.name, _kind(obj))
            ms.controls, ms.control_arrays = form_controls(obj.form)
            self.symbols.modules[obj.name.lower()] = ms
        self.objects = {obj.name.lower(): obj for obj in project.objects}
        self.converters: dict[str, ModuleConverter] = {}
        self._source_of = sources if callable(sources) else None
        if self._source_of is None:
            for obj in project.objects:
                self._convert(obj, sources.get(obj.name, ""))

    def _convert(self, obj: VBObject, text: str) -> ModuleConverter:
        conv = self.converters[obj.name.lower()] = ModuleConverter(
            obj.name, _kind(obj), text, self.symbols, self.namespace)
        return conv

    def module(self, name: str) -> ModuleConverter:
        conv = self.converters.get(name.lower())
        if conv is None:
            obj = self.objects[name.lower()]
            if self._source_of is None:
                raise KeyError(name)
            conv = self._convert(obj, self._source_of(obj.name))
        return conv

    def code(self, name: str) -> str:
        return self.module(name).class_source()

    def designer(self, name: str) -> str | None:
        obj = self.objects[name.lower()]
        if obj.form is None:
            return None
        conv = self.module(name)
        conv.class_source()  # decides which event parameters are 'ref'
        return designer_source(obj.name, obj.form, conv, self.namespace)

    @property
    def entry_class(self) -> str:
        """The C# class holding Main: Program, unless the VB project has a module of that name."""
        names = {o.name.lower() for o in self.project.objects}
        return "Program" if "program" not in names else "Startup"

    def program(self) -> str:
        startup = None
        if any(p.name.lower() == "main" for c in self.converters.values() if c.kind == "Module" for p in c.procs):
            mod = next(c for c in self.converters.values()
                       if c.kind == "Module" and any(p.name.lower() == "main" for p in c.procs))
            main = next(p for p in mod.procs if p.name.lower() == "main")
            run = f"{mod.name}.{main.cs_name}();"
        else:
            forms = [o for o in self.project.objects if o.form is not None]
            startup = forms[0].name if forms else None
            run = f"Application.Run({startup}.Default);" if startup else "// no startup form"
        return "\n".join([
            "using System;",
            "using System.Windows.Forms;",
            "",
            f"namespace {self.namespace}",
            "{",
            f"    public static class {self.entry_class}",
            "    {",
            "        [STAThread]",
            "        public static void Main()",
            "        {",
            "            Application.EnableVisualStyles();",
            "            Application.SetCompatibleTextRenderingDefault(false);",
            f"            {run}",
            "        }",
            "    }",
            "}",
            "",
        ])

    def files(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for obj in self.project.objects:
            safe = re.sub(r"[^\w.-]", "_", obj.name)
            out[f"{safe}.cs"] = self.code(obj.name)
            d = self.designer(obj.name)
            if d is not None:
                out[f"{safe}.Designer.cs"] = d
        out[f"{self.entry_class}.cs"] = self.program()
        name = namespace_for(self.project.exe_name or self.project.name)
        out[f"{name}.csproj"] = CSPROJ.format(ns=self.namespace, name=name, version="1.0.0")
        return out


def decompiled_sources(project: VBProject, procs, builder=None) -> dict[str, str]:
    """VB text per object from the decompiler's reconstructed procedures."""
    from ..vb6.source import SourceBuilder, object_sources

    return object_sources(builder or SourceBuilder(project, procs))


def export_csharp(project: VBProject, procs, out_dir: str, sources: dict[str, str] | None = None) -> list[str]:
    import os

    os.makedirs(out_dir, exist_ok=True)
    conv = ProjectConverter(project, sources or decompiled_sources(project, procs))
    written = []
    for name, text in conv.files().items():
        path = os.path.join(out_dir, name)
        with open(path, "w", encoding="utf-8", newline="\r\n") as fh:
            fh.write(text)
        written.append(path)
    return written


def convert_source_text(text: str, path: str = "") -> tuple[str, str]:
    """C# for a VB6 source file; returns (code, module name)."""
    m = re.search(r'(?im)^Attribute VB_Name = "([^"]+)"', text)
    name = m.group(1) if m else re.sub(r"\W", "_", path.rsplit("/", 1)[-1].rsplit(".", 1)[0] or "Module1")
    ext = path.lower().rsplit(".", 1)[-1]
    kind = {"frm": "Form", "bas": "Module"}.get(ext, "Class")
    symbols = ProjectSymbols()
    ms = ModuleSymbols(name, kind)
    for ctype, cname in re.findall(r"(?im)^\s*Begin\s+VB\.(\w+)\s+(\w+)", text):
        if ctype not in ("Form", "MDIForm"):
            ms.controls[cname.lower()] = ctype
    symbols.modules[name.lower()] = ms
    return ModuleConverter(name, kind, text, symbols, namespace_for(name)).class_source(), name


def convert_source_file(path: str) -> str:
    with open(path, encoding="latin-1") as fh:
        return convert_source_text(fh.read(), path)[0]
