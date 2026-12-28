"""Publication cannot advance without the exact tested asset and release inputs."""
import io
import json
from importlib.metadata import PathDistribution
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZIP_STORED, ZipFile

from dataclasses import asdict
from training_runtime import TrainingAsset

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "release"))
import build_windows as build
import publish_windows as release


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_program_inputs_and_archive_exclude_firmware_tools(self):
        with self.assertRaisesRegex(ValueError, "embedded Python"):
            build.check_inputs({"default_data": {"repository": "test/test"}})
        for member in ("project/2.Firmware/src/Config.h", "python/Lib/site-packages/platformio/__init__.py",
                       "project/candidate.bin", "program/toolchain-xtensa/gcc.exe",
                       "program/_internal/VCRUNTIME140.dll", "program/_internal/msvcp140_1.dll"):
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, "unexpected"):
                build.validate_package_members([member])
        with self.assertRaisesRegex(ValueError, "unexpected"):
            build.validate_package_members(
                ["python/Lib/site-packages/numpy.libs/msvcp140-" + "a" * 32 + ".dll"], training=True)
        with self.assertRaisesRegex(ValueError, "unexpected"):
            build.validate_package_members(["python/Lib/site-packages/setuptools/cli-32.exe"], training=True)
        build.validate_package_members(["python/python.exe"], training=True)

    def test_pinned_fetch_retries_a_transient_error_and_partial_download(self):
        url = "https://example.test/input"
        target = self.folder / "input"

        class Response(io.BytesIO):
            headers = {"Content-Length": "5"}

        errors = [HTTPError(url, 503, "transient", {}, None), Response(b"short"[:2]), Response(b"exact")]
        with (patch.object(build, "urlopen", side_effect=errors) as fetch,
              patch.object(build.time, "sleep")):
            build.download(url, target)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(target.read_bytes(), b"exact")
        self.assertEqual(list(self.folder.iterdir()), [target])

    def test_archive_reaching_the_single_asset_limit_is_not_left_behind(self):
        folder = self.folder / "stage"
        folder.mkdir()
        (folder / "payload.exe").write_bytes(b"windows fixture payload")
        archive = self.folder / build.ARCHIVE
        with patch.object(build, "MAX_BYTES", 16):
            with self.assertRaisesRegex(ValueError, "2 GiB"):
                build.zip_release(folder, archive)
        self.assertFalse(archive.exists())

    def test_source_license_is_packaged_only_for_the_exact_locked_wheel(self):
        dist_info = self.folder / "site/keras-3.16.0.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text(
            "Name: keras\nVersion: 3.16.0\nLicense: Apache License 2.0\n", encoding="utf-8")
        installed = [PathDistribution(dist_info)]
        stage = self.folder / "bundle"
        output = stage / "licenses/training"
        pin = build.read(build.RELEASE / "windows-inputs.json")["wheel_licenses"]["keras"]
        report = {"install": [{"metadata": {"name": "keras", "version": "3.16.0"}, "download_info": {
            "url": pin["wheel_url"], "archive_info": {"hashes": {"sha256": pin["wheel_sha256"]}},
        }}]}
        material = self.folder / "upstream-LICENSE"
        # The fixture stands in for bytes received at the pinned HTTPS URL.
        material.write_bytes(b"upstream license fixture\n")
        fixture_pin = dict(pin, sha256=build.sha(material))

        def download(url, path):
            self.assertEqual(url, pin["source"])
            path.write_bytes(material.read_bytes())

        with patch.object(build, "download", side_effect=download):
            inventory = build.licenses_for_wheels(
                installed, output, pins={"keras": fixture_pin}, pip_report=report)
        build.write(stage / "BUNDLE.json", {"training_wheels": inventory})
        archive = self.folder / build.ARCHIVE
        build.zip_release(stage, archive)
        with ZipFile(archive) as zipped:
            evidence = json.loads(zipped.read("BUNDLE.json"))["training_wheels"][0]["pinned_license"]
            self.assertEqual(evidence["wheel_sha256"], pin["wheel_sha256"])
            self.assertEqual(evidence["source"], pin["source"])
            self.assertEqual(evidence["sha256"], fixture_pin["sha256"])
            self.assertEqual(zipped.read("licenses/" + evidence["path"]), material.read_bytes())

        with self.assertRaisesRegex(ValueError, "No redistribution notice found for keras"):
            build.licenses_for_wheels(installed, output, pip_report=report)
        report["install"][0]["download_info"]["archive_info"]["hashes"]["sha256"] = "0" * 64
        with patch.object(build, "download") as fetch:
            with self.assertRaisesRegex(ValueError, "Installed wheel does not match"):
                build.licenses_for_wheels(installed, output, pins={"keras": fixture_pin}, pip_report=report)
            fetch.assert_not_called()
        report["install"][0]["download_info"]["archive_info"]["hashes"]["sha256"] = pin["wheel_sha256"]
        with patch.object(build, "download", side_effect=download):
            with self.assertRaisesRegex(ValueError, "Pinned license digest mismatch"):
                build.licenses_for_wheels(installed, output, pins={"keras": pin}, pip_report=report)
        with patch.object(build, "download", side_effect=FileNotFoundError("upstream LICENSE unavailable")):
            with self.assertRaisesRegex(FileNotFoundError, "LICENSE unavailable"):
                build.licenses_for_wheels(installed, output, pins={"keras": pin}, pip_report=report)

    def test_license_outside_dist_info_comes_from_the_pinned_wheel_member(self):
        site = self.folder / "site"
        dist_info = site / "tensorflow_cpu-2.18.1.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text(
            "Name: tensorflow_cpu\nVersion: 2.18.1\nLicense: Apache 2.0\n", encoding="utf-8")
        installed = [PathDistribution(dist_info)]
        pin = build.read(build.RELEASE / "windows-inputs.json")["wheel_licenses"]["tensorflow-cpu"]
        report = {"install": [{"metadata": {"name": "tensorflow_cpu", "version": "2.18.1"}, "download_info": {
            "url": pin["wheel_url"], "archive_info": {"hashes": {"sha256": pin["wheel_sha256"]}},
        }}]}
        member = site / pin["wheel_member"]
        notices = self.folder / "licenses/training"
        with patch.object(build, "download") as fetch:
            with self.assertRaises(FileNotFoundError):
                build.licenses_for_wheels(installed, notices, pins={"tensorflow-cpu": pin}, pip_report=report)
            member.parent.mkdir(parents=True)
            member.write_bytes(b"embedded license fixture\n")
            with self.assertRaisesRegex(ValueError, "Pinned license digest mismatch"):
                build.licenses_for_wheels(installed, notices, pins={"tensorflow-cpu": pin}, pip_report=report)
            fixture = dict(pin, sha256=build.sha(member))
            rows = build.licenses_for_wheels(
                installed, notices, pins={"tensorflow-cpu": fixture}, pip_report=report)
            fetch.assert_not_called()
        evidence = rows[0]["pinned_license"]
        self.assertEqual(evidence["wheel_member"], pin["wheel_member"])
        self.assertEqual((notices.parent / evidence["path"]).read_bytes(), member.read_bytes())

    def test_exact_receipt_provenance_and_bytes_are_required(self):
        commit, fingerprint = "a" * 40, "b" * 64
        console = self.folder / build.ARCHIVE
        training = self.folder / build.ASSET
        metadata = {"console_commit": commit, "python_version": build.VERSION}
        with ZipFile(training, "x", compression=ZIP_STORED) as output:
            output.writestr(build.COMPONENT, json.dumps(metadata))
            output.writestr("licenses/training-provenance.json", json.dumps(
                {"python": {"version": build.VERSION}, "wheels": []}))
        with ZipFile(training) as zipped:
            unpacked = sum(item.file_size for item in zipped.infolist())
        asset = TrainingAsset(commit, build.asset_url(commit), training.stat().st_size,
                              build.sha(training), unpacked, build.VERSION)

        def create_console(*, test_only=False, pin=asset):
            with ZipFile(console, "w", compression=ZIP_STORED) as output:
                output.writestr("BUNDLE.json", json.dumps({
                    "console_commit": commit, "package_fingerprint": fingerprint,
                    "layout": build.PACKAGE_LAYOUT, "test_only": test_only,
                }))
                output.writestr(build.MANIFEST, json.dumps(asdict(pin)))

        def receipt():
            return {
                **dict.fromkeys(release.WINDOWS_CHECKS, "passed"),
                "console_commit": commit, "package_fingerprint": fingerprint,
                "package_layout": build.PACKAGE_LAYOUT, "assets": {
                    path.name: {"bytes": path.stat().st_size, "sha256": build.sha(path)}
                    for path in (console, training)
                },
                "protocol_evidence": {"model_install_version": 1}, "model_bundle_sha256": "d" * 64,
            }

        create_console()
        proof = self.folder / "verified-windows.json"
        inputs = self.folder / "windows-inputs.json"
        build.write(inputs, {"python": {"version": build.VERSION}, "wheel_licenses": {}})
        with (patch.object(release, "git", return_value=commit),
              patch.object(release, "RELEASE", self.folder),
              patch.object(release, "package_fingerprint", return_value=fingerprint)):
            build.write(proof, receipt())
            self.assertEqual(release.validated_candidate(self.folder, commit), receipt()["assets"])
            build.write(proof, dict(receipt(), first_click="failed"))
            with self.assertRaisesRegex(ValueError, "receipt failed"):
                release.validated_candidate(self.folder, commit)
            build.write(proof, receipt())
            create_console(test_only=True)
            with self.assertRaisesRegex(ValueError, "digest does not match"):
                release.validated_candidate(self.folder, commit)
            build.write(proof, receipt())
            with self.assertRaisesRegex(ValueError, "rehearsal ZIP cannot be published"):
                release.validated_candidate(self.folder, commit)
            create_console(pin=TrainingAsset(commit, asset.url, asset.bytes, "0" * 64, unpacked, build.VERSION))
            build.write(proof, receipt())
            with self.assertRaisesRegex(ValueError, "embedded Console pin disagree"):
                release.validated_candidate(self.folder, commit)

    def test_release_resumes_a_partial_draft_asset_pair(self):
        commit = "a" * 40
        tag = f"windows-{commit}"
        assets = {build.ARCHIVE: {"bytes": 100, "sha256": "b" * 64},
                  build.ASSET: {"bytes": 300, "sha256": "c" * 64}}
        records = [{"name": name, "size": data["bytes"], "digest": "sha256:" + data["sha256"],
                    "state": "uploaded"} for name, data in assets.items()]
        draft = {"tag_name": tag, "target_commitish": commit, "assets": records[:1]}
        self.assertEqual(release.verified_release(draft, commit, tag, assets, complete=False), {build.ASSET})
        with self.assertRaisesRegex(ValueError, "missing"):
            release.verified_release(draft, commit, tag, assets)
        self.assertEqual(release.verified_release(dict(draft, assets=records), commit, tag, assets), set())

    def test_software_acceptance_requires_current_sources_and_official_firmware(self):
        record = self.folder / "windows-acceptance.json"
        firmware = "a" * 40
        source = "b" * 64
        host = {"console_commit": "c" * 40, "console_source_sha256": source,
                "firmware_commit": firmware, "model_install_sha256": "d" * 64,
                "scenarios": dict.fromkeys(release.HOST_SCENARIOS, "passed")}
        evidence = {"scope": "software", "physical_hardware": "unverified",
                    "firmware_commit": firmware, "host_integration": host}
        on_main = {"status": "ahead", "merge_base_commit": {"sha": firmware}}
        with (patch.object(release, "RELEASE", self.folder),
              patch.object(release, "console_source_fingerprint", return_value=source),
              patch.object(release, "gh", return_value=json.dumps(on_main)) as gh):
            with self.assertRaisesRegex(ValueError, "Missing companion firmware host integration"):
                release.verify_acceptance()
            build.write(record, dict(evidence, firmware_commit=None))
            with self.assertRaisesRegex(ValueError, "Missing official merged"):
                release.verify_acceptance()
            build.write(record, dict(evidence, firmware_commit="f" * 40))
            with self.assertRaisesRegex(ValueError, "did not test the locked"):
                release.verify_acceptance()
            for invalid in (
                dict(evidence, physical_hardware="passed"),
                dict(evidence, host_integration=dict(host, console_source_sha256="0" * 64)),
                dict(evidence, host_integration=dict(host, scenarios=dict(host["scenarios"], conflict="failed"))),
            ):
                build.write(record, invalid)
                with self.assertRaisesRegex(ValueError, "Host integration evidence is incomplete"):
                    release.verify_acceptance()
            gh.assert_not_called()
            build.write(record, evidence)
            release.verify_acceptance()
            gh.assert_called_once_with("api", f"repos/zou-shui/MugglesWand-src/compare/{firmware}...main")
            gh.return_value = json.dumps({"status": "behind", "merge_base_commit": {"sha": "0" * 40}})
            with self.assertRaisesRegex(ValueError, "official firmware main branch"):
                release.verify_acceptance()

    def test_direct_push_blocks_publication(self):
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push"), patch.object(release, "gh") as gh:
            with self.assertRaisesRegex(ValueError, "requires a merged pull request"):
                release.publish("Zoneee/MugglesWand-Console", "a" * 40, self.folder, {})
            gh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
