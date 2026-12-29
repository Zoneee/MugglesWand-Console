"""Read-only identification and transport capabilities, independent of deployment."""
from dataclasses import replace
import http.client
import json
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from console.device.identity import DeviceChanged, inspect_device, state_boot, verify_boot
from console.device.session import DeviceSession, Features, firmware_level, report_for

from console.device.device_client import DeviceClient, DeviceError

NETWORK_TIMEOUT = 3.0


class DeploymentError(RuntimeError):
    """A build or upload failed without an automatic retry."""


class LegacyFirmwareError(DeploymentError):
    """Only a confirmed missing capability endpoint means legacy firmware."""


class IdentityMismatch(DeploymentError):
    """The control and motion endpoints belong to different devices."""


def _target(host, default_port):
    text = str(host).strip()
    parts = urlsplit(text if "://" in text else "http://" + text)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise DeploymentError("魔杖地址须为 IP、主机名或 http:// 地址。")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise DeploymentError("魔杖地址不能包含网页路径、查询参数或片段。")
    try:
        return parts.hostname, parts.port or default_port
    except ValueError as exc:
        raise DeploymentError("魔杖端口无效。") from exc


def _get(host, path, port=80, timeout=NETWORK_TIMEOUT):
    hostname, selected_port = _target(host, port)
    conn = http.client.HTTPConnection(hostname, selected_port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        response = conn.getresponse()
        return response.status, response.read(512 * 1024).decode("utf-8", "replace")
    finally:
        conn.close()


def _root_mode(host, port=80):
    status, body = _get(host, "/", port)
    if status != 200:
        return "unknown"
    if "ESP32 OTA Ready" in body and "/update" in body:
        return "ota"
    if "Muggles" in body and ("/ws" in body or "IMU" in body):
        return "normal"
    return "unknown"


def _read_info(host, tcp_port=8080):
    hostname, _ = _target(host, 80)
    chunks = []
    with socket.create_connection((hostname, tcp_port), timeout=NETWORK_TIMEOUT) as conn:
        conn.sendall(b"info\n")
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and sum(map(len, chunks)) < 32768:
            conn.settimeout(max(0.05, deadline - time.monotonic()))
            try:
                data = conn.recv(4096)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
            if b"Build Time:" in b"".join(chunks) and b"ESP-NOW:" in b"".join(chunks):
                break
    return b"".join(chunks).decode("utf-8", "replace").strip()


def _read_hello(hostname, capabilities):
    with socket.create_connection((hostname, capabilities["capture_port"]), timeout=NETWORK_TIMEOUT) as stream:
        stream.settimeout(NETWORK_TIMEOUT)
        with stream.makefile("rb") as reader:
            hello = json.loads(reader.readline(513))
    if not isinstance(hello, dict):
        raise DeploymentError("运动通道握手格式无效")
    if hello.get("type") == "error" and hello.get("code") == "busy":
        raise DeploymentError("采集通道正被另一窗口占用，请先停止其他采集会话")
    if hello.get("type") != "hello" or hello.get("protocol", hello.get("capture_protocol")) != 2:
        raise DeploymentError("运动通道未返回兼容的握手")
    if capabilities.get("network_version") or hello.get("device_id"):
        if not capabilities.get("device_id") or hello.get("device_id") != capabilities["device_id"]:
            raise IdentityMismatch("运动通道与设备接口的身份不一致")
    for field in ("capture_preprocess_hash", "sample_hz", "capture_max_motion_ms"):
        if (field in hello or capabilities.get("network_version")) and field in capabilities and hello.get(field) != capabilities[field]:
            raise DeploymentError("运动通道与设备接口的采样参数不一致")


def _read_control(client, caps, boot):
    """The legacy control payload has a boot marker but no device ID."""
    state = client.state()
    reported_boot = state_boot(state)
    if boot is not None and reported_boot != boot:
        raise IdentityMismatch("控制通道与设备的启动周期不一致，请重新检查")
    inspect_device(client, caps["device_id"])
    verify_boot(client, reported_boot)
    return state, reported_boot


def _model_available(client, caps, boot):
    value = client.request("GET", "/api/device/model")
    current_boot = value.get("boot_id")
    if value.get("device_id") != caps["device_id"] or (
        boot is not None and (type(current_boot) is not int or current_boot != boot)
    ):
        raise IdentityMismatch("模型通道与其他通道的设备或启动周期不一致，请重新检查")
    if (type(value.get("model_install_version")) is not int or value["model_install_version"] != 1
            or type(current_boot) is not int or not 0 <= current_boot <= 0xFFFFFFFF
            or type(value.get("storage_available")) is not bool):
        raise DeviceError("模型安装接口未返回有效状态")
    return current_boot, value["storage_available"]


def check_wand(host, http_port=80, tcp_port=8080, *, cancel=None, expected_id=None, expected_boot=None):
    """Verify independent transports before exposing a checked device session."""
    cancel = cancel or threading.Event()
    hostname, port = _target(host, http_port)
    endpoint = f"[{hostname}]:{port}" if ":" in hostname else f"{hostname}:{port}"
    client = DeviceClient(endpoint, timeout=NETWORK_TIMEOUT, retry_reads=False)
    features = Features()
    report = report_for()
    details = []
    caps = None
    valid_capture = False
    capabilities_missing = False
    try:
        for attempt in range(2):
            if cancel.is_set():
                return report_for("已取消魔杖检查。")
            try:
                caps = get_capabilities(host, http_port)
                valid_capture = True
                break
            except (OSError, http.client.HTTPException):
                if attempt:
                    raise
                cancel.wait(1)
    except LegacyFirmwareError:
        capabilities_missing = True
    except CaptureUnsupported as exc:
        caps = exc.capabilities
        details.append(str(exc))
    except (OSError, http.client.HTTPException, DeploymentError, ValueError, TypeError, KeyError) as exc:
        details.append(f"暂未确认设备能力（{exc}）")

    identity = (caps or {}).get("device_id", "")
    if expected_id is not None and identity != expected_id:
        if caps or capabilities_missing:
            return report_for("地址已不对应所选魔杖，请重新查找。", identity_changed=True)
        return report_for("未能核实所选魔杖身份，请检查网络后重新查找。")
    if cancel.is_set():
        return report_for("已取消魔杖检查。")
    boot = expected_boot
    mode = "normal" if caps else "unknown"
    if caps:
        report.update(capability_status="supported" if valid_capture else "unknown", capabilities=caps)
        details.append("设备编号 " + (identity or "旧协议未提供"))
    state = None
    network = None
    storage = None
    try:
        if valid_capture:
            try:
                _read_hello(hostname, caps)
                features = replace(features, capture=True)
                details.append("独立运动通道握手通过。")
            except IdentityMismatch:
                raise
            except (OSError, http.client.HTTPException, DeploymentError, ValueError, TypeError, KeyError) as exc:
                details.append(f"运动通道暂不可用（{exc}）")

        if caps and caps.get("network_version") == 1 and not cancel.is_set():
            try:
                network = client.network_status()
            except DeviceError as exc:
                details.append(f"网络诊断暂不可用（{exc}）")
            else:
                if network["device_id"] != identity or (boot is not None and network["boot_id"] != boot):
                    raise IdentityMismatch("网络状态来自其他设备或启动周期，请重新检查")
                boot = network["boot_id"]
                details.append("当前模式 " + network["mode"].upper())
        if caps and identity and type(caps.get("device_control_version")) is int and caps["device_control_version"] == 4 and not cancel.is_set():
            try:
                state, boot = _read_control(client, caps, boot)
            except DeviceChanged:
                raise
            except DeviceError as exc:
                details.append(f"设备控制接口暂不可用（{exc}）")
            else:
                features = replace(features, control=True)
        if caps and identity and type(caps.get("model_install_version")) is int and caps["model_install_version"] == 1 and not cancel.is_set():
            try:
                boot, storage = _model_available(client, caps, boot)
            except DeviceError as exc:
                details.append(f"模型安装接口暂不可用（{exc}）")
            else:
                features = replace(features, model_install=True)
                if not storage:
                    details.append("魔杖已提供模型安装 v1，当前模型存储暂不可用。")
    except (IdentityMismatch, DeviceChanged) as exc:
        return report_for(str(exc), identity_changed=True)

    if cancel.is_set():
        return report_for("已取消魔杖检查。")
    try:
        page = _root_mode(host, http_port)
        if page == "ota":
            if expected_id:
                return report_for("设备已切到 OTA，需重新核对升级身份。", identity_changed=True)
            return report_for("设备正在 OTA，普通服务已暂停。", mode="ota")
        if page == "normal":
            mode = "normal"
            features = replace(features, web=True)
            details.append("已访问魔杖 Web 控制台。")
        else:
            details.append("未识别到魔杖网页。")
    except (OSError, http.client.HTTPException, DeploymentError) as exc:
        details.append(f"控制台网页未读完（{exc}），其他通道独立检查。")
    legacy_web = features.web and capabilities_missing
    if legacy_web:
        report["capability_status"] = "legacy"
    if mode == "normal" and not cancel.is_set():
        try:
            report["info"] = _read_info(host, tcp_port)
            report["tcp"] = True
            details.append("TCP 8080 信息通道已连接。" if "Build Time:" in report["info"] else
                           "TCP 8080 已连接，设备信息不完整。")
        except (OSError, DeploymentError) as exc:
            details.append(f"TCP 8080 信息通道暂不可用（{exc}）")

    if cancel.is_set():
        return report_for("已取消魔杖检查。")
    if identity:
        try:
            inspect_device(client, identity)
            if network is not None:
                latest = client.network_status()
                if latest["device_id"] != identity or latest["boot_id"] != boot:
                    raise DeviceChanged("读取期间设备或启动周期已变化，请重新检查")
            elif state is not None and state_boot(state) is not None:
                verify_boot(client, boot)
            elif features.model_install:
                _, storage = _model_available(client, caps, boot)
            elif expected_boot is not None:
                return report_for("未能再次核对所选魔杖的启动周期，请重新检查。")
        except (DeviceChanged, IdentityMismatch) as exc:
            return report_for(str(exc), identity_changed=True)
        except DeviceError:
            return report_for("未能完成设备复核，请重新检查。")
    if cancel.is_set():
        return report_for("已取消魔杖检查。")
    level = firmware_level(caps, web_only=legacy_web)
    session = DeviceSession(host=endpoint, device_id=identity, boot_id=boot,
                            firmware=level, features=features, model_storage=storage)
    details.append(session.compatibility_text)
    report.update(mode=mode, session=session, web=features.web, capture=features.capture, control=features.control,
                  model_install=features.model_install, network=network, state=state,
                  control_state=control_payload(state), details="\n".join(details))
    return report


def control_payload(state):
    if state is None:
        return None
    settings = {key: state[key] for key in ("api_version", "recognition_enabled", "debug_enabled")}
    settings["revision"] = state["settings_revision"]
    return dict(state=state, settings=settings)


def get_capabilities(host, http_port=80):
    """A read-only capability query never starts the sensor."""
    status, body = _get(host, "/api/capabilities", http_port)
    if status == 405:
        raise LegacyFirmwareError("设备没有可读的采集能力接口")
    return parse_capabilities(status, body)


class CaptureUnsupported(DeploymentError):
    def __init__(self, message, data):
        super().__init__(message)
        self.capabilities = data


def _other_capabilities(message, value):
    if (value.get("type") == "capabilities"
            and isinstance(value.get("device_id"), str)
            and re.fullmatch(r"[0-9a-fA-F]{12}", value["device_id"])
            and type(value.get("device_control_version")) is int
            and value["device_control_version"] == 4):
        return CaptureUnsupported(message, value)
    return DeploymentError(message)


def parse_capabilities(status, body):
    from console.capture.raw_preprocessing import PROFILE_HASH, PROFILE_ID
    if status == 404:
        raise LegacyFirmwareError("魔杖尚未提供第二版采集能力接口")
    if status != 200:
        raise DeploymentError(f"能力接口返回 HTTP {status}，请稍后重新检查")
    try:
        value = json.loads(body)
    except ValueError as error:
        raise DeploymentError("设备未提供有效采集能力信息") from error
    if not isinstance(value, dict) or value.get("type", "capabilities") != "capabilities":
        raise DeploymentError("设备未提供有效能力信息")
    if (type(value.get("capture_protocol")) is not int or value["capture_protocol"] != 2
            or not isinstance(value.get("supported_preprocess"), list)):
        raise _other_capabilities("采集协议暂不兼容。", value)
    from console.capture.smooth_preprocessing import PROFILE_HASH as V3_HASH, PROFILE_ID as V3_ID
    capture_hash = value.get("capture_preprocess_hash", value.get("preprocess_hash"))
    maximum = value.get("capture_max_motion_ms", value.get("max_motion_ms"))
    known_v2 = capture_hash == PROFILE_HASH and maximum == 3000 and PROFILE_ID in value.get("supported_preprocess", [])
    known_v3 = (capture_hash == V3_HASH and type(maximum) is int
                and maximum in range(1000, 5001, 500) and V3_ID in value.get("supported_preprocess", []))
    if value.get("sample_hz") != 100 or not (known_v2 or known_v3):
        raise _other_capabilities("设备与电脑的采集预处理版本不一致，请更新采集支持。", value)
    if (value.get("network_version") or "device_id" in value) and (not isinstance(value.get("device_id"), str) or
                                         not re.fullmatch(r"[0-9a-fA-F]{12}",value["device_id"])):
        raise DeploymentError("设备身份无效")
    if type(value.get("capture_port")) is not int or not 1 <= value["capture_port"] <= 65535:
        raise _other_capabilities("设备采集端口无效。", value)
    return value
