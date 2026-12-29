"""V3 continuous filtered capture; raw samples and stream-state seeds remain immutable."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from collections.abc import Iterator
import json
import math
from pathlib import Path
import queue
import socket
import threading
import time
import uuid

from console.storage.gesture_dataset import ensure_dataset, save_attempt, validate_dataset
from console.capture.smooth_preprocessing import PROFILE_HASH, PROFILE_ID, Filter, Segmenter, preprocess, validate_frames, validate_seconds
from console.capture.raw_preprocessing import PROFILE_ID as V2_PROFILE_ID, PROFILE_HASH as V2_PROFILE_HASH
from console.capture.raw_preprocessing import _pair

MAX_LINE_BYTES = 512
PING_SECONDS = 2.0
TIMEOUT_SECONDS = 10.0
POLL_SECONDS = 0.1
VIEW_SECONDS = 0.05
MANUAL_SECONDS = 3.0
PACKET_QUEUE_SIZE = 1024


class ProtocolError(ValueError):
    pass


class NDJSONDecoder:
    """Bounded transport framing independent of recv packet boundaries."""
    def __init__(self):
        self.pending = bytearray()

    def feed(self, content: bytes) -> Iterator[dict]:
        self.pending.extend(content)
        while b"\n" in self.pending:
            index = self.pending.index(b"\n")
            if index + 1 > MAX_LINE_BYTES:
                raise ProtocolError("V2 数据行超过 512 字节，已停止采集。")
            line = bytes(self.pending[:index]).rstrip(b"\r")
            del self.pending[:index + 1]
            if not line:
                continue
            try:
                packet = json.loads(line.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
                if not isinstance(packet, dict) or not isinstance(packet.get("type"), str):
                    raise ValueError("missing packet type")
            except (ValueError, UnicodeError) as error:
                raise ProtocolError(f"V2 数据包损坏，已停止采集：{error}") from error
            yield packet
        if len(self.pending) >= MAX_LINE_BYTES:
            raise ProtocolError("V2 数据行超过 512 字节，已停止采集。")


def _frame(packet: dict) -> dict:
    names = ("stream_id", "seq", "t_us", "gx", "gz", "dropped", "flags")
    try:
        frame = {name: packet[name] for name in names}
        if not isinstance(frame["stream_id"], str) or not frame["stream_id"]:
            raise ValueError("stream_id")
        for key in ("seq", "t_us", "dropped", "flags"):
            if type(frame[key]) is not int or frame[key] < 0:
                raise ValueError(key)
            if key != "t_us" and frame[key] > 0xffffffff:
                raise ValueError(key)
        for key in ("gx", "gz"):
            if isinstance(frame[key], bool) or not isinstance(frame[key], (float, int)) or not math.isfinite(frame[key]):
                raise ValueError(key)
            frame[key] = float(frame[key])
        return frame
    except (KeyError, TypeError, ValueError) as error:
        raise ProtocolError(f"V2 运动帧字段无效：{error}") from error


class CaptureSession:
    def __init__(self, host, directory, gesture, target, mode, emit, port=8081, max_seconds=3):
        if type(gesture) is not int or gesture not in range(13):
            raise ValueError("手势编号必须是 0～12。")
        if type(target) is not int or target < 1:
            raise ValueError("采集次数必须为正整数。")
        if mode not in ("manual", "auto"):
            raise ValueError("采集模式必须是 manual 或 auto。")
        self.host, self.directory = str(host), Path(directory).expanduser().resolve()
        self.gesture, self.target, self.mode = gesture, target, mode
        self.emit, self.port = emit, port
        self.max_seconds = validate_seconds(max_seconds)
        self._view_capacity = int((self.max_seconds + .35) / .005) + 4
        self.filter = Filter()
        self._record_initial_state = Filter().state
        self._filtered_view = deque(maxlen=self._view_capacity)
        self._seed_view = deque(maxlen=self._view_capacity)
        self.commands = queue.Queue(maxsize=32)
        self.state = "ready"
        self.preview = None
        self.recording = []
        self.invalid_reasons = []
        self.view = deque(maxlen=self._view_capacity)
        self.previous = None
        self.stream_id = None
        self.segmenter = Segmenter(self.max_seconds)
        self.count = 0
        self.recording_clock = None
        self.last_sample_clock = None
        self.last_quality = (None, 0.0)
        self.last_view = 0.0
        self.last_phase = None
        self.hello_seen = False
        self.expected_device_id = None
        self.started = False
        self.capture_purpose = "capture"
        self.transport_session_id = None
        self.transport_finish_supported = False
        self._started_clock = None
        self._receive_lock = threading.Lock()
        self._received_sample = 0
        self._processed_sample = 0
        self._begin_after = 0
        self._end_at = None
        self._last_received = None
        self._received_view = deque(maxlen=self._view_capacity)
        self._received_filtered = deque(maxlen=self._view_capacity)
        self._received_seeds = deque(maxlen=self._view_capacity)
        self._receiver_active = False
        self.reader_thread = None

    def command(self, command):
        if command not in ("begin", "end", "save", "retry"):
            raise ValueError("未知采集操作")
        with self._receive_lock:
            boundary = self._received_sample
        try:
            self.commands.put_nowait((command, boundary))
        except queue.Full:
            self.emit("feedback", kind="info", message="操作过于频繁，请等待当前操作完成。")

    def _phase(self, message):
        if message != self.last_phase:
            self.last_phase = message
            self.emit("phase", message=message)

    def _set_state(self, state):
        self.state = state
        self.emit("manual_state", state=state)

    def _new_attempt(self, frames, status, reason=""):
        return {"id": uuid.uuid4().hex, "gesture": self.gesture, "mode": self.mode,
                "status": status, "reason": reason, "frames": list(frames),
                "invalid_reasons": list(self.invalid_reasons),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "used_start": None, "used_end": None,
                "initial_state": self._record_initial_state, "max_seconds": self.max_seconds}

    def _retain(self, attempt):
        retained = save_attempt(self.directory, self.gesture, attempt, save_sample=False)
        self.preview = retained
        self.emit("preview", attempt=retained)
        return retained

    def _finish_manual(self, reason="", interrupted=False):
        if self.state != "recording":
            return
        if interrupted and reason and reason not in self.invalid_reasons:
            self.invalid_reasons.append(reason)
        attempt = self._new_attempt(self.recording, "interrupted" if interrupted else "preview", reason)
        if not interrupted and not self.invalid_reasons:
            try:
                attempt.update(preprocess(attempt["frames"], manual=True, initial_state=attempt["initial_state"], max_seconds=self.max_seconds))
            except ValueError as error:
                self.invalid_reasons.append(str(error))
        if self.invalid_reasons:
            attempt["invalid_reasons"] = list(self.invalid_reasons)
            attempt["status"] = "interrupted" if interrupted else "rejected"
            attempt["reason"] = "；".join(self.invalid_reasons)
        self._retain(attempt)
        self.recording = []
        self.recording_clock = None
        self._end_at = None
        self._set_state("preview")
        if attempt["status"] in ("rejected", "interrupted"):
            self._phase("轨迹已保留；数据不完整，不能保存为训练样本")
            self.emit("feedback", kind="error", message=attempt["reason"])
        else:
            self._phase("请查看轨迹，选择保存本次或重试")
            message = f"已到 {self.max_seconds:g} 秒上限，请预览后决定是否保存。" if reason else "本次已录完；只有点击保存才计数。"
            if attempt.get("weak_signal"):
                message += " 此段运动信号较弱，请确认是否符合你的动作意图。"
            self.emit("feedback", kind="info", message=message)

    def _save_preview(self):
        if self.state != "preview" or self.preview is None:
            return
        if self.preview.get("status") in ("rejected", "interrupted") or self.preview.get("invalid_reasons"):
            self.emit("feedback", kind="error", message="本次数据不完整，不能保存；请查看轨迹后重试。")
            return
        saved = save_attempt(self.directory, self.gesture, self.preview, save_sample=True)
        self.count = saved["row"]
        self.preview = saved
        self.emit("preview", attempt=saved)
        self.emit("saved", gesture=self.gesture, count=self.count, target=self.target)
        self.emit("feedback", kind="success", message=f"已保存第 {self.count}／{self.target} 条")
        self._set_state("ready")
        self._phase("实时数据已连接，点击开始本次录制")

    def _commands(self):
        while True:
            try:
                command, boundary = self.commands.get_nowait()
            except queue.Empty:
                return
            if self.mode != "manual":
                continue
            if command == "begin" and self.state == "ready" and self.started:
                self.recording, self.invalid_reasons = [], []
                self.recording_clock = time.monotonic()
                self._begin_after, self._end_at = boundary, None
                self.preview = None
                self._set_state("recording")
                self._phase(f"正在录制你的动作；完成后点击结束本次，最长 {self.max_seconds:g} 秒")
            elif command == "end" and self.state == "recording":
                self._end_at = boundary
                if self._processed_sample >= boundary:
                    self._finish_manual()
            elif command == "save":
                self._save_preview()
            elif command == "retry" and self.state == "preview":
                self.preview = None
                self.recording, self.invalid_reasons = [], []
                self._set_state("ready")
                self._phase("上次轨迹已保留，点击开始本次重新录制")

    def _quality(self, frame):
        try:
            # Quality flags belong to the frame that carries them. Rechecking
            # a previous NOT_ALIGNED frame falsely rejects the first good one.
            validate_frames([frame])
            if self.previous is not None:
                _pair(self.previous, frame)
        except ValueError as error:
            return self._quality_message(frame, error)
        return None

    @staticmethod
    def _quality_message(frame, error):
        flags = frame.get("flags", 0)
        if type(flags) is not int or not flags:
            return str(error)
        if flags == 4:
            return "传感器正在对齐，请先握稳片刻"
        reasons = []
        if flags & 1:
            reasons.append("设备采样时间异常")
        if flags & 2:
            reasons.append("传感器读取异常")
        if flags & 4:
            reasons.append("姿态需要重新对齐")
        if flags & ~7:
            reasons.append(f"设备报告未知质量标记 0x{flags & ~7:X}")
        return "；".join(reasons)

    def _idle_quality(self, message, now, flags=0):
        changed = message != self.last_quality[0]
        if changed:
            # Feedback is itself logged by the GUI. Do not emit a duplicate log.
            if self.state == "ready":
                self.emit("feedback", kind="info" if flags == 4 else "error", source="stream", message=message)
                if self.mode == "manual":
                    self._phase(message)
            else:
                self.emit("log", message=message)
            self.last_quality = (message, now)
        elif now - self.last_quality[1] >= 2:
            self.emit("log", message="采样状态尚未恢复：" + message)
            self.last_quality = (message, now)

    def _idle_recovered(self, now):
        if self.last_quality[0] is None:
            return
        self.last_quality = (None, now)
        message = "运动数据已恢复正常；请按当前阶段提示继续。"
        if self.state == "ready":
            self.emit("feedback", kind="info", source="stream", recovery=True, message=message)
            if self.mode == "manual":
                self._phase("实时数据已就绪，点击开始本次录制")
        else:
            # Stream recovery cannot turn a failed preview into a valid sample.
            self.emit("log", message=message)

    def _on_frame(self, frame, received_index=None):
        if not self.started or frame["stream_id"] != self.stream_id:
            raise ProtocolError("运动帧不属于当前已确认的数据流。")
        if received_index is None:
            with self._receive_lock:
                self._received_sample += 1
                received_index = self._received_sample
        self._processed_sample = received_index
        quality = self._quality(frame)
        seed = self.filter.state
        try:
            filtered = self.filter.feed(frame)
        except ValueError as error:
            filtered = {**frame, "gx": 0.0, "gz": 0.0, "flags": frame["flags"] or 1}
            quality = self._quality_message(frame, error)
        self.previous = frame
        self.view.append(frame)
        self._filtered_view.append(filtered)
        self._seed_view.append(seed)
        now = time.monotonic()
        if not self._receiver_active:
            self.last_sample_clock = now
        if not self._receiver_active and now - self.last_view >= VIEW_SECONDS:
            self.emit("frames", frames=list(self.view), filtered_frames=list(self._filtered_view), initial_state=self._seed_view[0])
            self.last_view = now
        if self.mode == "manual":
            if self.state == "recording":
                if received_index <= self._begin_after:
                    return
                if self._end_at is not None and received_index > self._end_at:
                    self._finish_manual()
                    return
                if not self.recording:
                    self._record_initial_state = seed
                    try:
                        Filter(seed).feed(frame)
                        quality = None
                    except ValueError as error:
                        quality = self._quality_message(frame, error)
                if quality and quality not in self.invalid_reasons:
                    self.invalid_reasons.append(quality)
                if self.recording and frame["t_us"] - self.recording[0]["t_us"] > self.max_seconds * 1_000_000:
                    self._finish_manual("已达到最长录制时长")
                    return
                self.recording.append(frame)
                if len(self.recording) > 1 and frame["t_us"] - self.recording[0]["t_us"] >= self.max_seconds * 1_000_000:
                    self._finish_manual("已达到最长录制时长")
                elif self._end_at is not None and received_index >= self._end_at:
                    self._finish_manual()
            elif quality:
                self._idle_quality(quality, now, frame["flags"])
            else:
                self._idle_recovered(now)
            return
        was_active = self.segmenter.active
        result = self.segmenter.feed(frame)
        self._phase(self.segmenter.phase)
        if result is None:
            if quality is None:
                self._idle_recovered(now)
            return
        if result["status"] != "complete" and not was_active:
            message = self._quality_message(frame, result.get("reason", "实时数据质量异常，请等待完整数据"))
            self._idle_quality(message, now, frame["flags"])
            return
        self.invalid_reasons = []
        if result["status"] != "complete":
            self.invalid_reasons = [result.get("reason", "数据未达到完整动作条件")]
        attempt = self._new_attempt(result.get("frames", []), "preview" if result["status"] == "complete" else "rejected", result.get("reason", ""))
        attempt["initial_state"] = result["initial_state"]
        attempt["filtered_frames"] = result.get("filtered_frames", [])
        if result["status"] == "complete":
            try:
                saved = save_attempt(self.directory, self.gesture, attempt, save_sample=True)
            except ValueError as error:
                # A preprocessing refusal is retained as evidence. Store/commit
                # failures still propagate rather than pretending they are motion errors.
                from console.storage.gesture_dataset import DatasetError
                if isinstance(error, DatasetError):
                    raise
                attempt["status"], attempt["reason"] = "rejected", str(error)
                attempt["invalid_reasons"] = [str(error)]
                self._retain(attempt)
                self.emit("feedback", kind="retry", message=str(error))
                return
            self.preview = saved
            self.count = saved["row"]
            self.emit("preview", attempt=saved)
            self.emit("saved", gesture=self.gesture, count=self.count, target=self.target)
            self.emit("feedback", kind="success", message=f"已保存第 {self.count}／{self.target} 条")
        else:
            self._retain(attempt)
            self.emit("feedback", kind="retry", message=attempt["reason"])

    def _packet(self, packet, send, received_index=None):
        kind = packet["type"]
        if kind == "hello":
            if self.expected_device_id and packet.get("device_id") != self.expected_device_id:
                raise ProtocolError("运动通道设备身份已改变，未启动采集。")
            if self.hello_seen or packet.get("protocol", packet.get("capture_protocol")) != 2:
                raise ProtocolError("魔杖未提供兼容的 V2 采集协议。")
            known = {(V2_PROFILE_ID, V2_PROFILE_HASH), (PROFILE_ID, PROFILE_HASH)}
            if (packet.get("capture_preprocess"), packet.get("capture_preprocess_hash")) not in known:
                raise ProtocolError("魔杖原始采集通道不受支持，请更新配套固件。")
            self.hello_seen = True
            self.transport_finish_supported = packet.get("session_finish") is True
            start = {"type": "start", "protocol": 2}
            if self.transport_finish_supported:
                start.update(purpose=self.capture_purpose, owner="gesture-trainer")
            send(start)
        elif kind == "started":
            if not self.hello_seen or self.started or not isinstance(packet.get("stream_id"), str) or not packet["stream_id"]:
                raise ProtocolError("V2 开始确认无效。")
            self.stream_id, self.started = packet["stream_id"], True
            if self.transport_finish_supported:
                session = packet.get("session_id")
                if not isinstance(session, str) or not session:
                    raise ProtocolError("设备未返回有效会话标识，不能安全恢复识别状态")
                self.transport_session_id = session
            self._started_clock = time.monotonic()
            self._set_state("ready")
            self._phase("实时数据已连接，点击开始本次录制" if self.mode == "manual" else "自动采集已连接，请先握稳")
        elif kind == "sample":
            self._on_frame(_frame(packet), received_index)
        elif kind == "error":
            raise ProtocolError(f"魔杖拒绝采集：{packet.get('message', packet.get('code', '未知错误'))}")
        elif kind == "stopped":
            raise ConnectionError("魔杖已停止数据流。")
        elif kind != "pong":
            raise ProtocolError(f"未知 V2 数据包：{kind}")

    def _interrupted(self, reason):
        if self.mode == "manual":
            self._finish_manual(reason, interrupted=True)
        elif self.segmenter.active:
            self.invalid_reasons = [reason]
            attempt = self._new_attempt(self.segmenter.pending_frames, "interrupted", reason)
            attempt['initial_state'] = self.segmenter.pending_initial_state
            attempt['filtered_frames'] = self.segmenter.filtered_frames
            self._retain(attempt)

    def _initialize_count(self):
        return ensure_dataset(self.directory)["counts"][str(self.gesture)]

    def _log_folder(self):
        return self.directory / ".gesture-trainer/logs"

    def _end_transport(self, connection, packets, receiver_errors, normal):
        """Release only our lease, and wait for positive completion before closing.

        Legacy devices retain their existing stop behavior. A lost finish reply
        is an unknown state, never evidence that inference resumed or stopped.
        """
        if not self.transport_finish_supported or not self.transport_session_id:
            connection.sendall(b'{"type":"stop"}\n')
            return
        if not receiver_errors.empty():
            normal = False
        operation = "finish" if normal else "abort"
        request_id = (uuid.uuid4().int & 0xffffffff) or 1
        command = {"type": operation, "id": request_id, "session_id": self.transport_session_id}
        connection.sendall((json.dumps(command, separators=(",", ":"))+"\n").encode())
        deadline = time.monotonic()+2.5
        while time.monotonic() < deadline:
            try:
                packet, _ = packets.get(timeout=.1)
            except queue.Empty:
                if not receiver_errors.empty():
                    break
                continue
            if (packet.get("type") == ("finished" if normal else "aborted")
                    and packet.get("id") == request_id
                    and packet.get("session_id") == self.transport_session_id):
                self.emit("log", message="设备已确认正常结束并恢复运行设置。" if normal else "设备已确认异常中止，等待主动恢复。")
                self.emit("device_session_released", state=packet)
                return
            if packet.get("type") == "error":
                break
        self.emit("feedback", kind="error", source="stream", message="未收到设备结束确认；运行状态尚未确认，请重新检查魔杖。已保存样本保留。")
        self.emit("log", message="会话结束响应不明确，未自动重发恢复操作。")

    def run(self, cancel: threading.Event):
        self.count = self._initialize_count()
        if self.count >= self.target or cancel.is_set():
            return self.count
        logs = self._log_folder()
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / f"capture-v3-{self.gesture}-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
        self.emit("log", message=f"完整 V2 原始日志：{log}")
        connection = None
        failure = None
        receiver_stop = threading.Event()
        packets = queue.Queue(maxsize=PACKET_QUEUE_SIZE)
        receiver_errors = queue.Queue(maxsize=1)
        with log.open("xb") as raw:
            try:
                self._phase("正在连接魔杖 V2 采集端口 8081…")
                connection = socket.create_connection((self.host, self.port), timeout=5)
                connection.settimeout(POLL_SECONDS)

                def send(packet):
                    connection.sendall((json.dumps(packet, separators=(",", ":")) + "\n").encode("utf-8"))

                self._last_received = last_ping = handshake_started = time.monotonic()

                def receive():
                    decoder = NDJSONDecoder()
                    last_display = 0.0
                    last_display_index = 0
                    display_filter = Filter()
                    filtered_view, seeds = self._received_filtered, self._received_seeds

                    def publish_latest():
                        nonlocal last_display, last_display_index
                        now = time.monotonic()
                        display = None
                        with self._receive_lock:
                            if self._received_sample != last_display_index and now - last_display >= VIEW_SECONDS:
                                display = (list(self._received_view), list(filtered_view), seeds[0])
                                last_display, last_display_index = now, self._received_sample
                        if display is not None:
                            self.emit("frames", frames=display[0], filtered_frames=display[1], initial_state=display[2])

                    try:
                        while not receiver_stop.is_set():
                            try:
                                content = connection.recv(4096)
                            except socket.timeout:
                                publish_latest()
                                continue
                            if not content:
                                raise ConnectionError("V2 采集连接已断开；当前轨迹会保留。")
                            received_clock = time.monotonic()
                            with self._receive_lock:
                                self._last_received = received_clock
                            raw.write(content)
                            raw.flush()
                            for packet in decoder.feed(content):
                                received_index = None
                                if packet["type"] == "sample":
                                    value = _frame(packet)
                                    before = display_filter.state
                                    try:
                                        derived = display_filter.feed(value)
                                    except ValueError:
                                        derived = {**value, "gx": 0.0, "gz": 0.0, "flags": value["flags"] or 1}
                                    with self._receive_lock:
                                        self._received_sample += 1
                                        received_index = self._received_sample
                                        self.last_sample_clock = received_clock
                                        self._received_view.append(value)
                                        filtered_view.append(derived)
                                        seeds.append(before)
                                try:
                                    packets.put_nowait((packet, received_index))
                                except queue.Full as error:
                                    raise ProtocolError("电脑采集缓冲区已满，已停止本轮；片段有数据缺口，不能保存为训练样本。") from error
                            publish_latest()
                    except Exception as error:
                        if not receiver_stop.is_set():
                            try:
                                receiver_errors.put_nowait(error)
                            except queue.Full:
                                pass

                self._receiver_active = True
                self.reader_thread = threading.Thread(target=receive, name="wand-v2-receiver", daemon=True)
                self.reader_thread.start()
                while not cancel.is_set() and self.count < self.target:
                    try:
                        receiver_error = receiver_errors.get_nowait()
                    except queue.Empty:
                        receiver_error = None
                    if receiver_error is not None:
                        # Preserve a preceding lease acknowledgement so the failure
                        # can abort the exact lease even if both lines shared a recv.
                        if self.hello_seen and not self.started:
                            try:
                                confirmation, _ = packets.get_nowait()
                            except queue.Empty:
                                pass
                            else:
                                if confirmation["type"] == "started":
                                    self._packet(confirmation, send)
                        raise receiver_error
                    self._commands()
                    if self.count >= self.target:
                        break
                    now = time.monotonic()
                    with self._receive_lock:
                        last_received, last_sample_clock = self._last_received, self.last_sample_clock
                    if not self.started and now - handshake_started > TIMEOUT_SECONDS:
                        raise TimeoutError("专用采集握手超时，未确认传感器数据流启动。")
                    if self.started and now - (last_sample_clock if last_sample_clock is not None else self._started_clock) > TIMEOUT_SECONDS:
                        raise TimeoutError("采集连接仍可能在线，但已超过等待时间未收到运动帧；本轮已停止。")
                    if self.state == "recording" and self.recording_clock is not None:
                        last_sample = last_sample_clock if self.recording else self.recording_clock
                        if last_sample is not None and now - last_sample >= MANUAL_SECONDS:
                            self._finish_manual("连续 3 秒未收到运动帧，片段已中断", interrupted=True)
                    if now - last_received > TIMEOUT_SECONDS:
                        raise TimeoutError("V2 数据流已超时；当前轨迹会保留，但不会计为样本。")
                    if now - last_ping >= PING_SECONDS:
                        send({"type": "ping"})
                        last_ping = now
                    try:
                        packet, received_index = packets.get(timeout=POLL_SECONDS)
                    except queue.Empty:
                        continue
                    self._packet(packet, send, received_index)
            except Exception as error:
                failure = error
                self.emit("log", message=f"V2 采集未完成：{error}")
                self.emit("feedback", kind="error", message=str(error))
                raise
            finally:
                if connection is not None:
                    try:
                        self._end_transport(connection, packets, receiver_errors, normal=failure is None)
                    except OSError as error:
                        self.emit("log", message=f"停止命令未送达；关闭连接后设备会停止数据流：{error}")
                    receiver_stop.set()
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    connection.close()
                if self.reader_thread is not None:
                    self.reader_thread.join(timeout=2)
                    if self.reader_thread.is_alive():
                        self.emit("log", message="接收线程仍在结束日志写入；连接已经关闭。")
                self._receiver_active = False
                if failure is not None or cancel.is_set():
                    try:
                        self._interrupted(str(failure) if failure is not None else "用户停止录制，当前片段未确认为训练样本")
                    except Exception as error:
                        self.emit("log", message=f"保存中断轨迹失败：{error}")
                        self.emit("feedback", kind="error", message=f"未完成轨迹未能保存：{error}；已成功保存的样本保留。")
                with self._receive_lock:
                    latest_view = list(self._received_view)
                    latest_filtered = list(self._received_filtered)
                    initial_state = self._received_seeds[0] if self._received_seeds else Filter().state
                if latest_view:
                    self.emit("frames", frames=latest_view, filtered_frames=latest_filtered, initial_state=initial_state)
        self._phase("采集已停止；已成功保存的内容保留，未完成轨迹请查看日志" if cancel.is_set() else "本手势已达到采集目标")
        return self.count
