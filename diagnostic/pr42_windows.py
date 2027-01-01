"""One-shot native Windows evidence for two unchanged PR #42 tests."""
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import contextmanager
from functools import wraps
from itertools import count
from pathlib import Path

CANDIDATE = "b3e30593eddb50f4e4e720a4a852e4821f8194a3"
CASES = {
    "feedback": "tests.gui.test_feedback.FeedbackGui.test_f8_freezes_the_installed_simulator_scenarios",
    "capture": "tests.gui.test_training_page.TrainingPageTests.test_twenty_keyboard_recordings_preserve_counts_and_exact_frames",
}
STDLIB = {"threading", "socket", "tkinter", "tkinter.ttk", "ctypes", "queue", "pathlib", "contextlib",
          "unittest.case", "unittest.runner", "unittest.result", "PIL.Image", "PIL.PngImagePlugin"}
COMMANDS = {"begin", "end", "save", "retake", "retry", "cancel"}
STATES = {"ready", "recording", "preview", "paused", "disconnected", "connecting", "idle"}
REASONS = (
    ("专用采集握手超时", "handshake_timeout"),
    ("采集连接仍可能在线", "motion_frame_timeout"),
    ("V2 数据流已超时", "transport_idle_timeout"),
    ("V2 采集连接已断开", "connection_closed"),
    ("连续 3 秒未收到运动帧", "recording_interrupted"),
    ("用户停止录制", "cancelled"),
)


def classify(value):
    if isinstance(value, str):
        return next((reason for prefix, reason in REASONS if value.startswith(prefix)), "unclassified")
    return "unclassified"


def safe_token(value):
    return value if isinstance(value, str) and len(value) <= 96 and value.isascii() and all(
        c.isalnum() or c in "._+- " for c in value
    ) else "unavailable"


def frames(frame):
    selected = []
    while frame is not None and len(selected) < 18:
        module = frame.f_globals.get("__name__", "")
        if isinstance(module, str) and (module in STDLIB or module.startswith(("console.", "tests."))):
            selected.append({"module": safe_token(module), "function": safe_token(frame.f_code.co_name),
                             "line": frame.f_lineno})
        elif module == "__main__":
            selected.append({"module": "diagnostic", "function": safe_token(frame.f_code.co_name),
                             "line": frame.f_lineno})
        else:
            selected.append({"module": "external"})
        frame = frame.f_back
    return selected


def write_json(path, value):
    staging = path.with_suffix(".partial")
    staging.write_text(json.dumps(value, ensure_ascii=True, separators=(",", ":")), encoding="ascii")
    staging.replace(path)


