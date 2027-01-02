"""Verify the tested pair, then publish both assets on one commit-specific release."""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from dataclasses import asdict
from email.utils import parsedate_to_datetime
from functools import cache
from hashlib import sha256
from http.client import HTTPException
import json
import os
import re
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile

from build_windows import (BUNDLE_MANIFEST, COMPONENT, MANIFEST, MAX_BYTES, PACKAGE_LAYOUT, RELEASE,
                           TrainingAsset, asset_url, audit_package, candidate_build, git, is_digest,
                           package_fingerprint, read, sha)
from console.build_info import WINDOWS_PLATFORM, version_order
from merged_main import REPOSITORY, SHA, merged_pull_request, require_main_push
from release_version import SHORT_TAG, predecessor, published_tags, release_build, select_version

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


class PublicationDeferred(ValueError):
    """A known predecessor or its unconfirmed exception blocks this build."""


def verified_file_versions(info, versions):
    expected = dict(product_version=info.version, file_version=info.version,
                    numeric_version=list(version_order(info.version)), prerelease=info.prerelease)
    if (not isinstance(versions, dict) or set(versions) != set(WINDOWS_PROGRAMS)
            or any(not isinstance(record, dict) or type(record.get("prerelease")) is not bool
                   or record != expected for record in versions.values())):
        raise ValueError("Windows executable properties differ from the candidate build")


def candidate_version_seed(commit):
    """Read the literal version declaration from the immutable candidate tree."""
    if not isinstance(commit, str) or not SHA.fullmatch(commit) or commit == "0" * 40:
        raise ValueError("Version seed requires the full candidate commit")
    try:
        source = ast.parse(git("show", f"{commit}:console/build_info.py"))
    except (SyntaxError, subprocess.SubprocessError) as error:
        raise ValueError(f"Cannot read the candidate version seed at {commit}") from error
    bindings = [node for node in ast.walk(source)
                if isinstance(node, ast.Name) and node.id == "VERSION" and isinstance(node.ctx, (ast.Store, ast.Del))]
    declarations = [node for node in source.body if isinstance(node, ast.Assign)
                    and len(node.targets) == 1 and node.targets[0] in bindings]
    other_binding = any(
        isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) in ("VERSION", "*")
        or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == "VERSION"
        or isinstance(node, ast.MatchAs) and node.name == "VERSION"
        or isinstance(node, ast.ExceptHandler) and node.name == "VERSION"
        for node in ast.walk(source)
    )
    if (len(bindings) != 1 or len(declarations) != 1 or other_binding
            or not isinstance(value := declarations[0].value, ast.Constant) or type(value.value) is not str):
        raise ValueError(f"Expected one literal VERSION declaration at {commit}")
    version_order(value.value)
    return value.value


