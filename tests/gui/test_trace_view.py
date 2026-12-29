"""Trace geometry and historical diagnostics, with no invented intact paths."""
import hashlib
import math
from pathlib import Path
import tempfile
import unittest

from console.storage.legacy_traces import legacy_attempts
from console.ui.components.trace_view import trace_segments


def frame(seq, t_us=None, gx=1., gz=2., **values):
    return {"seq": seq, "t_us": seq*10000 if t_us is None else t_us,
            "gx": gx, "gz": gz, "stream_id": "one", "dropped": 0, "flags": 0, **values}


class TraceTests(unittest.TestCase):
    def test_integrates_actual_irregular_timestamps_with_fixed_axis_orientation(self):
        segments = trace_segments([frame(0, 1000000), frame(1, 1005000, gx=3., gz=4.), frame(2, 1020000, gx=5., gz=6.)])
        self.assertEqual(len(segments), 1)
        points = segments[0]
        self.assertEqual([point[0] for point in points], [0., .005, .020])
        self.assertEqual(points[0][3:], (0., 0.))
        self.assertAlmostEqual(points[1][3], .010)
        self.assertAlmostEqual(points[1][4], -.015)
        self.assertAlmostEqual(points[2][3], .070)
        self.assertAlmostEqual(points[2][4], -.090)

    def test_every_observation_discontinuity_breaks_and_restarts_integration(self):
        cases = [frame(4), frame(2, 100000), frame(2, dropped=1), frame(2, stream_id="two")]
        for next_frame in cases:
            with self.subTest(next_frame=next_frame):
                following = {**next_frame, "seq": next_frame["seq"]+1, "t_us": next_frame["t_us"]+10000}
                segments = trace_segments([frame(0), frame(1), next_frame, following])
                self.assertEqual([len(segment) for segment in segments], [2, 2])
                self.assertEqual(segments[1][0][3:], (0., 0.))
                self.assertAlmostEqual(segments[1][-1][3], .010)
                self.assertAlmostEqual(segments[1][-1][4], -.020)

    def test_bad_quality_or_nonfinite_frame_is_not_drawn_or_bridged(self):
        for bad in (frame(2, flags=1), frame(2, gx=float("nan")), frame(2, gz=float("inf")), {"seq": 2}):
            with self.subTest(bad=bad):
                segments = trace_segments([frame(0), frame(1), bad, frame(3), frame(4)])
                self.assertEqual([len(segment) for segment in segments], [2, 2])
                self.assertTrue(all(math.isfinite(v) for segment in segments for point in segment for v in point))
                self.assertEqual(segments[1][0][3:], (0., 0.))

    def test_uint32_sequence_wrap_is_contiguous(self):
        segments = trace_segments([frame(0xffffffff, 50000), frame(0, 60000)])
        self.assertEqual(len(segments), 1)
        self.assertEqual(len(segments[0]), 2)
        self.assertAlmostEqual(segments[0][-1][3], .01)

    def test_legacy_log_marks_corrupt_numeric_lines_as_gaps_without_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = root / "capture-2-fixture.log"
            content = b"[IMU] started\n1,2,1\n2,3,2\n1.2broken,3,2\n3,4,3\n4,5,4\n"
            log.write_bytes(content)
            records = legacy_attempts(root, 2)
            self.assertEqual(len(records), 1)
            self.assertTrue(records[0]["time_estimated"])
            self.assertEqual(records[0]["mode"], "legacy")
            self.assertEqual(records[0]["status"], "legacy")
            self.assertEqual(sum(bool(f["flags"]) for f in records[0]["frames"]), 1)
            self.assertEqual([len(s) for s in trace_segments(records[0]["frames"])], [2, 2])
            self.assertEqual(log.read_bytes(), content)
            self.assertEqual(set(root.iterdir()), {log})

    def test_actual_trial_keeps_7671_frames_and_nine_corruption_breaks_readonly(self):
        from tests.fixtures.legacy_fixture import interrupted_trace
        log = interrupted_trace(self)
        directory = log.parents[2] if log.parent.parent.name == ".gesture-trainer" else log.parent
        before = hashlib.sha256(log.read_bytes()).hexdigest()
        csv_before = {p.name: p.read_bytes() for p in directory.glob("*.csv")}
        records = legacy_attempts(directory, 0)
        record = next(record for record in records if record["id"] == log.name)
        self.assertTrue(record["time_estimated"])
        self.assertEqual(record["status"], "legacy")
        self.assertEqual(sum(not f["flags"] for f in record["frames"]), 7671)
        self.assertEqual(sum(bool(f["flags"]) for f in record["frames"]), 9)
        segments = trace_segments(record["frames"])
        self.assertEqual(len(segments), 10)
        self.assertEqual(sum(map(len, segments)), 7671)
        self.assertTrue(all(segment[0][3:] == (0., 0.) for segment in segments))
        self.assertEqual(hashlib.sha256(log.read_bytes()).hexdigest(), before)
        self.assertEqual({p.name: p.read_bytes() for p in directory.glob("*.csv")}, csv_before)


if __name__ == "__main__":
    unittest.main()
