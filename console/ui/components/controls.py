"""Shared button, line and card construction."""
from collections.abc import Callable
from tkinter import Misc, ttk


def btn(parent: Misc, title: str, action: Callable[[], object],
        style: str = "TButton", side: str = "left") -> ttk.Button:
    b = ttk.Button(parent, text=title, command=action, style=style)
    b.pack(side=side, padx=3)
    return b


def line(parent: Misc, style: str = "TFrame", pad: int = 5) -> ttk.Frame:
    row = ttk.Frame(parent, style=style)
    row.pack(fill="x", padx=8, pady=pad)
    return row


def block(parent: Misc, heading: str) -> ttk.Frame:
    frame = ttk.Frame(parent, style="Card.TFrame", padding=12)
    frame.pack(fill="x", padx=10, pady=5)
    ttk.Label(frame, text=heading, style="Section.TLabel").pack(anchor="w")
    return frame


def enable(widget: ttk.Widget, allowed: object, reason: str = "当前操作暂不可用") -> None:
    state = "normal" if allowed else "disabled"
    if str(widget.cget("state")) != state:
        widget.configure(state=state)
    widget.disabled_reason = "" if allowed else reason
