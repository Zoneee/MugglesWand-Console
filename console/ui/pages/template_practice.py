"""Computer-only template management and trial for calibrated three-axis input."""
from dataclasses import dataclass
from pathlib import Path
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from uuid import uuid4

from console.capture.gestures import GESTURES
from console.inference.template_library import (IMPORTED, REJECTIONS, SYNTHETIC, TemplateLibrary,
                                                example_window, read_window, recorded_prefix, trajectory)
from console.ui.components.controls import enable, line

TEMPLATE_TAB = "电脑模板"
INPUTS = ("合成顺向", "合成反向", "合成横向")


@dataclass(frozen=True)
class Recording:
    directory: Path
    slot: int
    seconds: float
    source: str
    window: dict
    id: str
    filename: str = ""


class TemplatePractice(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.clip = None
        self.clip_name = ""
        self.variant = 0
        self.started = None
        self.timer = None
        self.context = None
        self.preview = None
        self.points = ()
        self.match_result = None
        self.saved = self.deleted = ()
        self.library_directory = None
        self.status = tk.StringVar(self, "选择槽位与输入，开始录制。仅明确采纳后写入本地模板。")
        self.summary = tk.StringVar(self)
        self.detail = tk.StringVar(self)

        ttk.Label(
            self, text="本地回放 · 设备采集流仅提供 GX/GZ。请选择合成输入，或打开完整的已校准三轴记录。",
            wraplength=760,
        ).pack(anchor="w", pady=(2, 6))
        selectors = line(self)
        ttk.Label(selectors, text="保存槽位").pack(side="left")
        self.slots = ttk.Combobox(selectors, state="readonly", width=13,
                                  values=[f"{i} · {name}" for i, name in enumerate(GESTURES)])
        self.slots.pack(side="left", padx=(5, 10))
        self.slots.current(0)
        self.slots.bind("<<ComboboxSelected>>", self._slot_changed)
        self.previous = ttk.Button(selectors, text="上一个 [Q]", command=lambda: self.select_slot(-1))
        self.next = ttk.Button(selectors, text="下一个 [E]", command=lambda: self.select_slot(1))
        self.previous.pack(side="left", padx=(0, 4))
        self.next.pack(side="left", padx=(0, 10))
        ttk.Label(selectors, text="输入动作").pack(side="left")
        self.input = ttk.Combobox(selectors, state="readonly", width=14, values=INPUTS)
        self.input.pack(side="left", padx=5)
        self.input.current(0)
        self.input.bind("<<ComboboxSelected>>", lambda _event: self.focus_set())
        self.open = ttk.Button(selectors, text="打开三轴记录…", command=self._open)
        self.open.pack(side="left", padx=5)

        ttk.Label(self, textvariable=self.summary, style="Muted.TLabel").pack(anchor="w", pady=(5, 2))
        ttk.Label(self, textvariable=self.status, wraplength=780).pack(anchor="w", pady=(0, 3))
        actions = line(self)
        self.begin = ttk.Button(actions, text="开始录制 [Space]", command=self._start)
        self.end = ttk.Button(actions, text="结束本次 [Space]", command=self._finish)
        self.trial = ttk.Button(actions, text="匹配本次 [Space]", command=self._match)
        self.adopt = ttk.Button(actions, command=self._adopt)
        self.discard = ttk.Button(actions, text="放弃本次 [D/Esc]", command=self._discard)
        self.retry = ttk.Button(actions, text="重录 [R]", command=self._retry)
        self.cancel = ttk.Button(actions, text="取消录制 [Esc]", command=self._discard)
        recording_controls = (self.begin, self.end, self.trial, self.adopt, self.discard, self.retry, self.cancel)
        self.motion_buttons = (*recording_controls, self.previous, self.next)
        for action in recording_controls:
            action.pack(side="left", padx=(0, 4))

        library = line(self)
        ttk.Label(library, text="已保存模板").pack(side="left")
        self.template_picker = ttk.Combobox(library, state="disabled", width=25)
        self.template_picker.pack(side="left", padx=5)
        self.template_picker.bind("<<ComboboxSelected>>", self._saved_changed)
        self.replace = ttk.Button(library, text="替换选中…", command=lambda: self._adopt(replace=True))
        self.delete = ttk.Button(library, text="删除选中…", command=self._delete)
        self.sync = ttk.Button(library, text="预览此槽同步内容", command=self._sync_preview)
        for action in (self.replace, self.delete, self.sync):
            action.pack(side="left", padx=(0, 4))
        recovery = line(self)
        ttk.Label(recovery, text="已删除模板").pack(side="left")
        self.deleted_picker = ttk.Combobox(recovery, state="disabled", width=25)
        self.deleted_picker.pack(side="left", padx=5)
        self.deleted_picker.bind("<<ComboboxSelected>>", lambda _event: self._buttons())
        self.restore = ttk.Button(recovery, text="恢复选中", command=self._restore)
        self.restore.pack(side="left")

        review = ttk.Frame(self)
        review.pack(fill="both", expand=True, pady=(7, 0))
        self.saved_canvas = self._trace_canvas(review, "已保存轨迹", "#0f766e", self._saved_points)
        self.canvas = self._trace_canvas(review, "本次轨迹", "#2563eb", lambda: self.points)
        result = ttk.Frame(review)
        result.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(result)
        scrollbar.pack(side="right", fill="y")
        self.readout = tk.Text(result, width=37, height=7, wrap="word", state="disabled",
                               yscrollcommand=scrollbar.set)
        self.readout.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=self.readout.yview)
        self.detail.trace_add("write", self._show_detail)
        self.bind("<Unmap>", self._leave)
        self.refresh_timer = None
        self.watched = [(variable, variable.trace_add("write", self._round_changed))
                        for variable in (app.directory, app.seconds)]
        self._buttons()

    def destroy(self):
        for variable, token in self.watched:
            variable.trace_remove("write", token)
        if self.refresh_timer is not None:
            self.after_cancel(self.refresh_timer)
        self._stop_timer()
        super().destroy()

    def _round_changed(self, *_):
        if self.refresh_timer is None:
            self.refresh_timer = self.after_idle(self._refresh_round)

    def _refresh_round(self):
        self.refresh_timer = None
        if self.winfo_ismapped():
            directory = self.library_directory
            self.refresh()
            if directory != self.library_directory and self.preview is None:
                self.detail.set("")
                self.points = ()
                self._draw_current()

    def _trace_canvas(self, parent, label, color, points):
        trace = ttk.Frame(parent)
        trace.pack(side="left", fill="both", expand=True, padx=(0, 6))
        ttk.Label(trace, text=label).pack(anchor="w")
        canvas = tk.Canvas(trace, background="#f8fafc", height=125, width=145, highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.bind("<Configure>", lambda _event: self._draw(canvas, points(), color))
        canvas.bind("<Button-1>", lambda _event: self.focus_set())
        return canvas

    def _directory(self):
        value = self.app.directory.get().strip()
        if not value:
            raise ValueError("请选择本轮手势目录。")
        return self.app.sample_directory(value).resolve()

    def refresh(self, _event=None, *, selected=None):
        slot = self.slots.current()
        try:
            directory = self._directory()
            if selected is None and directory == self.library_directory:
                selected = self._chosen(self.template_picker, self.saved)
                selected = selected.id if selected and selected.slot == slot else None
            library = TemplateLibrary(directory)
            self.saved = library.records(slot)
            self.deleted = library.records(slot, deleted=True)
            self.library_directory = directory
            synthetic = sum(item.source == SYNTHETIC for item in self.saved)
            try:
                duration = f"最长 {self.app._duration():g} 秒"
            except ValueError as error:
                duration = str(error)
            self.summary.set(f"手势 {slot} · 模板 {len(self.saved)} 份（合成 {synthetic}，导入 "
                             f"{len(self.saved) - synthetic}） · {duration}")
        except (OSError, ValueError) as error:
            self.saved = self.deleted = ()
            self.library_directory = None
            self.summary.set(str(error))
        self._load_picker(self.template_picker, self.saved, selected)
        self._load_picker(self.deleted_picker, self.deleted)
        self._saved_changed()

    @staticmethod
    def _load_picker(picker, items, selected=None):
        picker.configure(values=[f"{i}. {item.source} · {item.duration:.2f} 秒 · {item.id[:8]}"
                                 for i, item in enumerate(items, 1)])
        if items:
            picker.current(next((i for i, item in enumerate(items) if item.id == selected), 0))
        else:
            picker.set("")

    @staticmethod
    def _chosen(picker, items):
        selection = picker.current()
        return items[selection] if 0 <= selection < len(items) else None

    def key_button(self, key):
        if key == "space":
            if self.started is not None:
                return self.end
            return self.trial if self.preview is not None else self.begin
        return {"q": self.previous, "e": self.next, "a": self.adopt, "d": self.discard,
                "r": self.retry, "escape": self.cancel if self.started is not None else self.discard}.get(key)

    def select_slot(self, delta):
        self.slots.current((self.slots.current() + delta) % len(GESTURES))
        self._slot_changed()

    def _slot_changed(self, _event=None):
        self.detail.set("")
        self.points = ()
        self.refresh()
        self._draw_current()
        self.status.set(f"已选择手势 {self.slots.current()} · {GESTURES[self.slots.current()]}。")
        self.focus_set()

    def _buttons(self):
        recording = self.started is not None
        preview = self.preview is not None
        idle = not recording and not preview
        valid = preview and bool(self.points)
        imported = preview and self.context.source == IMPORTED
        ready = valid and (not imported or self.match_result is not None)
        selected = self._chosen(self.template_picker, self.saved) is not None
        deleted = self._chosen(self.deleted_picker, self.deleted) is not None
        self.adopt.configure(text="确认导入… [A]" if imported else "采纳模板 [A]")
        for button, allowed in (
            (self.begin, idle), (self.end, recording), (self.cancel, recording),
            (self.adopt, ready), (self.trial, valid), (self.replace, ready and selected),
            (self.discard, preview), (self.retry, preview), (self.sync, idle), (self.open, idle),
            (self.previous, idle), (self.next, idle), (self.delete, idle and selected),
            (self.restore, idle and deleted),
        ):
            enable(button, allowed)
        for selector, allowed in ((self.slots, idle), (self.input, idle),
                                  (self.template_picker, bool(self.saved) and not recording),
                                  (self.deleted_picker, bool(self.deleted) and idle)):
            selector.configure(state="readonly" if allowed else "disabled")

    def _open(self):
        try:
            with self.app.capture_keys.suspend():
                name = filedialog.askopenfilename(parent=self.winfo_toplevel(), title="打开已校准的三轴记录",
                                                 filetypes=[("三轴 JSON", "*.json"), ("所有文件", "*")])
            if not name:
                self.status.set("已取消选择记录。")
                return
            self.clip = read_window(name, self.app._duration())
            self.clip_name = Path(name).name
            self.input.configure(values=(*INPUTS, "导入三轴记录"))
            self.input.current(3)
            self.status.set(f"已打开：{self.clip_name}。请回放、预览并试练，再单独确认导入。")
        except (OSError, ValueError) as error:
            self.status.set(f"未载入新文件，保留原输入。{error} 请使用完整三轴来源重录。")
        finally:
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
        self.context = Recording(directory, self.slots.current(), seconds, source, window, uuid4().hex,
                                 self.clip_name if source == IMPORTED else "")
        if source == SYNTHETIC:
            self.variant = 1 - self.variant
        self.started = time.monotonic()
        self.status.set(f"正在录制回放 · {source} · 最长 {seconds:g} 秒")
        self.detail.set("")
        self.points = ()
        self.match_result = None
        self._draw_current()
        self._buttons()
        self.focus_set()
        self._tick()

    def _tick(self):
        self.timer = None
        elapsed = time.monotonic() - self.started
        seconds = self.context.seconds
        if elapsed >= seconds:
            self._finish()
            return
        frames = self.context.window["frames"]
        duration = (frames[-1]["t_us"] - frames[0]["t_us"]) / 1e6
        if elapsed >= duration:
            self.status.set(f"完整动作已录到 · {self.context.source} · 可结束本次 [Space]")
        next_mark = duration if elapsed < duration else seconds
        self.timer = self.after(max(1, round((next_mark - elapsed) * 1000)), self._tick)

    def _stop_timer(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        self.started = None

    def _finish(self):
        if self.started is None:
            return
        recording = self.context
        elapsed = min(time.monotonic() - self.started, recording.seconds)
        self._stop_timer()
        self.preview = recorded_prefix(recording.window, elapsed)
        try:
            self.points = trajectory(self.preview, recording.seconds)
            hint = "请先匹配本次，再确认导入" if recording.source == IMPORTED else "可匹配本次、采纳或替换选中"
            self.status.set(f"录制预览 · 手势 {recording.slot} · {recording.source} · {hint}")
        except ValueError as error:
            self.status.set(str(error))
        self._draw_current()
        self._buttons()
        if self.winfo_ismapped():
            self.focus_set()

    def _discard(self, message="已放弃本次回放，可以重新录制。"):
        self._stop_timer()
        self.preview, self.context, self.points, self.match_result = None, None, (), None
        self.status.set(message)
        self.detail.set("")
        self.refresh()
        self._draw_current()
        if self.winfo_ismapped():
            self.focus_set()

    def _leave(self, _event):
        if self.started is not None:
            self._discard("切页已取消正在录制的回放，请重新录制。")

    def _retry(self):
        self._discard()
        self._start()

    def _library(self, *, selected=False):
        directory = self._directory()
        if self.context and directory != self.context.directory:
            raise ValueError("手势目录已变更，请回到原目录，或放弃本次后重录。")
        if selected and directory != self.library_directory:
            raise ValueError("手势目录已变更，请刷新后重新选择模板。")
        if self.app.background in self.app.ROUND_FILE_JOBS:
            raise ValueError("请等待手势目录的备份或恢复结束。")
        return TemplateLibrary(directory)

    def _confirm(self, title, body):
        with self.app.capture_keys.suspend():
            result = messagebox.askyesno(title, body, default=messagebox.NO, parent=self.winfo_toplevel())
        self.focus_set()
        return result

    def _adopt(self, *, replace=False):
        recording = self.context
        expected = self._chosen(self.template_picker, self.saved) if replace else None
        if replace and (expected is None or expected.slot != recording.slot):
            self.status.set("请在本次录制的手势位选择要替换的模板。")
            return
        imported = recording.source == IMPORTED
        if imported and self.match_result is None:
            return
        action = "替换选中模板" if replace else "导入模板" if imported else "采纳模板"
        try:
            library = self._library(selected=replace)
            if expected is not None or imported:
                destination = f"手势 {recording.slot} · {GESTURES[recording.slot]}"
                summary = f"保存到 {destination}。"
                if expected is not None:
                    summary += f"\n替换模板 {expected.id}，保留原槽位和模板编号。"
                if imported:
                    summary += f"\n来源：{recording.filename}。原文件保留。\n试练：{self._outcome(self.match_result)}"
                if not self._confirm(f"确认{action}", summary):
                    self.status.set(f"已取消{action}，保留本次预览。")
                    return
                library = self._library(selected=replace)
            if expected is not None:
                item = library.replace(expected, self.preview, recording.seconds, recording.source)
            else:
                item = library.adopt(recording.slot, self.preview, recording.seconds, recording.source, recording.id)
        except (OSError, ValueError) as error:
            self.status.set(f"{action}未完成，预览保留：{error}")
            return
        window = self.preview
        self.preview, self.context, self.match_result = None, None, None
        self.refresh(selected=item.id)
        self.status.set(f"已{action} · 手势 {item.slot} · 可以再录制 [Space] 或预览同步内容。")
        self._run_match(library, window, recording)
        self.focus_set()

    @staticmethod
    def _outcome(result):
        if result.slot is not None:
            return f"候选手势 {result.slot} · {GESTURES[result.slot]}"
        reason = REJECTIONS.get(result.reason, result.reason)
        if result.reason == "ambiguous_slots":
            first, second = result.candidates[:2]
            return f"跨槽冲突 · 拒识 · 手势 {first.slot} / {second.slot} · {reason}"
        return f"拒识 · {reason}"

    def _run_match(self, library, window, recording):
        try:
            result = library.match(window, recording.seconds, recording.source)
        except (OSError, ValueError) as error:
            self.detail.set(f"试练未完成：{error}")
            return None
        scores = [f"{rank}. {item.slot} · {GESTURES[item.slot]} · {item.similarity:.2f} 分 · {item.template[:8]}"
                  for rank, item in enumerate(result.candidates, 1)]
        highest = f"最高相似度 {result.candidates[0].similarity:.2f} 分" if scores else "没有相似度分数"
        self.detail.set("\n".join([f"实际 Alpha 匹配 · {recording.source}", self._outcome(result),
                                   highest, *scores]))
        return result

    def _match(self):
        try:
            self.match_result = self._run_match(self._library(), self.preview, self.context)
        except (OSError, ValueError) as error:
            self.match_result = None
            self.detail.set(str(error))
        if self.match_result is not None and self.context.source == IMPORTED:
            self.status.set("已完成历史记录试练，请核对轨迹和候选，再确认导入或放弃本次。")
        self._buttons()
        self.focus_set()

    def _delete(self):
        item = self._chosen(self.template_picker, self.saved)
        try:
            library = self._library(selected=True)
            if not self._confirm("删除选中模板", f"从手势 {item.slot} 移除模板 {item.id}？可在已删除模板中恢复。"):
                self.status.set("已取消删除。")
                return
            if self._library(selected=True).root != library.root:
                raise ValueError("手势目录已变更，请重新选择模板。")
            library.delete(item)
        except (OSError, ValueError) as error:
            self.status.set(f"删除未完成：{error}")
            return
        self._management_updated(f"已删除手势 {item.slot} 的模板 {item.id[:8]}。")

    def _restore(self):
        item = self._chosen(self.deleted_picker, self.deleted)
        try:
            self._library(selected=True).restore(item)
        except (OSError, ValueError) as error:
            self.status.set(f"恢复未完成：{error}")
            return
        self._management_updated(f"已恢复手势 {item.slot} 的模板 {item.id[:8]}。", selected=item.id)

    def _management_updated(self, message, *, selected=None):
        self.detail.set("")
        self.points = ()
        self._draw_current()
        self.refresh(selected=selected)
        self.status.set(message)
        self.focus_set()

    def _sync_preview(self):
        try:
            slot = self.slots.current()
            rows = self._library().records(slot)
            templates = [f"{item.id} · {item.source} · {len(item.window['frames'])} 帧" for item in rows]
            self.detail.set("\n".join([f"同步预览 · {slot} · {GESTURES[slot]}",
                                       "只读 · 本轮本地模板 · 合成记录用于演练。",
                                       *(templates or ["此槽没有已采纳模板。"])]))
        except (OSError, ValueError) as error:
            self.detail.set(str(error))
        self.focus_set()

    def _saved_points(self):
        item = self._chosen(self.template_picker, self.saved)
        return item.points if item else ()

    def _saved_changed(self, _event=None):
        self._draw(self.saved_canvas, self._saved_points(), "#0f766e")
        self._buttons()
        if _event is not None:
            self.focus_set()

    def _show_detail(self, *_):
        self.readout.configure(state="normal")
        self.readout.delete("1.0", "end")
        self.readout.insert("1.0", self.detail.get())
        self.readout.configure(state="disabled")

    def _draw_current(self):
        self._draw(self.canvas, self.points, "#2563eb")

    @staticmethod
    def _draw(canvas, points, color):
        canvas.delete("all")
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if not points:
            canvas.create_text(width / 2, height / 2, text="暂无轨迹", fill="#475569")
            return
        xs, ys = zip(*points)
        left, bottom = min(xs), min(ys)
        span_x, span_y = max(xs) - left, max(ys) - bottom
        scale = min(max(1, width - 24) / max(span_x, 1e-9), max(1, height - 24) / max(span_y, 1e-9))
        x0, y0 = (width - span_x * scale) / 2, (height + span_y * scale) / 2
        coordinates = [coordinate for x, y in points for coordinate in
                       (x0 + (x - left) * scale, y0 - (y - bottom) * scale)]
        canvas.create_line(*coordinates, fill=color, width=2)
        for (x, y), marker in ((coordinates[:2], "#15803d"), (coordinates[-2:], "#b45309")):
            canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=marker, outline="")
