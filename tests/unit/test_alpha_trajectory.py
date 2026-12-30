"""Specialized offline regression for the trajectory and matcher experiment."""
import math
import unittest

from console.inference.alpha_trajectory import (
    POINT_COUNT,
    REFERENCE_SCORE,
    Template,
    TemplateMatcher,
    path_headings,
    project_window,
    resample_path,
    similarity,
)
from tests.fixtures.alpha_trajectory import WINDOW, motion, ray, swing_rate


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.matcher = TemplateMatcher([Template(0, "swing", ray(0))])

    def test_fixed_plane_axes_and_device_timestamp_jitter(self):
        frames = motion(swing_rate(), steps_us=(7000, 13000), start_seq=0xFFFFFFF0,
                        start_us=2**60)
        path = project_window(frames, **WINDOW)
        self.assertEqual(path, project_window(frames, **WINDOW))
        self.assertEqual(path[0], (0, 0))
        for frame, (u, v) in zip(frames, path):
            elapsed = (frame["t_us"] - frames[0]["t_us"]) / 1e6
            self.assertAlmostEqual(u, math.sin(0.6 * elapsed))
            self.assertAlmostEqual(v, 0)
        downward = project_window(motion(lambda _: (0, 0.6, 0)), **WINDOW)
        self.assertAlmostEqual(downward[-1][0], 0)
        self.assertAlmostEqual(downward[-1][1], -math.sin(0.6))

    def test_axial_rotation_and_small_jitter_reject(self):
        for name, rate in (
            ("stationary", lambda _: (0, 0, 0)),
            ("roll", swing_rate(swing=0, roll=2.4)),
            ("jitter", lambda t: (0, 0, 0.1 * math.sin(50 * t))),
        ):
            with self.subTest(name=name):
                result = self.matcher.match_window(motion(rate), **WINDOW)
                self.assertEqual(result.reason, "insufficient_motion")
                self.assertIsNone(result.slot)

    def test_swing_with_roll_matches_known_orientation_and_slot(self):
        frames = motion(swing_rate(roll=2.4))
        mixed = project_window(frames, **WINDOW)
        wave = project_window(motion(swing_rate()), **WINDOW)
        self.assertLess(max(math.dist(a, b) for a, b in zip(mixed, wave)), 0.00005)
        result = self.matcher.match_window(frames, **WINDOW)
        self.assertEqual(result, self.matcher.match_window(frames, **WINDOW))
        self.assertEqual(result.slot, 0)
        self.assertGreater(result.candidates[0].similarity, 99.99)

    def test_stream_failures_cannot_produce_candidates(self):
        for label, change in (
            ("gap", {"seq": 500}),
            ("stream switch", {"stream_id": "different"}),
            ("drop count", {"dropped": 1}),
            ("duplicate time", {"t_us": 160000}),
            ("reversed time", {"t_us": 150000}),
            ("wide time gap", {"t_us": 200000}),
            ("quality flag", {"flags": 2}),
            ("nonfinite gx", {"gx": math.inf}),
        ):
            with self.subTest(label=label):
                frames = motion(swing_rate())
                frames[5].update(change)
                result = self.matcher.match_window(frames, **WINDOW)
                self.assertEqual(result.reason, "invalid_stream")
                self.assertEqual(result.candidates, ())
                self.assertIsNone(result.slot)

    def test_unknown_gyro_frame_and_unavailable_gy_are_not_two_axis_fallbacks(self):
        frames = motion(swing_rate())
        self.assertEqual(self.matcher.match_window(frames, **(WINDOW | {"units": "deg/s"})).reason,
                         "unsupported_gyro_frame")
        self.assertEqual(self.matcher.match_window(frames, **(WINDOW | {"gyro_frame": "gravity-aligned-xz"})).reason,
                         "unsupported_gyro_frame")
        for value in (None, math.nan, True, 1e50):
            with self.subTest(value=value):
                frames[12]["gy"] = value
                result = self.matcher.match_window(frames, **WINDOW)
                self.assertEqual(result.reason, "missing_or_invalid_gy")
                self.assertIsNone(result.slot)
        del frames[12]["gy"]
        self.assertEqual(self.matcher.match_window(frames, **WINDOW).reason, "missing_or_invalid_gy")

    def test_incomplete_tail_and_projection_limit(self):
        frames = motion(swing_rate())
        result = self.matcher.match_window(frames[:45], **(WINDOW | {"complete": False}))
        self.assertEqual(result.reason, "incomplete_window")
        self.assertIsNone(result.slot)
        self.assertEqual(self.matcher.match_window(frames[:1], **WINDOW).reason, "incomplete_window")
        self.assertEqual(self.matcher.match_window(motion(swing_rate(swing=2)), **WINDOW).reason,
                         "outside_projection")

    def test_duration_limit_counts_complete_device_intervals_and_never_truncates(self):
        three_seconds = WINDOW | {"max_seconds": 3}
        self.assertEqual(self.matcher.match_window(motion(swing_rate(swing=0.15), 300), **three_seconds).slot, 0)
        frames = motion(swing_rate(swing=0.15), 400)
        self.assertEqual(self.matcher.match_window(frames, **three_seconds).reason, "duration_limit")
        self.assertEqual(len(project_window(frames, **WINDOW)), 401)
        self.assertEqual(self.matcher.match_window(frames, **WINDOW).slot, 0)


