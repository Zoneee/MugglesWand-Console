"""Versioned, timestamp-based gesture preprocessing; standard library only.

Manual bounds deliberately do not enforce the automatic motion gate. The same
crop/interpolation is used by the portable C++ implementation on the wand.
"""
from __future__ import annotations

import bisect
import hashlib
from console.storage.io import sorted_json_bytes
import math
import struct

PROFILE_ID = "resample100-v2"
PROFILE = {
    "id": PROFILE_ID, "version": 2, "sample_hz": 100,
    "features": 2, "output_samples": 100,
    "start_rad_s": 0.35, "still_rad_s": 0.15,
    "ready_us": 200000, "start_us": 30000, "end_us": 250000,
    "min_motion_us": 150000, "max_motion_us": 3000000,
    "context_us": 50000, "min_interval_us": 5000, "max_interval_us": 15000,
    "interpolation": "linear-time-endpoints", "manual_gate": "none-trim-still",
}
PROFILE_HASH = hashlib.sha256(sorted_json_bytes(PROFILE, ascii_only=True)).hexdigest()


def _one(frame):
    if not isinstance(frame, dict):
        raise ValueError("采样帧必须是对象")
    if not isinstance(frame.get("stream_id"), str) or not frame["stream_id"]:
        raise ValueError("采样流编号无效")
    for name in ("seq", "t_us", "flags", "dropped"):
        value = frame.get(name)
        if type(value) is not int or value < 0 or value > (0xFFFFFFFFFFFFFFFF if name == "t_us" else 0xFFFFFFFF):
            raise ValueError(f"采样字段 {name} 无效")
    for name in ("gx", "gz"):
        value = frame.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("运动数据含非有限数值")
        try:
            if not math.isfinite(_f32(value)):
                raise ValueError("运动数据超出 float32 范围")
        except (OverflowError, struct.error) as error:
            raise ValueError("运动数据超出 float32 范围") from error
    if frame["flags"]:
        raise ValueError("设备报告采样质量异常")


def _pair(previous, current):
    if current["stream_id"] != previous["stream_id"]:
        raise ValueError("采样流已变化")
    if (current["seq"] - previous["seq"]) & 0xFFFFFFFF != 1:
        raise ValueError("采样序号不连续")
    interval = current["t_us"] - previous["t_us"]
    if not PROFILE["min_interval_us"] <= interval <= PROFILE["max_interval_us"]:
        raise ValueError("采样时间不连续")
    if current["dropped"] != previous["dropped"]:
        raise ValueError("设备报告丢帧")


def validate_frames(frames: list[dict]) -> None:
    if not frames:
        raise ValueError("没有运动数据")
    previous = None
    for frame in frames:
        _one(frame)
        if previous is not None:
            _pair(previous, frame)
        previous = frame


def _f32(value):
    return struct.unpack("f", struct.pack("f", value))[0]


def _strength(frame):
    return math.hypot(_f32(frame["gx"]), _f32(frame["gz"]))


def preprocess(frames: list[dict], manual: bool = False) -> dict:
    validate_frames(frames)
    if len(frames) < 2:
        raise ValueError("至少需要两帧运动数据")
    times = [frame["t_us"] for frame in frames]
    moving = [index for index, frame in enumerate(frames) if _strength(frame) > PROFILE["still_rad_s"]]
    weak = not moving
    start, end = 0, len(frames) - 1
    if moving:
        first, last = moving[0], moving[-1]
        duration = times[last] - times[first]
        weak = duration < PROFILE["min_motion_us"] or max(_strength(frame) for frame in frames) < PROFILE["start_rad_s"]
        if not manual and not PROFILE["min_motion_us"] <= duration <= PROFILE["max_motion_us"]:
            raise ValueError("自动动作时长须为 0.15～3 秒")
        start = bisect.bisect_left(times, max(0, times[first] - PROFILE["context_us"]))
        end = bisect.bisect_right(times, times[last] + PROFILE["context_us"]) - 1
    elif not manual:
        raise ValueError("没有检测到可截取的动作")
    # Integer timestamp numerators avoid loss of precision in long-running streams.
    span = times[end] - times[start]
    features = []
    cursor = start
    for index in range(PROFILE["output_samples"]):
        target = span * index
        while cursor < end and (times[cursor + 1] - times[start]) * 99 < target:
            cursor += 1
        following = min(cursor + 1, end)
        left = (times[cursor] - times[start]) * 99
        width = (times[following] - times[cursor]) * 99
        fraction = (target - left) / width if width else 0.0
        features.append([_f32(_f32(frames[cursor][name]) * (1.0 - fraction) + _f32(frames[following][name]) * fraction)
                         for name in ("gx", "gz")])
    return {"features": features, "used_start": start, "used_end": end, "weak_signal": weak}


