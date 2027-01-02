"""Exercise release allocation with synthetic GitHub history and main commits."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from console.build_info import BuildInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "release"))
import publish_windows as publisher
import resume_windows as recovery
from release_version import FAILED_RELEASE_RUNS, published_tags, select_version

DATE = "2026-12-30"
ALPHA = "5.0.0-alpha."
ALPHA_SEED = ALPHA + "1"
NEW, NEXT = "a" * 40, "b" * 40
PR40 = "ebd88f91693493366592b463cf61f47139279677"
PR39 = "75b79e8e0d40d697e1da00dca896e9d7f8642cbb"
PR43 = "2e06cf9d8f67a05741ecb21ca8f4aa8397255831"
ANCHOR = "07ddb5286b8f9f2e19931ec241ff5ae4c090c4c1"


def record(version, commit, *, draft=False, short=False):
    info = BuildInfo(version, DATE, commit)
    return {"tag_name": info.release_tag if short else info.historical_tag, "target_commitish": commit,
            "prerelease": info.prerelease, "draft": draft}


class VersionSequenceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(publisher, "candidate_version_seed", return_value=ALPHA + "1"))

    def test_mixed_tag_history_allocates_short_alpha_and_stable_revisions(self):
        for previous, current, following, seed in (
            (ALPHA + "2", ALPHA + "3", ALPHA + "4", ALPHA + "1"),
            ("5.0.0", "5.0.1", "5.0.2", "5.0.0"),
        ):
            with self.subTest(seed=seed):
                history = [record(previous, ANCHOR)]
                self.assertEqual(select_version(history, NEW, seed), current)
                draft = record(current, NEW, draft=True, short=True)
                self.assertEqual(select_version([*history, draft], NEW, seed), current)
                with self.assertRaisesRegex(ValueError, "already assigned"):
                    select_version([*history, draft], NEXT, seed)
                public = dict(draft, draft=False)
                self.assertEqual(select_version([*history, public], NEXT, seed), following)
                self.assertEqual(select_version([*history, public], ANCHOR, seed), previous)
                self.assertEqual(published_tags([*history, public]), {
                    ANCHOR: history[0]["tag_name"], NEW: f"v{current}",
                })
                with self.assertRaisesRegex(ValueError, "same short"):
                    select_version([public, dict(public, target_commitish=NEXT)], NEXT, seed)
                with self.assertRaisesRegex(ValueError, "full target"):
                    select_version([dict(public, target_commitish="main")], NEXT, seed)

    def test_short_alpha_alias_uses_the_exact_peeled_tag_for_version_and_predecessor(self):
        alpha7 = record(ALPHA + "7", ANCHOR, short=True) | {"target_commitish": "main"}
        tag_ref = "refs/tags/" + alpha7["tag_name"]
        annotated = {tag_ref: "c" * 40, tag_ref + "^{}": ANCHOR}
        history = [record(ALPHA + "6", "d" * 40), alpha7]
        with (patch.object(publisher, "remote_tag_refs", return_value=annotated),
              patch.object(publisher, "is_commit_object", side_effect=lambda oid: oid == ANCHOR)):
            bound = publisher.bind_release_targets(publisher.REPOSITORY, history)
            self.assertEqual(select_version(bound, NEW, ALPHA_SEED), ALPHA + "8")
            self.assertEqual(select_version(bound, ANCHOR, ALPHA_SEED), ALPHA + "7")
            self.assertEqual(published_tags(bound)[ANCHOR], alpha7["tag_name"])
        self.assertEqual(alpha7["target_commitish"], "main")

        failures = [
            (alpha7, {}, True, "lacks"),
            (alpha7, {tag_ref + "^{}": ANCHOR}, True, "Invalid upstream ref"),
            (alpha7, {tag_ref: ANCHOR}, False, "available commit"),
            (dict(alpha7, target_commitish=NEXT), annotated, True, "different commit"),
            (dict(alpha7, target_commitish="deadbeef"), annotated, True, "lacks"),
        ]
        for row, refs, commit_object, error in failures:
            with (self.subTest(row=row, refs=refs, commit_object=commit_object),
                  patch.object(publisher, "remote_tag_refs", return_value=refs),
                  patch.object(publisher, "is_commit_object", return_value=commit_object),
                  self.assertRaisesRegex(ValueError, error)):
                publisher.bind_release_targets(publisher.REPOSITORY, [row])
        with self.assertRaisesRegex(ValueError, "same short"):
            publisher.bind_release_targets(publisher.REPOSITORY, [alpha7, dict(alpha7)])
        with (patch.object(publisher, "remote_tag_refs", return_value=annotated),
              patch.object(publisher, "is_commit_object", return_value=True),
              self.assertRaisesRegex(ValueError, "Multiple Console release versions")):
            publisher.bind_release_targets(publisher.REPOSITORY, [alpha7, record(ALPHA + "6", ANCHOR)])
        with self.assertRaisesRegex(ValueError, "Unexpected release history repository"):
            publisher.bind_release_targets("fork/Console", [alpha7])

    def test_short_history_needs_correct_remote_tag_and_drafts_cannot_steal_tags(self):
        for draft in (False, True):
            previous = record(ALPHA + "3", ANCHOR, short=True, draft=draft)
            with (self.subTest(draft=draft),
                  patch.object(publisher, "remote_tag_refs",
                               return_value={"refs/tags/" + previous["tag_name"]: NEXT})):
                with self.assertRaisesRegex(ValueError, "different commit"):
                    publisher.pending_predecessor(publisher.REPOSITORY, NEW, [previous], [], lambda _: False)
        with patch.object(publisher, "remote_tag_refs", return_value={}):
            with self.assertRaisesRegex(ValueError, "missing"):
                publisher.pending_predecessor(
                    publisher.REPOSITORY, NEW, [dict(previous, draft=False)], [], lambda _: False)

    def test_five_public_alpha_ones_are_preserved_and_different_merges_advance(self):
        history = [record(ALPHA + "1", digit * 40) for digit in "12345"]
        before = [row.copy() for row in history]
        for commit, ordinal in ((NEW, 2), (NEXT, 3)):
            version = select_version(history, commit, ALPHA_SEED)
            self.assertEqual(version, ALPHA + str(ordinal))
            self.assertEqual(select_version(history, commit, ALPHA_SEED), version)
            draft = record(version, commit, draft=True)
            self.assertEqual(select_version([*history, draft], commit, ALPHA_SEED), version)
            history.insert(0, dict(draft, draft=False))
        self.assertEqual(history[2:], before)
        self.assertEqual(select_version(history, NEW, ALPHA_SEED), ALPHA + "2")
        self.assertEqual(select_version(history, "3" * 40, ALPHA_SEED), ALPHA_SEED)
        self.assertEqual(select_version(history, NEXT, ALPHA_SEED), ALPHA + "3")

    def test_formal_patch_and_prerelease_series_are_independent(self):
        history = [record("5.0.0", "1" * 40), record("5.0.0-alpha.42", "2" * 40),
                   record("4.4.99", "3" * 40), record("5.1.20", "4" * 40)]
        self.assertEqual(select_version(history, NEW, "5.0.0"), "5.0.1")
        history.append(record("5.0.1", NEW))
        self.assertEqual(select_version(history, NEXT, "5.0.0"), "5.0.2")
        self.assertEqual(select_version(history, NEW, "5.0.0"), "5.0.1")
        self.assertEqual(select_version([], NEXT, "5.0.0"), "5.0.0")

    def test_numeric_order_or_a_higher_draft_does_not_affect_the_next_release(self):
        history = [record(ALPHA + "9", "1" * 40), record(ALPHA + "10", "2" * 40),
                   record(ALPHA + "99", "3" * 40, draft=True), record("5.0.0-beta.41", "4" * 40)]
        self.assertEqual(select_version(history, NEW, ALPHA_SEED), ALPHA + "11")
        for version in (ALPHA + "9999", "5.0.65535"):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "exceeds Windows"):
                select_version([record(version, "5" * 40)], NEW,
                               ALPHA + "1" if "-" in version else "5.0.0")

    def test_conflicting_drafts_or_multiple_records_fail_closed(self):
        first = record(ALPHA + "1", "1" * 40)
        ours = record(ALPHA + "2", NEW, draft=True)
        theirs = record(ALPHA + "2", NEXT, draft=True)
        with self.assertRaisesRegex(ValueError, "assigned to a different Console commit"):
            select_version([first, ours, theirs], NEW, ALPHA_SEED)
        with self.assertRaisesRegex(ValueError, "Multiple release versions"):
            select_version([first, ours, record(ALPHA + "3", NEW)], NEW, ALPHA_SEED)
        with self.assertRaisesRegex(ValueError, "draft disagrees"):
            select_version([first, ours, record(ALPHA + "2", NEXT)], NEW, ALPHA_SEED)
        with self.assertRaisesRegex(ValueError, "Inconsistent Console release record"):
            select_version([first, dict(ours, target_commitish=NEXT)], NEW, ALPHA_SEED)

    def test_legacy_link_counts_as_a_completed_predecessor_without_claiming_a_version(self):
        legacy = {"tag_name": "windows-" + NEW, "target_commitish": NEW, "draft": False}
        self.assertEqual(published_tags([legacy]), {NEW: "windows-" + NEW})
        self.assertEqual(select_version([legacy], NEXT, ALPHA_SEED), ALPHA_SEED)

    def test_adjacent_merge_defers_once_before_previous_release(self):
        initial = record(ALPHA + "1", ANCHOR)
        pending = record(ALPHA + "2", NEW, draft=True)
        direct_push = "2" * 40
        ancestors = f"{NEXT}\n{direct_push}\n{NEW}\n{ANCHOR}"
        for records, expected in (([initial], None), ([initial, pending], None),
                                  ([initial, dict(pending, draft=False)], ALPHA + "3")):
            with (self.subTest(records=records), patch.dict(os.environ, MERGED_PULL_REQUEST="24"),
                  patch.object(publisher, "require_main_push"),
                  patch.object(publisher, "git", side_effect=[NEXT, ancestors]),
                  patch.object(publisher, "merged_pull_request", side_effect={NEXT: 24, NEW: 23}.get),
                  patch.object(publisher, "release_records", return_value=records) as history,
                  patch("resume_windows.source_run", return_value={"id": 7, "status": "in_progress"}),
                  patch.object(publisher.time, "sleep") as wait,
                  patch.object(publisher, "verify_tag") as verify):
                if expected is None:
                    with self.assertRaisesRegex(publisher.PublicationDeferred, f"{NEW}.*run 7"):
                        publisher.allocate_version(publisher.REPOSITORY, NEXT)
                    verify.assert_not_called()
                else:
                    self.assertEqual(publisher.allocate_version(publisher.REPOSITORY, NEXT), expected)
                    verify.assert_called_with(publisher.REPOSITORY, f"v{expected}", NEXT)
                history.assert_called_once()
                wait.assert_not_called()

    def test_unknown_predecessor_defers_without_allocating(self):
        with (patch.dict(os.environ, MERGED_PULL_REQUEST="24"),
              patch.object(publisher, "require_main_push"),
              patch.object(publisher, "git", side_effect=[NEXT, f"{NEXT}\n{NEW}"]),
              patch.object(publisher, "merged_pull_request", side_effect=[24, 23]),
              patch.object(publisher, "release_records", return_value=[]),
              patch("resume_windows.source_run", return_value=None),
              patch.object(publisher, "select_version", new_callable=Mock) as allocate):
            with self.assertRaisesRegex(publisher.PublicationDeferred, f"{NEW}.*run unknown"):
                publisher.allocate_version(publisher.REPOSITORY, NEXT)
        allocate.assert_not_called()

    def test_item_89_chain_rechecks_authorized_failures_and_the_public_anchor(self):
        self.assertEqual(FAILED_RELEASE_RUNS, {
            PR40: 53104447101, PR39: 53104492445, PR43: 53107644033,
        })
        expected_chain = (NEW, PR43, PR39, PR40, ANCHOR)
        public = record(ALPHA + "1", ANCHOR)
        for settled, blocked in (([], PR43), ([PR43], PR39), ([PR43, PR39, PR40], None)):
            with (self.subTest(settled=settled), patch.dict(os.environ, MERGED_PULL_REQUEST="44"),
                  patch.object(publisher, "require_main_push"),
                  patch.object(publisher, "git", side_effect=[NEW, "\n".join(expected_chain)]),
                  patch.object(publisher, "merged_pull_request", return_value=44),
                  patch.object(publisher, "release_records", return_value=[public]),
                  patch.object(publisher, "remote_tag_refs", return_value={public["tag_name"]: ANCHOR}),
                  patch.object(publisher, "failed_main_run", side_effect=lambda _, sha, __: sha in settled),
                  patch("resume_windows.source_run", return_value={"id": 8, "status": "in_progress"}),
                  patch.object(publisher.time, "sleep") as wait,
                  patch.object(publisher, "verify_tag") as verify):
                if blocked:
                    with self.assertRaisesRegex(publisher.PublicationDeferred, f"{blocked}.*run 8"):
                        publisher.allocate_version(publisher.REPOSITORY, NEW)
                else:
                    self.assertEqual(publisher.allocate_version(publisher.REPOSITORY, NEW), ALPHA + "2")
                    verify.assert_called_with(publisher.REPOSITORY, "v" + ALPHA + "2", NEW)
                wait.assert_not_called()

    def test_unlisted_release_draft_and_occupied_tags_never_use_the_exception(self):
        public = record(ALPHA + "1", ANCHOR)
        draft = record(ALPHA + "2", PR43, draft=True)
        older_public = dict(draft, draft=False)
        tag_cases = (
            ({}, [public], NEXT, NEXT),
            ({}, [public, draft], PR43, PR43),
            ({"refs/tags/alpha-candidate": PR43}, [public], PR43, PR43),
            ({"refs/tags/" + draft["tag_name"]: NEXT}, [public], PR43, PR43),
            ({}, [public, older_public], PR43, None),
        )
        for refs, records, ancestor, expected in tag_cases:
            with (self.subTest(refs=refs, records=records, ancestor=ancestor),
                  patch.object(publisher, "remote_tag_refs", return_value=refs),
                  patch.object(publisher, "failed_main_run") as check,
                  patch.object(publisher, "verify_tag") as verify):
                prior = publisher.pending_predecessor(
                    publisher.REPOSITORY, NEW, records, [ancestor, ANCHOR], lambda _: True)
                self.assertEqual(prior, expected)
                check.assert_not_called()
                if expected is None:
                    verify.assert_called_once_with(publisher.REPOSITORY, older_public["tag_name"], PR43, required=True)
                    self.assertEqual(select_version(records, NEW, ALPHA_SEED), ALPHA + "3")

    def test_run_identity_terminal_test_failure_and_no_retry_are_required(self):
        run_id = 53107644033
        old_run = dict(id=run_id, head_sha=PR43, head_branch="main", event="push",
                       status="completed", conclusion="failure", run_attempt=1)
        run_list = dict(total_count=1, workflow_runs=[old_run])
        jobs = [
            dict(name=name, status="completed", conclusion=conclusion, head_sha=PR43, run_id=run_id)
            for name, conclusion in (("merged-main", "success"), ("tests (ubuntu-latest)", "failure"),
                                     ("publish", "skipped"), ("tests (windows-2025)", "success"))
        ]
        job_list = dict(total_count=len(jobs), jobs=jobs)
        retry = dict(total_count=1, workflow_runs=[dict(old_run, status="queued", run_attempt=2)])
        for responses, expected in (
            ([run_list, job_list, run_list], True),
            ([retry], False),
            ([dict(total_count=2, workflow_runs=[old_run, dict(old_run, id=99, status="in_progress")])], False),
            ([dict(total_count=1, workflow_runs=[dict(old_run, head_sha=PR39)])], False),
            ([dict(total_count=0, workflow_runs=[])], False),
            ([run_list, dict(job_list, jobs=[jobs[0], dict(jobs[1], conclusion="success"), *jobs[2:]])], False),
            ([run_list, dict(job_list, jobs=[*jobs[:2], dict(jobs[2], conclusion="failure"), jobs[3]])], False),
            ([run_list, dict(job_list, jobs=[*jobs[:3], dict(jobs[3], conclusion=None)])], False),
            ([run_list, job_list, retry], False),
        ):
            with (self.subTest(responses=responses),
                  patch.object(recovery, "action_read", side_effect=responses) as api):
                self.assertIs(publisher.failed_main_run(publisher.REPOSITORY, PR43, run_id), expected)
                self.assertTrue(all(not call.kwargs for call in api.call_args_list))
                if expected:
                    self.assertIn(f"/runs/{run_id}/attempts/1/jobs?", api.call_args_list[1].args[0])

class CandidateSeedTests(unittest.TestCase):
    def test_pr_rehearsal_freezes_first_beta_without_advancing_the_stage(self):
        for seed, expected in ((ALPHA_SEED, ALPHA + "2"),
                               ("5.0.0-beta.1", "5.0.0-beta.1"),
                               ("5.0.0-beta.2", "5.0.0-beta.3")):
            with (self.subTest(seed=seed),
                  patch.object(publisher, "candidate_version_seed", return_value=seed),
                  patch.object(publisher, "candidate_build", return_value=BuildInfo(seed, DATE, NEW)) as build):
                self.assertEqual(publisher.rehearsal_version(NEW), expected)
                if seed == "5.0.0-beta.1":
                    build.assert_not_called()
                else:
                    build.assert_called_once_with(NEW, seed, seed=seed)

    def test_candidate_git_object_contains_one_literal_seed(self):
        cases = (
            ('VERSION = "5.0.0-alpha.1"', "5.0.0-alpha.1"),
            ('VERSION = "5.0.0-beta.1"', "5.0.0-beta.1"),
            ('OTHER = "5.0.0-beta.1"', None),
            ('VERSION = "5.0.0-beta." + "1"', None),
            ('VERSION = "5.0.0-invalid.1"', None),
            ('VERSION = "5.0.0-alpha.1"\nVERSION = "5.0.0-beta.1"', None),
            ('if flag:\n    VERSION = "5.0.0-alpha.1"', None),
            ('VERSION = "5.0.0-alpha.1"\nfrom config import seed as VERSION', None),
            ('VERSION = "5.0.0-alpha.1"\nif flag:\n    VERSION += "2"', None),
        )
        for contents, expected in cases:
            with self.subTest(contents=contents), patch.object(publisher, "git", return_value=contents) as git:
                if expected:
                    self.assertEqual(publisher.candidate_version_seed(NEW), expected)
                else:
                    with self.assertRaises(ValueError):
                        publisher.candidate_version_seed(NEW)
                git.assert_called_once_with("show", f"{NEW}:console/build_info.py")
        with patch.object(publisher, "git") as git, self.assertRaisesRegex(ValueError, "full candidate"):
            publisher.candidate_version_seed("main")
        git.assert_not_called()
