"""Build a Windows x64 candidate only from pinned public, redistributable inputs."""
from __future__ import annotations

import argparse
from hashlib import file_digest, sha256
from importlib.metadata import distributions
import json
import platform
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote, urlsplit
from urllib.request import urlopen
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from compiler_paths import compiler_workspace
RELEASE = ROOT / "release"
ARCHIVE = "MugglesWand-Console-windows-x64.zip"
MAX_BYTES = 2 * 1024**3
MSVC_DLLS = {"msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "vcruntime140.dll", "vcruntime140_1.dll"}
BOARD = "esp32-s3-fh4r2"
FIRMWARE = Path("2.Firmware/MugglesWand-src")
SOFTWARE = Path("3.Software")
CONSOLE = SOFTWARE / "4.GestureTrainer"
DEFAULT_DATA = SOFTWARE / "1.OriginalData/13分类手势数据集"


def sha(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def is_digest(value, length=64):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run(*command, **options):
    subprocess.run([str(part) for part in command], check=True, **options)


def git(*command):
    return subprocess.check_output(["git", "-C", str(ROOT), *command]).decode("utf-8").strip()


def source_paths():
    tracked = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z"])
    return sorted(
        ROOT / name for name in tracked.decode("utf-8").split("\0") if name
        and (Path(name).parent == Path(".") and name.endswith(".py")
             or name.startswith("assets/"))
    )


def package_fingerprint():
    paths = [*source_paths(), ROOT / "LICENSE", *RELEASE.glob("*.txt"),
             RELEASE / "windows-inputs.json", Path(__file__).resolve(),
             *sorted((RELEASE / "pyinstaller-hooks").glob("hook-*.py"))]
    digest = sha256()
    for name in sorted(path.relative_to(ROOT).as_posix() for path in paths):
        blob = subprocess.check_output(["git", "-C", str(ROOT), "show", "HEAD:" + name])
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(sha256(blob).digest())
    return digest.hexdigest()


def check_inputs(inputs):
    missing = []
    for name, description in (
        ("firmware", "compatible public firmware commit"),
        ("default_data", "licensed public default dataset"),
        ("platformio_components", f"reviewed Windows x64 PlatformIO packages and libraries for {BOARD}"),
        ("msvc", "reviewed x64 Visual C++ app-local runtime"),
    ):
        if not inputs.get(name):
            missing.append(description)
    if missing:
        raise ValueError("Missing release inputs: " + "; ".join(missing))
    for key in ("firmware", "default_data"):
        repo = inputs[key]
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo.get("repository", "")):
            raise ValueError(f"{key}: expected a public GitHub owner/repository")
        if not is_digest(repo.get("commit"), 40) or not repo.get("paths") or not repo.get("licenses"):
            raise ValueError(f"{key}: commit, source paths and license paths must be pinned")
    if inputs["firmware"]["repository"] != "zou-shui/MugglesWand-src":
        raise ValueError("Unexpected firmware source repository")
    return inputs


def download(url, destination):
    with urlopen(url, timeout=90) as response, destination.open("xb") as output:
        shutil.copyfileobj(response, output, length=1024 * 1024)


def source_file(root, name):
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or ".." in path.parts or any(
            ":" in part or "\\" in part for part in path.parts):
        raise ValueError(f"Invalid source path {name}")
    return root.joinpath(*path.parts)


def stage_public_source(record, destination, temporary):
    repository, commit = record["repository"], record["commit"]
    url = f"https://codeload.github.com/{repository}/zip/{commit}"
    archive = temporary / (destination.name + "-source.zip")
    download(url, archive)
    with ZipFile(archive) as zipped:
        entries = zipped.namelist()
        roots = {PurePosixPath(name).parts[0] for name in entries}
        if len(roots) != 1:
            raise ValueError(f"Invalid public archive for {repository}@{commit}")
        prefix = roots.pop() + "/"
        files = {name.removeprefix(prefix): name for name in entries if not name.endswith("/")}
        selected = set()
        for requested in [*record["paths"], *record["licenses"]]:
            matches = [name for name in files if name == requested or name.startswith(requested + "/")]
            if not matches:
                raise ValueError(f"Missing public source or license: {repository}@{commit}:{requested}")
            selected.update(matches)
        for relative in sorted(selected):
            target = source_file(destination, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zipped.open(files[relative]) as original, target.open("xb") as copied:
                shutil.copyfileobj(original, copied)
    return {"url": url, "sha256": sha(archive), **record}


def stage_defaults(record, project):
    repository, commit = record["repository"], record["commit"]
    base = f"https://raw.githubusercontent.com/{repository}/{commit}/"
    allowed = {f"{DEFAULT_DATA.as_posix()}/{label}.csv" for label in range(13)}
    allowed.add(DEFAULT_DATA.as_posix() + "/手势图解.png")
    if set(record["paths"]) != allowed or set(record["licenses"]) != {"LICENSE"}:
        raise ValueError("Default source must enumerate only the original sample set, diagram and license")
    hashes = {}
    for name in sorted(allowed | {"LICENSE"}):
        path = source_file(project, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        download(base + quote(name), path)
        hashes[name] = sha(path)
    return {"url": base, "sha256_by_file": hashes, **record}


def licenses_for_wheels(installed, output):
    recorded = []
    for distribution in installed:
        metadata = distribution.metadata
        name, version = metadata["Name"], metadata["Version"]
        entries = []
        for item in distribution.files or ():
            filename = item.name.lower()
            if ".dist-info" not in str(item) or not filename.startswith(
                    ("license", "copying", "notice", "copyright", "authors")):
                continue
            relative = Path(*next(tuple(item.parts[index + 1:]) for index, part in enumerate(item.parts)
                                  if part.endswith(".dist-info")))
            target = output / f"{name}-{version}" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item.locate(), target)
            entries.append(target.relative_to(output.parent).as_posix())
        if not entries:
            license_text = metadata.get("License-Expression") or metadata.get("License")
            if not license_text or "\n" not in license_text:
                raise ValueError(f"No redistribution notice found for {name} {version}")
            target = output / f"{name}-{version}" / "METADATA-LICENSE.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(license_text + "\n", encoding="utf-8")
            entries.append(target.relative_to(output.parent).as_posix())
        recorded.append({"name": name, "version": version, "source": f"https://pypi.org/project/{name}/{version}/",
                         "licenses": sorted(entries)})
    return sorted(recorded, key=lambda item: item["name"].casefold())


def copy_msvc_files(directory, files, python_home, gui_home):
    if set(files) != MSVC_DLLS:
        raise ValueError("The x64 Visual C++ input must cover the complete DLL set")
    for name, digest in files.items():
        path = directory / name
        if not is_digest(digest) or not path.is_file() or sha(path) != digest:
            raise ValueError(f"Visual C++ x64 DLL missing or wrong digest: {name}")
        shutil.copy2(path, python_home / name)
        shutil.copy2(path, gui_home / name)


def stage_msvc(record, python_home, gui_home, notices):
    import os
    if not record.get("source", "").startswith("https://") or not record.get("version"):
        raise ValueError("Missing Visual C++ runtime version or source")
    if (not re.fullmatch(r"Microsoft\.VC[0-9]+\.CRT", record.get("toolset_directory", ""))
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", record.get("redist_directory_version", ""))
            or not record.get("redistribution_basis")):
        raise ValueError("The publisher must pin the licensed Visual Studio REDIST directory and applicable grant")
    copy_msvc_files(Path(os.environ["MUGGLESWAND_MSVC_REDIST"]), record["files"], python_home, gui_home)
    terms = urlsplit(record["license_url"])
    if terms.scheme != "https" or not terms.netloc:
        raise ValueError("Visual C++ redistribution terms need a traceable HTTPS source")
    suffix = Path(terms.path).suffix.lower()
    if suffix not in (".docx", ".pdf", ".txt", ".htm", ".html"):
        suffix = ".html"
    license_path = notices / ("MSVC-redistribution" + suffix)
    download(record["license_url"], license_path)
    if sha(license_path) != record["license_sha256"]:
        raise ValueError("Visual C++ redistribution terms differ from the reviewed copy")


def provision_platformio(firmware, bundle, temporary):
    import os
    core = temporary / "platformio"
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("PLATFORMIO_", "PYTHON"))}
    env.update(PLATFORMIO_SETTING_ENABLE_TELEMETRY="false",
               PYTHONPATH=str(bundle / "python/Lib/site-packages"))
    # esptool installs its contrib wheels through pip during provisioning.
    # The build interpreter supplies pip, while the release interpreter stays self-contained.
    with compiler_workspace(temporary) as short:
        env["PLATFORMIO_CORE_DIR"] = str(short / core.relative_to(temporary))
        project = short / firmware.relative_to(temporary)
        run(sys.executable, "-m", "platformio", "run", "-e", BOARD, "-d", project, env=env)
    libs = firmware / ".pio" / "libdeps" / BOARD
    return {"packages": core / "packages", "platforms": core / "platforms", "libraries": libs}


