"""Build an isolated wand firmware and upload it using ElegantOTA 3.x.

Only ``upload_firmware`` changes the device.  HTTP requests bypass system
proxies; no function changes the computer's Wi-Fi configuration.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import urlencode, urlsplit
import uuid

from app_paths import BUNDLE, CONSOLE_SCRIPTS, bundled_python, python_environment
from process_job import tool_process


FIRMWARE_ENV = "esp32-s3-fh4r2"
OTA_PARTITION_BYTES = 0x1E0000
PIO_EXECUTABLE = Path.home() / ".platformio/penv/bin/pio"
NETWORK_TIMEOUT = 3.0
OTA_WAIT_SECONDS = 300.0
RECONNECT_SECONDS = 60.0
POLL_SECONDS = 1.0
EXCLUDED = {".git", ".vscode", ".pio", ".cache", "__pycache__", ".pytest_cache", ".ruff_cache"}


class DeploymentError(RuntimeError):
    """A build or upload failed without an automatic retry."""


class DeploymentCancelled(DeploymentError):
    """The user cancelled before flash writing began."""


class LegacyFirmwareError(DeploymentError):
    """Only a confirmed missing capability endpoint means legacy firmware."""


class IdentityMismatch(DeploymentError):
    """The control and motion endpoints belong to different devices."""


def _emit(emit, event, **payload):
    if emit is not None:
        emit(event, **payload)


def _cancelled(cancel):
    if cancel.is_set():
        raise DeploymentCancelled("操作已取消；此前生成的文件保留。")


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
    if "ESP32 OTA Ready" in body:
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


def check_wand(host, http_port=80, tcp_port=8080, *, cancel=None, expected_id=None):
    """Probe independent transports. An HTML timeout cannot veto a verified stream."""
    cancel = cancel or threading.Event()
    result = dict(web=False, tcp=False, mode="unknown", info="", capture=False,
                  capabilities=None, capability_status="unknown", network=None)
    details = []
    hostname, port = _target(host, http_port)
    caps = None
    try:
        for attempt in range(2):
            if cancel.is_set():
                return result
            try:
                caps = get_capabilities(host, http_port)
                break
            except (OSError, http.client.HTTPException):
                if attempt:
                    raise
                cancel.wait(1)
        if cancel.is_set() or (expected_id is not None and caps.get("device_id","") != expected_id):
            return result
        result.update(mode="normal", capability_status="supported", capabilities=caps)
        details.append("设备编号 " + (caps.get("device_id") or "旧协议未提供"))
        _read_hello(hostname, caps)
        result["capture"] = True
        details.append("独立运动通道握手通过。")
    except LegacyFirmwareError:
        result["capability_status"] = "legacy"
    except IdentityMismatch as exc:
        result.update(mode="unknown", capabilities=None,capability_status="unknown",details=str(exc))
        return result
    except (OSError, http.client.HTTPException, DeploymentError, ValueError, TypeError, KeyError) as exc:
        details.append(("运动通道暂不可用" if caps else "暂未确认设备能力") + f"（{exc}）")

    if cancel.is_set() or (expected_id and not caps):
        return result
    if caps and caps.get("network_version") == 1:
        from device_client import DeviceClient, DeviceError
        try:
            address = f"[{hostname}]" if ":" in hostname else hostname
            network = DeviceClient(f"{address}:{port}", timeout=NETWORK_TIMEOUT).network_status()
            if network["device_id"] != caps["device_id"]:
                result.update(capture=False, capabilities=None, capability_status="unknown")
                raise DeviceError("设备身份已改变，请重新检查")
            result["network"] = network
            details.append("当前模式 " + network["mode"].upper())
        except (DeviceError, ValueError) as exc:
            details.append(f"网络诊断暂不可用（{exc}）")

    # The full page is optional. Only a positively identified legacy console
    # may offer migration. A 404 alone can also be an OTA or unrelated service.
    try:
        page = _root_mode(host, http_port)
        result["web"] = page == "normal"
        if page == "ota":
            result.update(mode="ota", capture=False, capabilities=None, capability_status="unknown")
            details.append("设备正在 OTA，普通服务已暂停。")
        elif page == "normal":
            result["mode"] = page
            details.append("已访问魔杖 Web 控制台。")
            if not caps and result["capability_status"] == "legacy":
                details.append("旧固件尚未提供独立采集通道，请先更新第四版支持。")
        else:
            details.append("未识别到魔杖网页。")
    except (OSError, http.client.HTTPException, DeploymentError) as exc:
        details.append(f"控制台网页未读完（{exc}），其他通道独立检查。")
    if not result["web"] and result["capability_status"] == "legacy":
        result["capability_status"] = "unknown"
    if not cancel.is_set() and result["mode"] != "ota":
        try:
            result["info"] = _read_info(host, tcp_port)
            result["tcp"] = True
            details.append("TCP 8080 信息通道已连接。" if "Build Time:" in result["info"] else
                           "TCP 8080 已连接，但设备信息不完整。")
        except (OSError, DeploymentError) as exc:
            details.append(f"TCP 8080 信息通道暂不可用（{exc}）")
    result["details"] = "\n".join(details)
    return result


def get_capabilities(host, http_port=80):
    """A read-only capability query never starts the sensor."""
    status, body = _get(host, "/api/capabilities", http_port)
    return parse_capabilities(status, body)


def parse_capabilities(status, body):
    from preprocessing import PROFILE_HASH, PROFILE_ID
    if status == 404:
        raise LegacyFirmwareError("魔杖尚未提供第二版采集能力接口")
    if status != 200:
        raise DeploymentError(f"能力接口返回 HTTP {status}，请稍后重新检查")
    try:
        value = json.loads(body)
    except ValueError as error:
        raise DeploymentError("设备未提供有效采集能力信息") from error
    if (not isinstance(value, dict) or value.get("capture_protocol") != 2
            or not isinstance(value.get("supported_preprocess"), list)):
        raise DeploymentError("采集协议不是第二版")
    from preprocessing_v3 import PROFILE_HASH as V3_HASH, PROFILE_ID as V3_ID
    capture_hash = value.get("capture_preprocess_hash", value.get("preprocess_hash"))
    maximum = value.get("capture_max_motion_ms", value.get("max_motion_ms"))
    known_v2 = capture_hash == PROFILE_HASH and maximum == 3000 and PROFILE_ID in value.get("supported_preprocess", [])
    known_v3 = (capture_hash == V3_HASH and type(maximum) is int
                and maximum in range(1000, 5001, 500) and V3_ID in value.get("supported_preprocess", []))
    if value.get("sample_hz") != 100 or not (known_v2 or known_v3):
        raise DeploymentError("设备与电脑的采集预处理版本不一致，请更新采集支持")
    if (value.get("network_version") or "device_id" in value) and (not isinstance(value.get("device_id"), str) or
                                         not re.fullmatch(r"[0-9a-fA-F]{12}",value["device_id"])):
        raise DeploymentError("设备身份无效")
    if type(value.get("capture_port")) is not int or not 1 <= value["capture_port"] <= 65535:
        raise DeploymentError("设备采集端口无效")
    return value


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _finite(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def validate_training_result(result_path: Path, data_dir: Path):
    """Reject partial, mismatched, or stale artifacts before building/uploading."""
    result_path, data_dir = Path(result_path).resolve(), Path(data_dir).resolve()
    try:
        manifest = json.loads(result_path.read_text(encoding="utf-8"))
        if manifest.get("preprocess_id") == "smooth100-v3":
            from model_package import validate_model_package, validate_recipe_current
            validate_model_package(result_path)
            validate_recipe_current(result_path, data_dir)
            return manifest
        if manifest.get("schema_version") != 1 or manifest.get("status") != "complete":
            raise DeploymentError("训练结果尚未完整生成，不能上传。")
        if manifest.get("classes") != 13:
            raise DeploymentError("本工具只接受原有 13 类手势模型。")
        recorded_dir = manifest.get("data_dir")
        if recorded_dir and Path(recorded_dir).resolve() != data_dir:
            raise DeploymentError("训练结果不属于当前手势目录。")
        for field in ("mean", "std"):
            values = manifest.get(field)
            if not isinstance(values, list) or len(values) != 2 or not all(_finite(x) for x in values):
                raise DeploymentError(f"训练参数 {field} 必须包含两个有限数值。")
        if any(value <= 0 for value in manifest["std"]):
            raise DeploymentError("归一化标准差必须大于零。")
        for name, shape in (("input", [1, 100, 2]), ("output", [1, 13])):
            spec = manifest.get(name, {})
            if spec.get("shape") != shape or spec.get("dtype") != "int8":
                raise DeploymentError(f"模型 {name} 的形状或数据类型不兼容当前固件。")
            if not _finite(spec.get("scale")) or spec["scale"] <= 0:
                raise DeploymentError(f"模型 {name} 的量化比例无效。")
            zero = spec.get("zero_point")
            if type(zero) is not int or not -128 <= zero <= 127:
                raise DeploymentError(f"模型 {name} 的量化零点无效。")
        filename = manifest.get("model_file")
        if not isinstance(filename, str) or Path(filename).name != filename:
            raise DeploymentError("模型文件必须位于本次训练结果目录中。")
        model = (result_path.parent / filename).resolve()
        if model.parent != result_path.parent or not model.is_file():
            raise DeploymentError("本次训练模型文件不存在或路径无效。")
        with model.open("rb") as handle:
            if handle.read(8)[4:] != b"TFL3":
                raise DeploymentError("模型不是有效的 TensorFlow Lite 文件。")
        if _sha256(model) != manifest.get("model_sha256"):
            raise DeploymentError("模型文件已变化，请重新训练。")
        hashes = manifest.get("dataset_sha256", {})
        counts = manifest.get("counts", {})
        expected_csvs = {f"{gesture}.csv" for gesture in range(13)}
        actual_csvs = {path.name for path in data_dir.iterdir() if path.is_file() and path.suffix.lower() == ".csv"}
        if actual_csvs != expected_csvs:
            unexpected = sorted(actual_csvs - expected_csvs)
            missing = sorted(expected_csvs - actual_csvs)
            raise DeploymentError(f"当前目录的 CSV 文件集合与训练要求不一致；多余文件：{unexpected}；缺少文件：{missing}。")
        for gesture in range(13):
            key = str(gesture)
            if type(counts.get(key)) is not int or counts[key] <= 0:
                raise DeploymentError(f"缺少手势 {gesture} 的有效训练样本记录。")
            filename = f"{gesture}.csv"
            dataset = data_dir / filename
            if not dataset.is_file() or hashes.get(filename) != _sha256(dataset):
                raise DeploymentError(f"{filename} 与训练时不一致；请重新训练后上传。")
        if manifest.get("dataset_version") == 2:
            from dataset_v2 import validate_dataset
            from preprocessing import PROFILE_HASH, PROFILE_ID, PROFILE
            current = validate_dataset(data_dir, require_complete=True)
            if (manifest.get("capture_protocol") != 2 or manifest.get("preprocess_id") != PROFILE_ID
                    or manifest.get("preprocess_hash") != PROFILE_HASH
                    or manifest.get("preprocess_profile") != PROFILE):
                raise DeploymentError("模型的第二版预处理信息不一致")
            if manifest.get("raw_snapshot") != current.get("raw_snapshot"):
                raise DeploymentError("原始样本记录已变化，请重新训练后上传")
        return manifest
    except DeploymentError:
        raise
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise DeploymentError(f"无法验证训练结果：{exc}") from exc


def _source_hashes(root):
    hashes = {}
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED)
        for filename in sorted(files):
            if filename in EXCLUDED or filename.endswith((".pyc", ".pyo")):
                continue
            path = Path(directory) / filename
            hashes[str(path.relative_to(root))] = _sha256(path)
    return hashes


def _validate_firmware(path):
    path = Path(path)
    if not path.is_file() or not 0 < path.stat().st_size <= OTA_PARTITION_BYTES:
        raise DeploymentError(f"固件不存在、为空或超过 OTA 分区容量（{OTA_PARTITION_BYTES} 字节）。")
    _validate_firmware_bytes(path.read_bytes())


def _validate_firmware_bytes(content):
    # An ESP32 bootloader has the same image/chip header as an application.
    # The first application's DROM segment must start with esp_app_desc_t.
    if (not 288 <= len(content) <= OTA_PARTITION_BYTES or content[0] != 0xE9
            or not 1 <= content[1] <= 16 or int.from_bytes(content[12:14], "little") != 9
            or int.from_bytes(content[32:36], "little") != 0xABCD5432
            or not 256 <= int.from_bytes(content[28:32], "little") <= len(content)-32):
        raise DeploymentError("读取后的固件内容不是可上传的 ESP32-S3 应用，请重新生成固件。")


def local_pio_command():
    pio = str(PIO_EXECUTABLE) if PIO_EXECUTABLE.is_file() else shutil.which("pio")
    if not pio:
        raise DeploymentError("未找到 PlatformIO，请先安装或配置 pio。")
    return [pio]


def prepare_firmware(firmware_dir: Path, result_path: Path | None, build_dir: Path, cancel: threading.Event, emit,
                     *, max_seconds=None, preserve_model=False, pov_library=None, build_jobs=2):
    """Copy working sources, embed the matching model, then build in isolation."""
    firmware_dir, build_dir = Path(firmware_dir).resolve(), Path(build_dir).resolve()
    result_path = Path(result_path).resolve() if result_path is not None else None
    _cancelled(cancel)
    manifest = None
    if result_path is not None:
        try:
            raw_manifest = json.loads(result_path.read_text(encoding="utf-8"))
            dataset_dir = Path(raw_manifest["data_dir"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DeploymentError("训练结果缺少原始手势目录，无法制作固件。") from exc
        if preserve_model:
            from model_package import validate_model_package
            manifest = validate_model_package(result_path)
        else:
            manifest = validate_training_result(result_path, dataset_dir)
    if max_seconds is not None:
        from preprocessing_v3 import validate_seconds
        max_seconds = validate_seconds(max_seconds)
    if type(build_jobs) is not int or not 1 <= build_jobs <= 4:
        raise DeploymentError("固件编译并行数须为 1～4")
    if build_dir == firmware_dir or firmware_dir in build_dir.parents:
        raise DeploymentError("构建目录必须在原固件工程之外。")
    if build_dir.exists():
        raise DeploymentError("构建目录已存在，请使用新的目录；不会复用旧固件。")
    if not (firmware_dir / "platformio.ini").is_file():
        raise DeploymentError("缺少兼容的固件源码及 platformio.ini。")
    env = None
    if BUNDLE:
        core = BUNDLE / "platformio"
        launcher = CONSOLE_SCRIPTS / "pio_offline.py"
        libraries = firmware_dir / ".pio" / "libdeps" / FIRMWARE_ENV
        if not all(path.is_dir() for path in (core / "packages", core / "platforms", libraries)):
            raise DeploymentError("离线工具链、开发平台或固件库缺失。请重新解压完整的 Windows ZIP。")
        if not launcher.is_file():
            raise DeploymentError("离线编译入口缺失。请重新解压完整的 Windows ZIP。")
        command = [str(bundled_python()), str(launcher)]
        env = {key: value for key, value in python_environment().items()
               if not key.upper().startswith("PLATFORMIO_")}
        env.update(PLATFORMIO_SETTING_ENABLE_TELEMETRY="false",
                   PLATFORMIO_SETTING_CHECK_PLATFORMIO_INTERVAL="0",
                   PLATFORMIO_SETTING_CHECK_PLATFORMS_INTERVAL="0",
                   PLATFORMIO_SETTING_CHECK_LIBRARIES_INTERVAL="0",
                   PLATFORMIO_DISABLE_PROGRESSBAR="true")
    else:
        command = local_pio_command()
    before = _source_hashes(firmware_dir)
    build_dir.mkdir(parents=True, exist_ok=False)
    snapshot = build_dir / "source"

    def ignore(directory, names):
        _cancelled(cancel)
        return [name for name in names if name in EXCLUDED or name.endswith((".pyc", ".pyo"))]

    _emit(emit, "phase", message="正在复制当前固件源码，保留原工程不变……")
    shutil.copytree(firmware_dir, snapshot, ignore=ignore)
    libraries = firmware_dir / ".pio" / "libdeps"
    if libraries.is_dir():
        shutil.copytree(libraries, snapshot / ".pio" / "libdeps", ignore=ignore)
    _cancelled(cancel)
    pov_identity = None
    source_pov = snapshot / "src/APP/pov-library.json"
    if pov_library is not None or source_pov.exists():
        from pov_library import load_library, save_library, validate_library, write_firmware_catalog
        selected_pov = validate_library(pov_library) if pov_library is not None else load_library(source_pov)
        pov_identity = write_firmware_catalog(snapshot, selected_pov)
        save_library(build_dir / "pov-library.json", selected_pov)
    if max_seconds is not None:
        (snapshot / "src/Model/gesture_runtime_policy.h").write_text(
            '#pragma once\n#define GESTURE_MAX_MOTION_MS ' + str(round(max_seconds * 1000)) + '\n', encoding="utf-8")
    if manifest is not None:
        model_bytes = (result_path.parent / manifest["model_file"]).read_bytes()
        if hashlib.sha256(model_bytes).hexdigest() != manifest["model_sha256"]:
            raise DeploymentError("复制期间模型文件发生变化，请重新制作固件。")
        header = snapshot / "src" / "Model" / "gesture_model.h"
        model_lines = ["  " + ", ".join(f"0x{x:02x}" for x in model_bytes[i:i + 12]) + "," for i in range(0, len(model_bytes), 12)]
        header.write_text("#pragma once\nalignas(16) const unsigned char gesture_model_tflite[] = {\n" + "\n".join(model_lines) + f"\n}};\nconst unsigned int gesture_model_tflite_len = {len(model_bytes)};\n", encoding="utf-8")
        inference = snapshot / "src" / "Model" / "gesture_inference.cpp"
        source = inference.read_text(encoding="utf-8")
        for symbol, values in (("kMean", manifest["mean"]), ("kStd", manifest["std"])):
            literals = []
            for value in values:
                literal = format(float(value), ".9g")
                if "." not in literal and "e" not in literal.lower():
                    literal += ".0"
                literals.append(literal + "f")
            source, count = re.subn(rf"constexpr\s+float\s+{symbol}\s*\[\s*2\s*\]\s*=\s*\{{[^}}]*\}}\s*;", f"constexpr float {symbol}[2] = {{{', '.join(literals)}}};", source)
            if count != 1:
                raise DeploymentError(f"固件中的 {symbol} 定义不符合预期，已停止。")
        source, count = re.subn(r"constexpr\s+int\s+kNumClasses\s*=\s*\d+\s*;", "constexpr int kNumClasses = 13;", source)
        if count != 1:
            raise DeploymentError("固件中的类别数定义不符合预期，已停止。")
        inference.write_text(source, encoding="utf-8")
        profile_header = snapshot / "src/Model/gesture_model_profile.h"
        if manifest.get("dataset_version") == 3:
            from preprocessing_v3 import PROFILE_ID, PROFILE_HASH
            profile_header.write_text(
                '#pragma once\n#define GESTURE_MODEL_PREPROCESS_VERSION 3\n'
                + '#define GESTURE_MODEL_PREPROCESS_NAME "' + PROFILE_ID + '"\n'
                + '#define GESTURE_MODEL_PREPROCESS_HASH "' + PROFILE_HASH + '"\n', encoding="utf-8")
        elif manifest.get("preprocess_id") == "resample100-v2":
            from preprocessing import PROFILE_ID, PROFILE_HASH
            if not profile_header.exists():
                raise DeploymentError("固件源码不支持第二版预处理，请先更新源码")
            profile_header.write_text(
                '#pragma once\n#define GESTURE_MODEL_PREPROCESS_VERSION 2\n'
                + '#define GESTURE_MODEL_PREPROCESS_NAME "' + PROFILE_ID + '"\n'
                + '#define GESTURE_MODEL_PREPROCESS_HASH "' + PROFILE_HASH + '"\n', encoding="utf-8")
        elif profile_header.exists():
            profile_header.write_text('#pragma once\n#define GESTURE_MODEL_PREPROCESS_VERSION 1\n'
                                      '#define GESTURE_MODEL_PREPROCESS_NAME "legacy100-v1"\n'
                                      '#define GESTURE_MODEL_PREPROCESS_HASH "legacy100-v1"\n', encoding="utf-8")
        with profile_header.open("a", encoding="utf-8") as handle:
            handle.write('#define GESTURE_MODEL_KIND "personal"\n')
            handle.write('#define GESTURE_MODEL_SHA256 "' + manifest["model_sha256"] + '"\n')
            handle.write('#define GESTURE_MODEL_BUNDLE_SHA256 "' + manifest.get("model_bundle_sha256", "") + '"\n')
    elif max_seconds is not None:
        identity = source_model_identity(snapshot)
        profile_header = snapshot / "src/Model/gesture_model_profile.h"
        with profile_header.open("a", encoding="utf-8") as handle:
            handle.write('\n#undef GESTURE_MODEL_SHA256\n#undef GESTURE_MODEL_BUNDLE_SHA256\n')
            handle.write('#define GESTURE_MODEL_SHA256 "' + identity["model_sha256"] + '"\n')
            handle.write('#define GESTURE_MODEL_BUNDLE_SHA256 "' + identity["model_bundle_sha256"] + '"\n')
    (build_dir / "source-hashes.json").write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")
    logfile = build_dir / "build.log"
    _emit(emit, "phase", message="正在编译包含新模型的固件……" if manifest else "正在编译采集支持固件，保留原模型与识别方式……")
    _emit(emit, "log", message=f"完整编译日志：{logfile}")
    _cancelled(cancel)
    with ExitStack() as stack:
        log = stack.enter_context(logfile.open("wb"))
        if BUNDLE:
            def copy_component(source, destination):
                _cancelled(cancel)
                return shutil.copy2(source, destination)

            toolchain = build_dir / "platformio"
            toolchain.mkdir()
            stack.callback(shutil.rmtree, toolchain)
            for name in ("packages", "platforms"):
                shutil.copytree(core / name, toolchain / name, copy_function=copy_component)
            env["PLATFORMIO_CORE_DIR"] = str(toolchain)
        _cancelled(cancel)
        with tool_process([*command, "run", "-j", str(build_jobs), "-d", str(snapshot), "-e", FIRMWARE_ENV],
                          stdout=log, stderr=subprocess.STDOUT, env=env) as process:
            while process.poll() is None:
                if cancel.wait(0.2):
                    _cancelled(cancel)
    if _source_hashes(firmware_dir) != before:
        raise DeploymentError("原固件工程在制作过程中发生变化；本次构建不用于上传。")
    if process.returncode:
        raise DeploymentError(f"固件编译失败（退出码 {process.returncode}）。完整日志：{logfile}")
    _cancelled(cancel)
    artifact = snapshot / ".pio" / "build" / FIRMWARE_ENV / "firmware.bin"
    _validate_firmware(artifact)
    if BUNDLE and manifest:
        image = artifact.read_bytes()
        bundle = manifest.get("model_bundle_sha256")
        if not isinstance(bundle, str) or not re.fullmatch("[0-9a-f]{64}", bundle) or bundle.encode("ascii") not in image:
            raise DeploymentError(f"编译镜像内缺少与训练结果匹配的模型包标识。完整日志：{logfile}")
    destination = build_dir / "firmware.bin"
    shutil.copy2(artifact, destination)
    identity = manifest if manifest else source_model_identity(snapshot) if max_seconds is not None else {}
    (build_dir / "firmware.json").write_text(json.dumps({"environment": FIRMWARE_ENV, "firmware_sha256": _sha256(destination), "kind": "model" if manifest else "capture_support", "model_sha256": identity.get("model_sha256"), "model_bundle_sha256": identity.get("model_bundle_sha256"), "pov_library_sha256": pov_identity, "max_motion_ms": round(max_seconds * 1000) if max_seconds is not None else 3000, "training_result": str(result_path) if result_path else None, "preprocess_id": manifest.get("preprocess_id", "legacy100-v1") if manifest else "legacy100-v1", "bytes": destination.stat().st_size}, indent=2), encoding="utf-8")
    _emit(emit, "log", message=f"固件已生成：{destination}（{destination.stat().st_size} 字节）")
    return destination


def prepare_capture_firmware(firmware_dir: Path, build_dir: Path, cancel, emit):
    """Build stream support without replacing the source model or its profile."""
    return prepare_firmware(firmware_dir, None, build_dir, cancel, emit)


def source_model_identity(firmware_dir):
    """Identity of the explicit built-in source model, never inferred from a device."""
    root = Path(firmware_dir)
    model_dir = root / "src/Model"
    try:
        header = (model_dir / "gesture_model.h").read_text(encoding="utf-8")
        source = (model_dir / "gesture_inference.cpp").read_text(encoding="utf-8")
        profile = (model_dir / "gesture_model_profile.h").read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise DeploymentError(f"缺少兼容固件源文件：{Path(error.filename).name}") from error
    body = re.search(r"gesture_model_tflite\s*\[\s*\]\s*=\s*\{(.*?)\}", header, re.S)
    if not body:
        raise DeploymentError("无法核验工程内置模型数组")
    model = bytes(int(token, 16) for token in re.findall(r"0x([0-9a-fA-F]{2})\b", body[1]))
    if len(model) < 8 or model[4:8] != b"TFL3":
        raise DeploymentError("工程内置模型无效")
    descriptor = {"identity_version": "builtin-source-v1", "model_sha256": hashlib.sha256(model).hexdigest(),
                  "preprocess_id": "legacy100-v1", "threshold": 0.6}
    for key, symbol in (("mean", "kMean"), ("std", "kStd")):
        found = re.search(rf"{symbol}\s*\[\s*2\s*\]\s*=\s*\{{([^}}]*)\}}", source)
        if not found:
            raise DeploymentError("内置模型的归一化参数无法核验")
        descriptor[key] = [float(v.strip().rstrip("fF")) for v in found[1].split(",")]
    if not re.search(r"#define\s+GESTURE_MODEL_PREPROCESS_VERSION\s+1\b", profile):
        raise DeploymentError("工程当前不是可确认的内置模型，不能作为采集支持固件覆盖设备")
    descriptor["model_bundle_sha256"] = hashlib.sha256(
        json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return descriptor


def preservation_model(capabilities, search_roots, firmware_dir):
    """Resolve exactly the installed package; None means verified built-in model."""
    identity = capabilities.get("model_bundle_sha256")
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise DeploymentError("设备没有可验证的模型身份。请先按第三版规则训练，再通过“手势上传”完成首次迁移。")
    builtin = source_model_identity(firmware_dir)
    if capabilities.get("model_preprocess") == "legacy100-v1" and identity == builtin["model_bundle_sha256"]:
        return None
    from model_package import validate_model_package
    candidates = set()
    for root in search_roots:
        root = Path(root)
        if root.exists():
            candidates.update(root.glob("**/.gesture-trainer/runs/*/training-result.json"))
            candidates.update(root.glob(".gesture-trainer/runs/*/training-result.json"))
    for path in sorted(candidates):
        try:
            manifest = validate_model_package(path)
            if manifest.get("model_bundle_sha256") == identity and manifest.get("preprocess_id") == "smooth100-v3":
                return path
        except (ValueError, OSError, RuntimeError):
            continue
    raise DeploymentError("未找到设备当前个人模型的完整本地备份；为避免覆盖，已停止更新。")


def verify_built_identity(build_info, package, seconds):
    """Bind the produced image to the package selected before compilation."""
    if (build_info.get("model_bundle_sha256") != package.get("model_bundle_sha256")
            or build_info.get("model_sha256") != package.get("model_sha256")
            or build_info.get("max_motion_ms") != round(float(seconds)*1000)):
        raise DeploymentError("编译产物与所选模型或时长不一致；已停止，未进入 OTA。")


def _post_firmware(host, port, firmware, emit):
    hostname, selected_port = _target(host, port)
    boundary = "----WandTrainer" + uuid.uuid4().hex
    prefix = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"firmware.bin\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode("ascii")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
    conn = http.client.HTTPConnection(hostname, selected_port, timeout=45)
    try:
        conn.putrequest("POST", "/ota/upload")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(len(prefix) + len(firmware) + len(suffix)))
        conn.putheader("Connection", "close")
        conn.endheaders()
        conn.send(prefix)
        for start in range(0, len(firmware), 16384):
            chunk = firmware[start:start + 16384]
            conn.send(chunk)
            _emit(emit, "progress", value=min(99, int((start + len(chunk)) * 100 / len(firmware))))
        conn.send(suffix)
        response = conn.getresponse()
        return response.status, response.read(8192).decode("utf-8", "replace")
    finally:
        conn.close()


def upload_firmware(host: str, firmware_path: Path, cancel, emit, ota_host="192.168.4.1", http_port=80, tcp_port=8080, *, preflight=None, expected_firmware_sha256=None, expected_device_id=None, expected_model_bundle=None, expected_pov_library=None, expected_bindings_revision=None, resume_ota_only=False):
    """Upload once.  Cancellation cannot interrupt the flash-critical section."""
    _cancelled(cancel)
    firmware_path = Path(firmware_path)
    _validate_firmware(firmware_path)
    firmware = firmware_path.read_bytes()  # Immutable bytes for MD5 and upload.
    _validate_firmware_bytes(firmware)
    if expected_firmware_sha256 is not None and hashlib.sha256(firmware).hexdigest() != expected_firmware_sha256:
        raise DeploymentError("待上传固件与本次构建记录不一致；未连接或更新魔杖。请重新制作固件。")
    if preflight is not None and not callable(preflight):
        raise DeploymentError("上传前检查必须是可调用函数。")
    _emit(emit, "phase", message="正在检查魔杖并进入 OTA 模式……")
    try:
        mode = _root_mode(host, http_port)
    except (OSError, http.client.HTTPException):
        mode = "unknown"
    if resume_ota_only and mode != "ota":
        raise DeploymentError("等待进入 OTA 的魔杖热点，不会重发进入升级请求。")
    ready_host = host if mode == "ota" else ota_host
    if mode != "ota":
        if mode != "normal":
            raise DeploymentError("未识别到所选魔杖的正常控制台或 OTA 页面；未发送升级命令。")
        # An unrelated device may already expose an OTA page at ota_host.
        # Always command the selected normal device into OTA first.
        _cancelled(cancel)
        hostname, _ = _target(host, http_port)
        with socket.create_connection((hostname, tcp_port), timeout=NETWORK_TIMEOUT) as conn:
            conn.sendall(b"ota\n")
    _emit(emit, "phase", message="请将电脑连接到魔杖热点；程序正在等待 OTA 页面（可取消）……")
    deadline = time.monotonic() + OTA_WAIT_SECONDS
    while True:
        _cancelled(cancel)
        try:
            if _root_mode(ready_host, http_port) == "ota":
                break
        except (OSError, http.client.HTTPException):
            pass
        if time.monotonic() >= deadline:
            raise DeploymentError("等待魔杖热点超时；未上传固件。连接热点后可重新尝试。")
        cancel.wait(POLL_SECONDS)
    # Network switching may take minutes; revalidate the pinned training result
    # and dataset at the last safe point before beginning a flash operation.
    if preflight is not None:
        preflight()
    if expected_device_id is not None:
        if not isinstance(expected_device_id, str) or not re.fullmatch(r"[0-9a-fA-F]{12}", expected_device_id):
            raise DeploymentError("待更新魔杖的设备身份格式无效；未开始写入。")
        try:
            identity_status, identity_body = _get(ready_host, "/api/ota/identity", http_port)
            identity = json.loads(identity_body) if identity_status == 200 else None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise DeploymentError("无法在 OTA 模式确认同一支魔杖，已停止写入。") from exc
        if not isinstance(identity, dict) or identity.get("device_id", "").lower() != expected_device_id.lower():
            raise DeploymentError("OTA 页面不属于刚才检查的魔杖，已停止写入。")
        if expected_model_bundle is not None and identity.get("model_bundle_sha256") != expected_model_bundle:
            raise DeploymentError("OTA 设备当前模型已变化，停止写入。")
        if expected_pov_library is not None and identity.get("pov_library_sha256") != expected_pov_library:
            raise DeploymentError("OTA 设备当前光绘库已变化，停止写入。")
        if expected_bindings_revision is not None and identity.get("bindings_revision") != expected_bindings_revision:
            raise DeploymentError("进入 OTA 前手势绑定已变化，停止写入。")
    _cancelled(cancel)
    _emit(emit, "critical", active=True)
    try:
        # A cancel already queued while the GUI was receiving ``critical`` must
        # still win before the first flash-changing request leaves this process.
        _cancelled(cancel)
        _emit(emit, "phase", message="正在写入固件，请保持供电和网络连接；此阶段不能取消。")
        query = urlencode({"mode": "fw", "hash": hashlib.md5(firmware).hexdigest()})
        status, body = _get(ready_host, "/ota/start?" + query, http_port, timeout=15)
        if status != 200 or body.strip() != "OK":
            raise DeploymentError(f"魔杖拒绝开始 OTA（HTTP {status}）：{body.strip()}")
        status, body = _post_firmware(ready_host, http_port, firmware, emit)
        if status != 200 or body.strip() != "OK":
            raise DeploymentError(f"固件上传未成功（HTTP {status}）：{body.strip()}。未自动重试。")
        _emit(emit, "progress", value=100)
    except (OSError, http.client.HTTPException) as exc:
        raise DeploymentError(f"OTA 连接中断，写入结果未确认：{exc}。请检查设备后再重试；程序不会自动重发。") from exc
    finally:
        _emit(emit, "critical", active=False)
    _emit(emit, "phase", message="固件上传成功，等待重启后的正常控制台；如有需要请切回原 Wi-Fi……")
    deadline = time.monotonic() + RECONNECT_SECONDS
    while time.monotonic() < deadline and not cancel.is_set():
        for candidate in dict.fromkeys((host, ready_host)):
            try:
                if _root_mode(candidate, http_port) == "normal":
                    info = _read_info(candidate, tcp_port)
                    if "Build Time:" in info:
                        return {"uploaded": True, "reconnected": True, "info": info}
            except (OSError, http.client.HTTPException, DeploymentError):
                pass
        cancel.wait(POLL_SECONDS)
    return {"uploaded": True, "reconnected": False, "info": "固件已上传；尚未确认正常重启。连接恢复后请点击魔杖检查，并实际验证手势识别。"}
