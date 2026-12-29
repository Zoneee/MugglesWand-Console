"""Device-free checks for isolated builds and ElegantOTA's wire protocol."""
from tests.fixtures.firmware import DeploymentFixture
from tests.fixtures.firmware import app_image, FakeWand
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from console.firmware import deployment


class DeploymentTests(DeploymentFixture):


    def test_manifest_detects_changed_data_and_model(self):
        data, result, manifest = self.manifest()
        self.assertEqual(deployment.validate_training_result(result, data)["classes"], 13)
        original = (data / "3.csv").read_bytes()
        (data / "3.csv").write_bytes(original + b"another row\n")
        with self.assertRaisesRegex(deployment.DeploymentError, "3.csv"):
            deployment.validate_training_result(result, data)
        (data / "3.csv").write_bytes(original)
        (result.parent / manifest["model_file"]).write_bytes(b"\x20\0\0\0TFL3different")
        with self.assertRaisesRegex(deployment.DeploymentError, "模型文件已变化"):
            deployment.validate_training_result(result, data)

    def test_manifest_rejects_invalid_interface_and_parameters(self):
        data, result, manifest = self.manifest()
        for key, value in (("std", [0, 1]), ("mean", [float("nan"), 0]), ("classes", 12), ("status", "failed"), ("input", {"shape": [1, 200], "dtype": "int8"}), ("model_file", "../gesture_model.tflite")):
            with self.subTest(key=key):
                changed = dict(manifest)
                changed[key] = value
                result.write_text(json.dumps(changed))
                with self.assertRaises(deployment.DeploymentError):
                    deployment.validate_training_result(result, data)

    def test_manifest_rejects_unexpected_root_csv(self):
        data, result, _ = self.manifest()
        (data / "13.csv").write_text("extra data")
        with self.assertRaisesRegex(deployment.DeploymentError, "多余文件.*13.csv"):
            deployment.validate_training_result(result, data)


    def test_build_preserves_original_and_uses_fresh_snapshot(self):
        _, result, _ = self.manifest()
        source, compiler = self.source_and_compiler()
        original = deployment._source_hashes(source)
        build_dir = self.root / "build"
        with patch.object(deployment, "local_pio_command", return_value=[sys.executable, str(compiler)]):
            output = deployment.prepare_firmware(source, result, build_dir, self.cancel, self.emit)
        self.assertEqual(output.read_bytes(), app_image(b"fresh"))
        self.assertEqual(deployment._source_hashes(source), original)
        self.assertEqual((source / ".pio/build" / deployment.FIRMWARE_ENV / "firmware.bin").read_bytes(), app_image(b"stale"))
        new_source = (build_dir / "source/src/Model/gesture_inference.cpp").read_text()
        self.assertIn("{0.2f, -0.3f}", new_source)
        self.assertIn("compiler stdout", (build_dir / "build.log").read_text())
        self.assertIn("compiler stderr", (build_dir / "build.log").read_text())
        with patch.object(deployment, "local_pio_command", return_value=[sys.executable, str(compiler)]), self.assertRaisesRegex(deployment.DeploymentError, "已存在"):
            deployment.prepare_firmware(source, result, build_dir, self.cancel, self.emit)

    def test_failed_build_never_returns_stale_firmware(self):
        _, result, _ = self.manifest()
        source, compiler = self.source_and_compiler(exit_code=2)
        with patch.object(deployment, "local_pio_command", return_value=[sys.executable, str(compiler)]), self.assertRaisesRegex(deployment.DeploymentError, "编译失败"):
            deployment.prepare_firmware(source, result, self.root / "failed", self.cancel, self.emit)
        self.assertFalse((self.root / "failed/firmware.bin").exists())

    def test_check_distinguishes_normal_and_ota(self):
        with FakeWand(mode="normal") as wand:
            report = deployment.check_wand("127.0.0.1", **wand.ports)
            self.assertEqual((report["web"], report["tcp"], report["mode"]), (True, True, "normal"))
            self.assertIn("Build Time:", report["info"])
            wand.mode = "ota"
            report = deployment.check_wand("127.0.0.1", **wand.ports)
            self.assertEqual((report["web"], report["tcp"], report["mode"]), (False, False, "ota"))
            self.assertEqual(wand.commands, [b"info\n"])

    def test_successful_upload_uses_md5_and_file_multipart(self):
        with FakeWand(mode="normal") as wand:
            result = deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit, ota_host="127.0.0.1", **wand.ports)
            self.assertTrue(result["uploaded"])
            self.assertTrue(result["reconnected"])
            self.assertEqual(wand.commands[0], b"ota\n")
            start = next(path for method, path in wand.requests if path.startswith("/ota/start?"))
            query = parse_qs(urlsplit(start).query)
            self.assertEqual(query, {"mode": ["fw"], "hash": [hashlib.md5(self.firmware.read_bytes()).hexdigest()]})
            self.assertIn(b'name="file"; filename="firmware.bin"', wand.upload_body)
            self.assertIn(self.firmware.read_bytes(), wand.upload_body)
            self.assertEqual(len(wand.upload_body), int(wand.upload_headers["Content-Length"]))
            self.assertEqual(sum(method == "POST" for method, _ in wand.requests), 1)
            self.assertEqual([payload["active"] for event, payload in self.events if event == "critical"], [True, False])

    def test_start_rejection_never_posts(self):
        with FakeWand(start_status=400) as wand:
            with self.assertRaisesRegex(deployment.DeploymentError, "拒绝开始"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit, **wand.ports)
            self.assertFalse(any(method == "POST" for method, _ in wand.requests))
            self.assertEqual(self.events[-1], ("critical", {"active": False}))

    def test_uncertain_upload_is_not_retried_or_reported_successful(self):
        with FakeWand(drop_upload=True) as wand:
            with self.assertRaisesRegex(deployment.DeploymentError, "未确认"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit, **wand.ports)
            self.assertEqual(sum(method == "POST" for method, _ in wand.requests), 1)
            self.assertNotIn(("progress", {"value": 100}), self.events)

    def test_rejected_upload_is_not_retried(self):
        with FakeWand(upload_status=400) as wand:
            with self.assertRaisesRegex(deployment.DeploymentError, "MD5 mismatch"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit, **wand.ports)
            self.assertEqual(sum(method == "POST" for method, _ in wand.requests), 1)
            self.assertNotIn(("progress", {"value": 100}), self.events)

    def test_upload_success_without_recovery_is_reported_separately(self):
        with FakeWand() as wand, patch.object(deployment, "RECONNECT_SECONDS", 0):
            result = deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit, **wand.ports)
            self.assertEqual((result["uploaded"], result["reconnected"]), (True, False))

    def test_waiting_for_hotspot_is_cancellable_before_start(self):
        def emit(event, **payload):
            self.emit(event, **payload)
            if event == "phase" and "请将电脑连接" in payload["message"]:
                self.cancel.set()

        with FakeWand(mode="normal") as wand:
            with self.assertRaises(deployment.DeploymentCancelled):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, emit, ota_host="127.0.0.1", **wand.ports)
            self.assertFalse(any("/ota/start" in path or method == "POST" for method, path in wand.requests))

    def test_cancel_during_critical_section_finishes_write(self):
        with FakeWand(on_start=self.cancel.set) as wand:
            result = deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit, **wand.ports)
            self.assertTrue(result["uploaded"])
            self.assertFalse(result["reconnected"])
            self.assertEqual(sum(method == "POST" for method, _ in wand.requests), 1)

    def test_cancel_queued_at_critical_transition_prevents_start(self):
        def emit(event, **payload):
            self.emit(event, **payload)
            if event == "critical" and payload["active"]:
                self.cancel.set()

        with FakeWand() as wand:
            with self.assertRaises(deployment.DeploymentCancelled):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, emit, **wand.ports)
            self.assertFalse(any("/ota/start" in path or method == "POST" for method, path in wand.requests))
            self.assertEqual(self.events[-1], ("critical", {"active": False}))

    def test_firmware_validation_precedes_any_connection(self):
        for content in (b"", b"not firmware", app_image()[:12] + b"\0\0" + app_image()[14:], app_image() + b"x" * deployment.OTA_PARTITION_BYTES):
            self.firmware.write_bytes(content)
            with patch.object(deployment, "_root_mode") as network, self.assertRaises(deployment.DeploymentError):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit)
            network.assert_not_called()

    def test_cancel_before_upload_makes_no_connection(self):
        self.cancel.set()
        with patch.object(deployment, "_root_mode") as network, self.assertRaises(deployment.DeploymentCancelled):
            deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit)
        network.assert_not_called()

    def test_wrong_pinned_firmware_hash_prevents_any_device_connection(self):
        with patch.object(deployment, "_root_mode") as network:
            with self.assertRaisesRegex(deployment.DeploymentError, "构建记录不一致"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit, expected_firmware_sha256="0" * 64)
            network.assert_not_called()

    def test_ota_target_identity_mismatch_blocks_first_write(self):
        with FakeWand(device_id="a1b2c3d4e5f6") as wand:
            with self.assertRaisesRegex(deployment.DeploymentError, "不属于刚才检查的魔杖"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit,
                                           expected_device_id="f6e5d4c3b2a1", **wand.ports)
            self.assertFalse(any("/ota/start" in path or method == "POST" for method, path in wand.requests))
        with FakeWand(device_id="a1b2c3d4e5f6", attest_normal=True) as wand:
            result = deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit,
                                                expected_device_id="a1b2c3d4e5f6", **wand.ports)
            self.assertTrue(result["uploaded"])

    def test_reused_normal_address_cannot_receive_ota_command(self):
        with FakeWand(mode="normal", attest_normal=True, device_id="f6e5d4c3b2a1") as wand:
            with self.assertRaisesRegex(deployment.IdentityMismatch, "不对应所选魔杖"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit,
                                           expected_device_id="a1b2c3d4e5f6", **wand.ports)
            self.assertFalse(wand.commands)
            self.assertFalse(any(path.startswith("/ota/start") for _, path in wand.requests))

    def test_wrong_device_after_write_is_not_counted_as_successful_reconnection(self):
        with (
            FakeWand(attest_normal=True, after_write_id="f6e5d4c3b2a1") as wand,
            patch.object(deployment, "RECONNECT_SECONDS", 0.1),
            patch.object(deployment, "POLL_SECONDS", 0.01),
        ):
            result = deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit,
                                                expected_device_id="a1b2c3d4e5f6", **wand.ports)
            self.assertTrue(result["uploaded"])
            self.assertFalse(result["reconnected"])
            self.assertFalse(wand.commands)

    def test_unrelated_ota_page_cannot_replace_selected_normal_device(self):
        with FakeWand(mode="normal") as wand:
            real_root_mode = deployment._root_mode
            def root_mode(host, port=80):
                return "ota" if host == "127.0.0.2" else real_root_mode(host, port)
            def emit(event, **payload):
                if event == "phase" and "请将电脑连接" in payload.get("message", ""):
                    self.cancel.set()
            with patch.object(deployment, "_root_mode", side_effect=root_mode):
                with self.assertRaises(deployment.DeploymentCancelled):
                    deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, emit,
                                               ota_host="127.0.0.2", **wand.ports)
            # Cancellation returns as soon as the client has sent the command.
            # The loopback server may not have been scheduled to read it yet.
            self.assertTrue(wand.ota_received.wait(2), "Selected device never received the OTA command")
            self.assertIn(b"ota\n", wand.commands)
            self.assertFalse(any(method == "POST" for method, _ in wand.requests))

    def test_ota_model_pov_and_binding_revision_must_match_checked_state(self):
        for expected, message in (({"expected_model_bundle":"x"*64}, "模型已变化"),
                                  ({"expected_pov_library":"x"*64}, "光绘库已变化"),
                                  ({"expected_bindings_revision":5}, "绑定已变化")):
            with self.subTest(expected=expected), FakeWand() as wand:
                with self.assertRaisesRegex(deployment.DeploymentError, message):
                    deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit,
                                               expected_device_id="a1b2c3d4e5f6", **expected, **wand.ports)
                self.assertFalse(any("/ota/start" in path or method == "POST" for method, path in wand.requests))

    def test_changed_dataset_during_hotspot_wait_blocks_start(self):
        data, result, _ = self.manifest()

        def emit(event, **payload):
            self.emit(event, **payload)
            if event == "phase" and "请将电脑连接" in payload["message"]:
                with (data / "7.csv").open("a") as handle:
                    handle.write("7,3,4\n")

        with FakeWand(mode="normal") as wand:
            with self.assertRaisesRegex(deployment.DeploymentError, "7.csv"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, emit,
                    ota_host="127.0.0.1", **wand.ports,
                    preflight=lambda: deployment.validate_training_result(result, data),
                    expected_firmware_sha256=deployment._sha256(self.firmware))
            self.assertFalse(any("/ota/start" in path or method == "POST" for method, path in wand.requests))
            self.assertFalse(any(event == "critical" for event, _ in self.events))

    def test_changed_model_selection_during_hotspot_wait_blocks_start(self):
        selected = ["original-result"]

        def emit(event, **payload):
            self.emit(event, **payload)
            if event == "phase" and "请将电脑连接" in payload["message"]:
                selected[0] = "new-result"

        def preflight():
            if selected[0] != "original-result":
                raise deployment.DeploymentError("训练结果选择已变化")

        with FakeWand(mode="normal") as wand:
            with self.assertRaisesRegex(deployment.DeploymentError, "选择已变化"):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, emit,
                    ota_host="127.0.0.1", **wand.ports, preflight=preflight)
            self.assertFalse(any("/ota/start" in path or method == "POST" for method, path in wand.requests))

    def test_preflight_cancellation_wins_before_start(self):
        with FakeWand() as wand:
            with self.assertRaises(deployment.DeploymentCancelled):
                deployment.upload_firmware("127.0.0.1", self.firmware, self.cancel, self.emit,
                    **wand.ports, preflight=self.cancel.set)
            self.assertFalse(any("/ota/start" in path or method == "POST" for method, path in wand.requests))

if __name__ == "__main__":
    unittest.main()
