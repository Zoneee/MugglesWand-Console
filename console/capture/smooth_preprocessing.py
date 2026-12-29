"""Continuous 6 Hz EMA, shape-independent segmentation and 100-point features.

The maximum gesture duration is an acceptance policy, deliberately excluded
from the numerical feature profile hash. Raw records are never modified.
"""
from __future__ import annotations

import bisect
import copy
import hashlib
import json
import math

from console.capture.raw_preprocessing import _f32, _one, _pair, validate_frames

PROFILE_ID = "smooth100-v3"
PROFILE = {
    "id": PROFILE_ID, "version": 3, "sample_hz": 100,
    "features": 2, "output_samples": 100,
    "filter": "causal-ema", "cutoff_hz": 6.0,
    "filter_alpha": "float32(1-exp(-2*pi*6*dt_seconds))",
    "filter_update": "float32(previous+float32(alpha*float32(raw-previous)))",
    "filter_seed": "first-frame", "filter_state_version": 1,
    "start_rad_s": 0.35, "still_rad_s": 0.15,
    "ready_us": 200000, "start_us": 30000, "end_us": 250000,
    "min_motion_us": 150000, "context_us": 50000,
    "min_interval_us": 5000, "max_interval_us": 15000,
    "interpolation": "linear-time-endpoints", "manual_gate": "none-trim-still",
}
PROFILE_HASH = hashlib.sha256(json.dumps(PROFILE, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_seconds(seconds) -> float:
    if isinstance(seconds, bool):
        raise ValueError("手势秒数须为 1～5 秒，步长 0.5 秒")
    try:
        number = float(seconds)
    except (TypeError, ValueError) as error:
        raise ValueError("手势秒数须为 1～5 秒，步长 0.5 秒") from error
    if not math.isfinite(number) or not 1 <= number <= 5 or number * 2 != round(number * 2):
        raise ValueError("手势秒数须为 1～5 秒，步长 0.5 秒")
    return number


def policy(seconds=3) -> dict:
    seconds = validate_seconds(seconds)
    return {"version": 1, "max_seconds": seconds, "max_motion_us": int(seconds * 1_000_000)}


def _ema(previous, raw, dt_us):
    alpha = _f32(1.0 - math.exp(-37.69911184307752 * (dt_us / 1_000_000.0)))
    return _f32(previous + _f32(alpha * _f32(_f32(raw) - previous)))


class Filter:
    """State is the filter state immediately BEFORE the next raw frame."""
    def __init__(self, state=None):
        self.reset()
        if state is None:
            return
        if not isinstance(state, dict) or state.get("version") != 1:
            raise ValueError("滤波初始状态版本无效")
        previous = state.get("previous_frame")
        if previous is None:
            if state.get("gx") is not None or state.get("gz") is not None:
                raise ValueError("空滤波状态不能含有历史输出")
            return
        _one(previous)
        for name in ("gx", "gz"):
            value = state.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("滤波初始输出无效")
            try:
                if _f32(value) != value:
                    raise ValueError("滤波初始输出必须是精确 float32 值")
            except OverflowError as error:
                raise ValueError("滤波初始输出超出 float32 范围") from error
        self._previous = dict(previous)
        self._gx, self._gz = state["gx"], state["gz"]

    def reset(self):
        self._previous = None
        self._gx = self._gz = None

    @property
    def state(self):
        return {"version": 1, "previous_frame": copy.deepcopy(self._previous),
                "gx": self._gx, "gz": self._gz}

    def feed(self, raw: dict) -> dict:
        try:
            _one(raw)
            if self._previous is not None:
                _pair(self._previous, raw)
        except ValueError:
            self.reset()
            raise
        result = dict(raw)
        try:
            if self._previous is None:
                self._gx, self._gz = _f32(raw["gx"]), _f32(raw["gz"])
            else:
                delta = raw["t_us"] - self._previous["t_us"]
                self._gx = _ema(self._gx, raw["gx"], delta)
                self._gz = _ema(self._gz, raw["gz"], delta)
            if not math.isfinite(self._gx) or not math.isfinite(self._gz):
                raise ValueError("滤波结果超出 float32 范围")
        except (OverflowError, ValueError) as error:
            self.reset()
            raise ValueError("滤波结果超出 float32 范围") from error
        result["gx"], result["gz"] = self._gx, self._gz
        self._previous = {key: raw[key] for key in ("stream_id", "seq", "t_us", "gx", "gz", "flags", "dropped")}
        return result


def _strength(frame):
    return math.hypot(frame["gx"], frame["gz"])


def _prepare_filtered(filtered, manual, max_seconds):
    limits = policy(max_seconds)
    if len(filtered) < 2:
        raise ValueError("至少需要两帧运动数据")
    times = [f["t_us"] for f in filtered]
    moving = [i for i, f in enumerate(filtered) if _strength(f) > PROFILE["still_rad_s"]]
    weak = not moving
    start, end = 0, len(filtered) - 1
    if moving:
        first, last = moving[0], moving[-1]
        duration = times[last] - times[first]
        weak = duration < PROFILE["min_motion_us"] or max(_strength(f) for f in filtered) < PROFILE["start_rad_s"]
        if duration > limits["max_motion_us"]:
            raise ValueError(f"动作超过 {limits['max_seconds']:g} 秒上限")
        if not manual and duration < PROFILE["min_motion_us"]:
            raise ValueError("自动动作太短")
        start = bisect.bisect_left(times, max(0, times[first] - PROFILE["context_us"]))
        end = bisect.bisect_right(times, times[last] + PROFILE["context_us"]) - 1
    elif not manual:
        raise ValueError("没有检测到可截取的动作")
    elif times[-1] - times[0] > limits["max_motion_us"]:
        raise ValueError(f"手动录制超过 {limits['max_seconds']:g} 秒上限")
    span = times[end] - times[start]
    features, cursor = [], start
    for index in range(100):
        target = span * index
        while cursor < end and (times[cursor + 1] - times[start]) * 99 < target:
            cursor += 1
        following = min(cursor + 1, end)
        left = (times[cursor] - times[start]) * 99
        width = (times[following] - times[cursor]) * 99
        fraction = (target - left) / width if width else 0.0
        features.append([_f32(filtered[cursor][name] * (1.0 - fraction) + filtered[following][name] * fraction)
                         for name in ("gx", "gz")])
    return {"features": features, "used_start": start, "used_end": end, "weak_signal": weak}


def preprocess(raw: list[dict], manual=False, initial_state=None, max_seconds=3) -> dict:
    limits = policy(max_seconds)
    if not raw:
        raise ValueError("没有运动数据")
    if len(raw) > (limits["max_motion_us"] + 350000) // PROFILE["min_interval_us"] + 4:
        raise ValueError("动作缓冲区已满")
    filt = Filter(initial_state)
    seed = filt.state
    filtered = [filt.feed(frame) for frame in raw]
    result = _prepare_filtered(filtered, manual, max_seconds)
    result.update(filtered_frames=filtered, filtered=filtered, initial_state=seed,
                  final_state=filt.state, policy=policy(max_seconds))
    return result


def preprocess_legacy_window(values, max_seconds=3) -> dict:
    """Explicit 100 Hz assumption for old 100x2 values; no fabricated raw frames."""
    policy(max_seconds)
    if len(values) != 100:
        raise ValueError("旧数据窗口必须包含 100 组两路数值")
    filtered, previous = [], None
    for i, pair in enumerate(values):
        if len(pair) != 2 or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in pair):
            raise ValueError("旧窗口包含无效数值")
        now = [_f32(x) for x in pair]
        if previous is not None:
            now = [_ema(previous[j], now[j], 10000) for j in range(2)]
        filtered.append({"t_us": i * 10000, "gx": now[0], "gz": now[1]})
        previous = now
    result = _prepare_filtered(filtered, True, max_seconds)
    result.update(filtered_values=[[x["gx"], x["gz"]] for x in filtered], timing_assumed=True,
                  assumed_sample_hz=100, policy=policy(max_seconds))
    return result


class Segmenter:
    def __init__(self, max_seconds=3):
        self.max_seconds = validate_seconds(max_seconds)
        self.limits = policy(max_seconds)
        self.capacity = (self.limits["max_motion_us"] + 350000) // PROFILE["min_interval_us"] + 4
        self.filter = Filter()
        self.reset()

    def _clear_gate(self):
        self.phase = "请先握稳，等待准备完成"
        self._state = "waiting"
        self._frames, self._filtered, self._seeds = [], [], []
        self._quiet = self._on = self._motion_start = self._last_motion = None

    def reset(self):
        self.filter.reset()
        self._clear_gate()

    @property
    def active(self):
        return self._state == "moving"

    @property
    def pending_frames(self):
        return [dict(f) for f in self._frames]

    @property
    def pending_initial_state(self):
        return copy.deepcopy(self._seeds[0]) if self._seeds else self.filter.state

    @property
    def filtered_frames(self):
        return [dict(f) for f in self._filtered]

    def _trim_before(self, time):
        count = bisect.bisect_left([f["t_us"] for f in self._frames], max(0, time))
        if count:
            del self._frames[:count]
            del self._filtered[:count]
            del self._seeds[:count]

    def _event(self, status, reason="", count=None):
        count = len(self._frames) if count is None else count
        frames = self._frames[:count]
        filtered = self._filtered[:count]
        seed = copy.deepcopy(self._seeds[0]) if self._seeds else Filter().state
        event = {"status": status, "reason": reason, "frames": frames, "filtered_frames": filtered,
                 "filtered": filtered, "initial_state": seed, "policy": self.limits.copy()}
        if status == "complete":
            try:
                event.update(_prepare_filtered(filtered, False, self.max_seconds))
            except ValueError as error:
                event.update(status="rejected", reason=str(error))
        # Successful/ordinary rejected gestures do not restart the continuous
        # EMA. A source discontinuity resets the Filter itself before this call.
        self._clear_gate()
        return event

    def feed(self, raw):
        seed = self.filter.state
        try:
            filtered = self.filter.feed(raw)
        except ValueError as error:
            return self._event("rejected", str(error))
        if len(self._frames) >= self.capacity:
            return self._event("rejected", "动作缓冲区已满")
        self._frames.append(dict(raw))
        self._filtered.append(filtered)
        self._seeds.append(seed)
        now = raw["t_us"]
        motion = _strength(filtered)
        quiet = motion <= PROFILE["still_rad_s"]
        if self._state != "moving":
            self._trim_before(now - PROFILE["ready_us"] - PROFILE["context_us"] - PROFILE["start_us"])
        if self._state == "waiting":
            if quiet:
                if self._quiet is None:
                    self._quiet = now
                if now - self._quiet >= PROFILE["ready_us"]:
                    self._state, self._quiet = "ready", None
                    self.phase = "已准备好，可以开始手势"
            else:
                self._quiet = None
            return None
        if self._state == "ready":
            if motion >= PROFILE["start_rad_s"]:
                if self._on is None:
                    self._on = now
                if now - self._on >= PROFILE["start_us"]:
                    self._state, self._motion_start, self._last_motion, self._quiet = "moving", self._on, now, None
                    self._trim_before(self._on - PROFILE["context_us"])
                    self.phase = "正在记录动作，完成后停稳"
            else:
                self._on = None
            return None
        if quiet:
            if self._quiet is None:
                self._quiet = now
            self.phase = "动作正在收尾，请停稳"
        else:
            self._quiet, self._last_motion = None, now
            self.phase = "正在记录动作，完成后停稳"
        if self._last_motion - self._motion_start > self.limits["max_motion_us"]:
            return self._event("rejected", f"动作超过 {self.max_seconds:g} 秒上限")
        if self._quiet is not None and now - self._quiet >= PROFILE["end_us"]:
            count = bisect.bisect_right([f["t_us"] for f in self._frames], self._last_motion + PROFILE["context_us"])
            event = self._event("complete", count=count)
            if event["status"] == "complete":
                self.phase = "本次动作已截取，握稳后继续"
            return event
        return None
