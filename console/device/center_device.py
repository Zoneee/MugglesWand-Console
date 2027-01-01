"""Bound operations, management telemetry and the console transport."""

from collections import OrderedDict
from contextlib import nullcontext
import queue
import re
import socket
import time

from console.device.console_text import ConsoleLines
from console.device.identity import DeviceChanged, inspect_device, state_boot, verify_boot
from console.device.probe import _read_info
from console.device.device_client import DeviceError, address
from console.diagnostics.runtime_log import SOURCES, fields, gesture_label, label

DISRUPTIVE = {
    "sta": "切换到家庭 Wi-Fi",
    "ap": "切换到魔杖热点",
    "reboot": "重启",
    "shutdown": "关机",
    "sleep": "深度休眠",
}
CONFIG = {
    "ble": "BLE 名称",
    "ap": "热点名称",
    "ap-pass": "热点密码",
    "wifi": "家庭 Wi-Fi 名称",
    "wifi-pass": "家庭 Wi-Fi 密码",
    "mqtt": "MQTT 主机",
    "mqtt-port": "MQTT 端口",
    "mqtt-user": "MQTT 用户名",
    "mqtt-pass": "MQTT 密码",
}
PASSWORD_FLAGS = {key + "-pass": key + "_password_set" for key in ("ap", "wifi", "mqtt")}
CONFIG_ACTIONS = {
    "reset": "重置全部网络与蓝牙配置",
    "clear-wifi": "清除家庭网络",
    "clear-mqtt": "清除 MQTT",
}
CONFIG_FIELDS = {PASSWORD_FLAGS.get(key, key) for key in CONFIG}
_SAVE_STATES = {"confirmed": "已确认", "unknown": "结果未知", "unattempted": "未尝试"}
_CONFIG_META = {"device_id", "boot_id", "management_version", "revision"}
_CONSOLE_FIELDS = {
    "BLE name": "ble",
    "AP SSID": "ap",
    "AP PASS": "ap-pass",
    "WiFi SSID": "wifi",
    "WiFi PASS": "wifi-pass",
    "MQTT host": "mqtt",
    "MQTT port": "mqtt-port",
    "MQTT user": "mqtt-user",
    "MQTT pass": "mqtt-pass",
}


def info43(text):
    result = {}
    for key, pattern in (
        ("battery", r"Battery: [\d.]+V, ([\d.]+)%"),
        ("voltage", r"Battery: ([\d.]+)V"),
        ("temperature", r"Core Temperature: (-?\d+)"),
        ("rate", r"([-.\d]+)%/h"),
        ("free_heap", r"Internal heap: (\d+)KB"),
        ("uptime_ms", r"System Uptime: (\d+)"),
    ):
        match = re.search(pattern, text)
        if match:
            result[key] = float(match[1]) * {"free_heap": 1024, "uptime_ms": 1000}.get(key, 1)
    if "Battery:" in text:
        result["charging"] = ", Charging," in text
    if "BLE:" in text:
        result["ble"] = "BLE: OFF" not in text
        result["ble_connected"] = bool(re.search(r"BLE: (?:Connected|ON \(connected\))", text, re.I))
    if "ESP-NOW:" in text:
        result["espnow"] = "ESP-NOW: ON" in text
    version = re.search("Wand V([^\\n\\r]+)", text)
    if version:
        result["firmware"] = version[1]
    return result


def managed_read(client, identity, path, boot=None):
    result = client.request("GET", "/api/device/" + path)
    if (
        result.get("management_version") != 1
        or result.get("device_id") != identity
        or type(result.get("boot_id")) is not int
        or boot is not None
        and result["boot_id"] != boot
    ):
        raise DeviceChanged("设备身份或启动周期已变化，请重新检查")
    return result


def read_config(client, ident, boot):
    if type(boot) is not int:
        raise DeviceError("未取得设备启动标识，请重新检查")
    try:
        result = managed_read(client, ident, "config", boot)
    except DeviceChanged:
        raise
    except (DeviceError, OSError) as exc:
        status = f"（HTTP {exc.status}）" if isinstance(exc, DeviceError) and exc.status else ""
        raise DeviceError(f"未能读取设备设置{status}，请检查连接后重试。") from None
    if type(result.get("revision")) is not int or result["revision"] < 0:
        raise DeviceError("缺少设备配置版本，请刷新设备设置")
    return _public_config(result)


