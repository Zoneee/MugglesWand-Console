"""Exercise the actual persistent plot coordinates, not a second integrator."""
from pathlib import Path
import sys
import tkinter as tk
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trace_v3 import StableTraceView


def frames(begin, end, amplitude=.01):
    return [dict(stream_id="s", seq=i, t_us=i*10000, gx=amplitude, gz=-amplitude, flags=0, dropped=0)
            for i in range(begin, end)]


class StableTraceTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.trace = StableTraceView(self.root)

    def test_sliding_window_does_not_reanchor_or_integrate_twice(self):
        raw = frames(0, 40)
        self.trace.set_data(raw[:20], filtered_frames=raw[:20], live=True)
        before = self.trace._points[("s", 19, 190000)]
        self.trace.set_data(raw[10:30], filtered_frames=raw[10:30], live=True)
        self.assertEqual(before, self.trace._points[("s", 19, 190000)])
        self.assertAlmostEqual(self.trace._points[("s", 29, 290000)][1][3], .0029)
        self.trace.draw()
        self.assertAlmostEqual(self.trace._points[("s", 29, 290000)][1][3], .0029)

    def test_scale_never_shrinks_during_live_recording_and_is_not_noise_autogain(self):
        low = frames(0, 20)
        self.trace.set_data(low, filtered_frames=low, live=True)
        self.assertEqual(self.trace.wave_limit, 1)
        self.assertEqual(self.trace.path_limit, .5)
        high = frames(20, 40, 4)
        self.trace.set_data(high, filtered_frames=high, live=True)
        self.assertEqual(self.trace.wave_limit, 4.4)
        self.trace.set_data(frames(40, 60), filtered_frames=frames(40, 60), live=True)
        self.assertEqual(self.trace.wave_limit, 4.4)
        self.trace.set_data(low, filtered_frames=low, live=False)
        self.assertEqual(self.trace.wave_limit, 1)

    def test_gap_has_separate_segments_with_no_integral_jump(self):
        raw = frames(0, 10, 1) + frames(20, 30, 1)
        self.trace.set_data(raw, filtered_frames=raw, live=True)
        segments = self.trace._live_segments()
        self.assertEqual([len(s) for s in segments], [10, 10])
        self.assertEqual(segments[1][0][3:], (0., 0.))
        self.assertIn("缺口", self.trace.note.get())

    def test_raw_overlay_does_not_change_filtered_points(self):
        raw, filtered = frames(0, 30, 2), frames(0, 30, .1)
        self.trace.set_data(raw, filtered_frames=filtered, live=True)
        before = dict(self.trace._points)
        self.trace.show_raw = True
        self.trace.draw()
        self.assertEqual(before, dict(self.trace._points))
        self.assertGreaterEqual(self.trace.wave_limit, 2.2)


if __name__ == "__main__":
    unittest.main()
