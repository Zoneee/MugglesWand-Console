"""Shared-vector tests execute the actual portable firmware implementation."""
from __future__ import annotations

import copy
import math
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[2]
if str(TOOL) not in sys.path:
    sys.path.insert(0, str(TOOL))
from console.capture import raw_preprocessing as p


def frames(values, intervals=None, begin=0):
    result, time = [], begin
    for index, value in enumerate(values):
        if index:
            time += intervals[(index - 1) % len(intervals)] if intervals else 10000
        gx, gz = value if isinstance(value, tuple) else (value, 0.0)
        result.append(dict(stream_id="test", seq=index, t_us=time, gx=gx, gz=gz, flags=0, dropped=0))
    return result


def action(moving=80, amplitude=0.8, quiet=40):
    return frames([0.0] * quiet + [amplitude] * moving + [0.0] * quiet)


def feed_all(raw):
    segmenter = p.Segmenter()
    events = []
    for index, frame in enumerate(raw):
        result = segmenter.feed(frame)
        if result:
            events.append((index, result))
    return events


class PreprocessingTests(unittest.TestCase):
    def test_single_field_check_and_stream_integrity(self):
        raw = action()
        p.validate_frames(raw[:1])
        p.validate_frames(raw)
        modifications = [
            ("seq", raw[10]["seq"] + 1), ("t_us", raw[10]["t_us"] + 6000),
            ("stream_id", "another"), ("dropped", 1), ("flags", 1),
            ("gx", math.nan), ("gz", math.inf), ("gx", 1e300),
        ]
        for field, value in modifications:
            with self.subTest(field=field, value=value):
                bad = copy.deepcopy(raw)
                bad[10][field] = value
                with self.assertRaises(ValueError):
                    p.validate_frames(bad)
        p.validate_frames(frames([0.0] * 10, intervals=[5000, 15000]))
        for gap in (4999, 15001):
            with self.assertRaises(ValueError):
                p.validate_frames(frames([0.0] * 2, intervals=[gap]))

    def test_manual_records_weak_and_short_motion_without_automatic_gate(self):
        still = p.preprocess(frames([0.0] * 20), manual=True)
        self.assertTrue(still["weak_signal"])
        self.assertEqual(still["features"], [[0.0, 0.0]] * 100)
        self.assertEqual((still["used_start"], still["used_end"]), (0, 19))
        short = frames([0.0] * 10 + [0.2] * 3 + [0.0] * 10)
        result = p.preprocess(short, manual=True)
        self.assertTrue(result["weak_signal"])
        self.assertEqual((result["used_start"], result["used_end"]), (5, 17))
        with self.assertRaises(ValueError):
            p.preprocess(short)
        with self.assertRaises(ValueError):
            p.preprocess(short[:1], manual=True)

    def test_interpolation_is_in_time_preserves_endpoints_and_relative_time_precision(self):
        raw = frames([(0.2, -0.4), (0.4, -0.8), (0.8, -1.6)], intervals=[5000, 15000], begin=10**16)
        result = p.preprocess(raw, manual=True)["features"]
        self.assertAlmostEqual(result[0][0], 0.2, places=6)
        self.assertAlmostEqual(result[-1][0], 0.8, places=6)
        # At 10.1ms this is between the second and third samples, not the
        # midpoint in array-index space.
        t = 20000 * 50 / 99
        expected = 0.4 + (0.8 - 0.4) * (t - 5000) / 15000
        self.assertAlmostEqual(result[50][0], expected, places=6)
        self.assertAlmostEqual(result[50][1], -2 * expected, places=6)

    def test_one_direction_motion_is_accepted_without_old_peak_requirement(self):
        raw = action()
        events = feed_all(raw)
        self.assertEqual(len(events), 1)
        event = events[0][1]
        self.assertEqual(event["status"], "complete")
        self.assertEqual(event["frames"][0]["seq"], 35)
        self.assertEqual(event["frames"][-1]["seq"], 124)
        self.assertEqual(len(p.preprocess(event["frames"])["features"]), 100)

    def test_static_waiting_spike_and_short_motion_do_not_become_samples(self):
        self.assertEqual(feed_all(frames([0.0] * 100)), [])
        self.assertEqual(feed_all(frames([0.0] * 40 + [5.0] + [0.0] * 40)), [])
        events = feed_all(action(moving=5))
        self.assertEqual([result["status"] for _, result in events], ["rejected"])

    def test_limit_rejects_full_long_action_and_recovers_for_next(self):
        allowed = feed_all(action(moving=301))  # first-to-last duration 3s
        self.assertEqual([event["status"] for _, event in allowed], ["complete"])
        rejected = feed_all(action(moving=302))
        self.assertEqual([event["status"] for _, event in rejected], ["rejected"])
        repeated = frames([0.0] * 40 + [0.8] * 302 + [0.0] * 50 + [0.8] * 50 + [0.0] * 40)
        self.assertEqual([event["status"] for _, event in feed_all(repeated)], ["rejected", "complete"])

    def test_discontinuity_discards_current_attempt_and_never_splices_streams(self):
        raw = action()
        raw[80]["flags"] = 1
        events = feed_all(raw)
        self.assertEqual([event["status"] for _, event in events], ["rejected"])
        changed = action()
        for frame in changed[80:]:
            frame["stream_id"] = "next"
        self.assertEqual([event["status"] for _, event in feed_all(changed)], ["rejected"])

    def test_pause_shorter_than_end_confirmation_stays_in_one_gesture(self):
        raw = frames([0.0] * 40 + [0.8] * 40 + [0.0] * 24 + [0.8] * 40 + [0.0] * 50)
        self.assertEqual([event["status"] for _, event in feed_all(raw)], ["complete"])
        separated = frames([0.0] * 40 + [0.8] * 40 + [0.0] * 60 + [0.8] * 40 + [0.0] * 50)
        self.assertEqual([event["status"] for _, event in feed_all(separated)], ["complete", "complete"])


