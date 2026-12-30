"""Exercise release allocation with synthetic GitHub history and main commits."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from console.build_info import BuildInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "release"))
import publish_windows as publisher
from release_version import published_tags, select_version

DATE = "2026-12-30"
ALPHA = "5.0.0-alpha."
NEW, NEXT = "a" * 40, "b" * 40


def record(version, commit, *, draft=False):
    info = BuildInfo(version, DATE, commit)
    return {"tag_name": info.release_tag, "target_commitish": commit,
            "prerelease": info.prerelease, "draft": draft}


class VersionSequenceTests(unittest.TestCase):
    def test_five_public_alpha_ones_are_preserved_and_different_merges_advance(self):
        history = [record(ALPHA + "1", digit * 40) for digit in "12345"]
        before = [row.copy() for row in history]
        for commit, ordinal in ((NEW, 2), (NEXT, 3)):
            version = select_version(history, commit)
            self.assertEqual(version, ALPHA + str(ordinal))
            self.assertEqual(select_version(history, commit), version)
            draft = record(version, commit, draft=True)
            self.assertEqual(select_version([*history, draft], commit), version)
            history.insert(0, dict(draft, draft=False))
        self.assertEqual(history[2:], before)
        self.assertEqual(select_version(history, NEW), ALPHA + "2")
        self.assertEqual(select_version(history, "3" * 40), ALPHA + "1")
        self.assertEqual(select_version(history, NEXT), ALPHA + "3")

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
        self.assertEqual(select_version(history, NEW), ALPHA + "11")
        for version in (ALPHA + "9999", "5.0.65535"):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "exceeds Windows"):
                select_version([record(version, "5" * 40)], NEW,
                               ALPHA + "1" if "-" in version else "5.0.0")

    def test_conflicting_drafts_or_multiple_records_fail_closed(self):
        first = record(ALPHA + "1", "1" * 40)
        ours = record(ALPHA + "2", NEW, draft=True)
        theirs = record(ALPHA + "2", NEXT, draft=True)
        with self.assertRaisesRegex(ValueError, "assigned to a different Console commit"):
            select_version([first, ours, theirs], NEW)
        with self.assertRaisesRegex(ValueError, "Multiple release versions"):
            select_version([first, ours, record(ALPHA + "3", NEW)], NEW)
        with self.assertRaisesRegex(ValueError, "draft disagrees"):
            select_version([first, ours, record(ALPHA + "2", NEXT)], NEW)
        with self.assertRaisesRegex(ValueError, "Inconsistent Console release record"):
            select_version([first, dict(ours, target_commitish=NEXT)], NEW)

    def test_legacy_link_counts_as_a_completed_predecessor_without_claiming_a_version(self):
        legacy = {"tag_name": "windows-" + NEW, "target_commitish": NEW, "draft": False}
        self.assertEqual(published_tags([legacy]), {NEW: "windows-" + NEW})
        self.assertEqual(select_version([legacy], NEXT), ALPHA + "1")

    def test_adjacent_merge_waits_even_if_its_workflow_starts_first(self):
        initial = record(ALPHA + "1", "1" * 40)
        pending = record(ALPHA + "2", NEW, draft=True)
        history = [initial]
        direct_push = "2" * 40

        def former_merge(commit):
            return {NEXT: 24, NEW: 23}.get(commit)

        def advance_earlier_workflow(_delay):
            if pending not in history:
                self.assertEqual(select_version(history, NEW), ALPHA + "2")
                history.append(pending)
            else:
                history[history.index(pending)] = dict(pending, draft=False)

        with (patch.dict(os.environ, MERGED_PULL_REQUEST="24"),
              patch.object(publisher, "require_main_push"),
              patch.object(publisher, "git", side_effect=[NEXT, f"{NEXT}\n{direct_push}\n{NEW}\n{'1' * 40}"]),
              patch.object(publisher, "merged_pull_request", side_effect=former_merge) as merges,
              patch.object(publisher, "release_records", side_effect=lambda _repo: list(history)),
              patch.object(publisher.time, "sleep", side_effect=advance_earlier_workflow) as wait,
              patch.object(publisher, "verify_tag") as verify):
            self.assertEqual(publisher.allocate_version(publisher.REPOSITORY, NEXT), ALPHA + "3")
        self.assertEqual([call.args[0] for call in merges.call_args_list], [NEXT, direct_push, NEW])
        self.assertEqual(wait.call_count, 2)
        verify.assert_called_once_with(publisher.REPOSITORY, pending["tag_name"], NEW, required=True)

    def test_unpublished_predecessor_times_out_without_allocating(self):
        with (patch.dict(os.environ, MERGED_PULL_REQUEST="24"),
              patch.object(publisher, "require_main_push"),
              patch.object(publisher, "git", side_effect=[NEXT, f"{NEXT}\n{NEW}"]),
              patch.object(publisher, "merged_pull_request", side_effect=[24, 23]),
              patch.object(publisher, "release_records", return_value=[]),
              patch.object(publisher.time, "monotonic", side_effect=[0, 81 * 60]),
              patch.object(publisher, "select_version", new_callable=Mock) as allocate):
            with self.assertRaisesRegex(ValueError, f"{NEW} is still unpublished"):
                publisher.allocate_version(publisher.REPOSITORY, NEXT)
        allocate.assert_not_called()
