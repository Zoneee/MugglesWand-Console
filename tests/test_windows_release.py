"""Publication cannot advance without the exact tested asset and release inputs."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_STORED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "release"))
import build_windows as build
import publish_windows as release


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_program_inputs_and_archive_exclude_firmware_tools(self):
        with self.assertRaisesRegex(ValueError, r"Visual C\+\+"):
            build.check_inputs({"default_data": {"repository": "test/test"}})
        for member in ("project/2.Firmware/src/Config.h", "python/Lib/site-packages/platformio/__init__.py",
                       "assets/candidate.bin", "toolchain-xtensa/gcc.exe"):
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, "unexpected"):
                build.validate_package_members([member])

    def test_archive_reaching_the_single_asset_limit_is_not_left_behind(self):
        folder = self.folder / "stage"
        folder.mkdir()
        (folder / "payload.exe").write_bytes(b"windows fixture payload")
        archive = self.folder / build.ARCHIVE
        with patch.object(build, "MAX_BYTES", 16):
            with self.assertRaisesRegex(ValueError, "2 GiB"):
                build.zip_release(folder, archive)
        self.assertFalse(archive.exists())

    def test_exact_receipt_provenance_and_bytes_are_required(self):
        commit, fingerprint = "a" * 40, "b" * 64
        candidate = self.folder / build.ARCHIVE
        with ZipFile(candidate, "x", compression=ZIP_STORED) as output:
            output.writestr("BUNDLE.json", json.dumps(
                {"console_commit": commit, "package_fingerprint": fingerprint,
                 "layout": build.PACKAGE_LAYOUT}))
        receipt = self.folder / "verified-windows.json"
        proof = {"console_commit": commit, "package_fingerprint": fingerprint, "package_layout": build.PACKAGE_LAYOUT,
                 "bytes": candidate.stat().st_size, "zip_sha256": build.sha(candidate),
                 "gui": "passed", "offline_training": "passed", "model_protocol": "passed",
                 "protocol_evidence": {"model_install_version": 1}, "model_bundle_sha256": "d" * 64}
        build.write(receipt, proof)
        with (patch.object(release, "git", return_value=commit),
              patch.object(release, "package_fingerprint", return_value=fingerprint)):
            self.assertEqual(release.validated_candidate(self.folder, commit)[0], candidate)
            build.write(receipt, dict(proof, zip_sha256="0" * 64))
            with self.assertRaisesRegex(ValueError, "does not match"):
                release.validated_candidate(self.folder, commit)
            with ZipFile(candidate, "w", compression=ZIP_STORED) as output:
                output.writestr("BUNDLE.json", json.dumps(
                    {"console_commit": commit, "package_fingerprint": fingerprint,
                     "layout": build.PACKAGE_LAYOUT, "test_only": True}))
            build.write(receipt, dict(proof, bytes=candidate.stat().st_size, zip_sha256=build.sha(candidate)))
            with self.assertRaisesRegex(ValueError, "rehearsal ZIP cannot be published"):
                release.validated_candidate(self.folder, commit)

    def test_missing_physical_acceptance_and_direct_push_block_publication(self):
        with patch.object(release, "RELEASE", self.folder):
            with self.assertRaisesRegex(ValueError, "real-wand"):
                release.verify_acceptance("a" * 64, "b" * 40)
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push"), patch.object(release, "gh") as gh:
            with self.assertRaisesRegex(ValueError, "requires a merged pull request"):
                release.publish("Zoneee/MugglesWand-Console", "a" * 40, self.folder, 0, "b" * 64)
            gh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
