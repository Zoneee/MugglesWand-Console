"""Explicit OTA boundaries. No network adapter or live device involved."""

from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests.fixtures.device import Sim44, ID
from tests.fixtures.firmware import FakeWand, app_image
from console.bindings.pov_library import builtin_library, load_library, save_library
from console.device.identity import DeviceChanged
from console.firmware import upgrade_flow as flow
from console.storage.io import atomic_json


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pending = self.root / "pending.json"
        self.client = Sim44()
        self.client.caps["network_version"] = 1
        self.client.current_state["network"]["boot_id"] = 42
        self.target = flow.capture_device(self.client, ID)
        self.bin = self.root / "firmware.bin"
        self.bin.write_bytes(app_image(b"a" * 64 + b"f" * 64))
        self.job = flow.file_job(self.bin, self.target, self.root)
        self.cancel = threading.Event()

    def test_network_build_and_install_pin_real_assets_policy_and_bindings(self):
        package = {"model_sha256": "e" * 64, "model_bundle_sha256": "a" * 64}
        library = builtin_library()
        digest = library["pov_library_sha256"]
        self.client.caps.update(capture_max_motion_ms=4000, pov_library_sha256=digest)
        self.target = flow.capture_device(self.client, ID)

        def compile_test(firmware, model_path, destination, cancel, emit, **options):
            self.assertIsNone(model_path)
            self.assertTrue(options["preserve_model"])
            self.assertEqual(options["max_seconds"], 4)
            self.assertEqual(options["pov_library"], library)
            destination.mkdir()
            save_library(destination / "pov-library.json", options["pov_library"])
            image = destination / "firmware.bin"
            image.write_bytes(self.bin.read_bytes())
            atomic_json(destination / "firmware.json", {
                **package, "firmware_sha256": flow.dep._sha256(image),
                "max_motion_ms": 4000, "pov_library_sha256": library["pov_library_sha256"],
            })
            return image

        with (patch.object(flow.dep, "preservation_model", return_value=None),
              patch.object(flow.dep, "source_model_identity", return_value=package),
              patch.object(flow.dep, "prepare_firmware", side_effect=compile_test),
              patch.object(flow.dep, "upload_firmware") as send):
            prepared = flow.build(self.target, "network", self.root, 1, self.root, None, None, self.cancel, None)
            send.assert_not_called()
        expected = prepared["expected"]
        self.assertEqual((expected["capture"], expected["seconds"], expected["pov"]), (4, 1, digest))
        image = Path(prepared["file"])
        self.assertEqual(load_library(image.parent / "pov-library.json"), library)
        with patch.multiple(flow, DATA_ROOT=self.root / "empty", FIRMWARE_DIR=self.root / "source"):
            self.assertIn(str(image), [item["path"] for item in flow.inventory(self.root / "round", self.root)])
        real_upload = flow.dep.upload_firmware
        with FakeWand(mode="normal", device_id=ID, model_bundle=expected["bundle"], pov_library=digest,
                      bindings_revision=8, attest_normal=True) as peer:
            def upload(host, *args, **options):
                self.assertEqual(host, "127.0.0.1")
                self.assertEqual(options["expected_device_id"], ID)
                self.assertEqual(options["expected_pov_library"], digest)
                self.assertEqual(options["expected_bindings_revision"], 8)
                return real_upload(host, *args, ota_host=host, **peer.ports, **options)

            with patch.object(flow.dep, "upload_firmware", side_effect=upload) as send:
                for values, key, replacement in (
                    (self.client.caps, "capture_max_motion_ms", 3000),
                    (self.client.current_bindings, "revision", 9),
                    (self.client.caps, "device_id", "012345abcdef"),
                ):
                    with self.subTest(changed=key), patch.dict(values, {key: replacement}):
                        with self.assertRaises((flow.Error, DeviceChanged)):
                            flow.install(prepared, self.client, "127.0.0.1", self.pending,
                                         self.cancel, lambda *a, **kw: None)
                send.assert_not_called()
                self.assertEqual(peer.requests, [])
                self.assertEqual(peer.commands, [])
                self.assertFalse(self.pending.exists())
                result = flow.install(prepared, self.client, "127.0.0.1", self.pending,
                                      self.cancel, lambda *a, **kw: None)
                self.assertTrue(result["uploaded"] and result["reconnected"])
                send.assert_called_once()
        self.assertEqual(flow.read(self.pending)["stage"], "received")
        self.assertIn(image.read_bytes(), peer.upload_body)

    def test_new_round_before_write_rejects_previously_prepared_model(self):
        job = dict(self.job, action="model", directory=str(self.root), model_path="old-run")
        with (patch.object(flow, "current_model_v3", return_value=(self.root / "new-run", "")),
              patch.object(flow.dep, "upload_firmware") as send,
              self.assertRaisesRegex(flow.Error, "训练来源发生变化")):
            self.run_job(job)
        send.assert_not_called()

    def run_job(self, job, resume=False):
        return flow.install(
            job, self.client, "never.connect", self.pending, self.cancel, lambda *a, **kw: None, resume=resume
        )

    def test_resume_matches_identity_and_never_repeats_unknown(self):
        def interrupted(host, path, cancel, emit, **kwargs):
            self.assertTrue(kwargs["resume_ota_only"])
            self.assertEqual(kwargs["expected_device_id"], ID)
            self.assertEqual(kwargs["expected_bindings_revision"], 8)
            emit("phase", message="正在写入固件")
            raise flow.Error("断线")

        with patch.object(flow.dep, "upload_firmware", side_effect=flow.Error("等待热点")):
            with self.assertRaises(flow.Error):
                self.run_job(self.job)
        pending = flow.read(self.pending)
        self.assertEqual(pending["stage"], "waiting")
        with patch.object(flow.dep, "upload_firmware", side_effect=interrupted) as call:
            with self.assertRaisesRegex(flow.Error, "断线"):
                self.run_job(pending, True)
            self.assertEqual(flow.read(self.pending)["stage"], "uncertain")
            with self.assertRaises(flow.Error):
                self.run_job(pending, True)
            self.assertEqual(call.call_count, 1)

    def test_changed_file_and_changed_device_block_install(self):
        with patch.object(flow.dep, "upload_firmware") as call:
            self.client.current_bindings["revision"] += 1
            with self.assertRaises(flow.Error):
                self.run_job(self.job)
            self.bin.write_bytes(app_image(b"something-else"))
            with self.assertRaises(flow.Error):
                self.run_job(self.job)
            call.assert_not_called()

    def test_resume_never_sends_normal_command(self):
        with (
            patch.object(flow.dep, "_root_mode", return_value="normal"),
            patch.object(flow.dep.socket, "create_connection") as connect,
        ):
            with self.assertRaises(flow.Error):
                flow.dep.upload_firmware("unused", self.bin, self.cancel, None, resume_ota_only=True)
            connect.assert_not_called()

    def test_postflight_checks_boot_and_content(self):
        self.assertFalse(all(flow.verify(self.job, self.client).values()))
        self.client.current_state["network"]["boot_id"] = 43
        self.assertTrue(all(flow.verify(self.job, self.client).values()))
        self.client.current_bindings["bindings"][7]["enabled"] = False
        self.assertFalse(all(flow.verify(self.job, self.client).values()))

    def test_short_and_full_build_ids_preserve_other_checks(self):
        elf = "0123456789abcdef" * 4
        self.job["expected"].update(elf=elf, management=1)
        self.client.telemetry.update(firmware="5.2.1+runtime4.4", elf_sha256=elf[:16])
        self.assertFalse(all(flow.verify(self.job, self.client).values()))
        self.client.current_state["network"]["boot_id"] = self.client.telemetry["boot_id"] = 43
        for length, method in [(16, "short"), (64, "full")]:
            self.client.telemetry["elf_sha256"] = elf[:length].upper()
            result = flow.verification_report(self.job, self.client)
            self.assertTrue(all(result["checks"].values()))
            self.assertEqual(result["method"], method)
            self.assertIn(f"{length} / 64", result["detail"])
            self.client.telemetry["elf_sha256"] = elf[: length - 1] + "0"
            self.assertIs(flow.verify(self.job, self.client)["已安装固件核对"], False)
        self.client.telemetry["elf_sha256"] = elf[:16]
        self.client.current_bindings["revision"] += 1
        self.assertFalse(all(flow.verify(self.job, self.client).values()))

    def test_bad_or_missing_identity_is_unknown(self):
        for value in [None, "", "g" * 16, "0" * 15, "0" * 32, "0" * 65, "0" * 64 + "\n", 123]:
            result = flow.firmware_identity("0" * 64, {"firmware": "4.4", "elf_sha256": value})
            self.assertIsNone(result[0])
        self.assertIsNone(flow.firmware_identity("0" * 64, {"firmware": "4.5", "elf_sha256": "0" * 16})[0])
        self.assertIsNone(flow.firmware_identity("0" * 16, {"firmware": "4.4", "elf_sha256": "0" * 16})[0])

    def test_explicit_compile_only_no_upload(self):
        package = {"model_sha256": "e" * 64, "model_bundle_sha256": "a" * 64}

        def compile_test(fw, path, destination, cancel, emit, **kwargs):
            self.assertIsNone(path)
            destination.mkdir(parents=True, exist_ok=True)
            target = destination / "firmware.bin"
            target.write_bytes(self.bin.read_bytes())
            atomic_json(
                destination / "firmware.json",
                dict(
                    package,
                    firmware_sha256=flow.dep._sha256(target),
                    max_motion_ms=3000,
                    pov_library_sha256=kwargs["pov_library"]["pov_library_sha256"],
                ),
            )
            return target

        with (
            patch.object(flow.dep, "source_model_identity", return_value=package),
            patch.object(flow.dep, "prepare_firmware", side_effect=compile_test),
            patch.object(flow.dep, "upload_firmware") as send,
        ):
            job = flow.build(None, "builtin", self.root, 3, self.root, None, None, self.cancel, None)
            self.assertEqual(job["expected"]["seconds"], 1)
            self.assertEqual(job["stage"], "prepared")
            send.assert_not_called()
