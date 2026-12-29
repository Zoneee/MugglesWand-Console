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


def tabs(parent, names):
    book = ttk.Notebook(parent)
    book.pack(fill="both", expand=True, padx=8, pady=6)
    frames = []
    for name in names:
        frame = ttk.Frame(book)
        book.add(frame, text=name)
        frames.append(frame)
    return book, frames


def table(parent, columns, height=10):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True, padx=10, pady=6)
    view = ttk.Treeview(
        frame,
        columns=[k for k, w in columns],
        show="headings",
        selectmode="browse",
        height=height,
        style="Runtime.Treeview",
    )
    for key, w in columns:
        view.heading(key, text=key)
        view.column(key, width=w, minwidth=42, stretch=key == columns[-1][0])
    sc = ttk.Scrollbar(frame, command=view.yview)
    sc.pack(side="right", fill="y")
    view.configure(yscrollcommand=sc.set)
    view.pack(fill="both", expand=True)
    return view
