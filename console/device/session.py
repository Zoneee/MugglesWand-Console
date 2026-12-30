"""The checked device facts handed to the application session owner."""

from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Lock

from console.device.device_client import DeviceError


FIRMWARE_LABELS = {
    "simulated": "模拟固件",
    "model_v1": "模型安装 v1 固件",
    "managed_legacy": "可管理旧版固件",
    "capture_legacy": "兼容采集的旧版固件",
    "web_only": "原版网页固件",
    "unknown": "固件能力待确认",
    "ota": "OTA 升级模式",
}

_COMPATIBILITY = {
    "simulated": "可试用本机设备管理、绑定和采集。",
    "model_v1": "此固件提供模型安装 v1。须核实设备及模型存储后，才能在训练页上传个人模型。",
    "managed_legacy": "此旧版支持设备控制。请按已通过的连接检查使用网页、设备控制或采集。上传个人模型需配套的模型安装 v1 固件。",
    "capture_legacy": "此旧版可使用已通过握手的独立采集，原有网页可继续使用。设备控制及模型安装需对应接口。",
    "web_only": "可以打开魔杖网页，使用其自带的设置、绑定和运动查看。桌面独立采集、控制和模型安装需要配套固件。",
    "unknown": "暂未核实固件能力。请检查网络、使用「查找魔杖」重新搜索，或手动核对地址。",
    "ota": "请到「模型与固件」继续已核实的升级任务，或等待魔杖回到正常模式。",
}


def firmware_level(caps, *, web_only=False):
    caps = caps or {}
    model = caps.get("model_install_version")
    control = caps.get("device_control_version")
    if type(model) is int and model == 1 and caps.get("device_id"):
        return "model_v1"
    if type(control) is int and control == 4 and caps.get("device_id"):
        return "managed_legacy"
    if caps.get("capture_protocol") == 2:
        return "capture_legacy"
    return "web_only" if web_only else "unknown"


@dataclass(frozen=True)
class Features:
    web: bool = False
    control: bool = False
    capture: bool = False
    model_install: bool = False

@dataclass(frozen=True)
class DeviceSession:
    host: str = ""
    device_id: str = ""
    boot_id: int | None = None
    firmware: str = "unknown"
    features: Features = Features()
    model_storage: bool | None = None

    @property
    def firmware_label(self):
        return FIRMWARE_LABELS[self.firmware]

    @property
    def compatibility_text(self):
        return _COMPATIBILITY[self.firmware]

    @property
    def model_ready(self):
        return self.features.model_install and self.model_storage is True


def report_for(details="", *, mode="unknown", identity_changed=False):
    """A complete compatibility result even after cancellation or an identity conflict."""
    return dict(web=False, tcp=False, control=False, capture=False, model_install=False, mode=mode, info="",
                capability_status="unknown", capabilities=None, network=None, state=None, control_state=None,
                identity_changed=identity_changed, details=details,
                session=DeviceSession(firmware="ota" if mode == "ota" else "unknown"))


class SessionEnded(DeviceError):
    """A retired session cannot start new device work."""


class DeviceLifetime:
    """Arbitrate retirement and write start on one lock, without blocking Tk."""

    def __init__(self):
        self.cancel = Event()
        self._lock = Lock()
        self._writes = 0

    def check(self):
        if self.cancel.is_set():
            raise SessionEnded("设备会话已结束，请重新连接。")

    @property
    def writing(self):
        with self._lock:
            return bool(self._writes)

    def retire(self):
        with self._lock:
            if self._writes:
                return False
            self.cancel.set()
            return True

    @contextmanager
    def write(self):
        with self._lock:
            self.check()
            self._writes += 1
        try:
            yield
        finally:
            with self._lock:
                self._writes -= 1
