"""Capture, review and computer trial controls for the training page."""
from __future__ import annotations

import json
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from console.app.tasks import pending
from console.capture.gestures import GESTURES
from console.storage import gesture_dataset as data
from console.storage.legacy_dataset import is_v2, load_attempts as load_v2_attempts
from console.models.model_package import validate_model_package
from console.capture.smooth_preprocessing import validate_seconds
from console.ui.components.trace_view import StableTraceView
from console.storage.legacy_traces import legacy_attempts
from console.storage.paths import BUNDLE, DATA_ROOT

from datetime import datetime
import queue
from urllib.parse import urlsplit

from console.app.tasks import start_capture_job
from console.storage.paths import DEFAULT_ORIGINAL_DIR, round_directory
from console.ui.components.capture_keys import CaptureKeys
from console.ui.components.controls import enable
from console.ui.components.gesture_reference import GUIDE_REGIONS, GUIDE_TEXT
from console.ui.components.sound import FeedbackSound
from console.ui.dialogs.common import choose_directory
from console.ui.pages.template_practice import TEMPLATE_TAB

DEFAULT_DIRECTORY = DATA_ROOT / "train-v3-smooth"


class TrainingCapture:
    def _initialize_training(self, root, directory):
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
        self.refresh_timer = None
        self.live_frames = []
        self.view_mode = "live"
        self.attempts = []
        self.attempt_index = -1
        self.manual_state = "connecting"
        self.capture_command_pending = None
        self.begin_on_connect = False
        self.next_capture_gesture = None
        self.preview = None
        self.displayed_attempt_id = None
        self.host = tk.StringVar(value="192.168.4.1")
        self.directory = tk.StringVar(value=str(directory))
        self.target = tk.StringVar(value="5")
        self.mode = tk.StringVar(value="手动")
        self.sound_enabled = tk.BooleanVar(value=True)
        self.connection = tk.StringVar(value="尚未检查")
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
        self.seconds = tk.StringVar(root, value="3.0")
        self.duration_status = tk.StringVar(root, value="本轮最长 3 秒 · 设备当前识别上限待检查")
        self.show_raw = tk.BooleanVar(root, value=False)
        self.last_trial = None
        self.diagnostic_path = None
        self.pending_action = None
        self.feedback_source = None
        self.live_filtered = []
        self.live_initial = None

    def _bind_training(self):
        self._load_guide()
        self._select(0)
        self.target.trace_add("write", self._schedule_refresh)
        self.directory.trace_add("write", self._directory_changed)
        self.mode.trace_add("write", self._schedule_refresh)
        self.seconds.trace_add("write", self._schedule_refresh)
        self.root.bind("<FocusIn>", self._focus_refresh, add=True)
        self.capture_keys = CaptureKeys(self.training_shell.master, self._capture_key_button, (
            self.begin_button, self.end_button, self.save_button, self.discard_button, self.retry_button,
            self.cancel_recording_button, self.stop_button, self.trial_button,
            self.previous_gesture, self.next_gesture, *self.capture_buttons, *self.recollect_buttons,
            *self.template_practice.motion_buttons,
        ))
        self.notebook.bind("<<NotebookTabChanged>>", self._focus_capture_page, add=True)
        self.root.after(50, self._poll)

    def _build_training_widgets(self, parent):
        shell = ttk.Frame(parent, padding=(10, 3))
        shell.pack(fill="both", expand=True)
        self.training_shell = shell
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(2, weight=1)
        self._layout_round_settings(shell)
        body = ttk.Frame(shell)
        self.training_body = body
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        self._layout_gesture_rows(body)
        self._layout_training_trace(body)
        self._layout_training_actions(shell)

    def _layout_round_settings(self, shell):
        settings = ttk.Frame(shell)
        settings.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        settings.columnconfigure(1, weight=1)

        self.migrate_button = ttk.Button(settings, text="旧数据转换…", command=self._migrate)
        self.migrate_button.grid(row=0, column=2)
        ttk.Label(settings, text="手势秒数").grid(row=0, column=5, padx=6)
        self.seconds_entry = ttk.Spinbox(settings, from_=1, to=5, increment=.5,
                                         textvariable=self.seconds, width=5)
        self.seconds_entry.grid(row=0, column=6, padx=6)
        ttk.Label(settings, text="手势目录").grid(row=1, column=0, pady=(8, 0))
        self.dir_entry = ttk.Entry(settings, textvariable=self.directory)
        self.dir_entry.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(8, 0))
        self.browse_button = ttk.Button(settings, text="浏览…", command=self._browse)
        self.browse_button.grid(row=1, column=2, pady=(8, 0), padx=(0, 8))
        self.refresh_button = ttk.Button(settings, text="刷新", command=self._check_round_now)
        self.refresh_button.grid(row=1, column=3, pady=(8, 0))
        ttk.Label(settings, text="每类次数").grid(row=1, column=4, padx=(12, 5), pady=(8, 0))
        self.spin = ttk.Spinbox(settings, from_=1, to=1000000, width=5, textvariable=self.target)
        self.spin.grid(row=1, column=5, pady=(8, 0))
        ttk.Label(settings, text="采集方式").grid(row=1, column=6, padx=(14, 5), pady=(8, 0))
        self.mode_combo = ttk.Combobox(settings, textvariable=self.mode, values=("手动", "自动"), state="readonly", width=7)
        self.mode_combo.grid(row=1, column=7, pady=(8, 0))
        self.settings_controls = [self.dir_entry, self.browse_button, self.refresh_button, self.spin, self.mode_combo,
                                  self.seconds_entry, self.migrate_button]

    def _layout_gesture_rows(self, body):
        left = ttk.Frame(body, padding=(10, 10), style="Card.TFrame")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)
        ttk.Label(left, text="13 个手势 · 未采类使用原版数据", style="Section.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 7))
        self.rows_canvas = tk.Canvas(left, width=424, height=410, background="white", highlightthickness=0)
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
        style = ttk.Style(self.root)
        style.configure("Capture.TButton", padding=(5, 0), font=("Noto Sans CJK SC", 9))
        style.configure("Trace.TButton", padding=(5, 0), font=("Noto Sans CJK SC", 9))
        style.configure("Retake.TButton", padding=(5, 0), font=("Noto Sans CJK SC", 9), background="#ffedd5", foreground="#9a3412")
        self.recollect_buttons = []
        self.row_labels, self.row_counts, self.capture_buttons, self.trace_buttons = [], [], [], []
        for i, name in enumerate(GESTURES):
            label = ttk.Label(rows, text=f"{i:>2} {name}", style="Card.TLabel", width=14, padding=(3, 2))
            label.grid(row=i, column=0, sticky="ew")
            label.bind("<Button-1>", lambda _event, n=i: self._select(n))
            count = ttk.Label(rows, text="× 0/5", width=11, anchor="e", style="CardMuted.TLabel")
            count.grid(row=i, column=1, padx=(0, 6))
            capture = ttk.Button(rows, text="采集", width=5, style="Capture.TButton", command=lambda n=i: self._capture(n))
            capture.grid(row=i, column=2, padx=(0, 5))
            trace = ttk.Button(rows, text="当前轨迹", width=8, style="Trace.TButton", command=lambda n=i: self._history(n))
            trace.grid(row=i, column=4)
            recollect = ttk.Button(rows, text="重新采集", width=8, style="Retake.TButton",
                                   command=lambda n=i: self._recollect(n))
            recollect.grid(row=i, column=3, padx=(0, 5))
            self.recollect_buttons.append(recollect)
            for widget in (label, count, capture, trace):
                widget.bind("<Button-4>", lambda _event: self.rows_canvas.yview_scroll(-1, "units"))
                widget.bind("<Button-5>", lambda _event: self.rows_canvas.yview_scroll(1, "units"))
            self.row_labels.append(label)
            self.row_counts.append(count)
            self.capture_buttons.append(capture)
            self.trace_buttons.append(trace)
        ttk.Label(left, text="蓝：采集中  绿：已保存\n橙：待确认  红：数据错误", style="CardMuted.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        archive = ttk.Frame(left, style="Card.TFrame")
        archive.grid(row=3, column=0, columnspan=2, sticky="w", pady=8)
        self.restore_button = ttk.Button(archive, text="撤销本类重采", command=self._restore)
        self.restore_button.pack(side="left", padx=(0, 5))
        self.archive_button = ttk.Button(archive, text="归档轨迹", command=self._archive_history)
        self.archive_button.pack(side="left")
        self.recover_button = ttk.Button(archive, text="恢复中断操作", command=self._recover)
        self.recover_button.pack(side="left", padx=(5, 0))
        self.gesture_navigation = ttk.Frame(left, style="Card.TFrame")
        self.gesture_navigation.grid(row=4, column=0, columnspan=2, sticky="w")
        self.previous_gesture = ttk.Button(self.gesture_navigation, text="上个手势", command=lambda: self._change_gesture(-1))
        self.previous_gesture.grid(row=0, column=0, padx=(0, 6))
        self.next_gesture = ttk.Button(self.gesture_navigation, text="下个手势", command=lambda: self._change_gesture(1))
        self.next_gesture.grid(row=0, column=1)

    def _layout_training_trace(self, body):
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
        ttk.Checkbutton(right_heading, text="原始信号对照", variable=self.show_raw,
                        command=self._raw_toggle).pack(side="right", padx=8)
        self.trace = StableTraceView(right)
        self.trace.wave.configure(height=245)
        self.trace.wave.bind("<Button-1>", lambda _event: self.trace.wave.focus_set(), add=True)
        self.trace.path.configure(height=245)
        self.trace.grid(row=3, column=0, sticky="nsew")
        ttk.Label(right, textvariable=self.trace_meta, style="CardMuted.TLabel", wraplength=730).grid(row=4, column=0, sticky="w", pady=(6, 4))
        count_row = ttk.Frame(right, style="Card.TFrame")
        count_row.grid(row=5, column=0, sticky="ew")
        ttk.Label(count_row, textvariable=self.counter, style="Count.TLabel").pack(side="left")
        ttk.Checkbutton(count_row, text="提示音", variable=self.sound_enabled).pack(side="right")
        self.phase_label = ttk.Label(right, textvariable=self.phase, style="Phase.TLabel", wraplength=480)
        self.phase_label.grid(row=6, column=0, sticky="w", pady=(2, 4))
        self.feedback_label = ttk.Label(right, textvariable=self.feedback, style="CardMuted.TLabel", wraplength=475)
        self.feedback_label.grid(row=7, column=0, sticky="ew", pady=(0, 7))
        controls = ttk.Frame(right, style="Card.TFrame")
        controls.grid(row=8, column=0, sticky="ew")
        primary = ttk.Frame(controls, style="Card.TFrame")
        primary.grid(row=0, column=0, sticky="w")
        secondary = ttk.Frame(controls, style="Card.TFrame")
        secondary.grid(row=1, column=0, sticky="w", pady=(7, 0))
        self.begin_button = ttk.Button(primary, text="开始本次", style="Primary.TButton", command=self._begin_capture)
        self.end_button = ttk.Button(primary, text="结束本次", command=lambda: self._manual("end"))
        self.save_button = ttk.Button(primary, text="采纳本次", style="Save.TButton", command=lambda: self._manual("save"))
        self.retry_button = ttk.Button(primary, text="重录", style="Retry.TButton", command=self._retry_capture)
        for i, button in enumerate((self.begin_button, self.end_button, self.save_button, self.retry_button)):
            button.grid(row=0, column=i, padx=(0, 6))
        self.discard_button = ttk.Button(secondary, text="放弃本次", command=lambda: self._manual("retry"))
        self.discard_button.grid(row=0, column=0, padx=(0, 6))
        self.cancel_recording_button = ttk.Button(secondary, text="取消本次", command=lambda: self._manual("cancel"))
        self.cancel_recording_button.grid(row=0, column=1, padx=(0, 6))
        self.stop_button = ttk.Button(secondary, text="停止采集", command=self._stop_motion)
        self.stop_button.grid(row=0, column=2)
        self.promote_button = ttk.Button(primary, text="加入补采样本", style="Save.TButton", command=self._promote)
        self.promote_button.grid(row=0, column=4, sticky="w")
        self.trial_info = tk.StringVar(value="试练在电脑上运行，不执行手势绑定。")
        self.trial_info_label = ttk.Label(secondary, textvariable=self.trial_info, style="CardMuted.TLabel", wraplength=320)
        self.trial_info_label.grid(row=0, column=3, sticky="w", padx=(6, 0))

    def _layout_training_actions(self, shell):
        bottom = ttk.Frame(shell)
        bottom.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        bottom.columnconfigure(2, weight=1)
        ttk.Label(bottom, textvariable=self.total).grid(row=0, column=0, columnspan=3, sticky="w")
        self.progressbar = ttk.Progressbar(bottom, variable=self.progress, maximum=100)
        self.progressbar.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(5, 7))
        self.train_button = ttk.Button(bottom, text="开始训练", style="Primary.TButton", command=self._train)
        self.train_button.grid(row=2, column=0, padx=(0, 8))
        self.upload_button = ttk.Button(bottom, text="上传本轮模型…" if BUNDLE else "前往安装模型", command=self._upload_model)
        self.upload_button.grid(row=2, column=1, padx=(0, 10))
        self.trial_button = ttk.Button(bottom, text="进入电脑试练", style="Primary.TButton", command=self._trial)
        self.trial_button.grid(row=2, column=2, sticky="w", padx=(0, 8))
        self.actual_template_example = ttk.Button(
            bottom, text="实际模板匹配样例", command=self._actual_template_example
        )
        self.actual_template_example.grid(row=6, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.actual_template_example.grid_remove()
        self.model_choice = ttk.Button(bottom, text="选择诊断模型…", command=self._choose_model)
        self.model_choice.grid(row=2, column=2, sticky="e", padx=(0, 5))
        ttk.Label(bottom, textvariable=self.model, style="Muted.TLabel", wraplength=760).grid(row=3, column=0, columnspan=3, sticky="w")
        ttk.Label(bottom, textvariable=self.readiness, style="Muted.TLabel", wraplength=1150).grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.log_button = ttk.Button(bottom, text="▸ 详细日志", command=self._toggle_log)
        self.log_button.grid(row=5, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.log_frame = ttk.Frame(shell)
        self.log_text = tk.Text(self.log_frame, height=6, wrap="word", state="disabled", relief="flat",
                                background="#eaf0f6", foreground="#26364b", font=("Noto Sans CJK SC", 9))
        log_scroll = ttk.Scrollbar(self.log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")
        self.log_visible = False

    def _refresh_training(self):
        self.refresh_timer = None
        try:
            directory, target, _, _ = self._settings()
            seconds = self._duration()
            live = self.busy in ("采集", "试练")
            if not live:
                self.statuses, problem, current, diagnostic_info = self._round_snapshot(directory, target, seconds)
            for i, status in self.statuses.items():
                active = live and i == self.selected
                recollect = getattr(status, "recollect", False)
                text = f"个人 {status.count}/{target}" if status.count else "待重采" if recollect else "默认补齐"
                if status.error:
                    text = "数据需检查"
                style = "Error.TLabel" if status.error else "Selected.TLabel" if active else "Warning.TLabel" if recollect or 0 < status.count < target else "Success.TLabel" if status.count else "CardMuted.TLabel"
                self.row_counts[i].configure(text=text, style=style)
                self.capture_buttons[i].configure(text="采集中" if active else "已完成" if status.count >= target else "采集",
                    state="disabled" if self.busy or status.error or not self.capabilities or status.count >= target else "normal")
                self.recollect_buttons[i].configure(state="disabled" if self.busy or status.error or not self.capabilities or not status.count else "normal")
                self.trace_buttons[i].configure(state="normal" if not self.busy or active else "disabled")
            count = sum(s.count for s in self.statuses.values())
            personal = sum(s.count > 0 for s in self.statuses.values())
            defaults = sum(not s.count and not s.error and not getattr(s, "recollect", False) for s in self.statuses.values())
            self.total.set(f"个人采集 {personal} 类 / {count} 条 · 未采 {defaults} 类使用项目原版数据 · 仍输出 13 类")
            if not self.busy:
                self.progress.set(100 * sum(min(s.count, target) for s in self.statuses.values()) / (13*target))
            if live:
                problem = "采集和试练记录仅在确认保存后加入训练。"
            else:
                self.result_path, model_text = current
                self.model.set(model_text)
            self._training_readiness(problem)
            self.upload_button.configure(state="normal" if not self.busy and self.result_path else "disabled")
            diagnostic, _ = diagnostic_info if not live else (self.diagnostic_path, "")
            model_available = self.diagnostic_path or diagnostic or getattr(self.device_access, "demo_trial", False)
            enable(self.trial_button, not self.busy and self.capabilities and model_available,
                   "请先结束当前任务" if self.busy else "请先检查魔杖的采集通道" if not self.capabilities
                   else "请先训练模型，或选择完整历史模型")
            self.restore_button.configure(state="disabled" if self.busy else "normal")
            self.archive_button.configure(state="disabled" if self.busy else "normal")
            self.recover_button.configure(state="disabled" if self.busy else "normal")
            device = self.capabilities or {}
            if device.get("model_preprocess") == "legacy100-v1":
                text = "内置模型沿用原时长；个人模型上传后采用所选上限"
            elif self.simulated and self.checked_session and self.checked_session.firmware == "web_only":
                text = "模拟旧固件固定 3 秒 · 无独立采集和全局时长设置"
            elif device:
                actual = device.get("inference_max_motion_ms", device.get("max_motion_ms", 3000))/1000
                text = f"设备识别上限 {actual:g} 秒" + (" · 待更新" if actual != seconds else "")
            else:
                text = "设备识别上限待检查"
            self.duration_status.set(f"本轮最长 {seconds:g} 秒 · {text}")
        except (ValueError, OSError, RuntimeError) as error:
            self._training_readiness(str(error))
            for button in [self.upload_button, self.trial_button, *self.capture_buttons, *self.recollect_buttons]:
                button.configure(state="disabled")
        for control in self.settings_controls:
            control.configure(state="disabled" if self.busy else "readonly" if control is self.mode_combo else "normal")
        demo_trial = getattr(self.device_access, "demo_trial", False)
        self._show_field(self.actual_template_example, demo_trial and self.train_section.get() == "识别试练")
        self.actual_template_example.configure(state="disabled" if self.busy else "normal")
        self.model_choice.configure(state="disabled" if self.busy or demo_trial else "normal")
        self.model_choice.disabled_reason = "模拟试练使用预设分类结果。" if demo_trial else ""
        self._update_counter()
        self._manual_buttons()

    def _training_readiness(self, problem):
        simulated_training = self.simulated and self.train_section.get() == "模型训练"
        note = "模拟场景暂不运行旧模型训练，请切换实机模式。\n" if simulated_training else ""
        self.readiness.set(note + (problem or "样本核对通过 · 13 类已覆盖，未采类使用原版数据"))
        self.train_button.configure(state="disabled" if problem or self.simulated else "normal")
        self.train_button.disabled_reason = problem or ""

    def _manual_buttons(self):
        capture_page = self.train_section.get() == "手势采集"
        trial_page = self.train_section.get() == "识别试练"
        capture = capture_page and self.busy == "采集"
        trial = trial_page and self.busy == "试练"
        stoppable = (capture or trial) and not self.critical and not self.cancel.is_set()
        manual = capture and self.mode.get() == "手动"
        active = (stoppable and self.session is not None and not self.capture_command_pending
                  and (manual or trial))
        ready = active and self.manual_state == "ready"
        recording = active and self.manual_state == "recording"
        preview = active and self.manual_state == "preview"
        begin = ready or (capture_page and self._can_start_capture())
        savable = (preview and capture_page and self.busy == "采集" and self.preview is not None
                   and self.preview.get("status") == "preview" and not self.preview.get("invalid_reasons")
                   and self.view_mode == "preview" and self.displayed_attempt_id == self.preview.get("id"))
        navigate = capture_page and (not self.busy or manual and ready)
        stop_label = "停止试练" if trial_page else "停止采集"
        if (capture or trial) and self.critical:
            stop_label = "写入中，请等待"
        actions = (
            (self.begin_button, begin, "开始本次", "Space"),
            (self.end_button, recording, "结束本次", "Space"),
            (self.save_button, savable, "采纳本次", "A"),
            (self.discard_button, preview and capture_page, "放弃本次", "D"),
            (self.retry_button, preview, "重录", "R"),
            (self.cancel_recording_button, recording and capture, "取消本次", "Esc"),
            (self.previous_gesture, navigate, "上个手势", "Q"),
            (self.next_gesture, navigate, "下个手势", "E"),
            (self.stop_button, stoppable, stop_label,
             "Esc" if self._capture_key_button("escape") is self.stop_button else ""),
        )
        for button, enabled, label, key in actions:
            state = "normal" if enabled else "disabled"
            caption = f"{label} [{key}]" if enabled and key else label
            if button.cget("text") != caption or str(button.cget("state")) != state:
                button.configure(state=state, text=caption)
        if hasattr(self, "promote_button"):
            enable(self.promote_button, self.last_trial and (not self.busy or trial and preview)
                   and self.displayed_attempt_id == self.last_trial.get("id"))

    def _can_start_capture(self):
        return (not self.busy and not self.critical and not self.closing and self.mode.get() == "手动"
                and self.background not in self.ROUND_FILE_JOBS
                and not (self.background == "训练" and not self.snapshot_ready)
                and not (self._finder or self._device_job_active or self._view_thread is not None or self.wizard_running)
                and self.capture_buttons[self.selected].instate(("!disabled",)))

    def _capture_key_button(self, key):
        section = self.train_section.get()
        if section == TEMPLATE_TAB:
            return self.template_practice.key_button(key)
        if section not in ("手势采集", "识别试练"):
            return None
        shared = {
            "space": self.end_button if self.busy and self.manual_state == "recording" else self.begin_button,
            "r": self.retry_button,
            "escape": self.stop_button,
        }
        if section == "识别试练":
            return shared.get(key)
        if self.busy == "采集" and self.mode.get() == "手动":
            if self.manual_state == "recording":
                shared["escape"] = self.cancel_recording_button
            elif self.manual_state == "preview":
                shared["escape"] = None  # Keep the preview available for A, D or R.
        return {
            **shared,
            "a": self.save_button,
            "d": self.discard_button,
            "q": self.previous_gesture,
            "e": self.next_gesture,
        }[key]

    def _focus_capture_page(self, _event=None):
        if (self.train_section.get() == "模型训练" or not self.training_shell.winfo_ismapped()
                or self.root.grab_current() is not None):
            return
        focus = self.root.focus_get()
        if focus and focus.winfo_toplevel() == self.root:
            if focus in (self.root, self.notebook, *self.nav_buttons.values(), *self.train_tabs) or not focus.winfo_ismapped():
                if self.train_section.get() == TEMPLATE_TAB:
                    self.template_practice.focus_set()
                else:
                    self._focus_motion_controls()

    def _focus_motion_controls(self):
        focus = self.root.focus_get()
        if (self.training_shell.winfo_ismapped() and self.root.grab_current() is None
                and focus and focus.winfo_toplevel() == self.root):
            # The wave canvas can shrink out of view on short windows.
            self.training_shell.focus_set()

    def _begin_capture(self):
        if self.busy:
            self._manual("begin")
        elif self._can_start_capture():
            self._capture(self.selected)
            self.begin_on_connect = self.busy == "采集"

    def _retry_capture(self):
        self._manual("retake" if self.busy == "采集" else "retry")

    def _change_gesture(self, delta):
        number = (self.selected + delta) % len(GESTURES)
        if not self.busy:
            self._select(number)
        elif self.busy == "采集" and self.manual_state == "ready":
            self.next_capture_gesture = number
            self._stop()

    def _duration(self):
        return validate_seconds(self.seconds.get())

    def _live(self):
        if self.manual_state == "preview" and self.busy == "试练" and self.last_trial:
            self._display_trial(self.last_trial); return
        if self.manual_state == "preview" and self.busy == "采集" and self.preview:
            self.view_mode = "preview"
            self._display_attempt(self.preview); return
        self.view_mode = "live"
        self.displayed_attempt_id = None
        self.trace.set_data(self.live_frames, filtered_frames=self.live_filtered or None,
                            initial_state=self.live_initial, live=True)

    def _show_trial_result(self, record):
        self.feedback_source = "result"
        self.last_trial = record
        self.displayed_attempt_id, self.view_mode = record.get("id"), "preview"
        intent = record.get("intent", {})
        frames = intent.get("frames", [])
        ranges = []
        if frames:
            ranges.append({"label": "用户意图", "start_us": frames[0]["t_us"], "end_us": frames[-1]["t_us"], "color": "#dbeafe"})
        all_frames = {StableTraceView._key(f): f for f in frames+record.get("post_context", {}).get("frames", [])}
        texts = []
        for index, candidate in enumerate(record.get("candidates", []), 1):
            raw = candidate.get("frames", [])
            for frame in raw:
                all_frames[StableTraceView._key(frame)] = frame
            if raw:
                ranges.append({"label": f"自动段 {index}", "start_us": raw[0]["t_us"], "end_us": raw[-1]["t_us"], "color": "#ffedd5"})
                a, b = candidate.get("used_start"), candidate.get("used_end")
                if type(a) is int and type(b) is int and 0 <= a <= b < len(raw):
                    ranges.append({"label": f"模型输入 {index}", "start_us": raw[a]["t_us"], "end_us": raw[b]["t_us"], "color": "#dcfce7"})
            texts.append(f"自动段 {index}："+self._classification_text(candidate.get("classification")))
        ordered = record.get("plot_frames") or sorted(all_frames.values(), key=lambda f: f["t_us"])
        # Use model-provided filtered data when present; no mixing V2 and V3 inputs.
        model_v2 = record.get("model", {}).get("preprocess_id") == "resample100-v2"
        filtered = record.get("plot_filtered_frames") or (ordered if model_v2 else None)
        seed = intent.get("initial_state") if ordered == frames else record.get("initial_state")
        self.trace.set_data(ordered, filtered_frames=filtered, initial_state=seed, ranges=ranges)
        automatic = record.get("automatic", {})
        status = automatic.get("status", record.get("status", ""))
        single_classification = (record.get("candidates") or [{}])[0].get("classification") or {}
        single_label = ("正确触发模拟" if automatic.get("success") else "错误触发模拟"
                        if single_classification.get("accepted", single_classification.get("would_trigger"))
                        else "未触发 · 分类分数不足")
        label = {"none": "未完成自动截取", "multiple": "检测到多个自动片段", "invalid": "数据异常", "cancelled": "已取消",
                 "single": single_label}.get(status, status)
        if record.get("diagnostic_error"):
            label = "电脑诊断未完成，请查看详情"
        if record.get("model", {}).get("simulated"):
            label = "模拟试练 · 预设演示 · " + label
        self.phase.set(label)
        self.feedback_label.configure(style="Success.TLabel" if automatic.get("success") else "Error.TLabel"
                                      if label == "错误触发模拟" or status == "invalid" else "Warning.TLabel")
        manual = record.get("manual_diagnostic")
        if manual:
            texts.append("手动窗口诊断（不计自动成功）：" + (manual["error"] if manual.get("error")
                         else self._classification_text(manual.get("classification", manual))))
        self._log("试练完整结果：\n" + ("\n".join(texts) or record.get("reason", "没有已完成的自动片段")))
        display_texts = texts if len(texts) <= 4 else texts[:3]+[f"另有 {len(texts)-3} 项结果，请展开详细日志查看全部；本轮不计完整成功。"]
        self.feedback.set("\n".join(display_texts) or record.get("reason", "没有已完成的自动片段"))
        self.trace_meta.set(f"目标 {record.get('expected_gesture')} · 用户窗口 {intent.get('duration_ms', 0)/1000:.2f} 秒 · "
                            + record.get("model", {}).get("preprocess_id", "") + " · 电脑模拟，不执行功能绑定")
        from console.inference.trial import summarize_trials
        info = record.get("model", {})
        summary = summarize_trials(self._settings()[0], bundle_hash=info.get("bundle_hash"), max_seconds=info.get("max_seconds"))
        matching = next((g for g in summary["groups"] if g["model"].get("preprocess_hash") == info.get("preprocess_hash")), None)
        if matching and not info.get("simulated"):
            counts = matching["counts"]
            self.trace_meta.set(self.trace_meta.get() + f"\n同模型策略有效试练 {matching['valid_trials']} 次：正确 {counts['correct']}、错认 {counts['wrong']}、拒识 {counts['rejected']}、未截取 {counts['no_segment']}、多段 {counts['multiple']}；数据异常 {counts['invalid']}，取消 {counts['cancelled']}")
        self._manual_buttons()

    @staticmethod
    def _classification_text(classification):
        if not classification:
            return "无分类结果"
        prediction = classification.get("prediction", classification.get("predicted_class"))
        score = classification.get("score", classification.get("max_probability"))
        if prediction is None:
            return str(classification)
        label = GESTURES[prediction] if type(prediction) is int and 0 <= prediction < 13 else str(prediction)
        text = f"{prediction} · {label}" + (f"，分数 {score:.3f}" if isinstance(score, (float, int)) else "")
        text += "，达到触发条件" if classification.get("accepted") else "，未达到触发条件"
        top2 = classification.get("top2", [])
        if len(top2) >= 2:
            second = top2[1]
            index = second.get("class")
            name = GESTURES[index] if type(index) is int and 0 <= index < 13 else str(index)
            text += f"；第二候选 {name} {second.get('score', 0):.3f}"
        return text

    def _display_attempt(self, attempt):
        self.feedback_source = "result"
        if attempt.get("display_trial") or "intent" in attempt:
            self._display_trial(attempt); return
        self.displayed_attempt_id = attempt.get("id")
        frames = attempt.get("frames", [])
        filtered = frames if attempt.get("display_v2") or attempt.get("time_estimated") else attempt.get("filtered_frames")
        self.trace.set_data(frames, used_range=(attempt.get("used_start"), attempt.get("used_end")),
                            estimated=attempt.get("time_estimated", False), filtered_frames=filtered,
                            initial_state=attempt.get("initial_state"))
        duration = (frames[-1]["t_us"]-frames[0]["t_us"])/1e6 if len(frames)>1 else 0
        mode = {"manual": "手动录制", "auto": "自动录制", "legacy": "历史诊断"}.get(attempt.get("mode"), "录制记录")
        status = {"saved": "已保存", "preview": "待确认", "rejected": "未收录", "interrupted": "已中断", "cancelled": "已取消", "legacy": "仅供诊断"}.get(attempt.get("status"), "记录")
        self.trace_meta.set(f"{mode} · {status} · {duration:.2f} 秒 / {len(frames)} 帧\n"
                            + ("第二版原始信号；可转换后使用新版防抖。" if attempt.get("display_v2") else attempt.get("reason", "")))
        self._manual_buttons()

    def _error(self, message):
        self.feedback_source = "result"
        self.phase.set("操作未完成")
        self.feedback.set(message)
        self.feedback_label.configure(style="Error.TLabel")
        self._log(message)
        self.log_button.configure(text="▸ 出现错误，查看日志")

    def _manual(self, command):
        if self.session is None or self.busy not in ("采集", "试练"):
            return
        button = {
            "begin": self.begin_button, "end": self.end_button, "save": self.save_button,
            "retry": self.discard_button if self.busy == "采集" else self.retry_button,
            "retake": self.retry_button, "cancel": self.cancel_recording_button,
        }[command]
        if button.instate(("disabled",)):
            return
        if self.root.focus_get() is button:
            self._focus_motion_controls()
        if self.busy == "采集":
            self.capture_command_pending = command
            if command == "save":
                self.critical = True
            self._manual_buttons()
        elif command in ("begin", "retry"):
            self.view_mode = "live"
            self.displayed_attempt_id = None
            self.trace.reset_view()
        self.session.command(command)

    def _capture(self, number, recollect=False):
        try:
            directory, target, host, hostname = self._settings()
            seconds = self._duration()
            if not self.capabilities:
                raise ValueError("请先检查独立采集通道")
            if is_v2(directory):
                raise ValueError("这是第二版目录，请先使用“旧数据转换”，保留原目录")
        except (ValueError, OSError) as error:
            self._error(str(error)); return
        self._select(number)
        self.feedback_source = None
        self.live_frames, self.live_filtered, self.preview = [], [], None
        self.view_mode, self.manual_state = "live", "connecting"
        self.trace.reset_view()
        self._focus_motion_controls()
        mode = "manual" if self.mode.get() == "手动" else "auto"
        expected_id = self.capabilities.get("device_id")
        access, lifetime = self.device_access, self.connection_epoch.lifetime

        def work(cancel, emit):
            session = access.prepare_capture(
                host, hostname, directory, number, target, mode, seconds, expected_id, cancel, emit,
                recollect=recollect, lifetime=lifetime,
            )
            emit("session", session=session)
            return session.run(cancel)

        self._start("采集", work, with_events=True)

    def _history(self, number):
        self._select(number)
        try:
            directory = self._settings()[0]
            if data.is_v3(directory):
                records = data.load_attempts(directory, number)
            elif is_v2(directory):
                records = load_v2_attempts(directory, number)
                for record in records:
                    record["display_v2"] = True
            else:
                records = legacy_attempts(directory, number)
            for path in sorted((directory/".gesture-trainer/trials").glob("*.json")):
                trial = json.loads(path.read_text())
                if trial.get("expected_gesture") == number:
                    records.append({**trial, "display_trial": True})
            self.attempts = sorted(records, key=lambda a: a.get("created_at", a.get("id", "")))
            self._list_history()
        except (ValueError, OSError, RuntimeError) as error:
            self._error(str(error))

    def _list_history(self):
        self.trace_choice.configure(values=[("试练 · " if a.get("display_trial") else "归档 · " if a.get("archive_id") else "")
                                           + self._attempt_label(a, i) for i, a in enumerate(self.attempts)])
        if self.attempts:
            self._show_attempt(len(self.attempts)-1)
        else:
            self.view_mode = "history"
            self.trace.set_data([])
            self.trace_meta.set("当前手势没有相应记录")

    def _migrate(self):
        try:
            source = self._settings()[0]
            seconds = self._duration()
        except ValueError as error:
            self._error(str(error)); return
        if not is_v2(source):
            chosen = self._choose_training_directory("选择要转换的第二版数据目录")
            if not chosen:
                return
            try:
                source = self.session_path(chosen)
            except ValueError as error:
                self._error(str(error))
                return
        parent = self.storage if self.simulated else (DATA_ROOT if BUNDLE else source.parent)
        destination = parent / (source.name + "-smooth-v3-" + datetime.now().strftime("%m%d-%H%M%S"))

        def work(cancel, emit):
            data.migrate_v2(source, destination, max_seconds=seconds, cancel=cancel, emit=emit)
            return str(destination)

        self._start("旧数据转换", work, with_events=True)

    def _restore(self):
        try:
            directory, _, _, _ = self._settings()
        except ValueError as error:
            self._error(str(error)); return
        number = self.selected
        self._start("恢复归档", lambda: data.restore_gesture(directory, number))

    def _archive_history(self):
        try:
            self.attempts = data.load_archived_attempts(self._settings()[0], self.selected)
            self._list_history()
        except (ValueError, OSError, RuntimeError) as error:
            self._error(str(error))

    def _recover(self):
        try:
            directory = self._settings()[0]
        except ValueError as error:
            self._error(str(error)); return
        self._start("恢复中断操作", lambda: data.recover_dataset(directory))

    def _trial(self):
        try:
            directory, _, host, hostname = self._settings()
            seconds = self._duration()
            selected = self.diagnostic_path
        except (ValueError, OSError, RuntimeError) as error:
            self._error(str(error))
            return
        number = self.selected
        self.last_trial, self.preview = None, None
        self.view_mode, self.manual_state = "live", "connecting"
        self.trace.reset_view()
        expected_id = (self.capabilities or {}).get("device_id")
        self.trial_info.set("电脑模型试练 · 正在核对模型和设备")
        self._focus_motion_controls()

        access, lifetime = self.device_access, self.connection_epoch.lifetime

        def work(cancel, emit):
            session = access.prepare_trial(
                host, hostname, directory, number, selected, seconds, expected_id, cancel, emit, lifetime=lifetime,
            )
            emit("session", session=session)
            return session.run(cancel)

        self._start("试练", work, with_events=True)

    def _actual_template_example(self):
        if not self.simulated or self.busy:
            return
        from console.simulation.templates import match_example
        try:
            result = match_example(self.selected, self._duration())
        except (ValueError, ImportError) as error:
            self.trial_info.set(str(error))
            self.notice(str(error))
            return
        outcome = f"手势 {result.slot}" if result.slot is not None else f"拒识（{result.reason}）"
        candidates = "、".join(f"手势 {item.slot} {item.similarity:.2f} 分" for item in result.candidates)
        self.trial_info.set(f"实际 Alpha 模板匹配 · 独立合成样例 · {outcome} · {candidates}")

    def _choose_model(self):
        chosen = filedialog.askopenfilename(title="选择诊断模型的 training-result.json", filetypes=[("训练结果", "*.json")])
        if chosen:
            try:
                path = self.session_path(chosen)
                manifest = validate_model_package(path)
                self.diagnostic_path = path
                self.trial_info.set(f"诊断模型：{self.diagnostic_path.parent.name} · {manifest['preprocess_id']} · 不改变上传选择")
                self.refresh()
            except (ValueError, RuntimeError, OSError) as error:
                self._error(str(error))

    def _promote(self):
        trial = self.last_trial
        if not trial:
            return
        try:
            directory = self._settings()[0]
            seconds = self._duration()
        except ValueError as error:
            self._error(str(error)); return
        dialog = tk.Toplevel(self.root)
        dialog.title("确认补采标签与动作范围")
        dialog.transient(self.root); dialog.grab_set()
        ttk.Label(dialog, text="请确认这一次完整动作实际代表哪个手势：").pack(padx=18, pady=(15, 6))
        choice = ttk.Combobox(dialog, state="readonly", values=[f"{i} · {n}" for i, n in enumerate(GESTURES)], width=30)
        choice.pack(padx=18, pady=5); choice.current(trial.get("expected_gesture", self.selected))
        candidates = trial.get("candidates", [])
        windows = ttk.Combobox(dialog, state="readonly", values=["完整用户意图窗口"]+[f"自动片段 {i+1}" for i in range(len(candidates))], width=30)
        windows.pack(padx=18, pady=5); windows.current(0)
        confirmed = tk.BooleanVar(dialog, value=False)
        ttk.Checkbutton(dialog, text="我确认所选范围是一个已经完成的手势", variable=confirmed).pack(padx=18, pady=10)
        def accept():
            if not confirmed.get():
                return
            gesture = choice.current()
            source = "manual" if windows.current() == 0 else candidates[windows.current()-1]["id"]
            dialog.destroy()
            def promote():
                return data.promote_trial(directory, trial, gesture, source=source, max_seconds=seconds, confirmed_single=True)
            action = lambda: self._start("补采保存", promote)
            if self.busy == "试练":
                self.pending_action = action
                self._stop()
            elif not self.busy:
                action()
        ttk.Button(dialog, text="确认并加入训练", command=accept, style="Save.TButton").pack(padx=18, pady=(5, 15))

    def _raw_toggle(self):
        self.trace.show_raw = self.show_raw.get()
        self.trace.draw()

    def _recollect(self, number):
        self._capture(number, recollect=True)

    def _directory_changed(self, *_):
        if not self.busy:
            self.feedback_source = None
            self.last_trial = None
            self.live_frames, self.live_filtered, self.live_initial = [], [], None
            self.displayed_attempt_id = None
            self.attempts, self.attempt_index, self.preview = [], -1, None
            self.trace_choice.configure(values=())
            self.trace_choice.set("")
            self.trace.set_data([])
        self._schedule_refresh()

    def _poll(self):
        latest = None
        for event, payload in pending(self.events, 500):
            if event == "session":
                self.session = payload["session"]
            elif event == "frames":
                self.live_frames = payload["frames"]
                self.live_filtered = payload.get("filtered_frames", [])
                self.live_initial = payload.get("initial_state")
                latest = payload
            elif event == "trial_result":
                self._display_trial(payload["result"])
            elif event == "trial_context":
                self.trial_info.set(payload["message"])
            elif event == "preview":
                self.preview = payload["attempt"]
                if self.busy != "试练":
                    self.view_mode = "preview"
                    self._display_attempt(self.preview)
            elif event == "manual_state":
                self.manual_state = payload["state"]
                command, self.capture_command_pending = self.capture_command_pending, None
                if command == "save":
                    self.critical = False
                if self.busy == "采集" and command in ("begin", "retake", "retry", "cancel") and self.manual_state != "preview":
                    self.preview = None
                    self.view_mode = "live"
                    self.displayed_attempt_id = None
                    self.trace.reset_view()
                    self._live()
                self._manual_buttons()
                if self.begin_on_connect and self.manual_state == "ready":
                    self.begin_on_connect = False
                    focus = self.root.focus_get()
                    if focus in (self.training_shell, self.trace.wave) and self.capture_keys.accepts(focus, "space"):
                        self.begin_button.invoke()
            elif event == "phase":
                finalized_trial = (self.busy == "试练" and self.manual_state == "preview" and self.last_trial
                                   and self.view_mode == "preview" and self.displayed_attempt_id == self.last_trial.get("id"))
                if not finalized_trial:
                    self.phase.set(payload["message"])
            elif event == "feedback":
                kind = payload.get("kind", "info")
                self._log(payload["message"])
                source = payload.get("source", "result")
                if source == "stream":
                    # Health updates own only their own text, never a saved,
                    # rejected, pending-preview or completed-trial result.
                    if self.feedback_source == "result" or self.manual_state == "preview":
                        continue
                    if payload.get("recovery") and self.feedback_source != "stream":
                        continue
                self.feedback_source = source
                self.feedback.set(payload["message"])
                self.feedback_label.configure(style="Error.TLabel" if kind == "error" else "CardMuted.TLabel"
                                              if source == "stream" else "Success.TLabel" if kind == "success" else "Warning.TLabel")
                if self.sound_enabled.get() and source != "stream" and not self.simulated:
                    self.sound.play(kind)
            elif event == "saved":
                from types import SimpleNamespace
                self.statuses[payload["gesture"]] = SimpleNamespace(count=payload["count"], error="", recollect=payload.get("recollect", False))
                self.refresh()
            elif event == "progress":
                self.progressbar.stop(); self.progressbar.configure(mode="determinate"); self.progress.set(payload["value"])
            elif event == "critical":
                self._manual_buttons()
            elif event == "log":
                self._log(payload["message"])
            elif event in ("done", "failed"):
                name = self.busy
                self.busy, self.worker, self.session, self.critical = None, None, None, False
                self.capture_command_pending = None
                self.begin_on_connect = False
                next_gesture, self.next_capture_gesture = self.next_capture_gesture, None
                self.progressbar.stop(); self.progressbar.configure(mode="determinate")
                if name in ("采集", "试练") and self.linked:
                    self.connection_epoch.invalidate_status()
                    self.next_status = 0
                if name in ("采集", "试练") and self.cancel.is_set() and (event == "done" or payload.get("cancelled")):
                    self.phase.set("试练已停止" if name == "试练" else "采集已停止，已采纳样本保留")
                elif event == "failed":
                    if payload.get("cancelled"):
                        self.phase.set("任务已停止，已保存记录保留")
                    else:
                        self.pending_action = None
                        self._error(payload["message"])
                elif name == "旧数据转换":
                    self.directory.set(payload["result"])
                    self.phase.set("已生成独立第三版数据，原目录保留")
                elif name == "训练":
                    self.phase.set("训练完成，可先进行识别试练")
                elif name == "试练":
                    if self.last_trial:
                        self._display_trial(self.last_trial)
                else:
                    self.phase.set(f"{name}完成；数据已核验")
                    self._history(self.selected)
                if next_gesture is not None:
                    self._select(next_gesture)
                self.refresh()
                if self.closing:
                    return
                if self.pending_action:
                    action, self.pending_action = self.pending_action, None
                    self._after_device(0, action)

        if latest and self.view_mode == "live":
            self.trace.set_data(self.live_frames, filtered_frames=self.live_filtered or None,
                                initial_state=self.live_initial, live=True)
            self.trace_meta.set(f"实时 · {len(self.live_frames)} 帧 · 处理后信号；缺口不会补线")
        self.root.after(50, self._poll)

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
        self._manual_buttons()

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

    def _move_attempt(self, delta):
        self._show_attempt(self.attempt_index+delta)

    def _settings(self):
        value = self.directory.get().strip()
        if not value:
            raise ValueError("请选择本轮手势目录")
        directory = self.session_path(value) if self.simulated else round_directory(value)
        target = int(self.target.get())
        if target < 1:
            raise ValueError("采集次数必须是正整数")
        host = self.host.get().strip()
        parts = urlsplit(host if "://" in host else "http://"+host)
        if parts.scheme != "http" or not parts.hostname or parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("魔杖地址请填写 IP、主机名或 http:// 地址，不要带网页路径")
        return directory, target, host, parts.hostname

    def _schedule_refresh(self, *_):
        if self.busy:
            return
        if self.refresh_timer:
            self.root.after_cancel(self.refresh_timer)
        self.refresh_timer = self.root.after(250, self.refresh)

    def _focus_refresh(self, event):
        if event.widget is self.root and not self.busy:
            self._schedule_refresh()

    def _update_counter(self):
        status = self.statuses.get(self.selected)
        self.counter.set(f"已保存 {status.count if status else 0} / {self.target.get()}")

    def _stop(self):
        if self.busy and not self.critical:
            self.cancel.set()
            self.phase.set("正在停止试练…" if self.busy == "试练" else "正在停止；已成功保存的样本会保留")
            self._manual_buttons()

    def _stop_motion(self):
        if self.busy in ("采集", "试练") and not self.stop_button.instate(("disabled",)):
            self._stop()

    def _log(self, message):
        text = f"[{datetime.now():%H:%M:%S}] {message}\n"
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

    def _browse(self):
        with self.capture_keys.suspend():
            choose_directory(self.root, self.directory, "选择本轮手势目录")

    def _choose_training_directory(self, title):
        with self.capture_keys.suspend():
            return filedialog.askdirectory(parent=self.root, title=title)

    def _start(self, name, operation, *, with_events=False):
        if self._finder or self._device_job_active or self._view_thread is not None:
            self._error("请先完成设备操作或关闭“查看运动数据”。")
            return
        if self.busy:
            return
        try:
            directory, _, _, _ = self._settings()
            logs = directory / ".gesture-trainer/logs"
            logs.mkdir(parents=True, exist_ok=True)
            self.session_log = logs / f"gui-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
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
        cancel, mailbox, generation = self.cancel, self.events, self._device_generation

        def emit(event, **payload):
            self._emit(event, mailbox=mailbox, generation=generation, **payload)

        def run():
            if cancel.is_set():
                return None
            return operation(cancel, emit) if with_events else operation()

        self.worker = start_capture_job(name, run, cancel, emit)
