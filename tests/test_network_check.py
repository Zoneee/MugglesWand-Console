"""Transport independence, identity and safe reads."""
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from device_client import DeviceClient, DeviceError
import deployment
from test_device_client import MotionPeer


class CheckTests(unittest.TestCase):
    def test_html_failure_cannot_hide_independent_motion_hello(self):
        with MotionPeer() as motion, \
             patch.object(deployment, "get_capabilities", return_value=dict(capture_port=motion.port)), \
             patch.object(deployment, "_root_mode", side_effect=socket.timeout()), \
             patch.object(deployment, "_read_info", return_value="Build Time: local"):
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
                 patch("device_client.time.sleep") as pause:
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
