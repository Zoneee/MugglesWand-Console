#!/usr/bin/env python3
"""V2 desktop capture, review, training and two-stage firmware deployment."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import queue
import threading
import traceback
import tkinter as tk
from tkinter import filedialog, ttk
from urllib.parse import urlsplit

from app_paths import DEFAULT_ORIGINAL_DIR, round_directory
from capture import GESTURES, GestureStatus
from capture_v2 import CaptureSession
from dataset_v2 import is_v2, load_attempts, scan_dataset_v2
from deployment import (LegacyFirmwareError, check_wand, get_capabilities, prepare_capture_firmware,
                        prepare_firmware, upload_firmware, validate_training_result)
from gesture_reference import GUIDE_REGIONS, GUIDE_TEXT
from sound import FeedbackSound
from trace_view import TraceView, legacy_attempts
from workflow import (DEFAULT_DATA_DIR, FIRMWARE_DIR, current_model,
                      make_run_dir, train_dataset, training_problem)


class GestureApp:
    def __init__(self, root):
        self.root = root
        root.title("魔杖手势训练 · 第二版")
        root.geometry("1280x900")
        root.minsize(1100, 800)
        root.configure(background="#f1f5f9")
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None
        self.busy = None
        self.critical = False
        self.closing = False
        self.session = None
        self.session_log = None
        self.selected = 0
        self.statuses = {}
        self.result_path = None
        self.capabilities = None
        self.connection_mode = "unknown"
        self.capability_status = "unknown"
        self.refresh_timer = None
        self.live_frames = []
        self.view_mode = "live"
        self.attempts = []
        self.attempt_index = -1
        self.manual_state = "connecting"
        self.preview = None
        self.displayed_attempt_id = None
        self.host = tk.StringVar(value="192.168.4.1")
        self.directory = tk.StringVar(value=str(DEFAULT_DATA_DIR))
        self.target = tk.StringVar(value="5")
        self.mode = tk.StringVar(value="手动")
        self.sound_enabled = tk.BooleanVar(value=True)
        self.connection = tk.StringVar(value="尚未检查 · 新版采集需协议 2")
        self.title = tk.StringVar()
        self.instruction = tk.StringVar()
        self.phase = tk.StringVar(value="先检查魔杖；旧固件需要更新采集支持")
        self.feedback = tk.StringVar(value="录制不要求旧模型认对。手动结束后，先看轨迹，再决定是否保存。")
        self.counter = tk.StringVar(value="已保存 0 / 5")
        self.total = tk.StringVar()
        self.model = tk.StringVar(value="尚未训练")
        self.readiness = tk.StringVar()
        self.trace_meta = tk.StringVar(value="实时信号与轨迹将在连接后显示")
        self.progress = tk.DoubleVar(value=0)
        self.sound = FeedbackSound()
        self._style()
        self._layout()
        self._load_guide()
        self._select(0)
        self.refresh()
        self.target.trace_add("write", self._schedule_refresh)
        self.directory.trace_add("write", self._directory_changed)
        self.host.trace_add("write", self._host_changed)
        self.mode.trace_add("write", self._schedule_refresh)
        root.bind("<space>", self._space)
        root.bind("<FocusIn>", self._focus_refresh, add=True)
        root.protocol("WM_DELETE_WINDOW", self._close)
        root.after(50, self._poll)

    def _style(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font=("Noto Sans CJK SC", 10), background="#f1f5f9", foreground="#233044")
        style.configure("TEntry", fieldbackground="white", padding=5)
        style.configure("TSpinbox", fieldbackground="white", padding=5)
        style.configure("TCombobox", fieldbackground="white", padding=4)
        style.configure("TButton", padding=(10, 5), background="#e2e8f0", borderwidth=0)
        style.map("TButton", background=[("active", "#dbeafe")], foreground=[("disabled", "#94a3b8")])
        style.configure("Capture.TButton", padding=(8, 2), background="#dbeafe", foreground="#1d4ed8")
        style.configure("Trace.TButton", padding=(7, 2), background="#ede9fe", foreground="#6d28d9")
        style.configure("Primary.TButton", background="#2563eb", foreground="white")
        style.map("Primary.TButton", background=[("disabled", "#dbe3f0"), ("active", "#1d4ed8")], foreground=[("disabled", "#94a3b8")])
        style.configure("Save.TButton", background="#dcfce7", foreground="#166534")
        style.configure("Retry.TButton", background="#ffedd5", foreground="#9a3412")
        style.configure("Card.TFrame", background="white")
        style.configure("Card.TLabel", background="white")
        style.configure("Title.TLabel", font=("Noto Sans CJK SC", 18, "bold"))
        style.configure("Section.TLabel", font=("Noto Sans CJK SC", 11, "bold"), background="white")
        style.configure("Count.TLabel", font=("Noto Sans CJK SC", 19, "bold"), background="white", foreground="#2563eb")
        style.configure("Phase.TLabel", font=("Noto Sans CJK SC", 13, "bold"), background="white", foreground="#1d4ed8")
        style.configure("Muted.TLabel", foreground="#64748b")
        style.configure("CardMuted.TLabel", background="white", foreground="#64748b")
        style.configure("Success.TLabel", foreground="#15803d", background="#f0fdf4")
        style.configure("Warning.TLabel", foreground="#9a3412", background="#fff7ed")
        style.configure("Error.TLabel", foreground="#b91c1c", background="#fef2f2")
        style.configure("Selected.TLabel", background="#dbeafe", foreground="#1d4ed8")
        style.configure("TProgressbar", background="#2563eb", troughcolor="#e2e8f0", borderwidth=0)

    def _layout(self):
        shell = ttk.Frame(self.root, padding=(18, 12))
        shell.pack(fill="both", expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(2, weight=1)
        heading = ttk.Frame(shell)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.heading_label = ttk.Label(heading, text="魔杖手势训练 · 第二版", style="Title.TLabel")
        self.heading_label.pack(side="left")
        self.heading_hint = ttk.Label(heading, text="录制 → 预览 → 保存 → 训练 → 上传", style="Muted.TLabel")
        self.heading_hint.pack(side="right")
        settings = ttk.Frame(shell)
        settings.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        settings.columnconfigure(1, weight=1)
        ttk.Label(settings, text="魔杖地址").grid(row=0, column=0, padx=(0, 8))
        self.host_entry = ttk.Entry(settings, textvariable=self.host, width=24)
        self.host_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.check_actions = ttk.Frame(settings)
        self.check_actions.grid(row=0, column=2, padx=(0, 8))
        self.check_button = ttk.Button(self.check_actions, text="魔杖检查", command=self._check)
        self.check_button.pack(side="left")
        self.connection_label = ttk.Label(settings, textvariable=self.connection, width=31, wraplength=290)
        self.connection_label.grid(row=0, column=3, columnspan=3, sticky="w", padx=8)
        self.bootstrap_button = ttk.Button(settings, text="更新采集支持", command=self._bootstrap)
        self.bootstrap_button.grid(row=0, column=6, columnspan=2, sticky="e")
        ttk.Label(settings, text="手势目录").grid(row=1, column=0, pady=(8, 0))
        self.dir_entry = ttk.Entry(settings, textvariable=self.directory)
        self.dir_entry.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(8, 0))
        self.browse_button = ttk.Button(settings, text="浏览…", command=self._browse)
        self.browse_button.grid(row=1, column=2, pady=(8, 0), padx=(0, 8))
        self.refresh_button = ttk.Button(settings, text="刷新", command=self.refresh)
        self.refresh_button.grid(row=1, column=3, pady=(8, 0))
        ttk.Label(settings, text="每类次数").grid(row=1, column=4, padx=(12, 5), pady=(8, 0))
        self.spin = ttk.Spinbox(settings, from_=1, to=1000000, width=5, textvariable=self.target)
        self.spin.grid(row=1, column=5, pady=(8, 0))
        ttk.Label(settings, text="采集方式").grid(row=1, column=6, padx=(14, 5), pady=(8, 0))
        self.mode_combo = ttk.Combobox(settings, textvariable=self.mode, values=("手动", "自动"), state="readonly", width=7)
        self.mode_combo.grid(row=1, column=7, pady=(8, 0))
        self.settings_controls = [self.host_entry, self.dir_entry, self.browse_button, self.refresh_button, self.spin, self.mode_combo]

        body = ttk.Frame(shell)
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        left = ttk.Frame(body, padding=(10, 10), style="Card.TFrame")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)
        ttk.Label(left, text="13 个手势 · 只补足目标", style="Section.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 7))
        self.rows_canvas = tk.Canvas(left, width=365, height=410, background="white", highlightthickness=0)
        self.rows_canvas.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(left, command=self.rows_canvas.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        self.rows_canvas.configure(yscrollcommand=scrollbar.set)
        rows = ttk.Frame(self.rows_canvas, style="Card.TFrame")
        inner = self.rows_canvas.create_window(0, 0, window=rows, anchor="nw")
        def fit_rows(_event=None):
            self.rows_canvas.configure(scrollregion=self.rows_canvas.bbox("all"))
            self.rows_canvas.itemconfigure(inner, width=self.rows_canvas.winfo_width())
            if rows.winfo_reqheight() > self.rows_canvas.winfo_height():
                scrollbar.grid()
            else:
                scrollbar.grid_remove()
                self.rows_canvas.yview_moveto(0)
        rows.bind("<Configure>", fit_rows)
        self.rows_canvas.bind("<Configure>", fit_rows)
        rows.columnconfigure(0, weight=1)
        self.row_labels, self.row_counts, self.capture_buttons, self.trace_buttons = [], [], [], []
        for i, name in enumerate(GESTURES):
            label = ttk.Label(rows, text=f"{i:>2} {name}", style="Card.TLabel", width=16, padding=(3, 2))
            label.grid(row=i, column=0, sticky="ew", pady=2)
            label.bind("<Button-1>", lambda _event, n=i: self._select(n))
            count = ttk.Label(rows, text="× 0/5", width=8, anchor="e", style="CardMuted.TLabel")
            count.grid(row=i, column=1, padx=(0, 6))
            capture = ttk.Button(rows, text="采集", width=5, style="Capture.TButton", command=lambda n=i: self._capture(n))
            capture.grid(row=i, column=2, padx=(0, 5), pady=2)
            trace = ttk.Button(rows, text="当前轨迹", width=8, style="Trace.TButton", command=lambda n=i: self._history(n))
            trace.grid(row=i, column=3, pady=2)
            for widget in (label, count, capture, trace):
                widget.bind("<Button-4>", lambda _event: self.rows_canvas.yview_scroll(-1, "units"))
                widget.bind("<Button-5>", lambda _event: self.rows_canvas.yview_scroll(1, "units"))
            self.row_labels.append(label)
            self.row_counts.append(count)
            self.capture_buttons.append(capture)
            self.trace_buttons.append(trace)
        ttk.Label(left, text="蓝：采集中  绿：已保存\n橙：待确认  红：数据错误", style="CardMuted.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        right = ttk.Frame(body, style="Card.TFrame", padding=(14, 12))
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(3, weight=1)
        right_heading = ttk.Frame(right, style="Card.TFrame")
        right_heading.grid(row=0, column=0, sticky="ew")
        ttk.Label(right_heading, textvariable=self.title, style="Section.TLabel").pack(side="left")
        self.reference_button = ttk.Button(right_heading, text="▸ 动作参考", command=self._toggle_reference)
        self.reference_button.pack(side="right")
        self.reference_frame = ttk.Frame(right, style="Card.TFrame")
        self.guide = tk.Canvas(self.reference_frame, height=125, background="#f2f2f2", highlightthickness=0)
        self.guide.pack(side="left", fill="x", expand=True)
        ttk.Label(self.reference_frame, textvariable=self.instruction, style="CardMuted.TLabel", wraplength=190).pack(side="right", padx=10)
        self.guide.bind("<Configure>", lambda _event: self._draw_guide())
        self.reference_visible = False
        review = ttk.Frame(right, style="Card.TFrame")
        review.grid(row=2, column=0, sticky="ew", pady=(7, 9))
        review.columnconfigure(1, weight=1)
        self.previous_button = ttk.Button(review, text="上一条", command=lambda: self._move_attempt(-1))
        self.previous_button.grid(row=0, column=0)
        self.trace_choice = ttk.Combobox(review, values=(), state="readonly", width=24)
        self.trace_choice.grid(row=0, column=1, sticky="ew", padx=5)
        self.trace_choice.bind("<<ComboboxSelected>>", lambda _event: self._show_attempt(self.trace_choice.current()))
        self.next_button = ttk.Button(review, text="下一条", command=lambda: self._move_attempt(1))
        self.next_button.grid(row=0, column=2)
        self.live_button = ttk.Button(review, text="回到实时", command=self._live)
        self.live_button.grid(row=0, column=3, padx=(6, 0))
        self.trace = TraceView(right)
        self.trace.grid(row=3, column=0, sticky="nsew")
        ttk.Label(right, textvariable=self.trace_meta, style="CardMuted.TLabel", wraplength=730).grid(row=4, column=0, sticky="w", pady=(6, 4))
        count_row = ttk.Frame(right, style="Card.TFrame")
        count_row.grid(row=5, column=0, sticky="ew")
        ttk.Label(count_row, textvariable=self.counter, style="Count.TLabel").pack(side="left")
        ttk.Checkbutton(count_row, text="提示音", variable=self.sound_enabled).pack(side="right")
        self.phase_label = ttk.Label(right, textvariable=self.phase, style="Phase.TLabel", wraplength=730)
        self.phase_label.grid(row=6, column=0, sticky="w", pady=(2, 4))
        self.feedback_label = ttk.Label(right, textvariable=self.feedback, style="CardMuted.TLabel", wraplength=730)
        self.feedback_label.grid(row=7, column=0, sticky="ew", pady=(0, 7))
        controls = ttk.Frame(right, style="Card.TFrame")
        controls.grid(row=8, column=0, sticky="ew")
        self.begin_button = ttk.Button(controls, text="开始本次", style="Primary.TButton", command=lambda: self._manual("begin"))
        self.end_button = ttk.Button(controls, text="结束本次", command=lambda: self._manual("end"))
        self.save_button = ttk.Button(controls, text="保存本次", style="Save.TButton", command=lambda: self._manual("save"))
        self.retry_button = ttk.Button(controls, text="重录", style="Retry.TButton", command=lambda: self._manual("retry"))
        for i, button in enumerate((self.begin_button, self.end_button, self.save_button, self.retry_button)):
            button.grid(row=0, column=i, padx=(0, 6))
        self.stop_button = ttk.Button(controls, text="停止任务", command=self._stop)
        self.stop_button.grid(row=0, column=4)
        bottom = ttk.Frame(shell)
        bottom.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        bottom.columnconfigure(2, weight=1)
        ttk.Label(bottom, textvariable=self.total).grid(row=0, column=0, columnspan=3, sticky="w")
        self.progressbar = ttk.Progressbar(bottom, variable=self.progress, maximum=100)
        self.progressbar.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(5, 7))
        self.train_button = ttk.Button(bottom, text="手势训练", style="Primary.TButton", command=self._train)
        self.train_button.grid(row=2, column=0, padx=(0, 8))
        self.upload_button = ttk.Button(bottom, text="手势上传", command=self._upload)
        self.upload_button.grid(row=2, column=1, padx=(0, 10))
        ttk.Label(bottom, textvariable=self.model, style="Muted.TLabel", wraplength=760).grid(row=2, column=2, sticky="w")
        ttk.Label(bottom, textvariable=self.readiness, style="Muted.TLabel", wraplength=1150).grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.log_button = ttk.Button(bottom, text="▸ 详细日志", command=self._toggle_log)
        self.log_button.grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.log_frame = ttk.Frame(shell)
        self.log_text = tk.Text(self.log_frame, height=6, wrap="word", state="disabled", relief="flat",
                                background="#eaf0f6", foreground="#26364b", font=("Noto Sans CJK SC", 9))
        log_scroll = ttk.Scrollbar(self.log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")
        self.log_visible = False

    def _load_guide(self):
        self.source_image = self.crop_image = self.display_image = None
        self.guide_key = None
        try:
            self.source_image = tk.PhotoImage(file=str(DEFAULT_ORIGINAL_DIR / "手势图解.png"))
        except tk.TclError:
            pass

    def _draw_guide(self):
        width, height = self.guide.winfo_width(), self.guide.winfo_height()
        if width < 10 or height < 10 or self.source_image is None:
            return
        key = self.selected, width, height
        if key == self.guide_key:
            return
        self.guide_key = key
        x0, y0, x1, y1 = GUIDE_REGIONS[self.selected]
        self.crop_image = tk.PhotoImage(width=x1-x0, height=y1-y0)
        self.crop_image.tk.call(self.crop_image, "copy", self.source_image, "-from", x0, y0, x1, y1, "-to", 0, 0)
        ratio = min((width-20)/(x1-x0), (height-10)/(y1-y0), 1.6)
        self.display_image = self.crop_image.zoom(max(1, int(ratio*10))).subsample(10)
        self.guide.delete("all")
        self.guide.create_image(width/2, height/2, image=self.display_image)

    def _toggle_reference(self):
        self.reference_visible = not self.reference_visible
        if self.reference_visible:
            self.reference_frame.grid(row=1, column=0, sticky="ew", pady=5)
            self.reference_button.configure(text="▾ 收起参考")
        else:
            self.reference_frame.grid_remove()
            self.reference_button.configure(text="▸ 动作参考")

    def _select(self, number):
        if self.busy and number != self.selected:
            return
        changed = number != self.selected
        self.selected = number
        self.title.set(f"当前手势：{number} · {GESTURES[number]}")
        self.instruction.set(GUIDE_TEXT[number])
        for i, label in enumerate(self.row_labels):
            label.configure(style="Selected.TLabel" if i == number else "Card.TLabel")
        if changed and not self.busy:
            self.attempts, self.attempt_index = [], -1
            self.trace_choice.configure(values=())
            self.trace_choice.set("")
            self.trace.set_data([])
            self.trace_meta.set("点击当前轨迹，可回看本手势已保存和未保存的记录")
        self._update_counter()
        self._draw_guide()

    def _history(self, number):
        if self.busy and (self.busy != "采集" or number != self.selected):
            return
        self._select(number)
        try:
            directory, _, _, _ = self._settings()
            attempts = (legacy_attempts(directory, number, include_csv=False) + load_attempts(directory, number)) if is_v2(directory) else legacy_attempts(directory, number)
            self.attempts = attempts
            self.trace_choice.configure(values=[self._attempt_label(a, i) for i, a in enumerate(attempts)])
            if attempts:
                self._show_attempt(len(attempts)-1)
            else:
                self.view_mode = "history"
                self.trace.set_data([])
                self.trace_meta.set("本手势尚无录制记录；未保存的尝试也会在这里保留。")
        except (ValueError, OSError, RuntimeError) as error:
            self._error(str(error))

    @staticmethod
    def _attempt_label(attempt, index):
        status = attempt.get("status")
        if status == "saved":
            return f"✓ 已保存第 {attempt.get('row', '?')} 条"
        if status == "legacy":
            return f"历史诊断 {index+1} · {attempt.get('created_at', '')}"
        return f"尝试 {index+1} · " + {"preview": "待保存", "rejected": "未收录", "interrupted": "已中断"}.get(status, str(status))

    def _show_attempt(self, index):
        if not 0 <= index < len(self.attempts):
            return
        self.attempt_index, self.view_mode = index, "history"
        attempt = self.attempts[index]
        self.trace_choice.current(index)
        self._display_attempt(attempt)

    def _display_attempt(self, attempt):
        self.displayed_attempt_id = attempt.get("id")
        frames = attempt.get("frames", [])
        used = (attempt.get("used_start"), attempt.get("used_end"))
        self.trace.set_data(frames, used_range=used, estimated=attempt.get("time_estimated", False))
        duration = ((frames[-1]["t_us"]-frames[0]["t_us"])/1e6) if len(frames) > 1 else 0
        mode = {"manual": "手动", "auto": "自动", "legacy": "旧版诊断"}.get(attempt.get("mode"), "")
        status = {"saved": "已保存", "preview": "待确认", "rejected": "未收录", "interrupted": "已中断", "legacy": "不可用于V2训练"}.get(attempt.get("status"), "")
        self.trace_meta.set(f"{mode} · {status} · {duration:.2f} 秒 · {len(frames)} 帧\n{attempt.get('reason', '')}")
        self._manual_buttons()

    def _move_attempt(self, delta):
        self._show_attempt(self.attempt_index+delta)

    def _live(self):
        if self.busy == "采集" and self.manual_state == "preview" and self.preview is not None:
            self.view_mode = "preview"
            self._display_attempt(self.preview)
            return
        self.view_mode = "live"
        self.displayed_attempt_id = None
        self.trace.set_data(self.live_frames)
        self.trace_meta.set("实时数据 · 只显示实际收到的信号；缺口不会自动补线")
        self._manual_buttons()

    def _settings(self):
        value = self.directory.get().strip()
        if not value:
            raise ValueError("请选择本轮手势目录")
        directory = round_directory(value)
        target = int(self.target.get())
        if target < 1:
            raise ValueError("采集次数必须是正整数")
        host = self.host.get().strip()
        parts = urlsplit(host if "://" in host else "http://"+host)
        if parts.scheme != "http" or not parts.hostname or parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("魔杖地址请填写 IP、主机名或 http:// 地址，不要带网页路径")
        return directory, target, host, parts.hostname

    def _host_changed(self, *_):
        self.capabilities = None
        self.connection_mode = "unknown"
        self.capability_status = "unknown"
        self.connection.set("地址已改变，请重新检查")
        self._schedule_refresh()

    def _directory_changed(self, *_):
        if not self.busy:
            self.attempts, self.attempt_index, self.preview = [], -1, None
            self.trace_choice.configure(values=())
            self.trace_choice.set("")
            self.trace.set_data([])
        self._schedule_refresh()

    def _schedule_refresh(self, *_):
        if self.busy:
            return
        if self.refresh_timer:
            self.root.after_cancel(self.refresh_timer)
        self.refresh_timer = self.root.after(250, self.refresh)

    def _focus_refresh(self, event):
        if event.widget is self.root and not self.busy:
            self._schedule_refresh()

    def refresh(self):
        self.refresh_timer = None
        try:
            directory, target, _, _ = self._settings()
            active_capture = self.busy == "采集" and self.session is not None
            if not active_capture:
                self.statuses = scan_dataset_v2(directory)
            for i, status in self.statuses.items():
                active = self.busy == "采集" and self.selected == i
                marker = "!" if status.error else "●" if active else "✓" if status.count >= target else "×"
                style = "Error.TLabel" if status.error else "Selected.TLabel" if active else "Success.TLabel" if status.count >= target else "CardMuted.TLabel"
                self.row_counts[i].configure(text=f"{marker} {status.count}/{target}", style=style)
                self.capture_buttons[i].configure(text="采集中" if active else "已完成" if status.count >= target else "采集",
                    state="disabled" if self.busy or status.error or status.count >= target or not self.capabilities else "normal")
                self.trace_buttons[i].configure(state="normal" if not self.busy or active else "disabled")
            completed = sum(not s.error and s.count >= target for s in self.statuses.values())
            count = sum(s.count for s in self.statuses.values())
            self.total.set(f"总体进度：已完成 {completed} / 13 类，已保存 {count} / {target*13} 条")
            if not self.busy or self.busy == "采集":
                self.progress.set(100*sum(min(s.count, target) for s in self.statuses.values())/(13*target))
            problem = "录制中：次数只在原始记录与 CSV 都成功保存后增加。" if active_capture else training_problem(directory, target, require_v2=True, statuses=self.statuses)
            if active_capture:
                model_text = "采集结束后重新检查模型是否过期"
            else:
                self.result_path, model_text = current_model(directory, require_v2=True)
            if not self.busy or self.busy == "采集":
                self.model.set(model_text)
            self.train_button.configure(state="disabled" if self.busy or problem else "normal")
            self.upload_button.configure(state="disabled" if self.busy or problem or not self.result_path else "normal")
            self.readiness.set(problem or "第二版数据已就绪；少量样本是流程试跑，识别效果仍需实测。")
        except (ValueError, OSError, RuntimeError) as error:
            self.readiness.set(str(error))
            self.train_button.configure(state="disabled")
            self.upload_button.configure(state="disabled")
            for button in self.capture_buttons:
                button.configure(state="disabled")
        for control in self.settings_controls:
            control.configure(state="disabled" if self.busy else "readonly" if control is self.mode_combo else "normal")
        self.check_button.configure(state="disabled" if self.busy else "normal")
        self.bootstrap_button.configure(state="normal" if not self.busy and not self.capabilities and self.connection_mode == "normal" and self.capability_status == "legacy" else "disabled")
        self._update_counter()
        self._manual_buttons()

    def _update_counter(self):
        status = self.statuses.get(self.selected)
        self.counter.set(f"已保存 {status.count if status else 0} / {self.target.get()}")

    def _manual_buttons(self):
        active = self.busy == "采集" and self.mode.get() == "手动" and self.session is not None
        self.begin_button.configure(state="normal" if active and self.manual_state == "ready" else "disabled")
        self.end_button.configure(state="normal" if active and self.manual_state == "recording" else "disabled")
        preview = active and self.manual_state == "preview"
        savable = (preview and self.preview is not None and self.preview.get("status") == "preview"
                   and not self.preview.get("invalid_reasons") and self.displayed_attempt_id == self.preview.get("id"))
        self.save_button.configure(state="normal" if savable else "disabled")
        self.retry_button.configure(state="normal" if preview else "disabled")
        self.live_button.configure(text="本次预览" if preview else "回到实时")
        self.stop_button.configure(state="normal" if self.busy and not self.critical else "disabled",
                                   text="写入中，请等待" if self.critical else "停止任务")

    def _manual(self, command):
        if self.session is None or self.busy != "采集" or self.mode.get() != "手动":
            return
        if command in ("begin", "retry"):
            self.view_mode = "live"
            self.displayed_attempt_id = None
            self.trace.set_data(self.live_frames)
        self.session.command(command)

    def _space(self, event):
        if event.widget.winfo_class() in ("Entry", "TEntry", "TSpinbox", "TCombobox", "Text",
                                         "TCheckbutton", "Checkbutton", "TButton", "Button"):
            return
        if self.busy == "采集" and self.mode.get() == "手动" and self.manual_state in ("ready", "recording"):
            self._manual("end" if self.manual_state == "recording" else "begin")
            return "break"

    def _browse(self):
        chosen = filedialog.askdirectory(title="选择本轮手势目录（V2 使用空目录）", initialdir=self.directory.get())
        if chosen:
            self.directory.set(chosen)

    def _emit(self, event, **payload):
        if event == "critical":
            self.critical = payload["active"]
        self.events.put((event, payload))

    def _start(self, name, operation):
        if self.busy:
            return
        try:
            directory, _, _, _ = self._settings()
            logs = directory / ".gesture-trainer/logs"
            logs.mkdir(parents=True, exist_ok=True)
            self.session_log = logs / f"gui-{dt.datetime.now():%Y%m%d-%H%M%S-%f}.log"
        except (ValueError, OSError) as error:
            self._error(str(error))
            return
        self.cancel = threading.Event()
        self.busy, self.critical = name, False
        self.phase.set(f"正在{name}…")
        self._log(f"开始{name}")
        self.refresh()
        if name != "采集":
            self.progress.set(0)
            self.progressbar.configure(mode="indeterminate")
            self.progressbar.start(20)
        def work():
            try:
                result = operation()
                self._emit("done", name=name, result=result)
            except Exception as error:
                self._emit("log", message=traceback.format_exc())
                self._emit("failed", message=str(error), cancelled=self.cancel.is_set())
        self.worker = threading.Thread(target=work, daemon=True, name=f"wand-{name}")
        self.worker.start()

    def _check(self):
        host = self.host.get().strip()
        self._start("检查", lambda: check_wand(host))

    def _capture(self, number):
        try:
            directory, target, host, hostname = self._settings()
            if not self.capabilities:
                raise ValueError("请先检查魔杖并安装第二版采集支持")
        except (ValueError, OSError) as error:
            self._error(str(error))
            return
        self._select(number)
        mode = "manual" if self.mode.get() == "手动" else "auto"
        self.live_frames, self.preview = [], None
        self.manual_state = "connecting"
        self._live()
        def operation():
            capabilities = get_capabilities(host)
            session = CaptureSession(hostname, directory, number, target, mode, self._emit, port=capabilities["capture_port"])
            self.session = session
            return session.run(self.cancel)
        self._start("采集", operation)

    def _train(self):
        try:
            directory, target, _, _ = self._settings()
        except ValueError as error:
            self._error(str(error))
            return
        self._start("训练", lambda: train_dataset(directory, target, self.cancel, self._emit, require_v2=True))

    def _bootstrap(self):
        try:
            directory, _, host, _ = self._settings()
        except ValueError as error:
            self._error(str(error))
            return
        def operation():
            def confirm_legacy():
                try:
                    get_capabilities(host)
                except LegacyFirmwareError:
                    return
                raise ValueError("设备已经提供第二版采集支持；不会用内置模型覆盖当前模型。")
            confirm_legacy()
            run = make_run_dir(directory, "capture-support")
            firmware = prepare_capture_firmware(FIRMWARE_DIR, run / "firmware", self.cancel, self._emit)
            confirm_legacy()
            info = json.loads((firmware.parent / "firmware.json").read_text())
            result = upload_firmware(host, firmware, self.cancel, self._emit, expected_firmware_sha256=info["firmware_sha256"])
            result["support_update"] = True
            return result
        self._start("更新采集支持", operation)

    def _upload(self):
        try:
            directory, target, host, _ = self._settings()
            result_path, reason = current_model(directory, require_v2=True)
            if not result_path:
                raise ValueError(reason)
            problem = training_problem(directory, target, require_v2=True)
            if problem:
                raise ValueError(problem)
        except (ValueError, OSError) as error:
            self._error(str(error))
            return
        def operation():
            validate_training_result(result_path, directory)
            digest = hashlib.sha256(result_path.read_bytes()).hexdigest()
            run = make_run_dir(directory, "deployments")
            firmware = prepare_firmware(FIRMWARE_DIR, result_path, run / "firmware", self.cancel, self._emit)
            built = json.loads((firmware.parent / "firmware.json").read_text())
            def final_check():
                selected, reason = current_model(directory, require_v2=True)
                if selected != result_path:
                    raise ValueError(f"当前训练轮次已改变，已停止上传。{reason}")
                if hashlib.sha256(result_path.read_bytes()).hexdigest() != digest:
                    raise ValueError("训练结果或预处理配置已变化，请重新制作固件")
                current = validate_training_result(result_path, directory)
                if current["model_sha256"] != built.get("model_sha256"):
                    raise ValueError("当前模型与已编译固件不一致")
            final_check()
            return upload_firmware(host, firmware, self.cancel, self._emit, preflight=final_check,
                                   expected_firmware_sha256=built["firmware_sha256"])
        self._start("上传", operation)

    def _stop(self):
        if self.busy and not self.critical:
            self.cancel.set()
            self.phase.set("正在停止；已成功保存的样本会保留")
            self.stop_button.configure(state="disabled")

    def _poll(self):
        latest_frames = None
        for _ in range(500):
            try:
                event, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "frames":
                self.live_frames = payload["frames"]
                latest_frames = self.live_frames
            elif event == "preview":
                self.preview = payload["attempt"]
                if self.mode.get() == "手动" or not self.busy:
                    self.view_mode = "preview"
                    self._display_attempt(self.preview)
            elif event == "manual_state":
                self.manual_state = payload["state"]
                self._manual_buttons()
                if self.manual_state in ("ready", "recording") and self.busy == "采集" and self.mode.get() == "手动":
                    self.trace.wave.focus_set()
            elif event == "phase":
                self.phase.set(payload["message"])
            elif event == "feedback":
                kind = payload.get("kind", "info")
                self.feedback.set("上次结果：" + payload["message"])
                self.feedback_label.configure(style="Success.TLabel" if kind == "success" else "Error.TLabel" if kind == "error" else "Warning.TLabel")
                self._log(payload["message"])
                if self.sound_enabled.get():
                    self.sound.play(kind)
            elif event == "saved":
                self.statuses[payload["gesture"]] = GestureStatus(payload["count"])
                self.refresh()
            elif event == "progress":
                self.progressbar.stop()
                self.progressbar.configure(mode="determinate")
                self.progress.set(payload["value"])
            elif event == "critical":
                self._manual_buttons()
            elif event == "log":
                self._log(payload["message"])
            elif event in ("done", "failed"):
                name = self.busy
                self.busy, self.worker, self.session = None, None, None
                self.critical = False
                self.progressbar.stop()
                self.progressbar.configure(mode="determinate")
                if event == "failed":
                    if payload.get("cancelled"):
                        self.phase.set("任务已停止；已成功保存的内容保留，未完成轨迹请查看日志")
                    else:
                        self._error(payload["message"])
                elif name == "检查":
                    result = payload["result"]
                    self.connection_mode = result["mode"]
                    self.capability_status = result.get("capability_status", "unknown")
                    self.capabilities = result.get("capabilities")
                    self.connection.set("OTA 模式" if result["mode"] == "ota" else
                                        f"网页 {'✓' if result['web'] else '×'} · V2 数据 {'✓' if result.get('capture') else '暂不可用' if self.capabilities else '待升级/检查'}")
                    self.phase.set("第二版采集已就绪" if result.get("capture") else
                                   "已支持第二版，采集通道暂不可用，请查看详情" if self.capabilities else
                                   "旧固件尚不支持新版采集，请更新采集支持" if self.capability_status == "legacy" else
                                   "采集能力尚未确认，请回到正常模式重新检查")
                    self.feedback.set(result["details"])
                    self._log(result["details"]+"\n"+result.get("info", ""))
                elif name == "采集":
                    self.phase.set(f"采集已停止，已保存 {payload['result']} / {self.target.get()} 条" if self.cancel.is_set()
                                   else "本手势已达到目标，数据输出已停止")
                    self._history(self.selected)
                elif name == "训练":
                    self.phase.set("训练完成，模型与第二版预处理已绑定")
                elif name in ("上传", "更新采集支持"):
                    result = payload["result"]
                    self.capabilities = None
                    self.connection_mode = "unknown"
                    self.capability_status = "unknown"
                    self.connection.set("更新后请重新检查")
                    self.phase.set("固件上传成功 · 正常控制台已恢复" if result.get("reconnected") else "固件上传成功 · 正常启动待确认")
                    self.feedback.set("请重新点击魔杖检查，确认 V2 数据通道；之后再开始采集。" if name == "更新采集支持"
                                      else "识别效果待实测：进入 Web 控制台点击 IMU推理，再实际挥动。")
                    self._log(str(result))
                self.refresh()
                if self.closing:
                    self._destroy()
                    return
        if latest_frames is not None and self.view_mode == "live":
            self.trace.set_data(latest_frames)
            if latest_frames:
                span = (latest_frames[-1]["t_us"]-latest_frames[0]["t_us"])/1e6
                self.trace_meta.set(f"实时 · 显示最近 {span:.2f} 秒 / {len(latest_frames)} 帧 · 录制与显示独立")
        self.root.after(50, self._poll)

    def _log(self, message):
        text = f"[{dt.datetime.now():%H:%M:%S}] {message}\n"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text)
        if int(self.log_text.index("end-1c").split(".")[0]) > 1500:
            self.log_text.delete("1.0", "300.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        if self.session_log:
            try:
                with self.session_log.open("a", encoding="utf-8") as stream:
                    stream.write(text)
            except OSError:
                self.log_button.configure(text="▸ 日志写入失败，查看详情")

    def _error(self, message):
        self.phase.set("操作未完成")
        self.feedback.set(message)
        self.feedback_label.configure(style="Error.TLabel")
        self._log(message)
        self.log_button.configure(text="▸ 出现错误，查看日志")

    def _toggle_log(self):
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_frame.grid(row=4, column=0, sticky="ew", pady=(6, 0))
            self.log_button.configure(text="▾ 收起日志")
            self.root.geometry(f"{self.root.winfo_width()}x{min(self.root.winfo_screenheight()-70, 1000)}")
        else:
            self.log_frame.grid_remove()
            self.log_button.configure(text="▸ 详细日志")
            self.root.geometry(f"{self.root.winfo_width()}x900")

    def _close(self):
        if self.critical:
            self.feedback.set("固件正在写入，请等待结果后关闭窗口。")
            return
        if self.busy:
            self.closing = True
            self._stop()
        else:
            self._destroy()

    def _destroy(self):
        self.progressbar.stop()
        # Cancel timers here, but let each widget unregister its own Python
        # commands on destruction. root.after_cancel would delete a child
        # preview's command twice if the window closed during playback.
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.tk.call("after", "cancel", callback)
        self.sound.close()
        self.root.destroy()


def _observe_windows_acceptance(app):
    # The hosted test drives the real widgets with Tk pointer events. Message
    # injection at Win32 level would depend on the runner's physical mouse state.
    import os
    from app_paths import BUNDLE, app_data
    from workflow import atomic_json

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


def main():
    from control_center import GestureApp as CurrentGestureApp
    root = tk.Tk()
    app = CurrentGestureApp(root)
    _observe_windows_acceptance(app)
    root.mainloop()


if __name__ == "__main__":
    main()
