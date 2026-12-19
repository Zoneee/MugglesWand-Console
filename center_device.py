"""Bound operations, management telemetry and the console transport."""

from collections import OrderedDict
import codecs
import queue
import re
import socket
import time

from binding_drafts import inspect_device
from deployment import _read_info
from device_client import DeviceError, address
from runtime_log import SOURCES, fields, gesture_label, label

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


class DeviceChanged(DeviceError):
    """Never merge data across identities or boots, even on a partial read."""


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
    result = managed_read(client, ident, "config", boot)
    if type(result.get("revision")) is not int or result["revision"] < 0:
        raise DeviceError("缺少设备配置版本，请刷新设备设置")
    # Never let a returned password become an editable value or a save baseline.
    return {k: v for k, v in result.items() if k not in PASSWORD_FLAGS}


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


def snapshot(client, identity, manual=False, *, config_session=None):
    caps = inspect_device(client, identity)
    state = client.state()
    boot = state.get("network", {}).get("boot_id")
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
        if manual and hasattr(client, "host"):
            try:
                telemetry = info43(_read_info(client.host))
            except OSError:
                pass
        inspect_device(client, caps["device_id"])
    return dict(
        caps=caps,
        state=state,
        telemetry=telemetry,
        settings={k: state[k] for k in ("recognition_enabled", "debug_enabled", "api_version")}
        | {"revision": state["settings_revision"]},
        **extra,
    )


def action(client, ident, boot, key, enabled=None):
    current = managed_read(client, ident, "telemetry", boot)
    if key == "sta" and not current["wifi_configured"]:
        raise DeviceError("请先配置家庭 Wi-Fi 并重启")
    if key == "espnow" and enabled and not current["espnow_allowed"]:
        raise DeviceError("ESP-NOW 需要在线且处于信道 1")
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
    raise DeviceError("已受理，服务状态暂未确认，请刷新设备状态")


def save_config(client, config, edits):
    ident = config["device_id"]
    boot = config["boot_id"]
    revision = config["revision"]
    completed = []
    for key, value in edits.items():
        if key not in CONFIG and key not in ("reset", "clear-wifi", "clear-mqtt"):
            raise ValueError("未知设置")
        if key in PASSWORD_FLAGS and not value:
            continue
        current = read_config(client, ident, boot)
        if current["revision"] != revision:
            raise DeviceError("设备设置已改变，请重新读取")
        try:
            result = client.request(
                "PUT",
                "/api/device/config",
                dict(field=key, value=value, device_id=ident, boot_id=boot, expected_revision=revision),
            )
            if (
                result.get("device_id") != ident
                or result.get("boot_id") != boot
                or result.get("revision") != revision + 1
            ):
                raise DeviceError("保存回执不一致")
        except DeviceError as exc:
            raise DeviceError(
                f"已保存 {len(completed)} 项，{CONFIG.get(key, key)} 未确认。请重新读取。{exc}"
            ) from exc
        completed.append(key)
        revision += 1
    result = read_config(client, ident, boot)
    if result["revision"] != revision:
        raise DeviceError("回读期间设置版本变化，请重新读取")
    return result


def terminal(host, cancel, commands, emit):
    ip, _ = address(host)
    pending = ""
    decoder = codecs.getincrementaldecoder("utf8")("replace")
    with socket.create_connection((ip, 8080), timeout=4) as conn:
        conn.settimeout(0.2)
        emit("终端已连接 · 命令会实际操作当前魔杖")
        while not cancel.is_set():
            try:
                command = commands.get_nowait()
            except queue.Empty:
                pass
            else:
                conn.sendall(command.encode("utf8") + b"\n")
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise DeviceError("终端已断开")
            pending += decoder.decode(chunk)
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                emit(line.rstrip("\r")[:4096])
            if len(pending) > 4096:
                emit(pending[:4096] + "…")
                pending = ""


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
