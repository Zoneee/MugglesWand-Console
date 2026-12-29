"""Validated gesture collection and conservative feedback for the wand protocol.

The device supplies segmentation states, not a gesture classification. A saved
sample therefore means that framing, values and storage succeeded; its label is
the gesture the user selected. This module uses only the Python standard library.
"""
from __future__ import annotations

import csv
import hashlib
import io
import math
import os
import re
import socket
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable


GESTURES = (
    "十字", "逆时针两圈", "顺时针两圈", "向上敲两下", "向下敲两下",
    "向左敲两下", "向右敲两下", "无限符号", "数字8", "字母VL",
    "三角形向下收尾", "字母k", "字母g",
)
WINDOW_SIZE = 100
CONNECT_TIMEOUT = 8.0
IDLE_TIMEOUT = 15.0
POLL_TIMEOUT = 0.5
MAX_LINE_BYTES = 16384
PHASES = {
    0: "请先握稳，等待准备完成",
    1: "已准备好，可以开始手势",
    2: "请按图示连贯完成动作",
    3: "请停稳，完成收尾",
}
RETRY_MOTION = "本次未收录。请握稳后，按图示连贯完成一次，避免中途停顿。"
RETRY_ENDING = "本次未收到有效收尾。动作结束后及时停稳，再试一次。"
Emit = Callable[..., None]


@dataclass(frozen=True)
class GestureStatus:
    count: int
    error: str | None = None


class SampleWriteError(RuntimeError):
    """A complete candidate could not be saved; it must not count as success."""


def _validate_rows(data: bytes, gesture: int, name: str) -> int:
    """Validate every row; blank rows are errors rather than phantom samples."""
    try:
        contents = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} 不是有效的 UTF-8 CSV 文件：{exc}") from exc
    reader = csv.reader(io.StringIO(contents, newline=""), strict=True)
    count = 0
    try:
        for row in reader:
            line = reader.line_num
            if len(row) != 201:
                raise ValueError(f"{name} 第 {line} 行应为 201 列，实际为 {len(row)} 列")
            label = row[0].strip()
            if not re.fullmatch(r"[+-]?\d+", label) or int(label) != gesture:
                raise ValueError(f"{name} 第 {line} 行标签应为整数 {gesture}")
            try:
                values = [float(value) for value in row[1:]]
            except ValueError as exc:
                raise ValueError(f"{name} 第 {line} 行包含非数值数据") from exc
            if not all(math.isfinite(value) for value in values):
                raise ValueError(f"{name} 第 {line} 行包含非有限数值")
            count += 1
    except csv.Error as exc:
        raise ValueError(f"{name} 第 {reader.line_num} 行 CSV 格式错误：{exc}") from exc
    return count


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def scan_dataset(directory: Path) -> dict[int, GestureStatus]:
    """Return all 13 states without creating or changing any directory."""
    directory = Path(directory).expanduser()
    statuses = {}
    for gesture in range(len(GESTURES)):
        path = directory / f"{gesture}.csv"
        try:
            data = _read_optional(path)
            statuses[gesture] = GestureStatus(
                0 if data is None else _validate_rows(data, gesture, path.name)
            )
        except (OSError, ValueError) as exc:
            statuses[gesture] = GestureStatus(0, str(exc))
    return statuses


def dataset_fingerprints(directory: Path) -> dict[str, str]:
    """Hash existing class CSVs, preserving the difference from a missing file."""
    directory = Path(directory).expanduser()
    fingerprints = {}
    for gesture in range(len(GESTURES)):
        path = directory / f"{gesture}.csv"
        data = _read_optional(path)
        if data is not None:
            fingerprints[path.name] = hashlib.sha256(data).hexdigest()
    return fingerprints


