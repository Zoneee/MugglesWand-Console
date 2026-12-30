"""State stored by a simulated wand across device sessions and reboots."""

from collections import deque
from dataclasses import dataclass, field
from time import monotonic

from console.bindings import pov_library as pov
from console.device.center_device import PASSWORD_FLAGS


def initial_config():
    return {
        "ble": "模拟魔杖", "ap": "Simulated Wand", "ap-pass": "demo-only",
        "wifi": "模拟家庭网络", "wifi-pass": "demo-only",
        "mqtt": "", "mqtt-port": 1883, "mqtt-user": "", "mqtt-pass": "",
    }


def initial_bindings():
    return [
        dict(id=i, enabled=True, function=dict(type="none", parameter=""),
             light=dict(type="none", params={}))
        for i in range(13)
    ]


@dataclass
class SimulatedWand:
    device_id: str
    host: str
    name: str
    version: str = "5.0-alpha"
    managed: bool = True
    battery: int = 76
    charging: bool = False
    mode: str = "sta"
    hotspot_visible: bool = True
    online: bool = True
    boot: int = 1
    started: float = field(default_factory=monotonic)
    firmware_digest: str = ""
    seconds: float = 3.0
    capture_seconds: float = 5.0
    template: dict = field(default_factory=dict)
    model_bundle: str = "a" * 64
    pov_library: dict = field(default_factory=pov.builtin_library)
    config: dict = field(default_factory=initial_config)
    active_wifi: str = "模拟家庭网络"
    config_revision: int = 0
    recognition: bool = False
    debug: bool = False
    settings_revision: int = 0
    bindings: list = field(default_factory=initial_bindings)
    bindings_revision: int = 0
    ble: bool = True
    espnow: bool = False
    control_mode: str = ""
    next_action: int = 1
    next_request: int = 1
    receipt: dict | None = None
    last_gesture: dict | None = None
    prediction: dict | None = None
    events: deque = field(default_factory=lambda: deque(maxlen=256))
    event_seq: int = 0
    network_events: deque = field(default_factory=lambda: deque(maxlen=64))
    network_seq: int = 0
    network_losses: int = 0
    network_loss_at: int = 0
    recovery_ms: int = 0

    @property
    def uptime(self):
        return int((monotonic() - self.started) * 1000)

    @property
    def identity(self):
        return dict(device_id=self.device_id, boot_id=self.boot)

    def event(self, category, code, *, source="system", level="ok", gesture=-1, trigger_id=0,
              function="none", light="none", **fields):
        self.event_seq += 1
        row = dict(seq=self.event_seq, ms=self.uptime, category=category, code=code, source=source,
                   level=level, gesture=gesture, trigger_id=trigger_id, function=function, light=light, **fields)
        self.events.append(row)
        return row

    def network_event(self, kind):
        now = self.uptime
        if kind == "lost_ip":
            self.network_losses += 1
            self.network_loss_at = now
        elif kind == "recovered":
            self.recovery_ms = now - self.network_loss_at
        self.network_seq += 1
        self.network_events.append(dict(seq=self.network_seq, at_ms=now, kind=kind, mode=self.mode,
                                        duration_ms=self.recovery_ms if kind == "recovered" else 0))
        self.event("network", kind)

    def public_config(self):
        return dict(self.identity, management_version=1, revision=self.config_revision,
                    **{k: v for k, v in self.config.items() if k not in PASSWORD_FLAGS},
                    **{flag: bool(self.config[key]) for key, flag in PASSWORD_FLAGS.items()})

    def reboot(self):
        self.boot += 1
        self.started = monotonic()
        self.active_wifi = self.config["wifi"]
        self.control_mode = ""
        self.next_action = self.next_request = 1
        self.events.clear()
        self.network_events.clear()
        self.event_seq = self.network_seq = self.network_losses = self.network_loss_at = self.recovery_ms = 0
        self.receipt = self.last_gesture = self.prediction = None
        self.event("system", "boot")
        self.network_event("got_ip" if self.mode == "sta" else "ap_ready")
