"""Round selection and subprocess lifecycle checks without TensorFlow or devices."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

from console.training import workflow


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.events = []
        self.emit = lambda event, **payload: self.events.append((event, payload))

    def test_logged_child_failure_preserves_stdout_stderr_and_exit_status(self):
        log = self.root / "failure.log"
        command = [sys.executable, "-u", "-c",
                   "import sys;print('stdout evidence');print('stderr evidence',file=sys.stderr);sys.exit(7)"]
        with self.assertRaisesRegex(RuntimeError, "7"):
            workflow.run_logged(command, log, threading.Event(), self.emit)
        self.assertEqual(log.read_text(), "stdout evidence\nstderr evidence\n")

    def test_quiet_child_cancellation_terminates_process_and_keeps_log(self):
        log = self.root / "cancel.log"
        cancel = threading.Event()
        pid_file = self.root / "child.pid"
        script = self.root / "child.py"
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
