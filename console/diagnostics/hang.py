"""Bounded, process-local evidence when the Tk event loop stops responding."""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
import re
import sys
from threading import Event, Thread, get_ident
from time import monotonic
from uuid import uuid4

from console.build_info import get_build_info

HEARTBEAT_SECONDS = 0.2
CHECK_SECONDS = 0.25
STALL_SECONDS = 3.0
MAX_EVENTS = 192
MAX_ACTIVE = 32
MAX_THREADS = 24
MAX_FRAMES = 24
RELATED_SECONDS = 30

_MARKS = frozenset("""
trial.click trial.reentered trial.finished trial.result
confirm.created confirm.visible confirm.focus_in confirm.focus_out confirm.first_dispatch
confirm.first_input confirm.grabbed confirm.duplicate confirm.accept confirm.cancel confirm.closed
confirm.focus_restored f8.key f8.receipt f8.failed f8.screenshot_available f8.screenshot_unavailable
device.queued device.receipt device.readback_matched device.readback_unconfirmed
""".split())
_STAGES = frozenset("""
trial.prepare confirm.open confirm.create confirm.show confirm.grab confirm.restore
f8.prepare f8.screenshot f8.capture f8.encode f8.lock f8.write
device.preflight device.request device.readback device.apply
""".split())
_PUBLIC_MODULE = re.compile(r"console(?:\.[a-z_][a-z_0-9]*)+")
_PUBLIC_SYMBOL = re.compile(r"[a-zA-Z_<>][a-zA-Z0-9_.<>]{0,95}")
_PUBLIC_LIBRARIES = frozenset({
    "ctypes", "http.client", "json", "msvcrt", "pathlib", "queue", "socket",
    "ssl", "threading", "tkinter", "tkinter.ttk", "PIL.Image", "PIL.PngImagePlugin",
})


def _stack(frame):
    frames = []
    while frame is not None and len(frames) < MAX_FRAMES:
        code = frame.f_code
        module = frame.f_globals.get("__name__")
        # Repository-relative module and function names only. Never format the
        # frame, inspect locals, read source lines, or serialize a filename.
        trusted = isinstance(module, str) and (
            module in _PUBLIC_LIBRARIES
            or (len(module) <= 96 and _PUBLIC_MODULE.fullmatch(module)
                and Path(code.co_filename).stem == module.rsplit(".", 1)[-1])
        )
        if trusted and _PUBLIC_SYMBOL.fullmatch(code.co_qualname):
            frames.append(dict(module=module, function=code.co_qualname, line=frame.f_lineno))
        else:
            frames.append(dict(module="external"))
        frame = frame.f_back
    return frames


def _threads(ui_ident):
    frames = sys._current_frames()
    keys = ([ui_ident] if ui_ident in frames else []) + [key for key in frames if key != ui_ident]
    return ([dict(thread=index, role="tk" if key == ui_ident else "worker", frames=_stack(frames[key]))
             for index, key in enumerate(keys[:MAX_THREADS], 1)], len(keys) > MAX_THREADS)


class Trace:
    """Share a single opaque operation across Tk and the threads it starts."""

    def __init__(self, monitor, operation_id):
        self.monitor = monitor
        self.operation_id = operation_id

    def mark(self, node):
        if node in _MARKS:
            self.monitor._record(self.operation_id, node, "point")

    @contextmanager
    def span(self, node, *, request_id=None):
        if node not in _STAGES:
            yield
            return
        request = request_id if type(request_id) is int and 0 <= request_id <= 0xffffffff else None
        started = self.monitor._record(self.operation_id, node, "start", request=request)
        try:
            yield
        except BaseException as error:
            status = "timeout" if isinstance(error, TimeoutError) or isinstance(
                error.__cause__, TimeoutError
            ) else "error"
            self.monitor._end(started, status)
            raise
        else:
            self.monitor._end(started, "returned")


