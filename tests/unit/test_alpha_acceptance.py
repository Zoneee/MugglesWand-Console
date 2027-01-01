from copy import deepcopy
import unittest

from release.alpha_acceptance import FEEDBACK_PAGES, check_feedback


class AlphaAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.commit = "a" * 40
        self.build = {"commit": self.commit, "version": "5.0.0-alpha.1",
                      "build_date": "2026-12-29", "short_commit": self.commit[:12],
                      "build_id": "5.0.0-alpha.1+20261229.gaaaaaaaaaaaa", "prerelease": True}
        self.manifest = {"console_build": deepcopy(self.build), "console_commit": self.commit}
        self.index = {"records": [
            {"context": {"page": page}, "trigger": "F8", "console_build": deepcopy(self.build),
             "environment": {"build": self.commit, "console_version": self.build["version"]}}
            for page in FEEDBACK_PAGES
        ]}
        self.title = f"MugglesWand Console {self.build['version']}"
        self.report = "魔杖控制中心 · 问题现场\n" + "".join(
            f"\n记录 {page}\n构建 {self.build['build_id']} · 提交 {self.commit}\n"
            for page in FEEDBACK_PAGES
        )

    def check(self):
        return check_feedback(self.manifest, self.index, self.title, self.report, self.commit)

    def test_observed_candidate_identity_matches(self):
        self.assertEqual(self.check(), self.build)

    def test_old_commit_cannot_pass_with_copied_build_in_other_surfaces(self):
        self.index["records"][1]["console_build"]["commit"] = "b" * 40
        with self.assertRaisesRegex(ValueError, "record does not match"):
            self.check()

    def test_stale_window_fails_even_if_manifest_and_feedback_agree(self):
        self.title = "MugglesWand Console 5.0.0-alpha.1+20261229.gbbbbbbbbbbbb"
        with self.assertRaisesRegex(ValueError, "window title does not match"):
            self.check()

    def test_duplicate_page_cannot_pass_as_two_records(self):
        self.index["records"][1] = deepcopy(self.index["records"][0])
        with self.assertRaisesRegex(ValueError, "repeated"):
            self.check()

    def test_readable_report_must_identify_every_record(self):
        self.report += "\n记录 额外的旧记录"
        with self.assertRaisesRegex(ValueError, "readable F8 report"):
            self.check()
