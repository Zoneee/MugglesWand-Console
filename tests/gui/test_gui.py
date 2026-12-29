"""Hidden Tk V2 integration with temporary datasets and a localhost wand."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch


from console.capture import capture_v2
from console.storage import legacy_dataset as data
from console.ui.pages import capture as main
from console.training import workflow
from console.capture.raw_preprocessing import PROFILE, PROFILE_HASH, PROFILE_ID
from tests.integration.test_capture_v2 import LocalV2Wand, frame


def attempt(start=0, strength=.05):
    return {"mode": "manual", "status": "preview",
            "frames": [frame(i, strength) for i in range(start, start+30)]}


class GuiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.withdraw()
        self.callback_errors = []
        self.root.report_callback_exception = lambda *error: self.callback_errors.append(error)
        with patch.object(main, "DEFAULT_DATA_DIR", self.directory):
            self.app = main.GestureApp(self.root)
        self.app.sound_enabled.set(False)
        self.app.host.set("127.0.0.1")
        self.root.update()
        self.addCleanup(self.destroy)

    def destroy(self):
        self.app.cancel.set()
        worker = self.app.worker
        if worker and worker.is_alive():
            worker.join(2)
        try:
            self.app._destroy()
        except tk.TclError:
            pass

    def pump_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.root.update()
        self.assertTrue(predicate(), "GUI work did not reach the expected state")
        self.assertEqual(self.callback_errors, [])

    def capabilities(self, port=8081):
        value = {"capture_protocol": 2, "capture_port": port, "sample_hz": 100,
                 "max_motion_ms": 3000, "capture_preprocess_hash": PROFILE_HASH,
                 "supported_preprocess": [PROFILE_ID]}
        self.app.capabilities = value
        self.app.connection_mode = "normal"
        self.app.refresh()
        return value

    def test_check_gates_capture_and_offers_bootstrap_for_legacy_firmware(self):
        self.assertTrue(all(button.instate(("disabled",)) for button in self.app.capture_buttons))
        self.assertTrue(self.app.bootstrap_button.instate(("disabled",)))
        original_get, owner = self.app.host.get, threading.get_ident()
        checked = []

        def get():
            self.assertEqual(threading.get_ident(), owner)
            return original_get()

        def old_check(host):
            checked.append((host, threading.get_ident()))
            return {"mode": "normal", "web": True, "tcp": True, "capture": False,
                    "capabilities": None, "capability_status": "legacy", "details": "Legacy firmware fixture", "info": ""}

        with patch.object(self.app.host, "get", side_effect=get), patch.object(main, "check_wand", side_effect=old_check):
            self.app._check()
            self.pump_until(lambda: self.app.busy is None)
        self.assertEqual(checked[0][0], "127.0.0.1")
        self.assertNotEqual(checked[0][1], owner)
        self.assertTrue(self.app.bootstrap_button.instate(("!disabled",)))
        self.assertTrue(all(button.instate(("disabled",)) for button in self.app.capture_buttons))
        self.capabilities()
        self.assertTrue(all(button.instate(("!disabled",)) for button in self.app.capture_buttons))
        self.assertTrue(self.app.bootstrap_button.instate(("disabled",)))
        self.app.host.set("127.0.0.2")
        self.app.refresh()
        self.assertIsNone(self.app.capabilities)
        self.assertTrue(all(button.instate(("disabled",)) for button in self.app.capture_buttons))

    def test_unknown_capability_does_not_offer_model_reset(self):
        result = {"mode": "normal", "web": True, "tcp": True, "capture": False,
                  "capabilities": None, "capability_status": "unknown", "details": "temporary error", "info": ""}
        with patch.object(main, "check_wand", return_value=result):
            self.app._check()
            self.pump_until(lambda: self.app.busy is None)
        self.assertTrue(self.app.bootstrap_button.instate(("disabled",)))
        self.assertTrue(all(button.instate(("disabled",)) for button in self.app.capture_buttons))

    def test_bootstrap_rechecks_device_before_replacing_source_model(self):
        self.app.connection_mode = "normal"
        self.app.capability_status = "legacy"
        self.app.refresh()
        with patch.object(main, "get_capabilities", return_value={"capture_protocol": 2}), \
                patch.object(main, "prepare_capture_firmware") as prepare:
            self.app._bootstrap()
            self.pump_until(lambda: self.app.busy is None)
        prepare.assert_not_called()
        self.assertEqual(self.app.phase.get(), "操作未完成")

    def test_real_manual_preview_does_not_count_until_save_and_locks_settings(self):
        self.app.target.set("1")
        with LocalV2Wand() as wand:
            capabilities = self.capabilities(wand.port)
            with patch.object(main, "get_capabilities", return_value=capabilities):
                self.app._capture(8)
                self.assertTrue(all(control.instate(("disabled",)) for control in self.app.settings_controls))
                self.assertTrue(all(button.instate(("disabled",)) for button in self.app.capture_buttons))
                self.app._select(1)
                self.assertEqual(self.app.selected, 8)
                self.pump_until(lambda: self.app.manual_state == "ready")
                self.assertTrue(self.app.begin_button.instate(("!disabled",)))
                self.app.begin_button.invoke()
                self.pump_until(lambda: self.app.manual_state == "recording")
                wand.send_frames([frame(i, .03) for i in range(30)])
                self.pump_until(lambda: len(self.app.session.recording) == 30)
                self.app.end_button.invoke()
                self.pump_until(lambda: self.app.manual_state == "preview")
                self.assertEqual(data.scan_dataset_v2(self.directory)[8].count, 0)
                self.assertEqual(self.app.counter.get(), "已保存 0 / 1")
                self.assertEqual(len(self.app.trace.frames), 30)
                self.assertFalse((self.directory / "8.csv").exists())
                self.assertTrue(self.app.save_button.instate(("!disabled",)))
                self.app.save_button.invoke()
                self.pump_until(lambda: self.app.busy is None)
        self.assertEqual(data.scan_dataset_v2(self.directory)[8].count, 1)
        self.assertEqual(self.app.counter.get(), "已保存 1 / 1")
        self.assertTrue(self.app.capture_buttons[8].instate(("disabled",)))
        self.assertTrue(self.app.capture_buttons[0].instate(("!disabled",)))
        self.assertTrue(all(control.instate(("!disabled",)) for control in self.app.settings_controls))
        self.assertEqual([command["type"] for command in wand.commands][0], "start")
        self.assertEqual([command["type"] for command in wand.commands][-1], "stop")

    def test_cancel_preserves_saved_rows_and_retains_current_partial_trajectory(self):
        data.save_attempt(self.directory, 8, attempt(), save_sample=True)
        before = (self.directory / "8.csv").read_bytes()
        with LocalV2Wand() as wand:
            capabilities = self.capabilities(wand.port)
            with patch.object(main, "get_capabilities", return_value=capabilities):
                self.app._capture(8)
                self.pump_until(lambda: self.app.manual_state == "ready")
                self.app.begin_button.invoke()
                self.pump_until(lambda: self.app.manual_state == "recording")
                wand.send_frames([frame(i, .4) for i in range(20)])
                self.pump_until(lambda: len(self.app.session.recording) == 20)
                self.app._stop()
                self.pump_until(lambda: self.app.busy is None)
        self.assertEqual((self.directory / "8.csv").read_bytes(), before)
        self.assertEqual(self.app.counter.get(), "已保存 1 / 5")
        self.assertEqual(self.app.phase.get(), "采集已停止，已保存 1 / 5 条")
        history = data.load_attempts(self.directory, 8)
        self.assertEqual([record["status"] for record in history], ["saved", "interrupted"])
        self.assertEqual(self.app.attempt_index, 1)
        self.assertEqual(self.app.trace.frames, history[-1]["frames"])

    def test_space_inside_inputs_does_not_start_or_end_a_recording(self):
        session = capture_v2.CaptureSession("ignored", self.directory, 0, 5, "manual", self.app._emit)
        self.app.busy, self.app.session, self.app.manual_state = "采集", session, "ready"
        checkbox = tk.Checkbutton(self.root)
        for widget in (self.app.host_entry, self.app.dir_entry, self.app.spin, self.app.mode_combo,
                       self.app.log_text, self.app.begin_button, self.app.check_button, checkbox):
            self.assertIsNone(self.app._space(SimpleNamespace(widget=widget)))
        self.assertTrue(session.commands.empty())
        self.assertEqual(self.app._space(SimpleNamespace(widget=self.root)), "break")
        self.assertEqual(session.commands.get_nowait()[0], "begin")
        self.app.manual_state = "recording"
        self.assertEqual(self.app._space(SimpleNamespace(widget=self.root)), "break")
        self.assertEqual(session.commands.get_nowait()[0], "end")

    def test_all_thirteen_trace_buttons_select_latest_saved_or_unsaved_history(self):
        saved = data.save_attempt(self.directory, 12, attempt(), save_sample=True)
        preview = data.save_attempt(self.directory, 12, attempt(40, .1))
        self.assertEqual(len(self.app.trace_buttons), 13)
        self.assertEqual(len(self.app.capture_buttons), 13)
        self.app.trace_buttons[12].invoke()
        self.assertEqual(self.app.selected, 12)
        self.assertEqual(self.app.attempt_index, 1)
        self.assertEqual(self.app.trace.frames, preview["frames"])
        self.app.previous_button.invoke()
        self.assertEqual(self.app.attempt_index, 0)
        self.assertEqual(self.app.trace.frames, saved["frames"])
        self.assertEqual(self.app.trace.used_range, (saved["used_start"], saved["used_end"]))
        self.app.next_button.invoke()
        self.assertEqual(self.app.trace.frames, preview["frames"])
        self.app.trace_buttons[0].invoke()
        self.assertEqual(self.app.selected, 0)
        self.assertEqual(self.app.trace.frames, [])
        self.assertEqual(data.scan_dataset_v2(self.directory)[12].count, 1)

    def test_history_navigation_cannot_save_a_different_pending_preview(self):
        saved = data.save_attempt(self.directory, 8, attempt(), save_sample=True)
        preview = data.save_attempt(self.directory, 8, attempt(40, .1))
        session = capture_v2.CaptureSession("ignored", self.directory, 8, 5, "manual", self.app._emit)
        self.app._select(8)
        self.app.busy, self.app.session, self.app.manual_state = "采集", session, "preview"
        self.app.preview = preview
        self.app._display_attempt(preview)
        self.app._manual_buttons()
        self.assertTrue(self.app.save_button.instate(("!disabled",)))
        self.app._history(8)
        self.app.previous_button.invoke()
        self.assertEqual(self.app.trace.frames, saved["frames"])
        self.assertTrue(self.app.save_button.instate(("disabled",)))
        self.app.live_button.invoke()
        self.assertEqual(self.app.trace.frames, preview["frames"])
        self.assertTrue(self.app.save_button.instate(("!disabled",)))

    def test_critical_upload_prevents_cancel_and_close(self):
        self.app.busy = "上传"
        self.app._emit("critical", active=True)
        self.app.refresh()
        self.assertTrue(self.app.stop_button.instate(("disabled",)))
        self.app._stop()
        self.app._close()
        self.assertFalse(self.app.cancel.is_set())
        self.assertTrue(self.root.winfo_exists())
        self.app._emit("critical", active=False)
        self.app._emit("done", name="上传", result={"uploaded": True, "reconnected": False})
        self.pump_until(lambda: self.app.busy is None)
        self.assertEqual(self.app.phase.get(), "固件上传成功 · 正常启动待确认")
        self.assertIsNone(self.app.capabilities)

    def test_invalid_settings_disable_actions_and_recover(self):
        self.capabilities()
        self.app.target.set("bad")
        self.app.refresh()
        self.assertTrue(all(button.instate(("disabled",)) for button in self.app.capture_buttons))
        self.assertTrue(self.app.train_button.instate(("disabled",)))
        self.assertTrue(self.app.upload_button.instate(("disabled",)))
        self.app.target.set("5")
        self.app.refresh()
        self.assertTrue(self.app.capture_buttons[8].instate(("!disabled",)))

    def test_upload_rechecks_selected_v2_round_after_hotspot_wait(self):
        for gesture in range(13):
            for sample_index in range(3):
                data.save_attempt(self.directory, gesture, attempt(sample_index*40), save_sample=True)
        metadata = data.validate_dataset(self.directory, require_complete=True)
        run = self.directory / ".gesture-trainer/runs/selected"
        run.mkdir(parents=True)
        model = run / "gesture_model.tflite"
        model.write_bytes(b"\x20\0\0\0TFL3gui-selection-fixture")
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        manifest = {
            "schema_version": 1, "status": "complete", "classes": 13,
            "data_dir": str(self.directory), "model_file": model.name,
            "model_sha256": digest(model), "mean": [0, 0], "std": [1, 1],
            "counts": metadata["counts"], "dataset_sha256": metadata["dataset_sha256"],
            "dataset_version": 2, "capture_protocol": 2, "preprocess_id": PROFILE_ID,
            "preprocess_hash": PROFILE_HASH, "preprocess_profile": PROFILE,
            "raw_snapshot": metadata["raw_snapshot"],
            "input": {"shape": [1, 100, 2], "dtype": "int8", "scale": .5, "zero_point": 0},
            "output": {"shape": [1, 13], "dtype": "int8", "scale": .01, "zero_point": -128},
            "metrics": {"int8_accuracy": .75},
        }
        result = run / "training-result.json"
        result.write_text(json.dumps(manifest))
        state_path = self.directory / ".gesture-trainer/state.json"
        state = {"status": "complete", "result": str(result.relative_to(self.directory))}
        workflow.atomic_json(state_path, state)
        reached_upload, completed_upload, preflight_errors = [], [], []

        def prepare(_source, selected_result, output, _cancel, _emit):
            self.assertEqual(selected_result, result)
            output.mkdir(parents=True)
            firmware = output / "firmware.bin"
            firmware.write_bytes(b"compiled-v2-firmware-fixture")
            (output / "firmware.json").write_text(json.dumps({
                "model_sha256": manifest["model_sha256"], "firmware_sha256": digest(firmware)}))
            return firmware

        def upload(_host, firmware, _cancel, _emit, *, preflight, expected_firmware_sha256):
            reached_upload.append(expected_firmware_sha256)
            self.assertEqual(expected_firmware_sha256, digest(firmware))
            workflow.atomic_json(state_path, {**state, "status": "training"})
            try:
                preflight()
            except ValueError as error:
                preflight_errors.append(error)
                raise
            completed_upload.append(True)
            return {"uploaded": True, "reconnected": True}

        self.app.target.set("3")
        self.app.refresh()
        self.assertTrue(self.app.upload_button.instate(("!disabled",)))
        with patch.object(main, "prepare_firmware", side_effect=prepare), patch.object(main, "upload_firmware", side_effect=upload):
            self.app._upload()
            self.pump_until(lambda: self.app.busy is None)
        self.assertEqual(len(reached_upload), 1)
        self.assertEqual(len(preflight_errors), 1)
        self.assertEqual(completed_upload, [])
        self.assertEqual(self.app.phase.get(), "操作未完成")
        self.assertTrue(self.app.upload_button.instate(("disabled",)))
        self.assertIsNone(workflow.current_model(self.directory, require_v2=True)[0])


if __name__ == "__main__":
    unittest.main()
