"""The live trace and recorder are shared between capture and practice."""

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path
from types import SimpleNamespace
from copy import deepcopy
import datetime as dt
import threading
import uuid

from console.storage.paths import BUNDLE, DATA_ROOT, round_directory
from console.models import model_install
from console.models.install_journal import InstallJournal
from console.storage.round_backup import backup_round, restore_round
from console.capture.capture import GESTURES
from console.device.center_panels import btn, line, table
from console.training.workflow import current_model_v3, inspect_round, train_dataset_v3
from console.bindings.binding_drafts import row_text
from console.device import wand_discovery as wand_discovery


class Training:
    MODEL_JOBS = ("模型上传", "核验模型安装", "归档模型安装")
    ROUND_FILE_JOBS = ("备份手势目录", "恢复手势目录")

    def _layout_training(self, parent):
        self.train_section = tk.StringVar(parent, "手势采集")
        bar = line(parent)
        self.train_tabs = []
        for title in ("手势采集", "模型训练", "识别试练"):
            self.train_tabs.append(btn(bar, title, lambda t=title: self._train_tab(t)))
        ttk.Label(bar, textvariable=self.duration_status, style="Muted.TLabel").pack(side="right")
        files = line(parent)
        self.backup_round_button = btn(files, "备份手势目录…", self._backup_round)
        self.restore_round_button = btn(files, "从备份恢复…", self._restore_round)
        self.round_path = tk.StringVar()
        ttk.Label(files, textvariable=self.round_path, wraplength=745).pack(side="left", padx=8)
        self._build_training_widgets(parent)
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
        model_actions = line(self.source_box)
        self.model_continue = btn(model_actions, "继续上次安装…", self._continue_model_install)
        self.model_archive = btn(model_actions, "归档异常安装…", self._archive_model_install)
        self.model_continue.pack_forget()
        self.model_archive.pack_forget()
        self.model_recovery = None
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

    def _start(self, name, work):
        if self.wizard_running or self.background in self.ROUND_FILE_JOBS:
            self.notice("请等待当前设备或文件任务结束。")
            return
        if self.background == "训练" and (name == "试练" or
                (not self.snapshot_ready and name in ("采集", "恢复归档", "恢复中断操作", "旧数据转换", "补采保存"))):
            self.notice("请等待训练结束或样本快照固定。")
            return
        super()._start(name, work)

    def _round_file_job(self, restore=False):
        if self.busy or self.background or self.critical:
            return
        initial = self.directory.get()
        try:
            if restore:
                choice = filedialog.askdirectory(parent=self.root, title="选择 Console 手势备份文件夹")
                if not choice:
                    return
                source = Path(choice).resolve()
                parent = DATA_ROOT if BUNDLE or not initial.strip() else round_directory(initial.strip()).parent
                action, label = restore_round, "恢复"
            else:
                if not initial.strip():
                    raise ValueError("请先选择手势目录。")
                source = round_directory(initial.strip())
                choice = filedialog.askdirectory(parent=self.root, title="选择备份要存放的位置")
                if not choice:
                    return
                parent = Path(choice).resolve()
                action, label = backup_round, "备份"
            suffix = f"{dt.datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
            destination = parent / f"{source.name}-{label}-{suffix}"
            if restore:
                destination = round_directory(destination)
        except (OSError, ValueError) as error:
            self.notice(str(error))
            return
        if not messagebox.askyesno(f"{label}手势目录",
                                   f"来源：{source}\n新目录：{destination}\n确认开始？", parent=self.root):
            return
        if self.busy or self.background or self.critical:
            return
        self.start_background(f"{label}手势目录",
                              lambda cancel, emit: (action(source, destination, cancel, emit), initial))

    def _backup_round(self):
        self._round_file_job()

    def _restore_round(self):
        self._round_file_job(restore=True)

    def _round_file_result(self, kind, result):
        path, initial = result
        if kind == "恢复手势目录" and self.directory.get() == initial:
            self.directory.set(str(path))
        message = f"{kind}完成 · 已核验 {path}"
        if kind == "恢复手势目录":
            message += " · 历史模型可单独试练，安装前请重新训练"
        self.training_note.set(message)
        self.notice(message)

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
                    snapshot = inspect_round(directory, target, seconds)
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
        self._show_trial_result(record)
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
        if not self.capabilities or self._motion_problem():
            self.notice(self._motion_problem() or "请先检查运动通道")
            return
        super()._trial()

    def _model_pending_file(self):
        try:
            return InstallJournal(self.storage, self._wand_id).path
        except model_install.DeviceError:
            return None

    def _model_channel_available(self):
        session = self.checked_session
        if session is not None:
            return session.device_id == self._wand_id and session.features.model_install
        return self.linked

    def _direct_model_supported(self):
        session = getattr(self, "checked_session", None)
        return session.model_ready if session is not None else model_install.supports(self.current_caps)

    def _model_recovery_key(self):
        return self._wand_id, self.host.get()

    def _model_ota_pending(self):
        pending = getattr(self, "pending", None) or {}
        return (pending.get("stage") != "verified"
                and (pending.get("target") or {}).get("id") == self._wand_id)

    def _model_operation(self, kind, operation, *, expected_key=None):
        if not self._model_channel_available() or self.background or self._runtime_blocked():
            return
        identity, host = self._model_recovery_key()
        if expected_key is not None and expected_key != (identity, host):
            self.notice("设备或地址已变化，请重新核对后再操作。")
            return
        try:
            journal = InstallJournal(self.storage, identity)
        except model_install.DeviceError as error:
            self.notice(str(error))
            return
        self.model_recovery = None
        self.wizard_running = True

        def work(cancel, emit):
            client = self.client_factory(host)
            current_address = host

            def find_client(expected, stopped):
                nonlocal current_address
                wand = wand_discovery.find_reconnected(expected, stopped, path=self._history_path, timeout=4)
                if wand:
                    current_address = wand.ip
                    return self.client_factory(wand.ip)
                return None

            def reconnect(expected, target, stopped):
                return model_install.await_activation(client, expected, target, stopped, find_client=find_client)

            result = operation(journal, client, cancel, emit, reconnect)
            return result, (identity, host), current_address

        self.start_background(kind, work)

    def _upload_model(self):
        if self.background or self._runtime_blocked():
            return
        if not self._model_channel_available():
            self.notice(model_install.UPGRADE_MESSAGE if self.checked_session and self.checked_session.device_id
                        else "请先通过局域网连接魔杖。")
            return
        pending = self._model_pending_file()
        if pending is None:
            self.notice("请先重新核对设备身份。")
            return
        if pending.is_file():
            self._model_operation("核验模型安装", lambda j, c, *_: j.verify(c, settle=True))
            return
        if not self._direct_model_supported():
            session = getattr(self, "checked_session", None)
            self.notice("模型存储暂不可用，请重新检查魔杖。" if session and session.features.model_install
                        else model_install.UPGRADE_MESSAGE)
            return
        if self._model_ota_pending():
            self.notice("这支魔杖有待处理的固件升级，请先处理升级记录。")
            return
        try:
            expected = self.result_path
            if expected is None:
                raise ValueError("请先完成本轮训练。")
            directory, target, _, _ = self._settings()
            seconds = self._duration()
        except (OSError, ValueError) as error:
            self.notice(str(error))
            return
        key = self._model_recovery_key()
        if not messagebox.askyesno("上传个人模型",
                                    f"向魔杖 {key[0]} 安装本轮模型（{expected.parent.name}）。"
                                    "安装需要重启魔杖。继续？", parent=self.root):
            return

        def work(journal, client, cancel, emit, reconnect):
            current, note = current_model_v3(directory, target, seconds)
            if current != expected:
                raise ValueError(note)
            payload = model_install.encode(current, seconds)
            return journal.start(client, payload, current, seconds, cancel, emit, reconnect=reconnect)

        self._model_operation("模型上传", work, expected_key=key)

    def _confirmed_model_recovery(self, actions):
        if self.background or self._runtime_blocked() or not self._model_channel_available() or not self.model_recovery:
            return None
        key, result = self.model_recovery
        return result if key == self._model_recovery_key() and result.action in actions else None

    def _continue_model_install(self):
        result = self._confirmed_model_recovery(("activate", "upload"))
        if not result or self._model_ota_pending():
            return
        key = self._model_recovery_key()
        source = None
        if result.action == "upload":
            original = Path(result.target.result)
            source = filedialog.askopenfilename(title="选择原训练结果或其完整备份", parent=self.root,
                                                initialdir=original.parent, initialfile=original.name,
                                                filetypes=[("训练结果", "*.json")])
            if not source:
                return
        message = result.message + f"\n魔杖 {key[0]} · 目标模型 {result.target.bundle_sha256[:12]}\n确认继续并重启？"
        if not messagebox.askyesno("继续上次模型安装", message, parent=self.root):
            return
        self._model_operation("模型上传", lambda j, c, stop, emit, reconnect:
                              j.continue_install(c, result, stop, emit, reconnect=reconnect, source=source),
                              expected_key=key)

    def _archive_model_install(self):
        result = self._confirmed_model_recovery(("archive",))
        key = self._model_recovery_key()
        if result and messagebox.askyesno("归档异常安装",
                                          "将再核对同一支魔杖确无待激活模型，然后归档本机记录。",
                                          parent=self.root):
            self._model_operation("归档模型安装", lambda j, c, *_: j.archive_abnormal(c, expected=result),
                                  expected_key=key)

    def _model_background_result(self, kind, value):
        result, key, host = value
        if key != self._model_recovery_key():
            self.notice("设备或地址已变化，已忽略旧模型任务的显示结果。")
            return
        status = None
        if kind == "核验模型安装":
            self.model_recovery = key, result
            message = result.message
            if result.action == "verified":
                status = result.status
        elif kind == "归档模型安装":
            message = f"本机安装记录已归档：{result}"
        else:
            status = result
        if status is not None:
            message = "已回读个人模型激活 · " + status["active_model_bundle_sha256"][:14]
            if self.host.get() != host:
                self.host.set(host)
            self.pinned_device_id = key[0]
            self.root.after(100, lambda: self._check(expected_id=key[0]) if self.host.get() == host else None)
        self.training_note.set(message)
        self.notice(message)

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
            + ("    ·    请先更新配套基础固件" if BUNDLE and self.linked and not self._direct_model_supported() else "")
        )
        self.refresh_jobs()

    def refresh_jobs(self):
        if not self._v4_ready:
            return
        pending = self._model_pending_file()
        try:
            directory = round_directory(self.directory.get().strip()) if self.directory.get().strip() else None
        except (OSError, ValueError):
            directory = None
        self.round_path.set(f"当前手势目录 · {directory}" if directory else "请选择可用的手势目录")
        file_actions = not (self.background or self.busy or self.critical)
        self.backup_round_button.configure(state="normal" if file_actions and directory else "disabled")
        self.restore_round_button.configure(state="normal" if file_actions else "disabled")
        retry = pending is not None and pending.is_file()
        free = not self.background and not self._runtime_blocked()
        if BUNDLE or retry or self._direct_model_supported():
            self.upload_button.configure(
                text="核验上次安装" if retry else "上传本轮模型…",
                state="normal" if self._model_channel_available() and free and (retry or self.result_path) else "disabled",
            )
        else:
            self.upload_button.configure(text="前往安装模型", state="normal" if free and self.result_path else "disabled")
        continuing = retry and self._confirmed_model_recovery(("activate", "upload")) and not self._model_ota_pending()
        archiving = retry and self._confirmed_model_recovery(("archive",))
        for button, visible in ((self.model_continue, continuing), (self.model_archive, archiving)):
            if visible:
                button.pack(side="left", padx=4)
            else:
                button.pack_forget()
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
        motion_problem = self._motion_problem()
        if motion_problem and not self.busy:
            for w in (*self.capture_buttons, *self.recollect_buttons, self.trial_button):
                w.configure(state="disabled")
                w.disabled_reason = motion_problem
        if self.page_name.get() == "手势训练" and self.busy in ("采集", "试练"):
            self.notice(self.phase.get())
        self.refresh_upgrade()
