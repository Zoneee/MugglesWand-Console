"""Typed V4 HTTP operations and bounded, cancellable observation streams.

No operation retries a write.  A failed reply may mean the device committed it;
callers read the current state before offering another change.
"""
from __future__ import annotations

from collections import deque
from contextlib import nullcontext
import http.client
import json
import socket
import threading
import time
import re
import secrets
from urllib.parse import urlsplit

from console.device.console_text import ConsoleLines
from console.capture.wire import NDJSONDecoder, ProtocolError, motion_frame
from console.capture.raw_preprocessing import PROFILE_ID as V2_ID, PROFILE_HASH as V2_HASH
from console.capture.smooth_preprocessing import PROFILE_ID as V3_ID, PROFILE_HASH as V3_HASH


class DeviceError(RuntimeError):
    def __init__(self, message, *, status=None, payload=None):
        super().__init__(message)
        self.status, self.payload = status, payload


class UnsupportedDevice(DeviceError):
    pass


def address(host):
    value = str(host).strip()
    parsed = urlsplit(value if "://" in value else "http://" + value)
    if (parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("魔杖地址请填写主机名、IP 或 http://地址，可附端口。")
    try:
        return parsed.hostname, parsed.port or 80
    except ValueError as exc:
        raise ValueError("魔杖端口无效") from exc


def _revision(value):
    return type(value) is int and 0 <= value <= 0xffffffff


def validate_settings(value):
    if (not isinstance(value, dict) or value.get("api_version") != 4
            or not _revision(value.get("revision"))
            or any(type(value.get(k)) is not bool for k in ("recognition_enabled", "debug_enabled"))):
        raise DeviceError("魔杖设置响应不完整，请更新第四版支持后重试。")
    return value


def validate_state(value):
    if (not isinstance(value, dict) or value.get("api_version") != 4
            or not _revision(value.get("revision"))
            or not _revision(value.get("settings_revision"))
            or not isinstance(value.get("actual_mode"), str)
            or any(type(value.get(k)) is not bool for k in
                   ("recognition_enabled", "debug_enabled", "transitioning", "resume_required"))):
        raise DeviceError("魔杖运行状态响应不完整，请重新检查。")
    return value


class DeviceClient:
    def __init__(self, host, timeout=5, *, retry_reads=True):
        self.retry_reads = retry_reads
        self.host, self.port = address(host)
        self.timeout = timeout
        self.lifetime = None

    def request(self, method, path, payload=None):
        try:
            return self._request_once(method, path, payload)
        except DeviceError as exc:
            transient = isinstance(exc.__cause__, (OSError, http.client.HTTPException)) or exc.status in (502,503,504)
            if method != "GET" or not self.retry_reads or not transient:
                raise
        time.sleep(1)
        return self._request_once(method, path, payload)

    def _request_once(self, method, path, payload=None):
        body = None if payload is None else json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        _, result = self._exchange(method, path, body, {"Accept": "application/json", "Content-Type": "application/json"})
        return result

    def post_model(self, payload, identity, boot, digest):
        return self._exchange("POST", "/api/device/model", payload, {
            "Accept": "application/json", "Content-Type": "application/octet-stream",
            "Content-Length": str(len(payload)), "X-Wand-Device-Id": identity,
            "X-Wand-Boot-Id": str(boot), "X-Wand-Model-SHA256": digest,
        })

    def _exchange(self, method, path, body, headers):
        if self.lifetime:
            self.lifetime.check()
        with self.lifetime.write() if self.lifetime and method != "GET" else nullcontext():
            return self._http_exchange(method, path, body, headers)

    def _http_exchange(self, method, path, body, headers):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            content = response.read(65537)
            if len(content) > 65536:
                raise DeviceError("设备响应过大，已停止读取。")
            try:
                result = json.loads(content.decode("utf-8"))
            except (ValueError, UnicodeError):
                result = None
            if response.status in (404, 405):
                if path.startswith("/api/network/"):
                    raise UnsupportedDevice("当前固件不支持网络诊断，请先更新到 4.1。", status=response.status)
                raise UnsupportedDevice("当前固件不支持第四版设备接口；采集训练仍可使用，请先更新第四版支持。", status=response.status)
            if response.status not in (200, 201, 202):
                detail = (result.get("message") or result.get("error") or result.get("reason")) if isinstance(result, dict) else None
                prefix = "设备状态已变化，请刷新后再操作" if response.status == 409 else "设备未接受操作"
                raise DeviceError(f"{prefix}（{response.status}）" + (f"：{detail}" if detail else ""), status=response.status, payload=result)
            if not isinstance(result, dict):
                raise DeviceError("设备未返回有效 JSON；请检查魔杖地址。")
            return response.status, result
        except (OSError, http.client.HTTPException) as exc:
            if method == "GET":
                raise DeviceError(f"设备暂未响应（{exc}）") from exc
            raise DeviceError(f"无法确认设备操作结果：{exc}。请重新读取状态；不会自动重发。") from exc
        finally:
            conn.close()

    @staticmethod
    def _network_header(value):
        if (value.get("network_version") != 1 or not isinstance(value.get("device_id"), str)
                or not re.fullmatch("[0-9a-fA-F]{12}", value["device_id"]) or
                not all(_revision(value.get(k)) for k in ("boot_id", "latest_seq")) or
                type(value.get("uptime_ms")) is not int or value["uptime_ms"] < 0):
            raise DeviceError("网络诊断身份或版本不完整")
        return value["device_id"], value["boot_id"]

    def network_status(self):
        data = self.request("GET", "/api/network/status")
        self._network_header(data)
        if (data.get("mode") not in ("ap", "sta") or data.get("phase") not in
                ("backoff", "connecting", "online", "suspended", "inactive") or
                not all(type(data.get(k)) is bool for k in ("configured", "auto_retry", "ap_started", "connected")) or
                not all(_revision(data.get(k)) for k in ("losses", "retries", "retry_ms", "channel", "clients", "recovery_ms"))):
            raise DeviceError("网络状态响应不完整")
        return data

    def network_events(self, status, after=0):
        """Bound each read to the last sequence present when status was taken."""
        identity = self._network_header(status)
        end = status["latest_seq"]
        rows = []
        # A full ring takes eight pages, even when more events arrive meanwhile.
        for _ in range(8):
            if after >= end:
                break
            page = self.request("GET", f"/api/network/events?after={after}")
            if self._network_header(page) != identity:
                raise DeviceError("设备或启动周期已改变，请重新读取断线记录")
            events = page.get("events")
            if not isinstance(events, list) or not events or len(events)>8:
                raise DeviceError("断线记录缺失或分页格式错误")
            for row in events:
                if (not isinstance(row, dict) or not _revision(row.get("seq")) or row["seq"] <= after
                        or type(row.get("at_ms")) is not int or not isinstance(row.get("kind"), str)):
                    raise DeviceError("断线事件序号或时间无效")
                after = row["seq"]
                if after > end:
                    break
                rows.append(row)
        if after < end:
            raise DeviceError("断线记录未读完，请重新读取")
        return rows

    def state(self):
        return validate_state(self.request("GET", "/api/device/state"))

    def settings(self):
        return validate_settings(self.request("GET", "/api/device/settings"))

    def set_settings(self, recognition_enabled, debug_enabled, revision):
        if any(type(v) is not bool for v in (recognition_enabled, debug_enabled)) or not _revision(revision):
            raise ValueError("设置必须包含两个开关和读取到的版本。")
        result = self.request("PUT", "/api/device/settings", {
            "recognition_enabled": recognition_enabled, "debug_enabled": debug_enabled,
            "expected_revision": revision})
        validate_settings(result.get("settings")); validate_state(result.get("state"))
        return result

    def control(self, action, revision=None):
        if action not in ("resume", "view_start", "view_stop", "abort"):
            raise ValueError("未知设备操作")
        payload = {"action": action}
        if revision is not None:
            if not _revision(revision):
                raise ValueError("设备状态版本无效")
            payload["expected_revision"] = revision
        result = self.request("POST", "/api/device/control", payload)
        validate_settings(result.get("settings")); validate_state(result.get("state"))
        return result

    def bindings(self):
        return self.request("GET", "/api/gesture-bindings")

    def effects(self):
        return self.request("GET", "/api/effect-catalog")

    def pov_catalog(self):
        return self.request("GET", "/api/pov-catalog")

    def save_binding(self, payload):
        return self.request("PUT", "/api/gesture-bindings", payload)


def observe_logs(host, cancel: threading.Event, emit, *, port=8080):
    """Read console text without sending commands or changing the IMU mode."""
    hostname, _ = address(host)
    lines = ConsoleLines()
    with socket.create_connection((hostname, port), timeout=4) as connection:
        connection.settimeout(.2)
        emit("connected", message="设备日志已连接（只读）")
        while not cancel.is_set():
            try:
                content = connection.recv(4096)
            except socket.timeout:
                continue
            if not content:
                raise DeviceError("设备日志连接已断开")
            for line in lines.read(content):
                emit("log", message=line)


def observe_motion(host, cancel: threading.Event, emit, *, port=8081, sample_timeout=3., finish_timeout=3., expected_id=None, lifetime=None):
    """V4 purpose=view lease. User stop finishes; broken connections do not resume."""
    hostname, _ = address(host)
    frames = deque(maxlen=600)
    decoder = NDJSONDecoder()
    last_packet, last_ping, last_view = time.monotonic(), 0., 0.
    last_sample = None
    hello_seen = False
    session_id = stream_id = None
    failure = None
    started = False
    if lifetime:
        lifetime.check()
    with socket.create_connection((hostname, port), timeout=4) as connection:
        connection.settimeout(.2)
        def send(value):
            with lifetime.write() if lifetime else nullcontext():
                connection.sendall((json.dumps(value, separators=(",", ":"))+"\n").encode())
        def end_session(normal):
            operation = "finish" if normal else "abort"
            request_id = secrets.randbits(32) or 1
            send({"type": operation, "id": request_id, "session_id": session_id})
            deadline = time.monotonic()+finish_timeout
            while time.monotonic() < deadline:
                try:
                    content = connection.recv(4096)
                except socket.timeout:
                    continue
                if not content:
                    break
                # Validate every complete line in this read before trusting an ACK.
                for packet in list(decoder.feed(content)):
                    if packet["type"] == "error":
                        raise DeviceError("结束查看被设备拒绝："+str(packet.get("message") or packet.get("code") or "未知错误"))
                    if (packet["type"] == ("finished" if normal else "aborted")
                            and packet.get("id") == request_id and packet.get("session_id") == session_id):
                        emit("released", result=packet)
                        return
            raise DeviceError("未收到结束查看的确认；请读取设备状态，不能假定已恢复识别。")
        try:
            while not cancel.is_set():
                now = time.monotonic()
                if now-last_packet > 10:
                    raise DeviceError("运动数据超时；请重新读取设备状态。")
                if started and now-last_sample > sample_timeout:
                    raise DeviceError("连续未收到运动帧；心跳仍在线也不能代表采样正常。")
                if started and now-last_ping > 2:
                    send({"type": "ping"}); last_ping = now
                try:
                    content = connection.recv(4096)
                except socket.timeout:
                    continue
                if not content:
                    raise DeviceError("运动数据连接中断；请检查设备是否需要恢复识别。")
                # A malformed line in the same read must prevent START and events.
                for packet in list(decoder.feed(content)):
                    last_packet = time.monotonic()
                    kind = packet["type"]
                    if kind == "hello":
                        if expected_id and packet.get("device_id")!=expected_id:
                            raise DeviceError("运动通道设备身份已改变，未启动查看。")
                        if (hello_seen or packet.get("protocol") != 2 or packet.get("device_control_version") != 4
                                or packet.get("session_finish") is not True
                                or (packet.get("capture_preprocess"), packet.get("capture_preprocess_hash")) not in
                                ((V2_ID, V2_HASH), (V3_ID, V3_HASH))):
                            raise UnsupportedDevice("查看运动数据需要支持会话恢复的第四版配套固件。")
                        hello_seen = True
                        send({"type": "start", "id": 1, "protocol": 2, "purpose": "view", "owner": "gesture-trainer"})
                    elif kind == "started":
                        if (not hello_seen or started or packet.get("id") != 1
                                or not isinstance(packet.get("session_id"), str)
                                or not re.fullmatch(r"[0-9a-fA-F]{16}", packet["session_id"])
                                or packet.get("stream_id") != packet["session_id"]):
                            raise ProtocolError("设备开始查看的会话确认无效")
                        session_id, stream_id = packet["session_id"], packet["stream_id"]
                        started = True
                        last_sample = time.monotonic()
                        emit("connected", message="正在临时查看；关闭后按识别偏好恢复")
                    elif kind == "sample":
                        if not started:
                            raise ProtocolError("设备在会话开始前发送运动数据")
                        frame = motion_frame(packet)
                        if frame["stream_id"] != stream_id:
                            raise ProtocolError("查看过程中运动数据属于其他会话")
                        last_sample = time.monotonic()
                        frames.append(frame)
                        if time.monotonic()-last_view >= .05:
                            emit("frames", frames=list(frames)); last_view = time.monotonic()
                    elif kind in ("error", "busy"):
                        raise DeviceError(str(packet.get("message") or packet.get("reason") or "设备采集通道正忙"))
        except Exception as exc:
            failure = exc
            raise
        finally:
            if started and not (lifetime and lifetime.cancel.is_set()):
                if failure is None and cancel.is_set():
                    end_session(True)
                elif failure is not None:
                    try:
                        end_session(False)
                    except (OSError, DeviceError, ProtocolError):
                        pass  # Preserve the original failure and never auto-resume.
