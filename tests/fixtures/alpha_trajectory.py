"""Deterministic Alpha inputs and optional read-only public CSV comparison."""
import argparse
import csv
import io
import itertools
import math
from pathlib import Path

from console.capture.gestures import GESTURES
from console.inference.alpha_trajectory import (
    GYRO_FRAME,
    Template,
    TemplateMatcher,
    path_headings,
    project_window,
    resample_path,
    similarity,
)
from console.storage.sample_csv import validate_rows

WINDOW = {"gyro_frame": GYRO_FRAME, "units": "rad/s", "complete": True, "max_seconds": 5}


def motion(rate, intervals=100, *, start_seq=0, start_us=120000, steps_us=(10000,)):
    """Produce 100 Hz nominal samples, with optional device-time jitter."""
    frames = []
    t_us = start_us
    steps = itertools.cycle(steps_us)
    for index in range(intervals + 1):
        gx, gy, gz = rate((t_us - start_us) / 1e6)
        frames.append({
            "stream_id": "synthetic", "seq": (start_seq + index) & 0xFFFFFFFF,
            "t_us": t_us, "flags": 0, "dropped": 0, "gx": gx, "gy": gy, "gz": gz,
        })
        t_us += next(steps)
    return frames


def swing_rate(swing=0.6, roll=0.0):
    """Body rates for the analytic orientation Rz(swing*t) Rx(roll*t)."""
    return lambda t: (roll, swing * math.sin(roll * t), swing * math.cos(roll * t))


def ray(degrees):
    angle = math.radians(degrees)
    return ((0.0, 0.0), (math.cos(angle), math.sin(angle)))


def _legacy_proxy(values):
    # Same projection signs as trace_segments; dt is nominal, not recorded.
    gx, gz = values[::2], values[1::2]
    x, y = 0.0, 0.0
    points = [(x, y)]
    for index in range(1, len(gx)):
        x += (gx[index-1] + gx[index]) / 200.0
        y -= (gz[index-1] + gz[index]) / 200.0
        points.append((x, y))
    return tuple(points)


def _show_public_csv(directory):
    total = 0
    templates, queries = [], []
    for slot in range(len(GESTURES)):
        sample_file = directory / f"{slot}.csv"
        data = sample_file.read_bytes()
        total += validate_rows(data, slot, sample_file.name)
        rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""))
        unique = dict.fromkeys(tuple(float(value) for value in row[1:]) for row in rows)
        if len(unique) < 3:
            raise ValueError(f"{sample_file.name} needs 3 distinct rows for the comparison")
        first, second, third = (_legacy_proxy(row) for row in itertools.islice(unique, 3))
        templates.extend((Template(slot, "row-a", first), Template(slot, "row-b", second)))
        queries.append(third)

    matcher = TemplateMatcher(templates)
    sample_path = queries[0]
    moved = [(1.5*x + 1, 1.5*y - 2) for x, y in sample_path]
    headings = path_headings(sample_path)
    scaled = similarity(headings, path_headings(moved))
    reversed_score = similarity(headings, path_headings(sample_path[::-1]))
    print(f"public CSV: {len(GESTURES)} slots, {total} validated rows, {len(templates)} proxy templates")
    print(f"public slot-0 probe: {len(resample_path(sample_path))} points, "
          f"scaled={scaled:.6f}, reversed={reversed_score:.6f}")
    for slot, probe in enumerate(queries):
        result = matcher.match_path(probe)
        first, second = result.candidates[:2]
        print(f"public probe {slot:2d}: {first.slot:2d}/{first.template} {first.similarity:.4f}, "
              f"{second.slot:2d}/{second.template} {second.similarity:.4f}, {result.reason}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-csv-dir", type=Path, help="tracked public 13-class CSV directory")
    args = parser.parse_args()

    wave = project_window(motion(swing_rate()), **WINDOW)
    mixed = project_window(motion(swing_rate(roll=2.4)), **WINDOW)
    expected = [(math.sin(0.6 * index / 100), 0) for index in range(101)]
    mismatch = max(math.dist(a, b) for a, b in zip(mixed, expected))
    matcher = TemplateMatcher([Template(0, "wave", wave), Template(1, "reverse", wave[::-1])])
    print(f"synthetic: {len(resample_path(mixed))} points, wave endpoint={wave[-1][0]:.6f}, "
          f"roll+swing max error={mismatch:.8f}, score={matcher.match_path(mixed).candidates[0].similarity:.6f}")
    for name, frames, overrides in (
        ("pure roll", motion(swing_rate(swing=0, roll=2.4)), {}),
        ("4-second swing", motion(swing_rate(swing=0.15), 400), {}),
        ("same swing under a 3-second limit", motion(swing_rate(swing=0.15), 400), {"max_seconds": 3}),
    ):
        result = matcher.match_window(frames, **(WINDOW | overrides))
        print(f"synthetic {name}: {result.reason}")
    if args.public_csv_dir:
        _show_public_csv(args.public_csv_dir)


if __name__ == "__main__":
    main()