@unittest.skipUnless(shutil.which("g++"), "host g++ is required for firmware parity")
class FirmwareParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.program = Path(cls.temporary.name) / "preprocess"
        model = TOOL.parent.parent / "2.Firmware/MugglesWand-src/src/Model"
        subprocess.run(["g++", "-std=c++11", "-Wall", "-Wextra", "-Werror", "-I", str(model),
                        str(model / "GesturePreprocess.cpp"), str((Path(__file__).resolve().parents[1] / "fixtures/preprocess_host.cpp")),
                        "-o", str(cls.program)], check=True, capture_output=True, text=True)

    def run_host(self, mode, raw, manual=False):
        content = [f"{mode} {int(manual)} {len(raw)}"]
        content.extend(f"{f['seq']} {f['t_us']} {f['gx']:.17g} {f['gz']:.17g} {f['flags']} {f['dropped']}" for f in raw)
        result = subprocess.run([str(self.program)], input="\n".join(content) + "\n",
                                text=True, capture_output=True, check=True, timeout=10)
        return result.stdout.splitlines()

    def assert_prepared(self, expected, lines):
        first, last, weak = map(int, lines[0].split())
        self.assertEqual((first, last, bool(weak)),
                         (expected["used_start"], expected["used_end"], expected["weak_signal"]))
        self.assertEqual(len(lines[1:]), 100)
        for wanted, line in zip(expected["features"], lines[1:]):
            actual = list(map(float, line.split()))
            for a, b in zip(wanted, actual):
                self.assertAlmostEqual(a, b, delta=max(2e-7, abs(a) * 1e-7))

    def test_profile_hash_and_name_match_exactly(self):
        lines = self.run_host("H", [])
        self.assertEqual(lines, [p.PROFILE_ID, p.PROFILE_HASH])

    def test_manual_timestamp_interpolation_matches_cpp_for_shared_vectors(self):
        vectors = [
            frames([0.0] * 30), frames([0.0] * 10 + [0.2] * 3 + [0.0] * 10),
            frames([(math.sin(i / 13), math.cos(i / 21)) for i in range(250)], intervals=[8000, 12000]),
            frames([(0.2, -0.4), (0.4, -0.8), (0.8, -1.6)], intervals=[5000, 15000], begin=10**16),
        ]
        for raw in vectors:
            with self.subTest(frames=len(raw)):
                expected = p.preprocess(raw, manual=True)
                lines = self.run_host("P", raw, manual=True)
                self.assertEqual(lines[0], "ok")
                self.assert_prepared(expected, lines[1:])

    def test_automatic_windows_and_features_match_cpp_including_failures(self):
        gap = action()
        for frame in gap[70:]:
            frame["seq"] += 1
        vectors = [action(), action(5), action(301), action(302), gap,
                   frames([0.0] * 40 + [0.8] * 60 + [0.0] * 24 + [0.8] * 30 + [0.0] * 50),
                   frames([0.0] * 40 + [0.35] * 60 + [0.0] * 50),
                   frames([0.0] * 50 + [0.8] * 60 + [0.0] * 50, intervals=[5000, 15000])]
        for raw in vectors:
            with self.subTest(length=len(raw), peak=max(f["gx"] for f in raw)):
                events = feed_all(raw)
                lines = self.run_host("S", raw)
                at = 0
                for index, event in events:
                    status, actual_index, count, first, last = lines[at].split()
                    at += 1
                    self.assertEqual((status, int(actual_index), int(count)),
                                     (event["status"], index, len(event["frames"])))
                    self.assertEqual((int(first), int(last)),
                                     (event["frames"][0]["seq"], event["frames"][-1]["seq"]))
                    if status == "complete":
                        self.assert_prepared(p.preprocess(event["frames"]), lines[at:at+101])
                        at += 101
                self.assertEqual(at, len(lines))

    def test_int8_rounds_ties_to_even_and_saturates_in_actual_cpp(self):
        values = [-500, -128.6, -127.5, -2.5, -1.5, -0.5, 0.5, 1.5, 2.5, 126.5, 127.5, 500]
        text = f"Q 0 {len(values)}\n" + "\n".join(f"{value} 1 0" for value in values) + "\n"
        result = subprocess.run([str(self.program)], input=text, text=True, capture_output=True, check=True)
        actual = list(map(int, result.stdout.splitlines()))
        self.assertEqual(actual, [max(-128, min(127, round(value))) for value in values])

    def test_actual_firmware_mailbox_owns_copies_and_invalidates_old_generations(self):
        folder = Path(__file__).resolve().parents[1] / "fixtures"
        model = TOOL.parent.parent / "2.Firmware/MugglesWand-src/src/Model"
        program = Path(self.temporary.name) / "mailbox"
        subprocess.run(["g++", "-std=c++11", "-Wall", "-Wextra", "-Werror", "-pthread",
                        "-I", str(folder / "firmware_stubs"), "-I", str(model),
                        str(model / "gesture_buffer.cpp"), str(folder / "gesture_buffer_host.cpp"),
                        "-o", str(program)], check=True, capture_output=True, text=True)
        subprocess.run([str(program)], check=True, timeout=10, capture_output=True)


if __name__ == "__main__":
    unittest.main()
