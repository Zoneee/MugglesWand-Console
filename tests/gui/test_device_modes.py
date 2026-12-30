"""Use the ordinary seven-page app with in-process and delayed device peers."""

from pathlib import Path
from threading import Event
from unittest.mock import patch

from console.device.session import DeviceSession, Features, report_for
from console.device.wand_discovery import Checked, Wand
from console.ui.pages.control_center import PAGES
from tests.fixtures.center import CenterFixture
from tests.fixtures.training import attempt


class DeviceModeTests(CenterFixture):
    def test_seven_pages_simulation_uses_zero_real_transports_and_no_personal_files(self):
        from console.storage.gesture_dataset import save_attempt, scan_dataset_v3

        app = self.app
        real_storage, real_directory, real_pending = app.storage, Path(app.directory.get()), app.pending_file
        for path, content in ((real_pending, '{"stage":"waiting","personal":true}'),
                              (real_directory / "private.txt", "personal samples")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        def contents():
            return {p.relative_to(self.tmp): p.read_bytes() for p in self.tmp.rglob("*") if p.is_file()}

        before = contents()
        with (patch("socket.socket", side_effect=AssertionError("real socket")) as sockets,
              patch("http.client.HTTPConnection", side_effect=AssertionError("real HTTP")) as http,
              patch("console.device.access.webbrowser.open", side_effect=AssertionError("real browser")) as browser):
            self.assertTrue(app._switch_device_mode())
            app._find_wand()
            self.pump(lambda: app._finder is None and app.linked and not app.want_bindings
                      and not app._device_job_active)
            self.assertTrue(app._wand_id)
            for page in PAGES:
                app.go(page)
                self.pump()
                self.assertEqual(app.device_mode_label.get(), "模拟魔杖")
            self.assertIsNone(app.pending)
            self.assertNotEqual(app.storage, real_storage)
            self.assertFalse(app.storage.is_relative_to(self.tmp))
            simulation_directory = app.sample_directory(app.directory.get())
            self.assertTrue(simulation_directory.is_relative_to(app.storage))
            for path in (real_storage, real_directory, app.storage / ".." / "escape"):
                with self.assertRaises(ValueError):
                    app.session_path(path)

            save_attempt(simulation_directory, 2, attempt(), save_sample=True)
            self.assertEqual(scan_dataset_v3(simulation_directory)[2].count, 1)
            self.pump(lambda: app.recognition_switch.instate(("!disabled",)) and not app._check_state_pending
                      and not app.want_verify)
            app.recognition_switch.invoke()
            self.pump(lambda: not app._device_job_active and app._device_settings["recognition_enabled"])
            app.open_web()
            self.assertIn("尚未提供", app.task_text.get())
            app._network_check("measure")
            self.pump(lambda: not app.network_panel.running and not app._device_job_active)
            self.assertIn("尚未提供", app.network_panel.message.get())
            app.logs_enabled.set(True)
            app._logs_changed()
            self.pump(lambda: app._log_thread is None)
            self.assertIn("尚未提供", app.device_log.get("1.0", "end"))
            app.view_enabled.set(True)
            app._view_changed()
            self.pump(lambda: bool(app._motion_frames))
            app.view_enabled.set(False)
            app._view_changed()
            self.pump(lambda: app._view_thread is None and not app._device_job_active)
            app.pending_file.write_text('{"stage":"waiting","simulation":true}', encoding="utf-8")
            self.assertTrue(app._switch_device_mode())
            self.pump()
            self.assertEqual(app.device_mode_label.get(), "实体魔杖")
            self.assertEqual(app.storage, real_storage)
            self.assertEqual(app.pending_file, real_pending)
            self.assertEqual(Path(app.directory.get()), real_directory)
            self.assertEqual(contents(), before)
            sockets.assert_not_called()
            http.assert_not_called()
            browser.assert_not_called()
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.fake.writes, [])

    def test_runtime_export_and_training_directory_stay_in_simulation_profile(self):
        app = self.app
        personal = self.tmp / "existing.json"
        personal.write_text("personal data", encoding="utf-8")
        self.assertTrue(app._switch_device_mode())

        with patch("console.diagnostics.runtime_panel.filedialog.asksaveasfilename", return_value=str(personal)):
            app.runtime.export()
        self.assertIn("导出失败", app.runtime.note.get())
        self.assertEqual(personal.read_text(encoding="utf-8"), "personal data")

        export = app.storage / "runtime.json"
        with patch("console.diagnostics.runtime_panel.filedialog.asksaveasfilename", return_value=str(export)):
            app.runtime.export()
        self.assertTrue(export.is_file())

        with patch("tkinter.filedialog.askdirectory", return_value=str(self.tmp)):
            app._browse()
        with self.assertRaisesRegex(ValueError, "模拟文件请选择"):
            app._settings()
        self.assertTrue(app._switch_device_mode())
        self.assertEqual(app._settings()[0], (self.tmp / "round").resolve())

    def test_delayed_connection_and_old_queued_work_do_not_update_new_session(self):
        app = self.app
        started, release, exited = Event(), Event(), Event()
        self.addCleanup(release.set)

        def late_check(host, *, cancel, expected_id):
            started.set()
            release.wait(5)
            self.assertTrue(cancel.is_set())
            exited.set()
            return report_for("旧检查结果")

        with patch.object(app.device_access, "check", side_effect=late_check):
            app._check()
            self.assertTrue(started.wait(2))
            old_generation = app._device_generation
            old_ticket = app.status_ticket
            self.assertTrue(app._switch_device_mode())
            self.assertTrue(app._switch_device_mode())
            self.assertTrue(app._switch_device_mode())
            app._check()
            app._device_job_active = app.status_inflight = True
            app._receive(("job", old_generation, "旧任务", lambda _: self.fail("late mutation"), None, None))
            app._receive(("status", old_generation, old_ticket, ValueError("旧错误")))
            self.assertTrue(app._device_job_active)
            self.assertTrue(app.status_inflight)
            app.status_inflight = False
            release.set()
            self.assertTrue(exited.wait(2))
            self.pump(lambda: app.linked and not app._device_job_active)
            self.assertEqual(app._wand_id, app.device_access.identity)
            self.assertNotIn("旧检查结果", app.device_status.get())

    def test_reselecting_another_wand_at_same_address_invalidates_previous_work(self):
        app = self.app
        self.read()
        host = app.host.get()
        app.pinned_device_id = app._wand_id
        old = app._device_generation
        old_id = app._wand_id
        other = "012345abcdef"
        self.fake.caps["device_id"] = other
        state = self.fake.state()
        report = report_for("另一支魔杖", mode="normal")
        report.update(session=DeviceSession(host=host, device_id=other, boot_id=42,
                                           features=Features(control=True)),
                      capabilities=self.fake.caps, control_state={"state": state})
        app._accept_wand(Checked(Wand(host, device_id=other, boot_id=42), report), "")
        self.assertEqual(app.host.get(), host)
        self.assertEqual(app._wand_id, other)
        self.assertGreater(app._device_generation, old)
        self.assertNotEqual(old_id, other)
        self.assertIsNone(app.draft)
        app._receive(("job", old, "旧回读", lambda _: self.fail("applied old wand result"), None, None))

    def test_motion_and_terminal_queues_are_retired_even_after_return_to_real(self):
        app = self.app
        self.read()
        started, stopped, release = Event(), Event(), Event()
        self.addCleanup(release.set)
        real = app.device_access

        def view(host, cancel, emit, **options):
            started.set()
            if cancel.wait(4):
                stopped.set()
            release.wait(4)
            emit("frames", frames=["old motion"])

        old_commands = app.log_commands
        old_commands.put_nowait("reboot")
        app._after_device(0, lambda: self.fail("retired command ran after switching"))
        with patch.object(real, "observe_motion", side_effect=view):
            app.view_enabled.set(True)
            app._view_changed()
            self.assertTrue(started.wait(2))
            old = app._device_generation
            self.assertTrue(app._switch_device_mode())
            self.assertTrue(stopped.wait(2))
            self.assertTrue(app._switch_device_mode())
            app._queue_device_event("log_line", generation=old, message="old terminal")
            release.set()
            self.pump()
            self.assertFalse(app._motion_frames)
            self.assertNotIn("old terminal", app.device_log.get("1.0", "end"))
            self.assertTrue(app.log_commands.empty())
            self.assertTrue(old_commands.empty())
            self.assertFalse(self.fake.writes)

    def test_firmware_install_write_blocks_switch_until_result(self):
        app = self.app
        self.read()
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def install(job, client, host, path, cancel, emit, *, resume, lifetime):
            emit("critical", active=True)
            entered.set()
            try:
                if not release.wait(4):
                    raise RuntimeError("test did not release write")
                self.assertFalse(cancel.is_set())
            finally:
                emit("critical", active=False)
            return {"reconnected": False}

        app.prepared = {"target": {"id": app._wand_id}, "file": "test.bin", "action": "file", "digest": "mock"}
        with (patch.object(app.device_access, "install_firmware", side_effect=install) as sender,
              patch("console.ui.pages.upgrade.messagebox.askyesno", return_value=True)):
            app._install()
            self.assertTrue(entered.wait(2))
            self.assertFalse(app._switch_device_mode())
            self.assertIn("写入", app.task_text.get())
            self.assertEqual(app.device_mode, "real")
            release.set()
            self.pump(lambda: app.background is None)
            self.assertTrue(app._switch_device_mode())
            self.assertTrue(app._switch_device_mode())
            sender.assert_called_once()

    def test_retired_client_cannot_send_even_if_worker_outlives_switch(self):
        from console.device.device_client import DeviceClient

        app = self.app
        client = DeviceClient("192.0.2.99")
        client.lifetime = app.connection_epoch.lifetime
        with patch.object(client, "_http_exchange") as network:
            self.assertTrue(app._switch_device_mode())
            with self.assertRaisesRegex(RuntimeError, "会话已结束"):
                client.request("POST", "/api/device/actions", {"action": "reboot"})
            network.assert_not_called()