class Timeline:
    def __init__(self, out, case):
        self.case = case
        self.out = out
        self.ui = threading.get_ident()
        self.begin = self.pulse = time.monotonic()
        self.counter = count(1)
        self.operations = count(1)
        self.sessions = count(1)
        self.rows = deque(maxlen=1800)
        self.stacks = deque(maxlen=8)
        self.stop = threading.Event()
        self.environment = {"python": platform.python_version(), "windows": safe_token(platform.version()),
                            "image_os": safe_token(os.environ.get("ImageOS")),
                            "image_version": safe_token(os.environ.get("ImageVersion"))}
        self.worker = threading.Thread(target=self.watch, daemon=True, name="diagnostic-watchdog")
        self.worker.start()

    def note(self, node, **values):
        self.rows.append({"seq": next(self.counter), "ms": round((time.monotonic() - self.begin) * 1000),
                          "thread": "tk" if threading.get_ident() == self.ui else "worker", "node": node, **values})

    def snapshot(self, reason, now):
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        current = sys._current_frames()
        known = {"feedback-image", "feedback-record", "wand-capture", "wand-v2-receiver", "diagnostic-watchdog"}
        identifiers = ([self.ui] if self.ui in current else []) + sorted(
            (i for i in current if i != self.ui), key=lambda i: names.get(i) not in known
        )
        self.stacks.append({"ms": round((now - self.begin) * 1000), "reason": reason,
                            "heartbeat_age_ms": round((now - self.pulse) * 1000),
                            "last_seq": self.rows[-1]["seq"] if self.rows else None,
                            "threads": [{"role": "tk" if i == self.ui else
                                         names[i] if names.get(i) in known else "worker",
                                         "stack": frames(current[i])} for i in identifiers[:12]]})

    def watch(self):
        dumped_pulse = None
        while not self.stop.wait(0.25):
            try:
                now = time.monotonic()
                pulse = self.pulse
                request = self.out / (self.case + ".snapshot")
                if request.exists():
                    self.snapshot("external_deadline", now)
                    self.flush()
                    request.unlink()
                elif now - pulse >= 3.0 and dumped_pulse != pulse:
                    self.snapshot("tk_no_heartbeat", now)
                    dumped_pulse = pulse
                self.flush()
            except OSError:
                # Next iteration retries atomic replacement without touching records.lock.
                continue

    def flush(self):
        write_json(self.out / (self.case + "-timeline.json"),
                   {"candidate": CANDIDATE, "case": self.case, "environment": self.environment.copy(),
                    "events": list(self.rows.copy()), "stacks": list(self.stacks.copy())})

    def attach(self, root, app):
        self.environment.update(tk=safe_token(root.tk.call("info", "patchlevel")),
                                tcl=safe_token(root.tk.call("info", "tclversion")),
                                windowing=safe_token(root.tk.call("tk", "windowingsystem")),
                                scaling=round(float(root.tk.call("tk", "scaling")), 3),
                                screen=[root.winfo_screenwidth(), root.winfo_screenheight()],
                                client=[root.winfo_width(), root.winfo_height()])
        # Add a plain heartbeat. It never updates widgets or processes events itself.
        def pulse():
            self.pulse = time.monotonic()
            root.after(125, pulse)
        root.after(125, pulse)
        app.feedback_records.acceptance_probe = self
        self.note("test.ui_ready")

    def mark(self, node):
        # Product calls probe.mark for the key, skipped image, and both mailbox deliveries.
        self.note(node, op=getattr(scope, "op", None), scenario=getattr(scope, "scenario", None))


scope = threading.local()


class Trace:
    def __init__(self, timeline, op):
        self.timeline = timeline
        self.op = op

    def mark(self, node):
        self.timeline.note(node, op=self.op)

    @contextmanager
    def span(self, node):
        self.timeline.note(node, op=self.op, edge="start")
        try:
            yield
        except BaseException as error:
            self.timeline.note(node, op=self.op, edge="error", error=safe_token(type(error).__name__))
            raise
        else:
            self.timeline.note(node, op=self.op, edge="return")