def validated_candidate(folder, commit, version=None, *, source=None):
    # The release policy can be newer than the candidate being recovered.
    source_git = {"root": source} if source is not None else {}
    if source is not None and Path(git("rev-parse", "--show-toplevel", **source_git)).resolve() != source.resolve():
        raise ValueError("Windows package source must be its own exact checkout")
    if not is_digest(commit, 40) or git("rev-parse", "HEAD", **source_git) != commit:
        raise ValueError("Release commit differs from the checked-out candidate")
    seed = candidate_version_seed(commit)
    info = candidate_build(commit, version if version is not None else seed, seed=seed)
    console_name, training_name = info.archive("Console"), info.archive("Training")
    receipt = read(folder / "verified-windows.json")
    fingerprint = package_fingerprint(**source_git)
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
            or receipt.get("diagnostic_build") != info.as_dict()
            or receipt.get("release_tag") != info.release_tag
            or receipt.get("platform") != WINDOWS_PLATFORM
            or receipt.get("window_title") != info.release_title
            or receipt.get("about_text") != info.release_title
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
    audit_options = {"manual_source": source / "docs/user-guide.md"} if source is not None else {}
    audit_package(folder / console_name, **audit_options)
    audit_package(folder / training_name, training=True)
    with ZipFile(folder / console_name) as console, ZipFile(folder / training_name) as training:
        provenance = json.loads(console.read(BUNDLE_MANIFEST))
        if provenance.get("test_only") is not False:
            raise ValueError("An internal rehearsal ZIP cannot be published")
        if (provenance.get("console_commit") != commit
                or provenance.get("console_build") != info.as_dict()
                or provenance.get("release_tag") != info.release_tag
                or provenance.get("platform") != WINDOWS_PLATFORM
                or provenance.get("package_fingerprint") != fingerprint
                or provenance.get("layout") != PACKAGE_LAYOUT):
            raise ValueError("Console ZIP provenance differs from the tested checkout")
        component = json.loads(training.read(COMPONENT))
        pin = json.loads(console.read(MANIFEST))
        inputs = read((source / "release" if source is not None else RELEASE) / "windows-inputs.json")
        python = inputs["python"]
        expected = TrainingAsset(commit, asset_url(commit, info), assets[training_name]["bytes"],
                                 assets[training_name]["sha256"],
                                 sum(entry.file_size for entry in training.infolist()), python["version"])
        if asdict(expected) != pin or component != expected.metadata():
            raise ValueError("Training ZIP and embedded Console pin disagree")
        evidence = json.loads(training.read("licenses/training-provenance.json"))
        if evidence["python"] != python:
            raise ValueError("Training component Python provenance differs from the reviewed input")
        license_pins = inputs["wheel_licenses"]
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
    def __init__(self, phase, evidence, *, status=None, transient=False, retry_after=None):
        super().__init__(f"{phase}: {evidence}")
        self.status = status
        self.transient = transient
        self.retry_after = retry_after


