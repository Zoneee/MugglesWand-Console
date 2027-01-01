"""Exercise the release recovery state transitions and trusted Actions boundary."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.integration.test_release_version import ALPHA, ANCHOR, NEW, NEXT, record

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "release"))
import publish_windows as publisher
import resume_windows as recovery

LAST = "c" * 40
REPOSITORY = recovery.REPOSITORY
NOW = "2027-01-01T09:00:00Z"
MAIN_ENV = dict(GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY=REPOSITORY, GITHUB_SHA=LAST,
                GITHUB_WORKFLOW_REF=f"{REPOSITORY}/{recovery.WORKFLOW}@refs/heads/main")


def run(commit, run_id, *, event="push", status="completed", conclusion="success", attempt=1):
    return dict(head_sha=commit, id=run_id, path=recovery.WORKFLOW, status=status, conclusion=conclusion,
                run_attempt=attempt, head_branch="main", event=event, created_at=NOW,
                repository={"full_name": REPOSITORY}, head_repository={"full_name": REPOSITORY})


def source_jobs(*, waiting=True):
    states = {
        "merged-main": "success", "release-version": "success",
        "tests (ubuntu-latest)": "success", "tests (windows-2025)": "success",
        "windows-zip": "skipped", "publish": "skipped",
    }
    steps = {
        "release-version": "Record predecessor wait",
        "tests (ubuntu-latest)": "Run xvfb-run -a python -m unittest -v tests.gui.alpha_regression",
        "tests (windows-2025)": "Run python -m unittest -v tests.gui.alpha_regression",
    }
    jobs = {key: dict(conclusion=value) for key, value in states.items()}
    for job, step in steps.items():
        jobs[job]["steps"] = [dict(name=step, conclusion="success")]
    if not waiting:
        jobs["release-version"]["steps"][0]["conclusion"] = "skipped"
    return jobs


class RecoveryTests(unittest.TestCase):
    def test_actual_job_proof_requires_both_alpha_checks_true_defer_and_latest_attempt(self):
        source = recovery.Source(NEXT, 22, 1)
        origin = run(NEXT, 22)
        jobs = source_jobs()
        for broken, outcome in ((None, True), ("tests (windows-2025)", False),
                                ("tests (ubuntu-latest)", False), ("release-version", False)):
            current = source_jobs()
            if broken:
                current[broken]["steps"][0]["conclusion"] = "skipped"
            with (self.subTest(broken=broken), patch.object(recovery, "completed_jobs", return_value=current),
                  patch.object(recovery, "source_run", return_value=origin)):
                self.assertIs(recovery.deferred_source(source, origin), outcome)
        with (patch.object(recovery, "completed_jobs", return_value=jobs),
              patch.object(recovery, "source_run", return_value=run(NEXT, 22, attempt=2))):
            self.assertFalse(recovery.deferred_source(source, origin))

    def test_dispatch_refuses_untrusted_sender_branch_and_original_run(self):
        trusted = {"action": recovery.EVENT, "repository": {"full_name": REPOSITORY},
                   "sender": {"login": "github-actions[bot]", "type": "Bot"},
                   "client_payload": {"commit": NEXT, "run_id": 22, "attempt": 1}}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "event.json"
            for event, chain, succeeds in (
                (trusted, [LAST, NEXT, ANCHOR], True),
                (dict(trusted, sender={"login": "outside", "type": "User"}), [NEXT], False),
                (dict(trusted, repository={"full_name": "fork/Console"}), [NEXT], False),
                (dict(trusted, action="other"), [NEXT], False),
                (trusted, [LAST, ANCHOR], False),
            ):
                path.write_text(json.dumps(event))
                with (self.subTest(event=event, chain=chain),
                      patch.dict(os.environ, **MAIN_ENV, GITHUB_EVENT_NAME="repository_dispatch",
                                 GITHUB_EVENT_PATH=str(path)),
                      patch.object(recovery, "git", return_value="\n".join(chain)),
                      patch.object(recovery, "source_run", return_value=run(NEXT, 22)),
                      patch.object(recovery, "deferred_source", return_value=True)):
                    if succeeds:
                        self.assertEqual(recovery.require_resume_source(NEXT), recovery.Source(NEXT, 22, 1))
                        with self.assertRaisesRegex(ValueError, "different candidate"):
                            recovery.require_resume_source(LAST)
                    else:
                        with self.assertRaises(ValueError):
                            recovery.require_resume_source()

        for foreign in (dict(run(NEXT, 22), event="pull_request"),
                        dict(run(NEXT, 22), head_repository={"full_name": "fork/Console"}),
                        dict(run(NEXT, 22), path=".github/workflows/other.yml")):
            with patch.object(recovery, "action_rows", return_value=[foreign]):
                with self.assertRaisesRegex(ValueError, "Unconfirmed upstream"):
                    recovery.source_run(NEXT)

    def test_neighboring_completions_recheck_after_late_tests_and_dedupe_attempts(self):
        chain = [LAST, NEXT, NEW, ANCHOR]
        history = [record(ALPHA + "1", ANCHOR)]  # historical long tag
        upstream = {
            NEW: run(NEW, 11, status="in_progress", conclusion=None),
            NEXT: run(NEXT, 22, status="in_progress", conclusion=None),
            LAST: run(LAST, 33),
        }
        event = dict(action="completed", repository={"full_name": REPOSITORY},
                     workflow_run=run(ANCHOR, 10))
        requested = []

        def tag_refs(_repo, *_names):
            return {f"refs/tags/{item['tag_name']}": item["target_commitish"] for item in history}

        def dispatch(*_, **kwargs):
            payload = json.loads(kwargs["input"])["client_payload"]
            requested.append(recovery.Source(**payload))

        def dispatch_list(source, _since):
            return [dict(run(LAST, index + 60, event="repository_dispatch", status="in_progress"),
                         display_title=item.title)
                    for index, item in enumerate(requested) if source == item]

        with (patch.dict(os.environ, **MAIN_ENV), patch.object(recovery, "main_event", return_value=event),
              patch.object(recovery, "action_read", side_effect=lambda _: event["workflow_run"]),
              patch.object(recovery, "git", return_value=LAST) as git,
              patch.object(recovery, "merged_pull_request", return_value=45),
              patch.object(publisher, "merged_pull_request", return_value=45),
              patch.object(recovery, "source_run", side_effect=upstream.get),
              patch.object(recovery, "completed_jobs", return_value=source_jobs()),
              patch.object(recovery, "release_records", side_effect=lambda _: history.copy()),
              patch.object(publisher, "remote_tag_refs", side_effect=tag_refs),
              patch.object(recovery, "matching_dispatches", side_effect=dispatch_list),
              patch.object(recovery.subprocess, "run", side_effect=dispatch)):
            git.side_effect = lambda *args: LAST if args[0] == "rev-parse" else "\n".join(chain)

            recovery.reconcile()  # NEW is still running, even though LAST's checks finished.
            upstream[NEW] = run(NEW, 11, conclusion="failure")
            event["workflow_run"] = upstream[NEW]
            recovery.reconcile()
            self.assertEqual(requested, [])
            upstream[NEW] = run(NEW, 11, attempt=2)
            event["workflow_run"] = upstream[NEW]
            recovery.reconcile()
            recovery.reconcile()  # Repeat delivery of the same completion.
            self.assertEqual(requested, [recovery.Source(NEW, 11, 2)])

            history.append(record(ALPHA + "2", NEW, short=True))
            event["workflow_run"] = run(LAST, 61, event="repository_dispatch")
            recovery.reconcile()  # NEXT's source tests are late.
            self.assertEqual(len(requested), 1)
            upstream[NEXT] = run(NEXT, 22)
            event["workflow_run"] = upstream[NEXT]
            recovery.reconcile()
            self.assertEqual(requested[-1], recovery.Source(NEXT, 22, 1))

            history.append(record(ALPHA + "3", NEXT, short=True))
            event["workflow_run"] = run(LAST, 62, event="repository_dispatch")
            recovery.reconcile()
            recovery.reconcile()
            self.assertEqual(requested, [recovery.Source(NEW, 11, 2), recovery.Source(NEXT, 22, 1),
                                         recovery.Source(LAST, 33, 1)])

    def test_failed_cancelled_or_unknown_resume_does_not_loop(self):
        source = recovery.Source(NEXT, 22, 1)
        for status, conclusion, waiting, expected in (
            ("in_progress", None, True, True), ("completed", "failure", True, True),
            ("completed", "cancelled", True, True), ("completed", "success", False, True),
            ("completed", "success", True, False),
        ):
            rows = [run(LAST, 58, event="repository_dispatch", status=status, conclusion=conclusion)]
            with (self.subTest(status=status, conclusion=conclusion, waiting=waiting),
                  patch.object(recovery, "source_run", return_value=run(NEXT, 22)),
                  patch.object(recovery, "matching_dispatches", return_value=rows),
                  patch.object(recovery, "completed_jobs", return_value=source_jobs(waiting=waiting))):
                self.assertIs(recovery.dispatched(source, NOW), expected)
                self.assertIs(recovery.duplicate_recovery(source, 59), expected)
                self.assertFalse(recovery.duplicate_recovery(source, 58))

    def test_completion_signal_from_pr_or_fork_cannot_read_or_dispatch(self):
        for signal in (run(NEXT, 22, event="pull_request"),
                       dict(run(NEXT, 22), head_repository={"full_name": "fork/Console"})):
            event = dict(action="completed", workflow_run=signal)
            with (self.subTest(signal=signal), patch.object(recovery, "main_event", return_value=event),
                  patch.object(recovery, "action_read") as api,
                  patch.object(recovery.subprocess, "run") as dispatch):
                with self.assertRaisesRegex(ValueError, "Untrusted workflow completion"):
                    recovery.reconcile()
                api.assert_not_called()
                dispatch.assert_not_called()

    def test_published_recovery_never_allocates_or_builds_again(self):
        history = [record(ALPHA + "3", NEXT, short=True)]
        with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch", MERGED_PULL_REQUEST="45"),
              patch.object(recovery, "require_resume_source"),
              patch.object(publisher, "git", return_value=NEXT),
              patch.object(publisher, "merged_pull_request", return_value=45),
              patch.object(publisher, "release_records", return_value=history),
              patch.object(publisher, "select_version") as allocate):
            self.assertIsNone(publisher.allocate_version(REPOSITORY, NEXT))
        allocate.assert_not_called()
