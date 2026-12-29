from contextlib import nullcontext
from tests.fixtures.device import state, settings, MotionPeer
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import Mock, patch

from console.capture.smooth_preprocessing import PROFILE_HASH, PROFILE_ID
from console.capture.wire import ProtocolError
from console.device.device_client import DeviceClient, DeviceError, UnsupportedDevice, observe_motion




class HTTPPeer:
    def __init__(self, mode="normal"):
        self.mode, self.requests = mode, []
        peer = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                peer.requests.append(("GET", self.path, None))
                value = settings() if self.path.endswith("settings") else state()
                self.reply(404 if peer.mode == "legacy" else 200, value)
            def do_PUT(self):
                value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                peer.requests.append(("PUT", self.path, value))
                if peer.mode == "conflict":
                    self.reply(409, {"error": "revision_conflict"})
                else:
                    self.reply(200, {"settings": settings(3, value["recognition_enabled"]), "state": state(3, value["recognition_enabled"])})
            def reply(self, code, value):
                data = json.dumps(value).encode()
                self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = "127.0.0.1:"+str(self.server.server_port)
    def __enter__(self):
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True); self.worker.start(); return self
    def __exit__(self, *_):
        self.server.shutdown(); self.server.server_close(); self.worker.join(2)



class DeviceClientTests(unittest.TestCase):
    def test_settings_write_has_revision_and_uses_device_readback(self):
        with HTTPPeer() as peer:
            client = DeviceClient(peer.host)
            initial = client.settings()
            result = client.set_settings(False, True, initial["revision"])
            self.assertEqual(result["state"]["actual_mode"], "stopped")
            self.assertEqual(peer.requests[-1], ("PUT", "/api/device/settings", dict(expected_revision=2, recognition_enabled=False, debug_enabled=True)))
    def test_conflicting_write_is_not_retried(self):
        with HTTPPeer("conflict") as peer:
            with self.assertRaises(DeviceError) as error:
                DeviceClient(peer.host).set_settings(False, True, 2)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(len(peer.requests), 1)
    def test_legacy_device_has_clear_upgrade_message(self):
        with HTTPPeer("legacy") as peer:
            with self.assertRaisesRegex(UnsupportedDevice, "第四版"):
                DeviceClient(peer.host).state()
    def test_catalog_routes_match_firmware_and_no_effect_write_api_exists(self):
        with HTTPPeer() as peer:
            client=DeviceClient(peer.host)
            client.effects();client.pov_catalog();client.bindings()
            self.assertEqual([request[1] for request in peer.requests],
                             ["/api/effect-catalog","/api/pov-catalog","/api/gesture-bindings"])
            self.assertFalse(hasattr(client,"save_effects"))
    def test_normal_view_finish_waits_for_matching_session_ack(self):
        with MotionPeer() as peer:
            cancel = threading.Event(); events=[]
            def emit(kind, **payload):
                events.append((kind, payload))
                if kind == "frames": cancel.set()
            observe_motion("127.0.0.1", cancel, emit, port=peer.port)
            self.assertEqual(peer.commands[0]["purpose"], "view")
            finish = next(row for row in peer.commands if row["type"]=="finish")
            self.assertIs(type(finish["id"]), int)
            self.assertEqual(finish["session_id"], "a"*16)
            self.assertTrue(any(kind=="released" for kind,_ in events))
            self.assertEqual(next(value for kind,value in events if kind=="frames")["frames"][0]["flags"],1)

    def test_bad_line_in_hello_batch_prevents_start(self):
        peer = Mock()
        peer.recv.return_value = self._view_hello() + b"{bad}\n"
        emit = Mock()
        with (patch("console.device.device_client.socket.create_connection", return_value=nullcontext(peer)),
              self.assertRaises(ProtocolError)):
            observe_motion("127.0.0.1", threading.Event(), emit, expected_id="123456abcdef")
        peer.sendall.assert_not_called()
        emit.assert_not_called()

    def test_bad_line_after_matching_finish_prevents_release(self):
        peer = Mock()
        session = "a" * 16
        hello = self._view_hello()
        started = self._packet(type="started", id=1, session_id=session, stream_id=session)
        sample = self._packet(type="sample", stream_id=session, seq=0, t_us=0,
                              gx=0, gz=0, dropped=0, flags=0)
        cancel = threading.Event()
        events = []

        def emit(kind, **_):
            events.append(kind)
            if kind == "frames":
                cancel.set()

        def finish_reply():
            request = json.loads(peer.sendall.call_args.args[0])
            self.assertEqual(request["type"], "finish")
            return self._packet(type="finished", id=request["id"], session_id=session) + b"{bad}\n"

        chunks = iter((hello[:19], hello[19:], started + sample))

        def receive(size):
            try:
                return next(chunks)
            except StopIteration:
                return finish_reply()

        peer.recv.side_effect = receive
        with (patch("console.device.device_client.socket.create_connection", return_value=nullcontext(peer)),
              self.assertRaises(ProtocolError)):
            observe_motion("127.0.0.1", cancel, emit, expected_id="123456abcdef")
        self.assertEqual(events, ["connected", "frames"])

    @staticmethod
    def _packet(**fields):
        return json.dumps(fields).encode("ascii") + b"\n"

    def _view_hello(self):
        return self._packet(type="hello", protocol=2, device_control_version=4, session_finish=True,
                            capture_preprocess=PROFILE_ID, capture_preprocess_hash=PROFILE_HASH,
                            device_id="123456abcdef")
    def test_missing_ack_does_not_silently_claim_restore_or_repeat_finish(self):
        with MotionPeer("no_ack") as peer:
            cancel = threading.Event()
            def emit(kind, **_):
                if kind == "frames": cancel.set()
            with self.assertRaisesRegex(DeviceError, "未收到"):
                observe_motion("127.0.0.1", cancel, emit, port=peer.port, finish_timeout=.25)
            self.assertEqual(sum(row["type"]=="finish" for row in peer.commands),1)
    def test_pongs_do_not_mask_missing_samples_and_failure_aborts(self):
        with MotionPeer("pongs_only") as peer:
            with self.assertRaisesRegex(DeviceError, "运动帧"):
                observe_motion("127.0.0.1", threading.Event(), lambda *_a,**_k:None, port=peer.port, sample_timeout=.15)
            self.assertEqual(peer.commands[-1]["type"], "abort")
    def test_cross_stream_sample_is_rejected_and_abort_keeps_resume_manual(self):
        with MotionPeer("cross_stream") as peer:
            with self.assertRaisesRegex(ValueError, "其他会话"):
                observe_motion("127.0.0.1", threading.Event(), lambda *_a,**_k:None, port=peer.port)
            self.assertEqual(peer.commands[-1]["type"], "abort")

if __name__ == "__main__":
    unittest.main()
