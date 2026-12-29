"""Model-install v1 with a read-before-write and active identity verification."""
from dataclasses import dataclass
from hashlib import sha256
import math
from pathlib import Path
import re
from struct import Struct, error as StructError
import time

from console.bindings.binding_drafts import inspect_device
from console.device.device_client import DeviceError, UnsupportedDevice
from console.models.model_package import validate_model_package
from console.capture.smooth_preprocessing import PROFILE_ID, PROFILE_HASH, validate_seconds


VERSION = 1
PATH = "/api/device/model"
MAX_MODEL_BYTES = 57344
HEADER = Struct("<4sI32s32s4f")
IDENTITY = re.compile("[0-9a-f]{12}")
DIGEST = re.compile("[0-9a-f]{64}")
UPGRADE_MESSAGE = "此固件不支持模型上传，请先到「模型与固件」选择配套的本地基础固件 .bin 并更新。"


def supports(capabilities):
    version = capabilities.get("model_install_version")
    return type(version) is int and version == VERSION


def uint32(value):
    return type(value) is int and 0 <= value <= 0xffffffff


@dataclass(frozen=True)
class Payload:
    content: bytes
    digest: str
    model_sha256: str
    bundle_sha256: str


def encode(result_path, seconds):
    package = validate_model_package(result_path)
    if package["preprocess_id"] != PROFILE_ID or package["preprocess_hash"] != PROFILE_HASH:
        raise ValueError("模型安装只支持 smooth100-v3。请使用本轮 V3 训练产物。")
    weights = Path(package["_model_path"]).read_bytes()
    if not 1 <= len(weights) <= MAX_MODEL_BYTES:
        raise ValueError(f"模型超过配套固件的 {MAX_MODEL_BYTES} 字节上限。")
    if sha256(weights).hexdigest() != package["model_sha256"]:
        raise ValueError("模型权重已变化，请重新读取训练结果。")
    mean, std = package["mean"], package["std"]
    try:
        header = HEADER.pack(b"MWM1", round(validate_seconds(seconds) * 1000),
                             bytes.fromhex(PROFILE_HASH), bytes.fromhex(package["model_bundle_sha256"]),
                             *mean, *std)
    except (OverflowError, StructError) as exc:
        raise ValueError("模型归一化参数超出固件范围。") from exc
    values = HEADER.unpack(header)[4:]
    if not all(math.isfinite(value) for value in values) or min(values[2:]) <= 0:
        raise ValueError("模型归一化参数转换为固件浮点格式后无效。")
    content = header + weights
    return Payload(content, sha256(content).hexdigest(), package["model_sha256"], package["model_bundle_sha256"])


def validate_status(value, identity):
    if not isinstance(value, dict) or value.get("device_id") != identity:
        raise DeviceError("设备身份不一致，已停止模型安装。")
    if (not supports(value) or not uint32(value.get("boot_id"))
            or type(value.get("storage_available")) is not bool
            or value.get("max_model_bytes") != MAX_MODEL_BYTES
            or not isinstance(value.get("active_model_kind"), str)):
        raise DeviceError("模型安装状态响应不完整，请检查基础固件。")
    for key in ("active_model_install_sha256", "pending_model_install_sha256",
                "active_model_sha256", "active_model_bundle_sha256"):
        digest = value.get(key)
        if not isinstance(digest, str) or (digest and not DIGEST.fullmatch(digest)):
            raise DeviceError(f"设备返回的模型标识异常：{key}")
    return value


def read_status(client, identity):
    return validate_status(client.request("GET", PATH), identity)


def active(state, payload):
    if state["active_model_install_sha256"] != payload.digest:
        return False
    model, bundle = state["active_model_sha256"], state["active_model_bundle_sha256"]
    if (state["active_model_kind"] != "personal" or not model or not bundle
            or (payload.model_sha256 and model != payload.model_sha256)
            or (payload.bundle_sha256 and bundle != payload.bundle_sha256)):
        raise DeviceError("设备读回的模型摘要与已激活负载不一致，请保留现场并重新检查。")
    return True


