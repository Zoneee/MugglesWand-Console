"""Binding saves through the desktop editor and an isolated simulated device."""

from copy import deepcopy
from unittest.mock import patch

from console.bindings.effects import FUNCTIONS, LIGHTS
from console.device.device_client import DeviceError
from tests.fixtures.center import CenterFixture


BINDINGS = "/api/gesture-bindings"


class BindingSaveTests(CenterFixture):
    def setUp(self):
        super().setUp()
        app = self.app
        app.device_mode_button.invoke()
        app.find_button.invoke()
        self.pump(lambda: app.linked and app.draft and app.runtime.info and not app._device_job_active
                  and not app.want_bindings and not app._check_state_pending)
        app.nav_buttons["手势与效果"].invoke()
        self.access = app.device_access
        self.wand = self.access.devices[self.access.host]
        self.button = app.bindings_save_button

    def edit(self, i, name):
        app = self.app
        app.binding_tree.selection_set(str(i))
        self.pump(lambda: int(app.binding_gesture.get()) == i)
        app.binding_function.set(FUNCTIONS["ha"])
        app.binding_parameter.set(name)
        app.binding_light.set(LIGHTS["lumos"])
        app.binding_controls[1].event_generate("<<ComboboxSelected>>")
        self.pump()

    def save(self, confirmation=None):
        with patch.object(self.app, "report", side_effect=confirmation, return_value=True) as report:
            self.button.invoke()
            self.pump(lambda: not self.app._device_job_active)
        report.assert_called_once()

    def assert_blocked(self, message):
        self.app._refresh_device_controls()
        self.assertTrue(self.button.instate(["disabled"]))
        self.assertIn(message, self.button.disabled_reason)
        self.assertEqual(self.app.binding_save_hint.get(), self.button.disabled_reason)

    def test_state_explains_invalid_unmodified_stale_busy_and_offline(self):
        app = self.app
        self.assert_blocked("没有待保存")
        self.edit(0, "")
        self.assertIn("1 项", self.button.cget("text"))
        self.assert_blocked("手势 0 · HA 事件名")
        self.edit(0, "fixture_0")
        self.assertTrue(self.button.instate(["!disabled"]))
        with patch.object(app, "_runtime_blocked", return_value=True):
            self.assert_blocked("设备正忙")
        app._binding_blocked = True
        self.assert_blocked("重新读取绑定")
        app.bindings_read_button.invoke()
        self.pump(lambda: not app._device_job_active and not app._binding_blocked)
        app.draft.conflicts.add(0)
        self.assert_blocked("绑定存在冲突")
        app.mark_offline("fixture")
        self.assert_blocked("魔杖未连接")
        self.assertIn(0, app.draft.edits)
        self.assertEqual(self.access.writes[BINDINGS], 0)

    def test_one_then_ten_save_readback_preserves_other_gestures_and_preview_is_read_only(self):
        app = self.app
        original = deepcopy(self.wand.bindings)
        self.edit(0, "fixture_first")
        with patch("console.ui.dialogs.feedback_modal.confirm",
                   side_effect=lambda _root, _title, _message, result, **_: result(True)):
            app.preview_device.invoke()
            self.pump(lambda: not app._device_job_active)
        self.assertEqual(self.access.writes["/api/gestures/preview"], 1)
        self.assertEqual(self.access.writes[BINDINGS], 0)
        self.assertEqual(self.wand.bindings, original)

        def duplicate(*_args, **_kwargs):
            self.button.invoke()
            app._save_bindings()
            return True

        self.save(duplicate)
        self.assertEqual(self.access.writes[BINDINGS], 1)
        self.assertFalse(app.draft.edits)
        self.assertEqual(self.wand.bindings[1:], original[1:])
        self.assertEqual(app.draft.base["bindings"], self.wand.bindings)

        for i in range(1, 11):
            self.edit(i, f"fixture_{i}")
        self.assertIn("10 项", self.button.cget("text"))
        self.pump(lambda: self.button.instate(["!disabled"]))
        self.save()
        self.assertEqual(self.access.writes[BINDINGS], 2)
        self.assertEqual(app.draft.base["bindings"], self.wand.bindings)
        self.assertFalse(app.draft.edits)
        self.assertEqual(self.wand.bindings[0]["function"]["parameter"], "fixture_first")
        self.assertEqual(self.wand.bindings[11:], original[11:])
        for i in range(1, 11):
            self.assertEqual(self.wand.bindings[i]["function"]["parameter"], f"fixture_{i}")
        self.assertEqual(self.fake.calls, [])

    def test_same_version_different_table_does_not_overwrite_another_gesture(self):
        app = self.app
        self.edit(0, "fixture_edit")
        remote = self.wand.bindings[1]
        remote["enabled"] = False
        self.save()
        self.assertEqual(self.access.writes[BINDINGS], 0)
        self.assertFalse(self.wand.bindings[1]["enabled"])
        self.assertFalse(app.draft.base["bindings"][1]["enabled"])
        self.assertEqual(app.draft.row(0)["function"]["parameter"], "fixture_edit")

    def test_changed_device_boot_never_submits_confirmed_payload(self):
        self.edit(0, "fixture_boot")
        def reboot(*_args, **_kwargs):
            self.wand.boot += 1
            return True
        self.save(reboot)
        self.assertEqual(self.access.writes[BINDINGS], 0)
        self.assertIn("重启", self.app.effects_status.get())
        self.assertIn(0, self.app.draft.edits)

    def test_lost_write_and_readback_retains_draft_without_retransmission(self):
        app = self.app
        self.edit(0, "fixture_uncertain")
        exchange = self.access.exchange
        def drop_reply_and_readback(host, method, path, payload):
            if path == BINDINGS and method == "PUT":
                exchange(host, method, path, payload)
                raise DeviceError("fixture lost acknowledgment")
            if path == BINDINGS and self.access.writes[BINDINGS]:
                raise DeviceError("fixture lost readback")
            return exchange(host, method, path, payload)
        with patch.object(self.access, "exchange", side_effect=drop_reply_and_readback):
            self.save()
            self.assert_blocked("上次写入结果未知")
            self.button.invoke()
            app._save_bindings()
            self.assertEqual(self.access.writes[BINDINGS], 1)
            self.assertIn(0, app.draft.edits)
        app.bindings_read_button.invoke()
        self.pump(lambda: not app._device_job_active and not app.draft.uncertain)
        self.assertFalse(app.draft.edits)
        self.assertEqual(app.draft.base["bindings"], self.wand.bindings)
        self.assertEqual(self.access.writes[BINDINGS], 1)

    def test_partial_readback_keeps_only_unconfirmed_edit_without_retry(self):
        app = self.app
        self.edit(0, "fixture_applied")
        self.edit(1, "fixture_still_pending")
        original = deepcopy(self.wand.bindings)
        exchange = self.access.exchange

        def partial_write(host, method, path, payload):
            if path == BINDINGS and method == "PUT":
                payload = deepcopy(payload)
                payload["bindings"][1] = original[1]
            return exchange(host, method, path, payload)

        with patch.object(self.access, "exchange", side_effect=partial_write):
            self.save()
        self.assertEqual(self.access.writes[BINDINGS], 1)
        self.assertEqual(set(app.draft.edits), {1})
        self.assertEqual(app.draft.row(1)["function"]["parameter"], "fixture_still_pending")
        self.assertEqual(app.draft.base["bindings"], self.wand.bindings)
        self.assertEqual(self.wand.bindings[1:], original[1:])

    def test_connection_without_binding_management_explains_unavailable_save(self):
        app = self.app
        app._reset_simulation("legacy", preserve=True)
        app.global_check.invoke()
        self.pump(lambda: app.checked_session and not app._device_job_active)
        self.assert_blocked("未核实绑定管理能力")
        self.assertEqual(self.access.writes[BINDINGS], 0)
