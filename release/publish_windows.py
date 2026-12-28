"""Verify the tested pair, then publish both assets on one commit-specific release."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from zipfile import ZipFile

from build_windows import (ARCHIVE, ASSET, COMPONENT, MANIFEST, MAX_BYTES, PACKAGE_LAYOUT, RELEASE, ROOT,
                           TrainingAsset, asset_url, audit_package, git, is_digest, package_fingerprint,
                           read, sha, source_paths)
from merged_main import REPOSITORY, merged_pull_request, require_main_push

HOST_SCENARIOS = ("normal", "lost_after_write", "lost_reboot_reply",
                  "resume_pending", "conflict", "rejections")


WINDOWS_CHECKS = (
    "gui", "system_runtime", "simulated_missing_runtime", "interrupted_download",
    "bad_digest", "cancelled_download", "parallel_preparation", "first_click",
    "offline_restart", "offline_training", "model_protocol",
)


def validated_candidate(folder, commit):
    if not is_digest(commit, 40) or git("rev-parse", "HEAD") != commit:
        raise ValueError("Release commit differs from the checked-out candidate")
    receipt = read(folder / "verified-windows.json")
    fingerprint = package_fingerprint()
    assets = {}
    for name in (ARCHIVE, ASSET):
        path = folder / name
        size, digest = path.stat().st_size, sha(path)
        if not 0 < size < MAX_BYTES or receipt.get("assets", {}).get(name) != {
                "bytes": size, "sha256": digest}:
            raise ValueError(f"Windows ZIP size or digest does not match the receipt: {name}")
        assets[name] = {"bytes": size, "sha256": digest}

    if (receipt.get("console_commit") != commit
            or receipt.get("package_fingerprint") != fingerprint
            or receipt.get("package_layout") != PACKAGE_LAYOUT
            or any(receipt.get(check) != "passed" for check in WINDOWS_CHECKS)
            or receipt.get("protocol_evidence", {}).get("model_install_version") != 1
            or not is_digest(receipt.get("model_bundle_sha256"))):
        raise ValueError("Windows receipt failed release validation")
    audit_package(folder / ARCHIVE)
    audit_package(folder / ASSET, training=True)
    with ZipFile(folder / ARCHIVE) as console, ZipFile(folder / ASSET) as training:
        provenance = json.loads(console.read("BUNDLE.json"))
        if provenance.get("test_only") is not False:
            raise ValueError("An internal rehearsal ZIP cannot be published")
        if (provenance.get("console_commit") != commit
                or provenance.get("package_fingerprint") != fingerprint
                or provenance.get("layout") != PACKAGE_LAYOUT):
            raise ValueError("Console ZIP provenance differs from the tested checkout")
        component = json.loads(training.read(COMPONENT))
        pin = json.loads(console.read(MANIFEST))
        python = read(RELEASE / "windows-inputs.json")["python"]
        expected = TrainingAsset(commit, asset_url(commit), assets[ASSET]["bytes"], assets[ASSET]["sha256"],
                                 sum(entry.file_size for entry in training.infolist()), python["version"])
        if asdict(expected) != pin or component != expected.metadata():
            raise ValueError("Training ZIP and embedded Console pin disagree")
        evidence = json.loads(training.read("licenses/training-provenance.json"))
        if evidence["python"] != python:
            raise ValueError("Training component Python provenance differs from the reviewed input")
        license_pins = read(RELEASE / "windows-inputs.json")["wheel_licenses"]
        for name, source in license_pins.items():
            wheel = next((item for item in evidence["wheels"]
                          if item["name"].lower().replace("_", "-") == name), {})
            pinned = wheel.get("pinned_license", {})
            if (dict(pinned, path=None) != dict(source, path=None)
                    or sha256(training.read("licenses/" + pinned["path"])).hexdigest() != source["sha256"]):
                raise ValueError(f"Training ZIP is missing the pinned license for {name}")
    return assets


def console_source_fingerprint():
    paths = [path.relative_to(ROOT).as_posix() for path in source_paths()]
    return sha256(git("ls-tree", "-r", "HEAD", "--", *paths).encode("utf-8")).hexdigest()


def verify_acceptance(*, allow_unset_firmware=False):
    path = RELEASE / "windows-acceptance.json"
    if not path.is_file():
        raise ValueError("Missing companion firmware host integration record")
    evidence = read(path)
    host = evidence.get("host_integration", {})
    scenarios = host.get("scenarios", {})
    if (evidence.get("scope") != "software"
            or evidence.get("physical_hardware") != "unverified"
            or not is_digest(host.get("console_commit"), 40)
            or host.get("console_source_sha256") != console_source_fingerprint()
            or not is_digest(host.get("firmware_commit"), 40)
            or not is_digest(host.get("model_install_sha256"))
            or not all(scenarios.get(name) == "passed" for name in HOST_SCENARIOS)):
        raise ValueError("Host integration evidence is incomplete or for different Console sources")
    firmware = evidence.get("firmware_commit", "")
    if firmware is None and allow_unset_firmware:
        return False
    if not is_digest(firmware, 40):
        raise ValueError("Missing official merged companion firmware commit")
    if firmware != host["firmware_commit"]:
        raise ValueError("Host integration did not test the locked companion firmware commit")
    comparison = json.loads(gh("api", f"repos/zou-shui/MugglesWand-src/compare/{firmware}...main"))
    if comparison.get("status") not in ("identical", "ahead") or comparison.get("merge_base_commit", {}).get("sha") != firmware:
        raise ValueError("Locked companion firmware commit is not on the official firmware main branch")
    print(f"Host integration verified for companion firmware {firmware}; physical hardware unverified.")
    return True


def release_preflight():
    if verify_acceptance(allow_unset_firmware=True):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            print("firmware-ready=true", file=output)
        return

    reason = ("Waiting for the exact firmware commit SHA merged into "
              "zou-shui/MugglesWand-src main. The official `firmware_commit` lock "
              "in `release/windows-acceptance.json` is null. The formal Windows ZIPs, "
              "release acceptance, and publication are skipped.")
    print(f"Windows release skipped. {reason}")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print(f"## Windows release skipped\n\n{reason}", file=summary)


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True, encoding="utf-8")


def release_record(repo, tag):
    records = gh("api", "--paginate", f"repos/{repo}/releases?per_page=100",
                 "--jq", f'.[] | select(.tag_name == "{tag}")')
    result = [json.loads(line) for line in records.splitlines()]
    if len(result) > 1:
        raise ValueError("Multiple releases exist for the same commit tag")
    return result[0] if result else None


def verified_release(release, commit, tag, assets, *, complete=True):
    if release["tag_name"] != tag or release["target_commitish"] != commit:
        raise ValueError("Existing release targets a different tag or commit")
    found = set()
    for asset in release["assets"]:
        name = asset["name"]
        expected = assets.get(name)
        if (not expected or name in found or asset["size"] != expected["bytes"]
                or asset["state"] != "uploaded" or asset.get("digest") != "sha256:" + expected["sha256"]):
            raise ValueError(f"Uploaded asset does not match the tested candidate: {name}")
        found.add(name)
    missing = assets.keys() - found
    if complete and missing:
        raise ValueError("Release is missing one or more verified Windows ZIPs")
    return missing


def verify_tag(repo, tag, commit, *, required=False):
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", f"https://github.com/{repo}.git",
         f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], text=True)
    refs = dict(line.split()[::-1] for line in output.splitlines())
    oid = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")
    if (required and oid is None) or (oid is not None and oid != commit):
        raise ValueError("Existing release tag is missing or resolves to a different commit")


def publish(repo, commit, folder, assets):
    if repo != REPOSITORY:
        raise ValueError("Unexpected publication repository")
    require_main_push(commit)
    number = merged_pull_request(commit)
    if number is None or str(number) != os.environ.get("MERGED_PULL_REQUEST"):
        raise ValueError("Publication requires the exact merged main pull request identified by CI")

    comparison = json.loads(gh("api", f"repos/{repo}/compare/{commit}...main"))
    if (comparison.get("status") not in ("identical", "ahead")
            or comparison.get("merge_base_commit", {}).get("sha") != commit):
        raise ValueError("The exact merge commit must be on main")
    tag = f"windows-{commit}"
    verify_tag(repo, tag, commit)
    release = release_record(repo, tag)
    if release is None:
        run = os.environ["GITHUB_RUN_ID"]
        gh("release", "create", tag, "-R", repo, "--draft", "--target", commit,
           "--title", f"MugglesWand Console Windows ({commit[:12]})",
           "--notes", f"Windows x64 Console for [commit {commit}](https://github.com/{repo}/commit/{commit}) "
           f"([PR #{number}](https://github.com/{repo}/pull/{number}), "
           f"[software CI and packaging](https://github.com/{repo}/actions/runs/{run})). "
           f"Download {ARCHIVE} and open "
           "MugglesWand-Console.exe. The first training downloads the matching CPU component. "
           "Later training can run offline. The x64 Visual C++ runtime is installed separately.\n\n"
           + "\n".join(f"- {name} ({asset['bytes']:,} bytes), SHA-256 `{asset['sha256']}`"
                        for name, asset in assets.items())
           + "\n\nSoftware validation covers opening the Console, first-time training preparation, "
           "offline CPU training, model protocol loopback and companion firmware host integration. "
           "Physical hardware is unverified.")
        release = release_record(repo, tag)
    if release is None or release["tag_name"] != tag or release["target_commitish"] != commit:
        raise ValueError("Could not verify the exact draft release")
    missing = verified_release(release, commit, tag, assets, complete=not release["draft"])
    if missing:
        for name in sorted(missing):
            gh("release", "upload", tag, str(folder / name), "-R", repo)
        release = release_record(repo, tag)
    verified_release(release, commit, tag, assets)
    verify_tag(repo, tag, commit, required=not release["draft"])
    if release["draft"]:
        gh("api", "--method", "PATCH", f"repos/{repo}/releases/{release['id']}", "-F", "draft=false")
        release = release_record(repo, tag)
        verified_release(release, commit, tag, assets)
        if release["draft"]:
            raise ValueError("Publication did not complete")
        verify_tag(repo, tag, commit, required=True)
    print(f"Verified public release: {release['html_url']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    try:
        assets = validated_candidate(args.candidate, args.commit)
        verify_acceptance()
        if args.publish:
            publish(os.environ["GITHUB_REPOSITORY"], args.commit, args.candidate, assets)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Windows release blocked: {error}\n")
