"""Loopback OTA transport and synthetic host build fixtures."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import unittest

from console.firmware import deployment


def app_image(payload=b"test-app"):
    header = bytearray(24)
    header[0] = 0xE9
    header[1] = 1
    header[12:14] = (9).to_bytes(2, "little")
    descriptor = bytearray(256)
    descriptor[:4] = (0xABCD5432).to_bytes(4, "little")
    segment = (0x3c000020).to_bytes(4, "little") + (len(descriptor)+len(payload)).to_bytes(4, "little")
    return bytes(header) + segment + descriptor + payload


class FakeWand:
    def __init__(self, mode="ota", start_status=200, upload_status=200, drop_upload=False, on_start=None, device_id="a1b2c3d4e5f6", model_bundle="b"*64, pov_library="c"*64, bindings_revision=4, after_write_id=None, attest_normal=False):
        self.mode = mode
        self.start_status = start_status
        self.upload_status = upload_status
        self.drop_upload = drop_upload
        self.requests = []
        self.commands = []
        self.ota_received = threading.Event()
        self.upload_body = b""
        self.upload_headers = {}
        self.device_id = device_id
        self.model_bundle, self.pov_library, self.bindings_revision = model_bundle, pov_library, bindings_revision
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def answer(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                owner.requests.append(("GET", self.path))
                if self.path == "/":
                    body = b"ESP32 OTA Ready\nVisit /update" if owner.mode == "ota" else b"Muggles' Wand IMU /ws"
                    self.answer(200, body)
                elif self.path == "/api/capabilities" and owner.mode == "normal" and attest_normal:
                    self.answer(200, json.dumps({"device_id": owner.device_id,
                         "model_bundle_sha256": owner.model_bundle,
                         "pov_library_sha256": owner.pov_library}).encode())
                elif self.path == "/api/ota/identity" and owner.mode == "ota":
                    self.answer(200, json.dumps({"device_id": owner.device_id,
                         "model_bundle_sha256": owner.model_bundle,
                         "pov_library_sha256": owner.pov_library,
                         "bindings_revision": owner.bindings_revision}).encode())
                elif self.path.startswith("/ota/start?"):
                    if on_start:
                        on_start()
                    self.answer(owner.start_status, b"OK" if owner.start_status == 200 else b"start refused")
                else:
                    self.answer(404, b"missing")

            def do_POST(self):
                owner.requests.append(("POST", self.path))
                owner.upload_headers = dict(self.headers)
                owner.upload_body = self.rfile.read(int(self.headers["Content-Length"]))
                if owner.drop_upload:
                    self.close_connection = True
                    return
                if owner.upload_status == 200:
                    owner.mode = "normal"
                    owner.device_id = after_write_id or owner.device_id
                self.answer(owner.upload_status, b"OK" if owner.upload_status == 200 else b"MD5 mismatch")

        class TCPHandler(socketserver.BaseRequestHandler):
            def handle(self):
                command = self.request.recv(1024)
                owner.commands.append(command)
                if command.strip() == b"ota":
                    owner.mode = "ota"
                    owner.ota_received.set()
                elif command.strip() == b"info":
                    self.request.sendall(b"Muggles' Wand V5.2.1\nBuild Time: test build\nESP-NOW: OFF\n")

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.tcp = socketserver.ThreadingTCPServer(("127.0.0.1", 0), TCPHandler)
        self.http_thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.tcp_thread = threading.Thread(target=self.tcp.serve_forever, daemon=True)

    def __enter__(self):
        self.http_thread.start()
        self.tcp_thread.start()
        return self

    def __exit__(self, *_):
        self.http.shutdown()
        self.tcp.shutdown()
        self.http.server_close()
        self.tcp.server_close()
        self.http_thread.join()
        self.tcp_thread.join()

    @property
    def ports(self):
        return {"http_port": self.http.server_port, "tcp_port": self.tcp.server_address[1]}


class DeploymentFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cancel = threading.Event()
        self.events = []
        self.emit = lambda event, **payload: self.events.append((event, payload))
        self.firmware = self.root / "firmware.bin"
        self.firmware.write_bytes(app_image(b"new-model-firmware"))

    def manifest(self):
        data = self.root / "data"
        data.mkdir()
        result_dir = data / "results"
        result_dir.mkdir()
        hashes = {}
        for gesture in range(13):
            path = data / f"{gesture}.csv"
            path.write_text(f"{gesture},1,2\n")
            hashes[path.name] = deployment._sha256(path)
        model = result_dir / "gesture_model.tflite"
        model.write_bytes(b"\x20\0\0\0TFL3model-bytes")
        manifest = {"schema_version": 1, "status": "complete", "data_dir": str(data), "model_file": model.name, "model_sha256": deployment._sha256(model), "classes": 13, "counts": {str(i): 5 for i in range(13)}, "dataset_sha256": hashes, "mean": [0.2, -0.3], "std": [1, 2], "input": {"shape": [1, 100, 2], "dtype": "int8", "scale": 0.1, "zero_point": -2}, "output": {"shape": [1, 13], "dtype": "int8", "scale": 0.01, "zero_point": -128}}
        result = result_dir / "training-result.json"
        result.write_text(json.dumps(manifest))
        return data, result, manifest

    def source_and_compiler(self, exit_code=0):
        source = self.root / "source"
        model_dir = source / "src" / "Model"
        model_dir.mkdir(parents=True)
        (source / "platformio.ini").write_text("[env:esp32-s3-fh4r2]\n; local dirty config\n")
        (model_dir / "gesture_model.h").write_text("old model")
        (model_dir / "gesture_inference.cpp").write_text("constexpr int kNumClasses = 13;\nconstexpr float kMean[2] = {0.0f, 0.0f};\nconstexpr float kStd[2] = {1.0f, 1.0f};\n")
        (source / "local-fix.cpp").write_text("// untracked local fix\n")
        old_build = source / ".pio" / "build" / deployment.FIRMWARE_ENV
        old_build.mkdir(parents=True)
        (old_build / "firmware.bin").write_bytes(app_image(b"stale"))
        libraries = source / ".pio" / "libdeps"
        libraries.mkdir()
        (libraries / "marker").write_text("cached dependency")
        compiler = self.root / "fake-pio"
        compiler.write_text(f"#!{sys.executable}\nimport pathlib, sys\nroot = pathlib.Path(sys.argv[sys.argv.index('-d') + 1])\nprint('compiler stdout', flush=True)\nprint('compiler stderr', file=sys.stderr, flush=True)\nif {exit_code}: sys.exit({exit_code})\nassert not (root / '.pio/build/{deployment.FIRMWARE_ENV}/firmware.bin').exists()\nassert (root / 'local-fix.cpp').exists()\nassert (root / '.pio/libdeps/marker').read_text() == 'cached dependency'\nout = root / '.pio/build/{deployment.FIRMWARE_ENV}/firmware.bin'\nout.parent.mkdir(parents=True)\nout.write_bytes({app_image(b'fresh')!r})\n")
        return source, compiler
