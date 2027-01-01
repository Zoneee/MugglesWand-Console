"""Local recording and trial controls for complete three-axis input."""
from pathlib import Path
import time
import tkinter as tk
from tkinter import filedialog, ttk
from uuid import uuid4

from console.capture.gestures import GESTURES
from console.inference.template_library import (IMPORTED, REJECTIONS, SYNTHETIC, TemplateLibrary,
                                                example_window, read_window, recorded_prefix, trajectory)
from console.ui.components.controls import enable, line

TEMPLATE_TAB = "电脑模板"


class TemplatePractice(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.clip = None
        self.sync_templates = ()
        self.variant = 0
        self.started = None
        self.timer = None
        self.context = None
        self.preview = None
        self.points = ()
        self.status = tk.StringVar(self)
        self.summary = tk.StringVar(self)
        self.detail = tk.StringVar(self)

        ttk.Label(
            self, text="本地回放 · 现有采集流仅提供两轴。请选合成输入，或打开完整的已校准三轴记录。",
            wraplength=760,
        ).pack(anchor="w", pady=(2, 6))
        selectors = line(self)
        ttk.Label(selectors, text="保存槽位").pack(side="left")
        self.slots = ttk.Combobox(selectors, state="readonly", width=13,
                                  values=[f"{i} · {name}" for i, name in enumerate(GESTURES)])
        self.slots.pack(side="left", padx=(5, 15))
        self.slots.current(0)
        self.slots.bind("<<ComboboxSelected>>", self.refresh)
        self.previous = ttk.Button(selectors, text="上一个 [Q]", command=lambda: self.select_slot(-1))
        self.next = ttk.Button(selectors, text="下一个 [E]", command=lambda: self.select_slot(1))
        self.previous.pack(side="left", padx=(0, 4))
        self.next.pack(side="left", padx=(0, 10))
        ttk.Label(selectors, text="输入动作").pack(side="left")
        self.input = ttk.Combobox(selectors, state="readonly", width=14,
                                  values=("合成顺向", "合成反向", "合成横向"))
        self.input.pack(side="left", padx=5)
        self.input.current(0)
        self.open = ttk.Button(selectors, text="打开三轴记录…", command=self._open)
        self.open.pack(side="left", padx=5)

        ttk.Label(self, textvariable=self.summary, style="Muted.TLabel").pack(anchor="w", pady=(5, 2))
        ttk.Label(self, textvariable=self.status, wraplength=780).pack(anchor="w", pady=(0, 3))
        actions = line(self)
        self.begin = ttk.Button(actions, text="开始录制 [Space]", command=self._start)
        self.end = ttk.Button(actions, text="结束本次 [Space]", command=self._finish)
        self.adopt = ttk.Button(actions, text="采纳模板 [A]", command=self._adopt)
        self.discard = ttk.Button(actions, text="放弃本次 [D]", command=self._discard)
        self.retry = ttk.Button(actions, text="重录 [R]", command=self._retry)
        self.cancel = ttk.Button(actions, text="取消录制 [Esc]", command=self._discard)
        self.trial = ttk.Button(actions, text="匹配本次", command=self._match)
        self.sync = ttk.Button(actions, text="预览此槽同步内容", command=self._sync_preview)
        recording_controls = (self.begin, self.end, self.adopt, self.discard, self.retry, self.cancel)
        self.motion_buttons = (*recording_controls, self.previous, self.next)
        for action in (*recording_controls, self.trial, self.sync):
            action.pack(side="left", padx=(0, 5))

        review = ttk.Frame(self)
        review.pack(fill="both", expand=True, pady=(7, 0))
        trace = ttk.Frame(review)
        trace.pack(side="left", fill="both", expand=True, padx=(0, 8))
        self.template_picker = ttk.Combobox(trace, state="disabled", width=28)
        self.template_picker.pack(anchor="w", pady=(0, 4))
        self.template_picker.bind("<<ComboboxSelected>>", self._show_saved_path)
        self.canvas = tk.Canvas(trace, background="#f8fafc", height=150, width=290, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._draw)
        self.canvas.bind("<Button-1>", lambda _event: self.focus_set())
        result = ttk.Frame(review)
        result.pack(side="right", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(result)
        scrollbar.pack(side="right", fill="y")
        self.readout = tk.Text(result, width=42, height=8, wrap="word", state="disabled",
                               yscrollcommand=scrollbar.set)
        self.readout.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=self.readout.yview)
        self.detail.trace_add("write", self._show_detail)
        self.status.set("选择槽位与输入，开始录制。仅采纳后写入本地模板。")
        self._buttons()

    def _directory(self):
        value = self.app.directory.get().strip()
        if not value:
            raise ValueError("请选择本轮手势目录。")
        return self.app.sample_directory(value).resolve()

    def refresh(self, _event=None):
        self.detail.set("")
        if self.started is None and self.preview is None:
            self.points = ()
            self._draw()
        self._clear_sync_preview()
        slot = self.slots.current()
        try:
            library = TemplateLibrary(self._directory())
            rows = library.records(slot)
            synthetic = sum(item.source == SYNTHETIC for item in rows)
            self.summary.set(f"手势 {slot} · 模板 {len(rows)} 份（合成 {synthetic}，导入 {len(rows) - synthetic}）")
        except (OSError, ValueError) as error:
            self.summary.set(str(error))

    def key_button(self, key):
        if key == "space":
            return self.end if self.started is not None else self.begin
        if key in ("q", "e") and self.started is None and self.preview is None:
            return self.previous if key == "q" else self.next
        return {"a": self.adopt, "d": self.discard, "r": self.retry, "escape": self.cancel}.get(key)

    def select_slot(self, delta):
        self.slots.current((self.slots.current() + delta) % len(GESTURES))
        self.refresh()

    def _buttons(self):
        recording = self.started is not None
        preview = self.preview is not None
        idle = not recording and not preview
        for button, allowed in (
            (self.begin, idle), (self.end, recording), (self.cancel, recording),
            (self.adopt, bool(self.points) and preview), (self.trial, bool(self.points) and preview),
            (self.discard, preview), (self.retry, preview), (self.sync, idle), (self.open, idle),
            (self.previous, idle), (self.next, idle),
        ):
            enable(button, allowed)
        for selector in (self.slots, self.input):
            selector.configure(state="readonly" if idle else "disabled")

    def _open(self):
        try:
            with self.app.capture_keys.suspend():
                name = filedialog.askopenfilename(parent=self.winfo_toplevel(), title="打开已校准的三轴记录",
                                                 filetypes=[("三轴 JSON", "*.json"), ("所有文件", "*")])
            if not name:
                return
            self.clip = read_window(name, self.app._duration())
        except (OSError, ValueError) as error:
            self.status.set(f"未载入新文件，保留原输入。{error}")
            return
        self.input.configure(values=("合成顺向", "合成反向", "合成横向", "导入三轴记录"))
        self.input.current(3)
        self.status.set(f"已打开：{Path(name).name}。开始录制以回放该记录。")
        self.focus_set()

    def _start(self):
        direction = self.input.current()
        source = IMPORTED if direction == 3 else SYNTHETIC
        try:
            directory = self._directory()
            seconds = self.app._duration()
            window = self.clip if source == IMPORTED else example_window(direction, self.variant)
            trajectory(window, seconds)
        except (OSError, ValueError) as error:
            self.status.set(str(error))
            return
        self.context = (directory, self.slots.current(), seconds, source, uuid4().hex)
        self.window = window
        self.variant = 1 - self.variant
        self.started = time.monotonic()
        self.status.set(f"正在录制回放 · {source} · 最长 {seconds:g} 秒")
        self.detail.set("")
        self.points = ()
        self._clear_sync_preview()
        self._draw()
        self._buttons()
        self.focus_set()
        self._tick()

    def _tick(self):
        self.timer = None
        elapsed = time.monotonic() - self.started
        seconds, source = self.context[2:4]
        if elapsed >= seconds:
            self._finish()
            return
        frames = self.window["frames"]
        duration = (frames[-1]["t_us"] - frames[0]["t_us"]) / 1e6
        if elapsed >= duration:
            self.status.set(f"完整动作已录到 · {source} · 可结束本次 [Space]")
            self.timer = self.after(max(1, round((seconds - elapsed) * 1000)), self._tick)
        else:
            self.timer = self.after(max(1, round((duration - elapsed) * 1000)), self._tick)

    def _stop_timer(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        self.started = None

    def _finish(self):
        if self.started is None:
            return
        seconds, source = self.context[2:4]
        elapsed = min(time.monotonic() - self.started, seconds)
        self._stop_timer()
        self.preview = recorded_prefix(self.window, elapsed)
        try:
            self.points = trajectory(self.preview, seconds)
            self.status.set(f"录制预览 · {source} · 确认后可采纳或匹配本次")
        except ValueError as error:
            self.status.set(str(error))
        self._draw()
        self._buttons()
        if self.winfo_ismapped():
            self.focus_set()

    def _discard(self):
        self._stop_timer()
        self.preview, self.context, self.points = None, None, ()
        self.status.set("已放弃本次回放，可以重新录制。")
        self.refresh()
        self._draw()
        self._buttons()
        self.focus_set()

    def _retry(self):
        self._discard()
        self._start()

    def _library(self):
        directory = self._directory()
        if self.context and directory != self.context[0]:
            raise ValueError("手势目录已变更，请回到原目录，或放弃本次后重录。")
        if self.app.background in self.app.ROUND_FILE_JOBS:
            raise ValueError("请等待手势目录的备份或恢复结束。")
        return TemplateLibrary(directory)

    def _adopt(self):
        _, slot, seconds, source, identity = self.context
        try:
            self._library().adopt(slot, self.preview, seconds, source, identity)
        except (OSError, ValueError) as error:
            self.status.set(f"模板采纳未完成，预览保留：{error}")
            return
        self.preview, self.context = None, None
        self.refresh()
        self.status.set(f"已采纳到手势 {slot} · 可以录制另一份或预览同步内容")
        self._buttons()
        self.focus_set()

    def _match(self):
        try:
            seconds, source = self.context[2:4]
            result = self._library().match(self.preview, seconds, source)
            outcome = f"候选手势 {result.slot}" if result.slot is not None else REJECTIONS.get(result.reason, result.reason)
            scores = [f"{item.slot} · {GESTURES[item.slot]}  {item.similarity:.2f} 分  ·  {item.template[:8]}"
                      for item in result.candidates]
            self.detail.set("\n".join([f"实际 Alpha 匹配 · {source}", outcome, *scores]))
        except (OSError, ValueError) as error:
            self.detail.set(str(error))
        self.focus_set()

    def _clear_sync_preview(self):
        self.sync_templates = ()
        self.template_picker.set("")
        self.template_picker.configure(values=(), state="disabled")

    def _sync_preview(self):
        try:
            slot = self.slots.current()
            rows = self._library().records(slot)
            self.sync_templates = rows
            self.template_picker.configure(
                values=[f"{item.id[:8]} · {item.source} · {item.duration:.2f} 秒" for item in rows],
                state="readonly" if rows else "disabled",
            )
            templates = [f"{item.id} · {item.source} · {len(item.window['frames'])} 帧" for item in rows]
            self.detail.set("\n".join([f"同步预览 · {slot} · {GESTURES[slot]}",
                                       "仅查看本地内容，合成记录用于演练。",
                                       *(templates or ["此槽没有已采纳模板。"])]))
            if rows:
                self.template_picker.current(0)
                self._show_saved_path()
            else:
                self.template_picker.set("")
                self.points = ()
                self._draw()
        except (OSError, ValueError) as error:
            self._clear_sync_preview()
            self.detail.set(str(error))
        self.focus_set()

    def _show_saved_path(self, _event=None):
        selection = self.template_picker.current()
        if selection >= 0:
            item = self.sync_templates[selection]
            self.points = item.matcher_template().points
            self._draw()

    def _show_detail(self, *_):
        self.readout.configure(state="normal")
        self.readout.delete("1.0", "end")
        self.readout.insert("1.0", self.detail.get())
        self.readout.configure(state="disabled")

    def _draw(self, _event=None):
        self.canvas.delete("all")
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if not self.points:
            self.canvas.create_text(width / 2, height / 2, text="相对轨迹预览", fill="#475569")
            return
        xs, ys = zip(*self.points)
        left, bottom = min(xs), min(ys)
        span_x, span_y = max(xs) - left, max(ys) - bottom
        scale = min(max(1, width - 24) / max(span_x, 1e-9), max(1, height - 24) / max(span_y, 1e-9))
        x0, y0 = (width - span_x * scale) / 2, (height + span_y * scale) / 2
        coordinates = [coordinate for x, y in self.points for coordinate in
                       (x0 + (x - left) * scale, y0 - (y - bottom) * scale)]
        self.canvas.create_line(*coordinates, fill="#2563eb", width=2)
        for (x, y), color in ((coordinates[:2], "#15803d"), (coordinates[-2:], "#b45309")):
            self.canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=color, outline="")