def _public_config(data):
    """Keep only known settings and flags. Secret values never enter the UI baseline."""
    flags = PASSWORD_FLAGS.values()
    return {key: value for key, value in data.items()
            if (key in CONFIG_FIELDS or key in _CONFIG_META) and (key not in flags or type(value) is bool)}


def _console_password(conn, config, key):
    """Consume one complete 4.4 response. Keep only the requested secret."""
    conn.sendall(b"config list\n")
    deadline = time.monotonic() + 4
    pending = b""
    remaining = 65536
    seen = set()
    started = False
    password = None
    while remaining and time.monotonic() < deadline:
        conn.settimeout(max(0.01, deadline - time.monotonic()))
        chunk = conn.recv(min(4096, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        pending += chunk
        while b"\n" in pending:
            raw, pending = pending.split(b"\n", 1)
            raw = raw.rstrip(b"\r")
            if raw == b"Device config:":
                if started:
                    raise DeviceError("控制台同时收到多份配置，请稍后再试")
                started = True
                continue
            if not started:
                continue
            if raw == b"Note: changes take effect after reboot.":
                if seen == CONFIG.keys() and password:
                    return password
                raise DeviceError("控制台配置回执不完整，请刷新设备设置后重试")
            # Ignore other console events. Only remove the outer quotes.
            match = re.fullmatch(rb'  ([A-Za-z ]+): (?:"(.*)"|([0-9]+))', raw)
            if not match:
                continue
            field = _CONSOLE_FIELDS.get(match[1].decode("ascii").rstrip())
            if not field:
                continue
            if field in seen or (field == "mqtt-port") != (match[3] is not None):
                raise DeviceError("控制台配置回执异常，请稍后再试")
            seen.add(field)
            value = (match[3] if field == "mqtt-port" else match[2]).decode("utf8")
            if field in PASSWORD_FLAGS:
                if field == key:
                    password = value
            elif field not in config or value != str(config[field]):
                raise DeviceError("控制台与当前设备设置不一致，请刷新设备设置")
    raise DeviceError("未收到完整配置，请检查 TCP 8080 连接后重试")


def read_password(client, config, key):
    """User-initiated read only. No automatic retries of the console command."""
    if key not in PASSWORD_FLAGS or config.get(PASSWORD_FLAGS[key]) is not True:
        raise DeviceError("未确认已设置该密码，请刷新设备设置")

    def check():
        current = read_config(client, config["device_id"], config["boot_id"])
        if current["revision"] != config["revision"] or current.get(PASSWORD_FLAGS[key]) is not True:
            raise DeviceError("设备配置已变化，请刷新设备设置")

    check()
    try:
        with socket.create_connection((client.host, 8080), timeout=4) as conn:
            password = _console_password(conn, config, key)
    except (OSError, UnicodeError):
        raise DeviceError("密码读取失败，请检查 TCP 8080 控制台后重试") from None
    check()
    return password


def snapshot(client, identity, manual=False, *, config_session=None, read_info=_read_info):
    caps = inspect_device(client, identity)
    state = client.state()
    boot = state_boot(state)
    extra = {}
    if caps.get("management_version") == 1:
        try:
            telemetry = managed_read(client, caps["device_id"], "telemetry", boot)
        except DeviceChanged:
            raise
        except (DeviceError, OSError) as exc:
            telemetry = {}
            extra["telemetry_error"] = str(exc)
            inspect_device(client, caps["device_id"])
        if manual or config_session != (caps["device_id"], boot):
            try:
                extra["config"] = read_config(client, caps["device_id"], boot)
            except DeviceChanged:
                raise
            except (DeviceError, OSError) as exc:
                extra["config_error"] = str(exc)
        if caps.get("network_version") == 1:
            try:
                radio = client.network_status()
            except (DeviceError, OSError) as exc:
                extra["network_error"] = str(exc)
            else:
                if radio.get("device_id") != caps["device_id"] or radio.get("boot_id") != boot:
                    raise DeviceChanged("网络状态来自其他设备或启动周期，请重新检查")
                if radio.get("mode") == state["network"].get("mode"):
                    state["network"]["channel"] = radio.get("channel")
    else:
        telemetry = {}
        if manual and read_info and hasattr(client, "host"):
            try:
                telemetry = info43(read_info(client.host))
            except OSError:
                pass
    inspect_device(client, caps["device_id"])
    if caps.get("management_version") != 1 or not telemetry:
        verify_boot(client, boot)
    return dict(
        caps=caps,
        state=state,
        telemetry=telemetry,
        settings={k: state[k] for k in ("recognition_enabled", "debug_enabled", "api_version")}
        | {"revision": state["settings_revision"]},
        **extra,
    )


ESPNOW_JOB = "切换设备直连"
ESPNOW_LABELS = {True: "设备直连（ESP-NOW） · 已开启", False: "设备直连（ESP-NOW） · 已关闭",
                 None: "设备直连（ESP-NOW） · 状态未知"}
ESPNOW_HINTS = {
    "offline": "尚未连接魔杖。请点右上角「查找魔杖」或「检查」。",
    "unsupported": "当前固件不支持在桌面切换设备直连。请查看连接要求。",
    "busy": "魔杖正在处理其他任务。请等待或结束当前任务后重试。",
    "compiling": "固件正在编译。请等待编译结束后再切换设备直连。",
    "unknown": "暂未读到设备直连状态。请刷新状态。",
    "mismatch_sim": "模拟网络不支持开启。请在「模拟面板」应用「热点正常」，再点「检查」。",
    "mismatch_real": "当前 Wi-Fi 频道不支持开启。请查看连接要求。",
    "waiting": "正在切换设备直连，等待魔杖确认。",
    "unconfirmed": "已提交切换，暂未确认结果。请刷新状态后核对。",
    "failed": "未能核实切换结果。请刷新状态后核对。",
    "open": "魔杖已确认设备直连开启。",
    "closed": "魔杖已确认设备直连关闭。",
    "ready": "点击切换。按钮显示魔杖最近一次确认的状态。",
}


def action(client, ident, boot, key, enabled=None):
    current = managed_read(client, ident, "telemetry", boot)
    if key == "sta" and not current["wifi_configured"]:
        raise DeviceError("请先配置家庭 Wi-Fi 并重启")
    if key == "espnow" and enabled and current.get("espnow_allowed") is not True:
        code = "channel" if current.get("espnow_allowed") is False else "unknown"
        raise DeviceError("ESP-NOW 需要在线且处于信道 1", payload={"error": code})
    payload = dict(device_id=ident, boot_id=boot, request_id=current["next_action"], action=key)
    if key in ("ble", "espnow"):
        payload["enabled"] = bool(enabled)
    elif key not in DISRUPTIVE:
        raise DeviceError("未知设备操作")
    ack = client.request("POST", "/api/device/actions", payload)
    if (
        ack.get("device_id") != ident
        or ack.get("boot_id") != boot
        or ack.get("request_id") != payload["request_id"]
        or not ack.get("accepted")
    ):
        raise DeviceError("无法确认设备操作，不会自动重发")
    if key in DISRUPTIVE:
        return None
    for _ in range(5):
        time.sleep(0.4)
        current = managed_read(client, ident, "telemetry", boot)
        if current.get(key) is enabled:
            return current
    raise DeviceError("已受理，服务状态暂未确认，请刷新设备状态",
                      payload={"error": "unconfirmed"} if key == "espnow" else None)


class ConfigSaveError(DeviceError):
    def __init__(self, message, outcomes, *, last_confirmed=None, identity_changed=False):
        self.outcomes = dict(outcomes)
        self.last_confirmed = last_confirmed
        self.identity_changed = identity_changed
        super().__init__(message + "。" + format_config_outcomes(outcomes) + "请刷新设备设置再操作。")


def config_label(key):
    return CONFIG.get(key) or CONFIG_ACTIONS[key]


def format_config_outcomes(outcomes):
    groups = []
    for status, label in _SAVE_STATES.items():
        names = [config_label(key) for key, outcome in outcomes.items() if outcome == status]
        if names:
            groups.append(label + " " + "、".join(names))
    return " · ".join(groups) + "。" if groups else ""


def save_config(client, config, edits):
    ident, boot, revision = (config[key] for key in ("device_id", "boot_id", "revision"))
    if any(key not in CONFIG and key not in CONFIG_ACTIONS for key in edits):
        raise ValueError("未知设置")
    pending = {key: value for key, value in edits.items() if key not in PASSWORD_FLAGS or value}
    outcomes = dict.fromkeys(pending, "unattempted")
    last_confirmed = None
    for key, value in pending.items():
        try:
            current = read_config(client, ident, boot)
        except (DeviceError, OSError) as exc:
            raise ConfigSaveError("写入前未能核对设备设置", outcomes, last_confirmed=last_confirmed,
                                  identity_changed=isinstance(exc, DeviceChanged)) from None
        if current["revision"] != revision:
            raise ConfigSaveError("设备设置版本已改变", outcomes, last_confirmed=last_confirmed)
        outcomes[key] = "unknown"
        try:
            result = client.request(
                "PUT",
                "/api/device/config",
                dict(field=key, value=value, device_id=ident, boot_id=boot, expected_revision=revision),
            )
        except (DeviceError, OSError):
            # A dropped response or firmware error cannot prove the field was untouched.
            raise ConfigSaveError("未取得有效的设备保存回执", outcomes, last_confirmed=last_confirmed) from None
        if result.get("device_id") != ident or type(result.get("boot_id")) is not int or result["boot_id"] != boot:
            raise ConfigSaveError("设备或启动周期已变化", outcomes, last_confirmed=last_confirmed,
                                  identity_changed=True)
        if type(result.get("revision")) is not int or result["revision"] != revision + 1:
            raise ConfigSaveError("设备保存回执版本异常", outcomes, last_confirmed=last_confirmed)
        outcomes[key] = "confirmed"
        last_confirmed = _public_config(result)
        revision += 1
    try:
        result = read_config(client, ident, boot)
    except (DeviceError, OSError) as exc:
        raise ConfigSaveError("最终回读未完成", outcomes, last_confirmed=last_confirmed,
                              identity_changed=isinstance(exc, DeviceChanged)) from None
    if result["revision"] != revision:
        raise ConfigSaveError("最终回读时设置版本已变化", outcomes, last_confirmed=last_confirmed)
    return result


def terminal(host, cancel, commands, emit, *, lifetime=None):
    ip, _ = address(host)
    lines = ConsoleLines()
    with socket.create_connection((ip, 8080), timeout=4) as conn:
        conn.settimeout(0.2)
        emit("终端已连接 · 命令会实际操作当前魔杖")
        while not cancel.is_set():
            try:
                command = commands.get_nowait()
            except queue.Empty:
                pass
            else:
                with lifetime.write() if lifetime else nullcontext():
                    if not cancel.is_set():
                        conn.sendall(command.encode("utf8") + b"\n")
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise DeviceError("终端已断开")
            for line in lines.read(chunk):
                emit(line)


def group_events(rows):
    groups = OrderedDict()
    for r in rows:
        if not r["trigger_id"]:
            continue
        key = (r["device_id"], r["boot_id"], r["trigger_id"])
        groups.setdefault(key, []).append(r)
    return groups


def describe_group(records):
    last = records[-1]
    source = next((r for r in records if r["source"] in ("model", "preview", "tool", "console")), records[0])
    gesture = next((r["gesture"] for r in records if r["gesture"] >= 0), -1)
    binding = next((r for r in records if r["category"] == "binding"), None)
    outcomes = {}
    for row in records:
        cat = row["category"]
        if cat == "function" or cat in ("ble", "mqtt", "espnow") and row["function"] != "none":
            if cat != "function" or "功能" not in outcomes:
                outcomes["功能"] = fields(row)[-1]
        elif cat in ("pov", "light") and row["code"] not in ("exit", "segment_white"):
            if cat == "light" and row.get("a") == 3:
                continue
            outcomes["灯光"] = fields(row)[-1]
    if any(r["code"] in ("disabled", "no_action", "blocked", "config_error") for r in records):
        outcomes = {}
    result = "  /  ".join(k + " " + v for k, v in outcomes.items()) or fields(last)[-1]
    if any(r["level"] == "error" for r in records) and any(
        r["code"] in ("completed", "played_once", "sent_unconfirmed", "published_unconfirmed")
        for r in records
    ):
        result = "部分成功 · " + result
    return (
        fields(records[0])[0],
        f"#{last['trigger_id']}",
        SOURCES.get(source["source"], source["source"]),
        gesture_label(gesture) or "未分类",
        label(binding) if binding else "—",
        result,
    )
