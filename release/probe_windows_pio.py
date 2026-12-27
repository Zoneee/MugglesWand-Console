"""Measure and relocate the public ESP32-S3 baseline without producing a release asset."""
import argparse
import json
import os
from pathlib import Path
import shutil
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


def stage_baseline(destination):
    with tempfile.TemporaryDirectory(prefix="pio-public-") as folder:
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
            run(sys.executable, "-m", "platformio", "run", "-j", "2", "-d", firmware, "-e", BOARD, env=env)
        finally:
            inventory(stage)
        staged = temp / "portable"
        staged.mkdir()
        for name in ("python", "firmware"):
            (stage / name).rename(staged / name)
        (staged / "platformio").mkdir()
        for name in ("platforms", "packages"):
            (core / name).rename(staged / "platformio" / name)
        shutil.rmtree(staged / "firmware/.pio/build")
        zip_release(staged, destination)
        print(f"Baseline component ZIP: {destination.stat().st_size} bytes, "
              f"below {MAX_BYTES} bytes, sha256:{sha(destination)}", flush=True)


def compile_moved(directory):
    python = directory / "python/python.exe"
    firmware = directory / "firmware"
    if (firmware / ".pio/build").exists() or (directory / "platformio/.cache").exists():
        raise ValueError("Moved baseline contains prior binaries or a network cache")
    run(python, ROOT / "pio_offline.py", "run", "-j", "2", "-d", firmware, "-e", BOARD,
        env=environment(directory / "platformio"))
    image = firmware / ".pio/build" / BOARD / "firmware.bin"
    print(f"Recompiled public baseline: {image.stat().st_size} bytes, sha256:{sha(image)}", flush=True)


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
