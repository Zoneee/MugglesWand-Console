"""Run the current Console and connect its Windows acceptance observer."""
import tkinter as tk

from console.ui.pages.control_center import GestureApp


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
    controls = {"training": app.nav_buttons["手势训练"], "model": app.train_tabs[1],
                "start": app.train_button, "cancel": app.task_cancel}

    def observe():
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
            if widget and widget.winfo_ismapped():
                x, y = widget.winfo_width() // 2, widget.winfo_height() // 2
                for event in ("<Enter>", "<ButtonPress-1>", "<ButtonRelease-1>"):
                    widget.event_generate(event, x=x, y=y, when="tail")
        try:
            atomic_json(report, {
                "pid": os.getpid(), "page": app.page_name.get(), "section": app.train_section.get(),
                "task": app.background, "status": app.training_note.get(), "cancelled": app.app_cancel.is_set(),
                "training_ready": app.train_button.instate(["!disabled"]),
            })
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
