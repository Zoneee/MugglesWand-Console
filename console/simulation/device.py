"""In-process counterpart of the device access protocol used by the Console."""

from collections import Counter, deque
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
import re
from threading import Lock, RLock
from uuid import uuid4

from console.bindings.binding_drafts import validate_row
from console.bindings.effects import THEME_IDS, default_params, editable_params, validate_bindings
from console.capture.service import prepare_capture
from console.device import center_device, probe, wand_discovery as discovery
from console.device.device_client import DeviceClient, DeviceError, UnsupportedDevice
from console.device.session import DeviceSession, Features, report_for
from console.diagnostics import network_diagnostics, runtime_log
from console.firmware import upgrade_flow
from console.simulation.motion import SimulatedCapture, SimulatedTrial, sample
from console.simulation.scenarios import FAULTS, PRESET_FAULTS, SCENARIOS
from console.simulation.state import SimulatedWand, initial_config
from console.simulation import templates, upgrade


class SimulationClient(DeviceClient):
    def __init__(self, access, host, lifetime):
        super().__init__(host, retry_reads=False)
        self.access = access
        self.lifetime = lifetime

    def _exchange(self, method, path, body, headers):
        if self.lifetime:
            self.lifetime.check()
        with self.lifetime.write() if self.lifetime and method != "GET" else nullcontext():
            payload = json.loads(body) if body is not None and path != "/api/device/model" else body
            return self.access.exchange(self.host, method, path, payload)


def reject(code, message, status=409):
    raise DeviceError(message, status=status, payload={"error": code})


