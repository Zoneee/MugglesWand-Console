"""Strip app-local MSVC redistributables and audit executable imports."""
import json
from pathlib import Path
import re
import subprocess
import os

from console.build_info import version_order

RUNTIME = re.compile(
    r"(?:api-ms-win-crt-[\w-]+|"
    r"(?:msvcp|msvcr|vcruntime|vccorlib|concrt|vcomp|vcamp|atl|mfc[m]?)[0-9][\w-]*|"
    r"(?:ucrtbase|msvcrt)[d]?)\.dll", re.IGNORECASE,
)
MANGLED = re.compile(r"(?P<stem>\w+)-[a-f0-9]{32}\.dll", re.IGNORECASE)
PE_SUFFIXES = {".exe", ".dll", ".pyd", ".ocx"}


def is_runtime(name):
    return RUNTIME.fullmatch(name) is not None


def inspect_pe(path):
    import pefile

    with pefile.PE(str(path), fast_load=True) as image:
        if image.FILE_HEADER.Machine != pefile.MACHINE_TYPE["IMAGE_FILE_MACHINE_AMD64"]:
            raise ValueError(f"Windows x64 bundle contains a non-AMD64 executable: {path.name}")
        directories = pefile.DIRECTORY_ENTRY
        image.parse_data_directories(directories=[
            directories["IMAGE_DIRECTORY_ENTRY_IMPORT"],
            directories["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"],
        ])
        for directory in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT"):
            for entry in getattr(image, directory, ()):
                name = entry.dll.decode("ascii").lower()
                offset = image.get_offset_from_rva(entry.struct.Name if directory == "DIRECTORY_ENTRY_IMPORT"
                                                   else entry.struct.szName)
                symbols = [(symbol.name.decode("ascii") if symbol.name else None, symbol.ordinal)
                           for symbol in entry.imports]
                yield name, offset, symbols


def stage_system_runtime(root):
    removed = []
    rewrites = {}
    runtime_imports = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if is_runtime(path.name):
            path.unlink()
            removed.append(relative)
            continue
        if path.suffix.lower() not in PE_SUFFIXES:
            continue
        replacements = []
        for name, offset, symbols in inspect_pe(path):
            if not is_runtime(name):
                continue
            match = MANGLED.fullmatch(name)
            if match:
                canonical = match["stem"] + ".dll"
                replacements.append((offset, name, canonical))
                name = canonical
            runtime_imports.setdefault(name, set()).update(symbols)
        if replacements:
            with path.open("r+b") as image:
                for offset, original, canonical in replacements:
                    image.seek(offset)
                    if image.read(len(original)).lower() != original.encode("ascii"):
                        raise ValueError(f"PE import name did not match {relative}: {original}")
                    image.seek(offset)
                    image.write(canonical.encode("ascii").ljust(len(original), b"\x00"))
            rewrites[relative] = {original: canonical for _, original, canonical in replacements}
    report = {
        "removed": removed,
        "redirected_import_names": rewrites,
        "system_dlls": sorted(runtime_imports),
    }
    return report, runtime_imports


def audit_launcher(launcher):
    names = {name for name, _, _ in inspect_pe(launcher)}
    if not names or not names <= {"kernel32.dll", "user32.dll", "shell32.dll"}:
        raise ValueError(f"Launcher must load without VC runtime or application DLLs: {sorted(names)}")
    return sorted(names)


def write_version_files(build_dir, info):
    """Write equivalent VERSIONINFO resources for PyInstaller and the native launcher."""
    version = version_order(info.version)
    flags = 2 if info.prerelease else 0  # VS_FF_PRERELEASE
    strings = {
        "FileDescription": "MugglesWand Console",
        "FileVersion": info.build_id,
        "ProductName": "MugglesWand Console",
        "ProductVersion": info.version,
        "OriginalFilename": "MugglesWand-Console.exe",
    }
    frozen = build_dir / "pyinstaller-version.txt"
    frozen.write_text(
        f"VSVersionInfo(ffi=FixedFileInfo(filevers={version!r}, prodvers={version!r}, "
        f"mask=0x3f, flags={flags}, OS=0x40004, fileType=1, subtype=0, date=(0, 0)), "
        "kids=[StringFileInfo([StringTable('040904B0', ["
        + ", ".join(f"StringStruct({key!r}, {value!r})" for key, value in strings.items())
        + "])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])])\n",
        encoding="ascii",
    )
    resource = build_dir / "launcher-version.rc"
    words = ",".join(map(str, version))
    resource.write_text(
        f"1 VERSIONINFO\nFILEVERSION {words}\nPRODUCTVERSION {words}\n"
        f"FILEFLAGSMASK 0x3fL\nFILEFLAGS {flags}\nFILEOS 0x40004L\nFILETYPE 1\nFILESUBTYPE 0\n"
        'BEGIN\n  BLOCK "StringFileInfo"\n  BEGIN\n    BLOCK "040904B0"\n    BEGIN\n'
        + "".join(f'      VALUE "{key}", "{value}\\0"\n' for key, value in strings.items())
        + '    END\n  END\n  BLOCK "VarFileInfo"\n  BEGIN\n'
          '    VALUE "Translation", 0x409, 1200\n  END\nEND\n',
        encoding="ascii",
    )
    return frozen


def build_launcher(build_dir, target, requirements, *, simulate_missing=False):
    header = build_dir / "runtime-imports.h"
    header.write_text(
        "struct RuntimeImport { const WCHAR *dll; const char *name; WORD ordinal; };\n"
        "static const struct RuntimeImport runtime_imports[] = {\n"
        + "".join(
            f"    {{L{json.dumps(dll)}, {json.dumps(name) if name else 'NULL'}, {ordinal or 0}}},\n"
            for dll, symbols in sorted(requirements.items())
            if not dll.startswith("api-ms-win-crt-")
            for name, ordinal in sorted(symbols, key=lambda symbol: (symbol[0] or "", symbol[1] or 0))
        )
        + "    {NULL, NULL, 0}\n};\n",
        encoding="ascii",
    )
    vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    install = subprocess.check_output(
        [str(vswhere), "-latest", "-products", "*", "-requires",
         "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
        text=True,
    ).strip()
    if not install:
        raise ValueError("Hosted build requires the Visual Studio x64 compiler")
    vcvars = Path(install) / "VC/Auxiliary/Build/vcvars64.bat"
    source = Path(__file__).resolve().with_name("console_launcher.c")
    script = build_dir / "compile-launcher.cmd"
    define = "/DSIMULATE_RUNTIME_MISSING" if simulate_missing else ""
    script.write_text(
        f'@call "{vcvars}" > nul\n'
        '@if errorlevel 1 exit /b 1\n'
        '@rc /nologo /fo launcher-version.res launcher-version.rc\n'
        '@if errorlevel 1 exit /b 1\n'
        f'@cl /nologo /O1 /GS- /Zl /utf-8 {define} /I"{build_dir}" "{source}" '
        f'/link /out:"{target}" /subsystem:windows /entry:console_entry /nodefaultlib /Brepro /incremental:no '
        'kernel32.lib user32.lib shell32.lib launcher-version.res\n',
        encoding="utf-8",
    )
    subprocess.run(["cmd.exe", "/d", "/c", script.name], cwd=build_dir, check=True)
    return audit_launcher(target)
