"""Local model inventory, background jobs and the guided upgrade workflow."""

from copy import deepcopy
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from center_panels import btn, block, line, table
from app_paths import BUNDLE, round_directory
from workflow import atomic_json
import model_install
import wand_discovery
import upgrade_flow as flow
from preprocessing_v3 import validate_seconds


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

    def _pending_label(self):
        try:
            self.pending = flow.read(self.pending_file) if self.pending_file.exists() else None
        except (OSError, ValueError):
            self.pending = {"stage": "damaged"}
        stage = (self.pending or {}).get("stage")
        self.upgrade_hint.set(
            {
                "waiting": "上次尚未写入，连接魔杖 OTA 热点后可继续",
                "received": "设备已接收。请切回家庭 Wi-Fi，查找魔杖并核验",
                "uncertain": "写入结果未知，仅可回读，禁止重复上传",
                "verified": "已核验安装及绑定",
                "damaged": "记录异常，请先核对实际设备",
            }.get(stage, "只在写入前可取消。热点需要手动切换。")
        )

    def _invalidate_job(self):
        self.prepared = None
        self.install_info.set("选择本地基础固件并核对目标设备。" if BUNDLE
                              else "保留升级和安装光绘沿用设备时长。个人模型、组合更新和调整时长使用目标秒数。")
        self.refresh_upgrade()

    def refresh_upgrade(self):
        free = not self.background and not self._runtime_blocked()
        waiting = (self.pending or {}).get("stage")
        self.check_details.configure(
            state="normal"
            if self.last_verification or (self.pending or {}).get("verification")
            else "disabled"
        )
        if not BUNDLE:
            self.compile_button.configure(
                state="normal" if free and self.job_action.get() != flow.ACTIONS["file"] else "disabled"
            )
        self.install_button.configure(
            state="normal"
            if free and self.linked and self.prepared and waiting in (None, "verified")
            else "disabled"
        )
        self.resume_ota.configure(
            state="normal"
            if waiting == "waiting"
            and not self.background
            and not self.busy
            and not self._v4_busy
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
        directory = Path(self.directory.get()).expanduser()
        self.upgrade_hint.set("正在核对本地模型和固件摘要…")
        self._scan_ticket += 1
        ticket = self._scan_ticket
        storage, mailbox = self.storage, self.center_queue

        def scan():
            try:
                result = flow.inventory(directory, storage)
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

    def _select_image(self, path, known):
        if not self.linked or self._runtime_blocked():
            self.notice("安装前先检查魔杖，处于 OTA 时使用继续上次升级")
            return
        self.job_action.set(flow.ACTIONS["file"])
        self._invalidate_job()
        identity = self._wand_id
        self._device_job(
            "核对已有镜像",
            lambda c: flow.file_job(path, flow.capture_device(c, identity), self.storage, known),
            self._prepared,
        )

    def _deploy(self, action):
        if BUNDLE:
            if action == "model":
                self._upload_model()
            else:
                self.go("模型与固件")
                self.notice("此包从本地 .bin 安装基础固件。")
            return
        self.go("模型与固件")
        self.job_action.set(flow.ACTIONS[{"color": "combo", "support": "seconds"}.get(action, action)])
        self._invalidate_job()
        self.job_detail.set("先点击「仅编译固件」准备并查看变更，确认后再安装。")

    def _model_pending_file(self):
        identity = self._wand_id
        if isinstance(identity, str) and model_install.IDENTITY.fullmatch(identity):
            return self.storage / "model-installs" / (identity + ".json")
        return None

    def _upload_model(self):
        if self.background or self._runtime_blocked():
            return
        if not self.linked:
            self.notice("请先通过局域网连接魔杖。")
            return
        if not model_install.supports(self.current_caps):
            self.go("模型与固件")
            self.job_detail.set(model_install.UPGRADE_MESSAGE)
            self.notice(model_install.UPGRADE_MESSAGE)
            return
        identity, host = self._wand_id, self.host.get()
        pending = self._model_pending_file()
        try:
            if pending is None:
                raise ValueError("请先重新核对设备身份。")
            retrying = pending.is_file()
            if retrying:
                record = flow.read(pending)
            else:
                if not self.result_path:
                    raise ValueError("请先完成本轮训练。")
                directory = round_directory(self.directory.get())
                current, note = flow.current_model_v3(directory)
                if current != self.result_path:
                    raise ValueError(note)
                record = {"result": str(current), "seconds": validate_seconds(self.seconds.get())}
            payload = model_install.encode(record["result"], record["seconds"])
            if retrying and record.get("digest") != payload.digest:
                raise ValueError("上次安装的本机模型已变化，请保留记录并核对设备。")
            record["digest"] = payload.digest
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            self.notice(str(error))
            return
        if not messagebox.askyesno("上传个人模型",
                                    f"目标魔杖 {identity}，模型 {payload.bundle_sha256[:12]}。"
                                    "安装需要重启魔杖。继续？", parent=self.root):
            return

        def work(cancel, emit):
            atomic_json(pending, record)
            client = self.client_factory(host)
            current_address = host

            def find_client(expected, stopped):
                nonlocal current_address
                found = wand_discovery.discover(stopped, lambda *_: None, timeout=4)
                wand = next((wand for wand in found.devices if wand.device_id == expected and wand.mode != "ota"), None)
                if wand:
                    current_address = wand.ip
                    return self.client_factory(wand.ip)
                return None

            verified = model_install.install(
                client, identity, payload, cancel, emit,
                reconnect=lambda expected, data, stopped: model_install.await_activation(
                    client, expected, data, stopped, find_client=find_client),
            )
            pending.unlink(missing_ok=True)
            return {"status": verified, "host": current_address, "original_host": host, "device_id": identity}

        self.start_background("模型上传", work)

    def _upload_pov(self):
        if self.page_name.get() == "手势与效果":
            self.return_to_gesture = (self._binding_id, int(self.binding_gesture.get()))
            self._persist()
        self._deploy("pov")

    def _compile(self):
        if BUNDLE:
            self.notice("请选择本地基础固件 .bin。")
            return
        if self.background or self._runtime_blocked():
            return
        action = next(k for k, v in flow.ACTIONS.items() if v == self.job_action.get())
        try:
            seconds = validate_seconds(self.seconds.get())
            directory = round_directory(self.directory.get())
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

        def work(cancel, emit):
            target = flow.capture_device(self.client_factory(host), ident) if ident else None
            return flow.build(target, action, directory, seconds, self.storage, assets, model, cancel, emit)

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
        self.job_detail.set("固件已准备好，尚未写入。" + job["file"])
        self.refresh_upgrade()

    def _install(self, resume=False):
        if (
            self.background
            or self.busy
            or self.critical
            or self._finder
            or self._v4_busy
            or self._view_thread
        ):
            return
        job = deepcopy(self.pending if resume else self.prepared)
        if not job:
            return
        if not job.get("target"):
            ident = self._wand_id

            def attach(c):
                target = flow.capture_device(c, ident)
                flow.file_job(job["file"], target, self.storage)
                flow.preflight(job)
                return dict(job, target=target)

            self._device_job("核对离线构建目标", attach, self._prepared, verify_id=ident)
            return
        target = job["target"]
        if (
            not resume
            and self.return_to_gesture
            and self.return_to_gesture[0] == target["id"]
            and job["action"] == "pov"
        ):
            job["return_row"] = self.return_to_gesture[1]
        if not resume and (not self.linked or self._wand_id != target["id"]):
            self.job_detail.set("请连接准备任务时的同一支魔杖")
            return
        message = "请先手动连接已进入 OTA 的魔杖热点。\n" if resume else self.install_info.get() + "\n"
        message += f"\n设备 {target['id']}\n{job['file']}\n镜像 SHA-256\n{job['digest']}\n\n确认安装？写入时不能中断，请保持供电。"
        if not messagebox.askyesno("继续上次升级" if resume else "安装固件", message, parent=self.root):
            return
        host = self.host.get()
        self._log_cancel.set()
        self.wizard_running = True
        self.start_background(
            "安装",
            lambda cancel, emit: flow.install(
                job, self.client_factory(host), host, self.pending_file, cancel, emit, resume=resume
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
                    self.pending_file, dict(job, stage="verified", checks=checks, verification=result)
                )
                self._pending_label()
                parts = ["✓ 固件升级核验通过"]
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

        self._device_job("核验安装与绑定", lambda c: flow.verification_report(job, c), done)

    def archive_job(self):
        if self.background or not self.pending:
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

    def start_background(self, kind, work):
        if self.background:
            return
        if kind == "安装":
            self.last_verification = None
            self.hide_passwords()
        self.result_label.configure(foreground="#225bd2")
        self.background = kind
        self.app_cancel = threading.Event()
        self.job_progress.set(0)
        self.job_log = []
        self.notice(kind + "中…")
        self.refresh()

        def emit(event, **kwargs):
            if event == "critical":
                self.critical = kwargs["active"]
            self.center_queue.put(("background", event, kwargs))

        def execute():
            try:
                emit("result", value=work(self.app_cancel, emit))
            except Exception as exc:
                emit("error", error=str(exc))

        threading.Thread(target=execute, name="wand-local-" + kind, daemon=True).start()

    def background_event(self, event, payload):
        if event == "progress":
            self.job_progress.set(payload["value"])
        elif event in ("phase", "log", "frozen"):
            msg = payload["message"]
            self.job_log.append(msg)
            if event != "log":
                self.notice(msg)
                if self.background == "训练":
                    self.training_note.set(msg)
                    if event == "frozen":
                        self.snapshot_ready = True
                        self.refresh()
                else:
                    self.job_detail.set(msg)
        elif event == "critical":
            if self.critical:
                self.linked = False
                self.runtime.reset()
                self._binding_blocked = True
                self.update_home()
        elif event in ("result", "error"):
            kind = self.background
            self.background = None
            self.wizard_running = False
            self.critical = False
            self._pending_label()
            if event == "error":
                msg = payload["error"] or "已中止"
                self.job_detail.set(msg)
                self.training_note.set(msg)
                self.notice(msg)
                self.job_log.append(msg)
            elif kind == "编译":
                self._prepared(payload["value"])
            elif kind == "模型上传":
                result = payload["value"]
                status = result["status"]
                msg = "已回读个人模型激活 · " + status["active_model_bundle_sha256"][:14]
                self.job_detail.set(msg)
                self.training_note.set(msg)
                self.notice(msg)
                if self._wand_id == result["device_id"] and self.host.get() == result["original_host"]:
                    self.host.set(result["host"])
                    self.root.after(100, self._check)
            elif kind == "训练":
                path = payload["value"]
                current, note = flow.current_model_v3(path.parents[3])
                msg = (
                    (
                        ("训练完成，可上传本轮模型" if BUNDLE else "训练完成，已生成本轮模型")
                        if current == path
                        else "训练完成，数据已变化，结果仅作为历史模型"
                    )
                    + " · "
                    + note
                )
                self.training_note.set(msg)
                self.notice(msg)
            else:
                self.job_detail.set("已接收固件 · 切回原网络后检查，地址变化请点击查找魔杖。")
                self.notice(self.job_detail.get())
                if payload["value"].get("reconnected"):
                    self.root.after(100, self._check)
            self.refresh()
            if self.page_name.get() == "模型与固件":
                self.scan_library()

    def cancel_task(self):
        if self.critical:
            return
        if self.busy:
            self._stop()
        elif self.background:
            self.app_cancel.set()
