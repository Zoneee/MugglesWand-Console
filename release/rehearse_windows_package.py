"""Assemble a test-only Console ZIP on the disposable Windows PR runner."""
import argparse
import json
import os
from pathlib import Path

from build_windows import (RELEASE, assemble_portable, copy_msvc_files, copy_platformio,
                           provision_platformio, read, sha, write, zip_release)
from probe_windows_pio import PUBLIC_DRAFT, PUBLIC_DRAFT_REPO


def build_rehearsal(directory, runtime_probe):
    if (os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_EVENT_NAME") != "pull_request"
            or not directory.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())):
        raise ValueError("This ZIP can only be created under RUNNER_TEMP in a pull request job")

    source = read(runtime_probe)
    redist = Path(source.pop("path"))
    files = {name: entry["sha256"] for name, entry in source["files"].items()}
    inputs = read(RELEASE / "windows-inputs.json")
    inputs["msvc"] = source
    inputs["firmware"] = {"repository": PUBLIC_DRAFT_REPO, "commit": PUBLIC_DRAFT,
                          "paths": ["platformio.ini", "src"], "licenses": ["LICENSE"]}

    def runtime(python, gui, _notices):
        copy_msvc_files(redist, files, python, gui)

    def toolchain(firmware, bundle, temporary):
        stores = provision_platformio(firmware, bundle, temporary)
        records = {f"{kind}/{package.name}": read(package / ".piopm")
                   for kind, store in stores.items() for package in sorted(store.iterdir()) if package.is_dir()}
        print(json.dumps({"rehearsal_platformio": records}, ensure_ascii=False), flush=True)
        copy_platformio(firmware, bundle, stores)
        return records

    workspace = directory / "staging"
    workspace.mkdir()
    bundle = assemble_portable(inputs, workspace, prepare_runtime=runtime,
                               prepare_toolchain=toolchain, test_only=True)
    write(directory / "test-bundle-inputs.json", read(bundle / "BUNDLE.json"))
    archive = directory / "Console-internal-rehearsal.zip"
    zip_release(bundle, archive)
    print(json.dumps({"test_only_zip_bytes": archive.stat().st_size, "sha256": sha(archive),
                      "firmware_candidate": PUBLIC_DRAFT}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("runtime_probe", type=Path)
    args = parser.parse_args()
    build_rehearsal(args.directory.resolve(), args.runtime_probe)
