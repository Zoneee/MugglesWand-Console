"""Behavior tests: real temporary files and local TCP, never a physical wand."""
from __future__ import annotations

import csv
import hashlib
import io
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import capture


def sample(gesture: int = 8, number: float = 1.25) -> bytes:
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="\n").writerow([gesture, *([number, -number] * 100)])
    return output.getvalue().encode()


def sequence() -> bytes:
    states = [0] * 30 + [1] * 20 + [2] * 40 + [3] * 9 + [4]
    return "".join(f"{i / 10:.1f},{-i / 20:.2f},{state}\r\n" for i, state in enumerate(states)).encode()


class Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, event, **payload):
        self.events.append((event, payload))

    def of(self, event, kind=None):
        return [payload for name, payload in self.events
                if name == event and (kind is None or payload.get("kind") == kind)]


class LocalWand:
    """A local fake that records exact commands and optionally streams frames."""
    def __init__(self, payload=b"", fragment=False):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.listener.settimeout(3)
        self.port = self.listener.getsockname()[1]
        self.payload = payload
        self.fragment = fragment
        self.commands = b""
        self.errors = []
        self.connected = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            connection, _ = self.listener.accept()
            with connection:
                connection.settimeout(3)
                while b"\n" not in self.commands:
                    self.commands += connection.recv(1024)
                self.connected.set()
                if self.fragment:
                    for index in range(0, len(self.payload), 29):
                        connection.sendall(self.payload[index:index + 29])
                elif self.payload:
                    connection.sendall(self.payload)
                while b"stop\r\n" not in self.commands:
                    data = connection.recv(1024)
                    if not data:
                        break
                    self.commands += data
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self.listener.close()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.thread.join(timeout=4)
        if self.thread.is_alive():
            raise AssertionError("fake server failed to stop")
        if self.errors:
            raise self.errors[0]


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.path = self.directory / "8.csv"
        self.events = Recorder()
        self.samples = capture.SampleFile(self.path, 8)
        self.processor = capture.CaptureProcessor(self.samples, 5, self.events)

    def feed(self, states):
        for state in states:
            self.processor.process_line(f"1.25,-1.25,{state}")

    def test_missing_empty_valid_and_corrupt_files_are_distinguished(self):
        self.path.write_bytes(sample() * 3)
        (self.directory / "0.csv").touch()
        (self.directory / "1.csv").write_bytes(sample(1) + b"1,4,5\n")
        statuses = capture.scan_dataset(self.directory)
        self.assertEqual(len(statuses), 13)
        self.assertEqual(statuses[8], capture.GestureStatus(3))
        self.assertEqual(statuses[0], capture.GestureStatus(0))
        self.assertEqual(statuses[2], capture.GestureStatus(0))
        self.assertIn("第 2 行", statuses[1].error)
        fingerprints = capture.dataset_fingerprints(self.directory)
        self.assertEqual(set(fingerprints), {"0.csv", "1.csv", "8.csv"})
        self.assertEqual(fingerprints["8.csv"], hashlib.sha256(sample() * 3).hexdigest())

    def test_rejects_wrong_or_fractional_labels_nonfinite_and_blank_rows(self):
        for data in (sample(7), sample().replace(b"8,", b"8.0,", 1),
                     sample().replace(b"1.25", b"nan", 1), sample() + b"\n"):
            with self.subTest(data=data[:20]):
                self.path.write_bytes(data)
                self.assertIsNotNone(capture.scan_dataset(self.directory)[8].error)
                with self.assertRaises(ValueError):
                    capture.SampleFile(self.path, 8)

    def test_full_candidate_persists_values_and_duplicates_do_not_count(self):
        for line in sequence().decode().splitlines():
            self.processor.process_line(line)
        self.feed([4] * 150 + [0, 0, 1])
        rows = list(csv.reader(io.StringIO(self.path.read_text())))
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 201)
        self.assertEqual(rows[0][:5], ["8", "0.0", "0.0", "0.1", "-0.05"])
        self.assertEqual(rows[0][-2:], ["9.9", "-4.95"])
        self.assertEqual(len(self.events.of("saved")), 1)
        self.assertEqual(len(self.events.of("feedback", "success")), 1)
        self.assertEqual(self.events.of("feedback", "retry"), [])

    def test_99_frames_and_missing_end_state_never_count(self):
        self.feed([0] * 98 + [4])
        self.assertFalse(self.path.exists())
        self.assertEqual(len(self.events.of("feedback", "info")), 1)
        self.feed([0] * 150 + [1, 2] + [3] * 150)
        self.assertEqual(self.samples.count, 0)
        self.assertEqual(self.events.of("saved"), [])

    def test_bad_motion_packets_clear_history_but_text_logs_do_not(self):
        for corrupt in ("nan,0,4", "0,0,4.9", "0,0,5", "0,broken,2", "broken,0,2", "0,0"):
            with self.subTest(corrupt=corrupt):
                self.processor._discard_history()
                self.feed([0] * 99)
                self.assertFalse(self.processor.process_line(corrupt))
                self.feed([4])
                self.assertEqual(self.samples.count, 0)
        self.feed([0] * 99)
        self.assertFalse(self.processor.process_line("[TCP] Client connected, IMU ready"))
        self.feed([4])
        self.assertEqual(self.samples.count, 1)

    def test_observed_attempts_receive_one_grounded_retry(self):
        self.feed([0, 1, 2, 2, 0, 0, 1, 2, 3, 3, 0, 0])
        retries = self.events.of("feedback", "retry")
        self.assertEqual([event["message"] for event in retries],
                         [capture.RETRY_MOTION, capture.RETRY_ENDING])
        self.assertEqual(self.samples.count, 0)

    def test_initial_partial_attempt_and_waiting_are_not_failures(self):
        self.feed([2, 3, 0, 0, 1, 1, 1])
        self.assertEqual(self.events.of("feedback", "retry"), [])
        self.assertEqual(self.events.of("feedback", "success"), [])

    def test_atomic_write_failure_does_not_increment_or_damage_original(self):
        original = sample() * 3
        self.path.write_bytes(original)
        samples = capture.SampleFile(self.path, 8)
        processor = capture.CaptureProcessor(samples, 5, self.events)
        for _ in range(99):
            processor.process_line("0,0,0")
        with patch.object(capture.os, "replace", side_effect=PermissionError("denied")):
            with self.assertRaises(capture.SampleWriteError):
                processor.process_line("0,0,4")
        self.assertEqual(samples.count, 3)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.events.of("saved"), [])
        self.assertEqual(self.events.of("feedback", "success"), [])
        self.assertEqual(list(self.directory.glob(".*.tmp")), [])

    def test_external_edit_before_or_during_write_is_not_overwritten(self):
        self.path.write_bytes(sample())
        samples = capture.SampleFile(self.path, 8)
        external = sample() * 2
        self.path.write_bytes(external)
        with self.assertRaises(RuntimeError):
            samples.append([(0.0, 0.0)] * 100)
        self.assertEqual(self.path.read_bytes(), external)
        samples = capture.SampleFile(self.path, 8)
        external = sample() * 4
        with patch.object(capture.os, "fsync", side_effect=lambda _: self.path.write_bytes(external)):
            with self.assertRaises(RuntimeError):
                samples.append([(0.0, 0.0)] * 100)
        self.assertEqual(self.path.read_bytes(), external)
        self.assertEqual(samples.count, 2)

    def test_fragmented_tcp_collect_only_fills_missing_two_and_stops(self):
        self.path.write_bytes(sample() * 3)
        payload = b"[IMU] ready\r\n" + sequence() * 2
        with LocalWand(payload, fragment=True) as wand:
            count = capture.collect("127.0.0.1", self.directory, 8, 5,
                                    threading.Event(), self.events, port=wand.port)
        self.assertEqual(count, 5)
        self.assertEqual(capture.scan_dataset(self.directory)[8].count, 5)
        self.assertEqual(wand.commands, b"imu\r\nstop\r\n")
        self.assertEqual([event["count"] for event in self.events.of("saved")], [4, 5])
        logs = list((self.directory / ".gesture-trainer" / "logs").glob("capture-*.log"))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].read_bytes(), payload)

    def test_target_already_met_and_cancel_before_start_never_connect(self):
        self.path.write_bytes(sample() * 5)
        with patch.object(capture.socket, "create_connection") as connect:
            count = capture.collect("ignored", self.directory, 8, 5,
                                    threading.Event(), self.events)
            cancel = threading.Event()
            cancel.set()
            canceled_count = capture.collect("ignored", self.directory, 8, 7, cancel, self.events)
        connect.assert_not_called()
        self.assertEqual(count, 5)
        self.assertEqual(canceled_count, 5)
        self.assertFalse((self.directory / ".gesture-trainer").exists())

    def test_cancel_while_waiting_is_responsive_and_sends_stop(self):
        cancel = threading.Event()
        with LocalWand(b"0,0,0\n") as wand:
            def cancel_after_connect():
                wand.connected.wait(2)
                cancel.set()
            helper = threading.Thread(target=cancel_after_connect)
            helper.start()
            start = time.monotonic()
            result = capture.collect("127.0.0.1", self.directory, 8, 5,
                                     cancel, self.events, port=wand.port)
            helper.join(2)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(result, 0)
        self.assertIn(b"stop\r\n", wand.commands)
        self.assertEqual(self.events.of("feedback", "retry"), [])
        self.assertFalse(self.path.exists())

    def test_idle_timeout_reports_connection_problem_and_preserves_data(self):
        self.path.write_bytes(sample())
        with LocalWand() as wand, patch.object(capture, "IDLE_TIMEOUT", 0.05), \
                patch.object(capture, "POLL_TIMEOUT", 0.02):
            with self.assertRaises(TimeoutError):
                capture.collect("127.0.0.1", self.directory, 8, 5,
                                threading.Event(), self.events, port=wand.port)
        self.assertEqual(self.path.read_bytes(), sample())
        self.assertEqual(len(self.events.of("feedback", "error")), 1)
        self.assertIn(b"stop\r\n", wand.commands)

    def test_overlong_line_is_bounded_and_never_saved(self):
        with LocalWand(b"1" * 200) as wand, patch.object(capture, "MAX_LINE_BYTES", 100):
            with self.assertRaisesRegex(ValueError, "过长"):
                capture.collect("127.0.0.1", self.directory, 8, 5,
                                threading.Event(), self.events, port=wand.port)
        self.assertFalse(self.path.exists())
        self.assertIn(b"stop\r\n", wand.commands)


if __name__ == "__main__":
    unittest.main()
