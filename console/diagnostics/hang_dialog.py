"""Tk-only hooks; the independent watchdog never enters Tk."""
from contextlib import contextmanager, nullcontext
import tkinter as tk

from console.diagnostics.hang import HEARTBEAT_SECONDS


def install(app):
    root, monitor = app.root, app.hang
    root.console_hang = monitor
    seen = None

    def update_context(*_):
        monitor.pulse(app.page_name.get(), app.simulated)

    def pulse():
        nonlocal seen
        update_context()
        notice = monitor.notice
        if notice is not None and notice != seen:
            seen = notice
            app.feedback_records.automatic_notice(notice[0])
        root.after(round(HEARTBEAT_SECONDS * 1000), pulse)

    def closed(event):
        if event.widget is root:
            monitor.close()

    root.bind("<Destroy>", closed, add="+")
    app.page_name.trace_add("write", update_context)
    app.device_mode_label.trace_add("write", update_context)
    pulse()
    monitor.start()


def confirmation_trace(root, title):
    """Limit compatibility hooks to the existing preview confirmation titles."""
    if title in ("执行杖上绑定", "执行模拟绑定", "执行完整绑定"):
        return getattr(root, "console_confirmation_trace", None)
    return None


@contextmanager
def opening(root, trace):
    previous = getattr(root, "console_confirmation_trace", None)
    root.console_confirmation_trace = trace
    try:
        with stage(trace, "confirm.open"):
            yield
    finally:
        root.console_confirmation_trace = previous


def stage(trace, name):
    return trace.span(name) if trace is not None else nullcontext()


def observe_confirmation(root, window, *, trace=None):
    monitor = getattr(root, "console_hang", None)
    trace = trace or (monitor.recent_trial() if monitor is not None else None)
    if trace is None:
        return
    monitor = trace.monitor
    if getattr(window, "_hang_observed", False):
        trace.mark("confirm.duplicate")
        return
    window._hang_observed = True
    previous = monitor.dialog_trace
    if previous is not None:
        trace.mark("confirm.duplicate")
    monitor.dialog_trace = trace
    visible = False
    focused = None
    grabbed = False
    first_input = False
    trace.mark("confirm.created")

    def mapped(event):
        nonlocal visible
        if event.widget is window and not visible:
            visible = True
            trace.mark("confirm.visible")
            root.after(0, first_dispatch)
            root.after_idle(observe_grab)

    def first_dispatch():
        if still_open():
            trace.mark("confirm.first_dispatch")

    def lost(event):
        if event.widget is window:
            set_focus(False)

    def still_open():
        try:
            return bool(window.winfo_exists())
        except tk.TclError:
            return False

    def focus(_event):
        # Checking after Tk moves focus avoids treating movement between
        # controls inside this Toplevel as deactivation of the window.
        root.after_idle(focus_changed)

    def active(event):
        if event.widget is window:
            set_focus(True)

    def focus_changed():
        if not still_open():
            return
        if not window.winfo_viewable():
            set_focus(False)
            return
        focused_path = str(root.tk.call("focus", "-displayof", window._w))
        now_focused = bool(focused_path) and (
            focused_path == window._w or focused_path.startswith(window._w + ".")
        )
        set_focus(now_focused)

    def set_focus(now_focused):
        nonlocal focused
        if now_focused != focused:
            focused = now_focused
            trace.mark("confirm.focus_in" if focused else "confirm.focus_out")

    def input_received(_):
        nonlocal first_input
        if not first_input:
            first_input = True
            trace.mark("confirm.first_input")

    def observe_grab(_event=None):
        nonlocal grabbed
        if still_open() and not grabbed and str(root.tk.call("grab", "current", window._w)) == window._w:
            grabbed = True
            trace.mark("confirm.grabbed")

    def closed(event):
        if event.widget is window:
            trace.mark("confirm.closed")
            if monitor.dialog_trace is trace:
                monitor.dialog_trace = previous

    window.bind("<Map>", mapped, add="+")
    window.bind("<FocusIn>", focus, add="+")
    window.bind("<FocusOut>", focus, add="+")
    window.bind("<Activate>", active, add="+")
    window.bind("<Deactivate>", lost, add="+")
    window.bind("<Unmap>", lost, add="+")
    window.bind("<KeyPress>", input_received, add="+")
    window.bind("<ButtonPress>", input_received, add="+")
    window.bind("<<ConsoleConfirmGrabbed>>", observe_grab, add="+")
    window.bind("<Destroy>", closed, add="+")