class MatchingTests(unittest.TestCase):
    def test_resampling_preserves_endpoints_and_equal_source_distances(self):
        points = [(0, 0), (0, 0), (0.5, 0), (1, 0), (1, 1)]
        sampled = resample_path(points)
        self.assertEqual(len(sampled), POINT_COUNT)
        self.assertEqual(sampled[0], points[0])
        self.assertEqual(sampled[-1], points[-1])
        for index, (x, y) in enumerate(sampled):
            self.assertAlmostEqual(x + y, 2 * index / 99)
        self.assertEqual(len(path_headings(points)), 99)

    def test_shortest_circular_difference_and_threshold_neighborhood(self):
        self.assertAlmostEqual(similarity(path_headings(ray(179)), path_headings(ray(-179))),
                               100 * (1 - 2 / 180))
        angles = (math.pi / 5,) * 99
        self.assertEqual(similarity((0.0,) * 99, angles), REFERENCE_SCORE)
        for degrees, reason in ((35.99, "accepted"), (36, "low_score"), (36.01, "low_score")):
            with self.subTest(degrees=degrees):
                matcher = TemplateMatcher([Template(0, "test", ray(0))])
                self.assertEqual(matcher.match_path(ray(degrees)).reason, reason)

    def test_tempo_density_and_size_invariance_preserve_stroke_order(self):
        points = [(0, 0), (1, 0), (1, 1), (2, 1)]
        # Denser samples only on the first and last straight portions.
        transformed = [(3*x - 5, 3*y + 2) for x, y in
                       [(0, 0), (0.05, 0), (0.9, 0), (1, 0), (1, 1), (1.01, 1), (2, 1)]]
        matcher = TemplateMatcher([Template(2, "forward", points),
                                   Template(3, "reverse", points[::-1])])
        self.assertAlmostEqual(matcher.match_path(transformed).candidates[0].similarity, 100)
        self.assertEqual(matcher.match_path(transformed).slot, 2)
        self.assertEqual(matcher.match_path(transformed[::-1]).slot, 3)

    def test_full_slot_bank_selects_best_template_and_reports_slot_ranking(self):
        templates = [Template(slot, name, ray(slot * 360 / 13 + shift))
                     for slot in range(13) for name, shift in (("a", 0), ("b", 3))]
        matcher = TemplateMatcher(reversed(templates))
        for slot in range(13):
            with self.subTest(slot=slot):
                result = matcher.match_path(ray(slot * 360 / 13 + 3))
                self.assertEqual(result.slot, slot)
                self.assertEqual(result.candidates[0].template, "b")
                self.assertEqual(result.candidates[0].similarity, 100)
                self.assertEqual(len({c.slot for c in result.candidates}), 13)

    def test_ambiguous_slots_even_if_runner_is_under_threshold(self):
        for rotation in (0, 8, 8.99, 9):
            with self.subTest(rotation=rotation):
                matcher = TemplateMatcher([Template(3, "a", ray(0)),
                                           Template(7, "b", ray(rotation))])
                result = matcher.match_path(ray(0))
                self.assertEqual(result.reason, "ambiguous_slots")
                self.assertIsNone(result.slot)
                self.assertEqual([c.slot for c in result.candidates], [3, 7])
        matcher = TemplateMatcher([Template(0, "a", ray(32)), Template(1, "b", ray(39))])
        result = matcher.match_path(ray(0))
        self.assertGreater(result.candidates[0].similarity, REFERENCE_SCORE)
        self.assertLess(result.candidates[1].similarity, REFERENCE_SCORE)
        self.assertEqual(result.reason, "ambiguous_slots")

    def test_same_slot_tie_does_not_reject_and_distant_slots_do_not_conflict(self):
        templates = [Template(0, "b", ray(0)), Template(0, "a", ray(0)), Template(1, "c", ray(9.01))]
        result = TemplateMatcher(templates).match_path(ray(0))
        self.assertEqual(result.slot, 0)
        self.assertEqual(result.candidates[0].template, "a")
        self.assertEqual(len(result.candidates), 2)

    def test_empty_bank_and_negative_input_paths(self):
        self.assertEqual(TemplateMatcher().match_path(ray(0)).reason, "no_templates")
        matcher = TemplateMatcher([Template(0, "only", ray(0))])
        for points, reason in (
            ((), "insufficient_motion"),
            ([(0, 0), (0, 0)], "insufficient_motion"),
            ([(0, 0), (math.nan, 0)], "invalid_path"),
            (ray(180), "low_score"),
            ([(0, 0), (0, 1), (0, 2), (0, 1), (0, -2)], "low_score"),
        ):
            with self.subTest(points=points):
                result = matcher.match_path(points)
                self.assertEqual(result.reason, reason)
                self.assertIsNone(result.slot)

    def test_bad_template_is_rejected_before_matching(self):
        for templates in ([Template(13, "invalid", ray(0))],
                          [Template(0, "same", ray(0)), Template(0, "same", ray(1))],
                          [Template(0, "blank", [(0, 0)])]):
            with self.subTest(templates=templates):
                with self.assertRaises(ValueError):
                    TemplateMatcher(templates)


if __name__ == "__main__":
    unittest.main()
