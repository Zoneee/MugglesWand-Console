"""Device settings and four read/diagnostic views."""

import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox

from console.diagnostics.runtime_panel import RuntimePanel
from console.diagnostics.network_panel import NetworkPanel
from console.ui.components.controls import block, btn, enable, line, table, tabs
from console.ui.components.trace_view import StableTraceView
from console.device.device_client import DeviceError
from console.diagnostics.runtime_log import fields
from console.device import center_device as dev
from console.device.console_text import contains_password
from console.device.identity import inspect_device, verify_boot


class Panels:
    def _layout_logs(self, parent):
        self.log_tabs, (timeline, all_events, network, terminal) = tabs(
            parent, ["触发记录", "全部事件", "网络诊断", "交互终端"]
        )
        self.runtime = RuntimePanel(self, all_events)
        self.log_tabs.bind("<<NotebookTabChanged>>", self._page_changed)
        self.network_panel = NetworkPanel(network, self._network_check, export_path=self.session_path)
        self.network_panel.pack(fill="both", expand=True)
        self.timeline_key = None
        self.groups = {}
        top = block(timeline, "一次手势的执行过程")
        ttk.Label(top, textvariable=self.runtime.summary, style="Card.TLabel", wraplength=840).pack(
            anchor="w"
        )
        row = line(timeline)
        btn(row, "读取历史", lambda: self.runtime.request(True))
        self.observe_button = btn(row, "开始实时观察", self.runtime.observe)
        btn(row, "导出日志…", self.runtime.export)
        btn(row, "停止效果 / 退出模式", lambda: self._perform("stop"), side="right")
        self.timeline = table(
            timeline,
            [
                ("开机时长", 104),
                ("编号", 60),
                ("来源", 88),
                ("手势", 138),
                ("功能与灯效", 172),
                ("执行结果", 280),
            ],
        )
        self.timeline.bind("<<TreeviewSelect>>", self._detail)
        ttk.Label(timeline, textvariable=self.runtime.note, wraplength=850).pack(anchor="w", padx=12)
        self.timeline_text = tk.Text(
            timeline, wrap="word", relief="flat", bg="#edf3fb", height=10, padx=12, pady=10, state="disabled"
        )
        self.timeline_text.pack(fill="x", padx=10, pady=8)
        self._write_detail("点击读取历史或选择一条触发。未关联触发编号的系统事件请在「全部事件」查看。")
        self.log_commands = queue.Queue()
        self.cmd_history = []
        self.cmd_index = 0
        bar = line(terminal)
        self.log_switch = ttk.Checkbutton(
            bar, text="连接终端", variable=self.logs_enabled, command=self._logs_changed
        )
        self.log_switch.pack(side="left", padx=5)
        for name in ("help", "info", "ha", "debug crash"):
            btn(bar, name, lambda c=name: self._command(c))
        btn(bar, "清空", self._clear_device_log)
        btn(bar, "保存原始日志…", self._save_device_log)
        ttk.Label(
            terminal,
            text="TCP 8080 · 手动发送会直接操作设备。已隐藏已知的密码输出，按键序列请妥善保管。",
            style="Muted.TLabel",
        ).pack(anchor="w", padx=12)
        self.device_log = tk.Text(
            terminal,
            height=12,
            wrap="word",
            relief="flat",
            bg="#132238",
            fg="#e2edff",
            padx=12,
            pady=10,
            state="disabled",
        )
        self.device_log.pack(fill="both", expand=True, padx=8, pady=6)
        row = line(terminal)
        self.cmd_entry = ttk.Entry(row)
        self.cmd_entry.pack(side="left", expand=True, fill="x")
        self.cmd_entry.bind("<Return>", lambda _: self._command())
        for key, step in (("<Up>", -1), ("<Down>", 1)):
            self.cmd_entry.bind(key, lambda _, i=step: self._recall(i))
        btn(row, "发送命令", self._command, "Primary.TButton")
        btn(row, "命令指南", self._help)

    def _write_detail(self, text):
        self.timeline_text.configure(state="normal")
        self.timeline_text.delete("1.0", "end")
        self.timeline_text.insert("end", text)
        self.timeline_text.configure(state="disabled")

    def _detail(self, _=None):
        sel = self.timeline.selection()
        if sel and sel[0] in self.groups:
            self._write_detail("\n".join("    ".join(fields(row)) for row in self.groups[sel[0]]))

    def _timeline(self):
        rows = self.runtime.feed.rows
        key = (self.runtime.feed.cursor, len(rows))
        if self.timeline_key == key or self.runtime.paused:
            return
        self.timeline_key = key
        selected = self.timeline.selection()
        self.timeline.delete(*self.timeline.get_children())
        self.groups = {}
        for (device, boot, t), events in reversed(dev.group_events(rows).items()):
            iid = f"{device}-{boot}-{t}"
            self.groups[iid] = events
            self.timeline.insert("", "end", iid=iid, values=dev.describe_group(events))
        if self.groups:
            self.timeline.selection_set(
                selected[0] if selected and selected[0] in self.groups else next(iter(self.groups))
            )
            self._detail()
        else:
            self._write_detail("暂无手势记录。系统事件和未分类的独立事件见「全部事件」。")
        self.update_home()

    def open_trigger(self):
        self.go("运行日志")
        self.log_tabs.select(0)
        self.runtime.request()
        self._timeline()
        key = self.runtime.follow or getattr(self, "last_follow", None)
        if key:
            iid = f"{self._wand_id}-{key[0]}-{key[1]}"
            if iid in self.groups:
                self.timeline.selection_set(iid)
                self.timeline.see(iid)
                self._detail()

    def _logs_changed(self):
        if not self.logs_enabled.get() or self._log_thread:
            self._log_cancel.set()
            self.logs_enabled.set(False)
            return
        if not self.linked or self._runtime_blocked():
            self.logs_enabled.set(False)
            self._append_device_log("请先检查魔杖并结束占用任务。")
            return
        host, ident, gen = self.host.get(), self._wand_id, self._device_generation
        boot = self.boot()
        commands = self.log_commands = queue.Queue(maxsize=8)
        cancel = self._log_cancel = threading.Event()
        access, lifetime = self.device_access, self.connection_epoch.lifetime

        def receive():
            error = None
            try:
                lifetime.check()
                client = access.client(host, lifetime=lifetime)
                inspect_device(client, ident)
                verify_boot(client, boot)
                lifetime.check()
                access.terminal(
                    host,
                    cancel,
                    commands,
                    lambda text: self._queue_device_event("log_line", generation=gen, message=text),
                    lifetime=lifetime,
                )
            except Exception as exc:
                error = exc
            self._queue_device_event("log_done", generation=gen, error=error)

        self._log_thread = threading.Thread(target=receive, daemon=True, name="wand-terminal")
        self._log_thread.start()

    def _recall(self, direction):
        self.cmd_index = max(0, min(len(self.cmd_history), self.cmd_index + direction))
        self.cmd_entry.delete(0, "end")
        if self.cmd_index < len(self.cmd_history):
            self.cmd_entry.insert(0, self.cmd_history[self.cmd_index])
        return "break"

    def _command(self, command=None):
        text = (command or self.cmd_entry.get()).strip()
        if not text:
            return
        if not self._log_thread or self._log_cancel.is_set():
            self._append_device_log("请先连接终端。")
            return
        if len(text.encode()) > 255 or any(c in text for c in "\0\r\n"):
            self._append_device_log("仅允许一条不超过 255 字节的命令")
            return
        if self._runtime_blocked() or not self.linked:
            self._append_device_log("当前任务占用中或连接未核实")
            return
        if text not in ("help", "info", "ha", "ha status", "map list", "config list", "debug crash", "pov"):
            if not messagebox.askyesno(
                "执行终端命令",
                "命令将直接发送，可能变更配置、执行绑定或断开连接。确认发送？",
                parent=self.root,
            ):
                return
        try:
            self.log_commands.put_nowait(text)
        except queue.Full:
            self._append_device_log("发送队列忙，命令未发送")
            return
        if not contains_password(text):
            self.cmd_history = (self.cmd_history + [text])[-100:]
        self.cmd_index = len(self.cmd_history)
        self.cmd_entry.delete(0, "end")

    def _layout_settings(self, parent):
        head = block(parent, "魔杖设置")
        top = line(head, "Card.TFrame")
        self.state_read_button = btn(top, "读取设备状态", self._read_device, "Primary.TButton")
        self.resume_button = btn(top, "恢复识别偏好", self._resume)
        btn(top, "打开网页控制台", self.open_web)
        btn(top, "帮助与按键", self._help)
        ttk.Label(head, textvariable=self.device_status, style="CardMuted.TLabel", wraplength=905).pack(
            anchor="w"
        )
        self.device_tabs, (general, monitor, network, services) = tabs(
            parent, ["设备与电源", "运动数据", "无线网络", "蓝牙与智能家居"]
        )
        card = block(general, "即时生效 · 重启保留")
        bar = line(card, "Card.TFrame")
        self.recognition_switch = ttk.Checkbutton(
            bar, text="日常手势识别", variable=self.recognition_enabled, command=self._settings_changed
        )
        self.debug_switch = ttk.Checkbutton(
            bar,
            text="调试模式 · 保持唤醒与详细日志",
            variable=self.debug_enabled,
            command=self._settings_changed,
        )
        self.view_switch = ttk.Checkbutton(
            bar, text="查看运动数据（临时暂停识别）", variable=self.view_enabled, command=self._view_changed
        )
        self.switches = [self.recognition_switch, self.debug_switch, self.view_switch]
        for w in self.switches:
            w.pack(side="left", padx=6)
        self.telemetry_text = tk.StringVar(value="连接后可读取。完整遥测需要 4.4 固件。")
        ttk.Label(
            card, textvariable=self.telemetry_text, style="Card.TLabel", wraplength=855, justify="left"
        ).pack(anchor="w", pady=10)
        ops = block(general, "设备操作 · 可能断开连接")
        bar = line(ops, "Card.TFrame")
        self.managed_buttons = []
        for k in ("reboot", "sleep", "shutdown"):
            self.managed_buttons.append(btn(bar, dev.DISRUPTIVE[k], lambda key=k: self.service(key)))
        self.managed_buttons.append(btn(bar, "重置设备配置…", lambda: self.save_fields("reset")))
        btn(bar, "崩溃诊断 / 终端", self.open_terminal)
        self.management_note = tk.StringVar(value="4.3 固件可使用原网页控制台或终端，高级设置面板需 4.4。")
        ttk.Label(general, textvariable=self.management_note, wraplength=875).pack(anchor="w", padx=12, pady=4)
        self.view_toggle = ttk.Checkbutton(
            monitor,
            text="查看运动数据 · 关闭后按偏好恢复",
            variable=self.view_enabled,
            command=self._view_changed,
        )
        self.view_toggle.pack(anchor="w", padx=12, pady=6)
        self.motion_trace = StableTraceView(monitor)
        self.motion_trace.pack(fill="both", expand=True)
        self.controls = {}
        self.fields = {}
        self.field_values = {}
        self.password_buttons = {}
        self.password_states = {}
        self.password_values = {}
        self.revealed_password = None
        self.password_ticket = 0
        self.config_session = None
        self.config_issue = "尚未读取"
        self.config_conflicts = set()
        self.config_outcome_labels = {}
        self.config = None
        self.config_actions = []
        self.config_action_hint = tk.StringVar(self.root)
        self.network_live = tk.StringVar(value="当前网络 · 尚未连接")
        self.services_live = tk.StringVar(value="服务状态 · 尚未连接")
        self.device_tabs.bind("<<NotebookTabChanged>>", lambda _: self.hide_passwords(), add="+")
        for panel, title, keys, actions, clear in (
            (
                network,
                "家庭 Wi-Fi 和魔杖热点",
                ("wifi", "wifi-pass", "ap", "ap-pass"),
                ("ap", "sta"),
                "clear-wifi",
            ),
            (
                services,
                "蓝牙和 MQTT",
                ("ble", "mqtt", "mqtt-port", "mqtt-user", "mqtt-pass"),
                ("ble", "espnow"),
                "clear-mqtt",
            ),
        ):
            box = block(panel, title + "  ·  已保存的参数重启生效")
            row = line(box, "Card.TFrame")
            for k in actions:
                self.controls[k] = btn(row, dev.DISRUPTIVE.get(k, k.upper()), lambda key=k: self.service(key))
            self.managed_buttons.append(btn(row, "刷新设备设置", self.read_fields))
            if panel is services:
                self._layout_espnow_hint(box, show_refresh=True)
            ttk.Label(
                box,
                style="CardMuted.TLabel",
                textvariable=(self.network_live if panel is network else self.services_live),
            ).pack(anchor="w", padx=8)
            row = ttk.Frame(box, style="Card.TFrame")
            row.pack(side="bottom", fill="x", padx=8, pady=(3, 0))
            self.config_actions.append(
                btn(row, "保存设备设置", lambda items=keys: self.save_fields(items), "Primary.TButton")
            )
            self.config_actions.append(
                btn(row, "放弃本页修改", lambda items=keys: self.discard_config(items))
            )
            self.config_actions.append(
                btn(
                    row,
                    "清除家庭网络…" if clear == "clear-wifi" else "清除 MQTT…",
                    lambda key=clear: self.save_fields(key),
                )
            )
            ttk.Label(row, textvariable=self.config_action_hint, style="CardMuted.TLabel", wraplength=480).pack(
                side="left", fill="x", padx=5
            )
            ttk.Label(box, textvariable=self.management_note, style="CardMuted.TLabel", wraplength=860).pack(
                side="bottom", anchor="w", padx=8, pady=(3, 0)
            )
            ttk.Label(
                box,
                text="修改密码留空会保留原密码。需要核对时可点「显示」。",
                style="CardMuted.TLabel",
                wraplength=840,
            ).pack(side="bottom", anchor="w", padx=8)
            form = ttk.Frame(box, style="Card.TFrame")
            form.pack(fill="x", padx=8, pady=3)
            form.columnconfigure(1, weight=1)
            i = 0
            for k in keys:
                secret = k in dev.PASSWORD_FLAGS
                if secret:
                    ttk.Label(form, text=dev.CONFIG[k], style="Card.TLabel").grid(
                        row=i, column=0, sticky="w", padx=8
                    )
                    current = ttk.Frame(form, style="Card.TFrame")
                    current.grid(row=i, column=1, sticky="ew", pady=2)
                    self.password_states[k] = ttk.Label(current, style="Card.TLabel")
                    self.password_states[k].pack(side="left", padx=(0, 10))
                    self.password_values[k] = tk.StringVar()
                    self.password_buttons[k] = btn(
                        current, "显示", lambda key=k: self.show_password(key), side="right"
                    )
                    ttk.Entry(
                        current, textvariable=self.password_values[k], state="readonly", exportselection=False
                    ).pack(side="left", fill="x", expand=True)
                    i += 1
                ttk.Label(form, text="修改密码" if secret else dev.CONFIG[k], style="Card.TLabel").grid(
                    row=i, column=0, sticky="w", pady=1, padx=8
                )
                var = self.field_values[k] = tk.StringVar()
                self.fields[k] = ttk.Entry(form, show="*" if secret else "", textvariable=var)
                self.fields[k].grid(row=i, column=1, sticky="ew", pady=1)
                outcome = self.config_outcome_labels[k] = ttk.Label(form, style="CardMuted.TLabel")
                outcome.grid(row=i, column=2, sticky="w", padx=(8, 0))
                if secret:
                    var.trace_add("write", lambda *_, key=k: self._password_state(key))
                i += 1
        self.managed_buttons.extend(w for key, w in self.controls.items() if key != "espnow")
        self.hide_passwords()

    def _mgmt(self):
        return (
            self.linked and self.current_caps.get("management_version") == 1 and not self._runtime_blocked()
        )

    def _config_current(self):
        return bool(
            self.linked
            and not self.config_issue
            and self.config
            and self.config["device_id"] == self._wand_id
            and self.config["boot_id"] == self.boot()
        )

    def _password_state(self, key):
        flag = (self.config or {}).get(dev.PASSWORD_FLAGS[key])
        if self.config_issue:
            text = self.config_issue
            color = {"正在读取": "#225bd2", "读取失败": "#b91c1c", "保存待核对": "#a05214"}.get(
                text, "#63758a"
            )
        elif flag is True:
            text, color = "✓ 已设置", "#08734a"
        elif flag is False:
            text, color = "未设置", "#63758a"
        else:
            text, color = "当前固件未提供", "#63758a"
        if self.field_values[key].get():
            text, color = text + " · 新密码待保存", "#a05214"
        self.password_states[key].configure(text=text, foreground=color)

    def hide_passwords(self):
        self.password_ticket += 1
        self.revealed_password = None
        for key, view in self.password_values.items():
            self._password_state(key)
            flag = (self.config or {}).get(dev.PASSWORD_FLAGS[key])
            view.set("••••••••" if flag is True and not self.config_issue else "")
            self.password_buttons[key].configure(text="显示")

    def show_password(self, key):
        visible = self.revealed_password == key
        self.hide_passwords()
        if visible or not self._mgmt() or not self._config_current():
            return
        cfg, ticket = self.config, self.password_ticket
        if cfg.get(dev.PASSWORD_FLAGS[key]) is not True:
            return
        self.password_states[key].configure(text="正在读取", foreground="#225bd2")

        def apply(password):
            if ticket != self.password_ticket or cfg is not self.config or not self._config_current():
                return
            self._password_state(key)
            self.revealed_password = key
            self.password_values[key].set(password)
            self.password_buttons[key].configure(text="隐藏")
            self._config_note()

        access = self.device_access
        self._device_job("查看密码", lambda c: access.read_password(c, cfg, key), apply)

    def reset_config(self, *, clear=False, reason="尚未读取"):
        self.config_session = None
        self.config_issue = reason
        if clear:
            self.config = None
            self.config_conflicts.clear()
            self._show_config_outcomes({})
            for var in self.field_values.values():
                var.set("")
        self.hide_passwords()
        self.management_note.set("设备设置 · " + reason)

    def config_failed(self, error, *, saving=False):
        self.config_session = (self._wand_id, self.boot())
        self.config_issue = "保存待核对" if saving else "读取失败"
        self.hide_passwords()
        self.management_note.set(f"配置{self.config_issue}，已有输入已保留。请刷新设备设置 · {error}")

    def _show_config_outcomes(self, outcomes):
        for key, label in self.config_outcome_labels.items():
            status = outcomes.get(key)
            if status is None and "reset" in outcomes:
                status = outcomes["reset"]
            if status is None:
                status = outcomes.get("clear-" + key.split("-")[0])
            label.configure(text=("上次" + dev._SAVE_STATES[status]) if status else "")

    def _apply_config_save_error(self, error):
        confirmed = self._committed_config_fields(
            key for key, outcome in error.outcomes.items() if outcome == "confirmed"
        )
        if error.last_confirmed:
            self._set_config(error.last_confirmed, committed=confirmed)
        if error.identity_changed:
            self.mark_offline("设备身份或启动周期已变化，请重新检查")
        self._show_config_outcomes(error.outcomes)
        self.config_failed(str(error), saving=True)

    def _committed_config_fields(self, edits):
        names = set(edits)
        return [key for key in self.fields
                if key in names or "reset" in names or "clear-" + key.split("-")[0] in names]

    def read_fields(self):
        if not self._mgmt():
            return
        ident, boot = self._wand_id, self.boot()
        self.reset_config(reason="正在读取")
        self._device_job("读取配置", lambda c: dev.read_config(c, ident, boot), self._set_config)

    def _config_value(self, key):
        return "" if key in dev.PASSWORD_FLAGS else str((self.config or {}).get(key, ""))

    def discard_config(self, keys):
        for key in keys:
            self.field_values[key].set(self._config_value(key))
        self.config_conflicts.difference_update(keys)
        self.hide_passwords()
        self._config_note()

    def _config_note(self):
        if not self.config:
            return
        changed = [k for k, var in self.field_values.items() if var.get() != self._config_value(k)]
        self.config_conflicts.intersection_update(changed)
        missing = [name for k, name in dev.CONFIG.items() if dev.PASSWORD_FLAGS.get(k, k) not in self.config]
        note = f"已从魔杖读取 · 配置版本 {self.config['revision']} · 修改后需重启生效"
        if changed:
            note += f" · {len(changed)} 项本地修改已保留"
        if self.config_conflicts:
            note += " · 杖上配置已变化，请核对后再保存"
        if missing:
            note += "\n当前固件未提供 " + "、".join(missing)
        self.management_note.set(note)

    def _set_config(self, data, *, committed=()):
        if not self.linked or (data["device_id"], data["boot_id"]) != (self._wand_id, self.boot()):
            return
        old = self.config
        same = old and old["device_id"] == data["device_id"]
        if same and old["boot_id"] == data["boot_id"] and data["revision"] < old["revision"]:
            return
        pending = {
            k
            for k, var in self.field_values.items()
            if same and var.get() != self._config_value(k) and k not in committed
        }
        self.config_conflicts.intersection_update(pending)
        if (
            pending
            and not committed
            and (old["boot_id"], old["revision"]) != (data["boot_id"], data["revision"])
        ):
            self.config_conflicts.update(pending)
        self.config = data
        self.config_session = (data["device_id"], data["boot_id"])
        self.config_issue = ""
        for k, var in self.field_values.items():
            if k not in pending:
                var.set(self._config_value(k))
        self.hide_passwords()
        self._config_note()

    def save_fields(self, keys):
        if not self._mgmt():
            return
        if not self._config_current():
            self.management_note.set("请先读取此设备配置再修改。")
            return
        if isinstance(keys, str):
            edits = {keys: ""}
        else:
            edits = {k: self.fields[k].get() for k in keys if self.fields[k].get() != self._config_value(k)}
        if not edits:
            self.management_note.set("没有修改")
            return
        names = "、".join(dev.config_label(key) for key in edits)
        summary = [names]
        for k in edits.keys() & self.config_conflicts:
            current = "密码内容已隐藏" if k in dev.PASSWORD_FLAGS else self._config_value(k)
            summary.append(f"杖上配置已变化 · {dev.CONFIG[k]}（当前为 {current}），将采用本地输入。")
        config = self.config
        if any(k in dev.CONFIG and dev.PASSWORD_FLAGS.get(k, k) not in config for k in edits):
            self.management_note.set("当前固件未提供此字段，无法核对。请先刷新设备设置。")
            return
        if not messagebox.askyesno(
            "保存设备设置", "\n".join(summary) + "\n逐项写入，重启后生效。确认继续？", parent=self.root
        ):
            return
        if self.config is not config or not self._config_current():
            self.notice("配置已改变，请重新核对")
            return
        self.hide_passwords()

        def work(client):
            try:
                return dev.save_config(client, config, edits)
            except dev.ConfigSaveError as error:
                return error

        def applied(value):
            if isinstance(value, dev.ConfigSaveError):
                self._apply_config_save_error(value)
                return
            self._set_config(value, committed=self._committed_config_fields(edits))
            self._show_config_outcomes(dict.fromkeys(edits, "confirmed"))
            self.management_note.set("配置已保存并回读，重启生效。")

        self._device_job("保存设备设置", work, applied, verify_id=self._wand_id)

    def _layout_espnow_hint(self, parent, *, show_refresh=False):
        if not hasattr(self, "espnow_hint"):
            self.espnow_hint = tk.StringVar(self.root)
            self._espnow_result = None
        row = ttk.Frame(parent)
        row.pack(fill="x", padx=10, pady=(1, 4))
        btn(row, "查看连接要求", self._espnow_requirements, side="right")
        if show_refresh:
            btn(row, "刷新状态", self._read_device, side="right")
        text = ttk.Label(row, textvariable=self.espnow_hint)
        text.pack(fill="x", expand=True)
        text.bind("<Configure>", lambda event: text.configure(wraplength=event.width))

    def _espnow_requirements(self):
        channel = self.radio_channel if self.linked and not self.network_error else None
        shown_channel = str(channel) if type(channel) is int and channel > 0 else "暂时无法读取"
        guidance = (
            "在「模拟面板」选「热点正常」，点「应用场景」，回到主窗点「检查」。"
            if self.simulated else
            "在「魔杖设置 → 无线网络 → 当前运行」查看信道。连接兼容网络后，重新检查魔杖。"
        )
        self.report("设备直连连接要求",
                    "信道是 Wi-Fi 使用的无线频道。开启 ESP-NOW 需要 1 号频道以及支持桌面设备管理的固件。"
                    + f"\n当前信道：{shown_channel}。\n\n{guidance}")

    def _espnow_state(self):
        value = self.telemetry.get("espnow") if self.linked else None
        value = value if type(value) is bool else None
        mismatch = "mismatch_sim" if self.simulated else "mismatch_real"
        if not self.linked:
            checked = self.checked_session
            return value, "unsupported" if checked is not None and not checked.features.control else "offline", False
        if self.current_caps.get("management_version") != 1:
            return value, "unsupported", False
        if self.background == "编译":
            return value, "compiling", False
        if self._runtime_blocked():
            waiting = self._device_job_active and self.device_job == dev.ESPNOW_JOB
            return value, "waiting" if waiting else "busy", False
        if value is None:
            return value, "unknown", False
        outcome = self._espnow_result
        if outcome and outcome[0] == self._device_generation:
            _, code, expected = outcome
            if code == "unconfirmed" and value is expected:
                code = "open" if expected else "closed"
                self._espnow_result = (outcome[0], code, expected)
            if code == "unconfirmed":
                return value, code, False
            if code == "channel" and not value:
                return value, mismatch, False
            if code == "unknown" and not value:
                return value, "unknown", False
        if value is False and self.telemetry.get("espnow_allowed") is not True:
            return value, mismatch if self.telemetry.get("espnow_allowed") is False else "unknown", False
        if outcome and outcome[0] == self._device_generation:
            _, code, expected = outcome
            if (code in ("open", "closed") and value is expected) or code == "failed":
                return value, code, True
        return value, "ready", True

    def _refresh_espnow(self):
        value, code, allowed = self._espnow_state()
        hint = dev.ESPNOW_HINTS[code]
        if self.espnow_hint.get() != hint:
            self.espnow_hint.set(hint)
        for button in (self.quick_services[1], self.controls["espnow"]):
            if button.cget("text") != dev.ESPNOW_LABELS[value]:
                button.configure(text=dev.ESPNOW_LABELS[value])
            enable(button, allowed, hint)

    def service(self, key):
        if key == "espnow":
            _, code, allowed = self._espnow_state()
            if not allowed:
                self.notice(dev.ESPNOW_HINTS[code])
                return
        if not self._mgmt():
            self.notice("此操作需要 4.4 固件和已核实的空闲设备")
            return
        ident, boot = self._wand_id, self.boot()
        enabled = None
        if key in dev.DISRUPTIVE:
            hint = {
                "ap": "请随后连接魔杖热点。",
                "sta": "请随后连接家庭 Wi-Fi。",
                "sleep": "唤醒后重新检查。",
                "shutdown": "下次开机后重新检查。",
            }.get(key, "重启后请重新检查。")
            if not messagebox.askyesno(
                dev.DISRUPTIVE[key], "当前连接将断开。" + hint + "确认继续？", parent=self.root
            ):
                return
        else:
            if key not in self.telemetry:
                return
            enabled = not self.telemetry[key]

        def applied(result):
            if result is None:
                self.mark_offline("已请求" + dev.DISRUPTIVE[key] + "，" + hint)
            else:
                self.telemetry = result
                if key == "espnow":
                    self._espnow_result = (self._device_generation, "open" if enabled else "closed", enabled)
                self.update_home()

        if key == "espnow":
            self._espnow_result = (self._device_generation, "waiting", enabled)
        self._device_job(
            dev.ESPNOW_JOB if key == "espnow" else "设备操作",
            lambda c: dev.action(c, ident, boot, key, enabled), applied, verify_id=ident
        )

    def open_web(self):
        try:
            self.device_access.open_web(self.host.get())
        except (ValueError, DeviceError) as error:
            self.notice(str(error))

    def open_terminal(self):
        self.go("运行日志")
        self.log_tabs.select(3)

    def _help_summary(self):
        self.report(
            "魔杖操作指南",
            "单击底部按钮退出特殊模式，双击切换家庭 Wi-Fi 和魔杖热点，长按关机。\n"
            "日常识别会执行绑定。查看运动数据、采集和电脑试练临时占用传感器，异常断开后需手动恢复。\n"
            "试播手势执行杖上绑定，试播编辑包含草稿中的外部功能。看到光绘紫灯请停稳，再直线平扫一次。\n\n"
            "交互终端   使用 ↑ ↓ 调用历史，回车发送。原始输出可能包含密码。\n"
            "help   命令列表      info   设备、电量和网络      ha   MQTT 信息\n"
            "debug on/off   调试偏好      debug crash   崩溃报告\n"
            "imu   旧版数据输出      stop   中断并暂停      inference   开启识别并恢复\n"
            "gesture 0..12   完整模拟手势      pov   图案目录      map list   功能列表\n"
            "ble / espnow   切换服务      network ap / network sta   切换网络\n"
            "config list   配置明文      reboot / sleep / shutdown   重启、休眠、关机\n"
            "ota   仅进入升级模式。日常安装请在「模板与固件」中完成。",
        )
