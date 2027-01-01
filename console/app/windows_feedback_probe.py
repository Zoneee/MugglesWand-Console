"""Isolated Windows acceptance evidence. The watchdog never calls Tk."""
import sys
from collections import deque
from contextlib import contextmanager, nullcontext
from threading import Event, Thread, get_ident
from time import monotonic

from console.storage.io import atomic_json

_LIBRARIES = {"ctypes", "contextlib", "pathlib", "queue", "threading", "tkinter", "tkinter.ttk", "PIL.Image"}


def _stacks(ui):
    current = sys._current_frames()
    order = ([ui] if ui in current else []) + [ident for ident in current if ident != ui]
    stacks = []
    for ident in order[:12]:
        stack = []
        frame = current[ident]
        while frame is not None and len(stack) < 16:
            module = frame.f_globals.get("__name__", "")
            symbol = frame.f_code.co_name
            trusted = isinstance(module, str) and (
                module in _LIBRARIES or (module.startswith("console.") and module.isascii()
                                         and all(part.isidentifier() for part in module.split("."))))
            if trusted and len(module) <= 96 and (symbol.isidentifier() or symbol == "<lambda>"):
                stack.append({"module": module, "function": symbol, "line": frame.f_lineno})
            else:
                stack.append({"module": "external"})
            frame = frame.f_back
        stacks.append({"role": "tk" if ident == ui else "worker", "stack": stack})
    return stacks


class FeedbackAcceptanceProbe:
    def __init__(self, destination, *, stall_seconds=6):
        self.destination = destination
        self.request = destination.with_suffix(".request")
        self.ui = get_ident()
        self.pulse = self.started = monotonic()
        self.events = deque(maxlen=60)
        self.stop = Event()
        self.stall_seconds = stall_seconds
        Thread(target=self._watch, name="windows-acceptance-watchdog", daemon=True).start()

    def mark(self, node, stage="point"):
        self.events.append({"node": node, "stage": stage, "ms": round((monotonic() - self.started) * 1000),
                            "thread": "tk" if get_ident() == self.ui else "worker"})

    def f8(self, delegate):
        return _AcceptanceTrace(self, delegate)

    def _watch(self):
        reported = None
        while not self.stop.wait(0.15):
            try:
                requested = self.request.is_file()
                pulse = self.pulse
                stalled = monotonic() - pulse >= self.stall_seconds and reported != pulse
                if not (requested or stalled):
                    continue
                atomic_json(self.destination, {"reason": "requested" if requested else "tk_stalled",
                                               "heartbeat_age_ms": round((monotonic() - pulse) * 1000),
                                               "events": list(self.events.copy()), "threads": _stacks(self.ui)})
                if requested:
                    self.request.unlink(missing_ok=True)
                if stalled:
                    reported = pulse
            except OSError:
                # The acceptance controller may be reading the last snapshot.
                continue


class _AcceptanceTrace:
    def __init__(self, probe, delegate):
        self.probe = probe
        self.delegate = delegate

    def mark(self, node):
        self.probe.mark(node)
        if self.delegate is not None:
            self.delegate.mark(node)

    @contextmanager
    def span(self, node):
        self.probe.mark(node, "start")
        try:
            with self.delegate.span(node) if self.delegate is not None else nullcontext():
                yield
        finally:
            self.probe.mark(node, "end")
