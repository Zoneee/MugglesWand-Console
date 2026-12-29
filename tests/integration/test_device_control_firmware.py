"""Execute real DeviceControl.cpp with file-backed NVS and host HTTP adapters."""
from tests.fixtures.firmware_stubs import DEVICE_CONTROL as STUBS
from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[4] / "2.Firmware/MugglesWand-src/src"

class DeviceControlFirmwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("g++") or shutil.which("clang++")
        library = SOURCE.parent / ".pio/libdeps/esp32-s3-fh4r2/ArduinoJson/src"
        if not compiler or not (library / "ArduinoJson.h").is_file():
            raise unittest.SkipTest("Native compiler and cached ArduinoJson required")
        cls.temp = tempfile.TemporaryDirectory(prefix="wand-device-control-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.folder = Path(cls.temp.name)
        for name, content in STUBS.items():
            path = cls.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        cls.binary = cls.folder / "control"
        result = subprocess.run([compiler, "-std=c++17", "-Wall", "-Wextra", "-pthread", "-I", str(cls.folder), "-I", str(SOURCE), "-I", str(library), str(SOURCE / "Service/DeviceControl.cpp"), str(cls.folder / "runner.cpp"), "-o", str(cls.binary)], capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    def setUp(self):
        self.nvs = self.folder / f"nvs-{self._testMethodName}"
        self.env = {**os.environ, "WAND_TEST_NVS_FILE": str(self.nvs)}

    def run_control(self, *args, fail_write=False):
        env = {**self.env, **({"WAND_TEST_FAIL_WRITE": "1"} if fail_write else {})}
        run = subprocess.run([str(self.binary), *args], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        code, payload = run.stdout.split("\n", 1)
        return int(code), json.loads(payload)

    def test_missing_defaults_debug_on_and_saved_false_survives_process_restart(self):
        _, initial = self.run_control()
        self.assertTrue(initial["recognition_enabled"])
        self.assertTrue(initial["debug_enabled"])
        self.assertEqual(initial["actual_mode"], "recognition")
        code, update = self.run_control("put", json.dumps({"recognition_enabled": False, "debug_enabled": False, "expected_revision": 1}))
        self.assertEqual(code, 200)
        self.assertEqual(update["settings"]["revision"], 2)
        self.assertTrue(self.nvs.is_file())
        _, rebooted = self.run_control()
        self.assertFalse(rebooted["recognition_enabled"])
        self.assertFalse(rebooted["debug_enabled"])
        self.assertEqual(rebooted["actual_mode"], "stopped")
        self.assertEqual(rebooted["settings_revision"], 2)

    def test_invalid_storage_stops_and_keeps_reason_visible_after_boot(self):
        self.nvs.write_bytes(b"corrupt configuration")
        _, state = self.run_control()
        self.assertFalse(state["recognition_enabled"])
        self.assertEqual(state["actual_mode"], "stopped")
        self.assertEqual(state["reason"], "settings_invalid")

    def test_http_revision_and_write_failure_leave_settings_unchanged(self):
        data = {"recognition_enabled": False, "debug_enabled": False, "expected_revision": 99}
        code, failed = self.run_control("put", json.dumps(data))
        self.assertEqual((code, failed["error"]), (409, "revision_conflict"))
        self.assertFalse(self.nvs.exists())
        data["expected_revision"] = 1
        code, failed = self.run_control("put", json.dumps(data), fail_write=True)
        self.assertEqual((code, failed["error"]), (503, "settings_save_failed"))
        self.assertTrue(failed["settings"]["recognition_enabled"])
        self.assertTrue(failed["settings"]["debug_enabled"])
        self.assertEqual(failed["settings"]["revision"], 1)

    def test_stale_result_cannot_replace_current_result_after_capture(self):
        _, state = self.run_control("epochs")
        self.assertEqual(state["last_result"]["gesture"], 0)
        self.assertEqual(state["last_result"]["outcome"], "recognized")
        self.assertTrue(state["recognition_running"])

    def test_accepted_mode_dispatch_keeps_result_and_independent_action_token(self):
        _, state = self.run_control("dispatch")
        self.assertEqual(state["actual_mode"], "pov")
        self.assertEqual(state["last_result"]["outcome"], "executed")
        self.assertAlmostEqual(state["last_result"]["confidence"], .9)

    def test_disable_is_serialized_with_dispatch_and_blocks_old_generation(self):
        _, state = self.run_control("race")
        self.assertFalse(state["recognition_enabled"])
        self.assertEqual(state["actual_mode"], "stopped")

    def test_failed_start_enqueue_keeps_previous_inference_mode(self):
        _, state = self.run_control("queuefail")
        self.assertEqual(state["actual_mode"], "recognition")
        self.assertTrue(state["recognition_running"])
        self.assertIsNone(state["session_id"])
        self.assertFalse(state["resume_required"])

    def test_mode_motion_cannot_relight_pov_after_disable_cleanup(self):
        _, state = self.run_control("moderace")
        self.assertFalse(state["recognition_enabled"])
        self.assertEqual(state["actual_mode"], "stopped")

    def test_ota_waits_for_configuration_commit_before_exposing_identity(self):
        _, state = self.run_control("configrace")
        self.assertEqual(state["actual_mode"], "ota")
        self.assertFalse(state["recognition_running"])

    def test_configuration_cannot_commit_after_ota_has_started(self):
        _, state = self.run_control("configafterota")
        self.assertEqual(state["actual_mode"], "ota")
