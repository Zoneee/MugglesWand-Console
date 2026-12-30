"""Exercise #38 in the frozen Windows Console with a synthetic wand and profile."""
import tkinter as tk
from threading import Event

from console.bindings.effects import LIGHTS, default_params
from console.diagnostics.hang import STALL_SECONDS
from console.diagnostics.runtime_log import PATHS

WAIT_SECONDS = STALL_SECONDS + 0.8


def _cancel_widget(window):
    pending = [window]
    while pending:
        widget = pending.pop()
        if (hasattr(widget, "invoke") and "text" in widget.keys()
                and widget.cget("text") in ("否", "取消")):
            return widget
        pending.extend(widget.winfo_children())
    raise AssertionError("Missing visible Cancel action in the binding confirmation")


def switch_test_window(window, other):
    """Switch real native windows without relying on desktop foreground permission."""
    window.grab_release()
    window.withdraw()
    other.deiconify()
    other.lift()
    other.focus_force()


def exercise(app, facts):
    root = app.root
    app.nav_buttons["手势与效果"].invoke()
    yield "hang probe binding page", lambda: app.trigger_buttons[0].winfo_ismapped() and app._can_perform()
    control = app.trigger_buttons[0]
    original = app.binding_light.get()
    app.binding_light.set(LIGHTS["lumos"])
    app._show_effect_params(default_params("lumos"))
    unchanged = app.draft.row(0)
    if unchanged["light"]["type"] != "lumos" or app._saved_rows[0]["light"]["type"] != "none":
        raise AssertionError("Could not reproduce the saved versus edited lamp settings")
    before_writes = app.device_access.writes[PATHS["trigger"]]
    store = app.hang.store
    results = {}

    for case in ("no_f8_wait", "f8_before", "f8_in_dialog", "switch_focus", "blocked_before_input"):
        state = {}
        prior_reports = {row["id"] for row in store.records()}
        prior_seq = max((row["seq"] for row in app.hang.events.copy()), default=0)

        def hotkey(target):
            target.focus_force()
            target.event_generate("<KeyPress-F8>")

        def close_probe(cancel):
            try:
                state["during"] = store.has_reports()
                cancel.invoke()
                if "other" in state:
                    state["other"].destroy()
            except Exception as error:
                state["error"] = error
            state["done"] = True

        def inspect_window():
            window = None
            try:
                window = root.grab_current()
                if window is None or window is root or not window.winfo_viewable():
                    root.after(20, inspect_window)
                    return
                cancel = _cancel_widget(window)
                if not cancel.winfo_viewable():
                    root.after(20, inspect_window)
                    return
                if case == "f8_in_dialog":
                    hotkey(cancel)
                if case == "switch_focus":
                    other = state["other"] = tk.Toplevel(root)
                    other.withdraw()
                    other.title("Alpha 验收窗口")
                    other.geometry("240x110+20+20")
                    cancel.focus_force()
                    root.after(120, switch_test_window, window, other)
                if case == "blocked_before_input":
                    # The Tk callback remains on this stack while the monitor
                    # independently captures and persists the report.
                    Event().wait(WAIT_SECONDS)
                    close_probe(cancel)
                else:
                    hold = WAIT_SECONDS if case in ("no_f8_wait", "switch_focus") else 0.35
                    root.after(round(hold * 1000), close_probe, cancel)
            except Exception as error:
                if window is not None and window is not root and window.winfo_exists():
                    window.destroy()
                state.update(done=True, error=error)

        if case == "f8_before":
            hotkey(app.global_host)
        root.after(20, inspect_window)
        control.invoke()
        yield f"hang probe {case}", lambda: state.get("done", False)
        if "error" in state:
            raise state["error"]
        report_rows = [row for row in store.records() if row["id"] not in prior_reports]
        if bool(report_rows) != (case == "blocked_before_input"):
            raise AssertionError(f"Unexpected automatic diagnostics for {case}")
        rows = [row for row in app.hang.events.copy() if row["seq"] > prior_seq]
        click = next(row for row in rows if row["node"] == "trial.click")
        related = [row for row in rows if row["operation"] == click["operation"]]
        related_nodes = [row["node"] for row in related]
        if any(related_nodes.count(node) != 1 for node in (
            "confirm.visible", "confirm.grabbed", "confirm.cancel"
        )):
            raise AssertionError(f"Confirmation evidence incomplete for {case}")
        if case == "f8_before" and not any(row["node"] == "f8.key"
                                           and row["operation"] == click.get("preceding_f8") for row in rows):
            raise AssertionError("F8 before confirmation was not linked")
        if case == "f8_in_dialog" and related_nodes.count("f8.key") != 1:
            raise AssertionError("F8 inside confirmation was not linked")
        if case == "switch_focus" and "confirm.focus_out" not in related_nodes:
            raise AssertionError("Focus loss was not observed")
        if report_rows:
            report = report_rows[0]["logs"]
            nodes = {row["node"] for row in report["events"] if row["operation"] == click["operation"]}
            if (not state["during"] or "confirm.visible" not in nodes or "confirm.accept" in nodes
                    or "confirm.first_input" in nodes or "device.request" in nodes
                    or not report["threads"] or report["threads"][0]["role"] != "tk"):
                raise AssertionError("Stall report is missing pre-input confirmation evidence")
            results["heartbeat_age_ms"] = report["heartbeat_age_ms"]
            results["tk_frames"] = len(report["threads"][0]["frames"])
            results["build"] = report["build"]["build_id"]
        results[case] = "passed"
    if app.device_access.writes[PATHS["trigger"]] != before_writes or app.draft.row(0) != unchanged:
        raise AssertionError("Cancelled confirmations changed the wand or the draft")
    app.binding_light.set(original)
    facts["automatic_hang"] = results
