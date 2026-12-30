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
    KEYS = frozenset({"space", "a", "d", "r", "q", "e", "escape"})
    MODIFIERS = 0x00ED  # Shift, Control, Alt/Meta and Super, excluding Caps/Num Lock

    def __init__(self, page, button_for):
        self.page = page
        self.root = page.winfo_toplevel()
        self.button_for = button_for
        self.held = {}
        self.suspended = False
        tag = f"CaptureKeys:{page}"
        page.bind_class(tag, "<KeyPress>", self._press)
        page.bind_class(tag, "<KeyRelease>", self._release)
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
            and (key != "space" or widget.winfo_class() not in self.BUTTONS)
        )

    def _press(self, event):
        key = event.keysym.lower()
        if key not in self.KEYS:
            return
        # Windows repeats a press. X11 can send a release/press pair with
        # the same server timestamp. Neither starts a new physical keystroke.
        repeat = event.keycode in self.held and self.held[event.keycode] in (None, event.time)
        self.held[event.keycode] = None
        if self.accepts(event.widget, key) and not event.state & self.MODIFIERS:
            button = self.button_for(key)
            if button is not None:
                if not repeat:
                    button.invoke()
                return "break"

    def _release(self, event):
        if event.keycode in self.held:
            self.held[event.keycode] = event.time
