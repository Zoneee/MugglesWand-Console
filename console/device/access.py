"""Device operations selected by the Console when it starts a session."""

from contextlib import nullcontext
import json
import webbrowser
from threading import Lock

from console.capture.service import prepare_capture
from console.device import center_device, probe, wand_discovery as discovery
from console.device.device_client import DeviceClient, DeviceError, UnsupportedDevice, address, observe_motion
from console.device.session import DeviceSession, Features, report_for
from console.diagnostics.network_panel import run_network_check
from console.firmware import upgrade_flow
from console.inference.service import prepare_trial


class DeviceAccess:
    """Operations shared by the seven pages. Unimplemented operations fail closed."""

    def unavailable(self, *args, **kwargs):
        raise UnsupportedDevice("当前模拟场景尚未提供此操作。")

    client = check = get_capabilities = unavailable
    discover = find_at = verify = find_reconnected = unavailable
    observe_motion = terminal = network_check = read_password = open_web = install_firmware = unavailable
    prepare_capture = prepare_trial = build_firmware = unavailable

    def remember(self, wand, path):
        """Persist a verified address when the backend uses device history."""

    def snapshot(self, client, identity, manual=False, *, config_session=None):
        return center_device.snapshot(client, identity, manual, config_session=config_session, read_info=None)


class RealDeviceAccess(DeviceAccess):
    mode = "real"

    def __init__(self, client_factory=DeviceClient):
        self.client_factory = client_factory

    def client(self, host, *, lifetime=None):
        client = self.client_factory(host)
        if isinstance(client, DeviceClient):
            client.lifetime = lifetime
        return client

    def check(self, host, **options):
        return probe.check_wand(host, **options)

    def get_capabilities(self, host):
        return probe.get_capabilities(host)

    def discover(self, *args, **kwargs):
        return discovery.discover(*args, **kwargs)

    def find_at(self, *args, **kwargs):
        return discovery.find_at(*args, **kwargs)

    def verify(self, *args, **kwargs):
        return discovery.verify(*args, **kwargs)

    def find_reconnected(self, *args, **kwargs):
        return discovery.find_reconnected(*args, **kwargs)

    def remember(self, wand, path):
        discovery.remember(wand, path)

    def snapshot(self, client, *args, **kwargs):
        return center_device.snapshot(client, *args, **kwargs)

    def observe_motion(self, host, cancel, emit, **options):
        return observe_motion(host, cancel, emit, **options)

    def terminal(self, host, cancel, commands, emit, *, lifetime):
        return center_device.terminal(host, cancel, commands, emit, lifetime=lifetime)

    def network_check(self, *args, **kwargs):
        return run_network_check(*args, **kwargs)

    def read_password(self, client, config, key):
        return center_device.read_password(client, config, key)

    def open_web(self, host):
        hostname, port = address(host)
        return webbrowser.open("http://" + (f"[{hostname}]" if ":" in hostname else hostname) + f":{port}/")

    def prepare_capture(self, *args, lifetime, **kwargs):
        lifetime.check()
        session = prepare_capture(*args, read_capabilities=self.get_capabilities,
                                  check_capture=lambda host: self.check(host, cancel=lifetime.cancel), **kwargs)
        session.lifetime = lifetime
        return session

    def prepare_trial(self, *args, lifetime, **kwargs):
        lifetime.check()
        session = prepare_trial(*args, read_capabilities=self.get_capabilities, **kwargs)
        session.lifetime = lifetime
        return session

    def build_firmware(self, *args, **kwargs):
        return upgrade_flow.build(*args, **kwargs)

    def install_firmware(self, *args, lifetime, **kwargs):
        lifetime.check()
        return upgrade_flow.install(*args, write_guard=lifetime.write, **kwargs)


class _SimulationClient(DeviceClient):
    def __init__(self, access, lifetime):
        super().__init__(access.host, retry_reads=False)
        self.access = access
        self.lifetime = lifetime

    def _exchange(self, method, path, body, headers):
        if self.lifetime:
            self.lifetime.check()
        with self.lifetime.write() if self.lifetime and method != "GET" else nullcontext():
            return self.access.exchange(method, path, body)


class SimulationDeviceAccess(DeviceAccess):
    """In-process demonstration device. Additional scenarios can override operations."""

    mode = "simulation"
    host = "wand.simulation.invalid"
    identity = "000000000012"
    boot = 1

    def __init__(self):
        self._lock = Lock()
        self._settings = dict(api_version=4, revision=0, recognition_enabled=False, debug_enabled=False)

    def client(self, host, *, lifetime=None):
        if host != self.host:
            raise DeviceError("请在模拟模式下选择模拟魔杖。")
        return _SimulationClient(self, lifetime)

    def get_capabilities(self, host):
        self.client(host)
        return dict(device_id=self.identity, device_control_version=4)

    def state(self):
        return dict(self._settings, settings_revision=self._settings["revision"],
                    actual_mode="recognition" if self._settings["recognition_enabled"] else "stopped",
                    transitioning=False, resume_required=False, network=dict(boot_id=self.boot))

    def exchange(self, method, path, body):
        with self._lock:
            if method == "GET":
                if path == "/api/capabilities":
                    return 200, self.get_capabilities(self.host)
                if path == "/api/device/state":
                    return 200, self.state()
                if path == "/api/device/settings":
                    return 200, dict(self._settings)
            if (method, path) == ("PUT", "/api/device/settings"):
                value = json.loads(body)
                if value["expected_revision"] != self._settings["revision"]:
                    raise DeviceError("模拟设备设置版本已变化，请刷新。", status=409)
                self._settings.update(recognition_enabled=value["recognition_enabled"],
                                      debug_enabled=value["debug_enabled"],
                                      revision=self._settings["revision"] + 1)
                return 200, probe.control_payload(self.state())
        return self.unavailable()

    def check(self, host, *, cancel=None, expected_id=None, expected_boot=None):
        self.client(host)
        if cancel and cancel.is_set():
            return report_for("已取消模拟魔杖检查。")
        if expected_id not in (None, self.identity) or expected_boot not in (None, self.boot):
            return report_for("模拟魔杖身份或启动周期已变化。", identity_changed=True)
        state = self.client(host).state()
        result = report_for("已连接本机模拟魔杖。当前场景支持设备状态和识别偏好。", mode="normal")
        result.update(control=True, capabilities=self.get_capabilities(host), state=state,
                      control_state=probe.control_payload(state),
                      session=DeviceSession(host=host, device_id=self.identity, boot_id=self.boot,
                                            firmware="managed_legacy", features=Features(control=True)))
        return result

    def _wand(self):
        return discovery.Wand(self.host, "模拟魔杖", self.identity, boot_id=self.boot,
                              firmware="managed_legacy", control=4)

    def discover(self, cancel, progress, *, path=None):
        return discovery.SearchResult(() if cancel.is_set() else (self._wand(),))

    def find_at(self, host, cancel, progress, *, path=None):
        self.client(host)
        return self.discover(cancel, progress, path=path)

    def verify(self, wand, cancel, progress, *, check_revision=False):
        report = self.check(wand.ip, cancel=cancel, expected_id=wand.device_id, expected_boot=wand.boot_id)
        if report["mode"] != "normal":
            raise discovery.DiscoveryError(report["details"])
        return discovery.Checked(wand, report, report["control_state"])

    def find_reconnected(self, device_id, cancel, *, path=None, timeout=None):
        if device_id == self.identity and not cancel.is_set():
            return self._wand()
