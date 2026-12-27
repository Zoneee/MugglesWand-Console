"""Measure the public firmware PR candidate without producing a release asset."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from struct import Struct
from zipfile import ZipFile

from build_windows import BOARD, MAX_BYTES, RELEASE, ROOT, download, read, run, sha, stage_public_source, zip_release
from compiler_paths import compiler_workspace

PUBLIC_DRAFT = "d5f66e9fcc85c0b90927fab83c2cac74e0566375"
PUBLIC_DRAFT_REPO = "Zoneee/MugglesWand-src"
INI_SHA256 = "2f7b53235a3c7ab8e127bcd1d7d590b5219b5fba0f904b0caae2b6cab69ee054"


def environment(core):
    env = {name: value for name, value in os.environ.items()
           if not name.upper().startswith(("PLATFORMIO_", "PYTHON"))}
    env.update(PLATFORMIO_CORE_DIR=str(core), PLATFORMIO_SETTING_ENABLE_TELEMETRY="false",
               PLATFORMIO_DISABLE_PROGRESSBAR="true")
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


def stage_candidate(destination):
    with tempfile.TemporaryDirectory(prefix="p-", dir=os.environ.get("RUNNER_TEMP")) as folder:
        temp = Path(folder)
        stage = temp / "staged"
        firmware = stage / "firmware"
        source = stage_public_source({"repository": PUBLIC_DRAFT_REPO, "commit": PUBLIC_DRAFT,
                             "paths": ["platformio.ini", "src"], "licenses": ["LICENSE"]},
                            firmware, temp)
        if sha(firmware / "platformio.ini") != INI_SHA256:
            raise ValueError("Public PlatformIO project does not match its pinned configuration")
        for path in ("src/Model/gesture_model_profile.h", "src/APP/pov-library.json"):
            if not (firmware / path).is_file():
                raise ValueError(f"Public firmware candidate is missing {path}")
        print(json.dumps({"probe_source": source, "platformio_ini_sha256": INI_SHA256}), flush=True)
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
        shutil.copy2(ROOT / "portable_site.py", python.parent / "Lib/site-packages/sitecustomize.py")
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
            run(sys.executable, "-m", "platformio", "pkg", "install", "--global",
                "--tool", "platformio/tool-scons@4.40801.0", env=env)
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
        print(f"Candidate component ZIP: {destination.stat().st_size} bytes, "
              f"below {MAX_BYTES} bytes, sha256:{sha(destination)}", flush=True)


def partition_slots(path):
    entry = Struct("<HBBLL16sL")
    content = path.read_bytes()
    slots = []
    for offset in range(0, len(content) - entry.size + 1, entry.size):
        magic, kind, subtype, address, size, label, _flags = entry.unpack_from(content, offset)
        if magic in (0xffff, 0xebeb):
            break
        if magic != 0x50aa:
            raise ValueError(f"Unexpected partition table record at {offset}: 0x{magic:x}")
        if kind == 0 and subtype in (0x10, 0x11):
            slots.append({"slot": subtype - 0x10, "label": label.rstrip(b"\0").decode("ascii"),
                          "offset": address, "bytes": size})
    if sorted(slot["slot"] for slot in slots) != [0, 1]:
        raise ValueError("Expected exactly two ESP32 OTA application partitions")
    return slots


def verify_image(image, partitions, identifiers, model=None):
    from deployment import OTA_PARTITION_BYTES, _validate_firmware

    slots = partition_slots(partitions)
    _validate_firmware(image)
    content = image.read_bytes()
    for slot in slots:
        if slot["bytes"] != OTA_PARTITION_BYTES or len(content) > slot["bytes"]:
            raise ValueError(f"Firmware or Console capacity differs from OTA partition: {slot}")
    for name, value in identifiers.items():
        if not value or value.encode("ascii") + b"\0" not in content:
            raise ValueError(f"Firmware missing exact embedded {name}: {value}")
    if model is not None and model not in content:
        raise ValueError("Firmware is missing the exact trained TFLite bytes")
    return {"bytes": len(content), "sha256": sha(image), "ota_slots": slots,
            "ota_margin_bytes": min(slot["bytes"] for slot in slots) - len(content),
            "embedded": identifiers}


def compile_public(directory):
    from pov_library import load_library

    python = directory / "python/python.exe"
    firmware = directory / "firmware"
    build = firmware / ".pio" / "build"
    core = directory / "platformio"
    if build.exists() or (core / ".cache").exists():
        raise ValueError("Moved candidate contains prior binaries or a network cache")
    env = environment(core)
    run(python, "-X", "utf8", ROOT / "pio_offline.py", "pkg", "list", "-d", firmware, "-e", BOARD, env=env)
    compiler_probe(core, directory / "direct", env)
    run(python, "-X", "utf8", ROOT / "pio_offline.py", "run", "-j", "2", "-e", BOARD,
        "-d", firmware, env=env)
    profile = load_library(firmware / "src/APP/pov-library.json")
    evidence = verify_image(build / BOARD / "firmware.bin", build / BOARD / "partitions.bin",
                            {"pov_library_sha256": profile["pov_library_sha256"]})
    print(json.dumps({"offline_public_firmware": PUBLIC_DRAFT, **evidence}), flush=True)


def compile_synthetic(directory, training_site):
    import deployment
    from model_package import validate_model_package
    from pov_library import load_library
    from smoke_windows import seed_samples
    from training_recipe import build_recipe
    from workflow import atomic_json

    data = directory / "synthetic-capture"
    seed_samples(data)
    training = directory / "synthetic-training"
    training.mkdir()
    recipe = training / "training-recipe.json"
    atomic_json(recipe, build_recipe(data, 3))
    env = environment(directory / "platformio")
    env.update(CUDA_VISIBLE_DEVICES="-1", TF_NUM_INTRAOP_THREADS="2", TF_NUM_INTEROP_THREADS="1")
    # pip --target needs site.addsitedir so setuptools' distutils shim .pth is processed.
    bootstrap = "import runpy, site, sys; site.addsitedir(sys.argv.pop(1)); runpy.run_path(sys.argv.pop(1), run_name='__main__')"
    run(sys.executable, "-X", "utf8", "-c", bootstrap, training_site, ROOT / "train_offline.py", "--data-dir", data,
        "--output-dir", training, "--recipe", recipe, "--epochs", "1",
        "--snapshot-sha256", sha(recipe), env=env)
    result = training / "training-result.json"
    package = validate_model_package(result)
    if {entry["source"] for entry in package["training_recipe"]["class_sources"].values()} != {"personal"}:
        raise ValueError("Synthetic training did not use generated samples for all 13 classes")
    print(json.dumps({"synthetic_training": "passed", "recipe_sha256": sha(recipe),
                      "model_sha256": package["model_sha256"],
                      "model_bundle_sha256": package["model_bundle_sha256"]}), flush=True)

    # Exercise the same isolated build branch as the desktop, with the probe's
    # interpreter and tools instead of a release bundle.
    deployment.BUNDLE = directory
    deployment.CONSOLE_SCRIPTS = ROOT
    deployment.bundled_python = lambda: directory / "python/python.exe"
    firmware = directory / "firmware"
    output = directory / "synthetic-build"
    profile = load_library(firmware / "src/APP/pov-library.json")

    def emit(event, **payload):
        print(event, payload.get("message", ""), flush=True)

    try:
        image = deployment.prepare_firmware(firmware, result, output, threading.Event(), emit,
                                            max_seconds=3, pov_library=profile, build_jobs=2)
    except RuntimeError:
        logfile = output / "build.log"
        if logfile.is_file():
            print(logfile.read_text(encoding="utf-8", errors="replace"), flush=True)
        raise
    build = read(output / "firmware.json")
    deployment.verify_built_identity(build, package, 3)
    if build["firmware_sha256"] != sha(image):
        raise ValueError("Desktop build receipt does not match its firmware bytes")
    evidence = verify_image(image, output / "source/.pio/build" / BOARD / "partitions.bin",
                            {key: package[key] for key in ("model_sha256", "model_bundle_sha256",
                                                          "preprocess_id", "preprocess_hash")}
                            | {"pov_library_sha256": profile["pov_library_sha256"]},
                            model=(result.parent / package["model_file"]).read_bytes())
    print(json.dumps({"offline_synthetic_model_firmware": PUBLIC_DRAFT, **evidence}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stage", type=Path)
    mode.add_argument("--compile-moved", type=Path)
    mode.add_argument("--compile-synthetic", type=Path)
    parser.add_argument("--training-site", type=Path)
    args = parser.parse_args()
    if args.stage:
        stage_candidate(args.stage)
    elif args.compile_moved:
        with compiler_workspace(args.compile_moved) as short:
            compile_public(short)
    else:
        if args.training_site is None:
            parser.error("--compile-synthetic requires --training-site")
        compile_synthetic(args.compile_synthetic, args.training_site)