def checked_status(client, identity):
    if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
        raise DeviceError("请先连接并核实魔杖身份。")
    if not supports(inspect_device(client, identity)):
        raise UnsupportedDevice(UPGRADE_MESSAGE)
    return read_status(client, identity)


def install(client, identity, payload, cancel, emit, *, reconnect,
            load_payload=None, before_upload=None, before_reboot=None):
    """Send at most one upload and one reboot. A user retry first reads again."""
    state = checked_status(client, identity)
    if active(state, payload):
        return state
    pending = state["pending_model_install_sha256"]
    if pending and pending != payload.digest:
        raise DeviceError("设备已有另一份待激活模型。请先核对设备状态，已停止安装。")
    if cancel.is_set():
        raise DeviceError("已停止模型安装，可重新读取设备后重试。")
    if not pending:
        if not state["storage_available"]:
            raise DeviceError("设备的模型存储暂不可用。训练结果已保存，可稍后重试。")
        upload = load_payload() if load_payload is not None else payload
        if cancel.is_set():
            raise DeviceError("已停止模型安装，可重新读取设备后重试。")
        emit("phase", message="正在向已核对的设备上传模型…")
        if before_upload is not None:
            before_upload()
        try:
            status, value = client.post_model(upload.content, identity, state["boot_id"], payload.digest)
        except DeviceError as error:
            if error.status is not None:
                raise
            state = read_status(client, identity)
            if active(state, payload):
                return state
            if state["pending_model_install_sha256"] != payload.digest:
                raise error
        else:
            state = validate_status(value, identity)
            if status == 200 and active(state, payload):
                independently_read = read_status(client, identity)
                if active(independently_read, payload):
                    return independently_read
                raise DeviceError("设备上传回执与独立回读不一致，请重新核验。")
            if status != 202 or state["pending_model_install_sha256"] != payload.digest:
                raise DeviceError("设备未确认待激活的模型摘要。请回读后再重试。")

    if cancel.is_set():
        raise DeviceError("模型已保存在设备，等待激活。重新尝试会先回读。")
    state = read_status(client, identity)
    if active(state, payload):
        return state
    if state["pending_model_install_sha256"] != payload.digest:
        raise DeviceError("待激活模型已变化，已停止重启。")
    telemetry = client.request("GET", "/api/device/telemetry")
    if (telemetry.get("device_id") != identity or not uint32(telemetry.get("boot_id"))
            or telemetry["boot_id"] != state["boot_id"] or not uint32(telemetry.get("next_action"))):
        raise DeviceError("设备身份或启动状态已变化，回读后才能继续。")
    if cancel.is_set():
        raise DeviceError("已停止重启；待激活模型可在回读后继续。")
    if before_reboot is not None:
        before_reboot()
    emit("phase", message="设备已保存待激活模型，正在重启并回读…")
    try:
        client.request("POST", "/api/device/actions", {
            "device_id": identity, "boot_id": state["boot_id"],
            "request_id": telemetry["next_action"], "action": "reboot",
        })
    except DeviceError as error:
        if error.status is not None:
            raise
    verified = validate_status(reconnect(identity, payload, cancel), identity)
    if not active(verified, payload):
        raise DeviceError("尚未读到目标模型已激活。")
    return verified


def await_activation(client, identity, payload, cancel, *, find_client, timeout=60, interval=1):
    deadline = time.monotonic() + timeout
    while not cancel.is_set() and time.monotonic() < deadline:
        try:
            state = read_status(client, identity)
        except DeviceError:
            replacement = find_client(identity, cancel)
            if replacement is not None:
                client = replacement
        else:
            if active(state, payload):
                return state
        cancel.wait(min(interval, max(0, deadline - time.monotonic())))
    raise DeviceError("尚未读到目标模型已激活。训练结果已保存，可重新连接后核验或重试。")
