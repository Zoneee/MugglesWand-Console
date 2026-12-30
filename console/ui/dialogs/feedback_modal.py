"""Console message boxes use Tk so the application can receive F8 in a modal."""
import tkinter as tk
from tkinter import ttk

_CHOICES = {
    "abortretryignore": ("abort", "retry", "ignore"),
    "ok": ("ok",),
    "okcancel": ("ok", "cancel"),
    "retrycancel": ("retry", "cancel"),
    "yesno": ("yes", "no"),
    "yesnocancel": ("yes", "no", "cancel"),
}
LABELS = dict(ok="确定", cancel="取消", yes="是", no="否", abort="中止", retry="重试", ignore="忽略")
HEADERS = dict(error="错误", warning="警告", info="提示", question="请确认")


def install(root, on_open):
    # This is local to this Console's Tcl interpreter. Existing callers and
    # tkinter.messagebox keep their option and return-value contracts.
    root.tk.call("rename", "tk_messageBox", "::console_native_messageBox")
    root.tk.createcommand("tk_messageBox", lambda *args: _show(root, on_open, args))
    root._tclCommands.append("tk_messageBox")


def _show(root, on_open, args):
    options = dict(zip(args[::2], args[1::2]))
    if (len(args) % 2 or set(options) - {"-default", "-detail", "-icon", "-message", "-parent", "-title", "-type"}
            or options.get("-type", "ok") not in _CHOICES
            or options.get("-icon", "info") not in HEADERS):
        return root.tk.call("::console_native_messageBox", *args)
    choices = _CHOICES[options.get("-type", "ok")]
    default = options.get("-default", choices[0])
    if default not in choices:
        return root.tk.call("::console_native_messageBox", *args)
    parent = root.nametowidget(options.get("-parent", ".")).winfo_toplevel()
    prior_focus, prior_grab = root.focus_get(), root.grab_current()
    prior_grab_status = prior_grab.grab_status() if prior_grab else None
    window = tk.Toplevel(parent)
    window.withdraw()
    if parent.winfo_viewable():
        window.transient(parent)
    icon = options.get("-icon", "info")
    window.title(options.get("-title") or HEADERS[icon])
    content = ttk.Frame(window, padding=16)
    content.pack(fill="both", expand=True)
    ttk.Label(content, text=HEADERS[icon], style="Section.TLabel").pack(anchor="w")
    for field in ("-message", "-detail"):
        if options.get(field):
            ttk.Label(content, text=options[field], wraplength=520, justify="left").pack(anchor="w", pady=(8, 0))
    bar = ttk.Frame(content)
    bar.pack(fill="x", pady=(12, 0))
    dismiss = {"ok": "ok", "yesno": "no"}.get(options.get("-type", "ok"), "cancel")
    if dismiss not in choices:
        dismiss = choices[-1]
    result = dismiss

    def finish(choice):
        nonlocal result
        result = choice
        window.destroy()

    buttons = {}
    for choice in choices:
        button = buttons[choice] = ttk.Button(bar, text=LABELS[choice], command=lambda c=choice: finish(c))
        button.pack(side="left", padx=(0, 6))
    window.protocol("WM_DELETE_WINDOW", lambda: finish(dismiss))
    window.bind("<Escape>", lambda _: finish(dismiss))
    def enter(_):
        focused = root.focus_get()
        (focused if focused in buttons.values() else buttons[default]).invoke()
        return "break"

    window.bind("<Return>", enter)
    window.deiconify()
    on_open(window, icon)
    if not window.winfo_viewable():
        window.wait_visibility()
    window.grab_set()
    buttons[default].focus_set()
    window.wait_window()
    if prior_grab and prior_grab.winfo_exists():
        if prior_grab_status == "global":
            prior_grab.grab_set_global()
        else:
            prior_grab.grab_set()
    if prior_focus and prior_focus.winfo_exists():
        prior_focus.focus_set()
    return result


def confirm(root, title, message, on_result, *, on_open):
    """Open a cancellable Tk confirmation and return to the main event loop."""
    try:
        previous_focus = root.focus_get()
    except (KeyError, tk.TclError):
        previous_focus = None
    window = None
    finished = armed = False
    map_timeout = None

    def finish(accepted, *, destroyed=False):
        nonlocal finished
        if finished:
            return
        finished = True
        try:
            if map_timeout is not None:
                root.after_cancel(map_timeout)
            if window is not None and not destroyed:
                window.destroy()  # Tk releases this window's grab.
            if previous_focus is not None and previous_focus.winfo_exists():
                previous_focus.focus_set()
        finally:
            on_result(accepted and armed)

    def arm():
        nonlocal armed, map_timeout
        if finished or armed:
            return
        try:
            if root.grab_current() is not None:
                finish(False)
                return
            window.grab_set()
            active = root.focus_displayof()
            if active is not None and active.winfo_toplevel() in (root, window):
                no.focus_force()
            else:
                no.focus_set()
        except (KeyError, tk.TclError):
            finish(False)
            return
        armed = True
        root.after_cancel(map_timeout)
        map_timeout = None

    def mapped(event):
        if event.widget is window and not armed and not finished:
            root.after_idle(arm)

    def key_choice(event):
        finish(event.keysym == "Return" and root.focus_get() is yes)
        return "break"

    try:
        window = tk.Toplevel(root)
        window.withdraw()
        window.transient(root)
        window.title(title)
        content = ttk.Frame(window, padding=16)
        content.pack(fill="both", expand=True)
        ttk.Label(content, text=HEADERS["question"], style="Section.TLabel").pack(anchor="w")
        ttk.Label(content, text=message, justify="left", wraplength=520).pack(anchor="w", pady=(8, 0))
        bar = ttk.Frame(content)
        bar.pack(fill="x", pady=(12, 0))
        yes = ttk.Button(bar, text=LABELS["yes"], command=lambda: finish(True))
        no = ttk.Button(bar, text=LABELS["no"], command=lambda: finish(False), default="active")
        yes.pack(side="left", padx=(0, 6))
        no.pack(side="left")
        window.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        window.bind("<Escape>", key_choice)
        window.bind("<Return>", key_choice)
        window.bind("<Destroy>", lambda event: finish(False, destroyed=True) if event.widget is window else None)
        window.bind("<Map>", mapped)
        on_open(window)
        map_timeout = root.after(2000, lambda: finish(False))
        window.deiconify()
    except (KeyError, tk.TclError):
        finish(False)