class HangMonitor:
    def __init__(self, store, *, threshold=STALL_SECONDS, interval=CHECK_SECONDS):
        self.store = store
        self.threshold = threshold
        self.interval = interval
        self.ui_ident = get_ident()
        now = monotonic()
        self.started = now
        self.wall = datetime.now(timezone.utc)
        self.heartbeat = (now, "未知", "unknown")
        self.events = deque(maxlen=MAX_EVENTS)
        self.active = {}
        self.sequence = count(1)
        self.current_trial = None
        self.dialog_trace = None
        self.last_f8 = None
        self.stop = Event()
        self.notice = None
        try:
            info = get_build_info()
            self.build = info.as_dict()
        except (OSError, TypeError, ValueError, KeyError):
            self.build = None

    def start(self):
        try:
            Thread(target=self._watch, name="console-hang-watchdog", daemon=True).start()
        except RuntimeError:
            self._set_notice("unavailable")

    def close(self):
        # Do not wait for local I/O, including an unavailable drive.
        self.stop.set()

    def pulse(self, page, simulated):
        if page not in ("魔杖总览", "手势与效果", "运行日志", "灯光与光绘", "手势训练", "模型与固件", "魔杖设置"):
            page = "未知"
        self.heartbeat = (monotonic(), page, "simulation" if simulated else "real")

    def _set_notice(self, kind):
        self.notice = (kind, next(self.sequence))

    def _time(self, now):
        return (self.wall + timedelta(seconds=now - self.started)).isoformat(timespec="milliseconds")

    def _record(self, operation, node, phase, *, request=None, started=None, details=None):
        now = monotonic()
        sequence = next(self.sequence)
        _, page, mode = self.heartbeat
        row = dict(seq=sequence, at=self._time(now), elapsed_ms=round((now - self.started) * 1000),
                   operation=operation, node=node, phase=phase,
                   page=page, device_mode=mode,
                   thread="tk" if get_ident() == self.ui_ident else "worker")
        if request is not None:
            row["request_id"] = request
            row["send_attempt"] = 1
        if details is not None:
            row.update(details)
        if phase == "start" and len(self.active) < MAX_ACTIVE:
            self.active[sequence] = row
        if started is not None:
            row["start_seq"] = started["seq"]
            row["duration_ms"] = row["elapsed_ms"] - started["elapsed_ms"]
        self.events.append(row)
        if started is not None:
            self.active.pop(started["seq"], None)
        return row

    def _end(self, started, status):
        self._record(started["operation"], started["node"], status, started=started)

    def begin_trial(self, operation, number, *, origin="other", draft_changed=False):
        if self.dialog_trace is not None:
            self.dialog_trace.mark("trial.reentered")
        trace = Trace(self, uuid4().hex)
        now = monotonic()
        self.current_trial = (trace, now)
        details = dict(
            target={"trigger": "saved_binding", "preview": "current_edit", "stop": "stop"}.get(operation, "unknown"),
            gesture=number if type(number) is int and 0 <= number <= 12 else None,
            origin=origin if origin in ("row", "bottom", "overview") else "other",
            draft_changed=bool(draft_changed),
        )
        if self.last_f8 and now - self.last_f8[1] <= RELATED_SECONDS:
            details["preceding_f8"] = self.last_f8[0].operation_id
        self._record(trace.operation_id, "trial.click", "point", details=details)
        return trace

    def recent_trial(self):
        if self.dialog_trace is not None:
            return self.dialog_trace
        current = self.current_trial
        return current[0] if current and monotonic() - current[1] <= RELATED_SECONDS else None

    def f8(self):
        trace = self.recent_trial() or Trace(self, uuid4().hex)
        self.last_f8 = (trace, monotonic())
        trace.mark("f8.key")
        return trace

    def mark(self, node):
        trace = self.recent_trial()
        if trace is not None:
            trace.mark(node)

    def span(self, node, *, related=False):
        trace = (self.recent_trial() if related else None) or Trace(self, uuid4().hex)
        return trace.span(node)

    def snapshot(self, now, pulse):
        last, page, mode = pulse
        # CPython deque.copy/dict.copy use short, in-memory operations. A
        # writer can advance between these two snapshots, so reconcile by the
        # sequence numbers observed in this bounded history.
        active = self.active.copy()
        rows = sorted(self.events.copy(), key=lambda row: row["seq"])
        for row in rows:
            active.pop(row.get("start_seq"), None)
        try:
            stacks, stacks_truncated = _threads(self.ui_ident)
        except (RuntimeError, ValueError):
            stacks, stacks_truncated = [], False
        return dict(schema=1, created=self._time(now), build=self.build,
                    platform=("windows" if sys.platform == "win32" else
                              "linux" if sys.platform.startswith("linux") else "other"),
                    page=page, device_mode=mode,
                    last_heartbeat=self._time(last), heartbeat_age_ms=round((now - last) * 1000),
                    threshold_ms=round(self.threshold * 1000), events=rows,
                    last_completed=next((row for row in reversed(rows) if "start_seq" in row), None),
                    pending=sorted(active.values(), key=lambda row: row["seq"]),
                    threads=stacks, threads_truncated=stacks_truncated,
                    coverage={"event_limit": MAX_EVENTS, "active_limit": MAX_ACTIVE,
                              "thread_limit": MAX_THREADS, "frame_limit": MAX_FRAMES,
                              "stacks_available": bool(stacks)})

    def _watch(self):
        try:
            if self.store.has_reports():
                self._set_notice("previous")
        except (OSError, ValueError):
            self._set_notice("unavailable")
        previous = monotonic()
        observed = self.heartbeat
        since = previous
        reported = False
        attempts = 0
        report = None
        while not self.stop.wait(self.interval):
            now = monotonic()
            pulse = self.heartbeat
            if pulse is not observed:
                observed, since, reported, attempts, report = pulse, pulse[0], False, 0, None
            if now - previous > max(1, self.interval * 4):
                # Give Tk time to respond after system suspend or a period
                # where even the watchdog could not execute.
                since = now
            previous = now
            if reported or attempts >= 3 or now - since < self.threshold:
                continue
            if report is None:
                report = self.snapshot(now, pulse)
            if self.stop.is_set():
                continue
            attempts += 1
            try:
                self.store.save_report(report)
            except (OSError, ValueError):
                self._set_notice("unavailable")
            else:
                self._set_notice("saved")
                reported = True
