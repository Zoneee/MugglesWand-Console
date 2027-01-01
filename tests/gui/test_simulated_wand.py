"""Drive the seven normal pages with the production simulator in real Tk."""

from contextlib import ExitStack
import json
from pathlib import Path
from threading import Event
from unittest.mock import patch

from console.bindings.effects import FUNCTIONS
from console.build_info import BuildInfo, VERSION
from console.simulation.scenarios import FAULTS, SCENARIOS
from tests.fixtures.center import CenterFixture


def button(parent, label):
    for child in parent.winfo_children():
        if "text" in child.keys() and child.cget("text") == label and hasattr(child, "invoke"):
            return child
        found = button(child, label)
        if found is not None:
            return found
    return None


class SimulatedWandGUI(CenterFixture):
    def setUp(self):
        super().setUp()
        self.guard = ExitStack()
        self.addCleanup(self.guard.close)
        self.blocked = []
        for target in ("socket.socket", "socket.getaddrinfo", "http.client.HTTPConnection",
                       "webbrowser.open", "subprocess.Popen"):
            self.blocked.append(self.guard.enter_context(patch(target, side_effect=AssertionError(target))))
        self.guard.enter_context(patch("tkinter.messagebox.askyesno", return_value=True))
        self.guard.enter_context(patch.object(self.app, "report", return_value=True))
        self.app.device_mode_button.invoke()
        self.assertTrue(self.app.simulated)
        self.app.simulation_button.invoke()
        self.panel = self.app.simulation_panel
        self.pump()
        self.panel.withdraw()

    def tearDown(self):
        for operation in self.blocked:
            operation.assert_not_called()
        self.assertFalse(self.fake.writes)
        self.assertFalse(self.fake.calls)

    def ready(self):
        app = self.app
        self.pump(lambda: app.linked and app.draft is not None and not app.want_bindings and
                  not app._device_job_active and not app._check_state_pending and not app.want_verify)

    def page(self, name):
        self.app.nav_buttons[name].invoke()
        self.pump(lambda: self.app.page_name.get() == name)

    def test_small_window_keeps_simulator_control_and_settings_reason_visible(self):
        app = self.app
        self.page("手势训练")
        self.assertEqual(app.page_title.get(), "手势录制与试练")
        app.global_check.invoke()
        self.ready()
        self.assertTrue(app.simulation_button.winfo_ismapped())
        self.assertGreaterEqual(app.simulation_button.winfo_width(), app.simulation_button.winfo_reqwidth())

        self.page("魔杖设置")
        app.device_tabs.select(2)
        self.panel.link_button.invoke()
        save = app.config_actions[0]
        self.pump(lambda: not app.linked and save.instate(["disabled"]))
        self.assertTrue(save.winfo_ismapped())
        self.assertTrue(save.instate(["disabled"]))
        self.assertEqual(app.config_action_hint.get(), save.disabled_reason)
        self.assertIn("重新连接", app.config_action_hint.get())

    def test_direct_connection_explains_unavailable_and_confirms_hotspot_write(self):
        app, panel = self.app, self.panel
        quick, settings = app.quick_services[1], app.controls["espnow"]
        self.assertTrue(quick.instate(["disabled"]))
        self.assertTrue(settings.instate(["disabled"]))
        self.assertEqual(settings.cget("text"), quick.cget("text"))
        self.assertIn("查找魔杖", app.espnow_hint.get())
        app.global_check.invoke()
        self.ready()
        self.assertEqual(app.radio_channel, 6)
        self.assertIn("热点正常", app.espnow_hint.get())
        self.assertTrue(quick.instate(["disabled"]))
        self.assertTrue(settings.instate(["disabled"]))
        with patch.object(app.device_access, "mode", "real"):
            app._refresh_espnow()
            self.assertIn("Wi-Fi 频道", app.espnow_hint.get())
            self.assertNotIn("热点正常", app.espnow_hint.get())
            app._espnow_requirements()
            help_text = app.report.call_args.args[1]
            self.assertIn("当前信道：6", help_text)
            self.assertNotIn("模拟面板", help_text)
        app._refresh_espnow()
        quick.invoke()
        self.assertEqual(app.device_access.writes["/api/device/actions"], 0)

        panel.scenario.set(SCENARIOS["hotspot"])
        panel.load_button.invoke()
        app.global_check.invoke()
        self.ready()
        self.assertEqual(app.radio_channel, 1)
        self.assertIn("已关闭", quick.cget("text"))
        with patch.dict(app.current_caps, management_version=0):
            app._refresh_espnow()
            self.assertTrue(quick.instate(["disabled"]))
            self.assertIn("当前固件不支持", app.espnow_hint.get())
        with patch.object(app, "busy", "采集"):
            app._refresh_espnow()
            self.assertTrue(quick.instate(["disabled"]))
            self.assertIn("结束当前任务", app.espnow_hint.get())
        with patch.object(app, "background", "编译"):
            app._refresh_espnow()
            self.assertTrue(quick.instate(["disabled"]))
            self.assertIn("等待编译结束", app.espnow_hint.get())
        app._refresh_espnow()
        quick.invoke()
        self.assertTrue(app._device_job_active)
        self.assertIn("等待魔杖确认", app.espnow_hint.get())
        self.assertIn("已关闭", quick.cget("text"))
        self.pump(lambda: not app._device_job_active and app.telemetry.get("espnow") is True)
        self.assertIn("已开启", quick.cget("text"))
        self.assertIn("已确认", app.espnow_hint.get())
        self.assertEqual(app.device_access.writes["/api/device/actions"], 1)
        self.page("魔杖设置")
        app.device_tabs.select(3)
        self.assertEqual(settings.cget("text"), quick.cget("text"))
        settings.invoke()
        self.pump(lambda: not app._device_job_active and app.telemetry.get("espnow") is False)
        self.assertIn("已关闭", quick.cget("text"))
        self.assertIn("已确认设备直连关闭", app.espnow_hint.get())
        self.assertEqual(app.device_access.writes["/api/device/actions"], 2)

        panel.scenario.set(SCENARIOS["home"])
        panel.load_button.invoke()
        self.assertIn("尚未连接", app.espnow_hint.get())
        self.assertIn("状态未知", settings.cget("text"))
        app._espnow_requirements()
        self.assertIn("当前信道：暂时无法读取", app.report.call_args.args[1])
        app.global_check.invoke()
        self.ready()
        self.assertIn("热点正常", app.espnow_hint.get())
        self.assertNotIn("已确认", app.espnow_hint.get())

    def test_direct_connection_unknown_state_and_unconfirmed_command(self):
        app, panel = self.app, self.panel
        quick = app.quick_services[1]
        panel.scenario.set(SCENARIOS["hotspot"])
        panel.load_button.invoke()
        app.global_check.invoke()
        self.ready()

        known = app.telemetry.pop("espnow")
        app.update_home()
        self.assertTrue(quick.instate(["disabled"]))
        self.assertIn("暂未读到", app.espnow_hint.get())
        self.assertIn("状态未知", quick.cget("text"))
        app.telemetry["espnow"] = known
        app.update_home()

        action = app.device_access._action

        def accept_without_readback(wand, payload):
            old_value = wand.espnow
            ack = action(wand, payload)
            wand.espnow = old_value
            return ack

        with patch.object(app.device_access, "_action", side_effect=accept_without_readback) as action_call:
            quick.invoke()
            self.pump(lambda: not app._device_job_active)
            action_call.assert_called_once()
        self.assertIn("暂未确认", app.espnow_hint.get())
        self.assertIn("已关闭", quick.cget("text"))
        self.assertTrue(quick.instate(["disabled"]))

        refresh = button(app.pages["魔杖总览"], "刷新状态")
        refresh.invoke()
        self.ready()
        self.assertTrue(quick.instate(["!disabled"]))
        self.assertNotIn("暂未确认", app.espnow_hint.get())
        self.assertEqual(app.device_access.writes["/api/device/actions"], 1)

    def test_overview_bindings_logs_settings_and_reboot_readback(self):
        app, panel = self.app, self.panel
        real_storage, _, real_round, _ = app._real_profile
        real_storage.mkdir(parents=True, exist_ok=True)
        real_file = real_storage / "personal.json"
        real_file.write_text("personal", encoding="utf-8")
        Path(real_round).mkdir(parents=True, exist_ok=True)
        self.page("魔杖总览")
        app.find_button.invoke()
        self.ready()
        self.assertIn("76%", app.headline.get())
        panel.battery.set("61")
        panel.apply_button.invoke()
        self.ready()
        self.assertIn("61%", app.headline.get())
        panel.link_button.invoke()
        self.assertFalse(app.linked)
        panel.link_button.invoke()
        self.ready()

        self.page("魔杖设置")
        app.recognition_switch.invoke()
        self.pump(lambda: app._device_settings["recognition_enabled"] and not app._device_job_active)
        panel.fault.set(FAULTS["partial_save"])
        panel.arm_button.invoke()
        app.device_tabs.select(2)
        self.pump(lambda: app.config is not None)
        app.field_values["wifi"].set("离线验收")
        app.field_values["ap"].set("sim-ap")
        button(app.pages["魔杖设置"], "保存设备设置").invoke()
        self.pump(lambda: app.config_issue == "保存待核对" and not app._device_job_active)
        self.assertEqual(app.config_outcome_labels["wifi"].cget("text"), "上次已确认")
        self.assertEqual(app.config_outcome_labels["ap"].cget("text"), "上次结果未知")
        panel.recover_button.invoke()
        network_tab = app.root.nametowidget(app.device_tabs.select())
        button(network_tab, "刷新设备设置").invoke()
        self.pump(lambda: not app.config_issue and not app._device_job_active)
        self.assertEqual(app.config["wifi"], "离线验收")

        self.page("手势与效果")
        app.binding_function.set(FUNCTIONS["ha"])
        app.binding_parameter.set("offline_action")
        panel.fault.set(FAULTS["binding_conflict"])
        panel.arm_button.invoke()
        app.bindings_save_button.invoke()
        self.pump(lambda: app.draft.conflicts and not app._device_job_active)
        self.assertIn("冲突", app.effects_status.get())
        panel.recover_button.invoke()
        with patch("tkinter.messagebox.askyesnocancel", return_value=True):
            app.resolve_button.invoke()
        self.pump()
        if app.draft.conflicts:
            self.fail("the normal resolution dialog did not adopt the draft")
        app.bindings_save_button.invoke()
        self.pump(lambda: app._bindings["revision"] == 2 and not app._device_job_active)
        self.assertEqual(app._bindings["bindings"][0]["function"]["parameter"], "offline_action")
        with patch("console.ui.dialogs.feedback_modal.confirm",
                   side_effect=lambda _root, _title, _message, result, **_: result(True)):
            app.trigger_buttons[0].invoke()
        self.pump(lambda: any(row["source"] == "tool" for row in app.runtime.feed.rows))
        panel.gesture_button.invoke()
        self.pump(lambda: any(row["source"] == "simulation" for row in app.runtime.feed.rows))

        self.page("运行日志")
        app.log_tabs.select(1)
        self.pump()
        app.runtime.filters["source"].set("模拟手势")
        self.assertTrue(app.runtime.tree.get_children())
        self.assertTrue(all(row["source"] == "simulation" for row in app.runtime.displayed.values()))
        exported = app.storage / "runtime.json"
        text_export = app.storage / "runtime.txt"
        build = BuildInfo(VERSION, "2026-12-30", "a" * 40)
        export = button(app.runtime.page, "导出日志…")
        with patch("console.diagnostics.runtime_panel.get_build_info", return_value=build):
            for path in (exported, text_export, real_file):
                with patch("tkinter.filedialog.asksaveasfilename", return_value=str(path)):
                    export.invoke()
        data = json.loads(exported.read_text(encoding="utf-8"))
        self.assertEqual(data["console_build"], build.as_dict())
        self.assertEqual(data["device_mode"], "simulation")
        self.assertTrue(any(row["code"] == "device_config" for row in data["events"]))
        self.assertEqual(text_export.read_text(encoding="utf-8").splitlines()[:3],
                         [f"Console：{build.display}", f"Console 提交：{build.commit}", "模拟魔杖"])
        self.assertIn("导出失败", app.runtime.note.get())
        self.assertEqual(real_file.read_text(encoding="utf-8"), "personal")
        panel.fault.set(FAULTS["network_loss"])
        panel.arm_button.invoke()
        self.assertFalse(app.linked)
        panel.recover_button.invoke()
        app.global_check.invoke()
        self.ready()
        self.pump(lambda: any(row["code"] == "recovered" for row in app.runtime.feed.rows))

        before_boot, before_host = app.boot(), app.host.get()
        panel.change_address.set(True)
        panel.reboot_button.invoke()
        app.find_button.invoke()
        self.ready()
        self.assertNotEqual(app.host.get(), before_host)
        self.assertGreater(app.boot(), before_boot)
        self.assertTrue(app._device_settings["recognition_enabled"])
        self.assertEqual(app.config["wifi"], "离线验收")
        self.assertIn("离线验收", app.network_live.get())
        self.assertEqual(app._bindings["bindings"][0]["function"]["parameter"], "offline_action")
        self.assertEqual(real_file.read_text(encoding="utf-8"), "personal")

    def test_light_capture_review_trial_and_reset(self):
        app, panel = self.app, self.panel
        app.global_check.invoke()
        self.ready()
        self.page("灯光与光绘")
        app.light_tabs.select(1)
        app.pov_list.selection_clear(0, "end")
        app.pov_list.selection_set(1)
        app.pov_list.event_generate("<<ListboxSelect>>")
        self.pump(lambda: app.pov_preview.asset is not None and app.pov_preview._wand_photo is not None)
        app.pov_text.set("Lumos")
        app.pov_rows.set("bad")
        app.text_asset_button.invoke()
        self.pump(lambda: not app._draft_pending)
        self.assertFalse(app.draft_asset)
        self.assertTrue(app.pov_status.get())
        app.pov_rows.set("96")
        app.text_asset_button.invoke()
        self.pump(lambda: app.draft_asset is not None)
        app.pov_add_button.invoke()
        self.assertTrue(app._pov_path().is_file())

        self.page("手势训练")
        app.train_tabs[0].invoke()
        panel.fault.set(FAULTS["capture_error"])
        panel.arm_button.invoke()
        app.capture_buttons[0].invoke()
        self.pump(lambda: app.manual_state == "ready" and app.session)
        app.begin_button.invoke()
        self.pump(lambda: app.session and len(app.session.recording) >= 25)
        app.end_button.invoke()
        self.pump(lambda: app.manual_state == "preview" and app.preview)
        self.assertTrue(app.save_button.instate(("disabled",)))
        self.assertEqual(app.preview["status"], "rejected")
        panel.recover_button.invoke()
        app.retry_button.invoke()
        self.pump(lambda: app.manual_state == "recording")
        self.assertTrue(app.begin_button.instate(("disabled",)))
        self.assertTrue(app.end_button.instate(("!disabled",)))
        self.assertEqual(app.statuses[0].count, 0)
        self.pump(lambda: app.session and len(app.session.recording) >= 45)
        app.end_button.invoke()
        self.pump(lambda: app.manual_state == "preview" and app.save_button.instate(("!disabled",)))
        app.save_button.invoke()
        self.pump(lambda: app.statuses[0].count == 1 and not app.critical)
        self.pump(lambda: not app.critical and app.task_cancel.instate(("!disabled",)))
        with app.connection_epoch.lifetime.write():
            app.task_cancel.invoke()
            self.assertTrue(app.cancel.is_set())
        self.pump(lambda: app.busy is None)
        app.trace_buttons[0].invoke()
        self.assertTrue(any(row["status"] == "saved" for row in app.attempts))

        app.train_tabs[2].invoke()
        self.pump(lambda: app.trial_button.instate(("!disabled",)))
        app.trial_button.invoke()
        self.pump(lambda: app.manual_state == "ready" and app.session)
        app.begin_button.invoke()
        self.pump(lambda: app.session and len(app.session.recording) >= 92)
        app.end_button.invoke()
        self.pump(lambda: app.last_trial and app.last_trial.get("diagnostic_status") == "complete")
        self.assertTrue(app.last_trial["model"]["simulated"])
        self.assertEqual(app.last_trial["automatic"]["status"], "single")
        self.pump(lambda: not app.critical and app.task_cancel.instate(("!disabled",)))
        with app.connection_epoch.lifetime.write():
            app.task_cancel.invoke()
            self.assertTrue(app.cancel.is_set())
        self.pump(lambda: app.busy is None)

        saved = app._pov_path()
        panel.scenario.set(SCENARIOS["hotspot"])
        panel.load_button.invoke()
        self.assertTrue(saved.is_file())
        panel.reset_button.invoke()
        self.assertFalse(saved.exists())
        self.assertFalse(list(app.storage.rglob("*.csv")))

    def test_upgrade_rejects_bad_file_interruption_and_verifies_recovered_install(self):
        app, panel = self.app, self.panel
        app.global_check.invoke()
        self.ready()
        self.page("模型与固件")
        bad = app.storage / "invalid.bin"
        bad.write_bytes(b"invalid")
        with patch("tkinter.filedialog.askopenfilename", return_value=str(bad)):
            button(app.pages["模型与固件"], "选择固件文件…").invoke()
        self.pump(lambda: not app._device_job_active and "ESP32-S3" in app.task_text.get())
        self.assertIsNone(app.prepared)
        self.assertTrue(app.install_button.instate(("disabled",)))
        panel.fault.set(FAULTS["upload_interrupted"])
        panel.arm_button.invoke()
        app.demo_upgrade.invoke()
        self.pump(lambda: app.prepared and not app._device_job_active)
        app.install_button.invoke()
        self.pump(lambda: app.pending and app.pending["stage"] == "uncertain" and app.background is None)
        self.assertTrue(app.install_button.instate(("disabled",)))
        app.global_check.invoke()
        self.ready()
        self.pump(lambda: app.last_verification is not None)
        self.assertFalse(app.last_verification["checks"]["启动周期已变化"])
        panel.recover_button.invoke()
        button(app.pages["模型与固件"], "清除已核对的任务记录").invoke()
        self.pump(lambda: app.pending is None)
        app.demo_upgrade.invoke()
        self.pump(lambda: app.prepared and not app._device_job_active)
        app.install_button.invoke()
        self.pump(lambda: app.pending and app.pending["stage"] == "verified")
        self.assertTrue(all(app.last_verification["checks"].values()))
        self.assertEqual(app.last_verification["firmware"], "5.0-alpha-demo-upgrade")
        self.assertEqual(app.device_access.writes["firmware_uploads"], 2)

    def test_motion_snapshot_survives_view_event_coalescing(self):
        app = self.app
        app.global_check.invoke()
        self.ready()
        self.page("魔杖设置")
        observe = app.device_access.observe_motion
        allow_burst, burst_queued, finish_view = Event(), Event(), Event()
        self.addCleanup(allow_burst.set)
        self.addCleanup(finish_view.set)

        def burst(host, cancel, emit, **options):
            count = 0

            def forward(kind, **payload):
                nonlocal count
                emit(kind, **payload)
                count += 1
                if count == 1:
                    if not allow_burst.wait(5):
                        raise AssertionError("Tk did not consume the first snapshot")
                elif count == 3:
                    burst_queued.set()
                    if not finish_view.wait(5):
                        raise AssertionError("Tk did not consume the burst")

            observe(host, cancel, forward, **options)

        with patch.object(app.device_access, "observe_motion", side_effect=burst):
            app.view_enabled.set(True)
            app._view_changed()
            self.pump(lambda: len(app._motion_frames) == 5)
            allow_burst.set()
            self.assertTrue(burst_queued.wait(5))
            self.pump(lambda: len(app._motion_frames) == 15)
            self.assertEqual([frame["seq"] for frame in app._motion_filtered], list(range(15)))
            app.view_enabled.set(False)
            app._view_changed()
            finish_view.set()
            self.pump(lambda: app._view_thread is None)

    def test_no_device_restore_keeps_selected_scenario(self):
        app, panel = self.app, self.panel
        panel.scenario.set(SCENARIOS["no_device"])
        panel.load_button.invoke()
        app.find_button.invoke()
        self.pump(lambda: app._finder and "没有找到" in app._finder.title_line.cget("text"))
        self.assertEqual(app.device_access.scenario, "no_device")
        panel.recover_button.invoke()
        self.assertEqual(panel.scenario.get(), SCENARIOS["no_device"])
        self.assertEqual(app.device_access.scenario, "no_device")
        app._finder.retry_button.invoke()
        self.ready()
        self.assertEqual(app.device_access.scenario, "no_device")
        self.assertIn("76%", app.headline.get())

    def test_multiple_devices_and_legacy_controls(self):
        app, panel = self.app, self.panel
        panel.scenario.set(SCENARIOS["multiple"])
        panel.load_button.invoke()
        app.find_button.invoke()
        self.pump(lambda: app._finder and len(app._finder.listing.get_children()) == 2)
        app._finder.listing.selection_set("1")
        app._finder.listing.event_generate("<<TreeviewSelect>>")
        self.pump()
        app._finder.connect_button.invoke()
        self.ready()
        self.assertIn("34%", app.headline.get())
        panel.scenario.set(SCENARIOS["legacy"])
        panel.load_button.invoke()
        app.global_check.invoke()
        self.pump(lambda: not app._device_job_active and app.checked_session is not None)
        self.assertEqual(app.checked_session.firmware, "web_only")
        self.assertFalse(app.checked_session.features.control)
        self.page("魔杖设置")
        self.assertTrue(app.recognition_switch.instate(("disabled",)))