def copy_platformio(firmware, bundle, stores):
    for kind in ("packages", "platforms"):
        shutil.copytree(stores[kind], bundle / "platformio" / kind, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.rmtree(firmware / ".pio" / "build")


def stage_platformio(firmware, bundle, temporary, expected):
    stores = provision_platformio(firmware, bundle, temporary)
    actual = {f"{kind}/{package.name}": package for kind, directory in stores.items()
              for package in directory.iterdir() if package.is_dir()}
    if set(actual) != set(expected):
        raise ValueError(f"PlatformIO lock mismatch. Missing: {sorted(set(expected) - set(actual))}; "
                         f"unreviewed: {sorted(set(actual) - set(expected))}")
    result = {}
    for key, package in sorted(actual.items()):
        record = expected[key]
        info = read(package / ".piopm")
        if info.get("version") != record.get("version"):
            raise ValueError(f"PlatformIO version mismatch: {key} = {info.get('version')}, expected {record.get('version')}")
        if not record.get("source", "").startswith("https://") or not record.get("licenses"):
            raise ValueError(f"Missing public source or redistribution terms: {key}")
        for name in record["licenses"]:
            if not source_file(package, name).is_file():
                raise ValueError(f"Missing redistribution notice: {key}/{name}")
        result[key] = record
    copy_platformio(firmware, bundle, stores)
    return result


def zip_release(bundle, archive):
    if archive.exists():
        raise FileExistsError(f"Candidate already exists: {archive}")
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=archive.parent) as folder:
        pending = Path(folder) / archive.name
        with ZipFile(pending, "x", compression=ZIP_DEFLATED, compresslevel=6) as zipped:
            for path in sorted(bundle.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                    entry = ZipInfo(path.relative_to(bundle).as_posix())
                    entry.compress_type = ZIP_DEFLATED
                    entry.file_size = path.stat().st_size
                    with zipped.open(entry, "w") as output, path.open("rb") as handle:
                        shutil.copyfileobj(handle, output, length=1024 * 1024)
                    if zipped.fp.tell() >= MAX_BYTES:
                        raise ValueError("Windows ZIP reached the 2 GiB single-asset limit")
        if pending.stat().st_size >= MAX_BYTES:
            raise ValueError("Windows ZIP must be smaller than 2 GiB")
        pending.replace(archive)


def assemble_portable(inputs, temporary, *, prepare_runtime, prepare_toolchain, test_only=False):
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12) or platform.machine().upper() != "AMD64":
        raise ValueError("Packaging requires Windows x64 and Python 3.12")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Build the ZIP from a clean, committed Console checkout")
    run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed", "--onedir",
        "--name", "MugglesWand-Console", "--add-data", f"{ROOT / 'assets'}:assets",
        "--additional-hooks-dir", RELEASE / "pyinstaller-hooks",
        "--workpath", temporary / "freeze", "--specpath", temporary,
        "--distpath", temporary / "dist", ROOT / "main.py", cwd=ROOT)
    bundle = temporary / "dist/MugglesWand-Console"
    project = bundle / "project"
    scripts = project / CONSOLE
    scripts.mkdir(parents=True)
    for path in source_paths():
        destination = scripts / path.relative_to(ROOT)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)

    firmware = project / FIRMWARE
    firmware_source = stage_public_source(inputs["firmware"], firmware, temporary)
    data_source = stage_defaults(inputs["default_data"], project)
    required = [firmware / "platformio.ini", firmware / "src/APP/pov-library.json",
                firmware / "src/Model/gesture_model_profile.h", scripts / "train_offline.py"]
    required.extend(project / DEFAULT_DATA / f"{label}.csv" for label in range(13))
    for path in required:
        if not path.is_file():
            raise ValueError(f"Public input does not supply compatible source: {path.relative_to(project)}")

    metadata = inputs["python"]
    embed = temporary / "python.zip"
    download(metadata["url"], embed)
    if sha(embed) != metadata["sha256"]:
        raise ValueError("Embedded Python archive digest differs from the pin")
    python_home = bundle / "python"
    with ZipFile(embed) as zipped:
        zipped.extractall(python_home)
    site = python_home / "Lib/site-packages"
    run(sys.executable, "-m", "pip", "--isolated", "install", "--index-url", "https://pypi.org/simple",
        "--no-compile", "--only-binary=:all:", "--require-hashes", "--target", site,
        "-r", RELEASE / "windows-requirements.txt")
    shutil.copy2(ROOT / "portable_site.py", site / "sitecustomize.py")
    (python_home / "python312._pth").write_text(
        "python312.zip\n.\nLib/site-packages\n"
        "../project/3.Software/4.GestureTrainer\nimport site\n",
        encoding="ascii")
    notices = bundle / "licenses"
    notices.mkdir()
    prepare_runtime(python_home, bundle / "_internal", notices)
    components = prepare_toolchain(firmware, bundle, temporary)
    contrib = bundle / "platformio/packages/tool-esptoolpy/_contrib"
    shutil.copy2(ROOT / "LICENSE", notices / "Console-LICENSE")
    shutil.copy2(python_home / "LICENSE.txt", notices / "Python-LICENSE.txt")
    shutil.copy2(RELEASE / "windows-gui-requirements.txt", notices)
    shutil.copy2(RELEASE / "windows-requirements.txt", notices)
    gui_names = set(re.findall(r"(?m)^([\w-]+)==", (RELEASE / "windows-gui-requirements.txt").read_text()))
    gui_wheels = [dist for dist in distributions()
                  if dist.metadata["Name"].lower().replace("_", "-") in gui_names]
    def wheel_notices(installed, group):
        try:
            return licenses_for_wheels(installed, notices / group)
        except ValueError as error:
            if not test_only:
                raise
            print(f"Rehearsal license inventory incomplete ({group}): {error}", flush=True)
            return {"unverified": str(error)}

    write(bundle / "BUNDLE.json", {
        "console_commit": git("rev-parse", "HEAD"), "package_fingerprint": package_fingerprint(),
        "test_only": test_only, "environment": BOARD, "python": metadata, "msvc": inputs["msvc"], "firmware": firmware_source, "default_data": data_source,
        "platformio": components, "training_wheels": wheel_notices(distributions(path=[str(site)]), "training"),
        "gui_wheels": wheel_notices(gui_wheels, "gui"),
        "esptool_wheels": wheel_notices(distributions(path=[str(contrib)]), "esptool"),
    })
    return bundle


def build(inputs, output):
    inputs = check_inputs(inputs)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="win-build-", dir=output) as work:
        bundle = assemble_portable(
            inputs, Path(work),
            prepare_runtime=lambda python, gui, notices: stage_msvc(inputs["msvc"], python, gui, notices),
            prepare_toolchain=lambda firmware, bundle, temporary: stage_platformio(
                firmware, bundle, temporary, inputs["platformio_components"]),
        )
        zip_release(bundle, output / ARCHIVE)
    print(f"{output / ARCHIVE} sha256:{sha(output / ARCHIVE)}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--check-inputs", action="store_true")
    args = parser.parse_args()
    try:
        inputs = read(RELEASE / "windows-inputs.json")
        if args.check_inputs:
            check_inputs(inputs)
        else:
            build(inputs, args.output.resolve())
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Windows bundle blocked: {error}\n")
