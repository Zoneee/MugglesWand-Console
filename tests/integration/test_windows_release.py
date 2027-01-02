"""Publication cannot advance without the exact tested asset and release inputs."""
import io
import json
from importlib.metadata import PathDistribution
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZIP_STORED, ZipFile

from dataclasses import asdict
from console.app.startup import _observe_windows_acceptance, _watch_trial_finish
from console import build_info
from console.build_info import BuildInfo, version_order
from console.training.training_runtime import TrainingAsset

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "release"))
import build_windows as build
import merged_main
import publish_windows as release
from publish_windows import release_request
import resume_windows as recovery
from smoke_windows import confirmed_trial_finish

BUILD = BuildInfo("5.0.0-alpha.1", "2026-12-29", "a" * 40)
CONSOLE_ZIP = BUILD.archive("Console")
TRAINING_ZIP = BUILD.archive("Training")


class ReleaseGateTests(unittest.TestCase):
    def test_retry_after_is_preserved_for_evidence_reads_but_plain_denial_is_terminal(self):
        from urllib.error import HTTPError

        endpoint = release.API + "/repos/" + release.REPOSITORY + "/actions/runs/1"
        for headers, expected_transient, expected_delay in (
            ({"Retry-After": "7"}, True, 7),
            ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1075"}, True, 75),
            ({"Retry-After": "7", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1075"}, True, 75),
            ({"X-RateLimit-Remaining": "0"}, True, None),
            ({}, False, None),
        ):
            with (self.subTest(headers=headers), patch.object(release, "build_opener") as opener,
                  patch.object(release.time, "time", return_value=1000)):
                opener.return_value.open.side_effect = HTTPError(endpoint, 403, "Forbidden", headers, None)
                with self.assertRaises(release.ReleaseRequestError) as failure:
                    release.release_request("read", endpoint, authenticated=False)
                self.assertEqual(failure.exception.status, 403)
                self.assertIs(failure.exception.transient, expected_transient)
                self.assertEqual(failure.exception.retry_after, expected_delay)
                request = opener.return_value.open.call_args.args[0]
                self.assertNotIn("Authorization", request.headers)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_candidate_uses_the_committer_day_in_utc_and_writes_both_version_resources(self):
        with patch.object(build, "git", return_value="1798502400") as git:
            info = build.candidate_build(BUILD.commit, "5.0.0-alpha.2", seed=BUILD.version)
        git.assert_called_once_with("show", "-s", "--format=%ct", BUILD.commit)
        self.assertEqual(info, BuildInfo("5.0.0-alpha.2", BUILD.build_date, BUILD.commit))
        frozen = build.write_version_files(self.folder, info).read_text(encoding="ascii")
        launcher = (self.folder / "launcher-version.rc").read_text(encoding="ascii")
        for resource in (frozen, launcher):
            self.assertIn(info.version, resource)
            self.assertNotIn(info.build_id, resource)
        self.assertIn("filevers=(5, 0, 0, 2)", frozen)
        self.assertIn("FILEVERSION 5,0,0,2", launcher)

    def test_frozen_version_hook_preserves_manifest_identity_check(self):
        allocated = BuildInfo("5.0.0-alpha.2", BUILD.build_date, BUILD.commit)
        manifest = self.folder / build_info.BUNDLE_MANIFEST
        self.addCleanup(build_info.get_build_info.cache_clear)
        with (patch.object(build_info, "BUNDLE", self.folder),
              patch.object(build_info, "VERSION", BUILD.version)):
            build_info.get_build_info.cache_clear()
            runpy.run_path(str(build.write_version_hook(self.folder, allocated)))
            build.write(manifest, {"console_commit": allocated.commit, "console_build": allocated.as_dict()})
            self.assertEqual(build_info.get_build_info(), allocated)
            build_info.get_build_info.cache_clear()
            build.write(manifest, {"console_commit": BUILD.commit, "console_build": BUILD.as_dict()})
            with self.assertRaisesRegex(ValueError, "does not match"):
                build_info.get_build_info()

    def test_trial_finish_observation_uses_only_current_lease_and_result(self):
        trial_id = "b" * 32
        previous_id = "a" * 32
        lease = "e" * 16  # The fake device may reuse its lease string.
        forwarded = []

        def session():
            return SimpleNamespace(transport_session_id=lease,
                                   emit=lambda event, **payload: forwarded.append((event, payload)))

        def result(source, ident):
            source.emit("trial_result", result={"id": ident})

        def release(source, kind="finished", session_id=lease):
            source.emit("device_session_released", state={"type": kind, "session_id": session_id, "id": 41})

        previous, current = session(), session()
        previous_finish, current_finish = _watch_trial_finish(previous), _watch_trial_finish(current)
        result(previous, previous_id)
        result(current, trial_id)
        release(previous)
        release(current, kind="aborted")
        release(current, session_id="f" * 16)
        self.assertIsNone(current_finish())
        for missing in (None, previous_finish()):
            with self.assertRaisesRegex(RuntimeError, "matching FINISHED"):
                confirmed_trial_finish({"foreground": None, "trial_id": trial_id, "trial_finish": missing}, trial_id)
        release(current)
        state = {"foreground": None, "trial_id": trial_id, "trial_finish": current_finish()}
        self.assertEqual(confirmed_trial_finish(state, trial_id),
                         {"trial_id": trial_id, "session_id": lease, "request_id": 41})
        self.assertEqual(len(forwarded), 6)

    def test_acceptance_hook_does_not_touch_profile_without_all_gates(self):
        for frozen, github, enabled in ((False, True, True), (True, False, True), (True, True, False)):
            with (self.subTest(frozen=frozen, github=github, enabled=enabled),
                  patch.dict(os.environ, GITHUB_ACTIONS=str(github).lower(),
                             MUGGLESWAND_WINDOWS_ACCEPTANCE=str(int(enabled))),
                  patch("console.storage.paths.BUNDLE", self.folder if frozen else None),
                  patch("console.storage.paths.app_data", side_effect=AssertionError("profile access"))):
                _observe_windows_acceptance(object())

    def test_staged_scripts_keep_the_package_and_offline_guide(self):
        bundle = self.folder / "解包 Console"
        scripts = bundle / "project" / build.CONSOLE
        build.stage_console_sources(scripts)
        for name in ("console/training/train_offline.py", "console/inference/worker.py", "console/inference/model_runtime.py",
                     "console/storage/paths.py", "assets/wand_lineart.png"):
            self.assertTrue((scripts / name).is_file(), name)
        for name in ("main.py", "console/app/startup.py", "console/firmware/deployment.py"):
            self.assertFalse((scripts / name).exists(), name)
        smoke_imports = (
            "import sys; sys.path.insert(0,sys.argv[1]); "
            "from console.device.device_client import DeviceClient; "
            "from console.models.install_journal import InstallJournal; "
            "from console.inference.model_runtime import InferenceClient; "
            "from console.inference.worker import main; "
            "from console.training.train_offline import main; "
            "from console.training.training_runtime import prepare_training"
        )
        subprocess.run([sys.executable, "-I", "-B", "-c", smoke_imports, str(scripts)],
                       cwd=self.folder, check=True, capture_output=True)
        manual = scripts / build.GUIDE
        html, images = build.render_manual(build.MANUAL_SOURCE)
        self.assertEqual(manual.read_text(encoding="utf-8"), html)
        self.assertGreaterEqual(len(images), 1)
        for image in images:
            self.assertEqual((manual.parent / image).read_bytes(), (build.MANUAL_SOURCE.parent / image).read_bytes())
        self.assertIn('<html lang="zh-CN">', html)
        build.validate_package_members(path.relative_to(bundle).as_posix() for path in bundle.rglob("*"))
        archive = self.folder / CONSOLE_ZIP
        build.zip_release(bundle, archive)
        build.audit_package(archive)

    def test_program_inputs_and_archive_exclude_firmware_tools(self):
        with self.assertRaisesRegex(ValueError, "embedded Python"):
            build.check_inputs({"default_data": {"repository": "test/test"}})
        helpers = f"project/{build.CONSOLE.as_posix()}/console/firmware"
        for member in (f"{helpers}/Config.h", f"{helpers}/image.bin", f"{helpers}/toolchain/esptool.exe",
                       "project/2.Firmware/src/Config.h", "python/Lib/site-packages/platformio/__init__.py",
                       "project/candidate.bin", "program/toolchain-xtensa/gcc.exe",
                       f"project/{build.CONSOLE.as_posix()}/console/ui/pages/control_center.py",
                       "program/_internal/assets/pov-builtins.json",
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
        archive = self.folder / CONSOLE_ZIP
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
        archive = self.folder / CONSOLE_ZIP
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
        commit, fingerprint = BUILD.commit, "b" * 64
        console = self.folder / CONSOLE_ZIP
        training = self.folder / TRAINING_ZIP
        metadata = {"console_commit": commit, "python_version": build.VERSION}
        with ZipFile(training, "x", compression=ZIP_STORED) as output:
            output.writestr(build.COMPONENT, json.dumps(metadata))
            output.writestr("licenses/training-provenance.json", json.dumps(
                {"python": {"version": build.VERSION}, "wheels": []}))
        with ZipFile(training) as zipped:
            unpacked = sum(item.file_size for item in zipped.infolist())
        asset = TrainingAsset(commit, build.asset_url(commit, BUILD), training.stat().st_size,
                              build.sha(training), unpacked, build.VERSION)

        def create_console(*, test_only=False, pin=asset, console_build=BUILD.as_dict()):
            with ZipFile(console, "w", compression=ZIP_STORED) as output:
                output.writestr("BUNDLE.json", json.dumps({
                    "console_commit": commit, "package_fingerprint": fingerprint,
                    "layout": build.PACKAGE_LAYOUT, "test_only": test_only, "console_build": console_build,
                    "release_tag": BUILD.release_tag, "platform": release.WINDOWS_PLATFORM,
                }))
                output.writestr(build.MANIFEST, json.dumps(asdict(pin)))

        file_properties = dict(product_version=BUILD.version, file_version=BUILD.version,
                               numeric_version=list(version_order(BUILD.version)), prerelease=BUILD.prerelease)

        def receipt():
            return {
                **dict.fromkeys(release.WINDOWS_CHECKS, "passed"),
                "console_commit": commit, "package_fingerprint": fingerprint,
                "console_build": BUILD.as_dict(),
                "diagnostic_build": BUILD.as_dict(),
                "release_tag": BUILD.release_tag, "window_title": BUILD.release_title,
                "about_text": BUILD.release_title, "platform": release.WINDOWS_PLATFORM,
                "windows_file_versions": {name: file_properties for name in release.WINDOWS_PROGRAMS},
                "package_layout": build.PACKAGE_LAYOUT, "assets": {
                    path.name: {"bytes": path.stat().st_size, "sha256": build.sha(path)}
                    for path in (console, training)
                },
                "protocol_evidence": {"model_install_version": 1}, "model_bundle_sha256": "d" * 64,
                "trial_finish": {"trial_id": "f" * 32, "session_id": "a" * 16, "request_id": 41},
            }

        create_console()
        proof = self.folder / "verified-windows.json"
        inputs = self.folder / "windows-inputs.json"
        build.write(inputs, {"python": {"version": build.VERSION}, "wheel_licenses": {}})
        with (patch.object(release, "git", return_value=commit),
              patch.object(release, "RELEASE", self.folder),
              patch.object(release, "candidate_build", return_value=BUILD),
              patch.object(release, "candidate_version_seed", return_value=BUILD.version),
              patch.object(release, "package_fingerprint", return_value=fingerprint)):
            with self.assertRaises(FileNotFoundError):
                release.validated_candidate(self.folder, commit)
            build.write(proof, receipt())
            summary = self.folder / "summary.md"
            argv = ["publish_windows.py", "--candidate", str(self.folder), "--commit", commit]
            with (patch.object(sys, "argv", argv),
                  patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)),
                  patch.object(release, "gh") as gh):
                release.main()
                gh.assert_not_called()
            acceptance = summary.read_text(encoding="utf-8")
            self.assertIn(commit, acceptance)
            for path in (console, training):
                self.assertIn(path.name, acceptance)
                self.assertIn(build.sha(path), acceptance)
            for mismatch in ({"first_click": "failed"}, {"gui_preview": None}, {"offline_inference": None},
                             {"trial_finish": None}, {"trial_finish": receipt()["trial_finish"] | {"request_id": True}},
                             {"console_commit": "e" * 40}, {"console_build": BUILD.as_dict() | {"version": "5.0.0"}},
                             {"assets": receipt()["assets"] | {"old.zip": {}}},
                             {"package_fingerprint": "e" * 64}, {"protocol_evidence": {}},
                             {"release_tag": BUILD.historical_tag}, {"window_title": BUILD.display},
                             {"about_text": f"{BUILD.release_title}\n{BUILD.build_date}"},
                             {"about_text": f"{BUILD.release_title}\n{BUILD.commit}"},
                             {"diagnostic_build": BUILD.as_dict() | {"commit": "e" * 40}},
                             {"diagnostic_build": BUILD.as_dict() | {"build_date": "2027-01-01"}},
                             {"platform": "windows-arm64"}):
                with self.subTest(mismatch=mismatch):
                    build.write(proof, receipt() | mismatch)
                    with self.assertRaisesRegex(ValueError, "receipt failed"):
                        release.validated_candidate(self.folder, commit)
            build.write(proof, receipt())
            create_console(test_only=True)
            with self.assertRaisesRegex(ValueError, "digest does not match"):
                release.validated_candidate(self.folder, commit)
            build.write(proof, receipt())
            with self.assertRaisesRegex(ValueError, "rehearsal ZIP cannot be published"):
                release.validated_candidate(self.folder, commit)
            create_console(console_build=BUILD.as_dict() | {"short_commit": "0" * 12})
            build.write(proof, receipt())
            with self.assertRaisesRegex(ValueError, "provenance differs"):
                release.validated_candidate(self.folder, commit)
            create_console()
            build.write(proof, receipt() | {"windows_file_versions": {
                name: file_properties | {"product_version": "5.0.0"} for name in release.WINDOWS_PROGRAMS}})
            with self.assertRaisesRegex(ValueError, "executable properties differ"):
                release.validated_candidate(self.folder, commit)
            create_console(pin=TrainingAsset(commit, asset.url, asset.bytes, "0" * 64, unpacked, build.VERSION))
            build.write(proof, receipt())
            with self.assertRaisesRegex(ValueError, "embedded Console pin disagree"):
                release.validated_candidate(self.folder, commit)

    def test_release_resumes_a_partial_draft_asset_pair(self):
        assets = {CONSOLE_ZIP: {"bytes": 100, "sha256": "b" * 64},
                  TRAINING_ZIP: {"bytes": 300, "sha256": "c" * 64}}
        records = [{"name": name, "size": data["bytes"], "digest": "sha256:" + data["sha256"],
                    "state": "uploaded"} for name, data in assets.items()]
        draft = {"tag_name": BUILD.release_tag, "target_commitish": BUILD.commit, "assets": records[:1],
                 "name": BUILD.release_title, "prerelease": BUILD.prerelease}
        self.assertEqual(release.verified_release(draft, BUILD, assets, complete=False), {TRAINING_ZIP})
        with self.assertRaisesRegex(ValueError, "missing"):
            release.verified_release(draft, BUILD, assets)
        self.assertEqual(release.verified_release(dict(draft, assets=records), BUILD, assets), set())

    def test_publication_requires_the_pull_request_identified_by_ci(self):
        commit = BUILD.commit
        with (patch.object(release, "require_main_push") as push,
              patch.dict(os.environ, MERGED_PULL_REQUEST="1"),
              patch.object(release, "merged_pull_request") as lookup,
              patch.object(release, "gh") as gh):
            for number in (None, 2):
                lookup.return_value = number
                with self.assertRaisesRegex(ValueError, "identified by CI"):
                    release.publish(merged_main.REPOSITORY, BUILD, self.folder, {})
            push.assert_called_with(commit)
            gh.assert_not_called()


class PublicationTests(unittest.TestCase):
    commit = BUILD.commit
    tag = BUILD.release_tag
    repo = merged_main.REPOSITORY
    url = f"https://github.com/{repo}/releases/tag/{tag}"
    collection = f"{release.API}/repos/{repo}/releases"
    endpoint = f"{collection}/123"
    upload_base = f"{release.UPLOADS}/repos/{repo}/releases/123/assets"
    assets = {CONSOLE_ZIP: {"bytes": 100, "sha256": "b" * 64},
              TRAINING_ZIP: {"bytes": 300, "sha256": "c" * 64}}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.records = {
            name: {"name": name, "size": asset["bytes"], "digest": "sha256:" + asset["sha256"],
                   "state": "uploaded"}
            for name, asset in self.assets.items()
        }
        self.draft = {"id": 123, "html_url": self.url, "tag_name": self.tag, "target_commitish": self.commit,
                      "upload_url": self.upload_base + "{?name,label}", "assets": [], "draft": True,
                      "name": BUILD.release_title, "prerelease": BUILD.prerelease,
                      "body": "\n".join([release.console_download(self.repo, BUILD), *release.release_evidence(BUILD, self.assets)])}
        self.partial = dict(self.draft, assets=[self.records[CONSOLE_ZIP]])
        self.complete = dict(self.draft, assets=list(self.records.values()))
        self.public = dict(self.complete, draft=False)
        self.expectations = []
        self.addCleanup(self.assertEqual, self.expectations, [])
        self.start_patch(patch.dict(os.environ, MERGED_PULL_REQUEST="1", GITHUB_RUN_ID="42",
                                    GITHUB_SHA=self.commit))
        self.start_patch(patch.object(recovery, "tag_preflight", return_value=False))
        self.start_patch(patch.object(release, "require_main_push"))
        self.start_patch(patch.object(release, "candidate_version_seed", return_value=BUILD.version))
        self.start_patch(patch.object(release, "merged_pull_request", return_value=1))
        self.ancestors = self.start_patch(patch.object(release, "first_parent_ancestors", return_value=[]))
        self.start_patch(patch.object(release, "gh", return_value=json.dumps(
            {"status": "ahead", "merge_base_commit": {"sha": self.commit}})))
        self.tag_check = self.start_patch(patch.object(release, "verify_tag", return_value=None))
        self.start_patch(patch.object(release, "remote_tag_refs", return_value={f"refs/tags/{self.tag}": self.commit}))
        self.start_patch(patch.object(release, "is_commit_object", side_effect=lambda oid: oid == self.commit))
        self.sleep = self.start_patch(patch.object(release.time, "sleep"))
        self.api = self.start_patch(patch.object(release, "release_request", side_effect=self.provider))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def provider(self, phase, url, *, method="GET", **kwargs):
        self.assertTrue(self.expectations, f"Unexpected request {phase}")
        expected_method, expected_url, response = self.expectations.pop(0)
        self.assertEqual((method, url), (expected_method, expected_url))
        if isinstance(response, Exception):
            raise response
        return response

    def discover(self, *records):
        self.expectations.append(("GET", self.collection + "?per_page=100&page=1", list(records)))

    def read(self, *records):
        self.expectations.extend(("GET", self.endpoint, record) for record in records)

    def create(self, response):
        self.expectations.append(("POST", self.collection, response))

    def upload(self, name, response):
        self.expectations.append(("POST", self.upload_base + "?name=" + name, response))

    def publish(self, response):
        self.discover(self.complete)
        self.read(self.complete)
        self.expectations.append(("PATCH", self.endpoint, response))

    def run_publish(self, assets=None):
        return release.publish(self.repo, BUILD, self.folder, self.assets if assets is None else assets)

    def finish_partial_draft(self):
        self.upload(TRAINING_ZIP, self.records[TRAINING_ZIP])
        self.read(self.complete)
        self.publish(self.public)
        self.read(self.public)

    def test_only_a_verified_recovery_publication_notifies_the_next_recheck(self):
        source = recovery.Source(self.commit, 42, 1)
        for event, eligible in (("push", False), ("repository_dispatch", True)):
            with (self.subTest(event=event), patch.dict(os.environ, GITHUB_EVENT_NAME=event),
                  patch.object(recovery, "require_resume_source", return_value=source) as origin,
                  patch.object(recovery, "signal_publication") as signal):
                self.discover(self.complete)
                self.read(self.complete)
                self.publish(self.public)
                self.read(self.complete, self.public)
                signal.side_effect = lambda _: self.assertEqual(self.expectations, [])
                self.assertEqual(self.run_publish(), self.url)
                if eligible:
                    origin.assert_called_once_with(self.commit)
                    signal.assert_called_once_with(source)
                else:
                    signal.assert_not_called()
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [2, 2])

    def test_recovery_with_failed_or_unverified_publication_never_notifies(self):
        with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch"),
              patch.object(recovery, "require_resume_source"),
              patch.object(recovery, "signal_publication") as signal):
            self.discover(self.complete)
            self.read(self.complete)
            self.publish(release.ReleaseRequestError("Publish", "HTTP 403", status=403))
            with self.assertRaisesRegex(ValueError, "HTTP 403"):
                self.run_publish()
            signal.assert_not_called()

            self.discover(self.complete)
            self.read(self.complete)
            self.publish(self.public)
            self.read(dict(self.public, assets=[self.records[CONSOLE_ZIP]]))
            with self.assertRaisesRegex(ValueError, "missing one or more verified Windows ZIPs"):
                self.run_publish()
            signal.assert_not_called()
        self.assertEqual([call.kwargs["method"] for call in self.api.call_args_list
                          if "method" in call.kwargs], ["PATCH", "PATCH"])

    def test_notification_failure_does_not_retry_or_change_verified_publication(self):
        source = recovery.Source(self.commit, 42, 1)
        with (patch.dict(os.environ, GITHUB_EVENT_NAME="repository_dispatch"),
              patch.object(recovery, "require_resume_source", return_value=source),
              patch.object(recovery, "signal_publication", side_effect=ValueError("dispatch unavailable")) as signal,
              patch.object(release, "report") as report):
            self.discover(self.public)
            self.read(self.public)
            self.assertEqual(self.run_publish(), self.url)
            signal.assert_called_once_with(source)
            report.assert_called_once_with(
                "Public release verified; next release recheck was not confirmed: dispatch unavailable")
        self.assertFalse(any("method" in call.kwargs for call in self.api.call_args_list))

    def test_new_release_uses_creation_id_even_if_listing_does_not_show_the_draft(self):
        self.discover()
        self.create(self.draft)
        self.read(release.ReleaseRequestError("Read ID 123", "HTTP 404", status=404),
                  release.ReleaseRequestError("Read ID 123", "HTTP 503", status=503, transient=True),
                  self.draft)
        self.upload(CONSOLE_ZIP, self.records[CONSOLE_ZIP])
        self.read(self.partial)
        self.finish_partial_draft()
        self.assertEqual(self.run_publish(), self.url)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [2, 5])
        writes = [call.kwargs for call in self.api.call_args_list if call.kwargs.get("method")]
        self.assertEqual(writes[0]["payload"]["tag_name"], self.tag)
        self.assertEqual(writes[0]["payload"]["target_commitish"], self.commit)
        self.assertIs(writes[0]["payload"]["draft"], True)
        self.assertIs(writes[0]["payload"]["prerelease"], True)
        self.assertEqual(writes[0]["payload"]["name"], BUILD.release_title)
        body = writes[0]["payload"]["body"]
        self.assertIn(f"/{self.repo}/actions/runs/42", body)
        self.assertTrue(body.startswith("## 下载 Console（Windows x64）\n\n"))
        first_screen, details = body.split("<details>\n<summary>构建记录与校验值</summary>\n\n")
        self.assertIn(f"/releases/download/{self.tag}/{CONSOLE_ZIP}", first_screen)
        self.assertNotIn(BUILD.commit, first_screen)
        self.assertNotIn(BUILD.build_date, first_screen)
        self.assertNotIn("SHA-256", first_screen)
        build_details, _ = details.split("</details>")
        for line in release.release_evidence(BUILD, self.assets):
            self.assertIn(line, build_details.splitlines())
        self.assertEqual(body.count("\n## 可选配套固件\n"), 1)
        self.assertIn("**模型安装协议 v1**", body)
        self.assertIn("**ESP32-S3-FH4R2**", body)
        self.assertIn("[下载 firmware.bin](https://github.com/Zoneee/MugglesWand-src/releases/"
                      "download/console-model-install-v1-f644da2/firmware.bin)", body)
        self.assertIn("[固件说明与校验值](https://github.com/Zoneee/MugglesWand-src/releases/"
                      "tag/console-model-install-v1-f644da2)", body)
        self.assertEqual([write["archive"] for write in writes[1:3]],
                         [self.folder / CONSOLE_ZIP, self.folder / TRAINING_ZIP])
        self.assertEqual(writes[3]["payload"], {"draft": False, "make_latest": "false"})
        self.tag_check.assert_called_with(self.repo, self.tag, self.commit, required=True)

    def test_lost_create_response_recovers_partial_draft_and_lost_upload_response(self):
        self.discover()
        self.create(release.ReleaseRequestError("Create draft", "connection lost", transient=True))
        self.discover()
        self.discover(self.partial)
        self.read(self.partial)
        self.upload(TRAINING_ZIP, release.ReleaseRequestError("Upload", "connection lost", transient=True))
        self.read(self.partial, self.complete)
        self.publish(self.public)
        self.read(self.complete, self.public)
        self.assertEqual(self.run_publish(), self.url)

    def test_unconfirmed_creation_never_sends_a_second_post(self):
        self.discover()
        self.create(release.ReleaseRequestError("Create draft", "connection lost", transient=True))
        for _ in range(len(release.RETRY_DELAYS) + 1):
            self.discover()
        with self.assertRaisesRegex(ValueError, "Draft creation unconfirmed"):
            self.run_publish()

    def test_lost_upload_response_retries_only_after_missing_asset_is_confirmed(self):
        self.discover(self.partial)
        self.read(self.partial)
        self.upload(TRAINING_ZIP, release.ReleaseRequestError("Upload", "connection lost", transient=True))
        self.read(*([self.partial] * (len(release.RETRY_DELAYS) + 1)))
        self.finish_partial_draft()
        self.assertEqual(self.run_publish(), self.url)

    def test_existing_tag_creates_and_publishes_release_without_target_commitish(self):
        self.tag_check.return_value = self.commit
        draft, partial, complete, public = (dict(row, target_commitish="main")
                                            for row in (self.draft, self.partial, self.complete, self.public))
        self.discover()
        self.create(draft)
        self.read(draft)
        self.upload(CONSOLE_ZIP, self.records[CONSOLE_ZIP])
        self.read(partial)
        self.upload(TRAINING_ZIP, self.records[TRAINING_ZIP])
        self.read(complete)
        self.discover(complete)
        self.read(complete)
        self.expectations.append(("PATCH", self.endpoint, public))
        self.read(public)
        self.assertEqual(self.run_publish(), self.url)
        writes = [call.kwargs for call in self.api.call_args_list if "payload" in call.kwargs]
        self.assertEqual([call["method"] for call in writes], ["POST", "PATCH"])
        self.assertEqual(writes[0]["payload"]["tag_name"], self.tag)
        self.assertNotIn("target_commitish", writes[0]["payload"])
        self.assertEqual(writes[1]["payload"], {"draft": False, "make_latest": "false"})
        self.tag_check.assert_called_with(self.repo, self.tag, self.commit, required=True)

    def test_existing_tag_scope_refusal_does_not_retry_or_retarget_the_release(self):
        self.tag_check.return_value = self.commit
        self.discover()
        self.create(release.ReleaseRequestError("Create draft", "HTTP 403", status=403))
        with self.assertRaisesRegex(release.ReleaseRequestError, "HTTP 403"):
            self.run_publish()
        writes = [call.kwargs for call in self.api.call_args_list if "payload" in call.kwargs]
        self.assertEqual([call["method"] for call in writes], ["POST"])
        self.assertNotIn("target_commitish", writes[0]["payload"])

        complete = dict(self.complete, target_commitish="main")
        self.discover(complete)
        self.read(complete)
        self.discover(complete)
        self.read(complete)
        self.expectations.append((
            "PATCH", self.endpoint, release.ReleaseRequestError("Publish draft", "HTTP 404", status=404)))
        self.api.reset_mock()
        with self.assertRaisesRegex(release.ReleaseRequestError, "HTTP 404"):
            self.run_publish()
        writes = [call.kwargs for call in self.api.call_args_list if "payload" in call.kwargs]
        self.assertEqual([call["method"] for call in writes], ["PATCH"])
        self.assertEqual(writes[0]["payload"], {"draft": False, "make_latest": "false"})

    def test_preexisting_tag_disappearing_before_create_stops_without_writes(self):
        real_verify = release.verify_tag_refs
        self.tag_check.side_effect = lambda _repo, tag, sha, required=False: real_verify(
            release.remote_tag_refs(self.repo), tag, sha, required=required)
        with patch.object(release, "remote_tag_refs", side_effect=[{f"refs/tags/{self.tag}": self.commit}, {}]):
            self.discover()
            with self.assertRaisesRegex(ValueError, "tag is missing"):
                self.run_publish()
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in self.api.call_args_list))

    def test_existing_tag_disappearing_before_patch_stops_a_complete_draft(self):
        complete = dict(self.complete, target_commitish="main")
        self.discover(complete)
        self.read(complete)
        self.discover(complete)
        self.read(complete)
        self.tag_check.side_effect = [self.commit, self.commit, ValueError("Existing release tag is missing")]
        with self.assertRaisesRegex(ValueError, "tag is missing"):
            self.run_publish()
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in self.api.call_args_list))

    def test_rerunning_publication_reuses_the_exact_public_release_even_if_list_is_stale(self):
        self.discover(self.draft)
        self.read(dict(self.public, body=self.public["body"] + "\n\n## 可选配套固件\n\n设备升级说明。"))
        self.assertEqual(self.run_publish(), self.url)
        self.assertEqual([call.kwargs.get("method", "GET") for call in self.api.call_args_list],
                         ["GET", "GET"])
        self.tag_check.assert_called_with(self.repo, self.tag, self.commit, required=True)

    def test_alias_publication_reuse_still_requires_exact_paired_assets(self):
        public = dict(self.public, target_commitish="main")
        self.discover(public)
        self.read(public)
        self.assertEqual(self.run_publish(), self.url)
        self.discover(public)
        self.read(public)
        changed = self.assets | {TRAINING_ZIP: {"bytes": 301, "sha256": "f" * 64}}
        with self.assertRaisesRegex(ValueError, "does not match the tested candidate"):
            self.run_publish(changed)
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in self.api.call_args_list))

    def test_rerunning_with_different_bytes_at_the_same_tag_is_read_only(self):
        self.discover(self.public)
        self.read(self.public)
        changed = self.assets | {CONSOLE_ZIP: {"bytes": 101, "sha256": "f" * 64}}
        with self.assertRaisesRegex(ValueError, "does not match the tested candidate"):
            self.run_publish(changed)
        self.assertEqual([call.kwargs.get("method", "GET") for call in self.api.call_args_list], ["GET", "GET"])

    def test_version_conflict_after_packaging_stops_before_release_creation(self):
        previous = BuildInfo(BUILD.version, BUILD.build_date, "b" * 40)
        self.discover({"tag_name": previous.release_tag, "target_commitish": previous.commit,
                       "draft": False, "prerelease": previous.prerelease})
        with (patch.object(release, "remote_tag_refs", return_value={f"refs/tags/{self.tag}": previous.commit}),
              patch.object(release, "is_commit_object", side_effect=lambda oid: oid == previous.commit),
              self.assertRaisesRegex(ValueError, "version changed after the Windows build")):
            self.run_publish()
        self.assertEqual([call.kwargs.get("method", "GET") for call in self.api.call_args_list], ["GET"])

    def test_final_publication_rechecks_a_failed_predecessor_before_any_writes_and_before_patch(self):
        from release_version import FAILED_RELEASE_RUNS

        older = next(iter(FAILED_RELEASE_RUNS))
        self.ancestors.return_value = [older]
        self.discover(self.complete)
        self.read(self.complete)
        self.discover(self.complete)
        with (patch.object(release, "remote_tag_refs", return_value={}),
              patch.object(release, "failed_main_run", side_effect=[True, False]) as evidence):
            with self.assertRaisesRegex(ValueError, f"Preceding main release {older}"):
                self.run_publish()
        self.assertEqual(evidence.call_count, 2)
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in self.api.call_args_list))

    def test_discovery_ignores_historical_releases_and_other_builds(self):
        legacy = dict(self.public, tag_name=f"windows-{self.commit}")
        other_build = BuildInfo(BUILD.version, BUILD.build_date, "c" * 40)
        other = dict(self.public, tag_name=other_build.historical_tag, target_commitish=other_build.commit)
        self.discover(legacy, other, self.public)
        self.read(self.public)
        self.assertEqual(self.run_publish(), self.url)

    def test_short_tag_owned_by_another_commit_blocks_before_writing(self):
        with patch.object(release, "verify_tag") as check:
            check.side_effect = lambda _repo, tag, sha: release.verify_tag_refs(
                {f"refs/tags/{tag}": "c" * 40, f"refs/tags/{tag}^{{}}": "b" * 40}, tag, sha)
            with self.assertRaisesRegex(ValueError, "different commit"):
                self.run_publish()
        self.api.assert_not_called()

    def test_historical_same_commit_and_inconsistent_description_never_create_or_publish(self):
        self.discover(dict(self.public, tag_name=BUILD.historical_tag))
        with self.assertRaisesRegex(ValueError, "historical Console release"):
            self.run_publish()
        self.discover(self.complete)
        self.read(self.complete)
        self.discover(self.complete)
        self.read(dict(self.complete, body="版本或资产描述已变更"))
        with self.assertRaisesRegex(ValueError, "description differs"):
            self.run_publish()
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in self.api.call_args_list))

    def test_lost_publish_response_still_verifies_public_release_by_id(self):
        self.discover(self.complete)
        self.read(self.complete)
        self.publish(release.ReleaseRequestError("Publish ID 123", "connection lost", transient=True))
        self.read(self.complete, self.public)
        self.assertEqual(self.run_publish(), self.url)
        self.tag_check.assert_called_with(self.repo, self.tag, self.commit, required=True)

    def test_bad_assets_stop_before_publication(self):
        bad_assets = (
            ([dict(self.records[CONSOLE_ZIP], digest="sha256:" + "d" * 64)], "does not match"),
            ([dict(self.records[CONSOLE_ZIP], size=99)], "does not match"),
            ([dict(self.records[CONSOLE_ZIP], state="starter")], "does not match"),
            ([dict(self.records[CONSOLE_ZIP], name="other.zip")], "unexpected or duplicate"),
            ([self.records[CONSOLE_ZIP]] * 2, "unexpected or duplicate"),
        )
        for records, diagnostic in bad_assets:
            with self.subTest(records=records):
                self.discover(self.draft)
                self.read(dict(self.draft, assets=records))
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.run_publish()
        self.sleep.assert_not_called()

    def test_recovered_upload_with_starter_asset_stops_without_overwrite(self):
        self.discover(self.partial)
        self.read(self.partial)
        self.upload(TRAINING_ZIP, release.ReleaseRequestError("Upload", "HTTP 502", status=502, transient=True))
        self.read(dict(self.partial, assets=[self.records[CONSOLE_ZIP],
                                           dict(self.records[TRAINING_ZIP], state="starter", size=0)]))
        with self.assertRaisesRegex(ValueError, "does not match the tested candidate"):
            self.run_publish()
        self.sleep.assert_not_called()

    def test_wrong_id_tag_sha_or_draft_state_fails_immediately_after_create(self):
        for field, value, diagnostic in (("id", 456, "response ID"), ("tag_name", "other", "tag or commit"),
                                         ("target_commitish", "b" * 40, "different commit"),
                                         ("draft", False, "unexpected draft state"),
                                         ("prerelease", False, "prerelease state"),
                                         ("name", "5.0.0", "Release title")):
            with self.subTest(field=field):
                self.discover()
                self.create(self.draft)
                self.read(self.draft | {field: value})
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.run_publish()
        self.sleep.assert_not_called()

    def test_untrusted_upload_url_is_rejected_before_any_upload(self):
        for upload_url in (
            self.upload_base.replace("https://", "http://"),
            self.upload_base.replace("uploads.github.com", "uploads.github.com.example"),
            self.upload_base.replace("uploads.github.com", "elsewhere@example.org"),
            self.upload_base.replace("123", "321"),
            self.upload_base.replace(self.repo, "Other/Repository"),
            self.upload_base + "/../assets", self.upload_base + "?name=other.zip",
        ):
            with self.subTest(upload_url=upload_url):
                self.discover(self.draft)
                self.read(dict(self.draft, upload_url=upload_url + "{?name,label}"))
                with self.assertRaisesRegex(ValueError, "unexpected upload URL for release ID 123"):
                    self.run_publish()
        self.sleep.assert_not_called()

    def test_asset_transport_streams_exact_bytes_and_rejects_redirects(self):
        archive = self.folder / CONSOLE_ZIP
        archive.write_bytes(b"zip payload")
        url = self.upload_base + "?name=" + CONSOLE_ZIP

        def open_request(request, *, timeout):
            self.assertEqual(request.full_url, url)
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("Content-type"), "application/zip")
            self.assertEqual(request.get_header("Content-length"), "11")
            self.assertEqual(request.data.read(), b"zip payload")
            raise HTTPError(url, 307, "redirect", {"Location": "https://example.org"}, None)

        with (patch.dict(os.environ, GH_TOKEN="fake-test-token"),
              patch.object(release, "build_opener") as opener):
            opener.return_value.open.side_effect = open_request
            with self.assertRaisesRegex(release.ReleaseRequestError, "Upload: HTTP 307"):
                release_request("Upload", url, method="POST", archive=archive)
        redirect_handler, = opener.call_args.args
        self.assertIsNone(redirect_handler.redirect_request(None, None, 307, "", {}, "https://example.org"))

    def test_public_run_and_release_evidence_reads_require_cache_revalidation(self):
        url = f"{release.API}/repos/{self.repo}/actions/workflows/windows-offline.yml/runs"
        with (patch.dict(os.environ, GH_TOKEN="fake-test-token"),
              patch.object(release, "build_opener") as opener):
            opener.return_value.open.side_effect = HTTPError(url, 500, "retry", {}, None)
            for authenticated in (False, True):
                with self.subTest(authenticated=authenticated), self.assertRaises(release.ReleaseRequestError):
                    release_request("Read evidence", url, authenticated=authenticated)
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.get_header("Cache-control"), "no-cache")
                self.assertEqual(request.has_header("Authorization"), authenticated)


