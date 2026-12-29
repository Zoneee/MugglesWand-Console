"""Manual/automatic capture state and localhost V2 wire tests; no real device."""
import json
from pathlib import Path
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from console.capture import capture
from console.capture import capture_v2 as v2
from console.storage import legacy_dataset as data
from console.capture.raw_preprocessing import PROFILE_HASH, PROFILE_ID


def frame(seq, strength=.04, **changes):
    return {"stream_id": "s", "seq": seq, "t_us": seq * 10000,
            "gx": strength, "gz": strength / 2, "dropped": 0, "flags": 0, **changes}


class LocalV2Wand:
    def __init__(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.listener.settimeout(4)
        self.port = self.listener.getsockname()[1]
        self.commands, self.errors = [], []
        self.outbound = queue.Queue()
        self.started = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            connection, _ = self.listener.accept()
            with connection:
                connection.settimeout(.03)
                hello = {"type": "hello", "protocol": 2, "capture_preprocess": PROFILE_ID,
                         "capture_preprocess_hash": PROFILE_HASH, "model_preprocess": "legacy100-v1"}
                encoded = (json.dumps(hello) + "\n").encode()
                connection.sendall(encoded[:11])
                connection.sendall(encoded[11:])
                pending = b""
                while True:
                    try:
                        outbound = self.outbound.get_nowait()
                    except queue.Empty:
                        outbound = b""
                    if outbound is None:
                        return
                    if outbound:
                        connection.sendall(outbound)
                    try:
                        chunk = connection.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        return
                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        command = json.loads(line)
                        self.commands.append(command)
                        if command["type"] == "start":
                            connection.sendall(b'{"type":"started","stream_id":"s"}\n')
                            self.started.set()
                        elif command["type"] == "ping":
                            connection.sendall(b'{"type":"pong"}\n')
                        elif command["type"] == "stop":
                            return
        except Exception as error:
            self.errors.append(error)
        finally:
            self.listener.close()

    def send_frames(self, values):
        self.outbound.put(b"".join((json.dumps({"type": "sample", **value}) + "\n").encode() for value in values))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.outbound.put(None)
        self.thread.join(4)
        if self.thread.is_alive():
            raise AssertionError("local V2 server failed to stop")
        if self.errors:
            raise self.errors[0]


class CaptureV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.events = []
        self.session = v2.CaptureSession("ignored", self.root, 0, 5, "manual", self.emit)
        data.ensure_dataset(self.root)
        self.session.started = True
        self.session.stream_id = "s"

    def emit(self, event, **payload):
        self.events.append((event, payload))

    def command(self, command):
        self.session.command(command)
        self.session._commands()

    def feed(self, frames):
        for value in frames:
            self.session._on_frame(value)

    def wait(self, predicate, timeout=3):
        end = time.monotonic() + timeout
        while not predicate() and time.monotonic() < end:
            time.sleep(.01)
        self.assertTrue(predicate(), "capture did not reach the expected state")

    def test_manual_weak_custom_motion_requires_preview_then_explicit_save(self):
        self.command("begin")
        self.feed([frame(i, .02) for i in range(30)])
        self.command("end")
        self.assertEqual(self.session.state, "preview")
        self.assertTrue(self.session.preview["weak_signal"])
        self.assertEqual(self.session.count, 0)
        self.assertFalse((self.root / "0.csv").exists())
        self.command("save")
        self.assertEqual(self.session.count, 1)
        self.assertEqual(self.session.state, "ready")
        self.assertEqual(len(data.load_attempts(self.root, 0)), 1)
        self.command("save")
        self.assertEqual(data.scan_dataset_v2(self.root)[0].count, 1)

    def test_retry_retains_history_but_never_counts_rejected_preview(self):
        self.command("begin")
        self.feed([frame(i) for i in range(10)])
        self.command("end")
        first = self.session.preview["id"]
        self.command("retry")
        self.assertIsNone(self.session.preview)
        self.assertEqual(self.session.state, "ready")
        self.assertEqual(data.load_attempts(self.root, 0)[0]["id"], first)
        self.assertEqual(data.scan_dataset_v2(self.root)[0].count, 0)

    def test_device_timestamp_three_second_limit_only_previews_and_excludes_overrun(self):
        self.command("begin")
        self.feed([frame(i, .6) for i in range(302)])
        self.assertEqual(self.session.state, "preview")
        self.assertEqual(self.session.preview["duration_ms"], 3000)
        self.assertEqual(len(self.session.preview["frames"]), 301)
        self.assertEqual(self.session.count, 0)
        self.assertFalse((self.root / "0.csv").exists())

    def test_first_sample_beyond_three_seconds_is_not_in_preview(self):
        self.command("begin")
        self.feed([frame(i, .6, t_us=i * 11000) for i in range(275)])
        self.assertEqual(self.session.state, "preview")
        self.assertEqual(self.session.preview["duration_ms"], 2992)
        self.assertEqual(self.session.preview["frames"][-1]["seq"], 272)
        self.assertEqual(self.session.count, 0)

    def test_sensor_quality_failure_allows_a_later_clean_manual_attempt(self):
        self.command("begin")
        self.feed([frame(i) for i in range(10)] + [frame(10, flags=4)])
        self.command("end")
        self.assertEqual(self.session.preview["status"], "rejected")
        self.command("retry")
        self.feed([frame(11), frame(12)])
        self.command("begin")
        self.feed([frame(i) for i in range(13, 35)])
        self.command("end")
        self.command("save")
        self.assertEqual(self.session.count, 1)
        self.assertEqual([record["status"] for record in data.load_attempts(self.root, 0)], ["rejected", "saved"])

    def test_quality_gap_timing_flags_and_drop_refuse_save_without_losing_trace(self):
        changes = [{"seq": 40}, {"t_us": 700000}, {"flags": 1}, {"dropped": 1}]
        for index, change in enumerate(changes):
            with self.subTest(change=change):
                path = self.root / str(index)
                self.session = v2.CaptureSession("ignored", path, 0, 5, "manual", self.emit)
                data.ensure_dataset(path)
                self.session.started, self.session.stream_id = True, "s"
                self.command("begin")
                self.feed([frame(i) for i in range(10)])
                self.feed([{**frame(10), **change}])
                self.command("end")
                self.assertEqual(self.session.preview["status"], "rejected")
                self.assertTrue(self.session.preview["invalid_reasons"])
                self.command("save")
                self.assertEqual(self.session.count, 0)
                self.assertEqual(len(data.load_attempts(path, 0)), 1)
                self.assertFalse((path / "0.csv").exists())

    def test_auto_shape_independent_motion_saves_resampled_window(self):
        self.session = v2.CaptureSession("ignored", self.root, 0, 5, "auto", self.emit)
        self.session.started, self.session.stream_id = True, "s"
        # A unidirectional motion has no original positive/negative peak pairs.
        values = [frame(i, 0) for i in range(30)]
        values += [frame(i, .6) for i in range(30, 80)]
        values += [frame(i, 0) for i in range(80, 112)]
        self.feed(values)
        self.assertEqual(self.session.count, 1)
        saved = data.load_attempts(self.root, 0)[0]
        self.assertEqual(saved["status"], "saved")
        self.assertEqual(len(saved["features"]), 100)
        self.assertLess(len(saved["frames"]), len(values))

    def test_idle_auto_quality_noise_is_debounced_without_attempt_files(self):
        self.session = v2.CaptureSession("ignored", self.root, 0, 5, "auto", self.emit)
        self.session.started, self.session.stream_id = True, "s"
        self.feed([frame(i, 0, flags=1) for i in range(200)])
        self.assertEqual(data.load_attempts(self.root, 0), [])
        feedback = [payload for event, payload in self.events if event == "feedback"]
        self.assertLessEqual(len(feedback), 2)

    def test_auto_inflight_discontinuity_is_retained_without_csv(self):
        self.session = v2.CaptureSession("ignored", self.root, 0, 5, "auto", self.emit)
        self.session.started, self.session.stream_id = True, "s"
        self.feed([frame(i, 0) for i in range(30)] + [frame(i, .6) for i in range(30, 60)])
        self.feed([frame(65, .6)])
        attempts = data.load_attempts(self.root, 0)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "rejected")
        self.assertTrue(attempts[0]["frames"])
        self.assertFalse((self.root / "0.csv").exists())

    def test_decoder_partial_multiple_corrupt_and_oversize_lines(self):
        decoder = v2.NDJSONDecoder()
        self.assertEqual(decoder.feed(b'{"type":"po'), [])
        packets = decoder.feed(b'ng"}\n{"type":"pong"}\n')
        self.assertEqual(packets, [{"type": "pong"}, {"type": "pong"}])
        for content in (b'[{"type":"pong"}]\n', b'{"type":"sample","gx":NaN}\n', b'x' * 512, b'{bad}\n'):
            with self.subTest(content=content[:25]):
                with self.assertRaises(v2.ProtocolError):
                    v2.NDJSONDecoder().feed(content)
        for changes in ({"seq": True}, {"t_us": -1}, {"gx": float("nan")}, {"stream_id": ""}):
            with self.assertRaises(v2.ProtocolError):
                v2._frame({"type": "sample", **frame(0), **changes})

    def test_wrong_capture_profile_never_starts_stream(self):
        sent = []
        with self.assertRaises(v2.ProtocolError):
            self.session._packet({"type": "hello", "protocol": 2,
                                  "capture_preprocess": "wrong", "capture_preprocess_hash": "wrong"}, sent.append)
        self.assertEqual(sent, [])

    def test_button_boundaries_exclude_received_backlog_and_finish_through_end_click(self):
        self.session._received_sample = 20
        self.command("begin")
        for index in range(25):
            self.session._on_frame(frame(index), received_index=index+1)
        self.session._received_sample = 40
        self.command("end")
        self.assertEqual(self.session.state, "recording")
        for index in range(25, 50):
            self.session._on_frame(frame(index), received_index=index+1)
        self.assertEqual(self.session.state, "preview")
        self.assertEqual([f["seq"] for f in self.session.preview["frames"]], list(range(20, 40)))
        self.assertEqual(self.session.count, 0)

    def test_slow_save_does_not_block_socket_receiving_or_live_frames(self):
        errors, saved_started, release_save = [], threading.Event(), threading.Event()
        cancel = threading.Event()
        real_save = v2.save_attempt

        def slow_save(*args, **kwargs):
            if kwargs.get("save_sample"):
                saved_started.set()
                if not release_save.wait(4):
                    raise RuntimeError("test save release timed out")
            return real_save(*args, **kwargs)

        with LocalV2Wand() as server, patch.object(v2, "save_attempt", side_effect=slow_save):
            session = v2.CaptureSession("127.0.0.1", self.root, 5, 5, "manual", self.emit, port=server.port)
            def run():
                try:
                    session.run(cancel)
                except Exception as error:
                    errors.append(error)
            worker = threading.Thread(target=run)
            worker.start()
            self.wait(lambda: session.started)
            session.command("begin")
            self.wait(lambda: session.state == "recording")
            server.send_frames([frame(i) for i in range(30)])
            self.wait(lambda: len(session.recording) == 30)
            session.command("end")
            self.wait(lambda: session.state == "preview")
            session.command("save")
            self.assertTrue(saved_started.wait(2))
            # Hold storage longer than the device's 128-frame / 100Hz queue.
            # The localhost peer streams 160 actual timed frames meanwhile.
            for start in range(30, 190, 10):
                server.send_frames([frame(i) for i in range(start, start+10)])
                time.sleep(.10)
            self.wait(lambda: session._received_sample == 190)
            self.assertEqual(session._processed_sample, 30)
            self.wait(lambda: any(event == "frames" and payload["frames"][-1]["seq"] == 189 for event, payload in self.events))
            displayed_sequences = [payload["frames"][-1]["seq"] for event, payload in self.events if event == "frames"]
            self.assertEqual(max(displayed_sequences), 189)
            release_save.set()
            self.wait(lambda: session._processed_sample == 190)
            self.assertEqual(session.count, 1)
            self.assertEqual(session.invalid_reasons, [])
            self.assertEqual(displayed_sequences, sorted(displayed_sequences))
            cancel.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertFalse(session.reader_thread.is_alive())
            self.assertEqual(errors, [])
            self.wait(lambda: any(p["type"] == "stop" for p in server.commands))
        self.assertEqual(data.scan_dataset_v2(self.root)[5].count, 1)

    def test_receiver_queue_overflow_is_explicit_and_never_counts_inflight_attempt(self):
        errors = []
        block_phase, release_phase = threading.Event(), threading.Event()
        cancel = threading.Event()

        def emit(event, **payload):
            self.emit(event, **payload)
            if event == "manual_state" and payload.get("state") == "recording":
                block_phase.set()
                release_phase.wait(3)

        with LocalV2Wand() as server, patch.object(v2, "PACKET_QUEUE_SIZE", 8):
            session = v2.CaptureSession("127.0.0.1", self.root, 6, 1, "manual", emit, port=server.port)
            def run():
                try:
                    session.run(cancel)
                except Exception as error:
                    errors.append(error)
            worker = threading.Thread(target=run)
            worker.start()
            self.wait(lambda: session.started)
            session.command("begin")
            self.assertTrue(block_phase.wait(2))
            server.send_frames([frame(i) for i in range(30)])
            self.wait(lambda: session._received_sample >= 9)
            release_phase.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertFalse(session.reader_thread.is_alive())
            self.wait(lambda: any(p["type"] == "stop" for p in server.commands))
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], v2.ProtocolError)
        self.assertIn("缓冲区", str(errors[0]))
        self.assertEqual(data.scan_dataset_v2(self.root)[6].count, 0)
        self.assertFalse((self.root / "6.csv").exists())

    def test_local_protocol_ping_manual_commands_save_and_stop(self):
        errors = []
        cancel = threading.Event()
        with LocalV2Wand() as server, patch.object(v2, "PING_SECONDS", .04):
            session = v2.CaptureSession("127.0.0.1", self.root, 8, 1, "manual", self.emit, port=server.port)
            def run():
                try:
                    session.run(cancel)
                except Exception as error:
                    errors.append(error)
            worker = threading.Thread(target=run)
            worker.start()
            self.wait(lambda: session.started)
            session.command("begin")
            self.wait(lambda: session.state == "recording")
            server.send_frames([frame(i, .03) for i in range(30)])
            self.wait(lambda: len(session.recording) == 30)
            session.command("end")
            self.wait(lambda: session.state == "preview")
            self.assertFalse((self.root / "8.csv").exists())
            session.command("save")
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.wait(lambda: any(p["type"] == "stop" for p in server.commands))
            types = [packet["type"] for packet in server.commands]
            self.assertEqual(types[0], "start")
            self.assertIn("ping", types)
            self.assertEqual(types[-1], "stop")
        self.assertEqual(data.scan_dataset_v2(self.root)[8].count, 1)

    def test_disconnect_keeps_inflight_manual_trace_unusable_for_training(self):
        errors = []
        with LocalV2Wand() as server:
            session = v2.CaptureSession("127.0.0.1", self.root, 2, 1, "manual", self.emit, port=server.port)
            def run():
                try:
                    session.run(threading.Event())
                except Exception as error:
                    errors.append(error)
            worker = threading.Thread(target=run)
            worker.start()
            self.wait(lambda: session.started)
            session.command("begin")
            self.wait(lambda: session.state == "recording")
            server.send_frames([frame(i, .6) for i in range(20)])
            self.wait(lambda: len(session.recording) == 20)
            server.outbound.put(None)
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        retained = data.load_attempts(self.root, 2)
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0]["status"], "interrupted")
        self.assertEqual(len(retained[0]["frames"]), 20)
        self.assertEqual(data.scan_dataset_v2(self.root)[2].count, 0)

    def test_cancel_retains_trace_and_stops_even_when_retention_disk_write_fails(self):
        errors = []
        cancel = threading.Event()
        with LocalV2Wand() as server:
            session = v2.CaptureSession("127.0.0.1", self.root, 2, 1, "manual", self.emit, port=server.port)
            def run():
                try:
                    session.run(cancel)
                except Exception as error:
                    errors.append(error)
            worker = threading.Thread(target=run)
            worker.start()
            self.wait(lambda: session.started)
            session.command("begin")
            self.wait(lambda: session.state == "recording")
            server.send_frames([frame(i) for i in range(20)])
            self.wait(lambda: len(session.recording) == 20)
            with patch.object(v2, "save_attempt", side_effect=PermissionError("disk unavailable")):
                cancel.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.wait(lambda: any(packet["type"] == "stop" for packet in server.commands))
        self.assertEqual(errors, [])
        self.assertEqual(data.scan_dataset_v2(self.root)[2].count, 0)
        self.assertFalse((self.root / "2.csv").exists())

    def test_actual_legacy_log_is_readonly_evidence_not_fabricated_v2_samples(self):
        from tests.fixtures.legacy_fixture import interrupted_trace
        log = interrupted_trace(self)
        original = log.read_bytes()
        class Sink:
            count, gesture = 0, 0
            def append(self, _frames):
                self.count += 1
                return self.count
        sink = Sink()
        processor = capture.CaptureProcessor(sink, 5, lambda *_args, **_kwargs: None)
        for line in original.decode("utf-8", "replace").splitlines():
            processor.process_line(line)
        self.assertEqual(sink.count, 0)
        with self.assertRaises(v2.ProtocolError):
            v2.NDJSONDecoder().feed(original.splitlines(keepends=True)[0])
        self.assertEqual(log.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
