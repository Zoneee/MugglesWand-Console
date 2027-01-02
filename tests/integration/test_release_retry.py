"""Exercise the durable Windows rate-limit gate without a production dispatch."""
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zipfile import ZipFile

from tests.integration.test_release_recovery import LAST, NEXT, REPOSITORY, recovery, run
import release_retry as retry


class RateRetryTests(unittest.TestCase):
    source = recovery.Source(NEXT, 22, 1)

    def test_exponential_deadlines_and_independent_server_window(self):
        for started, delay in enumerate((60, 120, 240)):
            self.assertEqual(retry.retry_time(1000, 1000, started), 1000 + delay)
            self.assertEqual(retry.retry_time(1000, 2080, started), 2080)
        self.assertEqual(retry.retry_time(1080, 2080, 1), 2080)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            retry.retry_time(1000, 1000, 3)

    def test_schedule_waits_for_absolute_time_then_writes_one_reservation(self):
        origin = run(NEXT, 22)
        history = [run(LAST, 45, event="repository_dispatch", conclusion="failure")]
        rate = dict(started=0, due=2080)
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            event = folder / "event.json"
            event.write_text(json.dumps({"schedule": retry.SCHEDULE}))
            outputs = folder / "outputs"
            with (patch.dict(os.environ, GITHUB_EVENT_NAME="schedule",
                             GITHUB_REPOSITORY=REPOSITORY, GITHUB_REF="refs/heads/main",
                             GITHUB_WORKFLOW_REF=f"{REPOSITORY}/{recovery.RECHECK_WORKFLOW}@refs/heads/main",
                             GITHUB_EVENT_PATH=str(event), GITHUB_RUN_ID="67", GITHUB_RUN_ATTEMPT="1",
                             RUNNER_TEMP=temp, GITHUB_OUTPUT=str(outputs)),
                  patch.object(recovery, "trusted_main_commits", return_value=[LAST, NEXT]),
                  patch.object(recovery, "ready_source", return_value=(self.source, origin)),
                  patch.object(recovery, "publication_history", return_value=[]),
                  patch.object(recovery, "matching_dispatches", return_value=history),
                  patch.object(recovery, "retry_tag_preflight") as tags,
                  patch.object(recovery, "deferred_source", return_value=True) as gate,
                  patch.object(recovery, "recovery_rate", return_value=rate),
                  patch.object(recovery, "reservation") as reservation,
                  patch.object(recovery, "dispatch") as dispatch):
                base_time = datetime.fromisoformat(origin["created_at"]).timestamp()
                rate["due"] = base_time + 1080
                reservation.return_value = None
                with patch.object(recovery.time, "time", return_value=base_time + 1079):
                    recovery.reconcile()
                self.assertFalse(outputs.exists())
                gate.assert_not_called()
                tags.assert_not_called()
                with patch.object(recovery.time, "time", return_value=base_time + 1100):
                    recovery.reconcile()
                    plan = json.loads((folder / retry.RETRY_PLAN).read_bytes())
                    self.assertEqual(plan["ordinal"], 1)
                    self.assertEqual(plan["due"], base_time + 1080)
                    self.assertIn(retry.reservation_name(self.source, 1), outputs.read_text())
                    reservation.side_effect = lambda _source, ordinal, _commits: plan if ordinal == 1 else None
                    recovery.dispatch_reserved_retry()
                    recovery.reconcile()  # New process sees the immutable reservation.
                dispatch.assert_called_once_with(recovery.EVENT, commit=NEXT, run_id=22, attempt=1, retry=1)

    def test_restarted_process_recovers_count_and_stops_at_three(self):
        origin = run(NEXT, 22)
        later = [run(LAST, 49, event="repository_dispatch", conclusion="failure")]
        with (patch.object(recovery, "recovery_rate") as record,
              patch.object(recovery, "reservation") as reservation,
              patch.object(recovery.time, "time",
                           return_value=datetime.fromisoformat(origin["created_at"]).timestamp() + 300)):
            for started in range(4):
                record.return_value = dict(started=started, due=10000 if started < 3 else None)
                reservation.side_effect = lambda _source, ordinal, _commits: {
                    "previous_run": 45
                } if ordinal <= started else None
                plan = recovery.rate_plan(self.source, origin, later, commits=[LAST, NEXT])
                self.assertEqual(plan["ordinal"] if plan else None, started + 1 if started < 3 else None)
            reservation.side_effect = None
            reservation.return_value = None
            with self.assertRaisesRegex(ValueError, "reservation is missing"):
                recovery.rate_plan(self.source, origin, later, commits=[LAST, NEXT])
            with self.assertRaisesRegex(ValueError, "outside trusted main"):
                recovery.rate_plan(self.source, origin, later, commits=[NEXT, LAST])

    def test_rate_record_retains_real_job_identity_and_daily_budget(self):
        with TemporaryDirectory() as temp:
            output = Path(temp) / "output"
            with patch.dict(os.environ, RUNNER_TEMP=temp, GITHUB_OUTPUT=str(output),
                            GITHUB_JOB="merged-main", GITHUB_RUN_ID="49", GITHUB_RUN_ATTEMPT="1"):
                throttle = retry.EvidenceThrottled("Evidence read",
                    recovery.ReleaseRequestError("Evidence read", "HTTP 429", status=429, retry_after=1080),
                    observed=1000)
                self.assertEqual(retry.record_throttle(self.source, 1, throttle), 2080)
                record = json.loads((Path(temp) / retry.RATE_RECORD).read_bytes())
                self.assertEqual(record["source"], asdict(self.source))
                self.assertEqual((record["run_id"], record["attempt"], record["started"]), (49, 1, 1))
                self.assertIn(retry.rate_name(49, 1), output.read_text())

    def test_artifact_download_keeps_token_on_exact_api_and_checks_digest(self):
        file = BytesIO()
        with ZipFile(file, "w") as archive:
            archive.writestr(retry.RATE_RECORD, '{"status": 403}')
        raw = file.getvalue()
        url = f"{recovery.ACTIONS}/artifacts/123/zip"
        redirect = "https://productionresultssa1.blob.core.windows.net/actions/results"
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock()
        response.read.return_value = raw
        with (patch.dict(os.environ, GH_TOKEN="synthetic-runner-token"),
              patch.object(retry, "build_opener") as build):
            call_http = build.return_value.open
            call_http.side_effect = [HTTPError(url, 302, "redirect", {"Location": redirect}, None), response]
            result = retry.read_archive(url, retry.RATE_RECORD, "sha256:" + sha256(raw).hexdigest())
            self.assertEqual(result, {"status": 403})
            first, second = [call.args[0] for call in call_http.call_args_list]
            self.assertIn("Authorization", first.headers)
            self.assertNotIn("Authorization", second.headers)
            call_http.reset_mock()
            with self.assertRaisesRegex(ValueError, "Untrusted Actions artifact endpoint"):
                retry.read_archive(url.replace("api.github.com", "example.com"), retry.RATE_RECORD, "")
            call_http.assert_not_called()

    def test_expired_or_other_repository_reservation_fails_closed(self):
        name = retry.reservation_name(self.source, 2)
        row = dict(name=name, id=1, digest="sha256:" + "a" * 64, expired=False,
                   workflow_run=dict(id=2, repository_id=1503319384, head_repository_id=1503319384,
                                     head_branch="main", head_sha=LAST))
        for rows in ([row | {"expired": True}], [row, row],
                     [row | {"workflow_run": row["workflow_run"] | {"head_repository_id": 2}}]):
            with (self.subTest(rows=rows), patch.object(recovery, "action_rows", return_value=rows),
                  self.assertRaises(ValueError)):
                recovery.retry_artifact(name)

    def test_only_a_failed_preflight_with_unstarted_downstream_can_defer(self):
        phases = {name: dict(conclusion="skipped", steps=[]) for name in
                  ("merged-main", "tests", "release-version", "windows-zip", "publish", "signal-recheck")}
        phases["merged-main"] = dict(conclusion="failure", steps=[
            dict(name="Verify the completed original main checks and deferred candidate", conclusion="failure")])
        self.assertTrue(recovery.required_rate_job(phases, "merged-main"))
        self.assertFalse(recovery.required_rate_job(phases | {"publish": {"conclusion": "success"}}, "merged-main"))
