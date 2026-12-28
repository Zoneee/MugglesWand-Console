"""Third-generation desktop workflow; the legacy UI remains a regression seam."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from main import GestureApp as LegacyApp
from capture import GESTURES
from capture_v3 import CaptureSession
import dataset_v3 as data
from dataset_v2 import is_v2, load_attempts as load_v2_attempts
from deployment import (LegacyFirmwareError, check_wand, get_capabilities, prepare_firmware,
                        preservation_model, source_model_identity, upload_firmware, verify_built_identity)
from model_package import validate_model_package, validate_recipe_current
from preprocessing_v3 import PROFILE_ID, preprocess, validate_seconds
from trace_v3 import StableTraceView
from trace_view import legacy_attempts
from trial import TrialSession
from app_paths import BUNDLE, DATA_ROOT
from workflow import (FIRMWARE_DIR, make_run_dir, current_model_v3,
                      diagnostic_model, train_dataset_v3, training_problem_v3)

DEFAULT_DIRECTORY = DATA_ROOT / "train-v3-smooth"


class GestureApp(LegacyApp):
    def __init__(self, root):
        self.seconds = tk.StringVar(root, value="3.0")
        self.duration_status = tk.StringVar(root, value="本轮最长 3 秒 · 设备当前识别上限待检查")
        self.show_raw = tk.BooleanVar(root, value=False)
        self.last_trial = None
        self.diagnostic_path = None
        self.pending_action = None
        self.expected_install = None
        self.feedback_source = None
        self.live_filtered = []
        self.live_initial = None
        super().__init__(root)
        root.title("魔杖手势训练 · 第三版")
        root.geometry("1420x940")
        root.minsize(1150, 850)
        self.connection.set("尚未检查")
        self.directory.set(str(DEFAULT_DIRECTORY))
        self.seconds.trace_add("write", self._schedule_refresh)
        self.refresh()

    def _layout(self):
        super()._layout()
        for child in self.train_button.master.master.winfo_children():
            for label in child.winfo_children():
                if isinstance(label, ttk.Label) and label.cget("text") == "魔杖手势训练 · 第二版":
                    label.configure(text="魔杖手势训练 · 第三版")
        settings = self.host_entry.master
        self.connection_label.grid_configure(column=3, columnspan=2)
        self.connection_label.configure(width=22, wraplength=210)
        ttk.Label(settings, text="手势秒数").grid(row=0, column=5, padx=6)
        self.seconds_entry = ttk.Spinbox(settings, from_=1, to=5, increment=.5,
                                        textvariable=self.seconds, width=5)
        self.seconds_entry.grid(row=0, column=6, padx=6)
        self.bootstrap_button.grid_configure(column=7, columnspan=1)
        self.migrate_button = ttk.Button(settings, text="旧数据转换…", command=self._migrate)
        self.migrate_button.grid(row=2, column=0, pady=(7, 0))
        ttk.Label(settings, textvariable=self.duration_status, style="Muted.TLabel").grid(
            row=2, column=1, columnspan=7, sticky="w", padx=8, pady=(7, 0))
        self.settings_controls.extend([self.seconds_entry, self.migrate_button])
        self.rows_canvas.configure(width=470)
        style = ttk.Style(self.root)
        style.configure("Capture.TButton", padding=(5, 0), font=("Noto Sans CJK SC", 9))
        style.configure("Trace.TButton", padding=(5, 0), font=("Noto Sans CJK SC", 9))
        style.configure("Retake.TButton", padding=(5, 0), font=("Noto Sans CJK SC", 9), background="#ffedd5", foreground="#9a3412")
        self.recollect_buttons = []
        for i, label in enumerate(self.row_labels):
            self.row_counts[i].configure(width=13)
            self.trace_buttons[i].grid_configure(column=4)
            button = ttk.Button(label.master, text="重新采集", width=8,
                                style="Retake.TButton", command=lambda n=i: self._recollect(n))
            button.grid(row=i, column=3, padx=(0, 5), pady=0)
            for widget in (label, self.row_counts[i], self.capture_buttons[i], self.trace_buttons[i]):
                widget.grid_configure(pady=0)
            self.recollect_buttons.append(button)
        left = self.rows_canvas.master
        for widget in left.winfo_children():
            if isinstance(widget, ttk.Label) and widget.cget("text") == "13 个手势 · 只补足目标":
                widget.configure(text="13 个手势 · 未采类使用原版数据")
        archive = ttk.Frame(left, style="Card.TFrame")
        archive.grid(row=3, column=0, columnspan=2, sticky="w", pady=8)
        self.restore_button = ttk.Button(archive, text="撤销本类重采", command=self._restore)
        self.restore_button.pack(side="left", padx=(0, 5))
        self.archive_button = ttk.Button(archive, text="归档轨迹", command=self._archive_history)
        self.archive_button.pack(side="left")
        self.recover_button = ttk.Button(archive, text="恢复中断操作", command=self._recover)
        self.recover_button.pack(side="left", padx=(5, 0))
        parent = self.trace.master
        self.trace.destroy()
        self.trace = StableTraceView(parent)
        self.trace.wave.configure(height=340)
        self.trace.path.configure(height=340)
        self.trace.grid(row=3, column=0, sticky="nsew")
        ttk.Checkbutton(self.reference_button.master, text="原始信号对照", variable=self.show_raw,
                        command=self._raw_toggle).pack(side="right", padx=8)
        bottom = self.train_button.master
        self.trial_button = ttk.Button(bottom, text="识别试练", style="Primary.TButton", command=self._trial)
        self.trial_button.grid(row=2, column=2, sticky="w", padx=(0, 8))
        for label in bottom.winfo_children():
            if isinstance(label, ttk.Label) and str(label.cget("textvariable")) == str(self.model):
                label.grid_configure(row=3, column=0, columnspan=3)
            elif isinstance(label, ttk.Label) and str(label.cget("textvariable")) == str(self.readiness):
                label.grid_configure(row=4)
        self.log_button.grid_configure(row=5)
        self.model_choice = ttk.Button(bottom, text="诊断模型…", command=self._choose_model)
        self.model_choice.grid(row=2, column=2, sticky="e", padx=(0, 5))
        self.promote_button = ttk.Button(self.stop_button.master, text="加入补采样本", style="Save.TButton", command=self._promote)
        self.promote_button.grid(row=1, column=0, columnspan=2, sticky="w", pady=(7, 0))
        self.trial_info = tk.StringVar(value="试练在电脑上运行，不执行手势绑定。")
        ttk.Label(self.stop_button.master, textvariable=self.trial_info, style="CardMuted.TLabel",
                  wraplength=430).grid(row=1, column=2, columnspan=3, sticky="w", pady=(7, 0))

    def _raw_toggle(self):
        self.trace.show_raw = self.show_raw.get()
        self.trace.draw()

    def _duration(self):
        return validate_seconds(self.seconds.get())

    def _directory_changed(self, *_):
        if not self.busy:
            self.feedback_source = None
            self.last_trial = None
            self.live_frames, self.live_filtered, self.live_initial = [], [], None
            self.displayed_attempt_id = None
        super()._directory_changed()

    @staticmethod
    def _inspect_round(directory, target, seconds):
        return (data.scan_dataset_v3(directory), training_problem_v3(directory, target, seconds),
                current_model_v3(directory), diagnostic_model(directory))

    def _round_snapshot(self, directory, target, seconds):
        return self._inspect_round(directory, target, seconds)

    def refresh(self):
        self.refresh_timer = None
        valid_settings = False
        try:
            directory, target, _, _ = self._settings()
            seconds = self._duration()
            valid_settings = True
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
            self.readiness.set(problem or "训练配方就绪 · 未采类使用原版数据 · 小样本效果需独立试练")
            self.train_button.configure(state="normal" if not self.busy and not problem else "disabled")
            self.upload_button.configure(state="normal" if not self.busy and self.result_path else "disabled")
            diagnostic, _ = diagnostic_info if not live else (self.diagnostic_path, "")
            self.trial_button.configure(state="normal" if not self.busy and self.capabilities and (self.diagnostic_path or diagnostic) else "disabled")
            self.restore_button.configure(state="disabled" if self.busy else "normal")
            self.archive_button.configure(state="disabled" if self.busy else "normal")
            self.recover_button.configure(state="disabled" if self.busy else "normal")
            device = self.capabilities or {}
            if device.get("model_preprocess") == "legacy100-v1":
                text = "内置模型沿用原时长；个人模型上传后采用所选上限"
            elif device:
                actual = device.get("inference_max_motion_ms", device.get("max_motion_ms", 3000))/1000
                text = f"设备识别上限 {actual:g} 秒" + (" · 待更新" if actual != seconds else "")
            else:
                text = "设备识别上限待检查"
            self.duration_status.set(f"本轮最长 {seconds:g} 秒 · {text}")
        except (ValueError, OSError, RuntimeError) as error:
            self.readiness.set(str(error))
            for button in [self.train_button, self.upload_button, self.trial_button, *self.capture_buttons, *self.recollect_buttons]:
                button.configure(state="disabled")
        for control in self.settings_controls:
            control.configure(state="disabled" if self.busy else "readonly" if control is self.mode_combo else "normal")
        self.check_button.configure(state="disabled" if self.busy else "normal")
        self.model_choice.configure(state="disabled" if self.busy else "normal")
        self.bootstrap_button.configure(state="normal" if valid_settings and not self.busy and self.connection_mode == "normal"
                                        and (self.capabilities or self.capability_status == "legacy") else "disabled")
        self._update_counter()
        self._manual_buttons()

    def _manual_buttons(self):
        active = self.session is not None and (self.busy == "试练" or self.busy == "采集" and self.mode.get() == "手动")
        self.begin_button.configure(state="normal" if active and self.manual_state == "ready" else "disabled")
        self.end_button.configure(state="normal" if active and self.manual_state == "recording" else "disabled")
        preview = active and self.manual_state == "preview"
        savable = (preview and self.busy == "采集" and self.preview is not None and self.preview.get("status") == "preview"
                   and not self.preview.get("invalid_reasons") and self.displayed_attempt_id == self.preview.get("id"))
        self.save_button.configure(state="normal" if savable else "disabled")
        self.retry_button.configure(state="normal" if preview else "disabled")
        self.stop_button.configure(state="normal" if self.busy and not self.critical else "disabled",
                                   text="写入中，请等待" if self.critical else "停止任务")
        if hasattr(self, "promote_button"):
            self.promote_button.configure(state="normal" if self.last_trial and (not self.busy or self.busy == "试练" and preview)
                                          and self.displayed_attempt_id == self.last_trial.get("id") else "disabled")

    def _manual(self, command):
        if self.session is None or self.busy not in ("采集", "试练"):
            return
        if command in ("begin", "retry"):
            self.view_mode = "live"
            self.displayed_attempt_id = None
            self.trace.reset_view()
        self.session.command(command)

    def _space(self, event):
        if event.widget.winfo_class() in ("Entry", "TEntry", "TSpinbox", "TCombobox", "Text", "TCheckbutton", "Checkbutton", "TButton", "Button"):
            return
        if self.busy in ("采集", "试练") and self.manual_state in ("ready", "recording"):
            self._manual("end" if self.manual_state == "recording" else "begin")
            return "break"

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
        mode = "manual" if self.mode.get() == "手动" else "auto"
        expected_id = self.capabilities.get("device_id")
        def work():
            caps = get_capabilities(host)
            if expected_id and caps.get("device_id") != expected_id:
                raise ValueError("魔杖身份已改变，请重新检查后采集。")
            if recollect:
                checked = check_wand(host)
                if not checked.get("capture") or (expected_id and
                        (checked.get("capabilities") or {}).get("device_id") != expected_id):
                    raise ValueError("采集通道尚不可用，原数据未归档或清零。" + checked.get("details", ""))
                data.archive_gesture(directory, number)
                self._emit("saved", gesture=number, count=0, recollect=True)
            self.session = CaptureSession(hostname, directory, number, target, mode, self._emit,
                                          port=caps["capture_port"], max_seconds=seconds)
            if caps.get("network_version"):
                self.session.expected_device_id = caps["device_id"]
            return self.session.run(self.cancel)
        self._start("采集", work)

    def _recollect(self, number):
        self._capture(number, recollect=True)

    def _restore(self):
        try:
            directory, _, _, _ = self._settings()
        except ValueError as error:
            self._error(str(error)); return
        number = self.selected
        self._start("恢复归档", lambda: data.restore_gesture(directory, number))

    def _recover(self):
        try:
            directory = self._settings()[0]
        except ValueError as error:
            self._error(str(error)); return
        self._start("恢复中断操作", lambda: data.recover_dataset(directory))

    def _archive_history(self):
        try:
            self.attempts = data.load_archived_attempts(self._settings()[0], self.selected)
            self._list_history()
        except (ValueError, OSError, RuntimeError) as error:
            self._error(str(error))

    def _migrate(self):
        try:
            source = self._settings()[0]
            seconds = self._duration()
        except ValueError as error:
            self._error(str(error)); return
        if not is_v2(source):
            chosen = filedialog.askdirectory(title="选择要转换的第二版数据目录")
            if not chosen:
                return
            source = Path(chosen)
        parent = DATA_ROOT if BUNDLE else source.parent
        destination = parent / (source.name + "-smooth-v3-" + dt.datetime.now().strftime("%m%d-%H%M%S"))
        def work():
            data.migrate_v2(source, destination, max_seconds=seconds, cancel=self.cancel, emit=self._emit)
            return str(destination)
        self._start("旧数据转换", work)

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

    def _live(self):
        if self.manual_state == "preview" and self.busy == "试练" and self.last_trial:
            self._display_trial(self.last_trial); return
        if self.manual_state == "preview" and self.busy == "采集" and self.preview:
            self._display_attempt(self.preview); return
        self.view_mode = "live"
        self.displayed_attempt_id = None
        self.trace.set_data(self.live_frames, filtered_frames=self.live_filtered or None,
                            initial_state=self.live_initial, live=True)

    def _train(self):
        try:
            directory, target, _, _ = self._settings()
            seconds = self._duration()
        except ValueError as error:
            self._error(str(error)); return
        self._start("训练", lambda: train_dataset_v3(directory, target, self.cancel, self._emit, max_seconds=seconds))

    def _choose_model(self):
        chosen = filedialog.askopenfilename(title="选择诊断模型的 training-result.json", filetypes=[("训练结果", "*.json")])
        if chosen:
            try:
                manifest = validate_model_package(Path(chosen))
                self.diagnostic_path = Path(chosen)
                self.trial_info.set(f"诊断模型：{self.diagnostic_path.parent.name} · {manifest['preprocess_id']} · 不改变上传选择")
                self.refresh()
            except (ValueError, RuntimeError, OSError) as error:
                self._error(str(error))

    def _trial(self):
        try:
            directory, _, host, hostname = self._settings()
            seconds = self._duration()
            default_path, default_reason = diagnostic_model(directory)
            path = self.diagnostic_path or default_path
            if path is None:
                raise ValueError("请先训练模型，或选择完整历史模型进行诊断")
            manifest = validate_model_package(path)
            selected, _ = current_model_v3(directory)
            package_note = "当前训练模型" if selected == path else "历史／手选模型，仅用于诊断"
            self.trial_info.set(f"电脑模型试练 · {manifest['preprocess_id']} · 正在核对设备")
        except (ValueError, OSError, RuntimeError) as error:
            self._error(str(error)); return
        number = self.selected
        self.last_trial, self.preview = None, None
        self.view_mode, self.manual_state = "live", "connecting"
        self.trace.reset_view()
        expected_id = self.capabilities.get("device_id")
        def work():
            caps = get_capabilities(host)
            if expected_id and caps.get("device_id") != expected_id:
                raise ValueError("魔杖身份已改变，请重新检查后试练。")
            model_seconds = 3 if manifest["preprocess_id"] == "resample100-v2" else seconds
            equivalent = (manifest.get("model_bundle_sha256") == caps.get("model_bundle_sha256")
                          and manifest["preprocess_id"] == caps.get("model_preprocess")
                          and caps.get("inference_max_motion_ms") == round(model_seconds*1000)
                          and caps.get("trigger_threshold") == .6)
            self._emit("trial_context", message=("与设备模型及策略一致" if equivalent else "电脑模型试练 · 设备模型或策略未同步")
                       + f" · {package_note} · {model_seconds:g} 秒 · 门槛 0.6")
            self.session = TrialSession(hostname, directory, number, path, self._emit,
                                        port=caps["capture_port"], max_seconds=seconds)
            self.session.expected_model_bundle = manifest["model_bundle_sha256"]
            if caps.get("network_version"):
                self.session.expected_device_id = caps["device_id"]
            return self.session.run(self.cancel)
        self._start("试练", work)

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

    def _display_trial(self, record):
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
        from trial import summarize_trials
        info = record.get("model", {})
        summary = summarize_trials(self._settings()[0], bundle_hash=info.get("bundle_hash"), max_seconds=info.get("max_seconds"))
        matching = next((g for g in summary["groups"] if g["model"].get("preprocess_hash") == info.get("preprocess_hash")), None)
        if matching:
            counts = matching["counts"]
            self.trace_meta.set(self.trace_meta.get() + f"\n同模型策略有效试练 {matching['valid_trials']} 次：正确 {counts['correct']}、错认 {counts['wrong']}、拒识 {counts['rejected']}、未截取 {counts['no_segment']}、多段 {counts['multiple']}；数据异常 {counts['invalid']}，取消 {counts['cancelled']}")
        self._manual_buttons()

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

    def _upload(self):
        try:
            directory = self._settings()[0]
            host = self._settings()[2]
            seconds = self._duration()
            result_path, reason = current_model_v3(directory)
            if not result_path:
                raise ValueError(reason)
        except (ValueError, OSError, RuntimeError) as error:
            self._error(str(error)); return
        def work():
            manifest = validate_model_package(result_path)
            validate_recipe_current(result_path, directory)
            digest = hashlib.sha256(result_path.read_bytes()).hexdigest()
            run = make_run_dir(directory, "deployments")
            firmware = prepare_firmware(FIRMWARE_DIR, result_path, run/"firmware", self.cancel, self._emit, max_seconds=seconds)
            built = json.loads((firmware.parent/"firmware.json").read_text())
            verify_built_identity(built, manifest, seconds)
            def preflight():
                selected, _ = current_model_v3(directory)
                if selected != result_path or hashlib.sha256(result_path.read_bytes()).hexdigest() != digest:
                    raise ValueError("当前训练轮次发生变化，已停止上传")
                validate_recipe_current(result_path, directory)
                if validate_model_package(result_path)["model_bundle_sha256"] != manifest["model_bundle_sha256"]:
                    raise ValueError("模型包已变化，已停止上传")
                verify_built_identity(json.loads((firmware.parent/"firmware.json").read_text()), manifest, seconds)
            result = upload_firmware(host, firmware, self.cancel, self._emit, preflight=preflight,
                                     expected_firmware_sha256=built["firmware_sha256"])
            result.update(expected_bundle=manifest["model_bundle_sha256"], expected_seconds=seconds,
                          expected_inference_seconds=seconds)
            return result
        self._start("上传", work)

    def _bootstrap(self):
        try:
            directory, _, host, _ = self._settings()
            seconds = self._duration()
        except (ValueError, OSError) as error:
            self._error(str(error)); return
        def work():
            try:
                caps = get_capabilities(host)
            except LegacyFirmwareError:
                caps = None
            path = None if caps is None else preservation_model(caps, [directory, DATA_ROOT], FIRMWARE_DIR)
            expected = caps.get("model_bundle_sha256") if caps else None
            package = validate_model_package(path) if path else source_model_identity(FIRMWARE_DIR)
            def check_identity():
                try:
                    current = get_capabilities(host)
                except LegacyFirmwareError:
                    if caps is None:
                        return
                    raise ValueError("设备身份已改变")
                if caps is None or current.get("model_bundle_sha256") != expected:
                    raise ValueError("设备模型身份已改变，停止更新")
            check_identity()
            run = make_run_dir(directory, "capture-support")
            firmware = prepare_firmware(FIRMWARE_DIR, path, run/"firmware", self.cancel, self._emit,
                                        max_seconds=seconds, preserve_model=path is not None)
            built = json.loads((firmware.parent/"firmware.json").read_text())
            verify_built_identity(built, package, seconds)
            check_identity()
            if caps is None:
                # Old firmware cannot prove which weights it has. Make the
                # built-in installation explicit only after the image exists.
                decision, reply = threading.Event(), {}
                self._emit("confirm_builtin", decision=decision, reply=reply,
                           message="旧固件无法报告现有模型身份。本次将安装工程内置模型和第三版采集通道，不能保证保留旧自训练模型。\n\n"
                                   + f"已生成固件：{firmware}\n采集上限：{seconds:g} 秒；内置识别保留原时长。\n\n确认安装这份内置模型固件？")
                while not decision.wait(.1):
                    if self.cancel.is_set():
                        raise ValueError("安装已取消，固件保留但未上传")
                if not reply.get("accepted"):
                    raise ValueError("已取消安装内置模型；固件保留但未上传")
                check_identity()
            # Once OTA takes over, normal capabilities disappear. The package
            # and firmware hashes are rechecked by the uploader before writing.
            def package_check():
                if path and validate_model_package(path)["model_bundle_sha256"] != expected:
                    raise ValueError("本地模型备份已变化，停止写入")
                if path is None and source_model_identity(FIRMWARE_DIR)["model_bundle_sha256"] != built["model_bundle_sha256"]:
                    raise ValueError("内置模型源码已变化，停止写入")
                verify_built_identity(json.loads((firmware.parent/"firmware.json").read_text()), package, seconds)
            result = upload_firmware(host, firmware, self.cancel, self._emit, preflight=package_check,
                                     expected_firmware_sha256=built["firmware_sha256"])
            result["expected_bundle"] = built["model_bundle_sha256"]
            result["expected_seconds"] = seconds
            result["expected_inference_seconds"] = seconds if path else 1
            return result
        self._start("更新采集支持", work)

    def _apply_check_result(self, value):
        self.connection_mode, self.capability_status = value["mode"], value.get("capability_status", "unknown")
        self.capabilities = value.get("capabilities") if value.get("capture") else None
        self.connection.set(f"网页 {'✓' if value['web'] else '×'} · 采集 {'✓' if value.get('capture') else '待检查'}")
        self.phase.set("采集通道就绪" if value.get("capture") else "请查看连接说明")
        self.feedback.set(value["details"]); self._log(value["details"])
        if self.expected_install and self.capabilities:
            expected, actual = self.expected_install, self.capabilities
            matched = (actual.get("model_bundle_sha256") == expected["expected_bundle"]
                       and (not expected.get("expected_device_id") or actual.get("device_id")==expected["expected_device_id"])
                       and (not expected.get("expected_network_version") or actual.get("network_version")==expected["expected_network_version"])
                       and (not expected.get("expected_runtime_version") or actual.get("runtime_version")==expected["expected_runtime_version"])
                       and actual.get("capture_max_motion_ms") == round(expected["expected_seconds"]*1000)
                       and actual.get("inference_max_motion_ms") == round(expected["expected_inference_seconds"]*1000)
                       and (not expected.get("expected_pov_library")
                            or actual.get("pov_library_sha256") == expected["expected_pov_library"]))
            components = "模型、光绘库和时长" if expected.get("expected_pov_library") else "模型身份和时长"
            if expected.get("expected_runtime_version"):
                components += "、4.3 运行接口"
            self.phase.set(components + "核对通过 · 实物效果待验收" if matched else components + "与本次上传目标不符，请查看详情")
            self._log("上传后" + components + "核对：" + str(matched))
            if matched:
                self.expected_install = None

    def _poll(self):
        latest = None
        for _ in range(500):
            try:
                event, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "frames":
                self.live_frames = payload["frames"]
                self.live_filtered = payload.get("filtered_frames", [])
                self.live_initial = payload.get("initial_state")
                latest = payload
            elif event == "trial_result":
                self._display_trial(payload["result"])
            elif event == "trial_context":
                self.trial_info.set(payload["message"])
            elif event == "confirm_builtin":
                payload["reply"]["accepted"] = bool(not self.cancel.is_set() and messagebox.askyesno(
                    "确认安装内置模型", payload["message"], parent=self.root))
                payload["decision"].set()
            elif event == "preview":
                self.preview = payload["attempt"]
                if self.busy != "试练":
                    self.view_mode = "preview"
                    self._display_attempt(self.preview)
            elif event == "manual_state":
                self.manual_state = payload["state"]
                self._manual_buttons()
                if self.manual_state in ("ready", "recording"):
                    self.trace.wave.focus_set()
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
                if self.sound_enabled.get() and source != "stream":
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
                self.progressbar.stop(); self.progressbar.configure(mode="determinate")
                if event == "failed":
                    if payload.get("cancelled"):
                        self.phase.set("任务已停止，已保存记录保留")
                    else:
                        self.pending_action = None
                        self._error(payload["message"])
                elif name == "检查":
                    self._apply_check_result(payload["result"])
                elif name == "旧数据转换":
                    self.directory.set(payload["result"])
                    self.phase.set("已生成独立第三版数据，原目录保留")
                elif name == "训练":
                    self.phase.set("训练完成，可先进行识别试练")
                elif name in ("上传", "更新采集支持", "升级网络", "光绘上传"):
                    result = payload["result"]
                    self.expected_install = result if result.get("expected_bundle") else None
                    self.capabilities = None
                    self.connection_mode = self.capability_status = "unknown"
                    self.connection.set("上传后请重新检查")
                    self.phase.set("上传成功 · 正常控制台已恢复" if result.get("reconnected") else "上传成功 · 正常启动待确认")
                    self.feedback.set("重新检查设备模型身份与时长。若地址已变化，请点击「查找魔杖」。")
                    self._log(str(result))
                elif name == "试练":
                    if self.last_trial:
                        self._display_trial(self.last_trial)
                else:
                    self.phase.set(f"{name}完成；数据已核验")
                    self._history(self.selected)
                self.refresh()
                if self.closing:
                    self._destroy(); return
                if self.pending_action:
                    action, self.pending_action = self.pending_action, None
                    self.root.after(0, action)
        if latest and self.view_mode == "live":
            self.trace.set_data(self.live_frames, filtered_frames=self.live_filtered or None,
                                initial_state=self.live_initial, live=True)
            self.trace_meta.set(f"实时 · {len(self.live_frames)} 帧 · 处理后信号；缺口不会补线")
        self.root.after(50, self._poll)

    def _error(self, message):
        self.feedback_source = "result"
        super()._error(message)
