"""Local Alpha templates from explicitly delimited, calibrated three-axis windows."""
from contextlib import nullcontext
from dataclasses import dataclass
import json
import math
from pathlib import Path
from uuid import UUID, uuid4

from console.capture.gestures import GESTURES
from console.capture.smooth_preprocessing import validate_seconds
from console.inference.alpha_trajectory import (ALGORITHM, GYRO_FRAME, Rejection, Template, TemplateMatcher,
                                                path_headings, project_window)
from console.storage.io import atomic_json, file_lock, sync_directory

WINDOW_FORMAT = "alpha-gyro-window-v1"
STORE_DIRECTORY = ".gesture-trainer/pc-templates"
SYNTHETIC = "合成三轴"
IMPORTED = "导入三轴"
REJECTIONS = {
    "incomplete_window": "动作窗未完整结束，请重录或选用完整记录。",
    "missing_or_invalid_gy": "缺少有效第三轴 gy，请使用具备三轴的采集来源重新录制。",
    "unsupported_gyro_frame": "需要已校准的机体坐标（+X 指向杖尖）和 rad/s。",
    "duration_limit": "动作超过当前手势秒数，请缩短动作或调整上方秒数。",
    "outside_projection": "动作超出起始姿态的前向范围，请调整起手姿态后重录。",
    "insufficient_motion": "有效运动不足，请重录。",
    "degenerate_resampling": "轨迹无法形成连续方向，请重录。",
    "no_templates": "当前输入来源没有可用模板，请先录制并采纳。",
    "low_score": "相似度未达到 Alpha 参考门槛。",
    "ambiguous_slots": "候选槽位过于接近，请查看分数并重录。",
}


def reference_frames(count, peak, *, reverse=False, axis="gz"):
    """Independent, reproducible synthetic sweeps with all three body axes."""
    sign = -1 if reverse else 1
    frames = []
    for index in range(count):
        frame = dict(stream_id=f"synthetic-{count}-{sign}-{axis}", seq=index, t_us=index * 10000,
                     flags=0, dropped=0, gx=0.0, gy=0.0, gz=0.0)
        frame[axis] = sign * peak * math.sin(math.pi * index / (count - 1))
        frames.append(frame)
    return frames


def example_window(direction, variant):
    frames = reference_frames(41 if not variant else 57, 1.2 if not variant else 0.95,
                              reverse=direction == 1, axis="gy" if direction == 2 else "gz")
    return dict(format=WINDOW_FORMAT, gyro_frame=GYRO_FRAME, units="rad/s",
                bias_corrected=True, complete=True, frames=frames)


def trajectory(window, seconds):
    if not isinstance(window, dict) or window.get("format") != WINDOW_FORMAT:
        raise ValueError("需要完整三轴记录。旧 CSV、旧模型和现有两轴样本无法转换，原记录保留。")
    if window.get("bias_corrected") is not True:
        raise ValueError("记录缺少偏置校正声明，请使用已校准的输入重录。")
    frames = window.get("frames")
    if not isinstance(frames, list):
        raise ValueError("记录缺少采样帧，请重录。")
    try:
        points = project_window(frames, gyro_frame=window.get("gyro_frame"), units=window.get("units"),
                                complete=window.get("complete"), max_seconds=validate_seconds(seconds))
        path_headings(points)
    except Rejection as error:
        raise ValueError(REJECTIONS.get(error.reason, f"{error}，请保留原记录并重录。")) from error
    return points


def recorded_prefix(window, elapsed_seconds):
    """Replay only the samples reached by the recording clock."""
    frames = window["frames"]
    cutoff = frames[0]["t_us"] + round(elapsed_seconds * 1e6)
    captured = [frame for frame in frames if frame["t_us"] <= cutoff]
    return {**window, "frames": captured, "complete": window["complete"] and len(captured) == len(frames)}


def read_window(path, seconds):
    try:
        window = json.loads(Path(path).read_bytes(), object_pairs_hook=_unique_fields,
                            parse_float=_finite_json_number, parse_constant=_finite_json_number)
    except ValueError as error:
        raise ValueError("文件不是完整且字段唯一的三轴 JSON。旧 CSV 或模型请从原入口查看，"
                         "请使用三轴来源重录，原文件保留。") from error
    trajectory(window, seconds)
    return window


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("三轴记录存在重复字段")
    return result


def _finite_json_number(text):
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("三轴记录包含非有限数据")
    return number


