"""Verify the tested ZIP, then publish a single asset on a commit-specific release."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
from zipfile import ZipFile

from build_windows import (ARCHIVE, MAX_BYTES, PACKAGE_LAYOUT, RELEASE, git, is_digest,
                           package_fingerprint, read, sha, validate_package_members)


def validated_candidate(folder, commit):
    if not is_digest(commit, 40) or git("rev-parse", "HEAD") != commit:
        raise ValueError("Release commit differs from the checked-out candidate")
    zip_path = folder / ARCHIVE
    receipt = read(folder / "verified-windows.json")
    size = zip_path.stat().st_size
    digest = sha(zip_path)
    if (not 0 < size < MAX_BYTES or size != receipt.get("bytes")
            or digest != receipt.get("zip_sha256")
            or receipt.get("console_commit") != commit
            or receipt.get("gui") != "passed"
            or receipt.get("package_layout") != PACKAGE_LAYOUT
            or receipt.get("offline_training") != "passed"
            or receipt.get("model_protocol") != "passed"
            or receipt.get("protocol_evidence", {}).get("model_install_version") != 1
            or not is_digest(receipt.get("model_bundle_sha256"))):
        raise ValueError("Windows ZIP size, digest, revision, or offline validation receipt does not match")
    with ZipFile(zip_path) as bundle:
        provenance = json.loads(bundle.read("BUNDLE.json"))
        validate_package_members(bundle.namelist())
    if provenance.get("test_only"):
        raise ValueError("An internal rehearsal ZIP cannot be published")
    fingerprint = package_fingerprint()
    if (provenance.get("console_commit") != commit
            or receipt.get("package_fingerprint") != fingerprint
            or provenance.get("package_fingerprint") != fingerprint
            or provenance.get("layout") != PACKAGE_LAYOUT
            or "firmware" in provenance or "platformio" in provenance):
        raise ValueError("ZIP provenance differs from the Windows receipt or source checkout")
    return zip_path, size, digest, fingerprint


def verify_acceptance(fingerprint, zip_sha256):
    path = RELEASE / "windows-acceptance.json"
    if not path.is_file():
        raise ValueError("Missing clean Windows and real-wand release acceptance record")
    evidence = read(path)
    steps = ("clean_windows", "internet_disconnected_lan_available", "capture_and_cpu_training",
             "separate_base_firmware_ota_and_identity_readback", "model_install_v1_and_active_digest_readback",
             "console_closed_pc_disconnected_wand_rebooted", "unseen_gestures_with_wand_feedback")
    if (evidence.get("package_fingerprint") != fingerprint
            or evidence.get("tested_zip_sha256") != zip_sha256
            or not is_digest(evidence.get("firmware_commit"), 40)
            or not is_digest(evidence.get("standalone_firmware_sha256"))
            or not all(evidence.get(key) is True for key in steps)
            or not all(isinstance(evidence.get(key), str) and evidence[key].strip()
                       for key in ("accepted_by", "accepted_at", "evidence"))):
        raise ValueError("Clean Windows or real-wand acceptance is incomplete or for different build inputs")
    firmware = evidence["firmware_commit"]
    comparison = json.loads(gh("api", f"repos/zou-shui/MugglesWand-src/compare/{firmware}...main"))
    if comparison.get("status") not in ("identical", "ahead") or comparison.get("merge_base_commit", {}).get("sha") != firmware:
        raise ValueError("Accepted base firmware commit is not on the official firmware main branch")


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True, encoding="utf-8")


def release_record(repo, tag):
    records = gh("api", "--paginate", f"repos/{repo}/releases?per_page=100",
                 "--jq", f'.[] | select(.tag_name == "{tag}")')
    result = [json.loads(line) for line in records.splitlines()]
    if len(result) > 1:
        raise ValueError("Multiple releases exist for the same commit tag")
    return result[0] if result else None


def verified_release(release, commit, tag, size, digest):
    if release["tag_name"] != tag or release["target_commitish"] != commit:
        raise ValueError("Existing release targets a different tag or commit")
    assets = release["assets"]
    if len(assets) != 1:
        raise ValueError("The release must contain the one verified Windows ZIP")
    asset = assets[0]
    if (asset["name"] != ARCHIVE or asset["size"] != size or asset["state"] != "uploaded"
            or asset.get("digest") != "sha256:" + digest):
        raise ValueError("Uploaded asset size, digest or state did not match the verified Windows ZIP")


def verify_tag(repo, tag, commit, *, required=False):
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", f"https://github.com/{repo}.git",
         f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], text=True)
    refs = dict(line.split()[::-1] for line in output.splitlines())
    oid = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")
    if (required and oid is None) or (oid is not None and oid != commit):
        raise ValueError("Existing release tag is missing or resolves to a different commit")


def publish(repo, commit, zip_path, size, digest):
    if repo != "Zoneee/MugglesWand-Console":
        raise ValueError("Unexpected publication repository")
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request_target":
        raise ValueError("Publication requires a merged pull request event")
    event = read(Path(os.environ["GITHUB_EVENT_PATH"]))
    pr = event["pull_request"]
    if (event["action"] != "closed" or pr["merged"] is not True
            or pr["base"]["ref"] != "main" or pr["base"]["repo"]["full_name"] != repo
            or pr["merge_commit_sha"] != commit):
        raise ValueError("This is not the exact merged main commit")

    tag = f"windows-{commit}"
    verify_tag(repo, tag, commit)
    release = release_record(repo, tag)
    if release is None:
        gh("release", "create", tag, "-R", repo, "--draft", "--target", commit,
           "--title", f"MugglesWand Console Windows ({commit[:12]})",
           "--notes", f"Windows x64 offline Console build for commit {commit}.\n\nSHA-256: `{digest}`")
        release = release_record(repo, tag)
    if release is None or release["tag_name"] != tag or release["target_commitish"] != commit:
        raise ValueError("Could not verify the exact draft release")
    if release["draft"] and not release["assets"]:
        gh("release", "upload", tag, str(zip_path), "-R", repo)
        release = release_record(repo, tag)
    verified_release(release, commit, tag, size, digest)
    verify_tag(repo, tag, commit, required=not release["draft"])
    if release["draft"]:
        gh("api", "--method", "PATCH", f"repos/{repo}/releases/{release['id']}", "-F", "draft=false")
        release = release_record(repo, tag)
        verified_release(release, commit, tag, size, digest)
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
        zip_path, size, digest, fingerprint = validated_candidate(args.candidate, args.commit)
        verify_acceptance(fingerprint, digest)
        if args.publish:
            publish(os.environ["GITHUB_REPOSITORY"], args.commit, zip_path, size, digest)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Windows release blocked: {error}\n")
