"""Transport independence, identity and safe reads."""
from pathlib import Path
import json
import socket
import sys
import unittest
from unittest.mock import patch
from console.device.device_client import DeviceClient, DeviceError
from console.firmware import deployment
from console.device import probe
from tests.integration.test_discovery import ID, OTHER, capability
from tests.unit.test_device_client import MotionPeer


class CheckTests(unittest.TestCase):
    def test_html_failure_cannot_hide_independent_motion_hello(self):
        with MotionPeer() as motion, \
             patch.object(probe, "get_capabilities", return_value=dict(capture_port=motion.port)), \
             patch.object(probe, "_root_mode", side_effect=socket.timeout()), \
             patch.object(probe, "_read_info", return_value="Build Time: local"):
            report = deployment.check_wand("127.0.0.1")
            self.assertTrue(report["capture"] and report["tcp"])
            self.assertFalse(report["web"])
            self.assertEqual(report["mode"],"normal")
            self.assertEqual(motion.commands,[])

    def test_modern_stream_must_identify_same_device(self):
        with MotionPeer() as motion, self.assertRaisesRegex(deployment.DeploymentError,"身份"):
            deployment._read_hello("127.0.0.1",dict(capture_port=motion.port,
                                  network_version=1,device_id="abcdef123456"))

    def test_only_transient_get_can_retry_once(self):
        client=DeviceClient("127.0.0.1")
        for method, expected in [("GET",2),("PUT",1),("POST",1)]:
            with patch.object(client, "_request_once", side_effect=DeviceError("busy",status=503)) as send, \
                 patch("console.device.device_client.time.sleep") as pause:
                with self.assertRaises(DeviceError):
                    client.request(method, "/api/device/settings")
                self.assertEqual(send.call_count,expected)
                if method == "GET": pause.assert_called_once_with(1)
                else: pause.assert_not_called()

    def test_paged_history_is_pinned_to_starting_boot(self):
        client=DeviceClient("127.0.0.1")
        status=dict(boot_id=3,device_id="012345abcdef",uptime_ms=56000,latest_seq=18,network_version=1)
        def page(i):
            return dict(status,events=[dict(seq=n,at_ms=n,kind="got_ip") for n in range(i,i+8)])
        with patch.object(client, "request",side_effect=[page(4),page(12)]) as send:
            rows=client.network_events(status,3)
            self.assertEqual([r["seq"] for r in rows], list(range(4,19)))
            self.assertEqual(send.call_args.args[1],"/api/network/events?after=11")
        with patch.object(client, "request",side_effect=[page(4),dict(page(12),boot_id=4)]):
            with self.assertRaisesRegex(DeviceError,"启动周期"):
                client.network_events(status,3)


class CompatibilityTests(unittest.TestCase):
    def simulated(self, caps, *, storage=True, model_id=ID, state_boot=42, web=True, capture=True, final_id=ID):
        class Client:
            def __init__(self, *args, **kwargs):
                pass

            def state(self):
                return dict(api_version=4, settings_revision=1, network={"boot_id": state_boot},
                            recognition_enabled=True, debug_enabled=False)

            def network_status(self):
                return dict(device_id=ID, boot_id=42, mode="ap")

            def request(self, method, path):
                self_test.assertEqual(method, "GET")
                if path == "/api/capabilities":
                    return dict(caps, device_id=final_id)
                self_test.assertEqual(path, "/api/device/model")
                return dict(model_install_version=1, storage_available=storage, boot_id=42, device_id=model_id)

        self_test = self
        with (
            patch.object(probe, "DeviceClient", Client),
            patch.object(probe, "_get", return_value=(200, json.dumps(caps))),
            patch.object(probe, "_root_mode", return_value="normal" if web else "unknown"),
            patch.object(probe, "_read_hello", side_effect=None if capture else TimeoutError()),
            patch.object(probe, "_read_info", return_value="Build Time: local"),
        ):
            return probe.check_wand("192.168.4.1")

    def test_original_web_is_available_without_managed_identity(self):
        with (patch.object(probe, "_get", side_effect=[(404, ""), (200, "Muggles' Wand · /ws · IMU")]),
              patch.object(probe, "_read_info", side_effect=TimeoutError())):
            result = probe.check_wand("192.168.4.1")
        session = result["session"]
        self.assertEqual(session.firmware, "web_only")
        self.assertTrue(session.features.web)
        self.assertFalse(session.features.control or session.features.capture or session.features.model_install)
        self.assertIn("原版网页固件", session.firmware_label)

    def test_404_without_original_web_is_unknown(self):
        with (patch.object(probe, "_get", side_effect=[(404, ""), (200, "Printer status")]),
              patch.object(probe, "_read_info") as tcp):
            result = probe.check_wand("192.168.4.1")
        self.assertEqual(result["session"].firmware, "unknown")
        tcp.assert_not_called()

    def test_managed_legacy_remains_available_when_capture_is_incompatible(self):
        result = self.simulated(dict(capability(), capture_preprocess_hash="wrong"))
        session = result["session"]
        self.assertEqual(session.firmware, "managed_legacy")
        self.assertTrue(session.features.web and session.features.control)
        self.assertFalse(session.features.capture or session.features.model_install)
        self.assertEqual(session.boot_id, 42)

    def test_model_v1_reports_availability_storage_and_independent_transport_failure(self):
        caps = dict(capability(), model_install_version=1)
        result = self.simulated(caps, web=False, capture=False)
        session = result["session"]
        self.assertEqual(session.firmware, "model_v1")
        self.assertTrue(session.features.control and session.model_ready)
        self.assertFalse(session.features.web or session.features.capture)
        without_storage = self.simulated(caps, storage=False)["session"]
        self.assertTrue(without_storage.features.model_install)
        self.assertFalse(without_storage.model_ready)

    def test_inconsistent_id_or_boot_disables_every_device_operation(self):
        for opts in ({"model_id": OTHER}, {"state_boot": 43}, {"final_id": OTHER}):
            with self.subTest(**opts):
                result = self.simulated(dict(capability(), model_install_version=1), **opts)
                self.assertTrue(result["identity_changed"])
                self.assertEqual(result["mode"], "unknown")
                self.assertFalse(result["web"] or result["control"] or result["capture"] or result["model_install"])
