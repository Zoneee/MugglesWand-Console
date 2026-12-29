"""Exercise the packaged client over loopback with the firmware-worker v1 contract."""
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from struct import unpack
import threading
from tempfile import TemporaryDirectory

from console.device.device_client import DeviceClient, DeviceError
from console.models import model_install
from console.models.install_journal import InstallJournal
from console.capture.smooth_preprocessing import PROFILE_HASH

DEVICE = "123456abcdef"
OTHER = "fedcba654321"


@contextmanager
def peer(payload, mode):
    events = []
    state = dict(
        model_install_version=1, device_id=DEVICE, boot_id=7, storage_available=True,
        max_model_bytes=57344, active_model_install_sha256="", pending_model_install_sha256="",
        active_model_sha256="", active_model_bundle_sha256="", active_model_kind="builtin",
    )
    if mode == "conflict":
        state["pending_model_install_sha256"] = "f" * 64
    if mode == "already-staged":
        state["pending_model_install_sha256"] = payload.digest

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def response(self, status, value):
            body = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            events.append(("GET", self.path))
            if self.path == "/api/capabilities":
                caps = {"device_id": OTHER if mode == "different-device" else DEVICE}
                if mode != "legacy":
                    caps["model_install_version"] = 1
                self.response(200, caps)
            elif self.path == "/api/device/model":
                self.response(200, state)
            elif self.path == "/api/device/telemetry":
                self.response(200, {"device_id": DEVICE, "boot_id": state["boot_id"], "next_action": 81})
            else:
                self.response(404, {"error": "unknown path"})

        def do_POST(self):
            events.append(("POST", self.path))
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/api/device/model":
                assert self.headers["Content-Type"] == "application/octet-stream"
                assert self.headers["X-Wand-Device-Id"] == DEVICE
                assert self.headers["X-Wand-Boot-Id"] == "7"
                assert self.headers["X-Wand-Model-SHA256"] == sha256(raw).hexdigest() == payload.digest
                assert raw == payload.content
                magic, duration, profile, bundle, *_ = unpack("<4sI32s32s4f", raw[:88])
                assert (magic, duration, profile.hex(), bundle.hex()) == (b"MWM1", 3000, PROFILE_HASH, payload.bundle_sha256)
                assert sha256(raw[88:]).hexdigest() == payload.model_sha256
                if mode == "unavailable":
                    self.response(503, {"error": "storage unavailable"})
                    return
                state["pending_model_install_sha256"] = payload.digest
                if mode == "lost-reply":
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                self.response(202, state)
            elif self.path == "/api/device/actions":
                assert json.loads(raw) == dict(device_id=DEVICE, boot_id=7, request_id=81, action="reboot")
                state.update(boot_id=8, active_model_kind="personal", pending_model_install_sha256="",
                             active_model_install_sha256=payload.digest if mode != "wrong-readback" else "a" * 64,
                             active_model_sha256=payload.model_sha256, active_model_bundle_sha256=payload.bundle_sha256)
                self.response(202, {"accepted": True})
            else:
                self.response(404, {"error": "unknown path"})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            yield DeviceClient(f"127.0.0.1:{server.server_port}", timeout=2, retry_reads=False), events
        finally:
            server.shutdown()
            thread.join()


def exercise_protocol(result):
    payload = model_install.encode(result, 3)
    checks = {}
    for mode in ("accepted", "lost-reply", "already-staged", "legacy", "different-device",
                 "conflict", "unavailable", "wrong-readback"):
        with peer(payload, mode) as (client, events):
            def run():
                return model_install.install(
                    client, DEVICE, payload, threading.Event(), lambda *args, **kwargs: None,
                    reconnect=lambda identity, data, cancel: model_install.await_activation(
                        client, identity, data, cancel, find_client=lambda *_: None, timeout=.4, interval=.02),
                )

            if mode in ("accepted", "lost-reply", "already-staged"):
                assert run()["active_model_install_sha256"] == payload.digest
                assert run()["active_model_install_sha256"] == payload.digest
                uploads = events.count(("POST", "/api/device/model"))
                assert uploads == (0 if mode == "already-staged" else 1)
                assert events.count(("POST", "/api/device/actions")) == 1
                if uploads:
                    post = events.index(("POST", "/api/device/model"))
                    assert ("GET", "/api/device/model") in events[post + 1:]
            else:
                try:
                    run()
                except DeviceError:
                    pass
                else:
                    raise AssertionError(f"{mode} incorrectly reported activation")
                expected_writes = {"unavailable": 1, "wrong-readback": 2}.get(mode, 0)
                assert sum(verb == "POST" for verb, _ in events) == expected_writes
            checks[mode] = "passed"
    with TemporaryDirectory(prefix="model-recovery-") as storage, peer(payload, "wrong-readback") as (client, events):
        journal = InstallJournal(storage, DEVICE)

        def reconnect(identity, target, cancel):
            return model_install.await_activation(
                client, identity, target, cancel, find_client=lambda *_: None, timeout=.4, interval=.02)

        try:
            journal.start(client, payload, result, 3, threading.Event(), lambda *_, **__: None,
                          reconnect=reconnect)
        except DeviceError:
            pass
        else:
            raise AssertionError("Wrong digest cleared the installation journal")
        assert journal.path.is_file()
        before = len(events)
        inspection = journal.verify(client, settle=True)
        assert inspection.action == "archive" and journal.path.is_file()
        assert events[before:] and all(method == "GET" for method, _ in events[before:])
    checks["journal-readback-only"] = "passed"
    return {"model_install_version": 1, "payload_bytes": len(payload.content),
            "install_sha256": payload.digest, "simulated_cases": checks}
