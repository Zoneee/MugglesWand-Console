"""4.4 product flows with a memory-only wand, temporary stores and real Tk."""

from tests.fixtures.center import CenterFixture
from tests.fixtures.device import Sim44
from pathlib import Path
from copy import deepcopy
import json
import tempfile
import unittest
from unittest.mock import patch

from tests.fixtures.device import ID
from console.bindings import binding_drafts as bd
from console.build_info import BuildInfo, get_build_info
from console.ui.pages.control_center import PAGES
from console.device.device_client import DeviceError
from console.device import center_device as dev
from console.diagnostics import runtime_log


class EditorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.dev = Sim44()
        self.d = bd.Draft(self.folder, ID)
        self.d.reconcile(self.dev.bindings(), [])

    def edit(self, n=2):
        row = deepcopy(self.d.row(n))
        row["function"]["parameter"] = "draft"
        self.d.edit(n, row)

    def test_independent_changes_and_conflict(self):
        self.edit()
        self.d.persist()
        restored = bd.Draft(self.folder, ID)
        b = self.dev.bindings()
        b["revision"] += 1
        b["bindings"][1]["enabled"] = False
        restored.reconcile(b, [])
        self.assertFalse(restored.conflicts)
        self.assertFalse(restored.row(1)["enabled"])
        self.assertEqual(restored.row(2)["function"]["parameter"], "draft")
        b["bindings"][2]["function"]["parameter"] = "another"
        restored.reconcile(b, [])
        self.assertEqual(restored.conflicts, {2})
        with self.assertRaisesRegex(ValueError, "冲突"):
            restored.table()
        self.assertIsNone(bd.Draft(self.folder, "012345abcdef").base)

    def test_invalid_raw_survives_restart(self):
        self.d.edit(4, None, {"colors": "#ff"}, "颜色无效")
        self.d.persist()
        copy = bd.Draft(self.folder, ID)
        self.assertEqual(copy.edits[4]["raw"]["colors"], "#ff")
        with self.assertRaisesRegex(ValueError, "颜色无效"):
            copy.payload()

    def test_asset_needs_id_and_digest(self):
        r = deepcopy(self.d.row(2))
        r["light"] = dict(type="pov", params=dict(asset_id="custom.x", brightness=64, reverse=False))
        self.d.edit(2, r, digest="1" * 64)
        for assets in ([], [dict(id="custom.x", sha256="2" * 64)]):
            self.d.reconcile(self.dev.bindings(), assets)
            with self.assertRaisesRegex(ValueError, "安装光绘"):
                self.d.table()
        self.d.reconcile(self.dev.bindings(), [dict(id="custom.x", sha256="1" * 64)])
        self.assertEqual(self.d.table()["bindings"][2], r)

    def test_lost_response_reconciled_once(self):
        self.edit()
        self.dev.failure_mode = "lost_ack"
        self.assertEqual(bd.commit(self.dev, ID, self.d.payload(), None)[0], "saved")
        self.assertEqual(len(self.dev.writes), 1)

    def test_uncertain_and_wrong_return_preserve_drafts(self):
        self.edit()
        for mode in ("offline", "wrong_row"):
            self.dev.failure_mode = mode
            self.assertEqual(bd.commit(self.dev, ID, self.d.payload(), None)[0], "unknown")
            self.assertIn(2, self.d.edits)
        self.assertEqual(len(self.dev.writes), 1)

    def test_stale_busy_reused_ip_and_clobber_prevented(self):
        self.edit()
        self.dev.current_bindings["revision"] += 1
        self.assertEqual(bd.commit(self.dev, ID, self.d.payload(), None)[0], "conflict")
        for mode in ("capture", "trial", "pov", "mouse", "knob", "ota", "view"):
            self.dev.current_state["actual_mode"] = mode
            with self.assertRaises(DeviceError):
                bd.commit(self.dev, ID, self.d.payload(), None)
        with self.assertRaises(DeviceError):
            bd.commit(self.dev, "000000123456", self.d.payload(), None)
        self.assertFalse(self.dev.writes)

    def test_disabled_all_and_functions(self):
        for n in range(13):
            r = deepcopy(self.d.row(n))
            r["enabled"] = False
            self.d.edit(n, r)
        with self.assertRaisesRegex(ValueError, "至少"):
            self.d.table()
        for fn, arg in (("espnow", "256"), ("ble_keyboard", "[ctrl+"), ("ha", "White Space")):
            r["function"] = dict(type=fn, parameter=arg)
            with self.assertRaises(ValueError):
                bd.validate_row(r)

    def test_key_sequence_guards(self):
        for sequence in (
            "[win+x](,200),[alt+u],[alt+s]",
            "playpause",
            "f5(50,200)",
            "a,,,b",
            "[ctrl+shift+left]",
        ):
            bd.validate_keys(sequence)
        for sequence in ("notakey", "[ctrl+alt+]", "[a+b]", "[ctrl+next]", "f2(20,20000)", "a,,b"):
            with self.assertRaises(ValueError):
                bd.validate_keys(sequence)

    def test_services_and_config(self):
        self.assertFalse(dev.action(self.dev, ID, 42, "ble", False)["ble"])
        with self.assertRaisesRegex(DeviceError, "信道"):
            dev.action(self.dev, ID, 42, "espnow", True)
        with self.assertRaises(DeviceError):
            dev.managed_read(self.dev, ID, "config", 43)
        c = deepcopy(self.dev.cfg)
        self.assertEqual(dev.save_config(self.dev, c, {"ble": "new"})["ble"], "new")
        with self.assertRaises(DeviceError):
            dev.save_config(self.dev, c, {"ble": "old"})
        self.assertEqual(self.dev.cfg["ble"], "new")

    def test_timeline_does_not_mix_boot_cycles(self):
        _, rows = runtime_log.read_batch(self.dev, ID, ("", 0, 0))
        fail = dict(rows[0], category="function", code="function_failed", level="error")
        light = dict(rows[1], category="light", code="completed")
        groups = dev.group_events([fail, light, dict(light, boot_id=43), dict(light, trigger_id=0)])
        self.assertEqual(len(groups), 2)
        self.assertIn("部分成功", dev.describe_group(next(iter(groups.values())))[-1])