def github_retry_after(headers):
    retry_after = headers.get("Retry-After")
    reset = headers.get("X-RateLimit-Reset") if headers.get("X-RateLimit-Remaining") == "0" else None
    delays = []
    try:
        if retry_after is not None:
            if retry_after.isascii() and retry_after.isdecimal():
                delays.append(int(retry_after))
            else:
                delays.append(max(0, parsedate_to_datetime(retry_after).timestamp() - time.time()))
        if reset is not None:
            delays.append(max(0, int(reset) - time.time()))
    except (TypeError, ValueError, OverflowError, OSError):
        return float("inf")  # No safe retry deadline can be inferred.
    return max(delays, default=None)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def release_request(phase, url, *, method="GET", payload=None, archive=None, authenticated=True):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if method == "GET":
        # A retry or release may have appeared since the previous gate read.
        headers["Cache-Control"] = "no-cache"
    if authenticated:
        headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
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
        retry_after = github_retry_after(error.headers) if method == "GET" else None
        error.close()
        raise ReleaseRequestError(
            phase, f"HTTP {status}", status=status, retry_after=retry_after,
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
    return bind_release_targets(repo, releases)


def bind_release_targets(repo, records):
    """Resolve short release identities against one upstream Git ref snapshot."""
    if repo != REPOSITORY:
        raise ValueError("Unexpected release history repository")
    short = {index for index, record in enumerate(records)
             if isinstance(record.get("tag_name"), str) and SHORT_TAG.fullmatch(record["tag_name"])}
    if not short:
        return records
    if len({records[index]["tag_name"] for index in short}) != len(short):
        raise ValueError("Multiple releases claim the same short Console tag")
    refs = remote_tag_refs(repo)
    bound = [dict(record, target_commitish=short_release_target(repo, record, refs)) if index in short else record
             for index, record in enumerate(records)]
    identities = [identity for record in bound if (identity := release_build(record))]
    counts = Counter(identity.commit for identity in identities)
    if any(identity.short and counts[identity.commit] > 1 for identity in identities):
        raise ValueError("Multiple Console release versions resolve to the same short-tag commit")
    return bound


def release_record(repo, tag, records=None):
    records = release_records(repo) if records is None else records
    matches = [record for record in records if record.get("tag_name") == tag]
    if len(matches) > 1:
        raise ValueError("Multiple releases exist for the same commit tag")
    return matches[0] if matches else None


def failed_main_run(repo, commit, run_id):
    from resume_windows import action_read

    base = f"{API}/repos/{repo}/actions"
    query = urlencode(dict(head_sha=commit, branch="main", event="push", per_page=100))
    runs_url = f"{base}/workflows/windows-offline.yml/runs?{query}"
    runs = action_read(runs_url)
    if not isinstance(runs, dict) or runs.get("total_count") != 1:
        return False
    rows = runs.get("workflow_runs")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    run = rows[0]
    attempt = run.get("run_attempt")
    expected = dict(id=run_id, head_sha=commit, head_branch="main", event="push",
                    status="completed", conclusion="failure")
    if any(run.get(key) != value for key, value in expected.items()) or type(attempt) is not int or attempt < 1:
        return False

    jobs = action_read(f"{base}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    if not isinstance(jobs, dict) or not isinstance(rows := jobs.get("jobs"), list):
        return False
    if jobs.get("total_count") != len(rows):
        return False
    states = {}
    for job in rows:
        if (not isinstance(job, dict) or job.get("head_sha") != commit or job.get("run_id") != run_id
                or job.get("status") != "completed" or not isinstance(name := job.get("name"), str)
                or name in states):
            return False
        states[name] = job.get("conclusion")
    tests = {states.get("tests (ubuntu-latest)"), states.get("tests (windows-2025)")}
    if (states.get("merged-main") != "success" or states.get("publish") != "skipped"
            or not tests <= {"success", "failure"} or "failure" not in tests):
        return False
    # Detect a new run or retry that started while its jobs were being read.
    return action_read(runs_url) == runs


def first_parent_ancestors(commit):
    return git("rev-list", "--first-parent", commit).splitlines()[1:]


def pending_predecessor(repo, commit, records, ancestors, is_merge):
    published = published_tags(records)

    @cache
    def tags():
        return remote_tag_refs(repo)

    for record in records:
        if (identity := release_build(record)) and identity.short:
            verify_tag_refs(tags(), identity.tag, identity.commit, required=not identity.draft)
    if commit in published:
        return None

    def failed_exception(sha, run_id):
        if any(record.get("target_commitish") == sha
               or str(record.get("tag_name", "")).endswith(sha) for record in records):
            return False
        if any(oid == sha or tag.removesuffix("^{}").endswith(sha) for tag, oid in tags().items()):
            return False
        if not failed_main_run(repo, sha, run_id):
            return False
        print(f"Passing documented unpublished failure {sha} (run {run_id}).", flush=True)
        return True

    prior = predecessor(ancestors, published, is_merge, failed_exception)
    if prior in published:
        verify_tag(repo, published[prior], prior, required=True)
        return None
    return prior


def allocate_version(repo, commit):
    require_release_source(commit)
    recovering = os.environ.get("GITHUB_EVENT_NAME") == "repository_dispatch"
    checkout = os.environ["GITHUB_SHA"] if recovering else commit
    if repo != REPOSITORY or git("rev-parse", "HEAD") != checkout:
        raise ValueError("Version allocation requires the upstream main checkout at the event SHA")
    number = merged_pull_request(commit)
    if number is None or str(number) != os.environ.get("MERGED_PULL_REQUEST"):
        raise ValueError("Version allocation requires the exact merged main pull request identified by CI")

    records = poll_release("Read version history", lambda: release_records(repo))
    if recovering and commit in published_tags(records):
        report(f"Recovery is already published for {commit}.")
        return None
    ancestors = first_parent_ancestors(commit)
    if prior := pending_predecessor(repo, commit, records, ancestors, merged_pull_request):
        from resume_windows import describe_run, source_run

        try:
            status = describe_run(source_run(prior))
        except ValueError as error:
            status = f"run unknown ({error})"
        raise PublicationDeferred(f"Deferred {commit}: preceding main release {prior} ({status}) is unpublished "
                                  "or its exception is unconfirmed. A trusted workflow completion will recheck the order.")
    version = select_version(records, commit, seed=candidate_version_seed(commit))
    if not any((identity := release_build(record)) and identity.commit == commit and not identity.short
               for record in records):
        verify_tag(repo, f"v{version}", commit)
    return version


def rehearsal_version(commit):
    seed = candidate_version_seed(commit)
    if seed.endswith("-beta.1"):
        # The first Beta rehearses an empty Beta history.
        return select_version([], None, seed=seed)
    previous = candidate_build(commit, seed, seed=seed)
    return select_version([{"tag_name": previous.historical_tag, "target_commitish": previous.commit,
                            "prerelease": previous.prerelease, "draft": False}], None, seed=seed)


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
        identity = record
        if record.get("tag_name") == info.release_tag:
            identity = dict(record, target_commitish=short_release_target(repo, record))
        verified_release(identity, info, assets, complete=complete or not record["draft"])
        body = record.get("body")
        required_lines = {console_download(repo, info), *release_evidence(info, assets)}
        if not isinstance(body, str) or not required_lines <= set(body.splitlines()):
            raise ValueError("Release description differs from the verified build or ZIPs")
    except ValueError as error:
        raise ValueError(f"{phase}, release ID {id_}: {error}") from None
    return record


def read_release(repo, id_, info, assets, phase, *, draft=None, complete=False,
                 ready=lambda record: True):
    def lookup():
        record = release_request(phase, f"{API}/repos/{repo}/releases/{id_}")
        return verify_record(record, repo, id_, info, assets, phase, draft=draft, complete=complete)

    return poll_release(phase, lookup, ready, retry_404=True)


def release_evidence(info, assets):
    return [f"Build `{info.build_id}` ({info.build_date} UTC) · Commit `{info.commit}`",
            *(f"- {name} ({asset['bytes']:,} bytes), SHA-256 `{asset['sha256']}`"
              for name, asset in assets.items())]


def verify_public_recovery(repo, record, identity):
    """Read back the paired ZIP evidence from a successfully published recovery."""
    phase = "Verify public recovery ZIPs"
    info = candidate_build(identity.commit, identity.version, seed=candidate_version_seed(identity.commit))
    names = {info.archive("Console"), info.archive("Training")}
    assets = {}
    if not isinstance(record.get("assets"), list):
        raise ValueError(f"{phase}: missing public assets")
    for asset in record["assets"]:
        name = asset.get("name") if isinstance(asset, dict) else None
        if not isinstance(name, str) or name not in names or name in assets:
            raise ValueError(f"{phase}: unexpected or duplicate asset")
        size, digest = asset.get("size"), asset.get("digest")
        if (type(size) is not int or size < 1 or not isinstance(digest, str)
                or not digest.startswith("sha256:") or not is_digest(digest.removeprefix("sha256:"))):
            raise ValueError(f"{phase}: missing size or SHA-256 for {name}")
        assets[name] = {"bytes": size, "sha256": digest.removeprefix("sha256:")}
    if assets.keys() != names:
        raise ValueError(f"{phase}: missing one or more verified Windows ZIPs")
    verify_record(record, repo, release_id(record, phase), info, assets, phase, draft=False)


def console_download(repo, info):
    archive = info.archive("Console")
    return f"[下载 {archive}](https://github.com/{repo}/releases/download/{info.release_tag}/{archive})"


def create_draft(repo, info, assets, number, *, pinned_tag):
    commit, tag = info.commit, info.release_tag
    run = os.environ["GITHUB_RUN_ID"]
    phase = f"Create draft for {tag}"
    firmware_releases = f"https://github.com/{FIRMWARE_REPOSITORY}/releases"
    build_line, *asset_lines = release_evidence(info, assets)
    body = ("## 下载 Console（Windows x64）\n\n"
            f"{console_download(repo, info)}\n\n完整解压后打开 `MugglesWand-Console.exe`。"
            "首次训练会下载配套的 CPU 组件，后续可离线训练。需要系统已安装 Visual C++ x64 运行库。\n\n"
            "<details>\n<summary>构建记录与校验值</summary>\n\n"
            f"[Console commit {commit}](https://github.com/{repo}/commit/{commit}) · "
            f"[PR #{number}](https://github.com/{repo}/pull/{number}) · "
            f"[software CI and packaging](https://github.com/{repo}/actions/runs/{run})\n\n"
            + build_line + "\n\n" + "\n".join(asset_lines)
            + "\n\nSoftware validation covers opening the Console, first-time training preparation, "
              "offline CPU training and model protocol loopback. Physical hardware is unverified."
              "\n\n</details>\n\n## 可选配套固件\n\n"
              "如果需要升级魔杖以使用个人模型上传，请下载支持 **模型安装协议 v1** 的基础固件候选 "
            f"`{FIRMWARE_TAG}`，适用于 **ESP32-S3-FH4R2**。已有兼容固件的魔杖可以直接使用模型上传。"
              "升级条件和软件验证范围见固件说明。\n\n"
            f"[下载 {FIRMWARE_ASSET}]({firmware_releases}/download/{FIRMWARE_TAG}/{FIRMWARE_ASSET}) · "
            f"[固件说明与校验值]({firmware_releases}/tag/{FIRMWARE_TAG})")
    payload = {"tag_name": tag, "draft": True,
               "name": info.release_title, "prerelease": info.prerelease, "body": body}
    # With an existing verified tag, ask GitHub only for its Release record.
    if not pinned_tag:
        payload["target_commitish"] = commit
    try:
        record = release_request(phase, f"{API}/repos/{repo}/releases", method="POST", payload=payload)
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


def remote_tag_refs(repo, *patterns):
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", f"https://github.com/{repo}.git",
         *patterns], text=True, timeout=30)
    refs = {}
    for line in output.splitlines():
        oid, ref = line.split()
        if ref in refs or not ref.startswith("refs/tags/") or not is_digest(oid, 40):
            raise ValueError("Invalid or ambiguous upstream tag ref")
        refs[ref] = oid
    return refs