class Segmenter:
    """Shape-independent automatic gate. A discontinuity always resets it."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.phase = "请先握稳，等待准备完成"
        self._state = "waiting"
        self._frames = []
        self._previous = None
        self._quiet = None
        self._on = None
        self._motion_start = None
        self._last_motion = None

    @property
    def active(self):
        return self._state == "moving"

    @property
    def pending_frames(self):
        return [dict(frame) for frame in self._frames]

    def _rejected(self, frames, reason):
        self.reset()
        return {"status": "rejected", "frames": frames, "reason": reason}

    def feed(self, frame: dict):
        try:
            _one(frame)
            if self._previous is not None:
                _pair(self._previous, frame)
        except ValueError as error:
            return self._rejected(self._frames[:], str(error))
        frame = dict(frame)
        self._previous = frame
        self._frames.append(frame)
        now = frame["t_us"]
        strength = _strength(frame)
        quiet = strength <= PROFILE["still_rad_s"]
        if self._state != "moving":
            # Only context and confirmation history are needed before a trigger.
            earliest = now - PROFILE["ready_us"] - PROFILE["context_us"] - PROFILE["start_us"]
            while len(self._frames) > 1 and self._frames[0]["t_us"] < earliest:
                self._frames.pop(0)
        if self._state == "waiting":
            if quiet:
                if self._quiet is None:
                    self._quiet = now
                if now - self._quiet >= PROFILE["ready_us"]:
                    self._state = "ready"
                    self._quiet = None
                    self.phase = "已准备好，可以开始手势"
            else:
                self._quiet = None
            return None
        if self._state == "ready":
            if strength >= PROFILE["start_rad_s"]:
                if self._on is None:
                    self._on = now
                if now - self._on >= PROFILE["start_us"]:
                    self._state = "moving"
                    self._motion_start = self._on
                    self._last_motion = now
                    self._quiet = None
                    earliest = self._on - PROFILE["context_us"]
                    self._frames = [item for item in self._frames if item["t_us"] >= earliest]
                    self.phase = "正在记录动作，完成后停稳"
            else:
                self._on = None
            return None
        if quiet:
            if self._quiet is None:
                self._quiet = now
            self.phase = "动作正在收尾，请停稳"
        else:
            self._quiet = None
            self._last_motion = now
            self.phase = "正在记录动作，完成后停稳"
        if self._last_motion - self._motion_start > PROFILE["max_motion_us"]:
            return self._rejected(self._frames[:], "动作超过 3 秒，未保存；请重新握稳后再试")
        if self._quiet is not None and now - self._quiet >= PROFILE["end_us"]:
            frames = [item for item in self._frames
                      if item["t_us"] <= self._last_motion + PROFILE["context_us"]]
            if self._last_motion - self._motion_start < PROFILE["min_motion_us"]:
                return self._rejected(frames, "动作太短，未形成完整的自动采集片段")
            try:
                preprocess(frames)
            except ValueError as error:
                return self._rejected(frames, str(error))
            self.reset()
            self.phase = "本次动作已截取，握稳后继续"
            return {"status": "complete", "frames": frames, "reason": ""}
        if len(self._frames) > 700:
            return self._rejected(self._frames[:], "动作缓冲区已满，未保存")
        return None
