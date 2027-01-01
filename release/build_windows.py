"""Build a Windows x64 candidate only from pinned public, redistributable inputs."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from http.client import HTTPException
from importlib.metadata import distributions
from io import BytesIO
import json
import os
import platform
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from build_manual import GUIDE, SOURCE as MANUAL_SOURCE, build as build_manual, render as render_manual
from console.build_info import BUNDLE_MANIFEST, VERSION as CONSOLE_VERSION, WINDOWS_PLATFORM, BuildInfo, version_series
from console.training.training_runtime import COMPONENT, MANIFEST, MAX_BYTES, VERSION, TrainingAsset, asset_url
from windows_native import build_launcher, is_runtime, stage_system_runtime, write_version_files

RELEASE = ROOT / "release"
SOFTWARE = Path("3.Software")
CONSOLE = SOFTWARE / "4.GestureTrainer"
PACKAGE_LAYOUT = "console-with-downloadable-training-v3"
DEFAULT_DATA = SOFTWARE / "1.OriginalData/13分类手势数据集"
ASSET_FILES = frozenset({
    "assets/fonts/DejaVuSans-Bold.ttf", "assets/fonts/LICENSE-DejaVu.txt",
    "assets/pov-builtins.json", "assets/pov-builtins-mono.json", "assets/wand_lineart.png",
})
# Modules used by the embedded Python workers and by extracted-package smoke
# checks. Desktop pages and build tools live in their respective entry points.
SCRIPT_MODULES = (
    "build_info",
    "capture.gestures", "capture.raw_preprocessing", "capture.smooth_preprocessing", "capture.wire",
    "device.console_text", "device.device_client", "device.identity",
    "inference.model_runtime", "inference.worker",
    "models.install_journal", "models.model_install", "models.model_package",
    "platform.process_job", "platform.python_process",
    "storage.gesture_dataset", "storage.io", "storage.legacy_dataset", "storage.paths", "storage.sample_csv",
    "training.train_offline", "training.training_recipe", "training.training_runtime",
)


def script_members():
    files = {"console/" + name.replace(".", "/") + ".py" for name in SCRIPT_MODULES}
    packages = {parent.as_posix() for name in files for parent in PurePosixPath(name).parents if parent.parts}
    return files | {package + "/__init__.py" for package in packages} | ASSET_FILES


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


def git(*command, root=ROOT):
    return subprocess.check_output(["git", "-C", str(root), *command]).decode("utf-8").strip()


def candidate_build(commit, version=CONSOLE_VERSION, *, seed=CONSOLE_VERSION):
    if version_series(version) != version_series(seed):
        raise ValueError("Candidate version belongs to a different Console release series")
    timestamp = int(git("show", "-s", "--format=%ct", commit))
    build_date = datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()
    return BuildInfo(version, build_date, commit)


def fingerprint_sources(root=ROOT):
    tracked = subprocess.check_output(["git", "-C", str(root), "ls-files", "-z"])
    return sorted(
        root / name for name in tracked.decode("utf-8").split("\0") if name
        and (name == "main.py" or name in ASSET_FILES
             or name.startswith("console/") and name.endswith(".py"))
    )


def package_fingerprint(root=ROOT):
    release = root / "release"
    manual = root / MANUAL_SOURCE.relative_to(ROOT)
    _, manual_images = render_manual(manual)
    paths = [*fingerprint_sources(root), root / "LICENSE", *release.glob("*.txt"),
             *release.glob("windows-*-requirements.in"), release / "windows-requirements.in",
             release / "build_manual.py", manual,
             *(manual.parent / image for image in manual_images),
             release / "windows-inputs.json", release / "build_windows.py",
             release / "console_launcher.c", release / "windows_native.py"]
    digest = sha256()
    for name in sorted(path.relative_to(root).as_posix() for path in paths):
        blob = subprocess.check_output(["git", "-C", str(root), "show", "HEAD:" + name])
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(sha256(blob).digest())
    return digest.hexdigest()


def check_inputs(inputs):
    missing = []
    for name, description in (
        ("python", "pinned embedded Python runtime"),
        ("default_data", "licensed public default dataset"),
    ):
        if not inputs.get(name):
            missing.append(description)
    if missing:
        raise ValueError("Missing release inputs: " + "; ".join(missing))
    python = inputs["python"]
    if (python.get("version") != VERSION
            or python.get("url") != f"https://www.python.org/ftp/python/{VERSION}/python-{VERSION}-embed-amd64.zip"
            or not is_digest(python.get("sha256"))):
        raise ValueError("python: official archive URL and SHA-256 must be pinned")
    default = inputs["default_data"]
    if (not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", default.get("repository", ""))
            or not is_digest(default.get("commit"), 40) or not default.get("paths") or not default.get("licenses")):
        raise ValueError("default_data: public GitHub commit, sample files and license must be pinned")
    return inputs


def download(url, destination):
    temporary = destination.with_name(destination.name + ".download")
    for attempt in range(5):
        try:
            with urlopen(url, timeout=90) as response, temporary.open("xb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)
                length = response.headers.get("Content-Length")
                if length is not None and output.tell() != int(length):
                    raise HTTPException("incomplete source download")
            temporary.rename(destination)
            return
        except (URLError, HTTPException, TimeoutError, ConnectionError) as error:
            temporary.unlink(missing_ok=True)
            if isinstance(error, HTTPError) and error.code not in {408, 429, 500, 502, 503, 504}:
                raise ValueError(f"Could not fetch pinned input {url}: {error}") from error
            if attempt == 4:
                raise ValueError(f"Could not fetch pinned input {url} after retries: {error}") from error
            print(f"Retrying pinned input {url} after download error: {error}", flush=True)
            time.sleep(2 ** attempt)


def source_file(root, name):
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or ".." in path.parts or any(
            ":" in part or "\\" in part for part in path.parts):
        raise ValueError(f"Invalid source path {name}")
    return root.joinpath(*path.parts)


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


def stage_pinned_wheel_license(distribution, record, report, target):
    metadata = distribution.metadata
    name, version = metadata["Name"], metadata["Version"]
    wheel = next((item for item in report.get("install", [])
                  if item["metadata"]["name"].casefold() == name.casefold()), {})
    download_info = wheel.get("download_info", {})
    if (wheel.get("metadata", {}).get("version") != version
            or metadata["License"] != record["declared_license"]
            or download_info.get("url") != record["wheel_url"]
            or not is_digest(record["wheel_sha256"])
            or download_info.get("archive_info", {}).get("hashes", {}).get("sha256") != record["wheel_sha256"]):
        raise ValueError(f"Installed wheel does not match the license pin for {name} {version}")
    if not record["source"].startswith("https://") or not is_digest(record["sha256"]):
        raise ValueError(f"Missing pinned license source or digest for {name} {version}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if member := record.get("wheel_member"):
        original = source_file(distribution.locate_file(""), member)
        shutil.copyfile(original, target)
    else:
        download(record["source"], target)
    if sha(target) != record["sha256"]:
        raise ValueError(f"Pinned license digest mismatch for {name} {version}")


def licenses_for_wheels(installed, output, *, pins=None, pip_report=None):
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
        provenance = {}
        pin = (pins or {}).get(name.casefold().replace("_", "-"))
        if pin and pin["version"] == version:
            target = output / f"{name}-{version}" / "LICENSE"
            stage_pinned_wheel_license(distribution, pin, pip_report or {}, target)
            relative = target.relative_to(output.parent).as_posix()
            entries.append(relative)
            provenance["pinned_license"] = {"path": relative, **pin}
        if not entries:
            license_text = metadata.get("License-Expression") or metadata.get("License")
            if not license_text or "\n" not in license_text:
                raise ValueError(f"No redistribution notice found for {name} {version}")
            target = output / f"{name}-{version}" / "METADATA-LICENSE.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(license_text + "\n", encoding="utf-8")
            entries.append(target.relative_to(output.parent).as_posix())
        recorded.append({"name": name, "version": version, "source": f"https://pypi.org/project/{name}/{version}/",
                         "licenses": sorted(entries), **provenance})
    return sorted(recorded, key=lambda item: item["name"].casefold())


def validate_package_members(names, *, training=False, manual_source=MANUAL_SOURCE):
    allowed = {"python", "licenses", COMPONENT.lower()} if training else {
        "program", "project", "licenses", BUNDLE_MANIFEST.lower(), MANIFEST.lower(), "muggleswand-console.exe",
    }
    project_files = set()
    project_paths = set()
    if not training:
        _, images = render_manual(manual_source)
        console_files = script_members() | {GUIDE.as_posix(), *((GUIDE.parent / image).as_posix() for image in images)}
        project_files = {PurePosixPath("project", CONSOLE, name).as_posix().lower() for name in console_files}
        project_files.update({f"project/{DEFAULT_DATA.as_posix().lower()}/{label}.csv" for label in range(13)})
        project_files.update({"project/license", f"project/{DEFAULT_DATA.as_posix().lower()}/手势图解.png"})
        project_paths = project_files | {parent.as_posix() for name in project_files for parent in PurePosixPath(name).parents}
    for name in names:
        path = PurePosixPath(name.lower())
        parts = path.parts
        if (path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in allowed
                or is_runtime(path.name)
                or (not training and parts[0] == "project" and path.as_posix() not in project_paths)
                or (not training and parts[0] == "program" and "assets" in parts)
                or any(part in {"2.firmware", "firmware", "platformio", ".pio", "libdeps", "esptool"}
                       or part.startswith(("platformio-", "toolchain-xtensa", "toolchain-riscv",
                                           "framework-arduinoespressif", "tool-esptool", "tool-scons"))
                       for part in parts)
                or path.suffix in {".bin", ".elf", ".obj", ".lib", ".whl"}
                or (training and path.suffix == ".exe"
                    and path.as_posix() not in {"python/python.exe", "python/pythonw.exe"})
                or (not training and any(part.startswith(("tensorflow", "numpy", "keras", "libclang"))
                                         or part in {"site-packages", "python"} for part in path.parts))):
            raise ValueError(f"Windows ZIP contains an unexpected member: {name}")


def audit_package(zip_path, *, training=False, manual_source=MANUAL_SOURCE):
    with ZipFile(zip_path) as archive:
        validate_package_members(archive.namelist(), training=training, manual_source=manual_source)
        for name in archive.namelist():
            if PurePosixPath(name).suffix.lower() != ".zip":
                continue
            with ZipFile(BytesIO(archive.read(name))) as nested:
                for member in nested.namelist():
                    path = PurePosixPath(member.lower())
                    if is_runtime(path.name) or path.suffix in {".zip", ".whl", ".lib", ".obj", ".bin", ".elf"}:
                        raise ValueError(f"Windows ZIP contains an unexpected nested member: {name}/{member}")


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


def stage_training(inputs, work, info, output):
    stage = work / "training"
    metadata = inputs["python"]
    embed = work / "python.zip"
    download(metadata["url"], embed)
    if sha(embed) != metadata["sha256"]:
        raise ValueError("Embedded Python archive digest differs from the pin")
    python_home = stage / "python"
    with ZipFile(embed) as zipped:
        zipped.extractall(python_home)
    site = python_home / "Lib/site-packages"
    pip_report = work / "training-wheel-install.json"
    run(sys.executable, "-m", "pip", "--isolated", "install", "--index-url", "https://pypi.org/simple",
        "--no-compile", "--only-binary=:all:", "--require-hashes", "--report", pip_report, "--target", site,
        "-r", RELEASE / "windows-requirements.txt")
    (python_home / "python312._pth").write_text(
        "python312.zip\n.\nLib/site-packages\nimport site\n", encoding="ascii")
    # The application calls the worker by absolute path and supplies Console
    # modules explicitly. Wheel CLI shims reference the build-time Python.
    shutil.rmtree(site / "Scripts", ignore_errors=True)
    shutil.rmtree(site / "bin", ignore_errors=True)
    notices = stage / "licenses"
    notices.mkdir()
    shutil.copy2(python_home / "LICENSE.txt", notices / "Python-LICENSE.txt")
    shutil.copy2(RELEASE / "windows-requirements.txt", notices)
    wheels = licenses_for_wheels(distributions(path=[str(site)]), notices / "training",
                                  pins=inputs["wheel_licenses"], pip_report=read(pip_report))
    removed = []
    for pattern in ("*.exe", "*.lib", "*.whl"):
        for path in sorted(site.rglob(pattern)):
            removed.append(path.relative_to(stage).as_posix())
            path.unlink()
    native, requirements = stage_system_runtime(stage)
    native["removed_build_files"] = removed
    write(stage / COMPONENT, {"console_commit": info.commit, "python_version": metadata["version"]})
    write(notices / "training-provenance.json", {"python": metadata, "wheels": wheels, "system_runtime": native})
    validate_package_members((path.relative_to(stage).as_posix() for path in stage.rglob("*")), training=True)
    zip_release(stage, output)
    audit_package(output, training=True)
    print(json.dumps({"training_system_runtime": native}), flush=True)
    with ZipFile(output) as zipped:
        for wheel in wheels:
            if notice := wheel.get("pinned_license"):
                if sha256(zipped.read("licenses/" + notice["path"])).hexdigest() != notice["sha256"]:
                    raise ValueError(f"Archived license differs from its pinned source: {notice['path']}")
        unpacked_bytes = sum(entry.file_size for entry in zipped.infolist())
    asset = TrainingAsset(info.commit, asset_url(info.commit, info), output.stat().st_size, sha(output),
                          unpacked_bytes, metadata["version"])
    return asset, requirements, python_home / "LICENSE.txt"


def stage_console_sources(scripts: Path) -> None:
    scripts.mkdir(parents=True)
    for member in sorted(script_members()):
        destination = scripts / member
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / member, destination)

    build_manual(scripts / GUIDE, copy_images=True)


def write_version_hook(work, info):
    version_hook = work / "console_version_hook.py"
    version_hook.write_text(
        f"from console import build_info\nbuild_info.VERSION = {info.version!r}\n", encoding="ascii")
    return version_hook


def stage_console(inputs, work, info, asset, training_imports, python_license, *, test_only=False, missing_launcher=None):
    version_file = write_version_files(work, info)
    run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed", "--onedir",
        "--name", "MugglesWand-Console", "--version-file", version_file,
        "--runtime-hook", write_version_hook(work, info),
        "--workpath", work / "freeze", "--specpath", work,
        "--distpath", work / "dist", ROOT / "main.py", cwd=ROOT,
        env=dict(os.environ, SOURCE_DATE_EPOCH=git("show", "-s", "--format=%ct", asset.console_commit),
                 PYTHONHASHSEED="0"))
    bundle = work / "bundle"
    bundle.mkdir()
    (work / "dist/MugglesWand-Console").rename(bundle / "program")
    project = bundle / "project"
    scripts = project / CONSOLE
    stage_console_sources(scripts)

    data_source = stage_defaults(inputs["default_data"], project)
    notices = bundle / "licenses"
    notices.mkdir()
    shutil.copy2(ROOT / "LICENSE", notices / "Console-LICENSE")
    shutil.copy2(python_license, notices / "Python-LICENSE.txt")
    shutil.copy2(RELEASE / "windows-gui-requirements.txt", notices)
    gui_names = set(re.findall(r"(?m)^([\w-]+)==", (RELEASE / "windows-gui-requirements.txt").read_text()))
    gui_wheels = [dist for dist in distributions()
                  if dist.metadata["Name"].lower().replace("_", "-") in gui_names]
    native, gui_imports = stage_system_runtime(bundle)
    requirements = {dll: gui_imports.get(dll, set()) | training_imports.get(dll, set())
                    for dll in gui_imports.keys() | training_imports.keys()}
    native["launcher_imports"] = build_launcher(work, bundle / "MugglesWand-Console.exe", requirements)
    if missing_launcher:
        build_launcher(work, missing_launcher, requirements, simulate_missing=True)
    write(bundle / MANIFEST, asdict(asset))
    write(bundle / BUNDLE_MANIFEST, {
        "console_build": info.as_dict(), "console_commit": asset.console_commit,
        "release_tag": info.release_tag, "platform": WINDOWS_PLATFORM,
        "package_fingerprint": package_fingerprint(),
        "test_only": test_only, "layout": PACKAGE_LAYOUT,
        "default_data": data_source, "system_runtime": native,
        "gui_wheels": licenses_for_wheels(gui_wheels, notices / "gui"),
    })
    validate_package_members(path.relative_to(bundle).as_posix() for path in bundle.rglob("*"))
    return bundle


def build(inputs, output, *, version=CONSOLE_VERSION, test_only=False, missing_launcher=None):
    check_inputs(inputs)
    if sys.platform != "win32" or platform.python_version() != VERSION or platform.machine().upper() != "AMD64":
        raise ValueError("Packaging requires Windows x64 and Python 3.12.10")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Build the ZIPs from a clean, committed Console checkout")
    info = candidate_build(git("rev-parse", "HEAD"), version)
    console_name, training_name = info.archive("Console"), info.archive("Training")
    output.mkdir(parents=True, exist_ok=True)
    for name in (console_name, training_name):
        if (output / name).exists():
            raise FileExistsError(f"Candidate already exists: {output / name}")
    with tempfile.TemporaryDirectory(prefix="win-build-", dir=output) as scratch:
        work = Path(scratch)
        asset, training_imports, python_license = stage_training(inputs, work, info, work / training_name)
        bundle = stage_console(inputs, work, info, asset, training_imports, python_license, test_only=test_only,
                               missing_launcher=missing_launcher)
        zip_release(bundle, work / console_name)
        audit_package(work / console_name)
        for name in (training_name, console_name):
            path = output / name
            (work / name).rename(path)
            print(json.dumps({"asset": name, "bytes": path.stat().st_size, "sha256": sha(path),
                              "console_build": info.as_dict(), "test_only": test_only}), flush=True)
        print(json.dumps({"training_system_dlls": sorted(training_imports),
                          "console_system_runtime": read(bundle / BUNDLE_MANIFEST)["system_runtime"]}), flush=True)
    return info


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--check-inputs", action="store_true")
    parser.add_argument("--test-only", action="store_true")
    parser.add_argument("--version", default=CONSOLE_VERSION, help="Version allocated by release CI")
    parser.add_argument("--missing-launcher", type=Path)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    try:
        inputs = read(RELEASE / "windows-inputs.json")
        if args.check_inputs:
            check_inputs(inputs)
        else:
            info = build(inputs, args.output.resolve(), version=args.version, test_only=args.test_only,
                         missing_launcher=args.missing_launcher.resolve() if args.missing_launcher else None)
            if args.github_output:
                with args.github_output.open("a", encoding="utf-8", newline="\n") as results:
                    print(f"console-archive={info.archive('Console')}", file=results)
                    print(f"training-archive={info.archive('Training')}", file=results)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Windows bundle blocked: {error}\n")
