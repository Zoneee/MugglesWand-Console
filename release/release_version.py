"""Allocate Console release versions from published records, in main order."""

import re
from datetime import date

from build_windows import CONSOLE_VERSION
from console.build_info import BuildInfo, version_order, version_series

BUILD_TAG = re.compile(r"v([^+]+)\+([0-9]{8})\.g([0-9a-f]{40})")
LEGACY_TAG = re.compile(r"windows-([0-9a-f]{40})")


def release_build(record):
    tag = record.get("tag_name")
    match = BUILD_TAG.fullmatch(tag) if isinstance(tag, str) else None
    if match is None:
        return None
    version, day, commit = match.groups()
    info = BuildInfo(version, date.fromisoformat(day).isoformat(), commit)
    if (info.release_tag != tag or record.get("target_commitish") != commit
            or info.prerelease is not record.get("prerelease")
            or type(record.get("draft")) is not bool):
        raise ValueError(f"Inconsistent Console release record: {tag}")
    return info


def published_tags(records):
    """Map released commits to tags, including the pre-5.0 commit-only tags."""
    tags = {}
    for record in records:
        if record.get("draft") is not False:
            continue
        if info := release_build(record):
            tags[info.commit] = info.release_tag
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
    builds = [(info, record["draft"]) for record in records if (info := release_build(record))]
    own = [(info, draft) for info, draft in builds if info.commit == commit]
    if len(own) > 1:
        raise ValueError(f"Multiple release versions exist for Console commit {commit}")
    series = version_series(seed)
    if own:
        [(info, draft)] = own
        if version_series(info.version) != series:
            raise ValueError(f"Existing release has a different version series: {info.release_tag}")
        if not draft:
            return info.version

    published = [info.version for info, draft in builds if not draft and version_series(info.version) == series]
    version = next_version(published, seed)
    if own and own[0][0].version != version:
        raise ValueError(f"Existing draft disagrees with the next version {version}: {own[0][0].release_tag}")
    if any(info.version == version and info.commit != commit for info, _ in builds):
        raise ValueError(f"Version {version} is already assigned to a different Console commit")
    return version


def predecessor(commits, published, is_merge):
    """Find the immediate preceding release-eligible commit on main."""
    for commit in commits:
        if commit in published or is_merge(commit):
            return commit
    return None