@dataclass(frozen=True)
class LocalTemplate:
    slot: int
    id: str
    source: str
    window: dict
    seconds: float
    points: tuple[tuple[float, float], ...]

    @property
    def duration(self):
        frames = self.window["frames"]
        return (frames[-1]["t_us"] - frames[0]["t_us"]) / 1e6

    def matcher_template(self):
        return Template(self.slot, self.id, self.points)


class TemplateLibrary:
    def __init__(self, directory):
        self.root = Path(directory) / STORE_DIRECTORY
        self.lock = self.root / "write.lock"

    def adopt(self, slot, window, seconds, source, identity=None):
        item = self._candidate(slot, identity or uuid4().hex, window, seconds, source)
        destination = self._path(item)
        record = self._document(item)
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock, exclusive=True):
            if self._path(item, deleted=True).exists():
                raise ValueError("该模板已删除，请从已删除模板恢复。")
            if not destination.exists():
                atomic_json(destination, record)
            elif self._read(destination, slot) != item:
                raise ValueError("模板编号冲突，原模板已保留。")
        return item

    def replace(self, expected, window, seconds, source):
        """Use the selected record as the precondition, retaining its slot and ID."""
        item = self._candidate(expected.slot, expected.id, window, seconds, source)
        destination = self._path(item)
        with file_lock(self.lock, exclusive=True):
            if destination.exists() and self._read(destination, item.slot) == item:
                return item  # An identical retry is already saved.
            self._require_selected(destination, expected)
            atomic_json(destination, self._document(item))
        return item

    def delete(self, expected):
        self._move(expected, undo=False)

    def restore(self, expected):
        self._move(expected, undo=True)

    def _move(self, expected, *, undo):
        origin = self._path(expected, deleted=undo)
        destination = self._path(expected, deleted=not undo)
        with file_lock(self.lock, exclusive=True):
            if destination.exists():
                if not origin.exists() and self._read(destination, expected.slot) == expected:
                    return
                raise ValueError("该模板编号已有记录，无法覆盖。")
            self._require_selected(origin, expected)
            origin.rename(destination)
            sync_directory(destination.parent)

    @staticmethod
    def _require_selected(path, expected):
        if not path.exists() or TemplateLibrary._read(path, expected.slot) != expected:
            raise ValueError("选中的模板已变更，请刷新后重新选择。")

    def _path(self, item, *, deleted=False):
        return self.root / str(item.slot) / (item.id + (".deleted" if deleted else ".json"))

    @staticmethod
    def _candidate(slot, identity, window, seconds, source):
        if type(slot) is not int or not 0 <= slot < len(GESTURES):
            raise ValueError("手势槽位无效")
        if not isinstance(identity, str) or UUID(identity).hex != identity or source not in (SYNTHETIC, IMPORTED):
            raise ValueError("模板编号或输入来源无效")
        seconds = validate_seconds(seconds)
        points = trajectory(window, seconds)
        return LocalTemplate(slot, identity, source, window, seconds, points)

    @staticmethod
    def _document(item):
        return dict(algorithm=ALGORITHM, slot=item.slot, id=item.id, source=item.source,
                    window=item.window, seconds=item.seconds)

    def records(self, slot=None, *, deleted=False):
        slots = range(len(GESTURES)) if slot is None else (slot,)
        pattern = "*.deleted" if deleted else "*.json"
        # An empty read must not create the library. Existing reads see an
        # entire move between the active and deleted lists.
        with file_lock(self.lock, exclusive=False) if self.lock.exists() else nullcontext():
            return tuple(self._read(path, number) for number in slots
                         for path in sorted((self.root / str(number)).glob(pattern)))

    @staticmethod
    def _read(path, slot):
        try:
            record = json.loads(path.read_bytes())
            if (record["algorithm"] != ALGORITHM or type(record["slot"]) is not int or record["slot"] != slot
                    or record["id"] != path.stem or UUID(path.stem).hex != path.stem
                    or record["source"] not in (SYNTHETIC, IMPORTED)):
                raise ValueError("模板格式、槽位或来源不一致")
            points = trajectory(record["window"], record["seconds"])
            return LocalTemplate(slot, record["id"], record["source"], record["window"], record["seconds"], points)
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ValueError(f"手势 {slot} 的模板 {path.name} 无法读回，原文件保留：{error}") from error

    def match(self, window, seconds, source):
        points = trajectory(window, seconds)
        matcher = TemplateMatcher(item.matcher_template() for item in self.records() if item.source == source)
        return matcher.match_path(points)
