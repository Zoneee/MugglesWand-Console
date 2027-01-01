from base64 import b64decode
from copy import deepcopy
from io import BytesIO
import sys
import tkinter as tk
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from console.bindings.effects import LIGHTS, FUNCTIONS
from tests.fixtures.center import CenterFixture


class ShortBindingLayoutTests(CenterFixture):
    def setUp(self):
        original_tk = tk.Tk

        def scaled_root():
            root = original_tk()
            self.original_scaling = root.tk.call("tk", "scaling")
            root.tk.call("tk", "scaling", 2.0)
            return root

        with patch("tests.fixtures.center.tk.Tk", side_effect=scaled_root):
            super().setUp()
        self.addCleanup(self.root.tk.call, "tk", "scaling", self.original_scaling)

    def test_trial_toolbar_moves_above_the_editor_and_returns_on_a_tall_desktop(self):
        app = self.app
        app.device_mode_button.invoke()
        app.find_button.invoke()
        self.pump(lambda: app.linked and app.draft and not app.want_bindings and not app._device_job_active)
        app.go("手势与效果")
        self.pump()
        toolbar = app.play_saved.master
        panes = app.binding_tree.master.master
        minimum = self.root.minsize()

        for screen_height, desktop_limit in ((1080, 1040), (768, 732), (1080, 1040)):
            with self.subTest(screen_height=screen_height):
                with patch.object(self.root, "winfo_screenheight", return_value=screen_height), patch.object(
                    self.root, "maxsize", return_value=(1366, desktop_limit)
                ):
                    self.root.event_generate("<Configure>")
                    self.pump()
                self.assertEqual(self.root.minsize(), minimum)
                self.assertEqual(toolbar.winfo_y() < panes.winfo_y(), screen_height == 768)
                self.assertIs(app.play_saved.tk_focusNext(), app.preview_device)
                for button in (app.play_saved, app.preview_device):
                    self.assertTrue(button.winfo_viewable())
                    self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                    self.assertTrue(button.instate(["!disabled"]))


