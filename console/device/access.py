"""Device operations selected by the Console when it starts a session."""

import webbrowser

from console.capture.service import prepare_capture
from console.device import center_device, probe, wand_discovery as discovery
from console.device.device_client import DeviceClient, UnsupportedDevice, address, observe_motion
from console.diagnostics.network_panel import run_network_check
from console.firmware import upgrade_flow
from console.inference.service import prepare_trial
from console.simulation.device import SimulatedOperations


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


class SimulationDeviceAccess(SimulatedOperations, DeviceAccess):
    """The shared simulated access boundary for the seven Console pages."""
