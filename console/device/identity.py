"""Identity and boot guards for read-only checks and bound device operations."""

import re

from console.device.device_client import DeviceError


class DeviceChanged(DeviceError):
    """Do not apply results from a different device or boot."""


def inspect_device(client, expected=""):
    caps = client.request("GET", "/api/capabilities")
    identity = caps.get("device_id", "")
    if not isinstance(identity, str) or not re.fullmatch("[0-9a-fA-F]{12}", identity) or (expected and identity != expected):
        raise DeviceChanged("设备身份不一致，已停止。请重新查找魔杖")
    return caps




def state_boot(state):
    """Return a validated boot marker where the firmware protocol supplies it."""
    network = state.get("network")
    boot = network.get("boot_id") if isinstance(network, dict) else None
    return boot if type(boot) is int and 0 <= boot <= 0xFFFFFFFF else None


def verify_boot(client, expected):
    if expected is not None and state_boot(client.state()) != expected:
        raise DeviceChanged("设备已重启，请重新读取设备状态。")
