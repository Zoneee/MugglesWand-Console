"""Measure and relocate the public ESP32-S3 baseline without producing a release asset."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from build_windows import BOARD, MAX_BYTES, RELEASE, ROOT, download, read, run, sha, stage_public_source, zip_release

BASELINE = "dfa0328f081970271dfa4071a8a0bcbd7d5819ac"
INI_SHA256 = "2f7b53235a3c7ab8e127bcd1d7d590b5219b5fba0f904b0caae2b6cab69ee054"


def environment(core):
    env = {name: value for name, value in os.environ.items()
           if not name.upper().startswith(("PLATFORMIO_", "PYTHON"))}
    env.update(PLATFORMIO_CORE_DIR=str(core), PLATFORMIO_SETTING_ENABLE_TELEMETRY="false",
               PLATFORMIO_SETTING_CHECK_PLATFORMIO_INTERVAL="0",
               PLATFORMIO_SETTING_CHECK_PLATFORMS_INTERVAL="0",
               PLATFORMIO_SETTING_CHECK_LIBRARIES_INTERVAL="0", PLATFORMIO_DISABLE_PROGRESSBAR="true")
    return env


def inventory(stage):
    print("Public baseline inventory", flush=True)
    for scope in ("platformio/packages", "platformio/platforms", f"firmware/.pio/libdeps/{BOARD}"):
        for package in sorted((stage / scope).glob("*")):
            if not package.is_dir():
                continue
            files = [path for path in package.rglob("*") if path.is_file()]
            notices = [path.relative_to(package).as_posix() for path in files
                       if path.name.lower().startswith(("license", "licence", "copying", "notice", "eula", "copyright"))]
            installed = package / ".piopm"
            record = read(installed) if installed.is_file() else {}
            print(json.dumps({"scope": scope, "name": package.name, "version": record.get("version"),
                              "spec": record.get("spec"), "bytes": sum(path.stat().st_size for path in files),
                              "notice_count": len(notices), "notice_examples": sorted(notices)[:10]}), flush=True)


def compiler_probe(core, folder, env):
    compiler = core / "packages/toolchain-xtensa-esp32s3/bin/xtensa-esp32s3-elf-g++.exe"
    frontend = core / "packages/toolchain-xtensa-esp32s3/libexec/gcc/xtensa-esp32s3-elf/8.4.0/cc1plus.exe"
    if not frontend.is_file():
        raise ValueError(f"Preloaded compiler frontend is missing: {frontend}")
    folder.mkdir()
    (folder / "probe.cpp").write_text("int square(int n) { return n * n; }\n", encoding="ascii")
    run(compiler, "-print-prog-name=cc1plus", cwd=folder, env=env)
    run(compiler, "-v", "-c", "probe.cpp", "-o", "probe.o", cwd=folder, env=env)
    print(f"Direct Xtensa compiler probe passed: {(folder / 'probe.o').stat().st_size} bytes", flush=True)


def minimal_project(firmware, folder):
    from configparser import ConfigParser

    config = ConfigParser(interpolation=None, inline_comment_prefixes=(";",))
    config.read(firmware / "platformio.ini", encoding="utf-8")
    source = config[f"env:{BOARD}"]
    keys = ("platform", "board", "framework", "board_build.partitions",
            "board_upload.maximum_size", "board_upload.flash_size")
    output = ConfigParser(interpolation=None)
    output[f"env:{BOARD}"] = {key: source[key] for key in keys}
    (folder / "src").mkdir(parents=True)
    with (folder / "platformio.ini").open("w", encoding="ascii") as handle:
        output.write(handle)
    (folder / "src/main.cpp").write_text("#include <Arduino.h>\nvoid setup() {}\nvoid loop() {}\n", encoding="ascii")


def stage_baseline(destination):
    with tempfile.TemporaryDirectory(prefix="p-", dir=os.environ.get("RUNNER_TEMP")) as folder:
        temp = Path(folder)
        stage = temp / "staged"
        firmware = stage / "firmware"
        stage_public_source({"repository": "zou-shui/MugglesWand-src", "commit": BASELINE,
                             "paths": ["platformio.ini", "src"], "licenses": ["LICENSE"]},
                            firmware, temp)
        if sha(firmware / "platformio.ini") != INI_SHA256:
            raise ValueError("Public PlatformIO project does not match its pinned baseline")
        python = stage / "python/python.exe"
        embedding = read(RELEASE / "windows-inputs.json")["python"]
        archive = temp / "python.zip"
        download(embedding["url"], archive)
        if sha(archive) != embedding["sha256"]:
            raise ValueError("Official embedded Python digest differs from the pin")
        with ZipFile(archive) as zipped:
            zipped.extractall(python.parent)
        (python.parent / "python312._pth").write_text("python312.zip\n.\nLib/site-packages\nimport site\n",
                                                    encoding="ascii")
        run(sys.executable, "-m", "pip", "--isolated", "install", "--only-binary=:all:",
            "--index-url", "https://pypi.org/simple", "--target", python.parent / "Lib/site-packages",
            "--report", temp / "python-packages.json", "platformio==6.1.18")
        for package in read(temp / "python-packages.json")["install"]:
            print(json.dumps({"python_package": package["metadata"]["name"],
                              "version": package["metadata"]["version"],
                              "download": package["download_info"]}), flush=True)
        core = stage / "platformio"
        env = environment(core)
        run(python, "-m", "platformio", "--version", env=env)
        env["PYTHONPATH"] = str(python.parent / "Lib/site-packages")
        try:
            run(sys.executable, "-m", "platformio", "pkg", "install", "-d", firmware, "-e", BOARD, env=env)
            try:
                compiler_probe(core, temp / "direct", env)
            except subprocess.CalledProcessError as error:
                print(f"ASCII-path direct compiler probe failed: exit {error.returncode}", flush=True)
            result = subprocess.run([sys.executable, "-m", "platformio", "run", "-j", "2",
                                     "-d", str(firmware), "-e", BOARD], env=env, check=False)
            print(f"Online full public baseline compile exit code: {result.returncode}", flush=True)
            if not (core / "packages/tool-scons/package.json").is_file():
                raise ValueError("Online staging did not install SCons; a self-contained build is unavailable")
        finally:
            inventory(stage)
        staged = temp / "portable"
        staged.mkdir()
        for name in ("python", "firmware"):
            (stage / name).rename(staged / name)
        (staged / "platformio").mkdir()
        for name in ("platforms", "packages"):
            (core / name).rename(staged / "platformio" / name)
        old_build = staged / "firmware/.pio/build"
        if old_build.exists():
            shutil.rmtree(old_build)
        zip_release(staged, destination)
        print(f"Baseline component ZIP: {destination.stat().st_size} bytes, "
              f"below {MAX_BYTES} bytes, sha256:{sha(destination)}", flush=True)


def compile_moved(directory):
    python = directory / "python/python.exe"
    firmware = directory / "firmware"
    if (firmware / ".pio/build").exists() or (directory / "platformio/.cache").exists():
        raise ValueError("Moved baseline contains prior binaries or a network cache")
    core = directory / "platformio"
    env = environment(core)
    run(python, ROOT / "pio_offline.py", "pkg", "list", "-d", firmware, "-e", BOARD, env=env)
    print("Relocated component ZIP dependency readback passed with network blocked", flush=True)
    try:
        compiler_probe(core, directory / "direct", env)
    except subprocess.CalledProcessError as error:
        print(f"Moved-path direct compiler probe failed: exit {error.returncode}", flush=True)

    minimal = directory / "minimal"
    minimal_project(firmware, minimal)
    common = [str(python), str(ROOT / "pio_offline.py"), "run", "-j", "2", "-e", BOARD, "-d"]
    failures = []
    for label, project in (("minimal same-board Arduino", minimal), ("full public baseline", firmware)):
        result = subprocess.run([*common, str(project)], env=env, check=False)
        if result.returncode:
            failures.append(f"{label} ({result.returncode})")
            print(f"Offline compile failed: {failures[-1]}", flush=True)
        else:
            image = project / ".pio/build" / BOARD / "firmware.bin"
            print(f"Offline {label}: {image.stat().st_size} bytes, sha256:{sha(image)}", flush=True)
    if failures:
        raise ValueError("Offline compilation failed: " + ", ".join(failures))



if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stage", type=Path)
    mode.add_argument("--compile-moved", type=Path)
    args = parser.parse_args()
    if args.stage:
        stage_baseline(args.stage)
    else:
        compile_moved(args.compile_moved)