def install(timeline):
    from console.capture.session import CaptureSession
    from console.simulation.scenarios import SCENARIOS
    from console.ui.pages.control_center import GestureApp
    from console.ui.pages.feedback import Feedback
    from tests.gui.test_feedback import FeedbackGui
    from tests.gui.test_training_page import TrainingPageTests

    def wrap(owner, name, wrapper):
        original = getattr(owner, name)
        setattr(owner, name, wraps(original)(lambda obj, *args, **kwargs: wrapper(original, obj, *args, **kwargs)))

    def setup(original, case):
        original(case)
        timeline.attach(case.root, case.app)

    wrap(FeedbackGui, "setUp", setup)
    wrap(TrainingPageTests, "setUp", setup)

    def simulation(original, app, name, **kwargs):
        before = app.host.get()
        scenario = name if name in SCENARIOS else "unknown"
        op = next(timeline.operations)
        timeline.note("scenario.request", op=op, scenario=scenario)
        try:
            return original(app, name, **kwargs)
        finally:
            timeline.note("scenario.return", op=op, scenario=scenario, address_changed=before != app.host.get())

    wrap(GestureApp, "_reset_simulation", simulation)

    def host_changed(original, app, *args):
        if getattr(app.device_access, "mode", None) == "simulation":
            scenario = getattr(app.device_access, "scenario", None)
            timeline.note("scenario.address_notification", scenario=scenario if scenario in SCENARIOS else None,
                          address_changed=app.host.get() != app._bound_host)
        return original(app, *args)

    wrap(GestureApp, "_host_changed", host_changed)

    def report_f8(original, feedback, window, focus, page, *, trigger):
        access = feedback.app.device_access
        scenario = getattr(access, "scenario", None)
        scope.scenario = scenario if scenario in SCENARIOS else None
        active = feedback.app.session
        timeline.note("f8.record.enter", scenario=scope.scenario,
                      session=getattr(active, "_diagnostic_session", None))
        try:
            return original(feedback, window, focus, page, trigger=trigger)
        finally:
            timeline.note("f8.record.return", op=getattr(scope, "op", None), queue_size=len(feedback._jobs))
            scope.scenario = scope.op = None

    wrap(Feedback, "record", report_f8)

    def new_trace(delegate):
        trace = Trace(timeline, next(timeline.operations))
        scope.op = trace.op
        timeline.note("f8.operation", op=trace.op, scenario=getattr(scope, "scenario", None))
        return trace

    timeline.f8 = new_trace

    def start_capture(original, feedback, job):
        scope.op = getattr(job.trace, "op", None)
        try:
            return original(feedback, job)
        finally:
            scope.op = None

    def poll_feedback(original, feedback):
        job = feedback._jobs[0] if feedback._jobs else None
        scope.op = getattr(getattr(job, "trace", None), "op", None)
        try:
            return original(feedback)
        finally:
            scope.op = None

    def mailbox(original, feedback, box, node):
        deliver = original(feedback, box, node)
        job = feedback._jobs[0] if feedback._jobs and node == "f8.store.result" else None
        op = getattr(getattr(job, "trace", None), "op", getattr(scope, "op", None))

        def recorded(value, error):
            scope.op = op
            try:
                return deliver(value, error)
            finally:
                scope.op = None

        return recorded

    wrap(Feedback, "_start_capture", start_capture)
    wrap(Feedback, "_poll_records", poll_feedback)
    wrap(Feedback, "_feedback_result", mailbox)

    def session_init(original, session, *args, **kwargs):
        original(session, *args, **kwargs)
        session._diagnostic_session = next(timeline.sessions)
        timeline.note("capture.create", session=session._diagnostic_session)

    def session_run(original, session, cancel):
        serial = session._diagnostic_session
        timeline.note("capture.run.start", session=serial)
        try:
            result = original(session, cancel)
        except BaseException as error:
            timeline.note("capture.run.error", session=serial, error=safe_token(type(error).__name__),
                          reason=classify(error.args[0] if error.args else None), cancelled=cancel.is_set())
            raise
        else:
            timeline.note("capture.run.return", session=serial,
                          reason="cancelled" if cancel.is_set() else "normal")
            return result

    def interrupted(original, session, reason):
        timeline.note("capture.interrupted", session=session._diagnostic_session, reason=classify(reason))
        return original(session, reason)

    def command(original, session, name, *args, **kwargs):
        if name in COMMANDS:
            timeline.note("capture.command", session=session._diagnostic_session,
                          op=next(timeline.operations), command=name)
        return original(session, name, *args, **kwargs)

    def set_state(original, session, state):
        if state in STATES:
            timeline.note("capture.state", session=session._diagnostic_session, state=state)
        return original(session, state)

    def ui_poll(original, app):
        before = app.session
        try:
            return original(app)
        finally:
            after = app.session
            if before is not after:
                timeline.note("capture.tk.session", before=getattr(before, "_diagnostic_session", None),
                              after=getattr(after, "_diagnostic_session", None))

    wrap(CaptureSession, "__init__", session_init)
    wrap(CaptureSession, "run", session_run)
    wrap(CaptureSession, "_interrupted", interrupted)
    wrap(CaptureSession, "command", command)
    wrap(CaptureSession, "_set_state", set_state)
    wrap(GestureApp, "_poll", ui_poll)