def verify_tag(repo, tag, commit, *, required=False):
    refs = remote_tag_refs(repo, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    return verify_tag_refs(refs, tag, commit, required=required)


def tag_target(refs, tag):
    direct = refs.get(f"refs/tags/{tag}")
    peeled = refs.get(f"refs/tags/{tag}^{{}}")
    if ((peeled is not None and direct is None)
            or any(not is_digest(oid, 40) or oid == "0" * 40 for oid in (direct, peeled) if oid is not None)):
        raise ValueError(f"Invalid upstream ref for Console tag: {tag}")
    return peeled or direct


def verify_tag_refs(refs, tag, commit, *, required=False):
    oid = tag_target(refs, tag)
    if (required and oid is None) or (oid is not None and oid != commit):
        raise ValueError("Existing release tag is missing or resolves to a different commit")
    return oid


def is_commit_object(oid):
    try:
        return git("cat-file", "-t", oid) == "commit"
    except subprocess.CalledProcessError:
        return False


def short_release_target(repo, record, refs=None):
    tag, target = record["tag_name"], record.get("target_commitish")
    if repo != REPOSITORY or not SHORT_TAG.fullmatch(tag):
        raise ValueError("Unexpected repository or short release tag")
    if refs is None:
        refs = remote_tag_refs(repo, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    oid = tag_target(refs, tag)
    if is_digest(target, 40) and target != "0" * 40:
        # A draft may precede creation of its tag, but must declare the exact SHA.
        verify_tag_refs(refs, tag, target, required=record.get("draft") is not True)
    elif (not isinstance(target, str) or not target or re.fullmatch(r"[0-9a-fA-F]{4,}", target)
          or any(not char.isprintable() for char in target)
          or subprocess.run(["git", "check-ref-format", f"refs/heads/{target}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
          or oid is None):
        raise ValueError(f"Short Console release tag lacks a full target commit or exact ref: {tag}")
    if oid is not None and not is_commit_object(oid):
        raise ValueError(f"Console release ref does not resolve to an available commit: {tag}")
    return oid or target


def verify_publication_version(repo, info, records):
    if select_version(records, info.commit, seed=candidate_version_seed(info.commit)) != info.version:
        raise ValueError("Allocated release version changed after the Windows build")
    if any((identity := release_build(record)) and identity.commit == info.commit and not identity.short
           for record in records):
        raise ValueError("This commit already belongs to a historical Console release")
    prior = pending_predecessor(repo, info.commit, records, first_parent_ancestors(info.commit), merged_pull_request)
    if prior is not None:
        raise ValueError(f"Preceding main release {prior} is still unpublished or its exception is unconfirmed")


def require_release_source(commit):
    if os.environ.get("GITHUB_EVENT_NAME") == "repository_dispatch":
        from resume_windows import require_resume_source

        return require_resume_source(commit)
    require_main_push(commit)
    return None


def publication_preflight(repo, info):
    if repo != REPOSITORY:
        raise ValueError("Unexpected publication repository")
    commit, tag = info.commit, info.release_tag
    source = require_release_source(commit)
    number = merged_pull_request(commit)
    if number is None or str(number) != os.environ.get("MERGED_PULL_REQUEST"):
        raise ValueError("Publication requires the exact merged main pull request identified by CI")

    comparison = json.loads(gh("api", "--hostname", "github.com", f"repos/{repo}/compare/{commit}...main"))
    if (comparison.get("status") not in ("identical", "ahead")
            or comparison.get("merge_base_commit", {}).get("sha") != commit):
        raise ValueError("The exact merge commit must be on main")
    pinned_tag = verify_tag(repo, tag, commit) is not None
    records = poll_release(f"Discover {tag}", lambda: release_records(repo))
    if source is not None:
        from resume_windows import PUBLISH_READ_FAILURE_SOURCE, require_clean_publish_recovery, tag_preflight

        required = tag_preflight(commit, os.environ["GITHUB_SHA"], info.version)
        if required and not pinned_tag:
            raise ValueError("Existing release tag is missing for the historical workflow tree")
        if source == PUBLISH_READ_FAILURE_SOURCE:
            require_clean_publish_recovery(commit, records, info.version, pinned=required)
    verify_publication_version(repo, info, records)
    return source, number, pinned_tag, release_record(repo, tag, records)


def publish(repo, info, folder, assets):
    from resume_windows import EvidenceThrottled, record_recovery_throttle

    commit, tag = info.commit, info.release_tag
    try:
        source, number, pinned_tag, discovered = publication_preflight(repo, info)
    except EvidenceThrottled as error:
        record_recovery_throttle(error)
        raise
    if discovered is None:
        pinned_tag = verify_tag(repo, tag, commit, required=pinned_tag) is not None
        id_, expected_draft = create_draft(repo, info, assets, number, pinned_tag=pinned_tag)
    else:
        id_, expected_draft = release_id(discovered, f"Select release for {tag}"), None
    release = read_release(repo, id_, info, assets, f"Read {tag} by release ID {id_}", draft=expected_draft)
    print(f"Verified release ID {id_} for {tag} (draft={release['draft']}).", flush=True)
    if release["draft"]:
        if pinned_tag:
            verify_tag(repo, tag, commit, required=True)
        for name in assets:
            if all(asset["name"] != name for asset in release["assets"]):
                release = upload_asset(repo, release, info, folder, assets, name)
        phase = f"Publish release ID {id_}"
        verify_record(release, repo, id_, info, assets, phase, draft=True, complete=True)
        records = poll_release("Recheck publication order", lambda: release_records(repo))
        verify_publication_version(repo, info, records)
        if release_id(release_record(repo, tag, records), phase) != id_:
            raise ValueError("The short tag no longer identifies the same release draft")
        read_release(repo, id_, info, assets, phase, draft=True, complete=True)
        verify_tag(repo, tag, commit, required=pinned_tag)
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
    if source is not None:
        from resume_windows import signal_publication

        # The notify attempt must not change the result of the verified publication.
        try:
            signal_publication(source)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
            report(f"Public release verified; next release recheck was not confirmed: {error}")
    return release["html_url"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--source", type=Path, help="Exact checkout used to build the Windows archives")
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
            try:
                from resume_windows import EvidenceThrottled, record_recovery_throttle

                try:
                    version = (allocate_version(os.environ["GITHUB_REPOSITORY"], args.commit)
                               if os.environ.get("MERGED_PULL_REQUEST") else rehearsal_version(args.commit))
                except EvidenceThrottled as error:
                    record_recovery_throttle(error)
                    raise
            except PublicationDeferred as error:
                report(str(error))
                with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                    print("deferred=true", file=output)
                return
            if version is None:
                return
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"version={version}", file=output)
            report(f"Windows candidate version: `{version}` from `{args.commit}`.")
            return
        if not args.candidate or (args.publish and not args.version):
            parser.error("Windows verification requires --candidate and publication also requires --version")
        info, assets = validated_candidate(args.candidate, args.commit, args.version,
                                           source=args.source.resolve() if args.source else None)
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
