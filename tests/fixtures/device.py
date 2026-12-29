"""In-memory wand state and loopback motion transports."""
from copy import deepcopy
import json
import socket
import threading

from console.bindings import pov_library as pov
from console.bindings.effects import THEME_IDS, default_params, editable_params
from console.capture.smooth_preprocessing import PROFILE_HASH, PROFILE_ID
from console.device.device_client import DeviceError


def settings(revision=2, enabled=True):
    return dict(api_version=4, revision=revision, recognition_enabled=enabled, debug_enabled=True)


def state(revision=2, enabled=True):
    return dict(api_version=4, revision=4, settings_revision=revision, recognition_enabled=enabled,
                debug_enabled=True, actual_mode="recognition" if enabled else "stopped",
                transitioning=False, resume_required=False, reason="", session_id=None, owner=None, purpose=None)


class MotionPeer:
    def __init__(self, behavior="normal"):
        self.behavior, self.commands, self.errors = behavior, [], []
        self.server = socket.socket(); self.server.bind(("127.0.0.1", 0)); self.server.listen()
        self.port = self.server.getsockname()[1]
        self.done = threading.Event()
    def __enter__(self):
        self.worker = threading.Thread(target=self.run, daemon=True); self.worker.start(); return self
    def __exit__(self, *_):
        self.done.set(); self.server.close(); self.worker.join(3)
        if self.errors:
            raise AssertionError(self.errors)
    def run(self):
        try:
            with self.server.accept()[0] as connection:
                connection.settimeout(.05)
                def send(value):
                    connection.sendall(json.dumps(value).encode()+b"\n")
                send(dict(type="hello", protocol=2, device_control_version=4, session_finish=True,
                          capture_preprocess=PROFILE_ID, capture_preprocess_hash=PROFILE_HASH))
                pending = b""
                started = False
                while not self.done.is_set():
                    try:
                        content = connection.recv(2048)
                    except socket.timeout:
                        if started and self.behavior == "pongs_only":
                            send({"type": "pong"})
                        continue
                    if not content:
                        break
                    pending += content
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        packet = json.loads(line); self.commands.append(packet)
                        if packet["type"] == "start":
                            started = True
                            send(dict(type="started", id=packet["id"], session_id="a"*16, stream_id="a"*16))
                            if self.behavior != "pongs_only":
                                send(dict(type="sample", stream_id="b"*16 if self.behavior=="cross_stream" else "a"*16,
                                          seq=0, t_us=10000, gx=.5, gz=.2, flags=1, dropped=0))
                        elif packet["type"] in ("finish", "abort"):
                            if self.behavior != "no_ack":
                                send(dict(type="finished" if packet["type"]=="finish" else "aborted", id=packet["id"],
                                          session_id=packet["session_id"], actual_mode="recognition", recognition_enabled=True, resume_required=False))
                        elif packet["type"] == "ping":
                            send({"type": "pong"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            if not self.done.is_set():
                self.errors.append(repr(exc))


def bindings():
    return {"schema_version": 2, "revision": 8, "bindings": [
        {"id": i, "enabled": True, "function": {"type": "ha", "parameter": f"wand_{i}"},
         "light": {"type": "none", "params": {}}} for i in range(13)]}


def network(mode="sta"):
    return dict(mode=mode,device_id="012345abcdef",boot_id=42,uptime_ms=267109,
                network_version=1,latest_seq=4,queue_overflow=0,configured=True,
                connected=mode=="sta",ap_started=mode=="ap",auto_retry=mode=="sta",
                source="button",phase="online",clients=1,channel=1 if mode=="ap" else 10,
                ip="192.168.4.1" if mode=="ap" else "192.0.2.8",last_rssi=-79,
                retry_ms=0,losses=1,retries=2,last_loss="sta_disconnected",
                reason_code=200,reason_name="BEACON_TIMEOUT",recovery_ms=7210,reset_reason=1)


def history():
    return [dict(seq=i,at_ms=at,mode="sta",kind=kind,reason_code=code,
                 last_rssi=-79,retry_ms=wait,duration_ms=duration,free_heap=45000,largest_block=23000)
            for i,(at,kind,code,wait,duration) in enumerate([
              (58612,"sta_disconnected",200,1000,0),(59612,"sta_scan",0,0,0),
              (63822,"sta_scan",0,0,0),(65822,"recovered",0,0,7210)],1)]


ID = "abcdef123456"


class Simulated:
    def __init__(self):
        self.count, self.boot, self.actions = 300, 42, []
        self.lost = False
        self.result = None

    def request(self, method, path, body=None):
        data = dict(runtime_version=1, secret="private", boot_id=self.boot, capacity=256, dropped=0,
                    oldest=max(1,self.count-255), newest=self.count, device_id=ID, mode="recognition",
                    phase="idle", uptime_ms=1000, next_request_id=len(self.actions)+1,
                    bindings_revision=8, receipt=self.result)
        if method=="GET":
            if path=="/api/runtime/status":
                return data
            if path=="/api/capabilities":
                return dict(runtime_version=1,device_id=ID)
            assert path.startswith("/api/runtime/events?after=")
            n=max(data["oldest"],int(path.split("=")[-1])+1)
            return dict(data,events=[dict(ms=i*10,seq=i,source="tool",category="light",code="render",
                                  light="Nox",function="none",macro="private",gesture=2,trigger_id=1,level="info")
                                  for i in range(n,min(n+12,self.count+1))])
        assert method=="POST"
        self.actions.append((path,body))
        self.result=dict(request_id=body["request_id"],client_token=body["client_token"],
                         outcome="stopped" if path=="/api/effects/stop" else "executed",trigger_id=0 if path=="/api/effects/stop" else 3,function_ok=True,light_ok=True)
        if self.lost:
            if self.lost=="restart":
                self.boot+=1
            raise DeviceError("timeout")
        return dict(self.result,device_id=ID,boot_id=self.boot)


class FakeDevice:
    def __init__(self):
        self.current_settings = settings()
        self.current_state = state()
        self.current_bindings = bindings()
        self.writes=[]
        self.block = None
        self.failure = None
    def settings(self):
        if self.block: self.block.wait(3)
        if self.failure: raise self.failure
        return deepcopy(self.current_settings)
    def state(self):
        return deepcopy(self.current_state)
    def set_settings(self, recognition, debug, revision):
        self.writes.append((recognition,debug,revision))
        if self.failure: raise self.failure
        self.current_settings = settings(revision+1, recognition)
        self.current_settings["debug_enabled"] = debug
        self.current_state = state(revision+1, recognition)
        self.current_state["debug_enabled"] = debug
        return {"settings":self.settings(),"state":self.state()}
    def bindings(self):
        return deepcopy(self.current_bindings)
    def network_status(self):
        return dict(network(), wifi_password="not-for-export")
    def network_events(self, status, after):
        return [dict(e, secret="not-for-export") for e in history() if e["seq"]>after]
    def request(self, method, path):
        if (method,path) != ("GET","/api/capabilities"):
            raise AssertionError((method,path))
        return dict(device_id=network()["device_id"],capture_port=8081,token="not-for-export")
    def effects(self):
        return {"schema_version":1,"effects":[{"type":kind,"defaults":default_params(kind),"editable_params":editable_params(kind)} for kind in THEME_IDS]+[{"type":"none","defaults":{}},{"type":"pov","defaults":{"asset_id":"builtin.muggleswand","brightness":255,"reverse":False}}]}
    def pov_catalog(self):
        library=pov.builtin_library()
        return {"schema_version":1,"pov_library_sha256":library["pov_library_sha256"],
                "assets":[{key:asset[key] for key in ("id","name","brightness","sha256","direction","rows","width")} for asset in library["assets"]]}
    def save_binding(self, payload):
        self.writes.append(deepcopy(payload))
        self.current_bindings = {"schema_version":2,"revision":payload["expected_revision"]+1,"bindings":deepcopy(payload["bindings"])}
        return self.bindings()


class Sim44(FakeDevice):
    def __init__(self):
        super().__init__()
        self.sim = Simulated()
        self.sim.count = 2
        self.current_state.update(
            network=dict(boot_id=42, ip="192.168.4.1", mode="ap"), recognition_running=True
        )
        self.caps = dict(
            device_id=ID,
            runtime_version=1,
            management_version=1,
            model_bundle_sha256="a" * 64,
            model_preprocess="smooth100-v3",
            model_kind="personal",
            inference_max_motion_ms=3000,
            capture_max_motion_ms=3000,
            pov_library_sha256="f" * 64,
        )
        self.cfg = dict(device_id=ID, boot_id=42, management_version=1, revision=3, ble="Studio")
        self.telemetry = dict(
            device_id=ID,
            boot_id=42,
            management_version=1,
            ble=True,
            battery=52,
            espnow=False,
            espnow_allowed=False,
            next_action=1,
        )
        self.calls = []
        self.failure_mode = None

    def request(self, method, path, payload=None):
        self.calls.append((method, path))
        if path == "/api/capabilities":
            return deepcopy(self.caps)
        if path == "/api/device/telemetry":
            return deepcopy(self.telemetry)
        if path == "/api/device/config":
            if method == "PUT":
                assert payload["expected_revision"] == self.cfg["revision"]
                self.cfg[payload["field"]] = payload["value"]
                self.cfg["revision"] += 1
            return deepcopy(self.cfg)
        if path == "/api/device/actions":
            assert payload["request_id"] == self.telemetry["next_action"]
            self.telemetry[payload["action"]] = payload.get("enabled")
            self.telemetry["next_action"] += 1
            return dict(boot_id=42, device_id=ID, request_id=payload["request_id"], accepted=True)
        result = self.sim.request(method, path, payload)
        result["bindings_revision"] = self.current_bindings["revision"]
        return result

    def save_binding(self, body):
        if self.failure_mode == "offline":
            raise DeviceError("timeout")
        ret = super().save_binding(body)
        if self.failure_mode == "lost_ack":
            raise DeviceError("timeout")
        if self.failure_mode == "wrong_row":
            ret["bindings"][0]["enabled"] = False
        return ret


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


OTHER = "123456abcdef"


def capability(identity=ID):
    return dict(type="capabilities", device_id=identity, device_control_version=4, sample_hz=100,
                model_kind="personal", capture_protocol=2, capture_port=8081, capture_max_motion_ms=3000,
                inference_max_motion_ms=3000, supported_preprocess=[PROFILE_ID],
                capture_preprocess_hash=PROFILE_HASH, network_version=1)