class MergedMainTests(unittest.TestCase):
    commit = "a" * 40
    repo = merged_main.REPOSITORY

    def test_only_an_existing_upstream_main_push_at_the_event_sha_is_eligible(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "event.json"
            payload = {"repository": {"full_name": self.repo}, "ref": "refs/heads/main",
                       "before": "b" * 40, "after": self.commit,
                       "forced": False, "created": False, "deleted": False}
            env = {"GITHUB_EVENT_NAME": "push", "GITHUB_REPOSITORY": self.repo,
                   "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": self.commit, "GITHUB_EVENT_PATH": str(path)}
            with patch.dict(os.environ, env, clear=True):
                build.write(path, payload)
                merged_main.require_main_push(self.commit)
                for key, value in (("GITHUB_EVENT_NAME", "pull_request"),
                                   ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_REF", "refs/heads/dev"),
                                   ("GITHUB_SHA", "b" * 40)):
                    with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                        with self.assertRaisesRegex(ValueError, "requires a push"):
                            merged_main.require_main_push(self.commit)
                for key, value in (("forced", True), ("created", True), ("deleted", True),
                                   ("before", self.commit), ("after", "b" * 40)):
                    with self.subTest(key=key):
                        build.write(path, dict(payload, **{key: value}))
                        with self.assertRaisesRegex(ValueError, "requires a forward update"):
                            merged_main.require_main_push(self.commit)

    def test_exact_association_retries_errors_and_indexing_delay(self):
        repo = {"full_name": self.repo}
        exact = {"number": 1, "state": "closed", "merged_at": "2026-12-28T02:10:26Z",
                 "merge_commit_sha": self.commit, "base": {"repo": repo, "ref": "main"}, "head": {"repo": repo}}
        wrong_repo = {"full_name": "other/repo"}
        mismatches = [
            dict(exact, state="open"), dict(exact, merged_at=None), dict(exact, merge_commit_sha="b" * 40),
            dict(exact, base={"repo": wrong_repo, "ref": "main"}), dict(exact, base={"repo": repo, "ref": "dev"}),
            dict(exact, head={"repo": wrong_repo}), dict(exact, head={"repo": None}),
        ]
        error = subprocess.CalledProcessError(1, ["gh", "api"])
        with patch.object(merged_main.time, "sleep") as sleep:
            with patch.object(merged_main, "associated_pull_requests",
                              side_effect=[error, [], mismatches, [exact]]) as lookup:
                self.assertEqual(merged_main.merged_pull_request(self.commit), 1)
                self.assertEqual(lookup.call_count, 4)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [3, 8, 16])
            with patch.object(merged_main, "associated_pull_requests", return_value=mismatches) as lookup:
                self.assertIsNone(merged_main.merged_pull_request(self.commit))
                self.assertEqual(lookup.call_count, 4)
            with patch.object(merged_main, "associated_pull_requests", side_effect=[[], error, error, error]):
                with self.assertRaisesRegex(ValueError, "GitHub pull request lookup failed"):
                    merged_main.merged_pull_request(self.commit)

    def test_lookup_uses_the_exact_commit_and_all_github_pages(self):
        with patch.object(merged_main.subprocess, "check_output", return_value='[[], [{"number": 7}]]') as run:
            self.assertEqual(merged_main.associated_pull_requests(self.commit), [{"number": 7}])
            command = run.call_args.args[0]
            self.assertEqual(command[-1], f"repos/{self.repo}/commits/{self.commit}/pulls?per_page=100")
            self.assertIn("--paginate", command)
            self.assertIn("--slurp", command)
            run.return_value = '{"message": "API unavailable"}'
            with self.assertRaisesRegex(ValueError, "Unexpected GitHub response"):
                merged_main.associated_pull_requests(self.commit)


if __name__ == "__main__":
    unittest.main()