class AppTests(CenterFixture):


    def test_seven_pages_offline_no_requests(self):
        a = self.app
        self.assertEqual(a.page_name.get(), "魔杖总览")
        self.assertEqual(len(a.notebook.tabs()), 7)
        with patch("console.ui.pages.upgrade.flow.inventory", return_value=[]):
            for page in PAGES:
                a.go(page)
                self.pump()
        self.assertFalse(self.fake.calls)
        self.assertEqual(a.page_name.get(), "魔杖设置")

    def test_checks_keep_capture_only_and_pin_the_same_address(self):
        from console.device.session import DeviceSession, Features, report_for

        a = self.app
        session = DeviceSession(host=a.host.get(), device_id=ID, firmware="capture_legacy",
                                features=Features(web=True, capture=True))
        report = report_for("仅采集通过", mode="normal")
        report.update(web=True, capture=True, capabilities={"device_id": ID}, session=session)
        changed = report_for("地址已更换", identity_changed=True)
        with patch("console.device.probe.check_wand", side_effect=[report, changed, changed]) as check:
            a._check()
            self.pump(lambda: a.checked_session == session and not a._device_job_active)
            self.assertFalse(a.linked)
            self.assertEqual(a._motion_problem(), "")
            self.assertEqual(a.pinned_device_id, ID)
            a._check()
            self.pump(lambda: a.checked_session == changed["session"] and not a._device_job_active)
            self.assertIsNone(a.capabilities)
            a._check()
            self.pump(lambda: not a._device_job_active)
            self.assertEqual([call.kwargs["expected_id"] for call in check.call_args_list],
                             [None, ID, ID])
        a.host.set("192.0.2.42")
        self.assertEqual(a.pinned_device_id, "")

    def test_last_edit_and_switch_and_save(self):
        a = self.app
        self.read()
        a.go("手势与效果")
        self.pump()
        a.binding_parameter.set("first")
        a.binding_tree.selection_set("2")
        self.pump()
        a.binding_tree.selection_set("0")
        self.pump()
        self.assertEqual(a.binding_parameter.get(), "first")
        a.binding_parameter.set("second")
        a.report = lambda *args, **kwargs: True
        a._save_bindings()
        self.pump(lambda: not a._device_job_active)
        self.assertEqual(self.fake.writes[0]["bindings"][0]["function"]["parameter"], "second")
        self.assertFalse(a.draft.edits)
        self.assertFalse(self.fake.sim.actions)

    def test_preview_independent_of_invalid_draft(self):
        a = self.app
        self.read()
        a.binding_parameter.set("bad parameter")
        self.pump()
        self.assertTrue(a.preview_device.instate(["disabled"]))
        self.assertTrue(a.play_saved.instate(["!disabled"]))
        with patch("console.ui.dialogs.feedback_modal.confirm",
                   side_effect=lambda _root, _title, _message, result, **_: result(True)):
            a.play_saved.invoke()
            self.pump(lambda: not a._device_job_active)
            a.binding_parameter.set("updated")
            a.preview_device.invoke()
            self.pump(lambda: not a._device_job_active)
        self.assertEqual(
            [p for p, _ in self.fake.sim.actions], ["/api/gestures/trigger", "/api/gestures/preview"]
        )
        self.assertEqual(self.fake.sim.actions[-1][1]["binding"]["function"]["parameter"], "updated")
        self.assertFalse(self.fake.writes)

    def test_restore_original_row_after_install_and_address_change(self):
        a = self.app
        self.read()
        a.go("手势与效果")
        a.binding_tree.selection_set("2")
        self.pump()
        a.binding_parameter.set("retain_me")
        a.host.set("192.0.2.9")
        a.restore_selection = (ID, 2)
        self.read()
        self.assertEqual(a.binding_gesture.get(), "2")
        self.assertEqual(a.binding_parameter.get(), "retain_me")
        self.assertFalse(a.draft.conflicts)

    def test_real_training_flow_uses_distinct_sections(self):
        a = self.app
        a.go("手势训练")
        self.pump()
        for tab, button in [
            ("模型训练", a.train_button),
            ("识别试练", a.trial_button),
            ("手势采集", a.capture_buttons[0]),
        ]:
            a._train_tab(tab)
            self.pump()
            self.assertTrue(button.winfo_viewable())
        self.assertEqual(len(a.source_table.get_children()), 13)

    def test_state_updates_and_stale_worker_cannot_cross_devices(self):
        a = self.app
        self.read()
        gen = a._device_generation
        ticket = a.status_ticket
        snap = dev.snapshot(self.fake, ID)
        snap["state"].update(actual_mode="capture", recognition_running=False, session_id="test")
        a._receive(("status", gen, ticket, snap))
        self.assertIn("采集", a.headline.get())
        self.assertTrue(a._mode_problem())
        a.host.set("192.0.2.33")
        a._receive(("status", gen, ticket, snap))
        self.assertFalse(a.linked)
        self.assertFalse(a._wand_id)
        self.assertFalse(a._can_perform())

    def test_same_address_replacement_blocks_actual_settings_and_binding_buttons(self):
        a = self.app
        for page, button in (("魔杖设置", a.recognition_switch), ("手势与效果", a.bindings_save_button)):
            with self.subTest(page=page):
                self.fake.caps["device_id"] = ID
                a._read_device()
                self.pump(lambda: a.linked and a.draft and not a._device_job_active)
                a.go(page)
                if page == "手势与效果":
                    a.binding_parameter.set("unsent_event")
                self.pump(lambda: button.instate(["!disabled"]))
                original_address = a.host.get()
                self.fake.caps["device_id"] = "012345abcdef"
                self.fake.calls.clear()
                with (patch.object(a, "report", return_value=True),
                      patch.object(self.fake, "set_settings", wraps=self.fake.set_settings) as set_settings,
                      patch.object(self.fake, "save_binding", wraps=self.fake.save_binding) as save):
                    button.invoke()
                    self.pump(lambda: not a._device_job_active)
                set_settings.assert_not_called()
                save.assert_not_called()
                self.assertIn(("GET", "/api/capabilities"), self.fake.calls)
                self.assertFalse(self.fake.writes)
                self.assertEqual(a.host.get(), original_address)

    def test_network_export_button_preserves_boot_and_filters_private_fields(self):
        from tests.fixtures.device import history, network

        a = self.app
        a.go("运行日志")
        a.log_tabs.select(2)
        panel = a.network_panel
        self.fake.caps.update(capture_port=8081, token="private-capability")
        with (patch.object(self.fake, "network_status",
                           side_effect=lambda: dict(network(), device_id=ID,
                                                    wifi_password="private-password")),
              patch.object(self.fake, "network_events",
                           side_effect=lambda status, after: [
                               dict(row, boot_id=status["boot_id"], secret="private-event")
                               for row in history() if row["seq"] > after])):
            panel.history_button.invoke()
            self.pump(lambda: not a._device_job_active and len(panel.tree.get_children()) == 4)
        destination = self.tmp / "network-export.json"
        with patch("console.diagnostics.network_panel.filedialog.asksaveasfilename", return_value=destination):
            panel.export_button.invoke()
        content = destination.read_text(encoding="utf-8")
        self.assertNotIn("private-", content)
        result = json.loads(content)
        self.assertEqual(result["console_build"], get_build_info().as_dict())
        self.assertEqual(result["device_id"], ID)
        self.assertEqual(result["capabilities"]["capture_port"], 8081)
        self.assertEqual([row["boot_id"] for row in result["events"]], [42] * 4)

    def test_console_title_about_and_runtime_exports_share_the_build(self):
        a = self.app
        build = BuildInfo(get_build_info().version, "2027-01-01", "a" * 40)
        public_name = f"MugglesWand Console {build.version}"
        self.assertEqual(a.root.title(), public_name)
        with (patch("console.ui.pages.control_center.get_build_info", return_value=build),
              patch.object(a, "report") as show):
            about = next(widget for widget in a.root.winfo_children()[0].winfo_children()
                         if "text" in widget.keys() and widget["text"] == "关于")
            about.invoke()
        self.assertEqual(show.call_args.args[1], public_name)
        json_path, text_path = self.tmp / "runtime.json", self.tmp / "runtime.txt"
        with patch("console.diagnostics.runtime_panel.get_build_info", return_value=build):
            for path in (json_path, text_path):
                with patch("console.diagnostics.runtime_panel.filedialog.asksaveasfilename", return_value=path):
                    a.runtime.export()
        self.assertEqual(json.loads(json_path.read_bytes())["console_build"], build.as_dict())
        self.assertEqual(text_path.read_text(encoding="utf-8").splitlines()[0], f"Console：{build.display}")

    def test_management_read_and_diagnostics(self):
        a = self.app
        a._read_device()
        self.pump(lambda: a.linked and not a._device_job_active and a.draft)
        self.assertEqual(a.telemetry["battery"], 52)
        self.assertEqual(a._wand_id, ID)
        with patch("console.device.access.run_network_check", return_value=None) as run:
            a._network_check("measure")
            self.pump(lambda: not a._device_job_active)
            run.assert_called_once()
        self.assertFalse(a.network_panel.running)

    def open_network(self):
        from tests.fixtures.device import configure

        configure(self.fake)
        a = self.app
        a.go("魔杖设置")
        a.device_tabs.select(2)
        self.pump()
        a._read_device()
        self.pump(lambda: a.linked and a.draft and not a._device_job_active)
        return a

    def test_auto_read_reveal_hide_and_save_only_changes(self):
        from tests.fixtures.device import Console

        with patch.object(dev.socket, "create_connection") as connect:
            a = self.open_network()
            self.assertEqual(a.fields["wifi"].get(), "测试 Wi-Fi")
            self.assertEqual(a.fields["mqtt-port"].get(), "1883")
            self.assertIn("已设置", a.password_states["wifi-pass"].cget("text"))
            self.assertEqual(a.password_states["mqtt-pass"].cget("text"), "未设置")
            self.assertTrue(a.password_buttons["mqtt-pass"].instate(["disabled"]))
            connect.assert_not_called()
            connect.return_value = Console()
            show = a.password_buttons["wifi-pass"]
            show.invoke()
            self.pump(lambda: not a._device_job_active)
            self.assertEqual(a.password_values["wifi-pass"].get(), ' 演示"test" ')
            self.assertEqual(a.fields["wifi-pass"].get(), "")
            show.invoke()
            self.assertEqual(a.password_values["wifi-pass"].get(), "••••••••")
            connect.assert_called_once()
        a.field_values["wifi"].set("new name")
        a.field_values["mqtt-pass"].set("draft")
        with patch("tkinter.messagebox.askyesno", return_value=True):
            a.save_fields(("wifi", "wifi-pass", "ap", "ap-pass"))
            self.pump(lambda: not a._device_job_active)
        self.assertEqual(self.fake.cfg["wifi"], "new name")
        self.assertNotIn("wifi-pass", self.fake.cfg)
        self.assertEqual(a.fields["mqtt-pass"].get(), "draft")
        self.assertEqual(self.fake.calls.count(("PUT", "/api/device/config")), 1)

    def test_refresh_draft_conflict_offline_and_switch(self):
        a = self.open_network()
        a.field_values["wifi"].set("local")
        a.field_values["wifi-pass"].set("unsaved")
        self.fake.cfg.update(wifi="other", ap="fresh", revision=4)
        a.read_fields()
        self.pump(lambda: not a._device_job_active)
        self.assertEqual(a.fields["wifi"].get(), "local")
        self.assertEqual(a.fields["wifi-pass"].get(), "unsaved")
        self.assertEqual(a.fields["ap"].get(), "fresh")
        self.assertIn("已变化", a.management_note.get())
        with patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
            a.save_fields(("wifi", "wifi-pass"))
            self.assertIn("other", confirm.call_args.args[1])
            self.assertNotIn("unsaved", confirm.call_args.args[1])
        a._set_config(dict(self.fake.cfg, ap="late", revision=3))
        a._set_config(dict(self.fake.cfg, ap="late", boot_id=1))
        self.assertEqual(a.fields["ap"].get(), "fresh")
        with patch.object(dev, "read_password", return_value="example"):
            a.show_password("wifi-pass")
            self.pump(lambda: not a._device_job_active)
        a.mark_offline("断线")
        self.assertFalse(a.password_values["wifi-pass"].get())
        a._read_device()
        self.pump(lambda: a.linked and not a.want_bindings and not a._device_job_active)
        self.assertEqual(a.fields["wifi-pass"].get(), "unsaved")
        a.discard_config(("wifi", "wifi-pass"))
        self.assertEqual(a.fields["wifi"].get(), "other")
        self.assertEqual(a.fields["wifi-pass"].get(), "")
        old = a.config
        a.host.set("192.168.4.10")
        a._set_config(old)
        self.assertFalse(any(w.get() for w in a.fields.values()))

    def test_partial_config_and_console_failure_do_not_disconnect(self):
        with patch.object(dev, "read_config", side_effect=DeviceError("timeout")):
            a = self.open_network()
        self.assertTrue(a.linked)
        self.assertTrue(a.draft)
        self.assertIn("读取失败", a.management_note.get())
        a.read_fields()
        self.pump(lambda: not a._device_job_active)
        with patch.object(dev.socket, "create_connection", side_effect=TimeoutError):
            a.show_password("ap-pass")
            self.pump(lambda: not a._device_job_active)
        self.assertIn("8080", a.management_note.get())
        self.assertIn("已设置", a.password_states["ap-pass"].cget("text"))
        self.assertTrue(a.linked)
        self.assertTrue(a._config_current())

    def test_auto_check_finishes_existing_ota_once(self):
        from tests.fixtures.device import configure

        from console.firmware import upgrade_flow as flow

        a = self.app
        configure(self.fake)
        target = flow.capture_device(self.fake, ID)
        target["boot"] -= 1
        self.fake.telemetry.update(firmware="5.2.1+runtime4.4", elf_sha256="a" * 16)
        expected = {
            "elf": "a" * 64,
            "management": 1,
            "bundle": "a" * 64,
            "pov": "f" * 64,
            "seconds": 3,
            "capture": 3,
        }
        flow.atomic_json(a.pending_file, {"target": target, "stage": "received", "expected": expected})
        checked = {
            "mode": "normal",
            "capabilities": self.fake.caps,
            "web": True,
            "capture": True,
            "details": "ok",
        }
        with (
            patch("console.device.probe.check_wand", return_value=checked),
            patch.object(flow, "verification_report", wraps=flow.verification_report) as verify,
            patch.object(flow.dep, "upload_firmware") as send,
        ):
            a._check()
            self.pump(lambda: a.pending and a.pending["stage"] == "verified" and not a._device_job_active)
            saved = flow.read(a.pending_file)
            self.assertEqual(saved["verification"]["method"], "short")
            self.assertTrue(saved["verification"]["checked_at"])
            self.assertEqual(len(saved["checks"]), 9)
            self.assertIn("核验通过", a.job_detail.get())
            self.assertEqual(a.fields["ap"].get(), "my wand")
            self.assertEqual(self.fake.calls.count(("GET", "/api/device/config")), 1)
            a._check()
            self.pump(lambda: not any((a._device_job_active, a.want_bindings, a.want_verify, a._check_state_pending)))
            verify.assert_called_once()
            send.assert_not_called()
            self.assertFalse([m for m, _ in self.fake.calls if m != "GET"])
        with patch.object(a, "report") as report:
            a.show_verification()
            self.assertIn("16 / 64", report.call_args.args[1])

    def test_switch_tab_during_password_read_and_reboot(self):
        a = self.open_network()
        with patch.object(dev, "read_password", return_value="late"):
            a.show_password("wifi-pass")
            a.device_tabs.select(3)
            self.pump(lambda: not a._device_job_active)
        self.assertIsNone(a.revealed_password)
        self.assertEqual(a.password_values["wifi-pass"].get(), "••••••••")
        a.field_values["mqtt-user"].set("local")
        self.fake.cfg.update(boot_id=45, revision=1, wifi="after reboot", wifi_password_set=False)
        self.fake.current_state["network"]["boot_id"] = self.fake.telemetry["boot_id"] = 45
        a.next_status = 0
        self.pump(lambda: a.config_session == (ID, 45) and not a.want_bindings and not a._device_job_active)
        self.assertEqual(a.fields["wifi"].get(), "after reboot")
        self.assertEqual(a.password_states["wifi-pass"].cget("text"), "未设置")
        self.assertEqual(a.fields["mqtt-user"].get(), "local")
        self.assertIn("mqtt-user", a.config_conflicts)

    def test_failed_save_blocks_resend_until_reloaded(self):
        a = self.open_network()
        self.fake.cfg.update(wifi="web", revision=4)
        a.field_values["wifi"].set("my edit")
        with patch("tkinter.messagebox.askyesno", return_value=True):
            a.save_fields(("wifi", "wifi-pass"))
            self.pump(lambda: not a._device_job_active)
        self.assertFalse(a._config_current())
        self.assertTrue(a.linked)
        self.assertEqual(a.fields["wifi"].get(), "my edit")
        self.assertFalse([m for m, _ in self.fake.calls if m != "GET"])
        a.read_fields()
        self.pump(lambda: not a._device_job_active)
        self.assertTrue(a._config_current())
        self.assertIn("wifi", a.config_conflicts)

    def test_home_controls_special_mode_and_training(self):
        a = self.app
        self.read()
        a.background = "训练"
        a.snapshot_ready = True
        a._refresh_device_controls()
        self.assertTrue(a.home_play[2].instate(["!disabled"]))
        self.assertTrue(a.global_stop.instate(["!disabled"]))
        self.assertTrue(a.find_button.instate(["!disabled"]))
        a._device_state["actual_mode"] = "pov"
        a._refresh_device_controls()
        self.assertTrue(a.home_play[2].instate(["disabled"]))
        self.assertTrue(a.global_stop.instate(["!disabled"]))
        a.background = None

    def test_invalid_color_same_device_and_reopen(self):
        a = self.app
        self.read()
        a.binding_light.set("昏昏倒地")
        a._effect_changed()
        a.effect_values["colors"].set("#a")
        a.binding_tree.selection_set("3")
        self.pump()
        a.binding_tree.selection_set("0")
        self.pump()
        self.assertEqual(a.effect_values["colors"].get(), "#a")
        a._persist()
        self.assertEqual(bd.Draft(a.drafts, ID).edits[0]["raw"]["colors"], "#a")
        a.effect_values["colors"].set("#abcdef")
        self.assertFalse(a.draft.problem(0))
        a._undo()
        self.assertFalse(a.draft.edits)

    def test_library_not_tied_to_capture_directory(self):
        a = self.app
        self.read()
        paths = a._pov_path(), a._presets_path()
        a.directory.set(str(self.tmp / "other"))
        self.assertEqual(paths, (a._pov_path(), a._presets_path()))
        a.choose = lambda title, items, apply: apply(2)
        a.light_tabs.select(0)
        a.use_effect()
        self.pump()
        self.assertEqual(a.draft.row(2)["light"]["type"], "lumos")
        self.assertEqual(a._saved_rows[2]["light"]["type"], "none")

    def test_visibility_and_local_only_assets(self):
        a = self.app
        self.read()
        from console.bindings import pov_library as pov

        item = pov.make_text_asset("ABC")
        a._save_local_library(pov.add_asset(a._pov_library, item), item["id"])
        a.light_tabs.select(1)
        self.pump()
        a.choose = lambda title, items, apply: apply(2)
        a.use_effect()
        self.pump()
        self.assertTrue(a.draft.missing(2))
        self.assertTrue(a.preview_device.instate(["disabled"]))
        for size in ("1150x850", "1440x980"):
            self.root.geometry(size + "+10000+10000")
            self.pump()
            for widget in (
                a.preview_device,
                a.install_asset,
                a.discard_row,
                a.binding_pov_preview.play_button,
                *a.trigger_buttons,
            ):
                self.assertTrue(widget.winfo_viewable(), str(widget))
                self.assertLessEqual(
                    widget.winfo_y() + widget.winfo_height(), widget.master.winfo_height() + 1, str(widget)
                )
        self.assertFalse(self.fake.sim.actions)
