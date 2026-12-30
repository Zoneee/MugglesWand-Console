"""Hidden real Tk with the actual collector/store and a localhost protocol peer."""
from pathlib import Path
import tempfile
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch


from console.device.session import DeviceSession, Features
from console.ui.pages.control_center import GestureApp
from console.capture.session import CaptureSession
from tests.fixtures.training import attempt
from console.training import training_recipe
from tests.fixtures.training import defaults
from console.storage import gesture_dataset as data
from console.capture.raw_preprocessing import PROFILE_HASH, PROFILE_ID
from console.capture.smooth_preprocessing import Filter
from console.capture.smooth_preprocessing import PROFILE_ID as V3_ID, PROFILE_HASH as V3_HASH
from tests.fixtures.capture import LocalV2Wand, frame


class TrainingPageTests(unittest.TestCase):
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
        self.app = GestureApp(self.root, directory=self.directory, storage=self.directory.parent / "profile")
        self.addCleanup(self.destroy)
        self.app.go("手势训练")
        self.pump(lambda: not self.app.round_checking)
        self.app.sound_enabled.set(False)
        self.app.host.set("127.0.0.1")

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
        self.app.checked_session = DeviceSession(host=self.app.host.get(), features=Features(web=True, capture=True))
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
            with patch("console.ui.pages.training.get_capabilities", return_value=caps):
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
        self.pump(lambda: self.app.recollect_buttons[8].instate(("!disabled",)))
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
        self.pump(lambda: self.app.row_counts[0].cget("text") == "待重采")
        self.app._restore()
        # The restore triggers another background round read. Let it release
        # round.lock before TemporaryDirectory removes the Windows profile.
        self.pump(lambda: self.app.busy is None and not self.app.round_checking)
        self.assertEqual(data.scan_dataset_v3(self.directory)[0].count, 1)
        self.assertEqual(other, (self.directory/"1.csv").read_bytes())

    def test_cancel_keeps_committed_sample_and_interrupted_trace(self):
        data.save_attempt(self.directory, 8, attempt(), save_sample=True)
        before = (self.directory / "8.csv").read_bytes()
        with LocalV2Wand() as wand:
            caps = self.caps(wand.port)
            with patch("console.ui.pages.training.get_capabilities", return_value=caps):
                self.app._capture(8)
                self.pump(lambda: self.app.manual_state == "ready")
                self.app.begin_button.invoke()
                self.pump(lambda: self.app.manual_state == "recording")
                wand.send_frames([frame(i, .4) for i in range(20)])
                self.pump(lambda: len(self.app.session.recording) == 20)
                self.app.stop_button.invoke()
                self.pump(lambda: self.app.busy is None)
        self.assertEqual((self.directory / "8.csv").read_bytes(), before)
        history = data.load_attempts(self.directory, 8)
        self.assertEqual([row["status"] for row in history], ["saved", "interrupted"])
        self.app.trace_buttons[8].invoke()
        self.assertEqual(self.app.trace.frames, history[-1]["frames"])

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


    def test_space_inside_inputs_does_not_start_or_end_a_recording(self):
        session = CaptureSession("ignored", self.directory, 0, 5, "manual", self.app._emit)
        self.app.busy, self.app.session, self.app.manual_state = "采集", session, "ready"
        checkbox = tk.Checkbutton(self.root)
        for widget in (self.app.global_host, self.app.dir_entry, self.app.spin, self.app.mode_combo,
                       self.app.log_text, self.app.begin_button, self.app.global_check, checkbox):
            self.assertIsNone(self.app._space(SimpleNamespace(widget=widget)))
        self.assertTrue(session.commands.empty())
        self.assertEqual(self.app._space(SimpleNamespace(widget=self.root)), "break")
        self.assertEqual(session.commands.get_nowait()[0], "begin")
        self.app.manual_state = "recording"
        self.assertEqual(self.app._space(SimpleNamespace(widget=self.root)), "break")
        self.assertEqual(session.commands.get_nowait()[0], "end")

    def test_all_thirteen_trace_buttons_select_latest_saved_or_unsaved_history(self):
        saved = data.save_attempt(self.directory, 12, attempt(), save_sample=True)
        preview = data.save_attempt(self.directory, 12, attempt(40, count=40))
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
        self.assertEqual(data.scan_dataset_v3(self.directory)[12].count, 1)

    def test_history_navigation_cannot_save_a_different_pending_preview(self):
        saved = data.save_attempt(self.directory, 8, attempt(), save_sample=True)
        preview = data.save_attempt(self.directory, 8, attempt(40, count=40))
        session = CaptureSession("ignored", self.directory, 8, 5, "manual", self.app._emit)
        self.app._select(8)
        self.app.busy, self.app.session, self.app.manual_state = "采集", session, "preview"
        self.app.preview = preview
        self.app._display_attempt(preview)
        self.app.view_mode = "preview"
        self.app._manual_buttons()
        self.assertTrue(self.app.save_button.instate(("!disabled",)))
        self.app._history(8)
        self.app.previous_button.invoke()
        self.assertEqual(self.app.trace.frames, saved["frames"])
        self.assertTrue(self.app.save_button.instate(("disabled",)))
        self.app.live_button.invoke()
        self.assertEqual(self.app.trace.frames, preview["frames"])
        self.assertTrue(self.app.save_button.instate(("!disabled",)))



if __name__ == "__main__":
    unittest.main()
