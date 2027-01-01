"""The package pin and installation boundary must survive interruptions."""
from dataclasses import asdict, replace
from hashlib import sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from console.build_info import BUNDLE_MANIFEST, VERSION, BuildInfo
from console.training import training_runtime as runtime


class Response(io.BytesIO):
    headers = {}

    def geturl(self):
        return "https://example.test/pinned-training.zip"


class TrainingRuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="中文 cache ")
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name).resolve()
        self.commit = "c" * 40
        self.cancel = threading.Event()
        self.events = []

    def emit(self, event, **payload):
        self.events.append((event, payload))

    def archive(self, commit=None, extra=()):
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr(runtime.COMPONENT, json.dumps({
                "console_commit": commit or self.commit, "python_version": runtime.VERSION,
            }))
            for name in ("python.exe", "python312.dll", "python312._pth"):
                archive.writestr("python/" + name, b"fixture")
            for member, content in extra:
                name = "python/backslash" if member == "python\\backslash" else member
                archive.writestr(name, content)
        # Windows ZipFile normalizes backslashes on write. Put the raw name
        # in both headers to exercise what the installer receives.
        raw = data.getvalue().replace(b"python/backslash", b"python\\backslash")
        with ZipFile(io.BytesIO(raw)) as archive:
            unpacked = sum(item.file_size for item in archive.infolist())
        return raw, runtime.TrainingAsset(self.commit, runtime.asset_url(self.commit), len(raw),
                                         sha256(raw).hexdigest(), unpacked, runtime.VERSION)

    def prepare(self, asset):
        return runtime.prepare_training(self.cancel, self.emit, asset=asset, cache=self.cache)

    def test_verified_install_survives_offline_restart(self):
        raw, asset = self.archive()
        with (patch.object(runtime, "open_download", return_value=Response(raw)) as fetch,
              patch.object(runtime, "verify_runtime") as probe):
            interpreter = self.prepare(asset)
        self.assertEqual(interpreter, runtime.installed_python(asset, self.cache))
        fetch.assert_called_once_with(asset)
        probe.assert_called_once()
        self.assertIn(f"{asset.bytes:,} 字节", str(self.events))
        with (patch.object(runtime, "open_download", side_effect=AssertionError("unexpected network")),
              patch.object(runtime, "verify_runtime") as probe):
            self.assertEqual(interpreter, self.prepare(asset))
        self.assertEqual(probe.call_args.args[0], interpreter)

    def test_peak_space_is_checked_before_download(self):
        _, asset = self.archive()
        required = asset.bytes + asset.unpacked_bytes
        with (patch.object(runtime.shutil, "disk_usage", return_value=SimpleNamespace(free=required - 1)),
              patch.object(runtime, "open_download") as download):
            with self.assertRaisesRegex(RuntimeError, "缓存空间不足"):
                self.prepare(asset)
        download.assert_not_called()
        messages = [data.get("message", "") for _, data in self.events]
        self.assertTrue(any(str(self.cache) in message for message in messages), messages)
        self.assertIn(f"{required:,}", str(self.events))

    def test_cached_component_repaired_only_after_new_copy_passes(self):
        raw, asset = self.archive()
        with (patch.object(runtime, "open_download", return_value=Response(raw)),
              patch.object(runtime, "verify_runtime")):
            interpreter = self.prepare(asset)
        interpreter.write_bytes(b"damaged")
        with (patch.object(runtime, "open_download", return_value=Response(raw)),
              patch.object(runtime, "verify_runtime", side_effect=RuntimeError("probe failed"))):
            with self.assertRaisesRegex(RuntimeError, "probe failed"):
                self.prepare(asset)
        self.assertEqual(interpreter.read_bytes(), b"damaged")
        with (patch.object(runtime, "open_download", return_value=Response(raw)) as download,
              patch.object(runtime, "verify_runtime", side_effect=[RuntimeError("bad cache"), None])):
            self.assertEqual(interpreter, self.prepare(asset))
        self.assertEqual(interpreter.read_bytes(), b"fixture")
        download.assert_called_once_with(asset)

    def test_failed_new_version_does_not_disturb_previous_component(self):
        original, previous = self.archive()
        with (patch.object(runtime, "open_download", return_value=Response(original)),
              patch.object(runtime, "verify_runtime")):
            installed = self.prepare(previous)
        self.commit = "b" * 40
        new, asset = self.archive()
        wrong, wrong_asset = self.archive(commit="d" * 40)
        for payload, candidate, message in (
            (new[:25], asset, "长度"),
            (bytes((new[0] ^ 1,)) + new[1:], asset, "SHA-256"),
            (wrong, wrong_asset, "内部版本"),
        ):
            with self.subTest(message=message), patch.object(runtime, "open_download", return_value=Response(payload)):
                with self.assertRaisesRegex(RuntimeError, message):
                    self.prepare(candidate)
                self.assertIsNone(runtime.installed_python(candidate, self.cache))
                self.assertEqual(runtime.installed_python(previous, self.cache), installed)
                self.assertFalse(list(self.cache.glob(".prepare-*")))

    def test_probe_failure_and_cancel_do_not_publish_and_can_retry(self):
        raw, asset = self.archive()

        def cancel(*_):
            self.cancel.set()

        for probe, error in ((RuntimeError("probe error"), "probe error"), (cancel, "已取消")):
            self.cancel.clear()
            with (patch.object(runtime, "open_download", return_value=Response(raw)),
                  patch.object(runtime, "verify_runtime", side_effect=probe)):
                with self.assertRaisesRegex(RuntimeError, error):
                    self.prepare(asset)
            self.assertIsNone(runtime.installed_python(asset, self.cache))
        self.cancel.clear()
        with (patch.object(runtime, "open_download", return_value=Response(raw)),
              patch.object(runtime, "verify_runtime")):
            self.assertTrue(self.prepare(asset).is_file())

    def test_concurrent_requests_share_verified_install(self):
        raw, asset = self.archive()
        first = threading.Event()
        release = threading.Event()
        results = []
        failures = []

        def download(_):
            first.set()
            if not release.wait(4):
                raise RuntimeError("test download barrier timed out")
            return Response(raw)

        def prepare():
            try:
                results.append(self.prepare(asset))
            except Exception as error:
                failures.append(error)

        workers = [threading.Thread(target=prepare, daemon=True) for _ in range(2)]
        with (patch.object(runtime, "open_download", side_effect=download) as fetch,
              patch.object(runtime, "verify_runtime") as probe):
            workers[0].start()
            self.assertTrue(first.wait(4))
            workers[1].start()
            release.set()
            for worker in workers:
                worker.join(5)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        fetch.assert_called_once()
        self.assertEqual(probe.call_count, 2)

    def test_archive_rejects_traversal_symlink_and_windows_aliases(self):
        link = ZipInfo("python/link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        names = ("python/../escape", "python/c:evil", "python/CON.txt", "python/trailing. ",
                 "python\\backslash", "python/PYTHON.EXE", link)
        for name in names:
            with self.subTest(name=name):
                raw, asset = self.archive(extra=((name, b"not safe"),))
                with patch.object(runtime, "open_download", return_value=Response(raw)):
                    with self.assertRaisesRegex(RuntimeError, "不安全|重复"):
                        self.prepare(asset)
                self.assertIsNone(runtime.installed_python(asset, self.cache))

    def test_asset_requires_exact_commit_specific_github_release_url(self):
        _, asset = self.archive()
        path = self.cache / runtime.MANIFEST
        path.write_text(json.dumps(asdict(asset)), encoding="utf-8")
        self.assertEqual(runtime.TrainingAsset.read(path), asset)
        invalid = replace(asset, url="https://example.test/" + runtime.ASSET)
        path.write_text(json.dumps(asdict(invalid)), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "清单无效"):
            runtime.TrainingAsset.read(path)

    def test_legacy_and_versioned_bundles_only_accept_their_own_training_url(self):
        _, legacy = self.archive()
        build = BuildInfo(VERSION, "2026-12-29", self.commit)
        historical = replace(legacy, url=runtime.asset_url(self.commit, build, historical=True))
        current = replace(legacy, url=runtime.asset_url(self.commit, build))
        wrong_commit = replace(current, console_commit="a" * 40)
        manifest = self.cache / BUNDLE_MANIFEST
        pin = self.cache / runtime.MANIFEST
        self.assertEqual(legacy.url, f"https://github.com/{runtime.REPOSITORY}/releases/download/"
                         f"windows-{self.commit}/{runtime.ASSET}")
        self.assertTrue(historical.url.endswith(f"/{build.historical_tag}/{build.archive('Training', historical=True)}"))
        self.assertTrue(current.url.endswith(f"/{build.release_tag}/MugglesWand-Training-{build.version}.zip"))
        for record, expected, rejected in (({}, legacy, (historical, current)),
                                           ({"console_build": build.as_dict()}, historical, (legacy, current)),
                                           ({"console_build": build.as_dict(), "release_tag": build.release_tag},
                                            current, (legacy, historical, wrong_commit))):
            manifest.write_text(json.dumps({"console_commit": self.commit} | record), encoding="utf-8")
            pin.write_text(json.dumps(asdict(expected)), encoding="utf-8")
            self.assertEqual(runtime.selected_asset(self.cache), expected)
            for wrong in rejected:
                pin.write_text(json.dumps(asdict(wrong)), encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "清单无效"):
                    runtime.selected_asset(self.cache)
        with self.assertRaisesRegex(RuntimeError, "不匹配"):
            manifest.write_text(json.dumps({"console_commit": self.commit, "console_build": build.as_dict(),
                                            "release_tag": build.historical_tag}), encoding="utf-8")
            runtime.selected_asset(self.cache)


if __name__ == "__main__":
    unittest.main()
