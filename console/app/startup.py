"""Run the current Console and connect its Windows acceptance observer."""
import tkinter as tk

from console.ui.pages.control_center import GestureApp


def _watch_trial_finish(session):
    """Observe only events from the particular trial session used by acceptance."""
    emit = session.emit
    trial_id = None
    confirmation = None

    def record(event, **payload):
        nonlocal trial_id, confirmation
        if event == "trial_result":
            trial_id = payload["result"]["id"]
            confirmation = None
        elif event == "device_session_released" and trial_id:
            packet = payload["state"]
            # The transport emits this event only after matching the request
            # and lease. An acknowledged abort is not a normal finish.
            if packet.get("type") == "finished" and packet.get("session_id") == session.transport_session_id:
                confirmation = {
                    "trial_id": trial_id, "session_id": packet["session_id"], "request_id": packet["id"],
                }
        emit(event, **payload)

    session.emit = record
    return lambda: confirmation


def _observe_windows_acceptance(app):
    # The hosted test drives the real widgets with Tk pointer events. Message
    # injection at Win32 level would depend on the runner's physical mouse state.
    import os

    from console.storage.io import atomic_json
    from console.storage.paths import BUNDLE, app_data

    if not (BUNDLE and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("MUGGLESWAND_WINDOWS_ACCEPTANCE") == "1"):
        return
    report = app_data() / "windows-ci-window.json"
    action = report.with_name("windows-ci-click.txt")
    alpha_feedback = os.environ.get("MUGGLESWAND_ALPHA_RECEIPT")
    trial_port = os.environ.get("MUGGLESWAND_TRIAL_LOOPBACK_PORT", "")
    trial_host = (f"127.0.0.1:{trial_port}" if trial_port.isascii() and trial_port.isdecimal()
                  and len(trial_port) <= 5 and 1 <= int(trial_port) <= 65535 else None)
    controls = {"training": app.nav_buttons["手势训练"], "model": app.train_tabs[1],
                "start": app.train_button, "cancel": app.task_cancel,
                "library": app.nav_buttons["灯光与光绘"], "trial": app.train_tabs[2]}
    observed_session = None
    read_trial_finish = None

    def observe():
        nonlocal observed_session, read_trial_finish
        if action.exists():
            try:
                name = action.read_text(encoding="ascii")
                action.unlink()
            except OSError:
                name = None
            if name == "close":
                app._close()
                return
            widget = controls.get(name)
            if name == "pov-preview" and app.page_name.get() == "灯光与光绘":
                app.light_tabs.select(1)
            if trial_host and name == "check-trial-peer" and not (app.busy or app.background):
                app.host.set(trial_host)
                widget = app.global_check
            if trial_host and app.host.get() == trial_host:
                if name == "start-trial":
                    widget = app.trial_button
                if app.busy == "试练":
                    widget = {"begin-trial": app.begin_button, "end-trial": app.end_button}.get(name, widget)
            if widget and widget.winfo_ismapped():
                x, y = widget.winfo_width() // 2, widget.winfo_height() // 2
                for event in ("<Enter>", "<ButtonPress-1>", "<ButtonRelease-1>"):
                    widget.event_generate(event, x=x, y=y, when="tail")
            if alpha_feedback and name == "record-alpha-feedback":
                app.root.focus_force()
                app.root.event_generate("<KeyPress-F8>", when="tail")
            if alpha_feedback and name == "export-alpha-feedback":
                store = app.feedback_records.store
                store.export(report.with_name("windows-ci-feedback.zip"),
                             [row["id"] for row in store.records()])
        try:
            state = {
                "pid": os.getpid(), "page": app.page_name.get(), "section": app.train_section.get(),
                "task": app.background, "status": app.training_note.get(), "cancelled": app.app_cancel.is_set(),
                "training_ready": app.train_button.instate(["!disabled"]),
            }
            if trial_host:
                preview = app.pov_preview
                session = app.session
                if (app.host.get() == trial_host and app.busy == "试练"
                        and session is not None and session is not observed_session):
                    observed_session = session
                    read_trial_finish = _watch_trial_finish(session)
                state.update(
                    trial_ready=app.host.get() == trial_host and app.trial_button.instate(["!disabled"]),
                    foreground=app.busy, manual_state=app.manual_state,
                    connection=app.connection.get(), phase=app.phase.get(), feedback=app.feedback.get(),
                    recording_frames=len(session.recording) if app.busy == "试练" and session else 0,
                    trial_id=(app.last_trial or {}).get("id"),
                    trial_finish=read_trial_finish() if read_trial_finish else None,
                    preview_asset=(preview.asset or {}).get("id"),
                    preview_sha=(preview.asset or {}).get("sha256"),
                    preview_rendered=bool(preview.motion_canvas.winfo_viewable()
                                          and preview._final_photo and preview._wand_photo),
                )
            atomic_json(report, state)
        except PermissionError:
            # The external reader can briefly hold the previous file open.
            pass
        app.root.after(150, observe)

    app.root.after(0, observe)



def main() -> None:
    root = tk.Tk()
    app = GestureApp(root)
    _observe_windows_acceptance(app)
    root.mainloop()
