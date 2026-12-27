"""Assemble a test-only Console ZIP on the disposable Windows PR runner."""
import argparse
import json
import os
from pathlib import Path
from zipfile import ZipFile
from hashlib import sha256

from build_windows import (RELEASE, assemble_portable, copy_msvc_files,
                           download, read, sha, write, zip_release)


def verify_community_bytes(directory, runner_files):
    expected = read(RELEASE / "windows-community-redist-probe.json")
    vsix = directory / "community-redist.vsix"
    download(expected["source"], vsix)
    if vsix.stat().st_size != expected["archive_bytes"] or sha(vsix) != expected["archive_sha256"]:
        raise ValueError("Community CRT payload changed from the observed byte count or digest")
    matched = {}
    with ZipFile(vsix) as archive:
        for name, record in expected["files"].items():
            digest = sha256(archive.read(record["member"])).hexdigest()
            if digest != record["sha256"]:
                raise ValueError(f"Community CRT payload digest mismatch: {name}")
            matched[name] = digest == runner_files.get(name)
    print(json.dumps({"community_redist_reacquired": expected["version"],
                      "archive_sha256": expected["archive_sha256"], "matches_runner": matched}), flush=True)


def build_rehearsal(directory, runtime_probe):
    if (os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_EVENT_NAME") != "pull_request"
            or not directory.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve())):
        raise ValueError("This ZIP can only be created under RUNNER_TEMP in a pull request job")

    source = read(runtime_probe)
    redist = Path(source.pop("path"))
    files = {name: entry["sha256"] for name, entry in source["files"].items()}
    try:
        verify_community_bytes(directory, files)
    except (OSError, ValueError, KeyError) as error:
        print(f"Community reacquisition was not verified on this runner: {error}", flush=True)
    inputs = read(RELEASE / "windows-inputs.json")
    inputs["msvc"] = source
    def runtime(python, gui, _notices):
        copy_msvc_files(redist, files, python, gui)

    workspace = directory / "staging"
    workspace.mkdir()
    bundle = assemble_portable(inputs, workspace, prepare_runtime=runtime, test_only=True)
    manifest = read(bundle / "BUNDLE.json")
    write(directory / "test-bundle-inputs.json", manifest)
    archive = directory / "Console-internal-rehearsal.zip"
    zip_release(bundle, archive)
    baseline = 1106701038
    size = archive.stat().st_size
    print(json.dumps({"test_only_zip_bytes": size, "sha256": sha(archive),
                      "previous_full_zip_bytes": baseline, "reduction_bytes": baseline - size}), flush=True)
    with ZipFile(archive) as zipped:
        from collections import Counter
        sizes = Counter()
        for wheel in manifest["training_wheels"]:
            if notice := wheel.get("upstream_license"):
                digest = sha256(zipped.read("licenses/" + notice["path"])).hexdigest()
                if digest != notice["sha256"]:
                    raise ValueError(f"Archived license differs from its pinned source: {notice['path']}")
                print(json.dumps({"archived_wheel_license": notice["path"], "sha256": digest,
                                  "source": notice["source"], "wheel_sha256": notice["wheel_sha256"]}),
                      flush=True)
        for item in zipped.infolist():
            sizes[item.filename.split("/", 1)[0]] += item.compress_size
        print(json.dumps({"compressed_payload_bytes_by_root": sizes}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("runtime_probe", type=Path)
    args = parser.parse_args()
    build_rehearsal(args.directory.resolve(), args.runtime_probe)
