"""Offline Alpha experiment: relative pointing paths and directional matching."""
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import math

from console.capture.gestures import GESTURES
from console.capture.raw_preprocessing import validate_frames

ALGORITHM = "alpha-pointing-directions-v1"
GYRO_FRAME = "wand-body+x-forward"
POINT_COUNT = 100
REFERENCE_SCORE = 80.0
REFERENCE_MARGIN = 5.0
MIN_EXCURSION = 0.02  # Dimensionless transverse displacement of a unit vector.
MAX_FLOAT32 = float.fromhex("0x1.fffffep127")

Point = tuple[float, float]
Quaternion = tuple[float, float, float, float]


class Rejection(ValueError):
    """An unusable observation with a machine-readable reason."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        super().__init__(detail or reason)


def _finite(value) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _at_or_below(value: float, boundary: float) -> bool:
    # Integration, resampling and scoring can round an exact boundary upward.
    return value <= boundary or math.isclose(value, boundary, rel_tol=0.0, abs_tol=1e-12)


def _rotate_step(q: Quaternion, rotation: tuple[float, float, float]) -> Quaternion:
    """Compose the body-frame rotation exponential on the right."""
    angle = math.hypot(*rotation)
    if angle == 0:
        return q
    half = angle / 2
    scale = math.sin(half) / angle
    a = math.cos(half)
    b, c, d = (axis * scale for axis in rotation)
    w, x, y, z = q
    updated = (
        w * a - x * b - y * c - z * d,
        w * b + x * a + y * d - z * c,
        w * c - x * d + y * a + z * b,
        w * d + x * c - y * b + z * a,
    )
    norm = math.hypot(*updated)
    return tuple(component / norm for component in updated)


def project_window(frames: list[dict], *, gyro_frame: str, units: str,
                   complete: bool, max_seconds: float) -> tuple[Point, ...]:
    """Project the unit shaft direction onto the start-pose YZ plane.

    Supply an explicitly delimited window of stable, right-handed body rates
    (gx, gy, gz), bias-corrected by the caller. The caller must map the positive
    shaft direction to +X. An uninterrupted prefix does not establish that the
    action finished. Pass complete=True only for a known complete window.
    """
    if not _finite(max_seconds) or max_seconds <= 0:
        raise ValueError("max_seconds must be positive and finite")
    if complete is not True:
        raise Rejection("incomplete_window")
    if gyro_frame != GYRO_FRAME or units != "rad/s":
        raise Rejection("unsupported_gyro_frame", "expected body-frame rad/s with +X pointing toward the tip")
    try:
        validate_frames(frames)
    except (ValueError, OverflowError) as error:
        raise Rejection("invalid_stream", str(error)) from error
    if len(frames) < 2:
        raise Rejection("incomplete_window")
    if any(not _finite(frame.get("gy")) or abs(frame["gy"]) > MAX_FLOAT32
           for frame in frames):
        raise Rejection("missing_or_invalid_gy")
    if (frames[-1]["t_us"] - frames[0]["t_us"]) / 1e6 > max_seconds:
        raise Rejection("duration_limit")

    attitude = (1.0, 0.0, 0.0, 0.0)
    points = [(0.0, 0.0)]
    for previous, current in zip(frames, frames[1:]):
        half_dt = (current["t_us"] - previous["t_us"]) / 2e6
        rotation = tuple((previous[axis] + current[axis]) * half_dt for axis in ("gx", "gy", "gz"))
        attitude = _rotate_step(attitude, rotation)
        w, x, y, z = attitude
        if _at_or_below(1 - 2 * (y * y + z * z), 0.0):
            raise Rejection("outside_projection", "shaft left the forward hemisphere of the start pose")
        points.append((2 * (x * y + w * z), 2 * (x * z - w * y)))

    if _at_or_below(max(math.hypot(*point) for point in points), MIN_EXCURSION):
        raise Rejection("insufficient_motion")
    return tuple(points)


def resample_path(points: Sequence[Point]) -> tuple[Point, ...]:
    """Interpolate 100 equal arc-length positions on the ordered polyline."""
    vertices: list[Point] = []
    distances: list[float] = []
    distance = 0.0
    for point in points:
        try:
            x, y = point
        except (TypeError, ValueError) as error:
            raise Rejection("invalid_path") from error
        if not _finite(x) or not _finite(y):
            raise Rejection("invalid_path")
        if vertices:
            segment = math.dist(vertices[-1], (x, y))
            if segment == 0:
                continue
            if not math.isfinite(distance + segment) or distance + segment == distance:
                raise Rejection("invalid_path")
            distance += segment
        vertices.append((x, y))
        distances.append(distance)

    if len(vertices) < 2:
        raise Rejection("insufficient_motion")
    result = [vertices[0]]
    end = 1
    for index in range(1, POINT_COUNT - 1):
        target = distance * (index / (POINT_COUNT - 1))
        while distances[end] < target:
            end += 1
        fraction = (target - distances[end - 1]) / (distances[end] - distances[end - 1])
        start_x, start_y = vertices[end - 1]
        end_x, end_y = vertices[end]
        result.append((start_x + fraction * (end_x - start_x), start_y + fraction * (end_y - start_y)))
    return (*result, vertices[-1])


def path_headings(points: Sequence[Point]) -> tuple[float, ...]:
    """Describe the 99 directed segments of the resampled path."""
    sampled = resample_path(points)
    headings = []
    for (x, y), (end_x, end_y) in zip(sampled, sampled[1:]):
        if (x, y) == (end_x, end_y):
            raise Rejection("degenerate_resampling")
        headings.append(math.atan2(end_y - y, end_x - x))
    return tuple(headings)


def similarity(headings: Sequence[float], template: Sequence[float]) -> float:
    """Linear [0, 100] similarity using the mean shortest angular difference."""
    if len(headings) != POINT_COUNT - 1 or len(template) != POINT_COUNT - 1:
        raise ValueError("expected 99 headings for each path")
    if any(not _finite(angle) or abs(angle) > math.pi for path in (headings, template) for angle in path):
        raise ValueError("expected finite headings in [-pi, pi] radians")
    mean_error = math.fsum(abs(math.remainder(a - b, math.tau)) for a, b in zip(headings, template)) / len(headings)
    return 100.0 * (1.0 - mean_error / math.pi)


@dataclass(frozen=True)
class Template:
    slot: int
    name: str
    points: Sequence[Point]


@dataclass(frozen=True)
class Candidate:
    slot: int
    template: str
    similarity: float


@dataclass(frozen=True)
class Match:
    slot: int | None
    reason: str
    candidates: tuple[Candidate, ...] = ()
    detail: str = ""


class TemplateMatcher:
    """Rank the best template per slot, keeping every populated slot for diagnosis."""

    def __init__(self, templates: Iterable[Template] = ()):
        self._slots: list[dict[str, tuple[float, ...]]] = [{} for _ in GESTURES]
        for template in templates:
            if type(template.slot) is not int or not 0 <= template.slot < len(GESTURES):
                raise ValueError("gesture slot must be in 0..12")
            slot = self._slots[template.slot]
            if not isinstance(template.name, str) or not template.name.strip() or template.name in slot:
                raise ValueError("template names must be nonempty and unique within a slot")
            slot[template.name] = path_headings(template.points)

    def match_path(self, points: Sequence[Point]) -> Match:
        try:
            headings = path_headings(points)
        except Rejection as error:
            return Match(None, error.reason, detail=str(error))
        best = []
        for slot, templates in enumerate(self._slots):
            if templates:
                scores = (Candidate(slot, name, similarity(headings, angles))
                          for name, angles in templates.items())
                best.append(min(scores, key=lambda candidate: (-candidate.similarity, candidate.template)))
        ranked = tuple(sorted(best, key=lambda candidate: (-candidate.similarity, candidate.slot)))
        if not ranked:
            return Match(None, "no_templates")
        winner = ranked[0]
        if _at_or_below(winner.similarity, REFERENCE_SCORE):
            return Match(None, "low_score", ranked)
        if len(ranked) > 1 and _at_or_below(winner.similarity - ranked[1].similarity, REFERENCE_MARGIN):
            return Match(None, "ambiguous_slots", ranked)
        return Match(winner.slot, "accepted", ranked)

    def match_window(self, frames: list[dict], *, gyro_frame: str, units: str,
                     complete: bool, max_seconds: float) -> Match:
        try:
            points = project_window(frames, gyro_frame=gyro_frame, units=units,
                                    complete=complete, max_seconds=max_seconds)
        except Rejection as error:
            return Match(None, error.reason, detail=str(error))
        return self.match_path(points)
