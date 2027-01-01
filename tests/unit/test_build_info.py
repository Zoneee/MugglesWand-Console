import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from console import build_info
from console.build_info import BuildInfo, version_order


class BuildInfoTests(unittest.TestCase):
    def test_prerelease_order_is_numeric_with_formal_release_last(self):
        ascending = ["4.99.99", "5.0.0-alpha.1", "5.0.0-alpha.2", "5.0.0-alpha.10",
                     "5.0.0-beta.1", "5.0.0-rc.1", "5.0.0", "5.0.1-alpha.1"]
        self.assertEqual(sorted(reversed(ascending), key=version_order), ascending)
        for version in ("5.0", "05.0.0", "5.0.0-alpha.01", "5.0.0-alpha.10000", "5.0.0-rc", "65536.0.0"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                version_order(version)

    def test_short_public_names_and_distinct_historical_identity(self):
        alpha = BuildInfo("5.0.0-alpha.1", "2026-12-29", "a" * 40)
        next_commit = BuildInfo(alpha.version, alpha.build_date, "b" * 40)
        stable = BuildInfo("5.0.0", alpha.build_date, alpha.commit)
        self.assertEqual(BuildInfo.from_dict(alpha.as_dict()), alpha)
        self.assertEqual(alpha.archive("Console"),
                         "MugglesWand-Console-5.0.0-alpha.1.zip")
        self.assertEqual(alpha.archive("Training"), "MugglesWand-Training-5.0.0-alpha.1.zip")
        self.assertEqual(alpha.release_title, "MugglesWand Console 5.0.0-alpha.1")
        self.assertEqual(alpha.archive("Console", historical=True),
                         "MugglesWand-Console-v5.0.0-alpha.1-20261229.gaaaaaaaaaaaa-windows-x64.zip")
        self.assertEqual(alpha.release_tag, "v5.0.0-alpha.1")
        self.assertEqual(stable.release_tag, "v5.0.0")
        self.assertEqual(alpha.release_tag, next_commit.release_tag)
        self.assertNotEqual(alpha.build_id, next_commit.build_id)
        self.assertTrue(alpha.historical_tag.endswith(alpha.commit))
        self.assertTrue(alpha.prerelease)
        self.assertFalse(stable.prerelease)
        for wrong in ({"build_id": "other"}, {"build_date": "2026-02-30"}, {"short_commit": "f" * 12},
                      {"prerelease": 1}, {"version": "5.0.0"}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                BuildInfo.from_dict(alpha.as_dict() | wrong)

    def test_read_only_source_and_frozen_builds(self):
        build = BuildInfo(build_info.VERSION, "2026-12-29", "a" * 40)
        self.addCleanup(build_info.get_build_info.cache_clear)
        build_info.get_build_info.cache_clear()
        with patch.object(build_info, "BUNDLE", None):
            self.assertEqual(build_info.get_build_info(), BuildInfo(build_info.VERSION))
        with TemporaryDirectory() as directory, patch.object(build_info, "BUNDLE", Path(directory)):
            manifest = Path(directory) / build_info.BUNDLE_MANIFEST
            build_info.get_build_info.cache_clear()
            manifest.write_text(json.dumps({"console_build": build.as_dict(), "console_commit": build.commit}),
                                encoding="utf-8")
            data = build_info.get_build_info().as_dict()
            data["version"] = "changed by caller"
            self.assertEqual(build_info.get_build_info(), build)
            build_info.get_build_info.cache_clear()
            manifest.write_text(json.dumps({"console_build": build.as_dict(), "console_commit": "b" * 40}),
                                encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match"):
                build_info.get_build_info()
