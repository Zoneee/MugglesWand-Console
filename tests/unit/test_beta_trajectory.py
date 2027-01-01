"""Exercise independent synthetic inputs through the PC calibration and matching APIs."""
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from console.inference.alpha_trajectory import (
    GYRO_FRAME,
    MIN_EXCURSION,
    Template,
    TemplateMatcher,
    project_window,
)
from console.inference.template_library import (
    IMPORTED,
    WINDOW_FORMAT,
    TemplateLibrary,
    read_window,
    recorded_prefix,
    trajectory,
)
from tests.fixtures.alpha_trajectory import WINDOW, motion, ray


def sweep(heading, *, extent=0.6, intervals=100, steps_us=(10000,)):
    """A fixed-axis rotation; its analytic YZ path is sin(angle) times a unit ray."""
    angle = math.radians(heading)
    rate = extent / (intervals * 0.01)
    return motion(lambda _: (0.0, -rate * math.sin(angle), rate * math.cos(angle)),
                  intervals, steps_us=steps_us)


class CalibratedPCMatchingTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.clip = Path(folder) / "synthetic-three-axis.json"
        self.library = TemplateLibrary(folder)

    def open_window(self, frames, *, seconds=3, **header):
        window = dict(format=WINDOW_FORMAT, gyro_frame=GYRO_FRAME, units="rad/s",
                      bias_corrected=True, complete=True, frames=frames)
        window.update(header)
        raw = json.dumps(window).encode("utf-8")
        self.clip.write_bytes(raw)
        try:
            return read_window(self.clip, seconds)
        finally:
            self.assertEqual(self.clip.read_bytes(), raw)

    def adopt(self, slot, heading):
        window = self.open_window(sweep(heading))
        return self.library.adopt(slot, window, 3, IMPORTED)

    def test_all_thirteen_slots_with_independent_query_and_two_templates_per_slot(self):
        headings = tuple(-172 + slot * 360 / 13 for slot in range(13))
        winners = []
        for slot, heading in enumerate(headings):
            self.adopt(slot, heading - 4)
            winners.append(self.adopt(slot, heading + 2).id)

        for slot, heading in enumerate(headings):
            with self.subTest(slot=slot):
                query = self.open_window(sweep(heading + 2, extent=0.35, intervals=44,
                                               steps_us=(7000, 13000)))
                preview = recorded_prefix(query, 0.44)
                points = trajectory(preview, 3)
                for frame, point in zip(preview["frames"], points):
                    fraction = (frame["t_us"] - preview["frames"][0]["t_us"]) / 440000
                    expected = tuple(component * math.sin(0.35 * fraction)
                                     for component in ray(heading + 2)[-1])
                    self.assertLess(math.dist(point, expected), 1e-12)
                self.assertEqual(points, trajectory(preview, 3))
                result = self.library.match(preview, 3, IMPORTED)
                self.assertEqual(result, self.library.match(preview, 3, IMPORTED))
                self.assertEqual((result.slot, result.reason), (slot, "accepted"))
                self.assertEqual(result.candidates[0].template, winners[slot])
                self.assertAlmostEqual(result.candidates[0].similarity, 100.0)
                self.assertEqual({candidate.slot for candidate in result.candidates}, set(range(13)))
                self.assertEqual(len(result.candidates), 13)

    def test_actual_score_gate_at_and_around_thirty_six_degrees(self):
        self.adopt(0, -17)
        for heading, expected in ((-52.99, "accepted"), (-53, "low_score"), (-53.01, "low_score")):
            with self.subTest(heading=heading):
                result = self.library.match(self.open_window(sweep(heading)), 3, IMPORTED)
                if heading == -53:
                    self.assertAlmostEqual(result.candidates[0].similarity, 80.0)
                self.assertEqual(result.reason, expected)
                self.assertEqual(result.slot, 0 if expected == "accepted" else None)

    def test_actual_margin_gate_at_and_around_five_points(self):
        for index, (second_heading, expected) in enumerate(
            ((-158.99, "accepted"), (-159, "ambiguous_slots"), (-159.01, "ambiguous_slots"))
        ):
            with self.subTest(second_heading=second_heading):
                self.library = TemplateLibrary(self.clip.parent / str(index))
                self.adopt(2, -168)
                self.adopt(9, second_heading)
                result = self.library.match(self.open_window(sweep(-178)), 3, IMPORTED)
                self.assertEqual([candidate.slot for candidate in result.candidates], [2, 9])
                self.assertGreater(result.candidates[1].similarity, 80)
                if second_heading == -159:
                    first, second = result.candidates
                    self.assertAlmostEqual(first.similarity - second.similarity, 5.0)
                self.assertEqual(result.reason, expected)
                self.assertEqual(result.slot, 2 if expected == "accepted" else None)

    def test_four_second_window_uses_complete_replay_and_configured_limit(self):
        self.adopt(0, 0)
        frames = sweep(0, intervals=400)
        with self.assertRaisesRegex(ValueError, "超过当前手势秒数"):
            self.open_window(frames)
        window = self.open_window(frames, seconds=4)
        with self.assertRaisesRegex(ValueError, "未完整结束"):
            self.library.match(recorded_prefix(window, 3.99), 4, IMPORTED)
        complete = recorded_prefix(window, 4)
        self.assertEqual(len(trajectory(complete, 4)), 401)
        self.assertEqual(self.library.match(complete, 4, IMPORTED).slot, 0)

    def test_import_rejects_unusable_calibration_and_sparse_timing(self):
        ordinary = sweep(0)
        no_gy = [{key: value for key, value in frame.items() if key != "gy"} for frame in ordinary]
        for label, frames, header, message in (
            ("no bias correction", ordinary, {"bias_corrected": False}, "缺少偏置校正"),
            ("incorrect units", ordinary, {"units": "deg/s"}, "需要已校准"),
            ("unsupported frame", ordinary, {"gyro_frame": "gravity-aligned-xz"}, "需要已校准"),
            ("two-axis fields", no_gy, {}, "缺少有效第三轴"),
            ("50 Hz intervals", sweep(0, steps_us=(20000,)), {}, "采样时间不连续"),
        ):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, message):
                self.open_window(frames, **header)

    def test_balanced_motion_reversal_rejects_against_single_direction_templates(self):
        self.adopt(0, 0)
        reverse = self.open_window(sweep(180))
        rejected = self.library.match(reverse, 3, IMPORTED)
        self.assertEqual((rejected.slot, rejected.reason), (None, "low_score"))
        self.adopt(1, 180)
        self.assertEqual(self.library.match(reverse, 3, IMPORTED).slot, 1)
        query = self.open_window(motion(lambda t: (0.0, 0.0, 1.6 * math.cos(math.pi * t))))
        result = self.library.match(query, 3, IMPORTED)
        self.assertEqual((result.slot, result.reason), (None, "low_score"))
        self.assertLess(result.candidates[0].similarity, 52)


class ProjectionBoundaryTests(unittest.TestCase):
    def test_open_forward_hemisphere(self):
        matcher = TemplateMatcher([Template(0, "forward", ray(-177))])
        for degrees, expected in ((89.99, "accepted"), (90, "outside_projection"),
                                  (90.01, "outside_projection")):
            with self.subTest(degrees=degrees):
                result = matcher.match_window(sweep(-177, extent=math.radians(degrees)), **WINDOW)
                self.assertEqual(result.reason, expected)

    def test_minimum_motion_must_be_exceeded(self):
        matcher = TemplateMatcher([Template(0, "forward", ray(-179))])
        for displacement, expected in ((MIN_EXCURSION - 1e-5, "insufficient_motion"),
                                       (MIN_EXCURSION, "insufficient_motion"),
                                       (MIN_EXCURSION + 1e-5, "accepted")):
            with self.subTest(displacement=displacement):
                frames = sweep(-179, extent=math.asin(displacement))
                result = matcher.match_window(frames, **WINDOW)
                self.assertEqual(result.reason, expected)
                if result.slot is not None:
                    self.assertAlmostEqual(math.hypot(*project_window(frames, **WINDOW)[-1]), displacement)
