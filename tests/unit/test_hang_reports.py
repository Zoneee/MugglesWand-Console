"""Automatic evidence remains bounded and contains fixed diagnostic fields only."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from console.diagnostics.hang import MAX_EVENTS, HangMonitor
from console.diagnostics.hang_reports import MAX_REPORTS, HangReportStore
from console.diagnostics.runtime_log import execute, PATHS
from console.device.device_client import DeviceError


class HangReports(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.directory = Path(temporary)
        self.store = HangReportStore(self.directory / "automatic")
        self.monitor = HangMonitor(self.store, threshold=0.15, interval=0.02)
        self.addCleanup(self.monitor.close)

    def test_bounds_privacy_and_separate_rotation(self):
        marker = "PRIVATE-X29-Key=long-canary-of-real-value"
        trace = self.monitor.begin_trial(marker, marker, origin=marker, draft_changed=True)
        for _ in range(MAX_EVENTS + 9):
            trace.mark("confirm.focus_in")
        trace.mark(marker)
        ready, release = Event(), Event()
        # Neither an external module name nor an arbitrary local/source value
        # may escape through a thread snapshot.
        def hold(private_input):
            self.assertEqual(private_input, marker)
            ready.set()
            release.wait(3)
        worker = Thread(target=hold, args=(marker,), name=marker)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(release.set)
        self.assertTrue(ready.wait(3))
        self.monitor.pulse(marker, True)
        with trace.span("confirm.show"):
            report = self.monitor.snapshot(monotonic(), self.monitor.heartbeat)
        self.assertEqual(len(report["events"]), MAX_EVENTS)
        self.assertEqual([row["node"] for row in report["pending"]], ["confirm.show"])
        self.assertEqual(report["page"], "未知")
        self.assertTrue(any(thread["role"] == "tk" for thread in report["threads"]))
        self.assertGreaterEqual(len(report["threads"]), 2)
        self.assertTrue(any(frame.get("module") == "threading" for thread in report["threads"]
                            for frame in thread["frames"]))
        start = datetime.now(timezone.utc)
        first = None
        for i in range(MAX_REPORTS + 2):
            report["created"] = (start + timedelta(seconds=i)).isoformat()
            row = self.store.save_report(report)
            first = first or row["id"]
        self.assertEqual(len(self.store.records()), MAX_REPORTS)
        self.assertFalse((self.store.directory / f"{first}.json").exists())
        self.store.describe(row["id"], f"合成说明\npassword: {marker}")
        output = self.directory / "export.zip"
        self.store.export(output, [row["id"]])
        for local in self.store.directory.glob("*.json"):
            self.assertNotIn(marker, local.read_text(encoding="utf-8"))
            self.assertNotIn(str(Path(__file__).resolve().parent), local.read_text(encoding="utf-8"))
        with ZipFile(output) as archive:
            index = json.loads(archive.read("index.json"))["records"][0]
            self.assertIsNone(index["screenshot_file"])
            self.assertEqual(index["description"], "合成说明\n〔已遮挡敏感内容〕")
            events = json.loads(archive.read(index["log_file"]))
            self.assertEqual(events["pending"], report["pending"])
            for part in archive.namelist():
                self.assertNotIn(marker.encode(), archive.read(part))
        self.store.delete([row["id"]])
        self.assertEqual(len(self.store.records()), MAX_REPORTS - 1)

    def test_write_failure_can_recover_without_duplicate_report(self):
        wrote = Event()
        saved = self.store.save_report

        def fail_once(report):
            if not wrote.is_set():
                wrote.set()
                raise OSError("private storage path should never be journaled")
            return saved(report)

        with patch.object(self.store, "save_report", side_effect=fail_once):
            self.monitor.start()
            self.assertTrue(wrote.wait(3))
            deadline = monotonic() + 3
            while monotonic() < deadline and not self.store.has_reports():
                Event().wait(0.01)
            self.assertTrue(self.store.has_reports())
            Event().wait(0.3)
            rows = self.store.records()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("private storage path", json.dumps(rows))

    def test_abrupt_process_exit_leaves_report_for_restart(self):
        program = """
import os
from pathlib import Path
import sys
from threading import Event
from time import monotonic
from console.diagnostics.hang import HangMonitor
from console.diagnostics.hang_reports import HangReportStore
store = HangReportStore(Path(sys.argv[1]))
monitor = HangMonitor(store, threshold=.16, interval=.02)
monitor.start()
trace = monitor.begin_trial('trigger', 0, origin='row', draft_changed=True)
deadline = monotonic() + 5
with trace.span('confirm.show'):
    while not store.has_reports() and monotonic() < deadline:
        Event().wait(.02)
    os._exit(17 if store.has_reports() else 18)
"""
        result = subprocess.run([sys.executable, "-c", program, str(self.store.directory)],
                                capture_output=True, check=False, timeout=8)
        self.assertEqual(result.returncode, 17, result.stderr.decode(errors="replace"))
        reopened = HangReportStore(self.store.directory)
        self.assertEqual(len(reopened.records()), 1)
        self.assertEqual(reopened.records()[0]["logs"]["pending"][0]["node"], "confirm.show")

    def test_single_request_and_nonce_readback_are_correlated_without_secrets(self):
        secret_device = "f00d78b12067"
        calls = []
        receipt = None

        class Client:
            def request(self, method, path, body=None):
                nonlocal receipt
                calls.append((method, path))
                if method == "POST":
                    receipt = dict(request_id=body["request_id"], client_token=body["client_token"],
                                   outcome="executed", trigger_id=1)
                    try:
                        raise TimeoutError("sensitive-synthetic-socket")
                    except TimeoutError as cause:
                        raise DeviceError("sensitive synthetic request") from cause
                return dict(runtime_version=1, device_id=secret_device, boot_id=9, next_request_id=21,
                            oldest=1, newest=0, capacity=64, dropped=0, bindings_revision=2,
                            uptime_ms=20, phase="idle", mode="recognition", receipt=receipt)

        trace = self.monitor.begin_trial("trigger", 0, origin="row", draft_changed=True)
        with patch("console.diagnostics.runtime_log.secrets.randbelow", return_value=421367658):
            outcome = execute(Client(), secret_device, 2, "trigger", 0, trace=trace)
        self.assertEqual(outcome["outcome"], "executed")
        self.assertEqual(calls, [("GET", "/api/runtime/status"), ("POST", PATHS["trigger"]),
                                 ("GET", "/api/runtime/status")])
        rows = list(self.monitor.events)
        self.assertEqual([row["node"] for row in rows], [
            "trial.click", "device.preflight", "device.preflight", "device.request", "device.request",
            "device.readback", "device.readback", "device.readback_matched",
        ])
        self.assertEqual(rows[3]["request_id"], 21)
        self.assertEqual(rows[4]["phase"], "timeout")
        self.assertTrue(all(row["operation"] == trace.operation_id for row in rows))
        for secret in (secret_device, "421367659", "sensitive", "client_token"):
            self.assertNotIn(secret, json.dumps(rows))