class SampleFile:
    """Append through atomic replacement and detect edits since our last read.

    Existing bytes are preserved verbatim. A second comparison immediately before
    replacement also catches edits made while the temporary file was written.
    """

    def __init__(self, path: Path, gesture: int):
        self.path = Path(path)
        self.gesture = gesture
        self._contents = _read_optional(self.path)
        self.count = _validate_rows(self._contents or b"", gesture, self.path.name)

    def _check_unchanged(self) -> None:
        if _read_optional(self.path) != self._contents:
            raise RuntimeError(f"{self.path.name} 在采集期间被其他程序修改；已停止，未覆盖外部修改")

    def append(self, frames: list[tuple[float, float]]) -> int:
        if len(frames) != WINDOW_SIZE:
            raise ValueError("一个样本必须包含 100 帧")
        values = [value for frame in frames for value in frame]
        if len(values) != 200 or not all(math.isfinite(value) for value in values):
            raise ValueError("样本必须包含 200 个有限数值")
        self._check_unchanged()
        row = io.StringIO(newline="")
        csv.writer(row, lineterminator="\n").writerow([self.gesture, *values])
        previous = self._contents or b""
        separator = b"\n" if previous and not previous.endswith((b"\n", b"\r")) else b""
        updated = previous + separator + row.getvalue().encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary: str | None = None
        try:
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(updated)
                handle.flush()
                os.fsync(handle.fileno())
            self._check_unchanged()
            os.replace(temporary, self.path)
            temporary = None
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        self._contents = updated
        self.count += 1
        return self.count


def _looks_numeric(line: str, parts: list[str]) -> bool:
    if re.match(r"^[+-]?(?:\d|\.\d|nan\b|inf(?:inity)?\b)", line, re.I):
        return True
    # A damaged first field must invalidate the window, while a normal textual
    # console message must not. Two complete numeric fields identify a packet.
    numeric = 0
    for value in parts:
        try:
            float(value)
            numeric += 1
        except ValueError:
            pass
    return len(parts) == 3 and numeric >= 2


class CaptureProcessor:
    """Process every frame; emit UI events only at state or result changes."""

    def __init__(self, samples: SampleFile, target: int, emit: Emit):
        self.samples = samples
        self.target = target
        self.emit = emit
        self.frames: deque[tuple[float, float]] = deque(maxlen=WINDOW_SIZE)
        self.previous_state: int | None = None
        self.attempt_started = False
        self.reached_ending = False

    def _discard_history(self) -> None:
        self.frames.clear()
        self.previous_state = None
        self.attempt_started = False
        self.reached_ending = False

    def process_line(self, line: str) -> bool:
        """Return True for a valid motion frame, including repeated state 4."""
        line = line.strip()
        if not line:
            return False
        parts = line.split(",")
        try:
            if len(parts) != 3:
                raise ValueError("wrong field count")
            first, second, state_value = (float(value) for value in parts)
            if not all(math.isfinite(value) for value in (first, second, state_value)):
                raise ValueError("non-finite frame")
            if not state_value.is_integer() or state_value not in range(5):
                raise ValueError("invalid state")
        except ValueError:
            if _looks_numeric(line, parts):
                self._discard_history()
                self.emit("log", message="运动数据格式异常，已清空当前窗口；等待新的完整数据。")
            return False

        state = int(state_value)
        previous = self.previous_state
        if state == 4 and previous == 4:
            return True  # One result per contiguous end-state run.
        self.frames.append((first, second))
        if state == 2 and previous == 1:
            self.attempt_started = True
            self.reached_ending = False
        if state == 3 and self.attempt_started:
            self.reached_ending = True

        if state == 4:
            frames = list(self.frames)
            self.frames.clear()
            self.attempt_started = False
            self.reached_ending = False
            self.previous_state = 4
            if len(frames) < WINDOW_SIZE:
                self.emit("feedback", kind="info", message="这次数据尚未收齐。请握稳片刻，再开始下一次。")
                self.emit("phase", message=PHASES[0])
                return True
            # append can raise: a result is successful only after durable writing.
            try:
                count = self.samples.append(frames)
            except (OSError, RuntimeError, ValueError) as exc:
                raise SampleWriteError(f"样本未保存，请检查目录权限或剩余空间。{exc}") from exc
            self.emit("saved", gesture=self.samples.gesture, count=count, target=self.target)
            self.emit("feedback", kind="success", message=f"已保存第 {count}／{self.target} 条，握稳后继续")
            self.emit("phase", message=PHASES[0])
            return True

        if self.attempt_started and state in (0, 1) and previous in (2, 3):
            message = RETRY_ENDING if self.reached_ending else RETRY_MOTION
            self.emit("feedback", kind="retry", message=message)
            self.attempt_started = False
            self.reached_ending = False
        if state != previous:
            self.emit("phase", message=PHASES[state])
        self.previous_state = state
        return True


