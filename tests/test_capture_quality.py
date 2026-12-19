"""Regression for real startup NOT_ALIGNED -> healthy data leaving a false alert."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from capture_v3 import CaptureSession
from preprocessing_v3 import Filter


def frame(seq, flags=0, **changes):
    return {"stream_id": "quality-test", "seq": seq, "t_us": seq*10000,
            "gx": .1, "gz": .02, "flags": flags, "dropped": 0, **changes}


class QualityRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.events = []
        self.session = CaptureSession("not-connected", self.directory, 0, 5, "manual", self.emit)
        self.session.started, self.session.stream_id, self.session.state = True, "quality-test", "ready"

    def emit(self, event, **payload):
        self.events.append((event, payload))

    def feed(self, frames):
        for f in frames:
            self.session._on_frame(f)

    def feedback(self):
        return [p for e, p in self.events if e == "feedback"]

    def test_two_real_startup_states_do_not_report_error_on_healthy_frame(self):
        self.feed([frame(3, flags=4), frame(4)])
        self.assertFalse(any("设备报告采样质量异常" in p["message"] for p in self.feedback()))
        self.assertIsNone(self.session.last_quality[0])
        self.assertIn("正常", self.feedback()[-1]["message"])

    def test_previous_flags_do_not_poison_the_next_frame_but_gaps_still_fail(self):
        self.session.previous = frame(3, flags=4)
        self.assertIsNone(self.session._quality(frame(4)))
        for raw in (frame(5), frame(4, t_us=50000), frame(4, dropped=1)):
            with self.subTest(raw=raw):
                self.assertIsNotNone(self.session._quality(raw))

    def test_idle_recovery_is_once_neutral_and_not_a_saved_sample(self):
        self.feed([frame(i, flags=4 if i<4 else 0) for i in range(100)])
        recovery = [p for p in self.feedback() if p.get("recovery")]
        self.assertEqual(len(recovery), 1)
        self.assertEqual(recovery[0]["source"], "stream")
        self.assertNotEqual(recovery[0]["kind"], "success")
        self.assertFalse(any(e=="saved" for e, _ in self.events))
        self.assertEqual(self.session.count, 0)
        messages = [p["message"] for e, p in self.events if e in ("feedback", "log")]
        self.assertEqual(len(messages), len(set(messages)))

    def test_mixed_error_flags_are_not_hidden_as_only_startup_alignment(self):
        self.feed([frame(0, flags=6)])
        self.assertIn("读取", self.feedback()[-1]["message"])
        self.assertEqual(self.feedback()[-1]["kind"], "error")

    def test_finished_preview_is_not_overwritten_by_idle_quality_changes(self):
        self.session.state = "preview"
        self.feed([frame(0, flags=4), frame(1), frame(2)])
        self.assertEqual(self.feedback(), [])

    def test_recording_error_remains_rejected_after_stream_recovers(self):
        self.session._set_state("recording")
        self.feed([frame(0), frame(1, flags=2), frame(2), frame(3)])
        self.session._finish_manual()
        self.assertEqual(self.session.preview["status"], "rejected")
        self.assertTrue(self.session.preview["invalid_reasons"])
        self.session._save_preview()
        self.assertEqual(self.session.count, 0)
        self.assertFalse((self.directory/"0.csv").exists())

    def test_numeric_filter_is_unchanged_by_status_recovery(self):
        raw = [frame(i, flags=4 if i<4 else 0, gx=.1+.03*(i%3)) for i in range(60)]
        expected, reference = [], Filter()
        for item in raw:
            try:
                expected.append(reference.feed(item))
            except ValueError:
                expected.append(None)
        self.feed(raw)
        actual = list(self.session._filtered_view)
        self.assertEqual(actual[4:], expected[4:])


if __name__ == "__main__":
    unittest.main()
