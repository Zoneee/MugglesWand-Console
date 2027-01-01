"""Keyboard input owned by the training page."""
from contextlib import contextmanager


class CaptureKeys:
    EDITORS = frozenset({
        "Entry", "TEntry", "Spinbox", "TSpinbox", "TCombobox", "Text",
        "Listbox", "Treeview", "Scale", "TScale",
    })
    BUTTONS = frozenset({
        "Button", "TButton", "Checkbutton", "TCheckbutton", "Radiobutton",
        "TRadiobutton", "Menubutton", "TMenubutton",
    })
    # Match physical virtual keys on Windows. IME PROCESS/Unicode packet
    # events must not invoke a shortcut even if Tk supplies a matching keysym.
    VIRTUAL_KEYS = {"space": 0x20, "a": 0x41, "d": 0x44, "r": 0x52,
                    "q": 0x51, "e": 0x45, "escape": 0x1B}
    X11_MODIFIERS = 0x00ED  # Shift, Control, Alt/Meta and Super
    WINDOWS_MODIFIERS = 0x300D5  # Tk reports Num Lock as Mod1, Scroll Lock as Mod3, Alt as Mod2/Alt.

    def __init__(self, page, button_for, motion_buttons):
        self.page = page
        self.button_for = button_for
        self.motion_buttons = frozenset(motion_buttons)
        self.windows = page.tk.call("tk", "windowingsystem") == "win32"
        self.modifiers = self.WINDOWS_MODIFIERS if self.windows else self.X11_MODIFIERS
        self.held = {}
        self.suspended = False
        tag = f"CaptureKeys:{page}"
        page.bind_class(tag, "<KeyPress>", self._press)
        # The release can go to another page or a dialog after a shortcut.
        page.bind_all("<KeyRelease>", self._release, add="+")
        self._attach(page, tag)

    def _attach(self, widget, tag):
        widget.bindtags((tag, *widget.bindtags()))
        for child in widget.winfo_children():
            self._attach(child, tag)

    @contextmanager
    def suspend(self):
        previous = self.suspended
        self.suspended = True
        try:
            yield
        finally:
            self.suspended = previous

    def accepts(self, widget, key):
        return (
            not self.suspended
            and self.page.winfo_ismapped()
            and widget.winfo_ismapped()
            and str(widget.tk.call("focus")) == str(widget)
            and not widget.tk.call("grab", "current", str(widget))
            and widget.winfo_class() not in self.EDITORS
            and (key != "space" or widget in self.motion_buttons or widget.winfo_class() not in self.BUTTONS)
        )

    def _press(self, event):
        key = event.keysym.lower()
        if key not in self.VIRTUAL_KEYS:
            return
        focused_action = key == "space" and event.widget in self.motion_buttons
        if self.windows and event.keycode != self.VIRTUAL_KEYS[key]:
            return "break" if focused_action else None
        # Windows repeats a press. X11 can send a release/press pair with
        # the same server timestamp. Neither starts a new physical keystroke.
        repeat = event.keycode in self.held and self.held[event.keycode] in (None, event.time)
        self.held[event.keycode] = None
        if self.accepts(event.widget, key) and not event.state & self.modifiers:
            button = event.widget if focused_action else self.button_for(key)
            if button is not None:
                if not repeat:
                    button.invoke()
                return "break"
        if focused_action:
            return "break"

    def _release(self, event):
        if event.keycode in self.held:
            self.held[event.keycode] = event.time