def collect(
    host: str,
    directory: Path,
    gesture: int,
    target: int,
    cancel: threading.Event,
    emit: Emit,
    port: int = 8080,
) -> int:
    """Collect until this class has target rows; cancellation keeps saved rows.

    Raises on invalid existing files, interrupted streams and storage errors.
    The finally clause stops data output and closes the socket on all paths.
    No inference or actual gesture action is requested.
    """
    if type(gesture) is not int or gesture not in range(len(GESTURES)):
        raise ValueError("手势编号必须为 0～12")
    if type(target) is not int or target < 1:
        raise ValueError("采集次数必须为正整数")
    directory = Path(directory).expanduser()
    samples = SampleFile(directory / f"{gesture}.csv", gesture)
    if samples.count >= target or cancel.is_set():
        return samples.count
    logs = directory / ".gesture-trainer" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    raw_path = logs / f"capture-{gesture}-{stamp}.log"
    emit("log", message=f"完整原始采集日志：{raw_path}")
    emit("log", message=f"手势 {gesture} 已有 {samples.count} 条，本次补采 {target - samples.count} 条")
    emit("phase", message=PHASES[0])
    processor = CaptureProcessor(samples, target, emit)
    connection: socket.socket | None = None
    with raw_path.open("xb") as raw:
        try:
            emit("log", message=f"正在连接 {host}:{port}")
            connection = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
            connection.settimeout(POLL_TIMEOUT)
            if cancel.is_set():
                return samples.count
            connection.sendall(b"imu\r\n")
            emit("log", message="已请求 IMU 数据模式；采集标签由当前手势按钮决定。")
            pending = bytearray()
            last_motion = time.monotonic()
            while samples.count < target and not cancel.is_set():
                try:
                    chunk = connection.recv(4096)
                except socket.timeout:
                    if time.monotonic() - last_motion > IDLE_TIMEOUT:
                        raise TimeoutError("暂未收到运动数据，请检查连接。")
                    continue
                if not chunk:
                    raise ConnectionError("暂未收到运动数据，魔杖已断开连接，请检查连接。")
                raw.write(chunk)
                raw.flush()
                pending.extend(chunk)
                while b"\n" in pending:
                    boundary = pending.index(b"\n")
                    if boundary > MAX_LINE_BYTES:
                        raise ValueError("收到过长数据行，已停止采集，请检查连接和设备日志。")
                    line = bytes(pending[:boundary])
                    del pending[:boundary + 1]
                    if cancel.is_set():
                        break
                    if processor.process_line(line.decode("utf-8", errors="replace")):
                        last_motion = time.monotonic()
                    if samples.count >= target:
                        break
                if len(pending) > MAX_LINE_BYTES:
                    raise ValueError("收到过长数据行，已停止采集，请检查连接和设备日志。")
                if time.monotonic() - last_motion > IDLE_TIMEOUT:
                    raise TimeoutError("暂未收到运动数据，请检查连接。")
        except (OSError, ValueError, RuntimeError) as exc:
            emit("log", message=f"采集未完成：{exc}")
            emit("feedback", kind="error", message=str(exc))
            raise
        finally:
            if connection is not None:
                try:
                    connection.sendall(b"stop\r\n")
                    emit("log", message="已发送 IMU 停止命令。")
                except OSError as exc:
                    emit("log", message=f"未能确认停止命令已发送：{exc}；可在网页点击 IMU停止。")
                finally:
                    connection.close()
            raw.flush()
    emit("phase", message="已停止采集，已保存的样本保留" if cancel.is_set() else "本手势已达到采集目标")
    return samples.count