class BindingConfirmationTests(CenterFixture):
    def setUp(self):
        super().setUp()
        app = self.app
        app.device_mode_button.invoke()
        app.find_button.invoke()
        self.pump(lambda: app.linked and app.draft and bool(app.runtime.info)
                  and not (app._device_job_active or app.want_bindings or app._check_state_pending))
        app.nav_buttons["手势与效果"].invoke()
        app.binding_light.set(LIGHTS["lumos"])
        app.binding_controls[1].event_generate("<<ComboboxSelected>>")
        for field, value in (("colors", "#FFF4D6"), ("brightness", "25"), ("duration_ms", "2400"),
                             ("start_led", "38"), ("end_led", "40")):
            app.effect_values[field].set(value)
        self.pump(lambda: app.persist_timer is None and app.draft.path.is_file())
        self.draft_bytes = app.draft.path.read_bytes()
        self.saved = deepcopy(app._saved_rows[0])
        self.access = app.device_access
        self.root.geometry("1280x920+10+10")
        self.root.focus_force()
        self.pump()

    def dialogs(self):
        return [w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)]

    def open_confirmation(self, button):
        # The old implementation enters a nested wait. Close it on timeout
        # so a regression fails even if the command never returns by itself.
        def rescue():
            for window in self.dialogs():
                window.destroy()
        self.pump(lambda: not self.app.confirming and self.app._can_perform()
                  and (button.cget("state") != "disabled" if isinstance(button, tk.Button)
                       else button.instate(["!disabled"])))
        button.focus_force()
        self.pump(lambda: self.root.focus_get() is button)
        watchdog = self.root.after(1200, rescue)
        try:
            button.invoke()
            self.assertEqual(len(self.dialogs()), 1, self.app.effects_status.get()
                             + " | " + self.app.task_text.get() + " | expected nonblocking confirmation")
            window, = self.dialogs()
            self.pump(lambda: window.winfo_viewable() and self.root.grab_current() is window)
            return window
        finally:
            self.root.after_cancel(watchdog)

    @staticmethod
    def button(window, label):
        return next(w for frame in window.winfo_children() for bar in frame.winfo_children()
                    for w in bar.winfo_children() if w.winfo_class() == "TButton" and w.cget("text") == label)

    def assert_untouched(self, count=0):
        self.assertEqual(self.access.writes["/api/gestures/trigger"], count)
        self.assertEqual(self.app.draft.path.read_bytes(), self.draft_bytes)
        self.assertEqual(self.app._saved_rows[0], self.saved)
        self.assertEqual(self.fake.calls, [])

    def test_before_first_input_cancel_paths_and_f8(self):
        app = self.app
        for cancel in ("否", "Escape", "Return", "close", "destroy"):
            with self.subTest(cancel=cancel):
                window = self.open_confirmation(app.trigger_buttons[0])
                no = self.button(window, "否")
                self.pump(lambda: self.root.focus_get() is no)
                ticks = []
                self.root.after(1, lambda: ticks.append(True))
                self.pump(lambda: ticks and app.binding_theme.timer is not None)
                self.assert_untouched()
                if cancel == "Escape":
                    store = app.feedback_records.store
                    previous_ids = {row["id"] for row in store.records()}
                    size = window.winfo_width(), window.winfo_height()

                    def new_records():
                        return [row for row in store.records() if row["id"] not in previous_ids]

                    no.event_generate("<KeyPress-F8>")
                    self.pump(new_records)
                    records = new_records()
                    self.assertEqual(len(records), 1)
                    record = records[0]
                    self.assertEqual(record["trigger"], "F8")
                    self.assertEqual(record["window"], "请确认弹窗")
                    self.assertEqual(record["focus"]["id"], str(no))
                    if self.root.tk.call("tk", "windowingsystem") in ("x11", "win32"):
                        self.assertEqual(record["screenshot"], "saved")
                        with Image.open(BytesIO(b64decode(record["png"], validate=True))) as image:
                            self.assertEqual((image.format, image.size), ("PNG", size))
                            image.verify()
                if cancel == "否":
                    no.invoke()
                elif cancel in ("Escape", "Return"):
                    no.event_generate(f"<KeyPress-{cancel}>")
                elif cancel == "close":
                    self.root.tk.call(window.protocol("WM_DELETE_WINDOW"))
                else:
                    window.destroy()
                self.pump(lambda: not self.dialogs() and self.root.grab_current() is None)
                self.assertFalse(app.confirming)
                self.assert_untouched()

    def test_reentrant_entries_and_repeat_confirmation_execute_saved_once(self):
        app = self.app
        window = self.open_confirmation(app.trigger_buttons[0])
        self.root.event_generate("<FocusOut>")
        self.button(window, "否").focus_force()
        app.play_saved.invoke()
        app.preview_device.invoke()
        app._perform("trigger", 0)
        self.assertEqual(self.dialogs(), [window])
        self.assert_untouched()
        yes = self.button(window, "是")
        yes.invoke()
        self.assertFalse(window.winfo_exists())
        self.pump(lambda: not app._device_job_active)
        self.assert_untouched(1)
        self.assertEqual(self.access.devices[self.access.host].last_gesture["code"], "no_action")
        self.assertIn("模拟", app.task_text.get())
        app.preview_device.invoke()
        self.pump(lambda: not app._device_job_active)
        wand = self.access.devices[self.access.host]
        self.assertEqual((wand.last_gesture["light"], wand.last_gesture["source"]), ("lumos", "preview"))
        self.assert_untouched(1)

    def test_changed_target_or_version_never_posts(self):
        app = self.app
        wand = self.access.devices[self.access.host]
        for change in ("version", "boot", "selection"):
            with self.subTest(change=change):
                window = self.open_confirmation(app.play_saved)
                if change == "version":
                    wand.bindings_revision += 1
                elif change == "boot":
                    wand.boot += 1
                else:
                    app.connection_epoch.change_host()
                self.button(window, "是").invoke()
                self.pump(lambda: not app._device_job_active)
                self.assert_untouched()
                # Keep subsequent subtests on the original fixture revision.
                wand.bindings_revision = app._bindings["revision"]
                wand.boot = app.boot()

    def test_draft_external_action_prompts_on_its_own_path(self):
        app = self.app
        app.binding_function.set(FUNCTIONS["ha"])
        app.binding_parameter.set("offline_fixture")
        window = self.open_confirmation(app.preview_device)
        self.assertIn("草稿", window.title())
        self.button(window, "否").invoke()
        self.assertEqual(self.access.writes["/api/gestures/preview"], 0)

    def test_one_trace_and_failed_observer_do_not_change_dispatch(self):
        app = self.app
        trace = Mock()
        app.hang = SimpleNamespace(begin_trial=Mock(return_value=trace))
        diagnostic = ModuleType("console.diagnostics.hang_dialog")
        diagnostic.observe_confirmation = Mock(side_effect=RuntimeError("fixture"))
        with patch.dict(sys.modules, {diagnostic.__name__: diagnostic}):
            window = self.open_confirmation(app.play_saved)
            diagnostic.observe_confirmation.assert_called_once_with(self.root, window, trace=trace)
            app._perform("trigger", 0, origin="row")
            self.button(window, "是").invoke()
        self.pump(lambda: not app._device_job_active)
        app.hang.begin_trial.assert_called_once_with("trigger", 0, origin="bottom", draft_changed=True)
        self.assertEqual([entry.args for entry in trace.mark.call_args_list], [
            ("confirm.accept",), ("trial.finished",),
        ])
        self.assert_untouched(1)

    def test_failed_creation_or_grab_releases_confirmation_for_next_attempt(self):
        app = self.app
        with patch("console.ui.dialogs.feedback_modal.tk.Toplevel", side_effect=tk.TclError("fixture")):
            app.trigger_buttons[0].invoke()
            self.assertFalse(app.confirming)
        with patch.object(tk.Toplevel, "grab_set", side_effect=tk.TclError("fixture")):
            app.trigger_buttons[0].invoke()
            self.assertTrue(app.confirming)
            self.pump(lambda: not app.confirming and not self.dialogs())
        self.assertIsNone(self.root.grab_current())
        window = self.open_confirmation(app.play_saved)
        self.button(window, "否").invoke()
        self.assert_untouched()
