"""The command transport is always simulated. No real device or user data."""

import unittest
from copy import deepcopy
from unittest.mock import patch

from test_control_center import ID, Sim44

import center_device as dev
from device_client import DeviceError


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
