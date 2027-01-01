"""Verify the tested pair, then publish both assets on one commit-specific release."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile

from build_windows import (BUNDLE_MANIFEST, COMPONENT, CONSOLE_VERSION, MANIFEST, MAX_BYTES, PACKAGE_LAYOUT, RELEASE,
                           TrainingAsset, asset_url, audit_package, candidate_build, git, is_digest,
                           package_fingerprint, read, sha)
from console.build_info import version_order
from merged_main import REPOSITORY, merged_pull_request, require_main_push
from release_version import predecessor, published_tags, select_version

WINDOWS_CHECKS = (
    "gui", "build_identity", "system_runtime", "simulated_missing_runtime", "interrupted_download",
    "bad_digest", "cancelled_download", "parallel_preparation", "first_click",
    "offline_restart", "offline_training", "offline_inference", "gui_preview", "offline_manual", "model_protocol",
)
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
RETRY_DELAYS = (2, 5, 10)
FIRMWARE_REPOSITORY = "Zoneee/MugglesWand-src"
FIRMWARE_TAG = "console-model-install-v1-f644da2"
FIRMWARE_ASSET = "firmware.bin"
WINDOWS_PROGRAMS = ("MugglesWand-Console.exe", "program/MugglesWand-Console.exe")


def verified_file_versions(info, versions):
    expected = dict(product_version=info.version, file_version=info.build_id,
                    numeric_version=list(version_order(info.version)), prerelease=info.prerelease)
    if (not isinstance(versions, dict) or set(versions) != set(WINDOWS_PROGRAMS)
            or any(not isinstance(record, dict) or type(record.get("prerelease")) is not bool
                   or record != expected for record in versions.values())):
        raise ValueError("Windows executable properties differ from the candidate build")


def validated_candidate(folder, commit, version=CONSOLE_VERSION):
    if not is_digest(commit, 40) or git("rev-parse", "HEAD") != commit:
        raise ValueError("Release commit differs from the checked-out candidate")
    info = candidate_build(commit, version)
    console_name, training_name = info.archive("Console"), info.archive("Training")
    receipt = read(folder / "verified-windows.json")
    fingerprint = package_fingerprint()
    assets = {}
    for name in (console_name, training_name):
        path = folder / name
        size, digest = path.stat().st_size, sha(path)
        if not 0 < size < MAX_BYTES or receipt.get("assets", {}).get(name) != {
                "bytes": size, "sha256": digest}:
            raise ValueError(f"Windows ZIP size or digest does not match the receipt: {name}")
        assets[name] = {"bytes": size, "sha256": digest}

    trial_finish = receipt.get("trial_finish")
    if (receipt.get("console_commit") != commit
            or receipt.get("console_build") != info.as_dict()
            or receipt.get("package_fingerprint") != fingerprint
            or receipt.get("package_layout") != PACKAGE_LAYOUT
            or set(receipt["assets"]) != set(assets)
            or any(receipt.get(check) != "passed" for check in WINDOWS_CHECKS)
            or not isinstance(trial_finish, dict)
            or not is_digest(trial_finish.get("trial_id"), 32)
            or not is_digest(trial_finish.get("session_id"), 16)
            or type(trial_finish.get("request_id")) is not int
            or not 0 < trial_finish["request_id"] <= 0xffffffff
            or receipt.get("protocol_evidence", {}).get("model_install_version") != 1
            or not is_digest(receipt.get("model_bundle_sha256"))):
        raise ValueError("Windows receipt failed release validation")
    verified_file_versions(info, receipt.get("windows_file_versions"))
    audit_package(folder / console_name)
    audit_package(folder / training_name, training=True)
    with ZipFile(folder / console_name) as console, ZipFile(folder / training_name) as training:
        provenance = json.loads(console.read(BUNDLE_MANIFEST))
        if provenance.get("test_only") is not False:
            raise ValueError("An internal rehearsal ZIP cannot be published")
        if (provenance.get("console_commit") != commit
                or provenance.get("console_build") != info.as_dict()
                or provenance.get("package_fingerprint") != fingerprint
                or provenance.get("layout") != PACKAGE_LAYOUT):
            raise ValueError("Console ZIP provenance differs from the tested checkout")
        component = json.loads(training.read(COMPONENT))
        pin = json.loads(console.read(MANIFEST))
        python = read(RELEASE / "windows-inputs.json")["python"]
        expected = TrainingAsset(commit, asset_url(commit, info), assets[training_name]["bytes"],
                                 assets[training_name]["sha256"],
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
    return info, assets


def report(message):
    print(message)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as summary:
            print(message, file=summary)


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True, encoding="utf-8", timeout=30)


class ReleaseRequestError(ValueError):
    def __init__(self, phase, evidence, *, status=None, transient=False):
        super().__init__(f"{phase}: {evidence}")
        self.status = status
        self.transient = transient


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def release_request(phase, url, *, method="GET", payload=None, archive=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    opener = build_opener(NoRedirect())

    def send(data=None):
        with opener.open(Request(url, data, headers, method=method), timeout=120 if archive else 20) as response:
            return json.load(response)

    try:
        if archive is not None:
            with archive.open("rb") as stream:
                headers["Content-Type"] = "application/zip"
                headers["Content-Length"] = str(os.fstat(stream.fileno()).st_size)
                return send(stream)
        if payload is not None:
            headers["Content-Type"] = "application/json"
            return send(json.dumps(payload).encode("utf-8"))
        return send()
    except HTTPError as error:
        status = error.code
        rate_limited = status == 403 and (
            "Retry-After" in error.headers or error.headers.get("X-RateLimit-Remaining") == "0")
        error.close()
        raise ReleaseRequestError(
            phase, f"HTTP {status}", status=status,
            transient=rate_limited or status in (408, 429, 500, 502, 503, 504)) from None
    except (OSError, HTTPException, ValueError) as error:
        raise ReleaseRequestError(phase, f"response unavailable ({type(error).__name__})",
                                  transient=True) from None


def release_records(repo):
    phase = "List Console releases"
    releases = []
    page = 1
    while True:
        records = release_request(phase, f"{API}/repos/{repo}/releases?per_page=100&page={page}")
        if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
            raise ValueError(f"{phase}: invalid release list")
        releases.extend(records)
        if len(records) < 100:
            break
        page += 1
    return releases


def release_record(repo, tag, records=None):
    records = release_records(repo) if records is None else records
    matches = [record for record in records if record.get("tag_name") == tag]
    if len(matches) > 1:
        raise ValueError("Multiple releases exist for the same commit tag")
    return matches[0] if matches else None


def allocate_version(repo, commit):
    require_main_push(commit)
    if repo != REPOSITORY or git("rev-parse", "HEAD") != commit:
        raise ValueError("Version allocation requires the upstream main checkout at the event SHA")
    number = merged_pull_request(commit)
    if number is None or str(number) != os.environ.get("MERGED_PULL_REQUEST"):
        raise ValueError("Version allocation requires the exact merged main pull request identified by CI")

    records = poll_release("Read version history", lambda: release_records(repo))
    published = published_tags(records)
    if commit in published:
        return select_version(records, commit)
    prior = predecessor(git("rev-list", "--first-parent", commit).splitlines()[1:],
                        published, merged_pull_request)
    if prior is not None and prior not in published:
        print(f"Waiting for preceding main release {prior} before allocating {commit}.", flush=True)
        deadline = time.monotonic() + 80 * 60
        while prior not in published:
            if time.monotonic() >= deadline:
                raise ValueError(f"Preceding main release {prior} is still unpublished. "
                                 "Retry this run after that release has completed.")
            time.sleep(30)
            records = poll_release("Read preceding release", lambda: release_records(repo))
            published = published_tags(records)
    if prior is not None:
        verify_tag(repo, published[prior], prior, required=True)
    return select_version(records, commit)


def rehearsal_version(commit):
    previous = candidate_build(commit)
    return select_version([{"tag_name": previous.release_tag, "target_commitish": previous.commit,
                            "prerelease": previous.prerelease, "draft": False}], None)


def poll_release(phase, lookup, ready=lambda record: True, *, retry_404=False):
    for delay in (*RETRY_DELAYS, 0):
        try:
            record = lookup()
        except ReleaseRequestError as error:
            if not delay or not (error.transient or (retry_404 and error.status == 404)):
                raise
            print(f"{error}. Retrying in {delay}s.", flush=True)
        else:
            if ready(record) or not delay:
                return record
            print(f"{phase}: awaiting readback. Retrying in {delay}s.", flush=True)
        time.sleep(delay)


def release_id(record, phase):
    value = record.get("id") if isinstance(record, dict) else None
    if type(value) is not int or value < 1:
        raise ValueError(f"{phase}: invalid release ID")
    return value


def upload_base(record, repo, id_, phase):
    template = record.get("upload_url")
    base = f"{UPLOADS}/repos/{repo}/releases/{id_}/assets"
    if template != base + "{?name,label}":
        raise ValueError(f"{phase}: unexpected upload URL for release ID {id_}")
    return template.removesuffix("{?name,label}")


def verified_release(release, info, assets, *, complete=True):
    if release.get("tag_name") != info.release_tag or release.get("target_commitish") != info.commit:
        raise ValueError("Release targets a different tag or commit")
    if release.get("name") != info.release_title or release.get("prerelease") is not info.prerelease:
        raise ValueError("Release title or prerelease state differs from the candidate build")
    if not isinstance(release.get("assets"), list):
        raise ValueError("Release has an invalid asset list")
    found = set()
    for asset in release["assets"]:
        name = asset.get("name") if isinstance(asset, dict) else None
        if not isinstance(name, str) or name not in assets or name in found:
            raise ValueError("Release contains an unexpected or duplicate asset name")
        verify_asset(asset, name, assets[name])
        found.add(name)
    missing = assets.keys() - found
    if complete and missing:
        raise ValueError("Release is missing one or more verified Windows ZIPs")
    return missing


def verify_asset(asset, name, expected):
    if (not isinstance(asset, dict) or asset.get("name") != name
            or type(asset.get("size")) is not int or asset["size"] != expected["bytes"]
            or asset.get("state") != "uploaded" or asset.get("digest") != "sha256:" + expected["sha256"]):
        raise ValueError(f"Uploaded asset does not match the tested candidate: {name}")


def verify_record(record, repo, id_, info, assets, phase, *, draft=None, complete=False):
    if release_id(record, phase) != id_:
        raise ValueError(f"{phase}: response ID does not match release ID {id_}")
    if type(record.get("draft")) is not bool or (draft is not None and record["draft"] is not draft):
        raise ValueError(f"{phase}: unexpected draft state for release ID {id_}")
    if record["draft"]:
        upload_base(record, repo, id_, phase)
    try:
        verified_release(record, info, assets, complete=complete or not record["draft"])
    except ValueError as error:
        raise ValueError(f"{phase}, release ID {id_}: {error}") from None
    return record


def read_release(repo, id_, info, assets, phase, *, draft=None, complete=False,
                 ready=lambda record: True):
    def lookup():
        record = release_request(phase, f"{API}/repos/{repo}/releases/{id_}")
        return verify_record(record, repo, id_, info, assets, phase, draft=draft, complete=complete)

    return poll_release(phase, lookup, ready, retry_404=True)


def create_draft(repo, info, assets, number):
    commit, tag = info.commit, info.release_tag
    run = os.environ["GITHUB_RUN_ID"]
    phase = f"Create draft for {tag}"
    firmware_releases = f"https://github.com/{FIRMWARE_REPOSITORY}/releases"
    body = (f"Windows x64 Console `{info.version}`, build `{info.build_id}` ({info.build_date} UTC). "
            f"[Console commit {commit}](https://github.com/{repo}/commit/{commit}) "
            f"([PR #{number}](https://github.com/{repo}/pull/{number}), "
            f"[software CI and packaging](https://github.com/{repo}/actions/runs/{run})). "
            f"Download {info.archive('Console')} and open "
            "MugglesWand-Console.exe. The first training downloads the matching CPU component. "
            "Later training can run offline. The x64 Visual C++ runtime is installed separately.\n\n"
            + "\n".join(f"- {name} ({asset['bytes']:,} bytes), SHA-256 `{asset['sha256']}`"
                        for name, asset in assets.items())
            + "\n\nSoftware validation covers opening the Console, first-time training preparation, "
              "offline CPU training and model protocol loopback. Physical hardware is unverified."
              "\n\n## 可选配套固件\n\n"
              "如果需要升级魔杖以使用个人模型上传，请下载支持 **模型安装协议 v1** 的基础固件候选 "
            f"`{FIRMWARE_TAG}`，适用于 **ESP32-S3-FH4R2**。已有兼容固件的魔杖可以直接使用模型上传。"
              "升级条件和软件验证范围见固件说明。\n\n"
            f"[下载 {FIRMWARE_ASSET}]({firmware_releases}/download/{FIRMWARE_TAG}/{FIRMWARE_ASSET}) · "
            f"[固件说明与校验值]({firmware_releases}/tag/{FIRMWARE_TAG})")
    try:
        record = release_request(phase, f"{API}/repos/{repo}/releases", method="POST", payload={
            "tag_name": tag, "target_commitish": commit, "draft": True,
            "name": info.release_title, "prerelease": info.prerelease, "body": body,
        })
    except ReleaseRequestError as error:
        if not (error.transient or error.status in (409, 422)):
            raise
        print(f"{error}. Looking for the exact tag before any further write.", flush=True)
        record = poll_release(phase, lambda: release_record(repo, tag), bool)
        if record is None:
            raise ValueError(f"{error}. Draft creation unconfirmed after discovery retries.") from None
        return release_id(record, phase), None
    id_ = release_id(record, phase)
    verify_record(record, repo, id_, info, assets, phase, draft=True)
    return id_, True


def upload_asset(repo, record, info, folder, assets, name):
    id_ = record["id"]
    phase = f"Upload {name} to release ID {id_}"
    for attempt in range(2):
        url = upload_base(record, repo, id_, phase) + "?" + urlencode({"name": name})
        error = None
        try:
            uploaded = release_request(phase, url, method="POST", archive=folder / name)
        except ReleaseRequestError as failure:
            if not (failure.transient or failure.status in (404, 409, 422)):
                raise
            error = failure
            print(f"{error}. Checking the release by ID before any further write.", flush=True)
        else:
            verify_asset(uploaded, name, assets[name])
        record = read_release(
            repo, id_, info, assets, f"Read back {name} on release ID {id_}", draft=True,
            ready=lambda result: any(asset["name"] == name for asset in result["assets"]))
        if any(asset["name"] == name for asset in record["assets"]):
            return record
        if attempt or error is None or not (error.transient or error.status == 404):
            raise ValueError(f"{error or phase}: asset is missing after readback retries")


def verify_tag(repo, tag, commit, *, required=False):
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", f"https://github.com/{repo}.git",
         f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], text=True, timeout=30)
    refs = dict(line.split()[::-1] for line in output.splitlines())
    oid = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")
    if (required and oid is None) or (oid is not None and oid != commit):
        raise ValueError("Existing release tag is missing or resolves to a different commit")


def publish(repo, info, folder, assets):
    if repo != REPOSITORY:
        raise ValueError("Unexpected publication repository")
    commit, tag = info.commit, info.release_tag
    require_main_push(commit)
    number = merged_pull_request(commit)
    if number is None or str(number) != os.environ.get("MERGED_PULL_REQUEST"):
        raise ValueError("Publication requires the exact merged main pull request identified by CI")

    comparison = json.loads(gh("api", "--hostname", "github.com", f"repos/{repo}/compare/{commit}...main"))
    if (comparison.get("status") not in ("identical", "ahead")
            or comparison.get("merge_base_commit", {}).get("sha") != commit):
        raise ValueError("The exact merge commit must be on main")
    verify_tag(repo, tag, commit)
    records = poll_release(f"Discover {tag}", lambda: release_records(repo))
    if select_version(records, commit) != info.version:
        raise ValueError("Allocated release version changed after the Windows build")
    discovered = release_record(repo, tag, records)
    if discovered is None:
        id_, expected_draft = create_draft(repo, info, assets, number)
    else:
        id_, expected_draft = release_id(discovered, f"Select release for {tag}"), None
    release = read_release(repo, id_, info, assets, f"Read {tag} by release ID {id_}", draft=expected_draft)
    print(f"Verified release ID {id_} for {tag} (draft={release['draft']}).", flush=True)
    if release["draft"]:
        for name in assets:
            if all(asset["name"] != name for asset in release["assets"]):
                release = upload_asset(repo, release, info, folder, assets, name)
        phase = f"Publish release ID {id_}"
        verify_record(release, repo, id_, info, assets, phase, draft=True, complete=True)
        verify_tag(repo, tag, commit)
        try:
            public = release_request(phase, f"{API}/repos/{repo}/releases/{id_}", method="PATCH",
                                     payload={"draft": False, "make_latest": "false" if info.prerelease else "true"})
        except ReleaseRequestError as error:
            if not error.transient:
                raise
            print(f"{error}. Checking publication by ID.", flush=True)
        else:
            verify_record(public, repo, id_, info, assets, phase, draft=False)
        release = read_release(
            repo, id_, info, assets, f"Read back publication of release ID {id_}",
            complete=True, ready=lambda record: not record["draft"])
        if release["draft"]:
            raise ValueError(f"{phase}: still a draft after readback retries")
    verify_tag(repo, tag, commit, required=True)
    url = release.get("html_url")
    if not isinstance(url, str) or unquote(url) != f"https://github.com/{repo}/releases/tag/{tag}":
        raise ValueError(f"Public release ID {id_} returned an unexpected release URL")
    return release["html_url"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version")
    parser.add_argument("--resolve-version", action="store_true",
                        help="Allocate for a verified main merge, otherwise use synthetic release history")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    try:
        if args.resolve_version:
            if args.candidate or args.publish or args.version:
                parser.error("--resolve-version only takes --commit")
            version = (allocate_version(os.environ["GITHUB_REPOSITORY"], args.commit)
                       if os.environ.get("MERGED_PULL_REQUEST") else rehearsal_version(args.commit))
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"version={version}", file=output)
            report(f"Windows candidate version: `{version}` from `{args.commit}`.")
            return
        if not args.candidate or (args.publish and not args.version):
            parser.error("Windows verification requires --candidate and publication also requires --version")
        info, assets = validated_candidate(args.candidate, args.commit, args.version or CONSOLE_VERSION)
        report(f"## Windows software acceptance passed\n\nConsole `{info.build_id}` from `{info.commit}`.\n\n"
               + "\n".join(f"- {name} ({asset['bytes']:,} bytes), SHA-256 `{asset['sha256']}`"
                            for name, asset in assets.items())
               + "\n\nModel protocol tested on loopback. Physical hardware is unverified.")
        if args.publish:
            url = publish(os.environ["GITHUB_REPOSITORY"], info, args.candidate, assets)
            report(f"Verified public release: {url}")
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Windows release blocked: {error}\n")


if __name__ == "__main__":
    main()
