"""Read-only reports, selection prompts and the local guide."""
import tkinter as tk
import webbrowser
from collections.abc import Callable, Sequence
from pathlib import Path
from tkinter import filedialog, ttk
from typing import TypeVar

from console.ui.components.controls import btn, line

T = TypeVar("T")


def choose_directory(root: tk.Misc, directory: tk.StringVar, title: str) -> None:
    chosen = filedialog.askdirectory(parent=root, title=title, initialdir=directory.get())
    if chosen:
        directory.set(chosen)


def open_manual(path: Path) -> bool:
    return path.is_file() and webbrowser.open(path.resolve().as_uri())


def report(root: tk.Misc, title: str, text: str, confirm: bool = False) -> bool:
    window = tk.Toplevel(root)
    window.title(title)
    window.geometry("640x430")
    window.transient(root)
    result = []
    ttk.Label(window, text=title, style="Title.TLabel").pack(anchor="w", pady=10, padx=16)
    content = tk.Text(window, wrap="word", padx=12, pady=10, relief="flat", font=("Noto Sans CJK SC", 10))
    content.insert("1.0", text)
    content.configure(state="disabled")
    content.pack(fill="both", expand=True, padx=12)
    bar = line(window, pad=10)
    if confirm:
        btn(bar, "确认保存", lambda: (result.append(True), window.destroy()), "Primary.TButton", "right")
    btn(bar, "返回编辑" if confirm else "关闭", window.destroy, side="right")
    window.grab_set()
    root.wait_window(window)
    return bool(result)


def choose(root: tk.Misc, title: str, items: Sequence[tuple[str, T]], apply: Callable[[T], None]) -> None:
    window = tk.Toplevel(root)
    window.title(title)
    window.transient(root)
    ttk.Label(window, text=title, style="Title.TLabel").pack(anchor="w", padx=14, pady=10)
    listing = tk.Listbox(
        window, width=48, height=min(13, len(items)), font=("Noto Sans CJK SC", 10), exportselection=False
    )
    listing.pack(padx=14, pady=5)
    for label, _ in items:
        listing.insert("end", label)

    def submit(_=None):
        if listing.curselection():
            value = items[listing.curselection()[0]][1]
            window.destroy()
            apply(value)

    listing.bind("<Double-1>", submit)
    btn(window, "选择", submit, "Primary.TButton", "right")
    btn(window, "取消", window.destroy, side="right")
    window.grab_set()
