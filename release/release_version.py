"""Allocate Console release versions from published records, in main order."""

import re
from dataclasses import dataclass
from datetime import date

from build_windows import CONSOLE_VERSION
from console.build_info import BuildInfo, version_order, version_series

BUILD_TAG = re.compile(r"v([^+]+)\+([0-9]{8})\.g([0-9a-f]{40})")
SHORT_TAG = re.compile(r"v([0-9]+\.[0-9]+\.[0-9]+(?:-(?:alpha|beta|rc)\.[0-9]+)?)")
LEGACY_TAG = re.compile(r"windows-([0-9a-f]{40})")

# Item 89, owner decision e1618. Keep these exceptions bound to the exact
# already-merged commits and their original upstream main runs.
FAILED_RELEASE_RUNS = {
    "ebd88f91693493366592b463cf61f47139279677": 53104447101,  # PR #40
    "75b79e8e0d40d697e1da00dca896e9d7f8642cbb": 53104492445,  # PR #39
    "2e06cf9d8f67a05741ecb21ca8f4aa8397255831": 53107644033,  # PR #43
}


@dataclass(frozen=True)
class ReleaseIdentity:
    version: str
    commit: str
    tag: str
    draft: bool
    short: bool


def release_build(record):
    tag = record.get("tag_name")
    if not isinstance(tag, str):
        return None
    target = record.get("target_commitish")
    draft = record.get("draft")
    if match := BUILD_TAG.fullmatch(tag):
        version, day, commit = match.groups()
        info = BuildInfo(version, date.fromisoformat(day).isoformat(), commit)
        if info.historical_tag != tag or commit != target:
            raise ValueError(f"Inconsistent Console release record: {tag}")
        short = False
    elif match := SHORT_TAG.fullmatch(tag):
        version = match[1]
        version_order(version)
        commit = target
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"Short Console release tag lacks a full target commit: {tag}")
        short = True
    else:
        return None
    if ("-" in version) is not record.get("prerelease") or type(draft) is not bool:
        raise ValueError(f"Inconsistent Console release record: {tag}")
    return ReleaseIdentity(version, commit, tag, draft, short)


def published_tags(records):
    """Map released commits to tags, including the pre-5.0 commit-only tags."""
    tags = {}
    for record in records:
        if record.get("draft") is not False:
            continue
        if info := release_build(record):
            tags[info.commit] = info.tag
        elif isinstance(tag := record.get("tag_name"), str) and (match := LEGACY_TAG.fullmatch(tag)):
            if record.get("target_commitish") == match[1]:
                tags.setdefault(match[1], tag)
    return tags


def next_version(published, seed):
    if not published:
        return seed
    highest = max(published, key=version_order)
    major, minor, patch, _ = version_order(highest)
    if "-" in highest:
        stem, number = highest.rsplit(".", 1)
        version = f"{stem}.{int(number) + 1}"
    else:
        version = f"{major}.{minor}.{patch + 1}"
    version_order(version)
    return max((seed, version), key=version_order)


def select_version(records, commit, seed=CONSOLE_VERSION):
    builds = [info for record in records if (info := release_build(record))]
    short_tags = [info.tag for info in builds if info.short]
    if len(set(short_tags)) != len(short_tags):
        raise ValueError("Multiple releases claim the same short Console tag")
    own = [info for info in builds if info.commit == commit]
    if len(own) > 1:
        raise ValueError(f"Multiple release versions exist for Console commit {commit}")
    series = version_series(seed)
    if own:
        [info] = own
        if version_series(info.version) != series:
            raise ValueError(f"Existing release has a different version series: {info.tag}")
        if not info.draft:
            return info.version

    published = [info.version for info in builds if not info.draft and version_series(info.version) == series]
    version = next_version(published, seed)
    if own and own[0].version != version:
        raise ValueError(f"Existing draft disagrees with the next version {version}: {own[0].tag}")
    if any(info.version == version and info.commit != commit for info in builds):
        raise ValueError(f"Version {version} is already assigned to a different Console commit")
    return version


def predecessor(commits, published, is_merge, failed_exception):
    """Find the immediate preceding release-eligible commit on main."""
    for commit in commits:
        if commit in published:
            return commit
        if commit in FAILED_RELEASE_RUNS:
            if failed_exception(commit, FAILED_RELEASE_RUNS[commit]):
                continue
            return commit
        if is_merge(commit):
            return commit
    return None
