"""Run the Alpha confirmation and automatic evidence with native Tk widgets."""
from contextlib import ExitStack
import os
from pathlib import Path
from threading import Event, Thread
import tkinter as tk
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from console.bindings.effects import LIGHTS, default_params
from console.diagnostics.runtime_log import PATHS
from console.simulation.device import SimulationClient
from console.ui.components.feedback_capture import _grab_client
from tests.fixtures.center import CenterFixture
from tests.gui.test_simulated_wand import button

HOLD = 3.8
TRIGGER = PATHS["trigger"]


class HangDiagnosticsGUI(CenterFixture):
    def setUp(self):
        guards = self.enterContext(ExitStack())
        self.external = [
            guards.enter_context(patch(target, side_effect=AssertionError(target)))
            for target in ("socket.socket", "socket.getaddrinfo", "http.client.HTTPConnection", "webbrowser.open")
        ]
        super().setUp()
        app = self.app
        self.root.geometry("1150x850+10+10")
        app.device_mode_button.invoke()
        app.global_check.invoke()
        self.pump(lambda: app.linked and app.draft is not None and app._can_perform())
        app.nav_buttons["手势与效果"].invoke()
        self.pump(lambda: app.trigger_buttons[0].winfo_ismapped())
        app.binding_light.set(LIGHTS["lumos"])
        app._show_effect_params(default_params("lumos"))
        self.pump(lambda: app.draft.row(0)["light"]["type"] == "lumos")
        self.report_directory = self.tmp / "cfg" / "hang-reports"

    def tearDown(self):
        for operation in self.external:
            operation.assert_not_called()
        self.assertFalse(self.fake.calls)

    def modal(self, control, action, *, accept=False):
        seen = []

        def poll():
            window = self.root.grab_current()
            if window is None or window is self.root or not window.winfo_viewable():
                self.root.after(20, poll)
                return
            seen.append(window)
            action(window, lambda: choose(window))

        def choose(window):
            target = next((found for label in (("是", "确认", "执行杖上绑定") if accept else ("否", "取消"))
                           if (found := button(window, label)) is not None), None)
            if target is None:
                window.destroy()
            self.assertIsNotNone(target)
            target.invoke()

        def safety():
            window = self.root.grab_current()
            if window is not None and window is not self.root:
                window.destroy()

        safety_id = self.root.after(8500, safety)
        self.root.after(20, poll)
        try:
            control.invoke()
            self.pump(lambda: seen and not seen[0].winfo_exists())
        finally:
            self.root.after_cancel(safety_id)

    def picture(self, name, window):
        destination = os.environ.get("HANG_EVIDENCE_SCREENSHOTS")
        if destination:
            self.root.update_idletasks()
            with _grab_client(window, window.winfo_width(), window.winfo_height()) as image:
                image.save(Path(destination) / name)

    def test_no_f8_stall_before_first_input_recovers_and_exports(self):
        report_live = []
        editable = self.app.draft.row(0)

        def stall(window, cancel):
            self.picture("confirmation-before.png", window)
            Event().wait(HOLD)
            # Read the directory while the Tk callback is still suspended
            # from dispatching further callbacks.
            report_live.extend(self.report_directory.glob("*.json"))
            cancel()

        self.modal(self.app.trigger_buttons[0], stall)
        self.assertEqual(len(report_live), 1, "watchdog did not save while the Tk callback held the loop")
        app = self.app
        self.assertEqual(app.device_access.writes[TRIGGER], 0)
        self.assertEqual(app.draft.row(0), editable)
        self.pump(lambda: app.feedback_records._automatic_button.winfo_ismapped())
        app.feedback_records.show()
        dialog = app.feedback_records._dialog
        button(dialog, "查看自动卡顿记录").invoke()
        automatic = app.feedback_records._automatic_dialog
        self.pump(lambda: bool(automatic.rows) and automatic.winfo_viewable())
        self.picture("automatic-report-after.png", automatic)
        record_id, row = next(iter(automatic.rows.items()))
        report = row["logs"]
        events = report["events"]
        click = next(event for event in events if event["node"] == "trial.click")
        self.assertEqual((click["origin"], click["gesture"], click["draft_changed"]), ("row", 0, True))
        self.assertEqual((report["page"], report["device_mode"]), ("手势与效果", "simulation"))
        self.assertTrue(any(event["node"] == "confirm.visible" for event in events))
        self.assertFalse(any(event["node"] in ("confirm.first_input", "device.request", "f8.key") for event in events))
        self.assertEqual(report["threads"][0]["role"], "tk")
        self.assertGreaterEqual(report["heartbeat_age_ms"], report["threshold_ms"])
        self.assertEqual(len(app.hang.store.records()), 1)
        destination = self.tmp / "diagnostic.zip"
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(destination)):
            automatic.export()
        with ZipFile(destination) as archive:
            self.assertIn(f"records/{record_id}/events.json", archive.namelist())
            self.assertNotIn(f"records/{record_id}/window.png", archive.namelist())
        with patch("tkinter.messagebox.askyesno", return_value=True):
            automatic.delete()
        self.assertFalse(app.hang.store.records())

    def test_wait_focus_and_three_entry_points_do_not_false_positive(self):
        from console.app.windows_hang_acceptance import switch_test_window

        app = self.app
        other = tk.Toplevel(self.root)
        other.geometry("120x90+20+20")
        other.withdraw()
        self.addCleanup(lambda: other.destroy() if self.root and other.winfo_exists() else None)

        def wait_and_switch(window, close):
            window.focus_force()
            window.after(120, switch_test_window, window, other)
            window.after(round(HOLD * 1000), close)

        self.modal(app.trigger_buttons[0], wait_and_switch)
        self.modal(app.play_saved, lambda _, close: close())
        app.nav_buttons["魔杖总览"].invoke()
        self.pump(lambda: app.home_play[0].winfo_ismapped())
        self.modal(app.home_play[0], lambda _, close: close())
        rows = list(app.hang.events)
        clicks = [event for event in rows if event["node"] == "trial.click"]
        self.assertEqual([event["origin"] for event in clicks], ["row", "bottom", "overview"])
        self.assertEqual(len({event["operation"] for event in clicks}), 3)
        for click in clicks:
            nodes = [event["node"] for event in rows if event["operation"] == click["operation"]]
            self.assertEqual(nodes.count("confirm.visible"), 1)
            self.assertEqual(nodes.count("confirm.grabbed"), 1)
            self.assertEqual(nodes.count("confirm.cancel"), 1)
            self.assertEqual(nodes.count("confirm.closed"), 1)
        self.assertTrue(any(event["node"] == "confirm.focus_out" for event in rows))
        self.assertTrue(any(event["node"] == "confirm.focus_in" for event in rows))
        self.assertFalse(app.hang.store.records())
        self.assertEqual(app.device_access.writes[TRIGGER], 0)

    def test_slow_device_background_and_f8_before_and_inside_the_confirmation(self):
        app = self.app
        editable = app.draft.row(0)
        device_entered = Event()
        heartbeat_while_waiting = Event()
        original = SimulationClient._request_once

        def delayed(client, method, path, payload=None):
            if path == TRIGGER:
                device_entered.set()
                Event().wait(HOLD)
            return original(client, method, path, payload)

        def confirm_from_modal(window, close):
            window.focus_force()
            window.event_generate("<KeyPress-F8>")
            self.root.after(60, close)

        def notice_while_waiting():
            if device_entered.is_set():
                heartbeat_while_waiting.set()
            else:
                self.root.after(20, notice_while_waiting)

        app.global_host.focus_force()
        self.pump()
        app.global_host.event_generate("<KeyPress-F8>")
        self.root.after(20, notice_while_waiting)
        with patch.object(SimulationClient, "_request_once", delayed):
            self.modal(app.trigger_buttons[0], confirm_from_modal, accept=True)
            self.pump(lambda: app.device_access.writes[TRIGGER] == 1 and not app._device_job_active)
        self.assertTrue(heartbeat_while_waiting.is_set())
        self.assertFalse(app.hang.store.records())
        self.assertEqual(app.draft.row(0), editable)
        rows = list(app.hang.events)
        click = next(event for event in rows if event["node"] == "trial.click")
        before = [event for event in rows if event["operation"] == click["preceding_f8"]]
        self.assertEqual(sum(event["node"] == "f8.key" for event in before), 1)
        operation = [event for event in rows if event["operation"] == click["operation"]]
        for node in ("f8.key", "f8.receipt", "confirm.accept", "device.receipt", "trial.result"):
            self.assertEqual(sum(event["node"] == node for event in operation), 1, operation)
        request = next(event for event in operation if event["node"] == "device.request" and event["phase"] == "start")
        self.assertEqual((request["send_attempt"], request["thread"]), (1, "worker"))
        end = next(event for event in operation if event.get("start_seq") == request["seq"])
        self.assertGreaterEqual(end["duration_ms"], 3500)

    def test_slow_capture_during_f8_has_its_own_unfinished_stage(self):
        def slow_capture(_, width, height):
            Event().wait(HOLD)
            return Image.new("RGB", (width, height), (100, 150, 170))

        with patch("console.ui.components.feedback_capture._grab_client", side_effect=slow_capture):
            self.app.global_host.focus_force()
            self.pump()
            self.app.global_host.event_generate("<KeyPress-F8>")
            self.assert_f8_delay("f8.capture")

    def test_feedback_file_lock_does_not_block_watchdog(self):
        store = self.app.feedback_records.store
        acquired = Event()

        def hold():
            with store._lock():
                acquired.set()
                Event().wait(HOLD + 0.6)

        worker = Thread(target=hold)
        worker.start()
        self.addCleanup(worker.join, 6)
        self.assertTrue(acquired.wait(3))
        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            self.app.global_host.focus_force()
            self.pump()
            self.app.global_host.event_generate("<KeyPress-F8>")
            self.assert_f8_delay("f8.lock")

    def assert_f8_delay(self, stage):
        monitor = self.app.hang
        self.pump(lambda: any(event["node"] == "f8.receipt" for event in monitor.events.copy()))
        completed = next(event for event in monitor.events.copy()
                         if event["node"] == stage and event["phase"] == "returned")
        self.assertGreaterEqual(completed["duration_ms"], 3300)
        if completed["thread"] == "tk":
            self.pump(monitor.store.has_reports)
            report = monitor.store.records()[0]["logs"]
            self.assertIn(stage, [event["node"] for event in report["pending"]])
            self.assertFalse(any(event["node"] == "device.request" for event in report["events"]))
            if stage == "f8.lock":
                self.assertNotIn("f8.write", [event["node"] for event in report["events"]])
        else:
            self.assertFalse(monitor.store.has_reports())
