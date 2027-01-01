"""Read-only identity shared by Console, diagnostics and Windows packaging."""

from dataclasses import dataclass
from datetime import date
from functools import cache
import json
import re

from console.storage.paths import BUNDLE

# First version of the source series. The Windows freezer supplies the
# allocated version before the application reads its bundle manifest.
VERSION = "5.0.0-alpha.1"
BUNDLE_MANIFEST = "BUNDLE.json"
WINDOWS_PLATFORM = "windows-x64"
_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
                      r"(?:-(alpha|beta|rc)\.(0|[1-9][0-9]*))?")
_STAGE = {"alpha": 0, "beta": 10000, "rc": 20000}


def version_order(version: str) -> tuple[int, int, int, int]:
    """Order the supported release stages and fit the four Windows version words."""
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise ValueError(f"Invalid Console version: {version}")
    major, minor, patch, stage, number = match.groups()
    core = tuple(map(int, (major, minor, patch)))
    if max(core) > 65535 or (number is not None and int(number) > 9999):
        raise ValueError(f"Console version exceeds Windows version fields: {version}")
    return *core, _STAGE[stage] + int(number) if stage else 65535


def version_series(version: str) -> tuple:
    major, minor, patch, _ = version_order(version)
    stage = version.partition("-")[2].partition(".")[0]
    return (major, minor, patch, stage) if stage else (major, minor)


@dataclass(frozen=True)
class BuildInfo:
    version: str
    build_date: str | None = None
    commit: str | None = None

    def __post_init__(self):
        version_order(self.version)
        if self.commit is None and self.build_date is None:
            return
        if (not isinstance(self.commit, str) or not re.fullmatch(r"[0-9a-f]{40}", self.commit)
                or not isinstance(self.build_date, str)
                or date.fromisoformat(self.build_date).isoformat() != self.build_date):
            raise ValueError("Invalid Console build date or commit")

    @property
    def prerelease(self) -> bool:
        return "-" in self.version

    @property
    def short_commit(self) -> str | None:
        return self.commit[:12] if self.commit else None

    @property
    def build_id(self) -> str | None:
        if self.commit is None:
            return None
        return f"{self.version}+{self.build_date.replace('-', '')}.g{self.short_commit}"

    @property
    def display(self) -> str:
        return self.build_id or f"{self.version}（源码）"

    @property
    def release_tag(self) -> str:
        if self.build_id is None:
            raise ValueError("A packaged build is required to identify a release")
        return f"v{self.version}"

    @property
    def historical_tag(self) -> str:
        if self.build_id is None:
            raise ValueError("A packaged build is required to identify a release")
        return "v" + self.build_id.removesuffix(self.short_commit) + self.commit

    @property
    def release_title(self) -> str:
        return f"MugglesWand Console {self.version}"

    @property
    def about_text(self) -> str:
        lines = [f"Console 版本：{self.version}"]
        if self.commit:
            lines.extend((f"构建日期（UTC）：{self.build_date}", f"Console 提交：{self.commit}"))
        return "\n".join(lines)

    def archive(self, product: str, *, historical=False) -> str:
        if self.build_id is None:
            raise ValueError("A packaged build is required to name a ZIP")
        if historical:
            return f"MugglesWand-{product}-v{self.build_id.replace('+', '-')}-windows-x64.zip"
        return f"MugglesWand-{product}-{self.version}.zip"

    def as_dict(self) -> dict:
        return dict(version=self.version, build_date=self.build_date, commit=self.commit,
                    short_commit=self.short_commit, build_id=self.build_id, prerelease=self.prerelease)

    @classmethod
    def from_dict(cls, data: dict) -> "BuildInfo":
        if not isinstance(data, dict):
            raise ValueError("Invalid Console build information")
        info = cls(data.get("version", ""), data.get("build_date"), data.get("commit"))
        if type(data.get("prerelease")) is not bool or data != info.as_dict():
            raise ValueError("Inconsistent Console build information")
        return info


@cache
def get_build_info() -> BuildInfo:
    if BUNDLE is None:
        return BuildInfo(VERSION)
    manifest = json.loads((BUNDLE / BUNDLE_MANIFEST).read_bytes())
    info = BuildInfo.from_dict(manifest.get("console_build"))
    if info.version != VERSION or not info.build_id or manifest.get("console_commit") != info.commit:
        raise ValueError("Console build information does not match the packaged application")
    return info
