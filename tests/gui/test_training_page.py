"""Hidden real Tk with the actual collector/store and a localhost protocol peer."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import json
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
from tests.fixtures.training import attempt, personal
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

    @contextmanager
    def capture_capability_response(self, port):
        caps = self.caps(port)
        # Both the page import and the device adapter use the probe's HTTP read.
        with patch("console.device.probe._get", return_value=(200, json.dumps(caps))) as read:
            yield
            read.assert_called_once_with("127.0.0.1", "/api/capabilities", 80)

    def test_default_dataset_does_not_create_fake_personal_rows(self):
        self.assertEqual(len(self.app.recollect_buttons), 13)
        self.assertTrue(self.app.train_button.instate(("!disabled",)))
        self.assertIn("默认补齐", self.app.row_counts[0].cget("text"))
        self.assertFalse(self.directory.exists())
        self.app.seconds.set("5.5")
        self.app.refresh()
        self.assertTrue(self.app.train_button.instate(("disabled",)))

    def test_single_slot_reports_saved_count_and_actual_training_requirement(self):
        app = self.app
        app.train_tabs[1].invoke()
        app.target.set("6")
        for index in range(5):
            personal(self.directory, label=4, number=index)
        app.refresh_button.invoke()
        self.pump(lambda: "手势 4 已采纳 5/6 条" in app.readiness.get())
        self.assertIn("补足并采纳样本", app.readiness.get())
        self.assertIn("个人采集 1 类 / 5 条", app.total.get())
        self.assertTrue(app.train_button.instate(("disabled",)))
        with patch.object(app, "start_background") as background:
            app.train_button.invoke()
            background.assert_not_called()
            personal(self.directory, label=4, number=5)
            app.refresh_button.invoke()
            self.pump(lambda: app.train_button.instate(("!disabled",)))
            self.assertIn("13 类已覆盖", app.readiness.get())
            with patch("console.ui.pages.training_tasks.train_dataset_v3") as train:
                app.train_button.invoke()
                job, run = background.call_args.args
                self.assertEqual(job, "训练")
                run(None, None)
                train.assert_called_once_with(self.directory.resolve(), 6, None, None, max_seconds=3, frozen=True)

    def test_real_capture_has_filtered_preview_and_commits_only_on_save(self):
        self.app.target.set("1")
        with LocalV2Wand() as wand:
            caps = self.caps(wand.port)
            with patch("console.device.probe.get_capabilities", return_value=caps):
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
        self.pump(lambda: self.app.busy is None and not self.app.round_checking
                  and self.app.statuses[0].count == 1)
        self.assertEqual(data.scan_dataset_v3(self.directory)[0].count, 1)
        self.assertEqual(other, (self.directory/"1.csv").read_bytes())

    def test_cancel_keeps_committed_sample_and_interrupted_trace(self):
        data.save_attempt(self.directory, 8, attempt(), save_sample=True)
        before = (self.directory / "8.csv").read_bytes()
        with LocalV2Wand() as wand:
            caps = self.caps(wand.port)
            with patch("console.device.probe.get_capabilities", return_value=caps):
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


    def show_capture_window(self):
        self.root.deiconify()
        self.root.update()
        self.app.trace.wave.focus_force()
        self.root.update()
        self.key_time = 100

    def key_event(self, key, action, stamp=None):
        self.key_time += 2
        focus = self.root.focus_get()
        self.assertIsNotNone(focus)
        focus.event_generate(f"<Key{action}-{key}>", time=self.key_time if stamp is None else stamp)

    def press(self, key):
        self.key_event(key, "Press")
        self.key_event(key, "Release")

    def assert_f8_only_records_feedback(self):
        app = self.app
        session = app.session
        phase = app.manual_state if app.busy == "采集" else "空闲"

        def capture_snapshot():
            return deepcopy((
                app.busy, app.manual_state, app.selected, app.preview, app.displayed_attempt_id,
                app.capture_command_pending, app.critical, app.cancel.is_set(),
                session.state if session else None,
                session.recording if session else None,
                session.preview if session else None,
                data.load_attempts(self.directory, app.selected),
                {path.name: path.read_bytes() for path in self.directory.glob("*.csv")},
            ))

        before = capture_snapshot()
        feedback = getattr(app, "feedback_records", None)
        with ExitStack() as stack:
            if session:
                command = stack.enter_context(patch.object(session, "command", wraps=session.command))
            if feedback is not None:
                records = {row["id"]: row for row in feedback.store.records()}
            else:
                # Main has no feedback consumer. Prove the event reaches another binding.
                events = []
                binding = self.root.bind("<F8>", lambda _: events.append("F8"), add="+")
                stack.callback(self.root.unbind, "<F8>", binding)

            self.press("F8")
            self.root.update()
            self.assertEqual(self.errors, [])
            if session:
                command.assert_not_called()
            self.assertIs(app.session, session)
            self.assertEqual(capture_snapshot(), before)

            if feedback is not None:
                current = {row["id"]: row for row in feedback.store.records()}
                self.assertEqual({key: current[key] for key in records}, records)
                created = [row for key, row in current.items() if key not in records]
                self.assertEqual(len(created), 1)
                self.assertEqual(created[0]["trigger"], "F8")
                self.assertEqual(created[0]["context"]["page"], "手势训练")
                self.assertEqual(created[0]["context"]["capture_phase"], phase)
                self.assertEqual(created[0]["context"]["gesture_slot"], app.selected)
            else:
                self.assertEqual(events, ["F8"])

    def test_capture_keys_respect_input_dialog_focus_and_page(self):
        self.show_capture_window()
        session = CaptureSession("ignored", self.directory, 0, 5, "manual", self.app._emit)
        self.app.busy, self.app.session, self.app.manual_state = "采集", session, "ready"
        self.app.refresh()
        self.app.log_frame.grid(row=4, column=0)
        self.root.update()
        for widget in (self.app.global_host, self.app.dir_entry, self.app.spin, self.app.mode_combo,
                       self.app.trace_choice, self.app.log_text):
            widget.focus_force()
            self.root.update()
            for key in ("space", "a", "d", "r", "q", "e", "Escape"):
                self.press(key)
        self.app.dir_entry.focus_force()
        self.root.update()
        self.app.dir_entry.configure(state="normal")
        self.app.dir_entry.delete(0, "end")
        self.app.dir_entry.insert(0, "正在输入")
        self.press("q")
        self.press("space")
        self.assertEqual(self.app.dir_entry.get(), "正在输入q ")

        dialog = tk.Toplevel(self.root)
        self.root.update()
        # A grab still blocks capture if focus has temporarily returned to the canvas.
        dialog.grab_set()
        self.app.trace.wave.focus_force()
        self.root.update()
        self.press("space")
        dialog.grab_release()
        dialog.focus_force()
        self.root.update()
        self.app.trace.wave.event_generate("<KeyPress-space>")
        self.press("space")
        dialog.destroy()

        self.app.trace.wave.focus_force()
        self.root.update()
        with patch("console.ui.pages.training.choose_directory", side_effect=lambda *_: self.press("space")):
            self.app._browse()
        self.app.go("魔杖总览")
        self.root.update()
        self.root.focus_force()
        self.root.update()
        self.press("space")
        self.assertTrue(session.commands.empty())

        self.app.go("手势训练")
        self.root.update()
        self.app.trace.wave.focus_force()
        self.root.update()
        self.assert_f8_only_records_feedback()
        self.assertTrue(session.commands.empty())
        self.press("space")
        self.assertEqual(session.commands.get_nowait()[0], "begin")

    def test_capture_keys_are_inactive_in_training_and_trial_subpages(self):
        self.show_capture_window()
        self.caps()
        for section in ("模型训练", "识别试练"):
            self.app._train_tab(section)
            self.root.update()
            self.press("e")
            self.press("space")
            self.assertIsNone(self.app.busy)
            self.assertEqual(self.app.selected, 0)
        self.app._train_tab("手势采集")
        self.root.update()
        self.app.trace.wave.focus_force()
        self.root.update()
        self.press("q")
        self.assertEqual(self.app.selected, 12)

    def test_windows_virtual_keys_ignore_ime_input_and_allow_lock_keys(self):
        self.show_capture_window()
        app = self.app
        session = CaptureSession("ignored", self.directory, 0, 5, "manual", app._emit)
        app.busy, app.session, app.manual_state = "采集", session, "ready"
        app.refresh()
        keys = app.capture_keys
        event = SimpleNamespace(widget=app.trace.wave, keysym="space", keycode=0xE5, state=0, time=10)
        with patch.object(keys, "windows", True), patch.object(keys, "modifiers", keys.WINDOWS_MODIFIERS):
            keys._press(event)  # VK_PROCESSKEY
            event.keycode = 0xE7
            keys._press(event)  # VK_PACKET
            event.keycode, event.state = 0x20, 0x20000  # Alt+Space
            keys._press(event)
            self.assertTrue(session.commands.empty())
            keys._release(event)
            event.state, event.time = 0x2A, 20  # Caps Lock, Num Lock and Scroll Lock
            keys._press(event)
            self.assertEqual(session.commands.get_nowait()[0], "begin")

    def test_twenty_keyboard_recordings_preserve_counts_and_exact_frames(self):
        self.show_capture_window()
        self.app.target.set("30")
        action_sets = [
            ("a", "a", "d", "r", "a", "Escape", "a", "d", "a", "a"),
            ("a", "d", "a", "r", "a", "Escape", "a", "d", "a", "a"),
        ]
        for number, actions in enumerate(action_sets):
            with self.subTest(gesture=number), LocalV2Wand() as wand:
                expected = []
                with self.capture_capability_response(wand.port):
                    self.pump(lambda: self.app.begin_button.instate(("!disabled",)))
                    self.assert_f8_only_records_feedback()
                    self.press("space")
                    self.pump(lambda: self.app.manual_state == "recording")
                    for index, decision in enumerate(actions):
                        self.assertEqual(self.app.selected, number)
                        raw = [frame(seq, .2 + index * .03) for seq in range(index*30, (index+1)*30)]
                        wand.send_frames(raw)
                        self.pump(lambda: len(self.app.session.recording) == 30)
                        if index == 0:
                            self.assert_f8_only_records_feedback()
                        if decision != "Escape":
                            self.press("space")
                            self.pump(lambda: self.app.manual_state == "preview")
                            pending_id = self.app.preview["id"]
                            self.press("e")
                            self.press("Escape")
                            self.assertEqual(self.app.preview["id"], pending_id)
                            if index == 0:
                                self.assert_f8_only_records_feedback()
                        self.press(decision)
                        state = "recording" if decision == "r" else "ready"
                        self.pump(lambda: self.app.manual_state == state)
                        if decision == "a":
                            expected.append(raw)
                            if index == 0:
                                self.assert_f8_only_records_feedback()
                        if index < len(actions)-1 and decision != "r":
                            self.press("space")
                            self.pump(lambda: self.app.manual_state == "recording")
                    if number == 0:
                        self.press("e")  # Ready with an open stream.
                        self.pump(lambda: self.app.busy is None and self.app.selected == 1)
                    else:
                        self.press("q")
                        self.pump(lambda: self.app.busy is None and self.app.selected == 0)
                    records = data.load_attempts(self.directory, number)
                    self.assertEqual([item["frames"] for item in records if item["status"] == "saved"], expected)
                    self.assertEqual(sum(item["status"] == "preview" for item in records), 3)
                    self.assertEqual(len(records), 9)  # Esc never promotes or retains a preview.
        self.assertEqual([status.count for status in data.scan_dataset_v3(self.directory).values()], [6, 6] + [0]*11)

    def test_held_keys_save_lock_and_retry_after_write_failure(self):
        self.show_capture_window()
        with LocalV2Wand() as wand:
            with self.capture_capability_response(wand.port):
                self.key_event("space", "Press")
                self.pump(lambda: self.app.manual_state == "recording")
                self.key_event("space", "Press")  # Windows-style repeat
                stamp = self.key_time + 2
                self.key_event("space", "Release", stamp)
                self.key_event("space", "Press", stamp)  # X11 repeat pair
                wand.send_frames([frame(seq, .3) for seq in range(30)])
                self.pump(lambda: len(self.app.session.recording) == 30)
                self.assertEqual(self.app.manual_state, "recording")
                self.key_event("space", "Release")
                self.press("space")
                self.pump(lambda: self.app.manual_state == "preview")
                pending = self.app.preview
                with patch("console.capture.session.save_attempt", side_effect=OSError("test write failure")) as save:
                    self.key_event("a", "Press")
                    self.assertTrue(self.app.critical)
                    for key in ("a", "d", "r", "q", "e", "Escape", "space"):
                        self.key_event(key, "Press")
                        if key != "a":
                            self.key_event(key, "Release")
                    self.app.save_button.invoke()
                    self.app.stop_button.invoke()
                    self.assertFalse(self.app.cancel.is_set())
                    self.pump(lambda: not self.app.critical)
                    self.assertEqual(save.call_count, 1)
                    self.key_event("a", "Press")
                    self.pump(lambda: self.app.events.empty())
                    self.assertEqual(save.call_count, 1)
                self.assertEqual(self.app.manual_state, "preview")
                self.assertEqual(self.app.preview, pending)
                self.assertEqual(self.app.displayed_attempt_id, pending["id"])
                self.assertEqual(data.scan_dataset_v3(self.directory)[0].count, 0)
                self.key_event("a", "Release")
                self.press("a")
                self.press("a")
                self.pump(lambda: self.app.manual_state == "ready")
                self.assertEqual(data.scan_dataset_v3(self.directory)[0].count, 1)
                self.app.stop_button.invoke()
                self.pump(lambda: self.app.busy is None)

    def test_interrupted_write_retains_preview_and_recovery_preserves_prior_sample(self):
        data.save_attempt(self.directory, 0, attempt(), save_sample=True)
        # Match the store's resolved path even when the runner's temp
        # directory uses a Windows short-name alias.
        csv_path = (self.directory / "0.csv").resolve()
        original = csv_path.read_bytes()
        self.show_capture_window()
        with LocalV2Wand() as wand:
            with self.capture_capability_response(wand.port):
                self.pump(lambda: self.app.begin_button.instate(("!disabled",)))
                self.press("space")
                self.pump(lambda: self.app.manual_state == "recording")
                wand.send_frames([frame(seq, .5) for seq in range(30)])
                self.pump(lambda: len(self.app.session.recording) == 30)
                self.press("space")
                self.pump(lambda: self.app.manual_state == "preview")
                pending = self.app.preview
                atomic = data._atomic

                def fail_during_commit(path, content):
                    if path == csv_path:
                        raise OSError("test write interrupted after journaling")
                    atomic(path, content)

                with patch.object(data, "_atomic", side_effect=fail_during_commit):
                    self.press("a")
                    self.pump(lambda: not self.app.critical)
                self.assertEqual(self.app.manual_state, "preview")
                self.assertEqual(self.app.preview, pending)
                self.assertIn("test write interrupted after journaling", self.app.feedback.get())
                self.assertTrue((self.directory / data.PENDING_REL).exists())
                self.app.stop_button.invoke()
                self.pump(lambda: self.app.busy is None)
        self.app.recover_button.invoke()
        self.pump(lambda: not (self.directory / data.PENDING_REL).exists() and self.app.busy is None)
        self.assertEqual(csv_path.read_bytes(), original)
        history = data.load_attempts(self.directory, 0)
        self.assertEqual([record["status"] for record in history], ["saved", "preview"])
        self.assertEqual(history[-1]["id"], pending["id"])
        self.assertEqual(history[-1]["frames"], pending["frames"])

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
        self.show_capture_window()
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
        self.press("a")
        self.assertTrue(session.commands.empty())
        self.app.next_button.invoke()
        self.assertEqual(self.app.trace.frames, preview["frames"])
        self.press("a")  # Even the pending clip is read-only when opened via history.
        self.assertTrue(session.commands.empty())
        self.app.live_button.invoke()
        self.assertEqual(self.app.trace.frames, preview["frames"])
        self.assertTrue(self.app.save_button.instate(("!disabled",)))
        self.press("a")
        self.assertEqual(session.commands.get_nowait()[0], "save")



if __name__ == "__main__":
    unittest.main()
