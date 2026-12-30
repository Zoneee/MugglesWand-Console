"""Feedback through Tk events, including masking and the offline record list."""
import base64
import json
import sys
from importlib.util import find_spec
from io import BytesIO
from tkinter import messagebox
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from console.diagnostics.feedback import SCREENSHOT_MISSING, UNKNOWN, FeedbackStore
from console.ui.components.feedback_capture import MASK, _grab_client
from console.ui.pages.feedback import _public_regions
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
        self.pump()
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
        self.assertEqual(self.feedback._status.get(), SCREENSHOT_MISSING)

    def test_feedback_status_shares_the_footer_button_row(self):
        button = self.feedback.record_button
        footer = button.master
        notice = next(widget for widget in footer.pack_slaves()
                      if "textvariable" in widget.keys() and str(widget.cget("textvariable")) == str(self.feedback._status))
        task_notice = next(widget for widget in footer.pack_slaves()
                           if "textvariable" in widget.keys()
                           and str(widget.cget("textvariable")) == str(self.app.foot_text))
        initial_height = footer.winfo_height()
        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            self.hotkey(self.app.global_host)
        self.assertEqual(self.feedback._status.get(), SCREENSHOT_MISSING)
        self.assertEqual(footer.winfo_height(), initial_height)
        self.assertTrue(notice.winfo_viewable())
        self.assertLess(notice.winfo_y(), button.winfo_y() + button.winfo_height())
        self.assertLess(button.winfo_y(), notice.winfo_y() + notice.winfo_height())
        self.assertLess(notice.winfo_y(), task_notice.winfo_y() + task_notice.winfo_height())
        self.assertLess(task_notice.winfo_y(), notice.winfo_y() + notice.winfo_height())
        self.assertGreaterEqual(notice.winfo_width(), notice.winfo_reqwidth())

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
            self.assertIsNotNone(window)
            focus = self.root.focus_get()
            (focus or self.root).event_generate("<KeyPress-F8>")
            self.assertIs(self.root.grab_current(), window)
            self.assertIs(self.root.focus_get(), focus)
            observed.append(window.feedback_notice.cget("text"))
            window.destroy()

        with patch("console.ui.pages.feedback.screenshot", return_value=None):
            self.root.after(100, capture_and_close)
            self.app.report("查看修改", secret)
            self.root.after(100, capture_and_close)
            self.assertEqual(messagebox.showerror("运行错误", secret, parent=self.root), "ok")
        rows = self.store.records()
        self.assertEqual([row["window"] for row in rows], ["查看修改", "错误弹窗"])
        self.assertEqual(rows[-1]["logs"]["console_errors"][-1]["type"], "error")
        self.assertEqual(observed, [SCREENSHOT_MISSING, SCREENSHOT_MISSING])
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
        if row["screenshot"] != "saved":
            # Reveal the native error only in this isolated test, while the
            # exported record keeps a privacy-preserving status.
            with _grab_client(self.root, self.root.winfo_width(), self.root.winfo_height()) as native:
                self.assertIsNotNone(native.getbbox())
        self.assertEqual(row["screenshot"], "saved")
        with Image.open(BytesIO(base64.b64decode(row["png"]))) as image:
            self.assertEqual(image.size, (self.root.winfo_width(), self.root.winfo_height()))
            self.assertEqual(image.getpixel((0, 0)), MASK)
            self.assertGreater(len(image.getcolors(maxcolors=100000)), 4)
