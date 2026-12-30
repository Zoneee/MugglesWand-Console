"""Local model inventory, background jobs and the guided upgrade workflow."""

from copy import deepcopy
import os
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from console.ui.components.controls import btn, block, line, table
from console.storage.paths import BUNDLE
from console.storage.io import atomic_json
from console.firmware import upgrade_flow as flow
from console.capture.smooth_preprocessing import validate_seconds
from console.simulation import templates as simulation_templates, upgrade as simulation_upgrade


class Upgrade:
    def _layout_upgrade(self, parent):
        self.pending_file = self.storage / "pending-ota.json"
        self.prepared = None
        instruction = ("首次准备请选所有者提供的本地基础固件 .bin。个人模型从手势训练页上传。"
                       if BUNDLE else "先选择更新内容。仅编译会生成电脑文件，安装才会写入魔杖。")
        self.job_detail = tk.StringVar(value=instruction)
        self.install_info = tk.StringVar()
        self.job_action = tk.StringVar(value=flow.ACTIONS["file" if BUNDLE else "network"])
        self.files = {}
        self._scan_ticket = 0
        self.job_progress = tk.DoubleVar()
        box = block(parent, "模型库与固件库")
        top = line(box, "Card.TFrame")
        btn(top, "重新扫描", self.scan_library)
        btn(top, "查看详情", self.file_detail)
        btn(top, "用此模型试练", self.diagnostic)
        btn(top, "使用选中版本", self.pick_history)
        btn(top, "选择固件文件…", self._raw_upload)
        self.demo_upgrade = ttk.Button(top, text="选择模拟升级", command=self._select_demo_upgrade)
        self.demo_templates = ttk.Button(top, text="同步模拟模板…", command=self._sync_simulation_templates)
        self.template_readback = tk.StringVar()
        self.template_readback_label = ttk.Label(box, textvariable=self.template_readback, style="Card.TLabel")
        self.file_tree = table(
            parent,
            [("类型", 59), ("版本 / 目录", 224), ("识别", 65), ("模型包", 113), ("使用状态与数据来源", 340)],
            height=6,
        )
        self.file_tree.bind("<Double-1>", lambda _: self.file_detail())
        job = block(parent, "升级向导   ·   选择内容 → 核对与准备 → 安装 → 回读")
        bar = line(job, "Card.TFrame")
        self.action_box = ttk.Combobox(
            bar, values=[flow.ACTIONS["file"]] if BUNDLE else list(flow.ACTIONS.values()),
            state="readonly", textvariable=self.job_action, width=27
        )
        self.action_box.pack(side="left")
        self.action_box.bind("<<ComboboxSelected>>", lambda _: self._invalidate_job())
        if not BUNDLE:
            ttk.Label(bar, text="  目标秒数", style="Card.TLabel").pack(side="left")
            ttk.Spinbox(bar, from_=1, to=5, increment=0.5, textvariable=self.seconds, width=5).pack(
                side="left", padx=3
            )
            self.compile_button = btn(bar, "仅编译固件", self._compile, "Primary.TButton")
        self.install_button = btn(bar, "安装固件…", self._install, "Save.TButton")
        self.resume_ota = btn(bar, "继续上次升级", lambda: self._install(True))
        self.verify_button = btn(bar, "回读核验", lambda: self.verify_pending(True))
        ttk.Label(job, textvariable=self.install_info, style="Card.TLabel", wraplength=880).pack(
            anchor="w", padx=8
        )
        self.upgrade_bar = ttk.Progressbar(job, maximum=100, variable=self.job_progress)
        self.upgrade_bar.pack(fill="x", padx=8, pady=7)
        self.result_label = ttk.Label(job, textvariable=self.job_detail, style="Blue.TLabel", wraplength=880)
        self.result_label.pack(anchor="w", padx=8)
        bottom = line(parent)
        btn(bottom, "查看任务详情", lambda: self.report("任务日志", "\n".join(self.job_log[-140:])))
        self.check_details = btn(bottom, "查看核验详情", self.show_verification)
        btn(bottom, "清除已核对的任务记录", self.archive_job)
        self.upgrade_hint = tk.StringVar()
        ttk.Label(bottom, textvariable=self.upgrade_hint, wraplength=395).pack(side="left", padx=6)
        self.last_verification = None
        self.job_log = []
        self.chosen = None
        self._pending_label()

    def _upgrade_target_available(self):
        if self.linked:
            return True
        session = self.checked_session
        return bool(self.simulated and session and session.host == self.host.get()
                    and not session.features.control and self.connection_mode == "normal")

    def _pending_label(self):
        try:
            self.pending = flow.read(self.pending_file) if self.pending_file.exists() else None
        except (OSError, ValueError):
            self.pending = {"stage": "damaged"}
        stage = (self.pending or {}).get("stage")
        self.upgrade_hint.set(
            {
                "waiting": "上次尚未写入，连接魔杖 OTA 热点后可继续",
                "received": ("模拟设备已接收，正在查找原设备并核验" if self.simulated
                             else "设备已接收。请切回家庭 Wi-Fi，查找魔杖并核验"),
                "uncertain": "写入结果未知，仅可回读，禁止重复上传",
                "verified": "已核验安装及绑定",
                "damaged": "记录异常，请先核对实际设备",
            }.get(stage, "模拟升级只在写入前可取消。" if self.simulated
                  else "只在写入前可取消。热点需要手动切换。")
        )

    def _invalidate_job(self):
        self.prepared = None
        self.install_info.set("选择本地基础固件并核对目标设备。" if BUNDLE
                              else "保留升级和安装光绘沿用设备时长。个人模型、组合更新和调整时长使用目标秒数。")
        self.refresh_upgrade()

    def refresh_upgrade(self):
        free = not self.background and not self._runtime_blocked()
        waiting = (self.pending or {}).get("stage")
        if self.simulated and hasattr(self.device_access, "prepare_demo_upgrade"):
            if not self.demo_upgrade.winfo_manager():
                self.demo_upgrade.pack(side="left", padx=4)
            if not self.demo_templates.winfo_manager():
                self.demo_templates.pack(side="left", padx=4)
            self.demo_upgrade.configure(state="normal" if self._upgrade_target_available() and free else "disabled")
            self.demo_templates.configure(state="normal" if self.linked and free else "disabled")
            active = self.current_caps.get("simulation_template") if self.linked else None
            if active:
                self.template_readback.set(
                    f"设备活动模拟模板 · {active['count']} 个 · {active['sha256'][:12]} · {active['seconds']:g} 秒"
                )
                self.template_readback_label.pack(anchor="w", padx=8)
            else:
                self.template_readback_label.pack_forget()
        else:
            self.demo_upgrade.pack_forget()
            self.demo_templates.pack_forget()
            self.template_readback_label.pack_forget()
        self.check_details.configure(
            state="normal"
            if self.last_verification or (self.pending or {}).get("verification")
            else "disabled"
        )
        if not BUNDLE:
            self.compile_button.configure(
                state="normal" if free and not self.simulated and self.job_action.get() != flow.ACTIONS["file"] else "disabled"
            )
        self.install_button.configure(
            state="normal"
            if free and self._upgrade_target_available() and self.prepared and waiting in (None, "verified")
            else "disabled"
        )
        self.resume_ota.configure(
            state="normal"
            if waiting == "waiting"
            and not self.background
            and not self.busy
            and not self._device_job_active
            and not self._finder
            else "disabled"
        )
        self.verify_button.configure(
            state="normal" if self.pending and self.linked and free and waiting != "damaged" else "disabled"
        )
        if self.background:
            self.action_box.configure(state="disabled")
        else:
            self.action_box.configure(state="readonly")

    def scan_library(self):
        try:
            directory = self.session_path(self.directory.get())
        except ValueError as error:
            self.notice(str(error))
            return
        self.upgrade_hint.set("正在核对本地模型和固件摘要…")
        self._scan_ticket += 1
        ticket = self._scan_ticket
        storage, mailbox = self.storage, self.center_queue
        simulated = self.simulated

        def scan():
            try:
                result = flow.inventory(directory, storage, include_history=not simulated)
            except Exception as exc:
                result = exc
            mailbox.put(("scan", ticket, result))

        threading.Thread(target=scan, daemon=True, name="model-inventory").start()

    def show_scan(self, ticket, result):
        if ticket != self._scan_ticket:
            return
        if isinstance(result, Exception):
            self.notice(result)
            return
        self._pending_label()
        self.files = {str(i): record for i, record in enumerate(result)}
        self.file_tree.delete(*self.file_tree.get_children())
        for i, r in self.files.items():
            match = (
                "杖上同模型 · "
                if self.linked and r["bundle"] and self.current_caps.get("model_bundle_sha256") == r["bundle"]
                else ""
            )
            self.file_tree.insert(
                "",
                "end",
                iid=i,
                values=(
                    r["kind"],
                    r["title"],
                    str(r["seconds"]) + " 秒",
                    (r["bundle"] or "未标识")[:11],
                    match + r["note"],
                ),
            )

    def _file(self):
        sel = self.file_tree.selection()
        if not sel:
            self.notice("请先在表中选择模型或固件")
            return
        return self.files[sel[0]]

    def file_detail(self):
        item = self._file()
        if item:
            text = f"{item['kind']} · {item['title']}\n{item['path']}\n\n{item['profile']} · {item['seconds']} 秒\n{item['note']}\n模型包 {item['bundle']}"
            if item.get("sha"):
                text += "\n镜像 SHA-256  " + item["sha"]
            if "counts" in item:
                text += "\n\n" + "\n".join(
                    f"手势 {i}    {'个人' if str(i) in item['source'] else '原版'}    {count} 条"
                    for i, count in item["counts"].items()
                )
            self.report("版本详情", text)

    def diagnostic(self):
        row = self._file()
        if not row:
            return
        matched = next(
            (r for r in self.files.values() if r["kind"] == "模型" and r["bundle"] == row["bundle"]), None
        )
        if not matched or matched["profile"] not in ("smooth100-v3", "resample100-v2"):
            self.notice("此版本没有电脑试练所需的匹配模型及预处理")
            return
        self.diagnostic_path = Path(matched["path"])
        self.trial_info.set("已选择诊断模型 " + matched["title"] + "，不更改上传版本")
        self.go("手势训练")
        self._train_tab("识别试练")

    def pick_history(self):
        row = self._file()
        if not row:
            return
        if row["kind"] == "模型":
            if BUNDLE:
                self.notice("请从「手势训练」上传本轮模型或继续上次模型安装。")
                self.go("手势训练")
                self._train_tab("模型训练")
                return
            self.chosen = Path(row["path"])
            self.job_action.set(flow.ACTIONS["history"])
            self._invalidate_job()
            self.job_detail.set(f"已选择 {row['title']} · {row['note']}，将按所选秒数编译。")
        else:
            self._select_image(Path(row["path"]), row)

    def _raw_upload(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="选择 ESP32-S3 应用镜像", filetypes=[("应用固件", "*.bin")]
        )
        if path:
            known = next((v for v in self.files.values() if Path(v["path"]) == Path(path)), None)
            self._select_image(Path(path), known)

    def _sync_simulation_templates(self):
        if not self.simulated or not self.linked or self._runtime_blocked():
            return
        try:
            directory, seconds = self.sample_directory(self.directory.get()), self._duration()
        except (ValueError, OSError) as error:
            self.notice(str(error))
            return
        access, identity = self.device_access, self._wand_id
        lifetime = self.connection_epoch.lifetime

        def confirm(plan):
            target, package = plan
            expected = simulation_templates.validate(package, identity)
            if not messagebox.askyesno(
                "同步模拟模板", f"设备 {identity} · {expected['count']} 个模板 · {seconds:g} 秒\n"
                f"槽位 {', '.join(map(str, expected['slots']))}\n同步后模拟魔杖将重启并回读。",
                parent=self.root,
            ):
                return

            def finish(host):
                self.job_detail.set(f"模拟模板同步并重启回读通过 · {identity} · {expected['sha256'][:12]} · {seconds:g} 秒")
                self.notice(self.job_detail.get())
                self._reconnect_simulated_upgrade(host, identity)

            self._device_job(
                "同步并回读模拟模板",
                lambda client: simulation_templates.install_sync(access, client, target, package, lifetime),
                finish, verify_id=identity,
            )

        self._device_job(
            "核对已采纳的模拟样本",
            lambda client: simulation_templates.prepare_sync(client, identity, directory, seconds),
            confirm, verify_id=identity,
        )

    def _reconnect_simulated_upgrade(self, host, identity):
        if host != self.host.get():
            self.host.set(host)
        self._after_device(100, lambda: self._check(expected_id=identity))

    def _select_demo_upgrade(self):
        if not self._upgrade_target_available() or self._runtime_blocked():
            return
        try:
            seconds = self._duration()
        except (ValueError, OSError) as error:
            self.notice(str(error))
            return
        prepare = self.device_access.prepare_demo_upgrade
        identity, storage = self._wand_id, self.storage
        self.job_action.set(flow.ACTIONS["file"])
        self._invalidate_job()
        self._device_job("核对模拟升级", lambda c: prepare(c, identity, storage, seconds), self._prepared, verify_id=identity)

    def _select_image(self, path, known):
        try:
            path = path.expanduser().resolve() if self.simulated else self.session_path(path)
        except ValueError as error:
            self.notice(str(error))
            return
        if not self._upgrade_target_available() or self._runtime_blocked():
            self.notice("安装前先检查魔杖，处于 OTA 时使用继续上次升级")
            return
        self.job_action.set(flow.ACTIONS["file"])
        self._invalidate_job()
        identity, storage = self._wand_id, self.storage
        if self.simulated:
            prepare = self.device_access.prepare_file_upgrade
            work = lambda c: prepare(c, identity, storage, path, known)
        else:
            work = lambda c: flow.file_job(path, flow.capture_device(c, identity), storage, known)
        self._device_job("核对已有镜像", work, self._prepared)

    def _deploy(self, action):
        pending_model = self._model_pending_file() if action == "model" else None
        if action == "model" and (BUNDLE or self._direct_model_supported() or
                                  (pending_model is not None and pending_model.is_file())):
            self._upload_model()
            return
        if BUNDLE:
            self.go("模型与固件")
            self.notice("此包从本地 .bin 安装基础固件。")
            return
        self.go("模型与固件")
        self.job_action.set(flow.ACTIONS[{"color": "combo", "support": "seconds"}.get(action, action)])
        self._invalidate_job()
        self.job_detail.set("先点击「仅编译固件」准备并查看变更，确认后再安装。")

    def _upload_pov(self):
        if self.page_name.get() == "手势与效果":
            self.return_to_gesture = (self._binding_id, int(self.binding_gesture.get()))
            self._persist()
        self._deploy("pov")

    def _compile(self):
        if BUNDLE:
            self.notice("请选择本地基础固件 .bin。")
            return
        if self.simulated:
            self.notice("模拟模式请使用「选择模拟升级」。")
            return
        if self.background or self._runtime_blocked():
            return
        action = next(k for k, v in flow.ACTIONS.items() if v == self.job_action.get())
        try:
            seconds = validate_seconds(self.seconds.get())
            directory = self.sample_directory(self.directory.get())
            model = self.chosen if action == "history" else self.result_path
            assets = deepcopy(self._pov_library)
            ident = self._wand_id if self.linked else ""
            host = self.host.get()
            if action in ("model", "combo") and not model:
                raise ValueError("请先完成本轮训练")
            if action == "history" and not model:
                raise ValueError("请选择完整历史模型，点击使用选中版本")
            if action in ("combo", "pov") and (self.draft_asset or self._draft_source):
                raise ValueError("请先保存或放弃光绘草稿")
        except ValueError as exc:
            self.job_detail.set(str(exc))
            return
        self._invalidate_job()

        access, lifetime = self.device_access, self.connection_epoch.lifetime
        storage = self.storage

        def work(cancel, emit):
            lifetime.check()
            target = flow.capture_device(access.client(host, lifetime=lifetime), ident) if ident else None
            return access.build_firmware(target, action, directory, seconds, storage, assets, model, cancel, emit)

        self.start_background("编译", work)

    def _prepared(self, job):
        self.prepared = job
        t = job["target"]
        caps = t["caps"] if t else {}
        expected = job["expected"]

        def compare(field, target):
            old = caps.get(field) or ""
            new = expected.get(target) or ""
            return f"{old[:10] or '待查'} → {new[:10] or '待查'}" + (
                " 保留" if new and old == new else " 更换或待查"
            )

        self.install_info.set(
            f"模型 {compare('model_bundle_sha256', 'bundle')}    光绘 {compare('pov_library_sha256', 'pov')}\n"
            f"识别 {caps.get('inference_max_motion_ms', 0) / 1000:g} → {expected.get('seconds') or '待查'} 秒  ·  绑定和开关将在重启后核对  ·  镜像 {job['digest'][:14]}"
        )
        if job.get("simulation_route"):
            self.install_info.set(f"{job['simulation_route']} · " + self.install_info.get())
        self.job_detail.set("固件已准备好，尚未写入。" + job["file"])
        self.refresh_upgrade()

    def _install(self, resume=False):
        if (
            self.background
            or self.busy
            or self.critical
            or self._finder
            or self._device_job_active
            or self._view_thread
        ):
            return
        job = deepcopy(self.pending if resume else self.prepared)
        if not job:
            return
        if not job.get("target"):
            ident, storage = self._wand_id, self.storage

            def attach(c):
                target = flow.capture_device(c, ident)
                flow.file_job(job["file"], target, storage)
                flow.preflight(job)
                return dict(job, target=target)

            self._device_job("核对离线构建目标", attach, self._prepared, verify_id=ident)
            return
        target = job["target"]
        model_pending = self._model_pending_file()
        if (self._wand_id == target["id"] and self._direct_model_supported()
                and model_pending is not None and model_pending.is_file()):
            self.notice("这支魔杖有待核验的个人模型安装，请先到「手势训练」处理。")
            return
        if (
            not resume
            and self.return_to_gesture
            and self.return_to_gesture[0] == target["id"]
            and job["action"] == "pov"
        ):
            job["return_row"] = self.return_to_gesture[1]
        if not resume and (not self._upgrade_target_available() or self._wand_id != target["id"]):
            self.job_detail.set("请连接准备任务时的同一支魔杖")
            return
        message = "请先手动连接已进入 OTA 的魔杖热点。\n" if resume else self.install_info.get() + "\n"
        message += f"\n设备 {target['id']}\n{job['file']}\n镜像 SHA-256\n{job['digest']}\n\n确认安装？写入时不能中断，请保持供电。"
        if not messagebox.askyesno("继续上次升级" if resume else "安装固件", message, parent=self.root):
            return
        host = self.host.get()
        access, lifetime = self.device_access, self.connection_epoch.lifetime
        pending_file = self.pending_file
        self._log_cancel.set()
        self.wizard_running = True
        self.start_background(
            "安装",
            lambda cancel, emit: access.install_firmware(
                job, access.client(host, lifetime=lifetime), host, pending_file, cancel, emit,
                resume=resume, lifetime=lifetime,
            ),
        )

    def show_verification(self):
        result = self.last_verification or (self.pending or {}).get("verification")
        if not result:
            return
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(result["checked_at"]))
        rows = [f"设备 {result['device_id']}  ·  {when}", ""]
        for name, passed in result["checks"].items():
            rows.append({True: "✓ ", False: "× ", None: "待核实 · "}[passed] + name)
            if name == "已安装固件核对":
                rows.append("    " + result["detail"])
            if name == "模型包" and result.get("model_bundle_sha256"):
                rows.append("    设备回报 " + result["model_bundle_sha256"])
        self.report("安装核验详情", "\n".join(rows))

    def verify_pending(self, manual=False):
        self._pending_label()
        job = self.pending
        if not job or not job.get("target") or not self._wand_id:
            return
        if job["stage"] not in ("received", "uncertain") and not manual:
            return
        if job["target"]["id"] != self._wand_id:
            self.job_detail.set("当前连接的设备与升级目标不一致，请连接原魔杖核验")
            self.result_label.configure(foreground="#b91c1c")
            self.notice(self.job_detail.get())
            return
        if self._runtime_blocked():
            return

        def done(result):
            if not self.pending_file.exists() or flow.read(self.pending_file) != job:
                self.notice("安装任务已改变，已忽略过期回读")
                self._pending_label()
                return
            self.last_verification = result
            checks = result["checks"]
            ok = all(checks.values())
            if ok:
                atomic_json(
                    self.pending_file, dict(job, stage="verified", checks=checks, verification=result), newline=os.linesep
                )
                self._pending_label()
                if self.simulated:
                    self.job_progress.set(100)
                parts = ["✓ 模拟固件升级核验通过" if self.simulated else "✓ 固件升级核验通过"]
                if result["firmware"]:
                    parts.append(result["firmware"].split("+runtime")[-1])
                if result["model"] in ("personal", "builtin"):
                    parts.append("个人模型" if result["model"] == "personal" else "内置模型")
                if result["seconds"]:
                    parts.append(f"{result['seconds'] / 1000:g} 秒")
                parts.extend(("13 行绑定、光绘与偏好已保留", "可查看核验详情"))
                self.result_label.configure(foreground="#08734a")
                self.job_detail.set(" · ".join(parts))
                if type(job.get("return_row")) is int and job["return_row"] in range(13):
                    self.restore_selection = (job["target"]["id"], job["return_row"])
                    self.go("手势与效果")
                    self.return_to_gesture = None
                    self.want_bindings = True
            else:
                failed = [k for k, v in checks.items() if v is False]
                unknown = [k for k, v in checks.items() if v is None]
                self.result_label.configure(foreground="#b91c1c" if failed else "#a05214")
                message = (
                    ("与安装记录不一致 · " + "、".join(failed))
                    if failed
                    else ("暂时无法核实 · " + "、".join(unknown))
                )
                self.job_detail.set(message + " · 请查看核验详情")
            self.notice(self.job_detail.get())

        verify = simulation_upgrade.verify if self.simulated and job.get("simulation_version") else flow.verification_report
        self._device_job("核验安装与绑定", lambda c: verify(job, c), done)

    def archive_job(self):
        if self.background or not self.pending:
            return
        if self.simulated and self.pending["stage"] in ("received", "uncertain") and not self.last_verification:
            self.notice("请先回读原模拟魔杖，再归档结果未明的任务。")
            return
        if not messagebox.askyesno(
            "归档任务", "不会再次上传。请先核对实际设备，确认归档本次记录？", parent=self.root
        ):
            return
        path = flow.make_run_dir(self.storage, "history")
        self.pending_file.replace(path / "ota.json")
        self.last_verification = None
        self._pending_label()
        self.prepared = None
