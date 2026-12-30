"""Separate on-disk rotation for automatic reports, using the feedback ZIP format."""
import json
from uuid import uuid4

from console.diagnostics.feedback import FeedbackStore, _RECORD, clean_description
from console.storage.io import atomic_write, file_lock, sorted_json_bytes

MAX_REPORTS = 8
MAX_REPORT_BYTES = 256 * 1024
_DESCRIPTION_RESERVE = 16 * 1024


class HangReportStore(FeedbackStore):
    def _lock(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        return file_lock(self.directory / "hang.lock", exclusive=True, blocking=False)

    def _paths(self):
        return [path for path in self.directory.glob("*.json") if _RECORD.fullmatch(path.stem)]

    def _capture_order(self, path):
        try:
            return self._read(path.stem)["created"]
        except (KeyError, OSError, ValueError):
            return ""

    def _read(self, record_id):
        with self._path(record_id).open("rb") as source:
            content = source.read(MAX_REPORT_BYTES + 1)
        if len(content) > MAX_REPORT_BYTES:
            raise ValueError("自动诊断超过容量限制")
        row = json.loads(content)
        if (not isinstance(row, dict) or row.get("id") != record_id or row.get("kind") != "hang"
                or not isinstance(row.get("logs"), dict)):
            raise ValueError("无法识别自动诊断格式")
        return row

    def has_reports(self):
        return bool(self._paths())

    def records(self):
        if not self.directory.is_dir():
            return []
        with self._lock():
            paths = sorted(self._paths(), key=lambda path: path.stat().st_mtime_ns)[-MAX_REPORTS:]
            rows = []
            for path in paths:
                try:
                    rows.append(self._read(path.stem))
                except (OSError, ValueError):
                    continue
        return sorted(rows, key=lambda row: (row["created"], row["id"]))

    def save_report(self, report):
        record_id = uuid4().hex
        row = dict(schema=1, id=record_id, kind="hang", description="", created=report["created"],
                   trigger="自动卡顿诊断", context={"page": report["page"]}, window="自动卡顿诊断",
                   screenshot="unavailable", png=None, logs=report)
        content = sorted_json_bytes(row)
        if len(content) > MAX_REPORT_BYTES - _DESCRIPTION_RESERVE:
            raise ValueError("自动诊断超过容量限制")
        with self._lock():
            # The lock is unique to auto diagnostics, including across Console
            # processes. It protects rotation and cleanup after a killed writer.
            for temporary in self.directory.glob(".commit-*"):
                temporary.unlink(missing_ok=True)
            paths = sorted(self._paths(), key=self._capture_order)
            for oldest in paths[:max(0, len(paths) - MAX_REPORTS + 1)]:
                oldest.unlink(missing_ok=True)
            atomic_write(self._path(record_id), content)
        return row

    def describe(self, record_id, description, redact_known=None):
        # Preserve the same size bound after descriptions and keep rotation
        # based on capture time instead of the date of a user edit.
        safe = clean_description(description, redact_known)
        with self._lock():
            row = self._read(record_id)
            row["description"] = safe
            atomic_write(self._path(record_id), sorted_json_bytes(row))
        return safe
