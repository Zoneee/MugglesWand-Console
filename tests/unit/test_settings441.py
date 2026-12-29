"""The command transport is always simulated. No real device or user data."""

import unittest
from copy import deepcopy
from unittest.mock import patch

from tests.gui.test_control_center import ID, Sim44

from console.device import center_device as dev
from console.device.device_client import DeviceError


def configure(client):
    client.host = "example.invalid"
    client.cfg.update(
        {
            "wifi": "测试 Wi-Fi",
            "ap": "my wand",
            "mqtt": "",
            "mqtt-port": 1883,
            "mqtt-user": "",
            "wifi_password_set": True,
            "ap_password_set": True,
            "mqtt_password_set": False,
        }
    )


REPLY = (
    '  WiFi PASS: "before"\n[Net] open\nDevice config:\r\n'
    '  BLE name : "Studio"\n  AP SSID  : "my wand"\n  AP PASS  : "ap test 123"\n'
    '[Net] another event\n  WiFi SSID: "测试 Wi-Fi"\n  WiFi PASS: " 演示"test" "\n'
    '  Cached channel: 11\n  MQTT host: ""\n  MQTT port: 1883\n  MQTT user: ""\n'
    '  MQTT pass: ""\nNote: changes take effect after reboot.\r\n'
).encode()


class Console:
    def __init__(self, reply=REPLY):
        self.chunks = iter(bytes([c]) for c in reply)
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def sendall(self, value):
        self.sent.append(value)

    def settimeout(self, seconds):
        pass

    def recv(self, size):
        return next(self.chunks, b"")


class ConfigReadTests(unittest.TestCase):
    def setUp(self):
        self.client = Sim44()
        configure(self.client)
        self.config = deepcopy(self.client.cfg)

    def test_fragmented_utf8_inner_quotes_and_one_explicit_command(self):
        for key, password in (("wifi-pass", ' 演示"test" '), ("ap-pass", "ap test 123")):
            console = Console()
            with patch.object(dev.socket, "create_connection", return_value=console) as connect:
                self.assertEqual(dev.read_password(self.client, self.config, key), password)
            connect.assert_called_once_with(("example.invalid", 8080), timeout=4)
            self.assertEqual(console.sent, [b"config list\n"])
        self.assertTrue(all(m == "GET" for m, _ in self.client.calls))
        self.assertEqual(self.config, self.client.cfg)

    def test_missing_and_ambiguous_console_replies_never_show_partial_data(self):
        for reply in (
            REPLY[:-10],
            REPLY.replace(b"Studio", b"other"),
            REPLY.replace(b"Studio", b"\xff"),
            REPLY.replace(b"  BLE name", b"Device config:\n  BLE name"),
            REPLY.replace(b"  BLE name", b'  WiFi PASS: "duplicate"\n  BLE name'),
            REPLY.replace(b"  MQTT pass", b"  missing"),
        ):
            with (
                self.subTest(reply_size=len(reply)),
                patch.object(dev.socket, "create_connection", return_value=Console(reply)),
                self.assertRaises(DeviceError) as error,
            ):
                dev.read_password(self.client, self.config, "wifi-pass")
            self.assertNotIn("演示", str(error.exception))

    def test_revision_boot_identity_guards_before_and_after(self):
        for changed in ({"boot_id": 888}, {"device_id": "abcabcabcabc"}, {"revision": 4}):
            with patch.object(dev.socket, "create_connection") as connect:
                self.client.cfg = dict(self.config, **changed)
                with self.assertRaises(DeviceError):
                    dev.read_password(self.client, self.config, "ap-pass")
                connect.assert_not_called()
            with (
                patch.object(self.client, "request", side_effect=[self.config, dict(self.config, **changed)]),
                patch.object(dev.socket, "create_connection", return_value=Console()),
                self.assertRaises(DeviceError),
            ):
                dev.read_password(self.client, self.config, "ap-pass")

    def test_unconfigured_or_unsupported_never_starts_terminal(self):
        with patch.object(dev.socket, "create_connection") as connect:
            for key in ("mqtt-pass", "wifi"):
                with self.assertRaises(DeviceError):
                    dev.read_password(self.client, self.config, key)
            self.client.caps.pop("management_version")
            self.assertNotIn("config", dev.snapshot(self.client, ID))
            connect.assert_not_called()

    def test_mqtt_secret_is_not_confused_with_wireless_passwords(self):
        self.client.cfg["mqtt_password_set"] = True
        console = Console(REPLY.replace(b'MQTT pass: ""', b'MQTT pass: "msg demo"'))
        with patch.object(dev.socket, "create_connection", return_value=console):
            self.assertEqual(dev.read_password(self.client, self.client.cfg, "mqtt-pass"), "msg demo")

    def test_telemetry_unavailable_keeps_valid_configuration(self):
        with patch.object(dev, "managed_read", side_effect=[DeviceError("busy"), self.client.cfg]):
            snap = dev.snapshot(self.client, ID, True)
        self.assertEqual(snap["telemetry_error"], "busy")
        self.assertEqual(snap["config"], self.config)

    def test_session_polling_and_reboot(self):
        with patch.object(dev.socket, "create_connection") as connect:
            self.client.cfg["wifi-pass"] = "unused"
            self.client.caps["network_version"] = 1
            with patch.object(
                self.client,
                "network_status",
                return_value={"mode": "ap", "boot_id": 42, "device_id": ID, "channel": 11},
            ):
                first = dev.snapshot(self.client, ID, True)
                self.assertEqual(first["state"]["network"]["channel"], 11)
                self.assertEqual(first["config"], self.config)
                self.assertNotIn("config", dev.snapshot(self.client, ID, config_session=(ID, 42)))
            self.client.caps.pop("network_version")
            self.client.current_state["network"]["boot_id"] = 43
            self.client.cfg["boot_id"] = self.client.telemetry["boot_id"] = 43
            self.assertIn("config", dev.snapshot(self.client, ID, config_session=(ID, 42)))
            self.assertEqual(self.client.calls.count(("GET", "/api/device/config")), 2)
            connect.assert_not_called()

    def test_skips_empty_password_and_rejects_mixed_state(self):
        dev.save_config(self.client, self.config, {"wifi-pass": "", "wifi": "changed"})
        self.assertEqual(self.client.calls.count(("PUT", "/api/device/config")), 1)
        self.assertNotIn("wifi-pass", self.client.cfg)
        self.client.cfg["device_id"] = "abcabcabcabc"
        with self.assertRaises(dev.DeviceChanged):
            dev.snapshot(self.client, ID, True)


class ConfigSaveOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.client = Sim44()
        configure(self.client)
        self.config = deepcopy(self.client.cfg)
        self.edits = {"ble": "new", "wifi-pass": "secret-only-input", "mqtt-user": "user"}

    def test_second_preread_failure_marks_remaining_fields_unattempted(self):
        ack = dict(self.config, revision=4, ble="new")
        with (
            patch.object(self.client, "request", side_effect=[
                self.config, ack, DeviceError("transport error"),
            ]) as request,
            self.assertRaises(dev.ConfigSaveError) as failed,
        ):
            dev.save_config(self.client, self.config, self.edits)
        error = failed.exception
        self.assertEqual(error.outcomes, {"ble": "confirmed", "wifi-pass": "unattempted", "mqtt-user": "unattempted"})
        self.assertIn("未尝试 家庭 Wi-Fi 密码、MQTT 用户名", str(error))
        self.assertEqual(error.last_confirmed["revision"], 4)
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "PUT", "GET"])

    def test_final_read_failure_preserves_confirmed_receipt_without_password(self):
        ack = {**self.config, "revision": 4, "wifi-pass": "secret-hidden-response", "password": "secret-unknown-key"}
        with (
            patch.object(self.client, "request", side_effect=[
                self.config, ack, DeviceError("secret-unsafe-device-error"),
            ]) as request,
            self.assertRaises(dev.ConfigSaveError) as failed,
        ):
            dev.save_config(self.client, self.config, {"wifi-pass": "secret-only-input"})
        error = failed.exception
        self.assertEqual(error.outcomes, {"wifi-pass": "confirmed"})
        self.assertEqual(error.last_confirmed["revision"], 4)
        self.assertIn("最终回读未完成", str(error))
        self.assertIn("已确认 家庭 Wi-Fi 密码", str(error))
        self.assertNotIn("secret", str(error) + str(error.last_confirmed))
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "PUT", "GET"])

    def test_lost_second_put_marks_only_that_field_unknown_and_never_rewrites(self):
        ack = dict(self.config, revision=4, ble="new")
        with (
            patch.object(self.client, "request", side_effect=[
                self.config, ack, ack, DeviceError("secret-unsafe-device-error"),
            ]) as request,
            self.assertRaises(dev.ConfigSaveError) as failed,
        ):
            dev.save_config(self.client, self.config, self.edits)
        self.assertEqual(failed.exception.outcomes,
                         {"ble": "confirmed", "wifi-pass": "unknown", "mqtt-user": "unattempted"})
        self.assertNotIn("secret", str(failed.exception))
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "PUT", "GET", "PUT"])

    def test_unexpected_ack_boot_stops_all_remaining_writes(self):
        ack = dict(self.config, revision=4, boot_id=43)
        with (
            patch.object(self.client, "request", side_effect=[self.config, ack]) as request,
            self.assertRaises(dev.ConfigSaveError) as failed,
        ):
            dev.save_config(self.client, self.config, self.edits)
        self.assertTrue(failed.exception.identity_changed)
        self.assertEqual(failed.exception.outcomes,
                         {"ble": "unknown", "wifi-pass": "unattempted", "mqtt-user": "unattempted"})
        self.assertEqual(request.call_count, 2)

    def test_console_log_redacts_fragmented_passwords_and_oversized_lines(self):
        from console.device.console_text import ConsoleLines

        parser = ConsoleLines()
        first = b'info ready\r\n  WiFi PA'
        second = b'SS: "secret-output"\r\n[rx] config mqtt-pass secret-echo\n' + b"x" * 4500
        third = b"secret-long-tail\nnominal line\n"
        self.assertEqual(list(parser.read(first)), ["info ready"])
        self.assertEqual(list(parser.read(second)),
                         ["［终端密码内容已隐藏］", "［终端密码内容已隐藏］", "［终端长行已省略］"])
        self.assertEqual(list(parser.read(third)), ["nominal line"])
