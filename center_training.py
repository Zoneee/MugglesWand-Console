"""The live trace and recorder are shared between capture and practice."""

import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
from copy import deepcopy
import threading

from app_paths import BUNDLE
from model_install import supports
from capture import GESTURES
from center_panels import btn, line, table
from gui_v3 import GestureApp as V3
from workflow import train_dataset_v3
from binding_drafts import row_text


class Training:
    def _layout_training(self, parent):
        self.train_section = tk.StringVar(parent, "手势采集")
        bar = line(parent)
        self.train_tabs = []
        for title in ("手势采集", "模型训练", "识别试练"):
            self.train_tabs.append(btn(bar, title, lambda t=title: self._train_tab(t)))
        ttk.Label(bar, textvariable=self.duration_status, style="Muted.TLabel").pack(side="right")
        old = self.root
        self.root = ttk.Frame(parent)
        self.root.pack(fill="both", expand=True)
        try:
            V3._layout(self)
        finally:
            self.root = old
        shell = self.train_button.master.master
        shell.configure(padding=(10, 3))
        self.heading_label.master.grid_remove()
        settings = self.host_entry.master
        for widget in settings.grid_slaves(row=0):
            if int(widget.grid_info()["column"]) < 5:
                widget.grid_remove()
        for w in settings.grid_slaves(row=2):
            if isinstance(w, ttk.Label):
                w.grid_remove()
        self.bootstrap_button.grid_remove()
        self.migrate_button.grid(row=0, column=2)
        settings.grid_configure(pady=(0, 6))
        self.save_button.configure(text="保存本次样本")
        self.feedback_label.configure(wraplength=475)
        self.phase_label.configure(wraplength=480)
        self.trace.wave.configure(height=245)
        self.trace.path.configure(height=245)
        self.rows_canvas.configure(width=424)
        for w in self.row_labels:
            w.configure(width=14)
        for w in self.row_counts:
            w.configure(width=11)
        self.training_body = shell.grid_slaves(row=2, column=0)[0]
        self.source_box = ttk.Frame(shell)
        self.source_table = table(
            self.source_box, [("手势", 180), ("个人样本", 115), ("本轮来源", 160), ("状态", 310)]
        )
        self.training_note = tk.StringVar(value="模型生成在本轮目录。训练和电脑试练均不会改变杖上绑定。")
        ttk.Label(self.source_box, textvariable=self.training_note, wraplength=860).pack(anchor="w", padx=12)
        self.upload_button.configure(text="上传本轮模型…" if BUNDLE else "前往安装模型")
        self.trial_button.configure(text="开始电脑试练")
        self.model_choice.configure(text="选择诊断模型…")
        self.reset_model = ttk.Button(
            self.trial_button.master, text="使用本轮模型", command=self._reset_model
        )
        self.reset_model.grid(row=2, column=1, padx=5)
        self.train_summary = tk.StringVar()
        self.trial_context = ttk.Label(
            self.trial_button.master, textvariable=self.train_summary, wraplength=880
        )
        self.trial_context.grid(row=3, column=0, columnspan=3, sticky="w")
        self.round_result = None
        self.round_checking = False
        self.refresh_button.configure(command=self._check_round_now)
        self._train_tab()

    def _check_round_now(self):
        self.round_result = None
        self.refresh()

    def _round_snapshot(self, directory, target, seconds):
        # No raw-feature replays on Tk. This key only caches display state.
        # Training, deployment and storage still validate the actual bytes.
        def signature(path):
            try:
                st = path.stat()
                return st.st_mtime_ns, st.st_size, st.st_ino
            except FileNotFoundError:
                return None

        base = directory / ".gesture-trainer"
        files = [
            base / "state.json",
            base / "v3/dataset.json",
            base / "v3/pending.json",
            base / "v2/dataset.json",
        ]
        key = (
            directory,
            target,
            seconds,
            tuple(map(signature, files)),
            tuple(sorted((f.name, signature(f)) for f in directory.glob("*.csv"))),
        )
        if self.round_result and self.round_result[0] == key:
            return deepcopy(self.round_result[1])
        note = "正在后台核对样本与模型…"
        if self._v4_ready and not self.round_checking:
            self.round_checking = True
            mailbox = self.center_queue

            def read():
                try:
                    snapshot = V3._inspect_round(directory, target, seconds)
                except Exception as exc:
                    snapshot = Training._empty_round(str(exc))
                mailbox.put(("round", key, snapshot))

            threading.Thread(target=read, name="wand-dataset-check", daemon=True).start()
        return self._empty_round(note)

    @staticmethod
    def _empty_round(note):
        return (
            {i: SimpleNamespace(count=0, error=note, recollect=False) for i in range(13)},
            note,
            (None, note),
            (None, note),
        )

    def _reset_model(self):
        self.diagnostic_path = None
        self.trial_info.set("使用本轮或最近完整模型，开始时核对杖上版本")
        self.refresh()

    def _train_tab(self, title=None):
        if title:
            if self.busy in ("采集", "试练"):
                self.notice("请先停止录制或试练再切换训练子页")
                return
            self.train_section.set(title)
        current = self.train_section.get()
        trial = current == "识别试练"
        training = current == "模型训练"
        for b in self.train_tabs:
            b.configure(style="Primary.TButton" if b.cget("text") == current else "TButton")
        self._show_field(self.training_body, not training)
        if not self.busy and trial and self.last_trial is None:
            self.phase.set("选择左侧手势，点击「开始电脑试练」")
            self.feedback.set("电脑试练不会执行杖上功能。完成后可确认标签加入补采。")
        elif not self.busy and not training and not trial:
            self.phase.set("选择左侧手势，点击采集" if self.capabilities else "请查找魔杖并核对采集通道")
            self.feedback.set("样本保存到上方手势目录。手动录制结束后预览并确认保存。")
        if training:
            self.source_box.grid(row=2, column=0, sticky="nsew")
        else:
            self.source_box.grid_remove()
        for w in (
            self.capture_buttons + self.recollect_buttons + [self.restore_button.master, self.save_button]
        ):
            self._show_field(w, not trial)
        for w in (self.train_button, self.upload_button):
            self._show_field(w, training)
        for w in (
            self.trial_button,
            self.model_choice,
            self.reset_model,
            self.promote_button,
            self.trial_context,
        ):
            self._show_field(w, trial)
        for w in self.train_button.master.winfo_children():
            if (
                isinstance(w, ttk.Label)
                and w != self.trial_context
                and str(w.cget("textvariable")) in (str(self.model), str(self.readiness))
            ):
                self._show_field(w, not trial)
        if self._v4_ready:
            self.refresh()

    def _train(self):
        if self.background or self.busy or self.critical:
            return
        try:
            directory, target, _, _ = self._settings()
            seconds = self._duration()
        except ValueError as exc:
            self._error(str(exc))
            return
        self.snapshot_ready = False
        self.training_note.set("正在固定本次训练样本…")
        self.start_background(
            "训练",
            lambda cancel, emit: train_dataset_v3(
                directory, target, cancel, emit, max_seconds=seconds, frozen=True
            ),
        )

    def _display_trial(self, record):
        V3._display_trial(self, record)
        answers = []
        for item in record.get("candidates", []):
            c = item.get("classification", {})
            n = c.get("prediction")
            if c.get("accepted") and type(n) is int and n in range(13):
                if self._saved_rows and self._binding_id == self._wand_id:
                    answers.append("杖上预期 · " + row_text(self._saved_rows[n], self._device_pov_assets))
                    if self.draft and n in self.draft.edits:
                        answers.append(
                            "草稿预期 · "
                            + (self.draft.problem(n) or row_text(self.draft.row(n), self._assets()))
                        )
        self.feedback.set(self.feedback.get() + ("\n" + "    ".join(answers) if answers else ""))

    def _trial(self):
        if not self.capabilities or self._mode_problem():
            self.notice(self._mode_problem() or "请先检查运动通道")
            return
        super()._trial()

    def refresh(self):
        super().refresh()
        if not self._v4_ready:
            return
        self.source_table.delete(*self.source_table.get_children())
        if self.round_checking and not self.busy:
            for label in self.row_counts:
                label.configure(text="核对中", style="CardMuted.TLabel")
            self.total.set("正在后台核对训练目录，可以继续使用其他页面。")
        for n, s in self.statuses.items():
            text = (
                "待重采"
                if getattr(s, "recollect", False) and not s.count
                else "原版 120 条"
                if not s.count
                else "个人数据"
            )
            try:
                target = max(3, int(self.target.get()))
            except ValueError:
                target = 3
            self.source_table.insert(
                "",
                "end",
                values=(
                    f"{n} · {GESTURES[n]}",
                    s.count,
                    text,
                    s.error or ("需补足目标" if 0 < s.count < target or text == "待重采" else "可用"),
                ),
            )
        self.train_summary.set(
            "电脑模型   "
            + (
                self.diagnostic_path.parent.name
                if self.diagnostic_path
                else self.result_path.parent.name
                if self.result_path
                else "最近可用诊断版本或尚未训练"
            )
            + "    ·    杖上模型   "
            + (self.current_caps.get("model_bundle_sha256") or "未知")[:14]
            + "    ·    电脑试练不执行功能"
            + ("    ·    请先更新配套基础固件" if BUNDLE and self.linked and not supports(self.current_caps) else "")
        )
        self.refresh_jobs()

    def refresh_jobs(self):
        if not self._v4_ready:
            return
        if BUNDLE:
            pending = self._model_pending_file()
            retry = pending is not None and pending.is_file()
            self.upload_button.configure(
                text="继续模型安装…" if retry else "上传本轮模型…",
                state="normal" if self.linked and not self._runtime_blocked() and (self.result_path or retry) else "disabled",
            )
        if self.background:
            self.train_button.configure(state="disabled")
            self.upload_button.configure(state="disabled")
            if self.background == "训练" and not self.snapshot_ready:
                for w in (
                    *self.capture_buttons,
                    *self.recollect_buttons,
                    self.restore_button,
                    self.recover_button,
                    self.promote_button,
                ):
                    w.configure(state="disabled")
            if self.background == "训练":
                self.trial_button.configure(state="disabled")
                self.trial_button.disabled_reason = "电脑训练结束后可启动模型试练"
        if self.background == "训练" and self.snapshot_ready:
            self.train_button.disabled_reason = "快照训练中，可以继续采集。"
        if self._mode_problem() and not self.busy:
            for w in (*self.capture_buttons, *self.recollect_buttons, self.trial_button):
                w.configure(state="disabled")
                w.disabled_reason = self._mode_problem()
        if self.page_name.get() == "手势训练" and self.busy in ("采集", "试练"):
            self.notice(self.phase.get())
        self.refresh_upgrade()
