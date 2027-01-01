"""Play the #14 user flow through normal buttons and the file picker boundary."""

from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from console.simulation.scenarios import SCENARIOS
from console.storage.gesture_dataset import load_attempts
from tests.fixtures.center import CenterFixture
from tests.fixtures.firmware import app_image
from tests.fixtures.training import defaults, personal
from tests.gui.test_simulated_wand import button


class SimulationWorkflowsGUI(CenterFixture):
    def setUp(self):
        super().setUp()
        self.guards = self.enterContext(ExitStack())
        self.blocked = [
            self.guards.enter_context(patch(target, side_effect=AssertionError(target)))
            for target in ("socket.socket", "socket.getaddrinfo", "http.client.HTTPConnection",
                           "webbrowser.open", "subprocess.Popen")
        ]
        self.guards.enter_context(patch("tkinter.messagebox.askyesno", return_value=True))
        self.guards.enter_context(patch.object(self.app, "report", return_value=True))
        self.app.device_mode_button.invoke()
        self.app.simulation_button.invoke()
        self.pump()
        self.panel = self.app.simulation_panel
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

    def select_image(self, path):
        with patch("tkinter.filedialog.askopenfilename", return_value=str(path)) as picker:
            button(self.app.pages["模型与固件"], "选择固件文件…").invoke()
        picker.assert_called_once()

    def test_capture_and_trial_shortcuts_follow_the_visible_controls(self):
        app = self.app
        self.root.geometry("1150x768+0+0")
        app.global_check.invoke()
        self.ready()
        self.page("手势训练")
        stamp = 100

        def key(name, action):
            nonlocal stamp
            stamp += 2
            focus = self.root.focus_get()
            self.assertIsNotNone(focus)
            focus.event_generate(f"<Key{action}-{name}>", time=stamp)

        def press(name):
            key(name, "Press")
            key(name, "Release")

        def click(widget):
            self.assertTrue(widget.instate(("!disabled",)), widget.cget("text"))
            widget.focus_force()
            self.pump()
            widget.invoke()

        def state(name):
            self.pump(lambda: app.manual_state == name and app.session is not None)

        app.training_shell.focus_force()
        self.pump()
        self.assertEqual(app.stop_button.cget("text"), "停止采集")
        self.assertTrue(app.stop_button.instate(("disabled",)))
        press("Escape")
        self.assertIsNone(app.busy)

        click(app.capture_buttons[0])
        state("ready")
        self.assertEqual(app.begin_button.cget("text"), "开始本次 [Space]")
        press("space")
        state("recording")
        self.assertEqual(app.cancel_recording_button.cget("text"), "取消本次 [Esc]")
        click(app.cancel_recording_button)
        state("ready")
        click(app.begin_button)
        state("recording")
        press("Escape")
        state("ready")

        key("space", "Press")
        state("recording")
        key("space", "Press")  # Windows sends another press while the key is held.
        self.pump(lambda: len(app.session.recording) >= 47)
        self.assertEqual(app.manual_state, "recording")
        key("space", "Release")
        press("space")
        state("preview")
        self.assertTrue(app.save_button.instate(("!disabled",)), app.feedback.get())
        press("a")
        self.pump(lambda: app.manual_state == "ready" and app.statuses[0].count == 1 and not app.critical)
        self.pump(lambda: app._device_state["actual_mode"] == "capture")
        self.assertEqual(app.stop_button.cget("text"), "停止采集 [Esc]")
        press("Escape")
        self.pump(lambda: app.busy is None)

        app.train_tabs[2].invoke()
        self.pump(lambda: app.trial_button.instate(("!disabled",)))
        self.assertEqual(app.trial_button.cget("text"), "进入电脑试练")
        self.assertTrue(app.begin_button.instate(("disabled",)))
        press("space")
        self.assertIsNone(app.busy)
        click(app.trial_button)  # Do not manually move focus after entering trial.
        state("ready")
        self.assertEqual(app.stop_button.cget("text"), "停止试练 [Esc]")
        self.assertEqual(app.begin_button.cget("text"), "开始本次 [Space]")
        press("space")
        state("recording")
        self.assertEqual(app.end_button.cget("text"), "结束本次 [Space]")
        self.pump(lambda: len(app.session.recording) >= 75)
        press("space")
        self.pump(lambda: app.manual_state == "preview" and app.last_trial)
        self.assertEqual(app.retry_button.cget("text"), "重录 [R]")
        press("r")
        state("ready")
        click(app.begin_button)
        state("recording")
        self.pump(lambda: len(app.session.recording) >= 75)
        click(app.end_button)
        self.pump(lambda: app.manual_state == "preview" and app.last_trial)
        press("Escape")
        self.pump(lambda: app.busy is None and app.trial_button.instate(("!disabled",)))
        self.assertEqual(app.phase.get(), "试练已停止")
        click(app.trial_button)
        state("ready")
        click(app.stop_button)
        self.pump(lambda: app.busy is None)
        directory = app.sample_directory(app.directory.get())
        self.assertEqual([row["status"] for row in load_attempts(directory, 0)], ["saved"])

    def test_simulated_legacy_training_shows_sample_status_and_mode_limit(self):
        app = self.app
        default = self.tmp / "original"
        defaults(default)
        self.enterContext(patch("console.training.training_recipe.DEFAULT_ORIGINAL_DIR", default))
        app.global_check.invoke()
        self.ready()
        self.page("手势训练")
        app.train_tabs[1].invoke()
        directory = app.sample_directory(app.directory.get())
        for index in range(5):
            personal(directory, number=index)
        app.target.set("6")
        app.refresh_button.invoke()
        self.pump(lambda: "手势 0 已采纳 5/6 条" in app.readiness.get())
        self.assertTrue(app.train_button.instate(("disabled",)))
        app.target.set("5")
        app.refresh_button.invoke()
        self.pump(lambda: "13 类已覆盖" in app.readiness.get())
        self.assertIn("请切换实机模式", app.readiness.get())
        self.assertTrue(app.train_button.instate(("disabled",)))

    def test_long_capture_explicit_adoption_demo_trial_and_template_readback(self):
        app = self.app
        self.panel.scenario.set(SCENARIOS["new_ip"])
        self.panel.load_button.invoke()
        app.global_check.invoke()
        self.ready()
        original = app.host.get()
        self.page("手势训练")
        app.train_tabs[0].invoke()
        app.seconds.set("5")
        app.capture_buttons[12].invoke()
        self.pump(lambda: app.manual_state == "ready" and app.session)
        app.begin_button.invoke()
        self.pump(lambda: app.session and len(app.session.recording) >= 405)
        app.end_button.invoke()
        self.pump(lambda: app.manual_state == "preview" and app.save_button.instate(("!disabled",)))
        directory = Path(app.directory.get())
        self.assertEqual(load_attempts(directory, 12)[-1]["status"], "preview")
        self.assertFalse((directory / "12.csv").exists())
        app.trace.wave.focus_force()
        self.root.update()
        app.trace.wave.event_generate("<KeyPress-a>", time=100)
        app.trace.wave.event_generate("<KeyRelease-a>", time=102)
        self.pump(lambda: app.statuses[12].count == 1 and app.manual_state == "ready")
        saved = load_attempts(directory, 12)[-1]
        self.assertEqual(saved["status"], "saved")
        self.assertGreater(saved["duration_ms"], 4000)
        self.pump(lambda: not app.critical and app.task_cancel.instate(("!disabled",)))
        app.task_cancel.invoke()
        self.pump(lambda: app.busy is None)

        app.train_tabs[2].invoke()
        self.pump(lambda: app.trial_button.instate(("!disabled",)))
        app.actual_template_example.invoke()
        self.assertIn("实际 Alpha 模板匹配 · 独立合成样例", app.trial_info.get())
        self.assertIn("手势 12 100.00 分", app.trial_info.get())
        app.trial_button.invoke()
        self.pump(lambda: app.manual_state == "ready" and app.session or app.busy is None)
        self.assertEqual(app.manual_state, "ready", app.feedback.get())
        app.begin_button.invoke()
        self.pump(lambda: app.session and len(app.session.recording) >= 478)
        app.end_button.invoke()
        self.pump(lambda: app.last_trial and app.last_trial.get("diagnostic_status") == "complete")
        self.assertTrue(app.last_trial["model"]["simulated"])
        self.assertEqual(app.last_trial["automatic"]["status"], "single")
        self.assertIn("预设演示", app.phase.get())
        self.pump(lambda: not app.critical and app.task_cancel.instate(("!disabled",)))
        app.task_cancel.invoke()
        self.pump(lambda: app.busy is None)

        self.page("模型与固件")
        app.demo_templates.invoke()
        self.pump(lambda: "同步并重启回读通过" in app.job_detail.get())
        self.ready()
        self.assertNotEqual(app.host.get(), original)
        self.assertEqual(app.current_caps["simulation_template"]["slots"], [12])
        self.assertEqual(app.current_caps["capture_max_motion_ms"], 5000)
        self.assertEqual(app.current_caps["inference_max_motion_ms"], 5000)
        self.assertEqual(app.device_access.writes["template_installs"], 1)
        self.assertIn("设备活动模拟模板", app.template_readback.get())

    def test_home_with_hidden_hotspot_and_read_only_local_image(self):
        app = self.app
        self.panel.scenario.set(SCENARIOS["hidden_hotspot"])
        self.panel.load_button.invoke()
        app.global_check.invoke()
        self.ready()
        self.page("模型与固件")
        original = app.host.get()
        image = self.tmp / "固件 样例.bin"
        original_bytes = app_image()
        image.write_bytes(original_bytes)
        self.select_image(image)
        self.pump(lambda: app.prepared and not app._device_job_active)
        self.assertIn("模拟家庭 Wi-Fi", app.install_info.get())
        app.install_button.invoke()
        self.pump(lambda: app.pending and app.pending["stage"] == "verified")
        self.assertEqual(app.host.get(), original)
        self.assertEqual(app.last_verification["firmware"], "5.0-alpha-local-image")
        self.assertEqual(app.device_access.describe(original)["network"], "sta")
        self.assertFalse(app.device_access.describe(original)["hotspot_visible"])
        self.assertEqual(image.read_bytes(), original_bytes)
        self.assertEqual(app.device_access.writes["firmware_uploads"], 1)

    def test_long_sample_cannot_be_adopted_after_recording_limit(self):
        app = self.app
        app.global_check.invoke()
        self.ready()
        self.page("手势训练")
        app.train_tabs[0].invoke()
        app.seconds.set("1")
        app.capture_buttons[12].invoke()
        self.pump(lambda: app.manual_state == "ready" and app.session)
        app.begin_button.invoke()
        self.pump(lambda: app.manual_state == "preview" and app.preview)
        self.assertEqual(app.preview["status"], "rejected")
        self.assertIn("1 秒上限内尚未结束", app.preview["reason"])
        self.assertTrue(app.save_button.instate(("disabled",)))
        self.assertFalse((Path(app.directory.get()) / "12.csv").exists())
        self.pump(lambda: not app.critical and app.task_cancel.instate(("!disabled",)))
        app.task_cancel.invoke()
        self.pump(lambda: app.busy is None)

    def test_legacy_page_explains_hidden_hotspot_then_upgrades_from_visible_hotspot(self):
        app = self.app
        self.panel.scenario.set(SCENARIOS["legacy"])
        self.panel.load_button.invoke()
        self.panel.hotspot_visible.set(False)
        self.panel.apply_button.invoke()
        self.pump(lambda: app.checked_session and app.checked_session.device_id and not app._device_job_active)
        self.page("模型与固件")
        app.demo_upgrade.invoke()
        self.pump(lambda: "热点不可见" in app.task_text.get() and not app._device_job_active)
        self.assertIsNone(app.prepared)
        self.assertEqual(app.device_access.writes["firmware_uploads"], 0)

        self.panel.hotspot_visible.set(True)
        self.panel.network.set("ap")
        self.panel.apply_button.invoke()
        self.pump(lambda: app.checked_session and app.checked_session.device_id and not app._device_job_active)
        app.demo_upgrade.invoke()
        self.pump(lambda: app.prepared and not app._device_job_active)
        self.assertIn("模拟专用热点", app.install_info.get())
        app.install_button.invoke()
        self.pump(lambda: app.pending and app.pending["stage"] == "verified")
        self.assertEqual(app.device_access.writes["firmware_uploads"], 1)
