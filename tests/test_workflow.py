"""Round selection and subprocess lifecycle checks without TensorFlow or devices."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workflow


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.data = Path(self.temporary.name).resolve() / "data"
        self.data.mkdir()
        for gesture in range(13):
            output = io.StringIO(newline="")
            csv.writer(output).writerows([[gesture, *([1, 2] * 100)]] * 5)
            (self.data / f"{gesture}.csv").write_text(output.getvalue(), newline="")
        self.state_path = self.data / ".gesture-trainer/state.json"
        self.events = []
        self.emit = lambda event, **payload: self.events.append((event, payload))

    def completed_result(self, name="valid-old", payload=b"model-metadata-fixture"):
        # This fixture tests selection/hash contracts only. Actual TFLite loading
        # is covered by the training integration; this is deliberately not a
        # claim that a synthetic header represents a runnable model.
        directory = self.data / ".gesture-trainer/runs" / name
        directory.mkdir(parents=True)
        model = directory / "gesture_model.tflite"
        model.write_bytes(b"\x20\0\0\0TFL3" + payload)
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        manifest = {
            "schema_version": 1, "status": "complete", "classes": 13,
            "data_dir": str(self.data), "model_file": model.name,
            "model_sha256": digest(model), "mean": [0, 0], "std": [1, 1],
            "counts": {str(i): 5 for i in range(13)},
            "dataset_sha256": {f"{i}.csv": digest(self.data / f"{i}.csv") for i in range(13)},
            "input": {"shape": [1, 100, 2], "dtype": "int8", "scale": .5, "zero_point": 0},
            "output": {"shape": [1, 13], "dtype": "int8", "scale": .01, "zero_point": -128},
            "metrics": {"int8_accuracy": .75},
        }
        path = directory / "training-result.json"
        path.write_text(json.dumps(manifest))
        return path

    def select(self, result, status="complete"):
        workflow.atomic_json(self.state_path, {
            "status": status, "result": str(result.relative_to(self.data))
        })

    def test_explicit_state_selects_only_that_run_not_newer_files(self):
        selected = self.completed_result("older-selected")
        self.completed_result("newer-unselected", b"another-model")
        self.select(selected)
        actual, _ = workflow.current_model(self.data)
        self.assertEqual(actual, selected)

    def test_failed_cancelled_or_incomplete_state_does_not_fall_back(self):
        old = self.completed_result()
        self.select(old)
        self.assertEqual(workflow.current_model(self.data)[0], old)
        for status in ("failed", "cancelled", "training", "invalid-status"):
            with self.subTest(status=status):
                self.select(old, status)
                self.assertIsNone(workflow.current_model(self.data)[0])
        self.state_path.unlink()
        self.assertIsNone(workflow.current_model(self.data)[0])

    def test_selected_model_becomes_unavailable_after_any_class_changes(self):
        result = self.completed_result()
        self.select(result)
        self.assertEqual(workflow.current_model(self.data)[0], result)
        path = self.data / "12.csv"
        before = path.read_bytes()
        path.write_bytes(before + before.splitlines(keepends=True)[0])
        self.assertIsNone(workflow.current_model(self.data)[0])
        path.write_bytes(before)
        self.assertEqual(workflow.current_model(self.data)[0], result)
        path.unlink()
        self.assertIsNone(workflow.current_model(self.data)[0])

    def test_bad_json_and_nonobject_state_disable_model_without_crashing(self):
        self.state_path.parent.mkdir(parents=True)
        for value in ("{", "null", "[]", "42", '"text"'):
            with self.subTest(value=value):
                self.state_path.write_text(value)
                result, reason = workflow.current_model(self.data)
                self.assertIsNone(result)
                self.assertTrue(reason)

    def test_selection_outside_round_runs_is_rejected(self):
        result = self.completed_result()
        self.select(result)
        workflow.atomic_json(self.state_path, {
            "status": "complete", "result": "../other/training-result.json"
        })
        self.assertIsNone(workflow.current_model(self.data)[0])

    def test_training_threshold_and_bad_file_are_checked_before_start(self):
        self.assertEqual(workflow.training_problem(self.data, 5), "")
        self.assertNotEqual(workflow.training_problem(self.data, 6), "")
        original = (self.data / "3.csv").read_text().splitlines(keepends=True)
        (self.data / "3.csv").write_text("".join(original[:2]))
        self.assertNotEqual(workflow.training_problem(self.data, 1), "")
        (self.data / "3.csv").write_text("".join(original[:3]))
        self.assertEqual(workflow.training_problem(self.data, 1), "")
        (self.data / "3.csv").write_text("".join(original) + "3,1,2\n")
        self.assertNotEqual(workflow.training_problem(self.data, 5), "")

    def test_dependency_failure_invalidates_previously_selected_model(self):
        old = self.completed_result()
        self.select(old)
        with patch.object(workflow, "training_python", side_effect=RuntimeError("dependency missing")):
            with self.assertRaisesRegex(RuntimeError, "dependency missing"):
                workflow.train_dataset(self.data, 5, threading.Event(), self.emit)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["status"], "failed")
        self.assertNotEqual(state["result"], str(old.relative_to(self.data)))
        self.assertTrue(old.exists())
        self.assertIsNone(workflow.current_model(self.data)[0])

    def test_cancel_before_training_invalidates_previously_selected_model(self):
        old = self.completed_result()
        self.select(old)
        cancel = threading.Event()
        cancel.set()
        with patch.object(workflow, "training_python", return_value=Path(sys.executable)):
            with self.assertRaises(workflow.CancelledError):
                workflow.train_dataset(self.data, 5, cancel, self.emit)
        self.assertEqual(json.loads(self.state_path.read_text())["status"], "cancelled")
        self.assertTrue(old.exists())
        self.assertIsNone(workflow.current_model(self.data)[0])

    def test_logged_child_failure_preserves_stdout_stderr_and_exit_status(self):
        log = self.data / "failure.log"
        command = [sys.executable, "-u", "-c",
                   "import sys;print('stdout evidence');print('stderr evidence',file=sys.stderr);sys.exit(7)"]
        with self.assertRaisesRegex(RuntimeError, "7"):
            workflow.run_logged(command, log, threading.Event(), self.emit)
        self.assertEqual(log.read_text(), "stdout evidence\nstderr evidence\n")

    def test_quiet_child_cancellation_terminates_process_and_keeps_log(self):
        log = self.data / "cancel.log"
        cancel = threading.Event()
        pid_file = self.data / "child.pid"
        script = self.data / "child.py"
        script.write_text(
            "import os,pathlib,sys,time\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "print('child started',flush=True)\n"
            "time.sleep(60)\n"
        )

        def emit(event, **payload):
            self.emit(event, **payload)
            if event == "log" and payload.get("message") == "child started":
                cancel.set()

        start = time.monotonic()
        with self.assertRaises(workflow.CancelledError):
            workflow.run_logged([sys.executable, "-u", str(script), str(pid_file)],
                                log, cancel, emit)
        self.assertLess(time.monotonic() - start, 5)
        pid = int(pid_file.read_text())
        self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertEqual(log.read_text(), "child started\n")


if __name__ == "__main__":
    unittest.main()
