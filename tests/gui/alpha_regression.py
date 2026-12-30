"""Opt-in joint tests against the real simulator and Alpha UI dependencies."""

import builtins
import json
from unittest.mock import patch
from zipfile import ZipFile

from console.build_info import get_build_info
from console.simulation.scenarios import SCENARIOS, FAULTS
from console.storage.gesture_dataset import load_attempts
from tests.gui import test_simulated_wand as simulator


class AlphaGui(simulator.SimulatedWandGUI):
    def setUp(self):
        super().setUp()
        self.root.geometry("1180x900+10+10")
        self.pump()

    def scenario(self, name):
        self.panel.scenario.set(SCENARIOS[name])
        self.panel.load_button.invoke()
        self.pump(lambda: self.app.device_access.scenario == name)

    def arm(self, fault):
        self.panel.fault.set(FAULTS[fault])
        self.panel.arm_button.invoke()

    def f8(self, widget, *, password=None):
        feedback = self.app.feedback_records
        store = feedback.store
        count = len(store.records())
        widget.focus_force()
        self.pump()
        if password is None:
            widget.event_generate("<KeyPress-F8>")
        else:
            field = self.app.password_values["wifi-pass"]
            with patch.object(feedback.private_text, "remember", wraps=feedback.private_text.remember) as remember:
                field.set(password)
                self.assertEqual(field.get(), password)
                widget.event_generate("<KeyPress-F8>")
            remember.assert_any_call(password)
        self.pump(lambda: len(store.records()) != count)
        rows = store.records()
        self.assertEqual(len(rows), count + 1, "每次 F8 应生成一条现场")
        self.assertEqual(rows[-1]["trigger"], "F8")
        return rows[-1]

    def test_feedback_exports_the_context_captured_before_and_after_recovery(self):
        app = self.app
        canary = "Alpha-fixture-private-value-7492"
        feedback = app.feedback_records
        expected = []
        captured = []
        for scenario in ("home", "hotspot", "no_device"):
            self.scenario(scenario)
            if scenario != "no_device":
                app.find_button.invoke()
                self.ready()
            self.page("魔杖设置")
            app.device_tabs.select(2)
            self.pump()
            captured.append(self.f8(app.global_host, password=canary))
            expected.append(("simulation", scenario))
        self.panel.recover_button.invoke()
        self.pump()
        # Compare the export with the actual simulator at capture time. A
        # separate test attributes an unexpected preset change to recovery.
        captured.append(self.f8(app.global_host))
        expected.append(("simulation", app.device_access.scenario))
        app.device_mode_button.invoke()
        self.pump(lambda: not app.simulated)
        captured.append(self.f8(app.global_host))
        expected.append(("real", "未知"))

        feedback.show()
        self.pump()
        dialog = feedback._dialog
        output = self.tmp / "feedback.zip"
        for row in captured:
            dialog.table.selection_set(row["id"])
            self.pump()
            dialog.description.insert("1.0", "复现步骤 " + canary + "\n目录 /home/fixture/gesture.csv")
            dialog.save()
        dialog.table.selection_set(*(row["id"] for row in captured))
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(output)):
            dialog.export()
        with ZipFile(output) as archive:
            exported = json.loads(archive.read("index.json"))["records"]
            self.assertEqual([row["id"] for row in exported], [row["id"] for row in captured])
            self.assertIn("复现步骤", archive.read("report.txt").decode())
            for name in archive.namelist():
                payload = archive.read(name)
                self.assertNotIn(canary.encode(), payload, name)
                self.assertNotIn(b"/home/fixture", payload, name)
        for row, (mode, scenario) in zip(exported, expected, strict=True):
            with self.subTest(record=row["id"], mode=mode, scenario=scenario):
                self.assertEqual(row["console_build"], get_build_info().as_dict())
                self.assertEqual(row["context"]["device_mode"], mode)
                self.assertEqual(row["context"]["scenario"], scenario)
        dialog.close()

    def test_recovery_shows_the_active_preset(self):
        self.scenario("no_device")
        self.panel.recover_button.invoke()
        self.pump()
        self.assertEqual(self.panel.scenario.get(), SCENARIOS[self.app.device_access.scenario],
                         "恢复后的场景选择器应与模拟器状态一致")

    def test_keyboard_capture_f8_and_template_sync_keep_one_adopted_sample(self):
        app = self.app
        app.find_button.invoke()
        self.ready()
        self.page("手势训练")
        app.train_tabs[0].invoke()
        app.seconds.set("4.5")
        app.capture_buttons[12].invoke()
        self.pump(lambda: app.manual_state == "ready" and app.session is not None)
        session = app.session
        widget = app.trace.wave
        widget.focus_force()
        self.pump()
        widget.event_generate("<KeyPress-space>", time=10)
        self.pump(lambda: app.manual_state == "recording")
        widget.event_generate("<KeyPress-space>", time=20)  # repeat while held
        row = self.f8(widget)
        self.assertIs(app.session, session)
        self.assertEqual(row["context"]["capture_phase"], "recording")
        self.assertEqual(app.manual_state, "recording")
        widget.event_generate("<KeyRelease-space>", time=30)
        self.pump(lambda: len(session.recording) >= 405)
        widget.event_generate("<KeyPress-space>", time=40)
        widget.event_generate("<KeyRelease-space>", time=50)
        self.pump(lambda: app.manual_state == "preview" and app.preview is not None)
        self.assertTrue(app.save_button.instate(("!disabled",)), app.feedback.get())
        self.assertEqual(app.statuses[12].count, 0)
        for stamp in (60, 70):
            widget.event_generate("<KeyPress-a>", time=stamp)
        widget.event_generate("<KeyRelease-a>", time=80)
        self.pump(lambda: app.statuses[12].count == 1 and app.manual_state == "ready" and not app.critical
                  and app.task_cancel.instate(("!disabled",)))
        with app.connection_epoch.lifetime.write():
            app.task_cancel.invoke()
            self.assertTrue(app.cancel.is_set())
        self.pump(lambda: app.busy is None)

        directory = app.sample_directory(app.directory.get())
        accepted = [row for row in load_attempts(directory, 12) if row["status"] == "saved"]
        self.assertEqual(len(accepted), 1, "按住 A 只能采纳一次")
        frames = accepted[0]["frames"]
        span = frames[-1]["t_us"] - frames[0]["t_us"]
        self.assertTrue(3_000_000 < span <= 4_500_000, span)
        self.page("模型与固件")
        self.pump(lambda: app.demo_templates.instate(("!disabled",)) and not app._runtime_blocked()
                  and not app.want_bindings and not app._check_state_pending and not app.status_inflight)
        initial_boot = app.boot()
        # Windows can deliver the UI's follow-up status refresh after the
        # worker has already verified the reboot and template. Verify both
        # the worker receipt and the normal read-only refresh independently.
        with patch.object(app, "notice", wraps=app.notice) as notices:
            app.demo_templates.invoke()
            try:
                self.pump(lambda: "模拟模板同步并重启回读通过" in app.job_detail.get()
                          and not app._runtime_blocked())
                self.pump(lambda: app.global_check.instate(("!disabled",)) and not app._check_state_pending)
                app.global_check.invoke()
                self.pump(lambda: app.current_caps.get("simulation_template") and not app._device_job_active
                          and not app._check_state_pending)
            except AssertionError:
                self.fail(f"模板同步回执 {app.job_detail.get()}，"
                          f"写入次数 {app.device_access.writes['template_installs']}，"
                          f"近期提示 {[call.args for call in notices.call_args_list[-8:]]}")
        receipt = app.current_caps["simulation_template"]
        self.assertEqual((receipt["count"], receipt["slots"], receipt["seconds"]), (1, [12], 4.5))
        self.assertEqual(len(receipt["sha256"]), 64)
        self.assertIn(receipt["sha256"][:12], app.template_readback.get())
        self.assertEqual(app.current_caps["capture_max_motion_ms"], 4500)
        self.assertEqual(app.current_caps["inference_max_motion_ms"], 4500)
        self.assertGreater(app.boot(), initial_boot)
        self.assertEqual(app.device_access.writes["template_installs"], 1)

    def test_lost_firmware_receipt_requires_readback_without_another_write(self):
        self._firmware_fault("receipt_lost", expected_match=True)

    def test_wrong_firmware_version_never_verifies(self):
        self._firmware_fault("wrong_version", expected_match=False)

    def test_same_address_wand_replacement_after_preflight_never_uploads(self):
        app = self.app
        app.find_button.invoke()
        self.ready()
        self.page("模型与固件")
        app.demo_upgrade.invoke()
        self.pump(lambda: app.prepared and not app._device_job_active)
        host = app.host.get()
        access = app.device_access
        before = access.describe(host)
        replacement = dict(before, device_id="fa111111aaaa", name="同地址替身")

        def swap_at_confirmation(*_args, **_kwargs):
            access.configure(host, **replacement)
            return True

        with patch("tkinter.messagebox.askyesno", side_effect=swap_at_confirmation):
            app.install_button.invoke()
        self.pump(lambda: app.background is None and not app.wizard_running)
        self.assertEqual(app.host.get(), host)
        self.assertEqual(access.describe(host)["device_id"], replacement["device_id"])
        self.assertEqual(access.writes["firmware_uploads"], 0)
        self.assertFalse(app.pending_file.exists(), "写入前拒绝时不得留待核验安装记录")

    def _firmware_fault(self, fault, *, expected_match):
        app = self.app
        self.scenario("hidden_hotspot")
        app.find_button.invoke()
        self.ready()
        self.page("模型与固件")
        self.arm(fault)
        app.demo_upgrade.invoke()
        self.pump(lambda: app.prepared and not app._device_job_active)
        self.assertIn("家庭", app.install_info.get())
        app.install_button.invoke()
        self.pump(lambda: app.pending and app.background is None)
        if fault == "receipt_lost":
            self.assertEqual(app.pending["stage"], "uncertain")
            self.assertTrue(app.install_button.instate(("disabled",)))
            app.global_check.invoke()
        self.pump(lambda: app.last_verification and not app._device_job_active)
        self.assertIs(app.last_verification["checks"]["模拟固件版本"], expected_match)
        self.assertEqual(app.pending["stage"] == "verified", expected_match)
        self.assertEqual(app.device_access.writes["firmware_uploads"], 1)

    def test_real_match_example_does_not_become_a_demo_result(self):
        app = self.app
        app.find_button.invoke()
        self.ready()
        self.page("手势训练")
        app.train_tabs[2].invoke()
        self.pump(lambda: app.actual_template_example.winfo_ismapped())
        app.actual_template_example.invoke()
        self.assertIn("实际 Alpha 模板匹配 · 独立合成样例 · 手势", app.trial_info.get())
        self.assertIsNone(app.last_trial)

    def test_missing_matcher_returns_no_classification(self):
        app = self.app
        app.global_check.invoke()
        self.ready()
        self.page("手势训练")
        app.train_tabs[2].invoke()
        self.pump(lambda: app.actual_template_example.winfo_ismapped())
        original_import = builtins.__import__

        def import_without_matcher(name, *args, **kwargs):
            if name == "console.inference.alpha_trajectory":
                raise ModuleNotFoundError(name=name)
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=import_without_matcher):
            app.actual_template_example.invoke()
        self.assertIn("实际模板匹配未接入本构建", app.trial_info.get())
        self.assertIn("没有识别结果", app.trial_info.get())
        self.assertIsNone(app.last_trial)
