"""Hidden real Tk with the actual collector/store and a localhost protocol peer."""
from pathlib import Path
import json
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch


from console.ui.pages import capture as main
from console.ui.pages import training as gui_v3
from console.training import training_recipe
from tests.unit.test_training_recipe_v3 import defaults
from console.storage import gesture_dataset as data
from console.capture.raw_preprocessing import PROFILE_HASH, PROFILE_ID
from console.capture.smooth_preprocessing import Filter
from console.capture.smooth_preprocessing import PROFILE_ID as V3_ID, PROFILE_HASH as V3_HASH
from tests.integration.test_capture_v2 import LocalV2Wand, frame


class GuiV3Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)/"round"
        original = self.directory.parent / "default-fixture"
        defaults(original)
        default_source = patch.object(training_recipe, "DEFAULT_ORIGINAL_DIR", original)
        default_source.start()
        self.addCleanup(default_source.stop)
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *e: self.errors.append(e)
        with patch.object(main, "DEFAULT_DATA_DIR", self.directory), patch.object(gui_v3, "DEFAULT_DIRECTORY", self.directory):
            self.app = gui_v3.GestureApp(self.root)
        self.app.sound_enabled.set(False)
        self.app.host.set("127.0.0.1")
        self.addCleanup(self.destroy)

    def destroy(self):
        self.app.cancel.set()
        if self.app.worker:
            self.app.worker.join(3)
        try:
            self.app._destroy()
        except tk.TclError:
            pass

    def pump(self, predicate, seconds=6):
        end = time.monotonic()+seconds
        while not predicate() and time.monotonic()<end:
            self.root.update()
            time.sleep(.01)
        self.root.update()
        self.assertTrue(predicate(), self.app.feedback.get())
        self.assertEqual(self.errors, [])

    def caps(self, port=8081):
        result = dict(capture_protocol=2, capture_port=port, sample_hz=100, max_motion_ms=3000,
                      capture_preprocess_hash=PROFILE_HASH, supported_preprocess=[PROFILE_ID])
        self.app.capabilities, self.app.connection_mode = result, "normal"
        self.app.refresh()
        return result

    def test_default_dataset_does_not_create_fake_personal_rows(self):
        self.assertEqual(len(self.app.recollect_buttons), 13)
        self.assertTrue(self.app.train_button.instate(("!disabled",)))
        self.assertIn("默认补齐", self.app.row_counts[0].cget("text"))
        self.assertFalse(self.directory.exists())
        self.app.seconds.set("5.5")
        self.app.refresh()
        self.assertTrue(self.app.train_button.instate(("disabled",)))

    def test_real_capture_has_filtered_preview_and_commits_only_on_save(self):
        self.app.target.set("1")
        with LocalV2Wand() as wand:
            caps = self.caps(wand.port)
            with patch.object(gui_v3, "get_capabilities", return_value=caps):
                self.app._capture(8)
                self.pump(lambda: self.app.manual_state == "ready")
                self.app.begin_button.invoke()
                self.pump(lambda: self.app.manual_state == "recording")
                wand.send_frames([frame(i, .04 if i%2 else .08) for i in range(30)])
                self.pump(lambda: len(self.app.session.recording)==30)
                self.app.end_button.invoke()
                self.pump(lambda: self.app.manual_state=="preview")
                self.assertEqual(data.scan_dataset_v3(self.directory)[8].count, 0)
                self.assertNotEqual(self.app.trace.frames, self.app.trace.filtered_frames)
                self.app.save_button.invoke()
                self.pump(lambda: self.app.busy is None)
        self.assertEqual(data.scan_dataset_v3(self.directory)[8].count, 1)
        self.assertTrue(self.app.recollect_buttons[8].instate(("!disabled",)))
        self.assertTrue(self.app.capture_buttons[8].instate(("disabled",)))
        self.assertTrue(self.app.train_button.instate(("disabled",)))  # one personal row cannot use defaults
        self.assertEqual([c["type"] for c in wand.commands][0], "start")
        self.assertEqual([c["type"] for c in wand.commands][-1], "stop")

    def test_archive_restore_actions_preserve_other_class(self):
        for number in (0, 1):
            raw = [frame(i+100*number, .3) for i in range(30)]
            data.save_attempt(self.directory, number, dict(mode="manual", status="preview", frames=raw,
                              initial_state=Filter().state, max_seconds=3), save_sample=True)
        other = (self.directory/"1.csv").read_bytes()
        data.archive_gesture(self.directory, 0)
        self.app.refresh()
        self.assertEqual(self.app.row_counts[0].cget("text"), "待重采")
        self.app._restore()
        self.pump(lambda: self.app.busy is None)
        self.assertEqual(data.scan_dataset_v3(self.directory)[0].count, 1)
        self.assertEqual(other, (self.directory/"1.csv").read_bytes())

    def _build_record(self, bundle="a"*64, seconds=3):
        folder = self.directory.parent/"build"
        folder.mkdir(exist_ok=True)
        image = folder/"firmware.bin"
        image.write_bytes(b"test-image")
        (folder/"firmware.json").write_text(json.dumps({"model_bundle_sha256": bundle,
            "model_sha256": "b"*64, "max_motion_ms": seconds*1000, "firmware_sha256": "c"*64}))
        result = self.directory.parent/"training-result.json"
        result.write_text("{}")
        package = {"model_bundle_sha256": "a"*64, "model_sha256": "b"*64}
        return image, result, package

    def test_upload_refuses_a_different_compiled_package_before_any_ota(self):
        image, result, package = self._build_record(bundle="d"*64)
        with patch.object(gui_v3, "current_model_v3", return_value=(result, "ready")), \
             patch.object(gui_v3, "validate_model_package", return_value=package), \
             patch.object(gui_v3, "validate_recipe_current"), \
             patch.object(gui_v3, "prepare_firmware", return_value=image), \
             patch.object(gui_v3, "upload_firmware") as upload:
            self.app._upload()
            self.pump(lambda: self.app.busy is None)
        upload.assert_not_called()
        self.assertIn("编译产物", self.app.feedback.get())

    def test_unknown_legacy_model_requires_concrete_builtin_confirmation(self):
        image, _, package = self._build_record()
        with patch.object(gui_v3, "get_capabilities", side_effect=gui_v3.LegacyFirmwareError("missing")), \
             patch.object(gui_v3, "source_model_identity", return_value=package), \
             patch.object(gui_v3, "prepare_firmware", return_value=image) as build, \
             patch.object(gui_v3.messagebox, "askyesno", return_value=False) as confirm, \
             patch.object(gui_v3, "upload_firmware") as upload:
            self.app._bootstrap()
            self.pump(lambda: self.app.busy is None)
        build.assert_called_once()
        confirm.assert_called_once()
        self.assertIn(str(image), confirm.call_args.args[1])
        upload.assert_not_called()

    def test_post_upload_check_reports_wrong_package_or_policy(self):
        self.app.expected_install = {"expected_bundle": "a"*64, "expected_seconds": 5,
                                     "expected_inference_seconds": 5}
        caps = {**self.caps(), "model_bundle_sha256": "d"*64, "capture_max_motion_ms": 5000,
                "inference_max_motion_ms": 3000}
        checked = dict(mode="normal", capability_status="supported", capabilities=caps,
                       web=True, capture=True, details="Connected")
        with patch.object(main, "check_wand", return_value=checked):
            self.app._check()
            self.pump(lambda: self.app.busy is None)
        self.assertIn("不符", self.app.phase.get())
        self.assertIsNotNone(self.app.expected_install)

    def test_trial_outcome_is_explicit_and_not_overwritten_by_generic_phase(self):
        raw = [frame(i, .3) for i in range(30)]
        classified = {"prediction": 8, "score": .8, "accepted": True,
                      "top2": [{"class": 8, "score": .8}, {"class": 0, "score": .15}]}
        record = {"id": "trial", "expected_gesture": 0, "status": "complete",
                  "model": {"bundle_hash": "a"*64, "preprocess_id": V3_ID, "preprocess_hash": V3_HASH, "max_seconds": 3},
                  "intent": {"frames": raw, "initial_state": Filter().state, "duration_ms": 290},
                  "plot_frames": raw, "plot_filtered_frames": raw,
                  "candidates": [{"id": "one", "frames": raw, "classification": classified}],
                  "automatic": {"status": "single", "success": False}}
        self.app.busy, self.app.manual_state = "试练", "preview"
        self.app._display_trial(record)
        self.assertEqual(self.app.phase.get(), "错误触发模拟")
        self.assertIn("第二候选", self.app.feedback.get())
        self.app._emit("phase", message="试练已完成")
        self.pump(lambda: self.app.events.empty())
        self.assertEqual(self.app.phase.get(), "错误触发模拟")
        record.update(candidates=[], automatic={"status": "none", "success": False},
                      manual_diagnostic={"classification": classified})
        self.app._display_trial(record)
        self.assertEqual(self.app.phase.get(), "未完成自动截取")


if __name__ == "__main__":
    unittest.main()