class SimulatedOperations:
    """One lab with independent wand state and no external transport."""

    mode = "simulation"
    default_host = "wand.simulation.invalid"
    default_id = "000000000012"
    demo_trial = True

    def __init__(self):
        self._lock = RLock()
        self._firmware_install = Lock()
        self.devices = {}
        self._saved_devices = {}
        self.writes = Counter()
        self.load_scenario("home")

    @property
    def host(self):
        with self._lock:
            return self._saved_devices["primary"].host

    @property
    def identity(self):
        with self._lock:
            return self.devices[self.host].device_id

    @property
    def boot(self):
        with self._lock:
            return self.devices[self.host].boot

    def load_scenario(self, name, *, preserve=False):
        if name not in SCENARIOS:
            raise ValueError("未知模拟场景")
        with self._lock:
            if not preserve:
                self._saved_devices.clear()
            if "primary" not in self._saved_devices:
                self._saved_devices["primary"] = SimulatedWand(self.default_id, self.default_host, "模拟魔杖")
            primary = self._saved_devices["primary"]
            primary.online = name != "no_device"
            primary.mode = "ap" if name == "hotspot" else "sta"
            primary.hotspot_visible = name != "hidden_hotspot"
            primary.managed = name != "legacy"
            if name == "legacy":
                primary.version = "4.2-legacy"
            elif primary.version == "4.2-legacy":
                primary.version = "5.0-alpha"
            primary.control_mode = ""
            self.devices = {primary.host: primary}
            if name == "multiple":
                second_id, second_host = "000000000013", "wand-2.simulation.invalid"
                if "secondary" not in self._saved_devices:
                    self._saved_devices["secondary"] = SimulatedWand(second_id, second_host, "模拟魔杖 2", battery=34)
                second = self._saved_devices["secondary"]
                second.online = True
                self.devices[second.host] = second
            self.scenario = name
            self.faults = set()
            self._saved_fields = 0
            if not preserve:
                self.writes.clear()
            if name in PRESET_FAULTS:
                self.faults.add(name)
            if not primary.events:
                primary.event("system", "boot")

    def configure(self, host, *, device_id, name, version, managed, battery, charging, network, hotspot_visible):
        if not re.fullmatch(r"[0-9a-fA-F]{12}", device_id):
            raise ValueError("设备 ID 必须是 12 位十六进制字符")
        if not name.strip() or len(name) > 63 or not version.strip() or len(version) > 48:
            raise ValueError("请填写设备名称和版本")
        if type(battery) is not int or not 0 <= battery <= 100 or network not in ("sta", "ap"):
            raise ValueError("电量必须是 0～100 的整数，请选择网络模式")
        with self._lock:
            wand = self._wand(host, reachable=False)
            if any(d is not wand and d.device_id == device_id.lower() for d in self._saved_devices.values()):
                raise ValueError("模拟设备 ID 已存在")
            wand.device_id, wand.name, wand.version = device_id.lower(), name.strip(), version.strip()
            wand.managed, wand.battery, wand.charging = managed, battery, charging
            wand.mode, wand.hotspot_visible = network, hotspot_visible
            wand.event("power", "battery", a=battery)

    def describe(self, host):
        with self._lock:
            wand = self._wand(host, reachable=False)
            return dict(device_id=wand.device_id, name=wand.name, version=wand.version, managed=wand.managed,
                        battery=wand.battery, charging=wand.charging, network=wand.mode,
                        hotspot_visible=wand.hotspot_visible)

    def fault_active(self, name):
        if name not in FAULTS:
            raise ValueError("未知模拟故障")
        with self._lock:
            return name in self.faults

    def set_fault(self, name, active=True, *, host=None):
        if name not in FAULTS:
            raise ValueError("未知模拟故障")
        with self._lock:
            if name == "network_loss":
                wand = self._wand(host or self.host, reachable=False)
                if wand.online == active:
                    wand.online = not active
                    wand.network_event("lost_ip" if active else "recovered")
            if name == "partial_save" and active:
                self._saved_fields = 0
            if active:
                self.faults.add(name)
            else:
                self.faults.discard(name)

    def recover(self):
        with self._lock:
            for wand in self.devices.values():
                if not wand.online:
                    wand.online = True
                    wand.network_event("recovered")
            self.faults.clear()

    def _wand(self, host, *, reachable=True):
        wand = self.devices.get(host)
        if wand is None or (reachable and not wand.online):
            raise DeviceError("模拟魔杖不可达，请恢复网络或查找当前地址。", status=503)
        return wand

    def _visible(self, wand):
        return wand.online and (wand.mode != "ap" or wand.hotspot_visible)

    def client(self, host, *, lifetime=None):
        if not re.fullmatch(r"wand(?:-[0-9]+)?\.simulation\.invalid", host):
            raise DeviceError("请在模拟模式下选择模拟魔杖。")
        return SimulationClient(self, host, lifetime)

    def _caps(self, wand):
        common = dict(device_id=wand.device_id, firmware=wand.version)
        if not wand.managed:
            return common
        return dict(common, device_control_version=4, management_version=1, runtime_version=1, network_version=1,
                    capture_protocol=2, capture_port=8081, model_kind="builtin",
                    model_bundle_sha256=wand.model_bundle, inference_max_motion_ms=round(wand.seconds * 1000),
                    capture_max_motion_ms=round(wand.capture_seconds * 1000), model_preprocess="smooth100-v3", trigger_threshold=0.6,
                    pov_library_sha256=wand.pov_library["pov_library_sha256"],
                    simulation_template={key: value for key, value in wand.template.items() if key != "package"})

    def get_capabilities(self, host):
        return self.client(host).request("GET", "/api/capabilities")

    def _state(self, wand):
        settings = self._settings(wand)
        return dict(settings, settings_revision=wand.settings_revision,
                    actual_mode=wand.control_mode or ("recognition" if wand.recognition else "stopped"),
                    recognition_running=wand.recognition and not wand.control_mode, transitioning=False,
                    resume_required=False, network=dict(self._radio(wand)),
                    model=dict(kind="builtin", max_motion_ms=round(wand.seconds * 1000)))

    @staticmethod
    def _settings(wand):
        return dict(api_version=4, revision=wand.settings_revision, recognition_enabled=wand.recognition,
                    debug_enabled=wand.debug)

    @staticmethod
    def _radio(wand):
        home = wand.mode == "sta"
        return dict(wand.identity, network_version=1, latest_seq=wand.network_seq, uptime_ms=wand.uptime,
                    mode=wand.mode, phase="online", ip=wand.host, connected=home, configured=bool(wand.active_wifi),
                    auto_retry=home, ap_started=not home and wand.hotspot_visible, hotspot_visible=wand.hotspot_visible,
                    losses=wand.network_losses, retries=0, retry_ms=0, channel=6 if home else 1, clients=0,
                    recovery_ms=wand.recovery_ms,
                    last_rssi=-51 if home else None, rssi=-51 if home else None, wifi_ssid=wand.active_wifi)

    def _telemetry(self, wand):
        radio = self._radio(wand)
        return dict(wand.identity, management_version=1, battery=wand.battery, voltage=3.9, charging=wand.charging,
                    firmware=wand.version, elf_sha256=wand.firmware_digest, uptime_ms=wand.uptime,
                    ble=wand.ble, ble_connected=False, espnow=wand.espnow, espnow_allowed=radio["channel"] == 1,
                    wifi_configured=bool(wand.active_wifi), next_action=wand.next_action, wifi_ssid=wand.active_wifi)

    @staticmethod
    def _bindings(wand):
        return dict(schema_version=2, revision=wand.bindings_revision, bindings=wand.bindings)

    @staticmethod
    def _pov(wand):
        return dict(schema_version=1, pov_library_sha256=wand.pov_library["pov_library_sha256"],
                    assets=[{k: a[k] for k in ("id", "name", "brightness", "sha256", "direction", "rows", "width")}
                            for a in wand.pov_library["assets"]])

    @staticmethod
    def _runtime(wand):
        return dict(wand.identity, runtime_version=1, capacity=256, oldest=max(1, wand.event_seq - 255),
                    newest=wand.event_seq, dropped=0, next_request_id=wand.next_request,
                    bindings_revision=wand.bindings_revision, uptime_ms=wand.uptime,
                    firmware=wand.version, mode="recognition" if wand.recognition else "idle", phase="idle",
                    last=wand.last_gesture, prediction=wand.prediction, receipt=wand.receipt,
                    debug_enabled=wand.debug)

    def exchange(self, host, method, path, value):
        with self._lock:
            wand = self._wand(host)
            if method == "GET":
                result = self._read(wand, path)
            else:
                result = self._write(wand, method, path, value)
                self.writes[path] += 1
            return 200, deepcopy(result)

    def _read(self, wand, path):
        if path == "/api/capabilities":
            return self._caps(wand)
        if not wand.managed:
            raise UnsupportedDevice("模拟旧固件不支持此接口。", status=404)
        readers = {
            "/api/device/state": self._state, "/api/device/settings": self._settings,
            "/api/device/telemetry": self._telemetry, "/api/device/config": SimulatedWand.public_config,
            "/api/network/status": self._radio, "/api/runtime/status": self._runtime,
            "/api/gesture-bindings": self._bindings, "/api/pov-catalog": self._pov,
        }
        if path in readers:
            return readers[path](wand)
        if path == "/api/effect-catalog":
            return {"schema_version": 1, "effects": [
                dict(type=kind, defaults=default_params(kind), editable_params=editable_params(kind)) for kind in THEME_IDS
            ] + [dict(type="none", defaults={}), dict(type="pov", defaults=dict(
                asset_id="builtin.muggleswand", brightness=255, reverse=False))]}
        for prefix, reader, rows, limit in (
            ("/api/runtime/events?after=", self._runtime, wand.events, 12),
            ("/api/network/events?after=", self._radio, wand.network_events, 8),
        ):
            if path.startswith(prefix):
                after = int(path.removeprefix(prefix))
                return dict(reader(wand), events=[row for row in rows if row["seq"] > after][:limit])
        raise UnsupportedDevice("当前模拟场景尚未提供此操作。", status=404)

    def _write(self, wand, method, path, value):
        if not wand.managed:
            raise UnsupportedDevice("模拟旧固件不支持写入此接口。", status=404)
        routes = {
            ("PUT", "/api/device/settings"): self._save_settings,
            ("POST", "/api/device/control"): self._control,
            ("PUT", "/api/device/config"): self._save_config,
            ("PUT", "/api/gesture-bindings"): self._save_bindings,
            ("POST", "/api/device/actions"): self._action,
        }
        if action := routes.get((method, path)):
            return action(wand, value)
        if method == "POST" and path in runtime_log.PATHS.values():
            return self._execute(wand, path, value)
        raise UnsupportedDevice("当前模拟场景尚未提供此操作。", status=404)

    @staticmethod
    def _verify(wand, value, *, revision=None):
        if value.get("device_id") != wand.device_id:
            reject("wrong_device", "模拟设备身份已变化。")
        if value.get("boot_id") != wand.boot:
            reject("stale_request", "模拟设备已重启，请重新读取。")
        if revision is not None and value.get("expected_revision") != revision:
            reject("revision_conflict", "模拟设备版本已变化，请重新读取。")

    def _save_settings(self, wand, value):
        if value["expected_revision"] != wand.settings_revision:
            reject("revision_conflict", "模拟设置版本已变化，请重新读取。")
        if wand.control_mode:
            reject("busy", "模拟魔杖工作中，请先结束当前会话。")
        wand.recognition, wand.debug = value["recognition_enabled"], value["debug_enabled"]
        wand.settings_revision += 1
        wand.event("config", "settings", a=int(wand.recognition), b=int(wand.debug), c=wand.settings_revision)
        return probe.control_payload(self._state(wand))

    def _control(self, wand, value):
        action = value["action"]
        if action == "view_start":
            wand.control_mode = "view"
        elif action in ("view_stop", "abort", "resume"):
            wand.control_mode = ""
        return probe.control_payload(self._state(wand))

    def _save_config(self, wand, value):
        self._verify(wand, value, revision=wand.config_revision)
        key, setting = value["field"], value["value"]
        if self.fault_active("partial_save") and self._saved_fields:
            wand.event("config", "failed", level="error")
            reject("save_failed", "模拟配置写入失败，先前确认项已经保存。", 503)
        defaults = initial_config()
        if key == "reset":
            wand.config = defaults
        elif key in ("clear-mqtt", "clear-wifi"):
            prefix = key.removeprefix("clear-")
            for field in wand.config:
                if field.startswith(prefix):
                    wand.config[field] = 1883 if field == "mqtt-port" else ""
        elif key in defaults:
            if key == "mqtt-port":
                if not str(setting).isascii() or not str(setting).isdecimal() or not 1 <= int(setting) <= 65535:
                    reject("invalid_field", "MQTT 端口必须是 1～65535 的整数。", 400)
                setting = int(setting)
            elif not isinstance(setting, str) or len(setting.encode()) > 63 or any(c in setting for c in "\0\r\n"):
                reject("invalid_field", "模拟配置字段值无效。", 400)
            wand.config[key] = setting
        else:
            reject("invalid_field", "未知模拟设置。", 400)
        self._saved_fields += 1
        wand.config_revision += 1
        wand.event("config", "device_config", a=wand.config_revision)
        return wand.public_config()

    def _save_bindings(self, wand, value):
        self._verify(wand, value, revision=wand.bindings_revision)
        if wand.control_mode:
            reject("busy", "模拟魔杖正在工作。", 503)
        doc = validate_bindings(dict(schema_version=2, revision=wand.bindings_revision + 1,
                                     bindings=deepcopy(value["bindings"])))
        asset_ids = {asset["id"] for asset in wand.pov_library["assets"]}
        if any(row["light"]["type"] == "pov" and row["light"]["params"]["asset_id"] not in asset_ids
               for row in doc["bindings"]):
            reject("unknown_pov_asset", "模拟魔杖没有此光绘素材。", 400)
        if self.fault_active("binding_conflict"):
            row = next((r for r in doc["bindings"] if r != wand.bindings[r["id"]]), doc["bindings"][0])
            current = wand.bindings[row["id"]]
            current["enabled"] = not current["enabled"]
            wand.bindings_revision += 1
            wand.event("config", "bindings", source="system", level="warn", a=wand.bindings_revision)
            reject("revision_conflict", "模拟设备端修改了同一绑定。")
        wand.bindings = doc["bindings"]
        wand.bindings_revision = doc["revision"]
        wand.event("config", "bindings", a=wand.bindings_revision)
        return self._bindings(wand)

    def _action(self, wand, value):
        self._verify(wand, value)
        if value.get("request_id") != wand.next_action:
            reject("stale_request", "模拟设备操作序号已变化。")
        key = value["action"]
        receipt = dict(wand.identity, request_id=wand.next_action, accepted=True)
        wand.next_action += 1
        if key in ("reboot", "sta", "ap"):
            if key != "reboot":
                wand.mode = key
            self.reboot(wand.host)
        elif key in ("shutdown", "sleep"):
            wand.online = False
            wand.event("power", key)
        elif key in ("ble", "espnow"):
            setattr(wand, key, value["enabled"])
            wand.event(key, "started" if value["enabled"] else "stopped")
        else:
            reject("unsupported", "未知模拟设备操作。", 400)
        return receipt

    def _execute(self, wand, path, value):
        self._verify(wand, value, revision=wand.bindings_revision)
        if value.get("request_id") != wand.next_request:
            reject("stale_request", "模拟执行序号已变化。")
        if wand.control_mode:
            reject("busy", "模拟魔杖正在工作。")
        stop = path == runtime_log.PATHS["stop"]
        preview = path == runtime_log.PATHS["preview"]
        number = value.get("gesture")
        if not stop and (type(number) is not int or number not in range(13)):
            reject("invalid_gesture", "模拟手势编号须为 0～12。", 400)
        trigger = 0 if stop else wand.event_seq + 1
        wand.next_request += 1
        outcome = "stopped" if stop else self._trigger(wand, number, trigger, "preview" if preview else "tool",
                                                       value.get("binding") if preview else None)
        if stop:
            wand.event("light", "stopped", source="tool")
        wand.receipt = dict(request_id=value["request_id"], client_token=value["client_token"],
                            outcome=outcome, trigger_id=trigger, function_ok=True, light_ok=True)
        return dict(wand.identity, **wand.receipt)

    @staticmethod
    def _trigger(wand, number, trigger, source, binding=None):
        row = wand.bindings[number] if binding is None else validate_row(binding)
        function, light = row["function"]["type"], row["light"]["type"]
        outcome = ("disabled" if not row["enabled"] else
                   "no_action" if function == light == "none" else "executed")
        wand.last_gesture = wand.event("binding", outcome, source=source, gesture=number, trigger_id=trigger,
                                       function=function, light=light)
        if outcome == "executed" and light != "none":
            wand.event("light", "completed", source=source, gesture=number, trigger_id=trigger,
                       function=function, light=light)
        return outcome

    def emit_gesture(self, host, number):
        if type(number) is not int or number not in range(13):
            raise ValueError("手势编号须为 0～12")
        with self._lock:
            wand = self._wand(host)
            if not wand.managed or wand.control_mode:
                raise DeviceError("当前模拟设备能力或会话不允许触发。")
            if not wand.recognition:
                raise DeviceError("请先在魔杖设置开启识别。")
            trigger = wand.event_seq + 1
            wand.prediction = wand.event("model", "recognized", source="simulation", gesture=number,
                                         trigger_id=trigger, confidence=0.92, threshold=0.6)
            self._trigger(wand, number, trigger, "simulation")
            return trigger

    def reboot(self, host, *, change_address=False):
        """Advance boot identity, preserving confirmed settings, bindings and firmware."""
        with self._lock:
            wand = self._wand(host, reachable=False)
            wand.reboot()
            if change_address or self.scenario == "new_ip":
                suffix = wand.boot
                candidate = f"wand-{suffix}.simulation.invalid"
                while candidate in self.devices:
                    suffix += 1
                    candidate = f"wand-{suffix}.simulation.invalid"
                self.devices.pop(host)
                wand.host = candidate
                self.devices[candidate] = wand
            return wand.host

    def _found(self, wand):
        return discovery.Wand(wand.host, wand.name, wand.device_id, wand.mode, "builtin",
                              rssi=-51, protocol=2 if wand.managed else None,
                              seconds=wand.seconds if wand.managed else None, control=4 if wand.managed else None,
                              require_choice=len(self.devices) > 1, boot_id=wand.boot,
                              firmware="simulated" if wand.managed else "web_only")

    def discover(self, cancel, progress, *, path=None):
        with self._lock:
            if cancel.is_set():
                return discovery.SearchResult(())
            devices = tuple(self._found(wand) for wand in self.devices.values() if self._visible(wand))
            return discovery.SearchResult(devices, "模拟发现 · 未扫描局域网或热点。")

    def find_at(self, host, cancel, progress, *, path=None):
        with self._lock:
            wand = self.devices.get(host)
            devices = (self._found(wand),) if wand and self._visible(wand) and not cancel.is_set() else ()
            return discovery.SearchResult(devices, "模拟地址检查。")

    def check(self, host, *, cancel=None, expected_id=None, expected_boot=None):
        with self._lock:
            if cancel and cancel.is_set():
                return report_for("已取消模拟魔杖检查。")
            wand = self.devices.get(host)
            if wand is None or not self._visible(wand):
                return report_for("模拟魔杖不可达 · 请恢复网络或重新查找。")
            if expected_id not in (None, wand.device_id) or expected_boot not in (None, wand.boot):
                return report_for("模拟魔杖身份或启动周期已变化。", identity_changed=True)
            caps = self._caps(wand)
            features = Features(control=wand.managed, capture=wand.managed)
            session = DeviceSession(host, wand.device_id, wand.boot, "simulated" if wand.managed else "web_only", features)
            state = self._state(wand) if wand.managed else None
            report = report_for("已连接本机模拟魔杖。 " + session.compatibility_text, mode="normal")
            report.update(control=features.control, capture=features.capture, capabilities=caps, state=state,
                          control_state=probe.control_payload(state), network=self._radio(wand), session=session,
                          info=f"Wand V{caps['firmware']}\nBattery: 3.9V, {wand.battery}%",
                          capability_status="supported" if features.capture else "unsupported")
            return report

    def verify(self, wand, cancel, progress, *, check_revision=False):
        with self._lock:
            report = self.check(wand.ip, cancel=cancel, expected_id=wand.device_id, expected_boot=wand.boot_id)
            if report["mode"] != "normal":
                raise discovery.DiscoveryError(report["details"])
            revision = self._wand(wand.ip).bindings_revision if check_revision and report["control"] else None
            return discovery.Checked(wand, report, report["control_state"], revision)

    def find_reconnected(self, device_id, cancel, *, path=None, timeout=None):
        with self._lock:
            return next((wand for wand in self.discover(cancel, None).devices if wand.device_id == device_id), None)

    def read_password(self, client, config, key):
        with self._lock:
            wand = self._wand(client.host)
            if key not in center_device.PASSWORD_FLAGS or wand.public_config() != config or not wand.config[key]:
                raise DeviceError("模拟配置或密码状态已改变，请刷新。")
            return wand.config[key]

    @contextmanager
    def motion_lease(self, host, purpose, expected_id=None):
        with self._lock:
            wand = self._wand(host)
            if not wand.managed or wand.control_mode or expected_id not in (None, wand.device_id):
                raise DeviceError("无法开启模拟运动流，请核对设备和会话。")
            boot = wand.boot
            wand.control_mode = purpose

        failure_observed = False

        def read_fault():
            nonlocal failure_observed
            with self._lock:
                if self._wand(host) is not wand or boot != wand.boot or wand.control_mode != purpose:
                    raise DeviceError("模拟运动流已中断，请重新检查。")
                failed = self.fault_active("capture_error")
                if failed != failure_observed:
                    wand.event("imu", "sample_error" if failed else "recovered", level="error" if failed else "ok")
                    failure_observed = failed
                return failed

        try:
            yield read_fault
        finally:
            with self._lock:
                if wand.boot == boot and wand.control_mode == purpose:
                    wand.control_mode = ""
                    wand.event("imu", "session_finished")

    def prepare_capture(self, host, hostname, directory, gesture, target, mode, seconds, expected_id,
                        cancel, emit, *, recollect=False, lifetime):
        lifetime.check()
        seconds = self.motion_seconds(host, seconds)
        if not self.check(host, expected_id=expected_id)["capture"]:
            raise DeviceError("当前模拟魔杖采集不可用。")
        with lifetime.write() if recollect else nullcontext():
            session = prepare_capture(host, hostname, directory, gesture, target, mode, seconds, expected_id,
                                      cancel, emit, read_capabilities=self.get_capabilities, check_capture=self.check,
                                      recollect=recollect, session_factory=SimulatedCapture)
        return session.bind_simulation(self, host, lifetime, expected_id)

    def prepare_trial(self, host, hostname, directory, gesture, selected, seconds, expected_id, cancel, emit,
                      *, lifetime):
        lifetime.check()
        seconds = self.motion_seconds(host, seconds)
        if cancel.is_set() or not self.check(host, expected_id=expected_id)["capture"]:
            raise DeviceError("当前模拟魔杖试练不可用。")
        emit("trial_context", message="模拟试练 · 使用预设分类结果；截取、验证和记录使用正常流程")
        return SimulatedTrial(hostname, directory, gesture, emit, max_seconds=seconds).bind_simulation(
            self, host, lifetime, expected_id
        )

    def motion_seconds(self, host, requested):
        with self._lock:
            wand = self._wand(host)
            if not wand.managed:
                raise DeviceError("模拟旧固件固定 3 秒，不能配置全局时长或使用独立运动流。")
            if requested > wand.capture_seconds:
                raise DeviceError(f"模拟设备最长 {wand.capture_seconds:g} 秒，请先同步时长或升级。")
            return requested

    def observe_motion(self, host, cancel, emit, *, port=None, expected_id=None, lifetime):
        stream = uuid4().hex
        seq = 0
        # Match the real observer's window because Tk may discard older updates.
        frames = deque(maxlen=600)
        with self.motion_lease(host, "view", expected_id) as read_fault:
            while not cancel.wait(.05):
                lifetime.check()
                flags = 2 if read_fault() else 0
                frames.extend(sample(i, stream, i % 100 - 20, flags=flags) for i in range(seq, seq + 5))
                seq += 5
                emit("frames", frames=list(frames))

    def network_check(self, client, operation, cancel, cursors, caps, emit, *, session=None):
        if operation == "measure":
            return "模拟场景尚未提供外部稳定性测量，可读取模拟网络状态及断线记录。"
        if cancel.is_set():
            return None
        value = network_diagnostics.read_snapshot(client, cursors, events=operation == "events")
        status = value["status"]
        if session and any((session.device_id != status["device_id"], session.boot_id != status["boot_id"])):
            raise DeviceError("模拟设备身份或启动周期已变化，请重新检查。")
        if not cancel.is_set():
            emit("snapshot", value)
        return None

    def upgrade_target(self, client, identity):
        with self._lock:
            wand = self._wand(client.host)
            if wand.device_id != identity or wand.control_mode:
                raise DeviceError("模拟升级目标已改变，或设备仍在工作。")
            if not wand.managed:
                if not wand.hotspot_visible:
                    raise DeviceError("模拟旧固件只支持专用热点升级，当前热点不可见。旧识别上限固定 3 秒。")
                if wand.mode != "ap":
                    raise DeviceError("模拟旧固件只支持专用热点升级。请从模拟控制面板切到热点。旧识别上限固定 3 秒。")
                # The sandbox can inspect this baseline in memory. The legacy
                # HTTP interface itself does not expose bindings or settings.
                caps = dict(self._caps(wand), model_bundle_sha256=wand.model_bundle,
                            pov_library_sha256=wand.pov_library["pov_library_sha256"],
                            inference_max_motion_ms=3000)
                target = dict(id=wand.device_id, boot=wand.boot, caps=caps,
                              bindings=deepcopy(self._bindings(wand)), settings=self._settings(wand))
            else:
                target = upgrade_flow.capture_device(client, identity)
            route = "模拟家庭 Wi-Fi" if wand.mode == "sta" else "模拟专用热点"
            return target, route

    def prepare_demo_upgrade(self, client, identity, storage, seconds=3):
        with client.lifetime.write() if client.lifetime else nullcontext():
            return upgrade.prepare_demo_upgrade(self, client, identity, storage, seconds)

    def prepare_file_upgrade(self, client, identity, storage, path, known):
        return upgrade.prepare_file_upgrade(self, client, identity, storage, path, known)

    def install_firmware(self, job, client, host, path, cancel, emit, *, resume=False, lifetime):
        with self._firmware_install:
            return upgrade.install(self, job, client, host, path, cancel, emit, resume=resume, lifetime=lifetime)

    def transfer_upgrade(self, host, target, route):
        with self._lock:
            if self.upgrade_target(self.client(host), target["id"]) != (target, route):
                raise DeviceError("模拟升级目标或网络已改变。")
            wand = self._wand(host)
            self.writes["firmware_uploads"] += 1
            if self.fault_active("upload_interrupted"):
                wand.event("ota", "interrupted", level="error")
                raise DeviceError("模拟固件上传中断 · 请核验上次任务。")

    def apply_upgrade(self, host, target, route, expected, version):
        with self._lock:
            if self.upgrade_target(self.client(host), target["id"]) != (target, route):
                raise DeviceError("模拟升级目标或网络已改变 · 请核验上次任务。")
            wand = self._wand(host)
            if expected["pov"] != wand.pov_library["pov_library_sha256"]:
                raise DeviceError("模拟升级未提供目标光绘素材。")
            wand.managed = True
            wand.seconds = expected["seconds"]
            wand.capture_seconds = expected["capture"]
            wand.model_bundle = expected["bundle"]
            if self.fault_active("wrong_version"):
                version += "-unexpected"
            wand.version = version
            wand.firmware_digest = expected["elf"]
            updated = self.reboot(host)
            wand.event("ota", "completed")
            return updated

    def install_template(self, host, binding_rows, *, expected_id, expected_boot, expected_revision, package=None):
        """Apply a verified template through the same binding and fault state."""
        with self._lock:
            wand = self._wand(host)
            if self.fault_active("template_error"):
                wand.event("binding", "failed", level="error")
                raise DeviceError("模拟模板安装失败 · 当前绑定已保留。")
            if package is not None:
                if not wand.managed or wand.control_mode:
                    raise DeviceError("当前模拟设备不支持模板同步，或运动会话尚未结束。")
                self._verify(wand, dict(device_id=expected_id, boot_id=expected_boot,
                                        expected_revision=expected_revision), revision=wand.bindings_revision)
                if binding_rows != wand.bindings:
                    raise DeviceError("模拟设备绑定已改变，请重新准备。")
                receipt = templates.validate(package, wand.device_id)
                wand.template = dict(receipt, package=deepcopy(package))
                wand.seconds = wand.capture_seconds = receipt["seconds"]
                self.writes["template_installs"] += 1
                updated = self.reboot(host)
                wand.event("model", "template_installed", source="simulation")
                return updated
            return self.client(host).save_binding(dict(device_id=expected_id, boot_id=expected_boot,
                                                       expected_revision=expected_revision, bindings=binding_rows))
