"""Exercise the release recovery state transitions and trusted Actions boundary."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from console.build_info import BuildInfo, version_series
from tests.integration.test_release_version import ALPHA, ANCHOR, NEW, NEXT, record

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "release"))
import publish_windows as publisher
import resume_windows as recovery

LAST = "c" * 40
FINAL = "d" * 40
REPOSITORY = recovery.REPOSITORY
NOW = "2027-01-01T09:00:00Z"
MAIN_ENV = dict(GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY=REPOSITORY, GITHUB_SHA=LAST,
                GITHUB_WORKFLOW_REF=f"{REPOSITORY}/{recovery.WORKFLOW}@refs/heads/main")


def recovery_build(commit, version, *, seed):
    if version_series(version) != version_series(seed):
        raise ValueError("Unexpected candidate version series")
    return BuildInfo(version, "2027-01-01", commit)


def public_candidate(version, commit):
    info = recovery_build(commit, version, seed=version)
    assets = {info.archive(component): {"bytes": 200, "sha256": "a" * 64}
              for component in ("Console", "Training")}
    return dict(record(version, commit, short=True), id=123, published_at=NOW, name=info.release_title,
                assets=[dict(name=name, size=asset["bytes"], digest=f"sha256:{asset['sha256']}", state="uploaded")
                        for name, asset in assets.items()],
                body="\n".join([publisher.console_download(REPOSITORY, info), *publisher.release_evidence(info, assets)]))


def run(commit, run_id, *, event="push", status="completed", conclusion="success", attempt=1):
    return dict(head_sha=commit, id=run_id, path=recovery.WORKFLOW, status=status, conclusion=conclusion,
                run_attempt=attempt, head_branch="main", event=event, created_at=NOW,
                actor={"login": "github-actions[bot]" if event == "repository_dispatch" else "developer"},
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
    def setUp(self):
        self.enterContext(patch.object(recovery, "candidate_version_seed", return_value=ALPHA + "1"))
        self.enterContext(patch.object(publisher, "candidate_version_seed", return_value=ALPHA + "1"))

    def test_public_evidence_honors_retry_after_and_keeps_plain_403_terminal(self):
        url = recovery.ACTIONS + "/runs/53153667942"
        throttled = publisher.ReleaseRequestError(
            "Evidence read", "HTTP 403", status=403, transient=True, retry_after=9)
        denied = publisher.ReleaseRequestError("Evidence read", "HTTP 403", status=403)
        unclear = publisher.ReleaseRequestError("Evidence read", "HTTP 403", status=403, transient=True)
        slow = publisher.ReleaseRequestError(
            "Evidence read", "HTTP 429", status=429, transient=True, retry_after=121)
        with (patch.object(recovery, "release_request", side_effect=[throttled, {"id": 53153667942}]) as request,
              patch.object(recovery.time, "sleep") as sleep):
            self.assertEqual(recovery.action_read(url), {"id": 53153667942})
            self.assertEqual(request.call_count, 2)
            self.assertTrue(all(call.args[1] == url and call.kwargs == {"authenticated": False}
                                for call in request.call_args_list))
            sleep.assert_called_once_with(9)
        for failure in (denied, unclear, slow):
            with (self.subTest(failure=failure), patch.object(recovery, "release_request", side_effect=failure) as api,
                  patch.object(recovery.time, "sleep") as sleep):
                with self.assertRaises(publisher.ReleaseRequestError) as error:
                    recovery.action_read(url)
                self.assertIs(error.exception, failure)
                api.assert_called_once()
                sleep.assert_not_called()
        with patch.object(recovery, "release_request") as api:
            with self.assertRaisesRegex(ValueError, "Untrusted upstream"):
                recovery.action_read(url.replace(REPOSITORY, "different/Repository"))
            api.assert_not_called()

    def test_known_throttle_can_wait_past_the_old_limit_without_exceeding_total_budget(self):
        url = f"{recovery.ACTIONS}/runs/53155768105"
        first = publisher.ReleaseRequestError("Evidence read", "HTTP 403", status=403,
                                             transient=True, retry_after=75)
        second = publisher.ReleaseRequestError("Evidence read", "HTTP 429", status=429,
                                              transient=True, retry_after=46)
        for reply in ({"id": 53155768105}, second):
            with (self.subTest(reply=reply),
                  patch.object(recovery, "release_request", side_effect=[first, reply]) as read,
                  patch.object(recovery.time, "sleep") as sleep):
                if reply is second:
                    with self.assertRaises(publisher.ReleaseRequestError) as error:
                        recovery.action_read(url)
                    self.assertIs(error.exception, second)
                else:
                    self.assertEqual(recovery.action_read(url), reply)
                self.assertEqual(read.call_count, 2)
                sleep.assert_called_once_with(75)

    def test_publish_read_failure_is_recoverable_only_with_the_exact_native_evidence(self):
        source = recovery.PUBLISH_READ_FAILURE_SOURCE
        checkout = recovery.PUBLISH_READ_FAILURE_CHECKOUT
        run_id = recovery.PUBLISH_READ_FAILURE_RUN
        failed = dict(run(checkout, run_id, event="repository_dispatch", conclusion="failure"),
                      display_title=source.title)
        jobs = {name: {"conclusion": state, "steps": []} for name, state in (
            ("merged-main", "success"), ("tests", "skipped"), ("release-version", "success"),
            ("windows-zip", "success"), ("publish", "failure"), ("signal-recheck", "skipped"))}
        jobs["publish"].update(id=recovery.PUBLISH_READ_FAILURE_JOB, steps=[
            dict(name="Run actions/download-artifact@v4", conclusion="success"),
            dict(name=recovery.PUBLISH_STEP, conclusion="failure")])
        jobs["release-version"]["steps"] = [dict(name=recovery.ALLOCATE_STEP, conclusion="success")]
        jobs["windows-zip"]["steps"] = [dict(name=step, conclusion="success") for step in (
            "Accept the exact pair on an isolated Windows profile", "Verify the Windows software receipt and ZIPs",
            "Run actions/upload-artifact@v4")]
        artifact = dict(id=recovery.PUBLISH_READ_FAILURE_ARTIFACT, expired=False,
                        digest=recovery.PUBLISH_READ_FAILURE_ARTIFACT_DIGEST,
                        name=f"offline-windows-{source.commit}-1",
                        workflow_run=dict(id=run_id, head_branch="main", head_sha=checkout,
                                          repository_id=1503319384, head_repository_id=1503319384))
        newer = dict(failed, id=run_id + 1)
        for updates, historical, native, readback, consumed in (
            ({}, failed, artifact, failed, False),
            ({"publish": dict(jobs["publish"], id=9)}, failed, artifact, failed, True),
            ({"windows-zip": dict(jobs["windows-zip"], steps=[])}, failed, artifact, failed, True),
            ({}, dict(failed, run_attempt=2), artifact, failed, True),
            ({}, failed, artifact, dict(failed, run_attempt=2), True),
            ({}, failed, dict(artifact, digest="sha256:" + "a" * 64), failed, True),
            ({}, failed, dict(artifact, expired=True), failed, True),
            ({}, failed, dict(artifact, workflow_run=dict(artifact["workflow_run"], id=9)), failed, True),
        ):
            with (self.subTest(updates=updates, history=historical, native=native, readback=readback),
                  patch.object(recovery, "completed_jobs", return_value=jobs | updates) as read_jobs,
                  patch.object(recovery, "action_read", side_effect=[native, readback])):
                self.assertIs(recovery.prior_dispatch_consumes(source, [historical])
                              if recovery.pinned_publish_read_failure(historical)
                              else recovery.consumes_dispatch(historical, source), consumed)
                if not consumed:
                    read_jobs.assert_called_once_with(run_id, checkout, attempt=1)
                self.assertTrue(recovery.consumes_dispatch(newer, source))
                self.assertTrue(recovery.consumes_dispatch(dict(newer, conclusion="success"), source))
        with self.assertRaisesRegex(ValueError, "Missing the pinned"):
            recovery.prior_dispatch_consumes(source, [])
        self.assertFalse(recovery.matches_source(run(source.commit, source.run_id, attempt=2),
                                                recovery.Source(source.commit, source.run_id, 2)))

    def test_alpha11_once_only_dispatch_and_no_release_or_tag_overlap(self):
        source = recovery.PUBLISH_READ_FAILURE_SOURCE
        version = recovery.PUBLISH_READ_FAILURE_VERSION
        origin = run(source.commit, source.run_id)
        previous = [dict(run(recovery.PUBLISH_READ_FAILURE_CHECKOUT, recovery.PUBLISH_READ_FAILURE_RUN,
                             event="repository_dispatch", conclusion="failure"), display_title=source.title)]
        anchor = record(ALPHA + "10", ANCHOR, short=True)
        refs = {f"refs/tags/v{ALPHA}10": ANCHOR}
        chain = [LAST, source.commit, ANCHOR]

        def dispatch_event(event, **arguments):
            self.assertEqual(event, recovery.EVENT)
            self.assertEqual(arguments, dict(commit=source.commit, run_id=source.run_id, attempt=1))
            previous.insert(0, dict(previous[0], id=previous[0]["id"] + 1, status="queued", conclusion=None))

        with (patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_run"),
              patch.object(recovery, "push_completion", return_value=True),
              patch.object(recovery, "trusted_main_commits", return_value=chain),
              patch.object(recovery, "merged_pull_request", return_value=53),
              patch.object(recovery, "source_run", return_value=origin),
              patch.object(recovery, "read_source", return_value=origin),
              patch.object(recovery, "deferred_source", return_value=True),
              patch.object(recovery, "git", return_value="same tree") as git,
              patch.object(publisher, "verify_tag"),
              patch.object(publisher, "remote_tag_refs", return_value=refs),
              patch.object(recovery, "remote_tag_refs", return_value=refs),
              patch.object(recovery, "publication_history", return_value=[anchor]),
              patch.object(recovery, "matching_dispatches", side_effect=lambda *_: list(previous)),
              patch.object(recovery, "verified_publish_read_failure",
                           side_effect=recovery.pinned_publish_read_failure),
              patch.object(recovery, "accepted_receipt", return_value=False),
              patch.object(recovery, "dispatch", side_effect=dispatch_event) as dispatched):
            with self.assertRaisesRegex(ValueError, "already has a Release"):
                recovery.ready_source(chain, [anchor, record(version, source.commit, draft=True, short=True)])
            for tag, oid in ((f"refs/tags/v{version}", LAST), ("refs/tags/alternate", source.commit)):
                refs[tag] = oid
                with self.assertRaisesRegex(ValueError, "already has a tag"):
                    recovery.ready_source(chain, [anchor])
                del refs[tag]
            git.side_effect = ["new tree", "old tree"]
            with self.assertRaisesRegex(ValueError, "same upstream workflow tree"):
                recovery.ready_source(chain, [anchor])
            git.side_effect = None
            recovery.reconcile()
            self.assertFalse(recovery.duplicate_recovery(source, previous[0]["id"]))
            recovery.reconcile()
            dispatched.assert_called_once()

    def test_only_the_recorded_unbuilt_evidence_failure_releases_one_dispatch_slot(self):
        source = recovery.EVIDENCE_FAILURE_SOURCE
        prior_id = recovery.EVIDENCE_FAILURE_RUN
        failed = dict(run(recovery.EVIDENCE_FAILURE_CHECKOUT, prior_id, event="repository_dispatch",
                          conclusion="failure"), display_title=source.title)
        changes = dict(merged_main="success", tests="skipped", allocation="failure", packaging="skipped")
        names = {"merged-main":"merged_main", "tests":"tests", "release-version":"allocation", "windows-zip":"packaging"}
        jobs = {name: dict(run_attempt=1, conclusion=changes[key]) for name, key in names.items()}
        jobs["windows-zip"]["steps"] = []
        jobs.update({name: dict(run_attempt=1, conclusion="skipped", steps=[]) for name in ("publish", "signal-recheck")})
        jobs["release-version"].update(id=recovery.EVIDENCE_FAILURE_JOB, steps=[
            dict(name=recovery.ALLOCATE_STEP, conclusion="failure"),
            dict(name=recovery.DEFERRED_STEP, conclusion="skipped"),
        ])
        for update, row, returned, artifacts, original_ok, consumed in (
            ({}, failed, failed, [], True, False),
            ({"windows-zip": dict(run_attempt=1, conclusion="success")}, failed, failed, [], True, True),
            ({"publish": dict(run_attempt=1, conclusion="skipped", steps=[{"name": "publish"}])},
             failed, failed, [], True, True),
            ({"release-version": dict(jobs["release-version"], id=11)}, failed, failed, [], True, True),
            ({}, failed, dict(failed, run_attempt=2), [], True, True),
            ({}, dict(failed, run_attempt=2), failed, [], True, True),
            ({}, failed, failed, [{"id":1}], True, True),
            ({}, failed, failed, [], False, True),
        ):
            with (self.subTest(update=update, attempt=row["run_attempt"], returned=returned["run_attempt"],
                               artifacts=artifacts, original_ok=original_ok),
                  patch.object(recovery, "completed_jobs", return_value=jobs | update),
                  patch.object(recovery, "action_read", return_value=returned),
                  patch.object(recovery, "action_rows", return_value=artifacts),
                  patch.object(recovery, "read_source", return_value=run(source.commit, source.run_id)),
                  patch.object(recovery, "deferred_source", return_value=original_ok)):
                self.assertIs(recovery.consumes_dispatch(row, source), consumed)
                self.assertTrue(recovery.consumes_dispatch(row))
                future = dict(failed, id=prior_id + 1, conclusion="success")
                self.assertTrue(recovery.consumes_dispatch(future, source))

    def test_one_new_dispatch_after_the_pinned_evidence_failure(self):
        source = recovery.EVIDENCE_FAILURE_SOURCE
        prior_id = recovery.EVIDENCE_FAILURE_RUN
        origin = run(source.commit, source.run_id)
        prior = dict(run(recovery.EVIDENCE_FAILURE_CHECKOUT, prior_id, event="repository_dispatch",
                         conclusion="failure"), display_title=source.title)
        previous = [prior]

        def dispatch_event(event, **arguments):
            self.assertEqual(event, recovery.EVENT)
            self.assertEqual(arguments, dict(commit=source.commit, run_id=source.run_id, attempt=1))
            previous.append(dict(prior, id=prior_id+1, status="queued", conclusion=None))

        with (patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_run"),
              patch.object(recovery, "push_completion", return_value=True),
              patch.object(recovery, "trusted_main_commits", return_value=[LAST, source.commit]),
              patch.object(recovery, "publication_history", return_value=[]),
              patch.object(recovery, "ready_source", return_value=(source, origin)),
              patch.object(recovery, "read_source", return_value=origin),
              patch.object(recovery, "matching_dispatches", side_effect=lambda *_: list(previous)),
              patch.object(recovery, "verified_evidence_failure", side_effect=lambda _source, row: row == prior),
              patch.object(recovery, "accepted_receipt", return_value=False),
              patch.object(recovery, "dispatch", side_effect=dispatch_event) as dispatch):
            recovery.reconcile()
            self.assertFalse(recovery.duplicate_recovery(source, prior_id+1))
            self.assertTrue(recovery.duplicate_recovery(source, prior_id+2))
            recovery.reconcile()
            dispatch.assert_called_once()

    def test_pinned_evidence_source_requires_tag_only_if_workflow_files_differ(self):
        source = recovery.EVIDENCE_FAILURE_SOURCE
        alpha9 = recovery.VERSION_FAILURE_SOURCE.commit
        records = [record(ALPHA + "9", alpha9, short=True)]
        main = [LAST, source.commit, alpha9]
        refs = {"refs/tags/v5.0.0-alpha.9": alpha9}
        with (patch.object(recovery, "merged_pull_request", side_effect={source.commit:52}.get),
              patch.object(recovery, "source_run", return_value=run(source.commit, source.run_id)),
              patch.object(recovery, "deferred_source", return_value=True),
              patch.object(publisher, "remote_tag_refs", return_value=refs),
              patch.object(recovery, "git", return_value="") as diff):
            self.assertEqual(recovery.ready_source(main, records)[0], source)
            diff.assert_called_with("diff", "--name-only", "--no-renames", "--diff-filter=AM",
                                    LAST, source.commit, "--", ".github/workflows/")
            diff.return_value = ".github/workflows/windows-offline.yml"
            with self.assertRaisesRegex(ValueError, "tag is missing"):
                recovery.ready_source(main, records)
            refs["refs/tags/v5.0.0-alpha.10"] = source.commit
            self.assertEqual(recovery.ready_source(main, records)[0], source)
            refs["refs/tags/v5.0.0-alpha.10"] = LAST
            with self.assertRaisesRegex(ValueError, "different commit"):
                recovery.ready_source(main, records)
            refs["refs/tags/v5.0.0-alpha.10"] = source.commit
            with self.assertRaisesRegex(ValueError, "already has a release record"):
                recovery.ready_source(main, [*records, record(ALPHA + "10", source.commit, short=True, draft=True)])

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
                  patch.object(recovery, "read_source", return_value=origin)):
                self.assertIs(recovery.deferred_source(source, origin), outcome)
        with (patch.object(recovery, "completed_jobs", return_value=jobs),
              patch.object(recovery, "read_source", return_value=run(NEXT, 22, attempt=2))):
            self.assertFalse(recovery.deferred_source(source, origin))

    def test_dispatched_source_reads_only_its_run_and_attempt_jobs(self):
        source = recovery.Source(NEXT, 22, 1)
        origin = run(NEXT, 22)
        jobs = [dict(job, name=name, run_id=22, head_sha=NEXT, run_attempt=1, status="completed")
                for name, job in source_jobs().items()]
        endpoint = f"{recovery.ACTIONS}/runs/22"
        jobs_endpoint = endpoint + "/attempts/1/jobs?per_page=100"
        with (patch.dict(os.environ, **MAIN_ENV),
              patch.object(recovery, "bot_dispatch", return_value=dict(commit=NEXT, run_id=22, attempt=1)),
              patch.object(recovery, "git", return_value=f"{LAST}\n{NEXT}"),
              patch.object(recovery, "action_read",
                           side_effect=[origin, dict(total_count=len(jobs), jobs=jobs), origin]) as read):
            self.assertEqual(recovery.require_resume_source(), source)
        self.assertEqual([read_call.args[0] for read_call in read.call_args_list],
                         [endpoint, jobs_endpoint, endpoint])

    def test_original_version_error_recovers_only_with_exact_unbuilt_green_source(self):
        source = recovery.VERSION_FAILURE_SOURCE
        origin = run(source.commit, source.run_id, conclusion="failure")
        jobs = source_jobs(waiting=False)
        for job in jobs.values():
            job["run_attempt"] = 1
        jobs["release-version"].update(id=recovery.VERSION_FAILURE_JOB, conclusion="failure")
        jobs["release-version"]["steps"].append(dict(name=recovery.ALLOCATE_STEP, conclusion="failure"))
        jobs["tests (ubuntu-latest)"]["steps"].append(
            dict(name="Run xvfb-run -a python release/check_console.py", conclusion="success"))
        jobs["tests (windows-2025)"]["steps"].append(
            dict(name="Run python release/check_console.py", conclusion="success"))

        for overrides, artifacts, expected in (
            ({}, [], True),
            ({"release-version": dict(jobs["release-version"], id=123)}, [], False),
            ({"release-version": dict(jobs["release-version"], run_attempt=2)}, [], False),
            ({"release-version": dict(jobs["release-version"], steps=[])}, [], False),
            ({"tests (windows-2025)": dict(jobs["tests (windows-2025)"], steps=[])}, [], False),
            ({"tests (ubuntu-latest)": dict(jobs["tests (ubuntu-latest)"], conclusion="failure")}, [], False),
            ({"windows-zip": dict(jobs["windows-zip"], conclusion="success")}, [], False),
            ({"publish": dict(jobs["publish"], conclusion="success")}, [], False),
            ({}, [{"id": 10}], False),
        ):
            with (self.subTest(overrides=overrides, artifacts=artifacts),
                  patch.object(recovery, "completed_jobs", return_value=jobs | overrides),
                  patch.object(recovery, "action_rows", return_value=artifacts),
                  patch.object(recovery, "read_source", return_value=origin)):
                self.assertIs(recovery.deferred_source(source, origin), expected)
                self.assertFalse(recovery.deferred_source(source, dict(origin, run_attempt=2)))
                self.assertFalse(recovery.deferred_source(recovery.Source(NEXT, 22, 1),
                                                          run(NEXT, 22, conclusion="failure")))

        predecessor = "fc0dcc16b4ab9ce8adc1491612b4ae7f0c4f9170"
        published = "dd0caddb793dca512e2858e70b771f04e0ee7258"
        earlier = recovery.Source(predecessor, 53139134287, 1)
        anchor = record(ALPHA + "7", published, short=True)
        chain = [LAST, source.commit, predecessor, published]
        with (patch.object(recovery, "merged_pull_request", side_effect={source.commit: 51, predecessor: 50}.get),
              patch.object(recovery, "source_run", side_effect={source.commit: origin,
                  predecessor: run(predecessor, earlier.run_id)}.get),
              patch.object(recovery, "read_source", side_effect=lambda candidate: origin if candidate == source
                           else run(predecessor, earlier.run_id)),
              patch.object(recovery, "completed_jobs", side_effect=lambda rid, _sha, **_:
                  jobs if rid == source.run_id else source_jobs()),
              patch.object(recovery, "action_rows", return_value=[]),
              patch.object(publisher, "remote_tag_refs",
                           return_value={"refs/tags/v5.0.0-alpha.7": published,
                                         "refs/tags/v5.0.0-alpha.8": predecessor}),
              patch.object(publisher, "verify_tag") as prior_tag,
              patch.object(recovery, "verify_tag") as candidate_tag):
            self.assertEqual(recovery.ready_source(chain, [anchor])[0], earlier)
            candidate_tag.assert_not_called()
            prior_tag.assert_called_with(REPOSITORY, "v5.0.0-alpha.7", published, required=True)
            public_predecessor = record(ALPHA + "8", predecessor, short=True)
            self.assertEqual(recovery.ready_source(chain, [anchor, public_predecessor])[0], source)
            candidate_tag.assert_called_once_with(REPOSITORY, "v5.0.0-alpha.9", source.commit, required=False)
            with self.assertRaisesRegex(ValueError, "already has a release record"):
                recovery.ready_source(chain, [anchor, public_predecessor,
                                               record(ALPHA + "9", source.commit, draft=True, short=True)])

    def test_exact_existing_tags_do_not_replace_public_release_order(self):
        alpha7_commit = "dd0caddb793dca512e2858e70b771f04e0ee7258"
        sooner = recovery.Source("fc0dcc16b4ab9ce8adc1491612b4ae7f0c4f9170", 53139134287, 1)
        later = recovery.VERSION_FAILURE_SOURCE
        chain = [LAST, later.commit, sooner.commit, alpha7_commit]
        refs = {"refs/tags/v5.0.0-alpha.7": alpha7_commit,
                "refs/tags/v5.0.0-alpha.8": sooner.commit,
                "refs/tags/v5.0.0-alpha.9": later.commit}
        anchor = dict(record(ALPHA + "7", alpha7_commit, short=True), target_commitish="main")
        predecessor = dict(public_candidate(ALPHA + "8", sooner.commit), target_commitish="main")
        numbers = {sooner.commit: 50, later.commit: 51}
        upstream = {sooner.commit: run(sooner.commit, sooner.run_id),
                    later.commit: run(later.commit, later.run_id, conclusion="failure")}

        def allocate(candidate, records):
            with (patch.dict(os.environ, **MAIN_ENV, GITHUB_EVENT_NAME="repository_dispatch",
                             MERGED_PULL_REQUEST=str(numbers[candidate.commit])),
                  patch.object(publisher, "require_release_source"),
                  patch.object(publisher, "git", return_value=LAST),
                  patch.object(publisher, "first_parent_ancestors",
                               return_value=chain[chain.index(candidate.commit) + 1:]),
                  patch.object(publisher, "release_records", return_value=records)):
                return publisher.allocate_version(REPOSITORY, candidate.commit)

        with (patch.object(recovery, "merged_pull_request", side_effect=numbers.get),
              patch.object(publisher, "merged_pull_request", side_effect=numbers.get),
              patch.object(recovery, "source_run", side_effect=upstream.get),
              patch.object(recovery, "deferred_source", return_value=True),
              patch.object(publisher, "remote_tag_refs", return_value=refs),
              patch.object(publisher, "candidate_build", side_effect=recovery_build),
              patch.object(publisher, "is_commit_object", return_value=True)):
            before = publisher.bind_release_targets(REPOSITORY, [anchor])
            self.assertFalse(recovery.published_anchor(sooner.commit, chain, before))
            self.assertEqual(recovery.ready_source(chain, before)[0], sooner)
            self.assertEqual(allocate(sooner, before), ALPHA + "8")
            with self.assertRaisesRegex(publisher.PublicationDeferred, sooner.commit):
                allocate(later, before)
            refs["refs/tags/v5.0.0-alpha.8"] = NEXT
            with self.assertRaisesRegex(ValueError, "different commit"):
                allocate(sooner, before)
            refs["refs/tags/v5.0.0-alpha.8"] = sooner.commit
            after = publisher.bind_release_targets(REPOSITORY, [anchor, predecessor])
            self.assertTrue(recovery.published_anchor(sooner.commit, chain, after))
            self.assertEqual(recovery.ready_source(chain, after)[0], later)
            self.assertEqual(allocate(later, after), ALPHA + "9")
            refs["refs/tags/v5.0.0-alpha.9"] = NEXT
            with self.assertRaisesRegex(ValueError, "different commit"):
                recovery.ready_source(chain, after)
            with self.assertRaisesRegex(ValueError, "different commit"):
                allocate(later, after)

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
                      patch.object(recovery, "read_source", return_value=run(NEXT, 22)),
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

    def test_neighboring_recoveries_signal_in_order_after_publication_and_late_source_tests(self):
        chain = [FINAL, LAST, NEXT, NEW, ANCHOR]
        history = [record(ALPHA + "1", ANCHOR)]  # historical long tag
        upstream = {
            NEW: run(NEW, 11, status="in_progress", conclusion=None),
            NEXT: run(NEXT, 22, status="in_progress", conclusion=None),
            LAST: run(LAST, 33),
            FINAL: run(FINAL, 44),
        }
        event = dict(action="completed", repository={"full_name": REPOSITORY},
                     workflow_run=run(ANCHOR, 10))
        requested, signals, restorations = [], [], {}
        read_publish = set()
        beta = "5.0.0-beta.1"

        def version_seed(commit):
            return beta if commit == FINAL else ALPHA + "1"

        def tag_refs(_repo, *_names):
            return {f"refs/tags/{item['tag_name']}": item["target_commitish"] for item in history}

        def dispatch(event_type, **payload):
            if event_type == recovery.RECHECK_EVENT:
                signals.append(payload)
            else:
                self.assertEqual(event_type, recovery.EVENT)
                source = recovery.Source(**payload)
                requested.append(source)
                run_id = 60 + len(requested)
                restorations[run_id] = dict(run(FINAL, run_id, event="repository_dispatch", status="in_progress",
                                                conclusion=None), display_title=source.title)

        def dispatch_list(source, _since):
            return [row for row in restorations.values() if row["display_title"] == source.title]

        def publication(run_id, source, version):
            self.assertEqual(recovery.select_version(history, source.commit, seed=version_seed(source.commit)),
                             version)
            history.append(public_candidate(version, source.commit))
            with (patch.dict(os.environ, GITHUB_RUN_ID=str(run_id), GITHUB_RUN_ATTEMPT="1"),
                  patch.object(recovery, "require_resume_source", return_value=source)):
                recovery.signal_publication(source)

        def readback(url):
            run_id = int(url.rsplit("/", 1)[1])
            return restorations.get(run_id, event["workflow_run"])

        def publish_job(url, key):
            run_id = int(url.split("/runs/")[1].split("/")[0])
            self.assertTrue(url.endswith("/attempts/1/jobs?per_page=100"))
            self.assertEqual(key, "jobs")
            if run_id not in read_publish:
                read_publish.add(run_id)
                return [dict(name="publish", run_id=run_id, run_attempt=1, head_sha=FINAL,
                             status="in_progress", conclusion=None)]
            return [dict(name="publish", run_id=run_id, run_attempt=1, head_sha=FINAL,
                         status="completed", conclusion="success")]

        def deliver_signal(signal):
            with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch",
                             GITHUB_WORKFLOW_REF=f"{REPOSITORY}/{recovery.RECHECK_WORKFLOW}@refs/heads/main"),
                  patch.object(recovery, "main_event", return_value=dict(
                      action=recovery.RECHECK_EVENT, sender={"login": "github-actions[bot]", "type": "Bot"},
                      client_payload=signal)),
                  patch.object(recovery, "action_rows", side_effect=publish_job)):
                recovery.reconcile()

        with (patch.dict(os.environ, **MAIN_ENV, GITHUB_EVENT_NAME="workflow_run"),
              patch.object(recovery, "main_event", return_value=event),
              patch.object(recovery, "action_read", side_effect=readback),
              patch.object(recovery, "trusted_main_commits", return_value=chain),
              patch.object(recovery, "merged_pull_request", return_value=45),
              patch.object(publisher, "merged_pull_request", return_value=45),
              patch.object(recovery, "source_run", side_effect=upstream.get),
              patch.object(recovery, "read_source", side_effect=lambda source: upstream.get(source.commit)),
              patch.object(recovery, "completed_jobs", return_value=source_jobs()),
              patch.object(recovery, "release_records", side_effect=lambda _: history.copy()),
              patch.object(publisher, "remote_tag_refs", side_effect=tag_refs),
              patch.object(publisher, "candidate_version_seed", side_effect=version_seed),
              patch.object(publisher, "candidate_build", side_effect=recovery_build),
              patch.object(publisher, "is_commit_object", return_value=True),
              patch.object(publisher.time, "sleep") as sleep,
              patch.object(recovery, "matching_dispatches", side_effect=dispatch_list),
              patch.object(recovery, "accepted_receipt", return_value=False),
              patch.object(recovery, "dispatch", side_effect=dispatch)):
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

            publication(61, requested[0], ALPHA + "2")
            self.assertEqual(signals, [])  # NEXT's source tests are late.
            self.assertEqual(len(requested), 1)
            upstream[NEXT] = run(NEXT, 22)
            # The real push completion is independent of the recovery notifier.
            event["workflow_run"] = upstream[NEXT]
            recovery.reconcile()
            self.assertEqual(requested[-1], recovery.Source(NEXT, 22, 1))

            # Repeat the delayed wake with another eligible neighbor already waiting.
            publication(62, requested[1], ALPHA + "3")
            self.assertEqual(len(signals), 1)
            deliver_signal(signals[0])
            deliver_signal(signals[0])
            self.assertEqual(requested, [recovery.Source(NEW, 11, 2), recovery.Source(NEXT, 22, 1),
                                         recovery.Source(LAST, 33, 1)])
            publication(63, requested[2], ALPHA + "4")
            self.assertEqual(len(signals), 2)
            deliver_signal(signals[1])
            self.assertEqual(requested[-1], recovery.Source(FINAL, 44, 1))
            publication(64, requested[3], beta)
            self.assertEqual(len(signals), 2)  # Empty queue does not emit a wake.
            deliver_signal(signals[0])  # Stale signal cannot build a second copy.
            self.assertEqual(len(requested), 4)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 2])

    def test_failed_or_unknown_publish_and_untrusted_recheck_cannot_wake_the_queue(self):
        source = recovery.Source(NEXT, 22, 1)
        payload = dict(commit=NEXT, run_id=22, attempt=1, recovery_run_id=58, recovery_attempt=1)
        trusted = dict(run(LAST, 58, event="repository_dispatch"), display_title=source.title)
        job = dict(name="publish", run_id=58, run_attempt=1, head_sha=LAST,
                   status="completed", conclusion="success")
        for current, jobs in (
            (dict(trusted, conclusion="failure"), [job]),
            (dict(trusted, conclusion="cancelled"), [job]),
            (dict(trusted, status="queued", conclusion=None), [job]),
            (trusted, []),
            (trusted, [dict(job, run_attempt=2)]),
            (trusted, [dict(job, conclusion="failure")]),
            (trusted, [dict(job, conclusion="cancelled")]),
            (trusted, [dict(job, conclusion="skipped")]),
        ):
            with (self.subTest(current=current, jobs=jobs),
                  patch.object(recovery, "action_read", return_value=current),
                  patch.object(recovery, "action_rows", return_value=jobs),
                  patch.object(recovery.time, "sleep") as sleep,
                  patch.object(recovery, "read_source") as origin):
                self.assertIsNone(recovery.successful_recovery_signal(payload, [LAST, NEXT]))
                sleep.assert_not_called()
                origin.assert_not_called()

        event = dict(action=recovery.RECHECK_EVENT, sender={"login": "outside", "type": "User"},
                     client_payload=payload)
        with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch"),
              patch.object(recovery, "main_event", return_value=event),
              patch.object(recovery, "action_read") as api, patch.object(recovery, "dispatch") as dispatch):
            with self.assertRaisesRegex(ValueError, "Untrusted release recovery dispatch"):
                recovery.reconcile()
            api.assert_not_called()
            dispatch.assert_not_called()
        with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch"),
              patch.object(recovery, "bot_dispatch", return_value=None),
              patch.object(recovery, "trusted_main_commits", return_value=[LAST, NEXT]),
              patch.object(recovery, "ready_source") as ready,
              self.assertRaisesRegex(ValueError, "Invalid publication signal payload")):
            recovery.reconcile()
        ready.assert_not_called()

    def test_publish_readback_stops_on_timeout_cancellation_or_wrong_source(self):
        source = recovery.Source(NEXT, 22, 1)
        payload = dict(commit=NEXT, run_id=22, attempt=1, recovery_run_id=58, recovery_attempt=1)
        active = dict(run(LAST, 58, event="repository_dispatch", status="in_progress", conclusion=None),
                      display_title=source.title)
        job = dict(name="publish", run_id=58, run_attempt=1, head_sha=LAST, status="in_progress", conclusion=None)
        success = dict(job, status="completed", conclusion="success")
        completed = dict(active, status="completed", conclusion="success")
        for current, job_reads, delays in (
            ([active] * 4, [[job]] * 4, [2, 5, 10]),
            ([active, dict(active, status="completed", conclusion="cancelled")], [[job]], [2]),
            ([completed, completed], [[job], [success]], [2]),
        ):
            with (self.subTest(current=current, job_reads=job_reads),
                  patch.object(recovery, "action_read", side_effect=current),
                  patch.object(recovery, "action_rows", side_effect=job_reads),
                  patch.object(recovery.time, "sleep") as sleep,
                  patch.object(recovery, "read_source", return_value=run(NEXT, 22, attempt=2))):
                self.assertIsNone(recovery.successful_recovery_signal(payload, [LAST, NEXT]))
                self.assertEqual([call.args[0] for call in sleep.call_args_list], delays)
        with (patch.object(recovery, "action_read", return_value=active),
              patch.object(recovery, "action_rows") as jobs,
              self.assertRaisesRegex(ValueError, "trusted recovery attempt")):
            recovery.successful_recovery_signal(payload, [NEXT, LAST])
        jobs.assert_not_called()
        rejected = publisher.ReleaseRequestError("Evidence read", "HTTP 403", status=403,
                                                transient=True, retry_after=120)
        with (patch.object(recovery, "action_read", side_effect=rejected) as evidence,
              patch.object(recovery.time, "sleep") as sleep,
              self.assertRaises(publisher.ReleaseRequestError)):
            recovery.successful_recovery_signal(payload, [LAST, NEXT])
        evidence.assert_called_once()
        sleep.assert_not_called()

    def test_unpublished_or_unverified_tag_cannot_send_or_receive_wake(self):
        source = recovery.Source(NEXT, 22, 1)
        public = public_candidate(ALPHA + "2", NEXT)
        for records, tag_error in (([], None), ([dict(public, draft=True)], None),
                                   ([public], ValueError("wrong release tag"))):
            with (self.subTest(records=records, tag_error=tag_error),
                  patch.object(recovery, "trusted_main_commits", return_value=[LAST, NEXT, ANCHOR]),
                  patch.object(recovery, "require_resume_source", return_value=source),
                  patch.object(recovery, "publication_history", return_value=records),
                  patch.object(publisher, "candidate_build", side_effect=recovery_build),
                  patch.object(publisher, "remote_tag_refs", side_effect=tag_error),
                  patch.object(recovery, "dispatch") as dispatch):
                with self.assertRaises(ValueError):
                    recovery.signal_publication()
                dispatch.assert_not_called()
        with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch"),
              patch.object(recovery, "bot_dispatch"),
              patch.object(recovery, "successful_recovery_signal", return_value=NEXT),
              patch.object(recovery, "trusted_main_commits", return_value=[LAST, ANCHOR]),
              patch.object(recovery, "publication_history", return_value=[public]),
              patch.object(recovery, "ready_source") as ready):
            recovery.reconcile()
            ready.assert_not_called()

    def test_recovery_recheck_needs_both_public_zip_digests_and_matching_build_evidence(self):
        public = public_candidate(ALPHA + "2", NEXT)
        console, training = public["assets"]
        for unverified in (
            dict(public, assets=[console]),
            dict(public, assets=[console, dict(training, digest=None)]),
            dict(public, assets=[console, dict(training, state="starter")]),
            dict(public, assets=[console, dict(training, digest="sha256:" + "c" * 64)]),
            dict(public, body=""),
        ):
            with (self.subTest(unverified=unverified),
                  patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch"),
                  patch.object(recovery, "bot_dispatch", return_value={}),
                  patch.object(recovery, "successful_recovery_signal", return_value=NEXT),
                  patch.object(recovery, "trusted_main_commits", return_value=[LAST, NEXT, ANCHOR]),
                  patch.object(recovery, "publication_history", return_value=[unverified]),
                  patch.object(publisher, "candidate_build", side_effect=recovery_build),
                  patch.object(publisher, "remote_tag_refs", return_value={f"refs/tags/{public['tag_name']}": NEXT}),
                  patch.object(publisher, "is_commit_object", return_value=True),
                  patch.object(recovery, "ready_source") as ready,
                  patch.object(recovery, "dispatch") as dispatch,
                  self.assertRaises(ValueError)):
                recovery.reconcile()
            ready.assert_not_called()
            dispatch.assert_not_called()

    def test_accepted_dispatch_can_appear_late_without_posting_again(self):
        source = recovery.Source(NEXT, 22, 1)
        origin = run(NEXT, 22)
        accepted = dict(run(LAST, 58, event="repository_dispatch", status="in_progress"), display_title=source.title)
        with (TemporaryDirectory() as folder,
              patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_run", GITHUB_RUN_ID="59",
                         RUNNER_TEMP=folder, GITHUB_OUTPUT=str(Path(folder) / "outputs")),
              patch.object(recovery, "push_completion", return_value=True),
              patch.object(recovery, "trusted_main_commits", return_value=[LAST, NEXT, ANCHOR]),
              patch.object(recovery, "publication_history", return_value=[]),
              patch.object(recovery, "ready_source", return_value=(source, origin)),
              patch.object(recovery, "matching_dispatches", return_value=[]) as listed,
              patch.object(recovery, "accepted_receipt", side_effect=[False, True]) as receipt,
              patch.object(recovery.time, "sleep"),
              patch.object(recovery, "dispatch") as dispatch):
            recovery.reconcile()
            name = f"resume-accepted-{NEXT}-22-1-0"
            self.assertEqual((Path(folder) / "outputs").read_text(), f"receipt={name}\n")
            self.assertEqual(json.loads((Path(folder) / "console-release-dispatch.json").read_bytes()),
                             dict(commit=NEXT, run_id=22, attempt=1, recheck_run_id="59", prior_runs=[]))
            recovery.reconcile()  # Another event arrives before the run is indexed.
            listed.return_value = [accepted]
            recovery.reconcile()
            dispatch.assert_called_once_with(recovery.EVENT, commit=NEXT, run_id=22, attempt=1)
            self.assertEqual([entry.args for entry in receipt.call_args_list], [(name,), (name,)])

    def test_only_a_trusted_main_recheck_can_supply_an_acceptance_receipt(self):
        name = f"resume-accepted-{NEXT}-22-1-0"
        artifact = dict(name=name, expired=False, workflow_run=dict(id=59, head_branch="main", head_sha=LAST))
        recheck = dict(run(LAST, 59, event="workflow_run"), path=recovery.RECHECK_WORKFLOW)
        for record, expected in ((recheck, True), (dict(recheck, event="pull_request"), False),
                                 (dict(recheck, head_repository={"full_name": "fork/Console"}), False)):
            with (self.subTest(record=record),
                  patch.object(recovery, "action_rows", return_value=[artifact]),
                  patch.object(recovery, "action_read", return_value=record)):
                self.assertIs(recovery.accepted_receipt(name), expected)

    def test_recheck_uses_current_upstream_main_and_rejects_a_displaced_checkout(self):
        with (patch.dict(os.environ, GITHUB_SHA=NEXT),
              patch.object(recovery, "git", side_effect=[NEXT, "", f"{LAST}\n{NEXT}\n{ANCHOR}"]) as git):
            self.assertEqual(recovery.trusted_main_commits(), [LAST, NEXT, ANCHOR])
            git.assert_any_call("fetch", "--no-tags", f"https://github.com/{REPOSITORY}.git", "refs/heads/main")
            git.assert_any_call("rev-list", "--first-parent", "FETCH_HEAD")
        with (patch.dict(os.environ, GITHUB_SHA=NEXT),
              patch.object(recovery, "git", side_effect=[NEXT, "", f"{LAST}\n{ANCHOR}"])):
            with self.assertRaisesRegex(ValueError, "outside current upstream main"):
                recovery.trusted_main_commits()

    def test_failed_cancelled_or_unknown_resume_does_not_loop(self):
        source = recovery.Source(NEXT, 22, 1)
        for status, conclusion, waiting, expected in (
            ("in_progress", None, True, True), ("completed", "failure", True, True),
            ("completed", "cancelled", True, True), ("completed", "success", False, True),
            ("completed", "success", True, False),
        ):
            rows = [run(LAST, 58, event="repository_dispatch", status=status, conclusion=conclusion)]
            with (self.subTest(status=status, conclusion=conclusion, waiting=waiting),
                  patch.object(recovery, "read_source", return_value=run(NEXT, 22)),
                  patch.object(recovery, "matching_dispatches", return_value=rows),
                  patch.object(recovery, "completed_jobs", return_value=source_jobs(waiting=waiting))):
                self.assertIs(recovery.consumes_dispatch(rows[0]), expected)
                self.assertIs(recovery.duplicate_recovery(source, 59), expected)
                self.assertFalse(recovery.duplicate_recovery(source, 58))

    def test_completion_signal_from_pr_or_fork_cannot_read_or_dispatch(self):
        for signal in (run(NEXT, 22, event="pull_request"),
                       dict(run(NEXT, 22), head_repository={"full_name": "fork/Console"})):
            event = dict(action="completed", workflow_run=signal)
            with (self.subTest(signal=signal), patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_run"),
                  patch.object(recovery, "main_event", return_value=event),
                  patch.object(recovery, "action_read") as api,
                  patch.object(recovery.subprocess, "run") as dispatch):
                with self.assertRaisesRegex(ValueError, "Untrusted workflow completion"):
                    recovery.reconcile()
                api.assert_not_called()
                dispatch.assert_not_called()

    def test_recovery_allocates_the_old_candidate_from_the_current_trusted_checkout(self):
        source = recovery.VERSION_FAILURE_SOURCE
        prior = "fc0dcc16b4ab9ce8adc1491612b4ae7f0c4f9170"
        history = [record(ALPHA + "8", prior, short=True)]
        env = dict(MAIN_ENV, GITHUB_EVENT_NAME="repository_dispatch", MERGED_PULL_REQUEST="51")
        with (patch.dict(os.environ, **env),
              patch.object(publisher, "candidate_version_seed", side_effect={
                  source.commit: ALPHA + "1", LAST: "5.0.0-beta.1"}.get) as seed,
              patch.object(recovery, "require_resume_source", return_value=source) as proof,
              patch.object(publisher, "git", side_effect=[LAST, f"{source.commit}\n{prior}"]),
              patch.object(publisher, "merged_pull_request", return_value=51),
              patch.object(publisher, "release_records", return_value=history),
              patch.object(publisher, "remote_tag_refs", return_value={"refs/tags/v5.0.0-alpha.8": prior}),
              patch.object(publisher, "verify_tag") as verify):
            self.assertEqual(publisher.allocate_version(REPOSITORY, source.commit), ALPHA + "9")
            proof.assert_called_once_with(source.commit)
            seed.assert_called_once_with(source.commit)
            verify.assert_called_with(REPOSITORY, "v5.0.0-alpha.9", source.commit)
        with (patch.dict(os.environ, **env),
              patch.object(recovery, "require_resume_source", return_value=source),
              patch.object(publisher, "git", return_value=source.commit),
              patch.object(publisher, "release_records") as history):
            with self.assertRaisesRegex(ValueError, "upstream main checkout"):
                publisher.allocate_version(REPOSITORY, source.commit)
            history.assert_not_called()

    def test_published_recovery_never_allocates_or_builds_again(self):
        history = [record(ALPHA + "3", NEXT, short=True)]
        with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch", MERGED_PULL_REQUEST="45", GITHUB_SHA=LAST),
              patch.object(recovery, "require_resume_source"),
              patch.object(publisher, "git", return_value=LAST),
              patch.object(publisher, "merged_pull_request", return_value=45),
              patch.object(publisher, "release_records", return_value=history),
              patch.object(publisher, "select_version") as allocate):
            self.assertIsNone(publisher.allocate_version(REPOSITORY, NEXT))
        allocate.assert_not_called()