class Results(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.safe_failures = []

    def report(self, err):
        kind, _, tb = err
        stack = []
        while tb is not None and len(stack) < 24:
            module = tb.tb_frame.f_globals.get("__name__", "")
            if isinstance(module, str) and module.startswith(("tests.", "console.")):
                stack.append({"module": safe_token(module), "function": safe_token(tb.tb_frame.f_code.co_name),
                              "line": tb.tb_lineno})
            tb = tb.tb_next
        self.safe_failures.append({"type": safe_token(kind.__name__), "stack": stack})

    def addFailure(self, test, err):
        self.report(err)

    def addError(self, test, err):
        self.report(err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.report(err)


def child(candidate, out, case):
    if os.name != "nt" or sys.platform != "win32":
        raise SystemExit("Native Windows required")
    sys.path.insert(0, str(candidate))
    # Fail closed if any fixture attempts a connection outside its synthetic loopback.
    def isolate(event, args):
        if event in {"socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo"}:
            address = args[1] if event in {"socket.connect", "socket.bind", "socket.sendto"} else args[0]
            host = address[0] if isinstance(address, tuple) else address
            if host not in {"127.0.0.1", "::1", "localhost"}:
                raise PermissionError("Only synthetic loopback is authorized")

    sys.addaudithook(isolate)
    timeline = Timeline(out, case)
    try:
        install(timeline)
        tests = unittest.defaultTestLoader.loadTestsFromName(CASES[case])
        if tests.countTestCases() != 1 or unittest.defaultTestLoader.errors:
            raise RuntimeError("Exact original test was not loaded")
        result = Results()
        tests.run(result)
        report = {"case": case, "selected_test": CASES[case], "tests_run": result.testsRun,
                  "status": "failed" if result.safe_failures else "skipped" if result.skipped else "passed",
                  "assertions": result.safe_failures}
    except BaseException as error:
        report = {"case": case, "status": "harness_error", "error": safe_token(type(error).__name__)}
    timeline.note("test.result", status=report["status"])
    timeline.stop.set()
    timeline.worker.join(2)
    if not timeline.worker.is_alive():
        timeline.flush()
    write_json(out / (case + "-result.json"), report)


def supervise(candidate, out):
    if os.name != "nt" or sys.platform != "win32":
        raise SystemExit("Native Windows required")
    head = subprocess.check_output(["git", "-C", str(candidate), "rev-parse", "HEAD"], text=True).strip()
    if head != CANDIDATE:
        raise SystemExit("Unexpected test candidate")
    out.mkdir(parents=True)
    results = []
    for case, selected in CASES.items():
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="pr42-isolated-") as profile:
            env = dict(os.environ, USERPROFILE=profile, LOCALAPPDATA=profile, APPDATA=profile, TEMP=profile, TMP=profile,
                       PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
            with subprocess.Popen([sys.executable, "-P", str(Path(__file__).resolve()), "child", str(candidate), str(out), case],
                                  env=env, cwd=candidate, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as runner:
                result_path = out / (case + "-result.json")
                try:
                    runner.wait(timeout=115)
                except subprocess.TimeoutExpired:
                    request = out / (case + ".snapshot")
                    request.touch()
                    until = time.monotonic() + 3
                    while request.exists() and time.monotonic() < until:
                        time.sleep(0.1)
                    ack = not request.exists() and (out / (case + "-timeline.json")).is_file()
                    runner.kill()
                    runner.wait(timeout=8)
                    request.unlink(missing_ok=True)
                    write_json(result_path, {"case": case, "selected_test": selected, "status": "external_timeout",
                                             "watchdog_ack": ack})
                if not result_path.exists():
                    write_json(result_path, {"case": case, "selected_test": selected, "status": "no_result"})
                result = json.loads(result_path.read_text(encoding="ascii"))
                result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
                results.append(result)
    dirty = bool(subprocess.check_output(["git", "-C", str(candidate), "status", "--porcelain", "--untracked-files=no"]))
    write_json(out / "summary.json", {"candidate": head, "runner": "windows-2025", "run_id": os.getenv("GITHUB_RUN_ID"),
                                     "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"), "tracked_changes": dirty,
                                     "results": results})
    print("Diagnostic statuses: " + ", ".join(f"{r['case']}={r['status']}" for r in results))
    return int(dirty or any(r["status"] != "passed" for r in results))


if __name__ == "__main__":
    action, candidate, out, *args = sys.argv[1:]
    if action == "child":
        child(Path(candidate), Path(out), args[0])
    else:
        raise SystemExit(supervise(Path(candidate).resolve(), Path(out).resolve()))
