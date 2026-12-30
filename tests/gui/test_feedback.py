"""Feedback through Tk events, including masking and the offline record list."""
import base64
import json
import sys
import tkinter as tk
from importlib.util import find_spec
from io import BytesIO
from threading import Event
from tkinter import messagebox, ttk
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from console.diagnostics.feedback import SCREENSHOT_MISSING, UNKNOWN, FeedbackStore
from console.ui.components.feedback_capture import MASK
from console.ui.pages.feedback import _overlap, _public_regions
from tests.fixtures.center import CenterFixture


class FeedbackGui(CenterFixture):
    def setUp(self):
        super().setUp()
        self.root.geometry("1150x850+5+5")
        self.root.update()
        self.root.focus_force()
        self.pump()
        self.feedback = self.app.feedback_records
        self.store = self.feedback.store

    def hotkey(self, widget):
        widget.focus_force()
        self.pump()
        widget.event_generate("<KeyPress-F8>")
        self.pump(lambda: not self.feedback._working)
        return self.store.records()[-1]

    def click(self, widget):
        for name in ("<Enter>", "<ButtonPress-1>", "<ButtonRelease-1>"):
            widget.event_generate(name, x=5, y=5)
        self.pump()

    def test_all_pages_and_button_preserve_pre_click_focus(self):
        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            for page in self.feedback.pages:
                self.app.go(page)
                self.pump()
                self.app.global_host.focus_force()
                self.pump()
                self.click(self.feedback.record_button)
                self.pump(lambda: not self.feedback._working)
                self.assertEqual(self.store.records()[-1]["focus"]["id"], str(self.app.global_host))
                self.assertEqual(self.hotkey(self.app.global_host)["focus"]["id"], str(self.app.global_host))
        rows = self.store.records()
        self.assertEqual([row["context"]["page"] for row in rows], [p for p in self.feedback.pages for _ in range(2)])
        self.assertEqual([row["trigger"] for row in rows], ["记个问题", "F8"] * 7)
        from console.ui.pages.feedback import _console_build
        shared = _console_build()
        self.assertEqual(rows[0]["environment"]["console_version"],
                         shared["version"] if shared else self.feedback.legacy_version)
        self.assertEqual(rows[0]["context"]["firmware"], UNKNOWN)
        self.assertIn(SCREENSHOT_MISSING, self.feedback._status.get())

    def test_feedback_status_and_dialog_actions_fit_the_small_window(self):
        self.root.minsize(0, 0)
        self.root.geometry("1150x680+0+0")
        self.pump()
        button = self.feedback.record_button
        notice = self.feedback._status_label
        self.assertFalse(notice.winfo_ismapped())
        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            self.hotkey(self.app.global_host)
        self.assertIn(SCREENSHOT_MISSING, self.feedback._status.get())
        self.assertTrue(notice.winfo_viewable())
        self.assertGreaterEqual(notice.winfo_rooty(), button.winfo_rooty() + button.winfo_height())
        relative_bottom = notice.winfo_rooty() + notice.winfo_height() - self.root.winfo_rooty()
        self.assertLessEqual(relative_bottom, min(680, self.root.winfo_height()))
        self.assertEqual(int(notice.cget("wraplength")), notice.winfo_width())
        overview = self.app.quick_services[1].master.master
        viewport = overview.master
        self.assertGreater(viewport.winfo_height(), 100)
        self.assertLess(viewport.yview()[1], 1.0)
        viewport.yview_moveto(1)
        self.pump()
        self.assertEqual(viewport.yview()[1], 1.0)
        self.assertLess(self.app.recent.winfo_rooty(), button.winfo_rooty())
        self.feedback.show()
        dialog = self.feedback._dialog
        dialog.geometry("850x630")
        self.pump()
        self.assertTrue(dialog.description.winfo_ismapped())
        self.assertTrue(dialog.save_button.winfo_ismapped())
        self.assertIn("导出所选 ZIP", [child.cget("text") for child in dialog.save_button.master.winfo_children()])

    def test_disabled_no_callback_and_capture_state(self):
        self.app.go("手势训练")
        self.pump()
        button = self.app.begin_button
        received = []
        button.configure(command=lambda: received.append("business callback"))
        self.assertTrue(button.instate(["disabled"]))
        self.click(button)
        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            row = self.hotkey(self.app.global_host)
            self.assertEqual(row["target"]["label"], "开始本次")
            self.assertEqual(row["attempted"]["id"], str(button))
            self.assertEqual(row["attempted"]["state"], "disabled")
            self.assertIn("准备完成", row["attempted"]["condition"])
            self.assertEqual(received, [])
            button.state(["!disabled"])
            button.configure(command="")
            self.click(button)
            row = self.hotkey(self.app.global_host)
            self.assertEqual(row["attempted"]["state"], "normal")
            self.assertEqual(received, [])

            session = object()
            preview = {"status": "preview"}
            self.app.busy = "采集"
            self.app.manual_state = "recording"
            self.app.session, self.app.preview = session, preview
            with patch.object(self.app, "_manual") as action:
                try:
                    row = self.hotkey(self.app.global_host)
                    self.assertEqual(row["context"]["operation"], "采集")
                    self.assertEqual(row["context"]["capture_phase"], "recording")
                    self.assertEqual(self.app.manual_state, "recording")
                    self.assertIs(self.app.session, session)
                    self.assertIs(self.app.preview, preview)
                    action.assert_not_called()
                finally:
                    self.app.busy = self.app.session = self.app.preview = None

    def test_f8_during_existing_tk_dialog_and_error_messagebox(self):
        secret = "unencrypted error fixture zK-348-TEST"
        observed = []

        def capture_and_close():
            window = self.root.grab_current()
            # A missing asynchronous receipt must fail the test rather than
            # leave the modal waiting indefinitely.
            timeout = self.root.after(3000, window.destroy)
            self.assertIsNotNone(window)
            if self.root.focus_get() is None or self.root.focus_get().winfo_toplevel() is not window:
                window.focus_force()
            focus = self.root.focus_get()
            (focus or self.root).event_generate("<KeyPress-F8>")
            self.assertIs(self.root.grab_current(), window)
            self.assertIs(self.root.focus_get(), focus)
            def close_after_receipt():
                if not hasattr(window, "feedback_notice"):
                    self.root.after(20, close_after_receipt)
                    return
                self.assertIs(self.root.focus_get(), focus)
                observed.append(window.feedback_notice.cget("text"))
                self.root.after_cancel(timeout)
                window.destroy()
            self.root.after(20, close_after_receipt)

        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            self.root.after(100, capture_and_close)
            self.app.report("查看修改", secret)
            self.root.after(100, capture_and_close)
            self.assertEqual(messagebox.showerror("运行错误", secret, parent=self.root), "ok")
        rows = self.store.records()
        self.assertEqual([row["window"] for row in rows], ["查看修改", "错误弹窗"])
        self.assertEqual(rows[-1]["logs"]["console_errors"][-1]["type"], "error")
        self.assertEqual(len(observed), 2)
        self.assertTrue(all(SCREENSHOT_MISSING in item for item in observed))
        self.assertNotIn(secret, json.dumps(rows, ensure_ascii=False))

    def test_f8_ignores_unknown_device_metadata(self):
        secret = "private-scenario-identifier-0974"
        self.app.go("魔杖设置")
        self.pump()
        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            self.app.global_host.focus_force()
            self.pump()
            for access, expected_mode in (
                (None, UNKNOWN),
                (SimpleNamespace(mode=secret, scenario="home"), UNKNOWN),
                (SimpleNamespace(mode=["simulation"], scenario={"password": secret}), UNKNOWN),
                (SimpleNamespace(mode="simulation", scenario=secret), "simulation"),
                (SimpleNamespace(mode="real", scenario="home"), "real"),
            ):
                with patch.object(self.app, "device_access", access, create=True):
                    self.app.global_host.event_generate("<KeyPress-F8>")
                self.pump(lambda: not self.feedback._working)
                row = self.store.records()[-1]
                self.assertEqual(row["context"]["device_mode"], expected_mode)
                self.assertEqual(row["context"]["scenario"], UNKNOWN)
                self.assertNotIn(secret, json.dumps(row))
        output = self.tmp / "unknown-metadata.zip"
        self.store.export(output, [row["id"] for row in self.store.records()])
        with ZipFile(output) as archive:
            for name in archive.namelist():
                self.assertNotIn(secret.encode(), archive.read(name))

    @skipUnless(find_spec("console.simulation"), "requires the companion simulator PR")
    def test_f8_freezes_the_installed_simulator_scenarios(self):
        from console.simulation.scenarios import FAULTS, SCENARIOS

        self.assertEqual(len(SCENARIOS), 12)
        app = self.app
        app.device_mode_button.invoke()
        self.assertTrue(app.simulated)
        app.simulation_button.invoke()
        panel = app.simulation_panel
        self.pump()
        panel.withdraw()
        app.go("魔杖设置")
        self.pump()
        snapshots = []
        for scenario in SCENARIOS:
            panel.scenario.set(SCENARIOS[scenario])
            panel.load_button.invoke()
            self.pump(lambda: app.device_access.scenario == scenario)
            if scenario in {"home", "hotspot", "network_loss"}:
                app.find_button.invoke()
                self.pump(lambda: app.linked and not app._device_job_active and not app._check_state_pending)
            if scenario == "network_loss":
                panel.fault.set(FAULTS[scenario])
                panel.arm_button.invoke()
            row = self.hotkey(app.global_host)
            self.assertEqual(row["context"]["device_mode"], "simulation")
            self.assertEqual(row["context"]["scenario"], scenario)
            expected = "已核实连接" if scenario in {"home", "hotspot"} else "未连接"
            self.assertEqual(row["context"]["connection"], expected)
            snapshots.append(row)
            if scenario == "no_device":
                panel.recover_button.invoke()
                app.find_button.invoke()
                self.pump(lambda: app.linked and not app._device_job_active and not app._check_state_pending)
                recovered = self.hotkey(app.global_host)
                self.assertEqual(recovered["context"]["device_mode"], "simulation")
                self.assertEqual(recovered["context"]["scenario"], scenario)
                self.assertEqual(recovered["context"]["connection"], "已核实连接")
                self.assertEqual(self.store.records()[-2], row)
                snapshots.append(recovered)

        app.device_mode_button.invoke()
        self.pump(lambda: not app.simulated and not app.linked)
        real = self.hotkey(app.global_host)
        self.assertEqual(real["context"]["device_mode"], "real")
        self.assertEqual(real["context"]["scenario"], UNKNOWN)
        self.assertEqual(real["context"]["connection"], "未连接")
        self.assertEqual(self.store.records()[:-1], snapshots)

        self.feedback.show()
        dialog = self.feedback._dialog
        self.pump()
        dialog.table.selection_set(snapshots[0]["id"])
        self.pump()
        dialog.description.insert("1.0", "切换后补充说明")
        dialog.save()
        dialog.close()
        self.feedback.store = FeedbackStore(self.store.directory)
        self.feedback.show()
        dialog = self.feedback._dialog
        self.pump()
        dialog.table.selection_set(dialog.table.get_children())
        output = self.tmp / "all-scenes.zip"
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(output)):
            dialog.export()
        with ZipFile(output) as archive:
            exported = json.loads(archive.read("index.json"))["records"]
            self.assertEqual([entry["context"] for entry in exported],
                             [entry["context"] for entry in snapshots + [real]])
            self.assertEqual(exported[0]["description"], "切换后补充说明")
        dialog.close()
        self.assertFalse(self.fake.calls)

    def test_mask_in_pixels_and_all_feedback_outputs(self):
        self.app.go("魔杖设置")
        self.pump()
        self.app.device_tabs.select(2)
        self.pump()
        password = "private-LINK-894"
        key = "MQTT-PRIVATE-KEY-964"
        path = "/home/private-user/personal-gesture-007.csv"
        device_id = "abcdeabcdeab"
        self.assertTrue(device_id)
        frames = "0.12345,8.42031,3.70123,4.00081,9.10098"
        self.app.password_values["wifi-pass"].set(password)
        self.app.host.set("10.117.234.251")
        self.app.global_host.focus_force()
        self.pump()
        self.app.password_values["wifi-pass"].set(password)
        self.app.cmd_history.append(key)
        self.app._append_device_log(key + " " + path)
        self.feedback.error("device_job", ValueError(key + " " + path))
        self.app.linked = True
        self.app._wand_id = device_id
        self.app.telemetry["firmware"] = "4.4.1"
        self.app.runtime.feed.cursor = (device_id, 1, 2)
        self.app.runtime.feed.rows.append(dict(
            seq=2, ms=16, source="system", code="connect_failed", category="network", level="error",
            function=key, arbitrary_password=password, device_id=device_id, a=123456,
        ))
        self.assertEqual(self.app.runtime.feed.rows[-1]["device_id"], device_id)
        public = _public_regions(self.root, self.feedback.pages)
        x = self.app.global_host.winfo_rootx() - self.root.winfo_rootx() + 2
        y = self.app.global_host.winfo_rooty() - self.root.winfo_rooty() + 2
        self.assertTrue(public)
        self.assertFalse(any(left <= x < right and top <= y < bottom for left, top, right, bottom in public))

        def seeded_pixels(_window, width, height):
            # Exact contrasting pixel probes stand in for plaintext glyphs,
            # private graphics and the desktop outside the approved UI.
            raw = Image.new("RGB", (width, height), (222, 16, 173))
            for box in public:
                raw.paste((8, 178, 122), box)
            return raw

        with patch("console.ui.components.feedback_capture._grab_client", seeded_pixels):
            # Deliver F8 at the seeded state before idle readback can replace it.
            self.app.global_host.event_generate("<KeyPress-F8>")
            self.pump(lambda: not self.feedback._working)
            row = self.store.records()[-1]
        self.assertEqual(row["context"]["firmware"], "4.4.1")
        secret_values = [password, key, path, frames, "10.117.234.251", device_id]
        # Simulate the normal page or link-change callback before the user
        # adds a note. The revealed value has already left the form.
        self.app.hide_passwords()
        self.assertEqual(self.app.password_values["wifi-pass"].get(), "")
        self.store.describe(row["id"], f"按钮无响应 {password}\nMQTT 密钥：{key}\n目录 {path}\n{frames}",
                            self.feedback.redact_description)
        output = self.tmp / "feedback.zip"
        self.store.export(output, [row["id"]])
        with ZipFile(output) as archive:
            index = json.loads(archive.read("index.json"))["records"][0]
            self.assertIn("按钮无响应", index["description"])
            self.assertEqual(set(archive.namelist()), {"index.json", "report.txt", index["log_file"],
                                                       index["screenshot_file"]})
            self.assertEqual(json.loads(archive.read(index["log_file"]))["device_events"], [
                {"seq": 2, "ms": 16, "source": "system", "code": "connect_failed",
                 "category": "network", "level": "error"},
            ])
            with Image.open(BytesIO(archive.read(index["screenshot_file"]))) as image:
                self.assertEqual(image.getpixel((x, y)), MASK)
                self.assertNotIn((222, 16, 173), [rgb for _, rgb in image.getcolors()])
                self.assertIn((8, 178, 122), [rgb for _, rgb in image.getcolors()])
            for name in archive.namelist():
                for value in secret_values:
                    self.assertNotIn(value.encode(), archive.read(name))
        for local_record in self.store.directory.glob("*.json"):
            for value in secret_values:
                self.assertNotIn(value.encode(), local_record.read_bytes())

    def test_reopen_edit_delete_and_export_selected(self):
        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            first = self.hotkey(self.app.global_host)
            self.app.go("模型与固件")
            self.pump()
            second = self.hotkey(self.app.global_host)
        # An earlier build persisted these spellings. Reopening and editing
        # the description must keep the historical facts intact.
        path = self.store.directory / f"{first['id']}.json"
        first["context"].update(device_mode="simulated", scenario="error")
        path.write_text(json.dumps(first), encoding="utf-8")
        self.feedback.show()
        dialog = self.feedback._dialog
        self.pump()
        dialog.table.selection_set(first["id"])
        self.pump()
        dialog.description.insert("1.0", "步骤一之后界面停住")
        dialog.save()
        dialog.close()
        self.feedback.store = FeedbackStore(self.store.directory)
        self.feedback.show()
        dialog = self.feedback._dialog
        self.pump()
        dialog.table.selection_set(first["id"])
        self.pump()
        self.assertEqual(dialog.description.get("1.0", "end-1c"), "步骤一之后界面停住")
        batch = self.tmp / "before-delete.zip"
        self.store.export(batch, [second["id"], first["id"]])
        with ZipFile(batch) as archive:
            self.assertEqual([row["id"] for row in json.loads(archive.read("index.json"))["records"]],
                             [first["id"], second["id"]])
        dialog.table.selection_set(second["id"])
        with patch("tkinter.messagebox.askyesno", return_value=False):
            dialog.delete()
        self.assertTrue(dialog.table.exists(second["id"]))
        with patch("tkinter.messagebox.askyesno", return_value=True):
            dialog.delete()
        self.assertFalse(dialog.table.exists(second["id"]))
        dialog.table.selection_set(first["id"])
        output = self.tmp / "batch.zip"
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(output)):
            dialog.export()
        with ZipFile(output) as archive:
            exported = json.loads(archive.read("index.json"))["records"]
            self.assertEqual([row["id"] for row in exported], [first["id"]])
            self.assertEqual(exported[0]["context"], first["context"])
            self.assertIn(SCREENSHOT_MISSING, archive.read("report.txt").decode())
            self.assertNotIn(second["id"], " ".join(archive.namelist()))
        dialog.close()

    def test_version_provider_matches_packaged_source_and_unavailable(self):
        commit = "4" * 40
        packaged = dict(version="5.0.0-alpha.1", build_date="2026-12-29", commit=commit,
                        short_commit=commit[:12], build_id=f"5.0.0-alpha.1+20261229.g{commit[:12]}",
                        prerelease=True)
        source = dict(packaged, commit=None, short_commit=None, build_date=None, build_id=None)

        def provider(**data):
            return SimpleNamespace(get_build_info=lambda: SimpleNamespace(as_dict=lambda: data))

        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            with patch.dict(sys.modules, {"console.build_info": provider(**packaged)}):
                row = self.hotkey(self.app.global_host)
            self.assertEqual(row["console_build"], packaged)
            self.assertEqual(row["environment"]["build"], commit)
            export = self.tmp / "version.zip"
            self.store.export(export, [row["id"]])
            with ZipFile(export) as archive:
                record = json.loads(archive.read("index.json"))["records"][0]
                self.assertEqual(record["console_build"], packaged)
                rendered = archive.read("report.txt").decode()
                self.assertIn(packaged["build_id"], rendered)
                self.assertIn(commit, rendered)

            with patch.dict(sys.modules, {"console.build_info": provider(**source)}):
                row = self.hotkey(self.app.global_host)
            self.assertEqual(row["console_build"], source)
            self.assertEqual(row["environment"]["build"], UNKNOWN)

            with patch.dict(sys.modules, {"console.build_info": None}):
                row = self.hotkey(self.app.global_host)
            self.assertIsNone(row["console_build"])
            self.assertEqual(row["environment"]["console_version"], self.feedback.legacy_version or UNKNOWN)

            with patch.dict(sys.modules, {"console.build_info": provider(version="invalid")}):
                row = self.hotkey(self.app.global_host)
            self.assertIsNone(row["console_build"])
            self.assertEqual(row["environment"]["build"], UNKNOWN)

    def test_real_linux_client_capture(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("X11 Composite-specific check")
        self.root.geometry("1150x850+0+0")
        self.pump()
        row = self.hotkey(self.root)
        self.assertEqual(row["screenshot"], "saved")
        with Image.open(BytesIO(base64.b64decode(row["png"]))) as image:
            self.assertEqual(image.size, (self.root.winfo_width(), self.root.winfo_height()))
            self.assertEqual(image.getpixel((0, 0)), MASK)
            self.assertGreater(len(image.getcolors(maxcolors=100000)), 4)


    def test_feedback_watchdog_reports_while_tk_and_record_lock_are_held(self):
        from console.app.windows_feedback_probe import FeedbackAcceptanceProbe
        from console.storage.io import file_lock

        report = self.tmp / "isolated-watch.json"
        probe = FeedbackAcceptanceProbe(report, stall_seconds=0.01)
        self.addCleanup(probe.stop.set)
        self.feedback.acceptance_probe = probe
        self.store.directory.mkdir(parents=True, exist_ok=True)
        with file_lock(self.store.directory / "records.lock", exclusive=True):
            with patch("console.ui.pages.feedback.screenshot", return_value=None):
                self.root.event_generate("<KeyPress-F8>")
                self.assertIsNone(self.feedback._capture_worker)
                # Wait outside Tk while its key has been received and the
                # records lock cannot be acquired by the writer.
                for _ in range(40):
                    if report.is_file():
                        break
                    Event().wait(0.02)
                payload = json.loads(report.read_bytes())
                self.assertEqual(payload["reason"], "tk_stalled")
                self.assertIn("f8.key", {event["node"] for event in payload["events"]})
                self.assertEqual(payload["threads"][0]["role"], "tk")
                self.assertNotIn(str(self.tmp), json.dumps(payload))
                self.assertEqual(self.store.records(), [])
                self.pump(lambda: not self.feedback._working)
                self.assertIn("写入问题记录失败", self.feedback._status.get())

    def test_fast_page_switch_discards_native_pixels_and_preserves_context(self):
        release = Event()
        captured = Event()

        def delayed_pixels(plan, width, height):
            captured.set()
            release.wait(4)
            return Image.new("RGB", (width, height), (220, 20, 170))

        with patch("console.ui.components.feedback_capture._grab_client", side_effect=delayed_pixels):
            self.app.global_host.focus_force()
            self.pump()
            self.app.global_host.event_generate("<KeyPress-F8>")
            self.pump(captured.is_set)
            self.app.go("魔杖设置")
            self.app.device_tabs.select(2)
            self.app.field_values["wifi"].set("SYNTHETIC-HIDDEN-SSID")
            self.pump()
            release.set()
            self.pump(lambda: not self.feedback._working)
        row, = self.store.records()
        self.assertEqual(row["context"]["page"], "魔杖总览")
        self.assertIsNone(row["png"])
        self.assertNotIn("SYNTHETIC-HIDDEN-SSID", json.dumps(row))

    def test_private_text_resize_is_allowed_only_outside_captured_pixels(self):
        self.root.focus_force()
        self.pump()
        regions = _public_regions(self.root, self.feedback.pages)
        x, y = next((x, y) for y in range(50, 500, 25) for x in range(200, 900, 60)
                    if all(not _overlap((x, y, x + 58, y + 20), box) for box in regions))
        text = tk.StringVar(self.root, "Synthetic private label")
        private = ttk.Label(self.root, textvariable=text)
        private.place(x=x, y=y, width=20, height=20)
        self.pump()
        protected_x, protected_y, *_ = regions[0]

        for crosses_public_pixels in (False, True):
            with self.subTest(crosses_public_pixels=crosses_public_pixels):
                started, release = Event(), Event()

                def pixels(plan, width, height):
                    started.set()
                    release.wait(3)
                    return Image.new("RGB", (width, height), (83, 129, 161))

                with patch("console.ui.components.feedback_capture._grab_client", side_effect=pixels):
                    self.root.event_generate("<KeyPress-F8>")
                    try:
                        self.pump(started.is_set)
                        if crosses_public_pixels:
                            private.place_configure(x=protected_x, y=protected_y)
                            self.pump()
                            private.place_configure(x=x, y=y)
                        else:
                            private.place_configure(width=58)
                        self.pump()
                    finally:
                        release.set()
                    self.pump(lambda: not self.feedback._working)
                self.assertEqual(self.store.records()[-1]["screenshot"],
                                 "unavailable" if crosses_public_pixels else "saved")
        private.destroy()

    def test_delayed_native_capture_and_repeated_f8_keep_distinct_receipts(self):
        from contextlib import contextmanager

        tasks = []

        class Trace:
            @contextmanager
            def span(self, name):
                self.marks.append(name)
                yield
            def mark(self, name):
                self.marks.append(name)
            def __init__(self):
                self.marks = []
                tasks.append(self)

        self.app.hang = SimpleNamespace(f8=Trace)
        self.feedback._capture_timeout = 0.10
        started, finish = Event(), Event()

        def delayed(plan, *, trace):
            with trace.span("f8.capture"):
                started.set()
                finish.wait(4)
            with trace.span("f8.encode"):
                return b"too late"

        try:
            with patch("console.ui.pages.feedback.screenshot", side_effect=delayed):
                self.app.global_host.focus_force()
                self.pump()
                self.app.global_host.event_generate("<KeyPress-F8>")
                self.pump(started.is_set)
                self.app.global_host.event_generate("<KeyPress-F8>")
                self.pump(lambda: not self.feedback._working)
                self.assertEqual([r["screenshot"] for r in self.store.records()], ["unavailable", "unavailable"])
                self.assertIn("第 2 条", self.feedback._status.get())
        finally:
            finish.set()
            self.pump(lambda: not self.feedback._capture_worker.is_alive())
        self.assertEqual(len(self.store.records()), 2)
        self.assertEqual(tasks[1].marks, ["f8.lock", "f8.write", "f8.receipt"])
        self.assertEqual(tasks[0].marks.count("f8.receipt"), 1)
        self.assertEqual(set(tasks[0].marks), {"f8.capture", "f8.encode", "f8.lock", "f8.write", "f8.receipt"})

    def test_record_lock_contention_keeps_tk_live_and_allows_retry(self):
        from console.storage.io import file_lock
        self.app.global_host.focus_force()
        self.pump()
        self.store.directory.mkdir(parents=True)
        events = []
        with file_lock(self.store.directory / "records.lock", exclusive=True):
            self.app.global_host.event_generate("<KeyPress-F8>")
            self.root.after(0, lambda: events.append("Tk still runs"))
            self.pump(lambda: not self.feedback._working)
            self.assertEqual(events, ["Tk still runs"])
            self.assertIn("写入问题记录失败", self.feedback._status.get())
            self.assertEqual(self.store.records(), [])
        self.hotkey(self.app.global_host)
        self.assertEqual(len(self.store.records()), 1)
