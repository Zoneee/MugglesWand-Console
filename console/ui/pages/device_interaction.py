"""Device inspection, motion and log streams used by the Console."""
from __future__ import annotations

from collections import deque
from functools import partial
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog

from console.diagnostics import runtime_log as runtime_log
from console.app.tasks import ConnectionEpoch, pending
from console.device.device_client import address
from console.bindings.binding_drafts import row_text
from console.capture.gestures import GESTURES
from console.capture.smooth_preprocessing import Filter
from console.diagnostics.network_diagnostics import select_fields, STATUS_FIELDS, stamp
from console.device import wand_discovery as discovery
from console.device.discovery_dialog import FindWand
from console.ui.dialogs import feedback_modal



MODE_NAMES = {"stopped": "已停止", "recognition": "日常识别", "view": "查看运动数据",
              "capture": "手势采集", "trial": "识别试练", "mouse": "鼠标模式", "knob": "音量旋钮",
              "pov": "光绘模式", "ota": "固件更新", "sleep": "休眠"}


class DeviceInteraction:
    def _initialize_device(self, root, history_path):
        self._history_path = history_path
        self._finder = None
        self._wand_id = ""
        self.device_identity = tk.StringVar(root, value="点击「查找魔杖」即可获取当前地址")
        self._runtime_supported = False
        self._trigger_pending = None
        self._recent_action = (None,"",0.)
        self._controls_ready = False
        self._device_job_active = False
        self._device_events = queue.Queue(maxsize=256)
        self.connection_epoch = ConnectionEpoch()
        self._device_state = self._device_settings = None
        self._control_available = False
        self._check_state_pending = False
        self._state_poll_until = self._state_poll_next = 0.
        self._view_cancel, self._log_cancel = threading.Event(), threading.Event()
        self._view_thread = self._log_thread = None
        self._motion_frames = deque(maxlen=600)
        self._motion_filtered = deque(maxlen=600)
        self._motion_filter, self._motion_key = Filter(), None
        self.device_status = tk.StringVar(root, value="尚未读取设备；第四版设置不会由界面默认值自动写入。")
        self.device_revision = tk.StringVar(root, value="")
        self.recognition_enabled = tk.BooleanVar(root, value=False)
        self.debug_enabled = tk.BooleanVar(root, value=False)
        self.view_enabled = tk.BooleanVar(root, value=False)
        self.logs_enabled = tk.BooleanVar(root, value=False)
    @property
    def _device_generation(self) -> int:
        return self.connection_epoch.generation

    def _find_wand(self):
        if (self._finder or self.busy or self._device_job_active or self._view_thread is not None or
                self.critical or self.closing or self.network_panel.running):
            return
        self._finder = FindWand(self.root, self._accept_wand, self._close_finder,
                                check_revision=self._bindings is not None, cache_path=self._history_path,
                                access=self.device_access)
        self._refresh_device_controls()

    def _queue_device_event(self, kind, **payload):
        try:
            self._device_events.put_nowait((kind, payload))
        except queue.Full:
            if kind in ("log_line", "motion"):
                return
            self._device_events.put((kind, payload), timeout=5)

    def _network_check(self, operation):
        if self.busy or self._device_job_active or self._view_thread is not None:
            return
        generation = self._device_generation
        caps = self.capabilities
        cancel, cursors = self.network_panel.begin(operation)
        def emit(action, data):
            self._queue_device_event("network", generation=generation, action=action, data=data)
        session = getattr(self, "checked_session", None)
        access = self.device_access
        self._device_job("网络诊断", lambda c: access.network_check(c, operation, cancel, cursors, caps, emit,
                                                                 session=session),
                         self.network_panel.done)
        if not self._device_job_active:
            self.network_panel.done(self.device_status.get())

    def _resume(self):
        revision = self._device_state["revision"] if self._device_state else None
        self._device_job("正在恢复识别偏好", lambda c: c.control("resume", revision), self._apply_device,
                         verify_id=self._wand_id)

    def _view_changed(self):
        if not self.view_enabled.get():
            self._view_cancel.set()
            self.device_status.set("正在结束查看，等待设备确认恢复偏好……")
            return
        if self.busy or self._device_job_active or not self._control_available:
            self.view_enabled.set(False); return
        self.device_tabs.select(1)
        host, generation = self.host.get(), self._device_generation
        port = (self.capabilities or {}).get("capture_port", 8081)
        self._view_cancel = threading.Event()
        cancel = self._view_cancel
        self._motion_frames.clear(); self._motion_filtered.clear()
        self._motion_filter, self._motion_key = Filter(), None
        self.motion_trace.reset_view()
        def emit(kind, **value):
            self._queue_device_event("motion" if kind == "frames" else "view_status", generation=generation, **value)
        expected_id = self._wand_id
        access, lifetime = self.device_access, self.connection_epoch.lifetime
        def work():
            error = None
            try:
                lifetime.check()
                access.observe_motion(host, cancel, emit, port=port, expected_id=expected_id or None,
                                      lifetime=lifetime)
            except Exception as exc:
                error = exc
            self._queue_device_event("view_done", generation=generation, error=error)
        self._view_thread = threading.Thread(target=work, daemon=True, name="wand-view")
        self._view_thread.start(); self._refresh_device_controls()

    def _append_device_log(self, message):
        self.device_log.configure(state="normal")
        self.device_log.insert("end", str(message)+"\n")
        if int(self.device_log.index("end-1c").split(".")[0]) > 1800:
            self.device_log.delete("1.0", "300.0")
        self.device_log.see("end"); self.device_log.configure(state="disabled")

    def _clear_device_log(self):
        self.device_log.configure(state="normal"); self.device_log.delete("1.0", "end"); self.device_log.configure(state="disabled")

    def _save_device_log(self):
        path = filedialog.asksaveasfilename(parent=self.root, title="保存当前设备日志", defaultextension=".log", filetypes=(("日志", "*.log"),))
        if path:
            try:
                self.session_path(path).write_text(self.device_log.get("1.0", "end-1c"), encoding="utf-8")
            except (OSError, ValueError) as exc:
                self.device_status.set(str(exc))

    def _draw_motion(self, frames):
        for frame in frames:
            key = frame["stream_id"], frame["seq"], frame["t_us"]
            if self._motion_key and key[0] == self._motion_key[0] and key[2] <= self._motion_key[2]:
                continue
            self._motion_frames.append(frame)
            self._motion_filtered.append(self._motion_filter.feed(frame))
            self._motion_key = key
        self.motion_trace.set_data(list(self._motion_frames), filtered_frames=list(self._motion_filtered), live=True)

    def _poll_device_events(self):
        latest = None
        for kind, payload in pending(self._device_events, 100):
            if payload.get("generation", self._device_generation) != self._device_generation:
                continue
            if kind == "runtime":
                self.runtime.accept(payload["token"],payload["value"])
            elif kind == "network":
                if payload["action"]=="progress":
                    self.network_panel.progress(payload["data"])
                elif payload["action"]=="measured":
                    self.network_panel.measured(payload["data"], self.capabilities)
                else:
                    self.network_panel.accept(payload["data"], payload.get("caps",self.capabilities))
            elif kind == "motion":
                latest = payload["frames"]
            elif kind == "session_released":
                self._check_state_pending = True
            elif kind == "device_restarting":
                self.runtime.reset()
                self._runtime_supported=False
                self.device_identity.set("固件正在更新，重新联网后请点击「查找魔杖」核对地址。")
                self._device_state = self._device_settings = None
                self._control_available = False
                self.device_status.set("固件正在更新；重启后的识别、调试与运行状态尚未读取。")
            elif kind == "binding_pixels":
                if payload["preview_generation"] == self._binding_preview_generation:
                    self._binding_pixel_cache[payload["key"]] = payload["asset"]
                    self._show_binding_pov(payload["asset"], payload["params"])
            elif kind == "pov_draft":
                if payload["draft_generation"] != self._draft_generation or payload["directory"] != self.directory.get():
                    continue
                self._draft_pending = False
                self.draft_asset = payload.get("asset")
                self.pov_list.selection_clear(0, "end")
                if self.draft_asset is None:
                    self.pov_meta.set("")
                    self.pov_preview.set_asset(None, caption=payload["error"])
                    self.pov_status.set(payload["error"])
                else:
                    self._show_pov_asset(self.draft_asset, draft=True)
                    self.pov_status.set("未保存草稿 · 仅在电脑预览。点击“加入素材库”才保存；不会自动上传。")
                self._refresh_device_controls()
            elif kind == "view_status":
                self.device_status.set(payload.get("message", ""))
            elif kind == "view_done":
                self._view_thread = None; self.view_enabled.set(False)
                if payload.get("error"):
                    self.device_status.set(str(payload["error"])); self._append_device_log(str(payload["error"]))
                self.refresh()
                if not self.closing:
                    self._read_device()
            elif kind == "log_line":
                self._append_device_log(payload["message"])
            elif kind == "log_done":
                self._log_thread = None; self.logs_enabled.set(False)
                if payload.get("error"):
                    self._append_device_log(str(payload["error"]))
        if latest:
            self._draw_motion(latest)
        if self._check_state_pending and not self._finder and not self.busy and not self._device_job_active and self._view_thread is None:
            self._check_state_pending = False
            self._read_device()
        now = time.monotonic()
        if self._state_poll_until > 0 and now >= self._state_poll_until:
            self._state_poll_until = -1.
        elif not self._finder and self._state_poll_until > 0 and now >= self._state_poll_next and not self.busy and not self._device_job_active and self._view_thread is None:
            self._state_poll_next = now+.3
            self._device_job("正在核对模式切换", lambda c: {"state": c.state()}, self._apply_device)
        if self.closing and not self.busy and not self._device_job_active and self._view_thread is None and self._log_thread is None:
            self._destroy(); return
        self.runtime.tick(self._runtime_read_blocked())
        self._refresh_device_controls()
        self.root.after(50, self._poll_device_events)

    def _emit(self, event, *, mailbox=None, generation=None, **payload):
        generation = self._device_generation if generation is None else generation
        if event == "device_session_released":
            self._queue_device_event("session_released", generation=generation, **payload)
        else:
            if event == "critical" and generation == self._device_generation:
                self.critical = payload["active"]
                if self.critical:
                    self._queue_device_event("device_restarting", generation=generation)
            (mailbox or self.events).put((event, payload))

    def _update_control_state(self, value):
        if "settings" in value:
            self._device_settings = value["settings"]
        if "state" in value:
            self._device_state = value["state"]
        elif value.get("api_version") == 4 and "actual_mode" in value:
            self._device_state = value
        if self._device_state is None:
            return
        self._control_available = True
        state = self._device_state
        self.recognition_enabled.set(state["recognition_enabled"])
        self.debug_enabled.set(state["debug_enabled"])
        mode = MODE_NAMES.get(state["actual_mode"], state["actual_mode"])
        text = f"当前：{mode} · 识别偏好：{'开' if state['recognition_enabled'] else '关'} · 防自动休眠：{'开' if state['debug_enabled'] else '关'}"
        if state.get("transitioning"):
            text += " · 正在切换，尚未生效"
        if state.get("resume_required"):
            text += " · 上次会话中断，请确认后点击恢复识别偏好"
        if state.get("reason"):
            text += "\n" + str(state["reason"])
        network, model = state.get("network", {}), state.get("model", {})
        if network:
            link = "AP 热点 · 家庭 Wi-Fi 已停用" if network.get("mode")=="ap" else (
                "家庭 Wi-Fi 已连接" if network.get("wifi_connected") else "家庭 Wi-Fi 未连接")
            text += f"\n网络：{network.get('ip') or '等待地址'} · {link}"
            if network.get("rssi") is not None:
                text += f" · 信号 {network['rssi']} dBm"
        if model:
            text += f"\n模型：{model.get('kind', '未知')} · {model.get('preprocess', '未知处理方式')} · 上限 {model.get('max_motion_ms', 0)/1000:g} 秒"
            if model.get("bundle_hash"):
                text += " · 身份 " + model["bundle_hash"][:16] + "…"
        self.device_status.set(text)
        self.device_revision.set(f"设置版本 {state['settings_revision']} · 状态版本 {state['revision']}" + (f" · 当前会话 {state.get('purpose')}" if state.get("purpose") else ""))
        if state.get("transitioning") and not self._state_poll_until:
            self._state_poll_until, self._state_poll_next = time.monotonic()+4, time.monotonic()+.3
        elif not state.get("transitioning"):
            self._state_poll_until = 0.

    def _show_checked_device(self, value, wand=None, note=""):
        self.connection_mode = value["mode"]
        self.capabilities = value.get("capabilities") if value.get("capture") else None
        self.connection.set(f"网页 {'✓' if value['web'] else '×'} · 采集 {'✓' if value.get('capture') else '待检查'}")
        self.phase.set("采集通道就绪" if value.get("capture") else "请查看连接说明")
        self.feedback.set(value["details"]); self._log(value["details"])
        caps = value.get("capabilities") or {}
        network = value.get("network") or {}
        if wand is None and caps:
            host, _ = address(self.host.get())
            hostname = host if discovery.WAND_NAME.fullmatch(host) else ""
            ms = caps.get("inference_max_motion_ms")
            wand = discovery.Wand(network.get("ip") or host, hostname, caps.get("device_id") or "",
                                  network.get("mode","unknown"), caps.get("model_kind",""),
                                  seconds=ms/1000 if type(ms) is int else None)
        if network:
            self.network_panel.accept(dict(time=stamp(), status=select_fields(network, STATUS_FIELDS),
                                           events=[]),caps)
        self._wand_id = wand.device_id if wand else ""
        if self._binding_id and self._binding_id==self._wand_id:
            self._runtime_supported = caps.get("runtime_version")==1
        if self._bindings and self._binding_id and self._binding_id != self._wand_id:
            self._binding_blocked = True
            self.effects_status.set("当前设备身份与绑定草稿不一致，请重新查找或读取绑定。")
        if value["mode"]=="ota":
            self.connection.set("OTA · 普通服务已暂停")
            self.phase.set("已找到魔杖 · 当前处于 OTA 模式")
            self.device_status.set(value["details"])
            self._check_state_pending = False
            self._device_state = self._device_settings = None
            self._control_available = False
        else:
            session = value.get("session")
            channels = (("web", "网页"), ("control", "控制"), ("capture", "采集"), ("model_install", "模型 v1"))
            self.connection.set(" · ".join(label + (" ✓" if (getattr(session.features, key) if session else
                                value.get(key)) else " ×") for key, label in channels))
            if value.get("capture"):
                self.feedback.set("可以开始采集。完整的通道检查结果见详细日志。")
            else:
                self.feedback.set("请查看详细日志了解通道状态，或点击「查找魔杖」重新定位。")
        if wand:
            labels = ["已找到 " + wand.title, wand.device_id or "旧版 · 身份未核实", wand.mode_label]
            if wand.mode!="ota":
                labels.append(wand.model_label)
                if wand.seconds:
                    labels.append(f"{wand.seconds:g} 秒")
            try:
                self.device_access.remember(wand, self._history_path)
            except OSError:
                note = "未能保存上次连接的地址。"
        elif value["mode"]=="ota":
            labels = ["OTA 模式 · 请等待升级完成或重启后再查找"]
        elif value["web"]:
            labels = ["旧版控制台 · 设备身份未核实"]
        else:
            labels = ["未确认设备身份 · 地址可能已变化，请点击「查找魔杖」"]
        if session := value.get("session"):
            labels.append(session.firmware_label)
        if note:
            labels.append(note)
        self.device_identity.set("  ·  ".join(labels))

    def _stop_device_streams(self):
        self._view_cancel.set()
        self._log_cancel.set()
        self._view_thread = self._log_thread = None
        self.view_enabled.set(False)
        self.logs_enabled.set(False)
        self._motion_frames.clear()
        self._motion_filtered.clear()
        self._motion_key = None
        self.motion_trace.set_data([])
        while True:
            try:
                self.log_commands.get_nowait()
            except queue.Empty:
                break
        self.log_commands = queue.Queue()

    def _reset_device_for_host(self, keep_draft):
        self.status_inflight = self._device_job_active = False
        self._stop_device_streams()
        self._trigger_pending = None
        self.round_checking = False
        self._device_state = self._device_settings = None
        self._control_available = self._check_state_pending = False
        self._state_poll_until = 0.
        self._wand_id = ""
        self.device_identity.set("地址未核对 · 可查找魔杖或检查手动填写的地址")
        self.device_revision.set("")
        self.recognition_enabled.set(False)
        self.debug_enabled.set(False)
        if self._controls_ready:
            self.runtime.reset()
            self._runtime_supported=False
            self._recent_action=(None,"",0.)
            self.network_panel.reset()
            # Manual edits are ambiguous until identity is verified. Do not
            # destroy a draft on the first keystroke or permit an unsafe save.
            if keep_draft:
                self._binding_blocked = True
                self.effects_status.set("草稿已保留，待核对设备和绑定版本。")
            else:
                self._clear_bindings()
        self.device_status.set("地址已改变，请重新读取设备状态。")
        self.capabilities = None
        self.connection_mode = "unknown"
        self.connection.set("地址已改变，请重新检查")
        self._schedule_refresh()
        if self._controls_ready:
            self._refresh_device_controls()

    def _save_preferences(self):
        if not self._device_settings:
            return
        recognition, debug = self.recognition_enabled.get(), self.debug_enabled.get()
        revision = self._device_settings["revision"]
        self._device_job("正在保存并核对偏好", lambda c: c.set_settings(recognition, debug, revision), self._apply_device,
                         verify_id=self._wand_id)

    def _can_execute_binding(self):
        return bool(self._runtime_supported and self._bindings and self._binding_id
                    and self._binding_id==self._wand_id and not self._binding_blocked
                    and not self._bindings.get("config_error") and not self._runtime_blocked())

    def _device_busy(self):
        return bool(self.busy or self._device_job_active or self._finder or self.critical or self.closing
                    or self._view_thread is not None or self.network_panel.running or self.connection_mode=="ota")

    def _prepare_binding_execution(self, operation, number=None, *, origin):
        if self.confirming or self._runtime_blocked():
            return
        info=self.runtime.info
        if operation=="stop" and info and info["device_id"]==self._wand_id:
            revision=info["bindings_revision"]
        elif self._can_perform():
            revision=self._bindings["revision"]
        else:
            self.effects_status.set(runtime_log.UPGRADE if not self._runtime_supported else "请重新读取设备绑定。")
            return
        device=self._wand_id
        generation = self._device_generation
        boot = None
        if operation != "stop":
            boot = self.boot() or (info.get("boot_id") if info.get("device_id") == device else None)
        draft=None
        try:
            if operation=="preview":
                number=int(self.binding_gesture.get())
                draft=self._edited_table()["bindings"][number]
            row = draft if draft is not None else self._saved_rows[number] if operation == "trigger" else None
        except (ValueError,TypeError) as exc:
            self.effects_status.set(str(exc))
            return

        def submit():
            if operation != "stop" and (
                (self._device_generation, self._wand_id) != (generation, device)
                or (self.boot() is not None and self.boot() != boot)
                or not self._can_perform() or self._bindings["revision"] != revision
            ):
                self.effects_status.set("设备或绑定状态已变化，请重新核对后再试播。")
                self._binding_trial_mark(trace, "trial.finished")
                return
            self._execute_binding(operation, number, device=device, revision=revision, boot=boot,
                                  draft=draft, row=row, trace=trace)

        edited = operation != "stop" and number in self.draft.edits
        trace = None
        hang = getattr(self, "hang", None)
        if operation != "stop" and hang is not None:
            try:
                trace = hang.begin_trial(operation, number, origin=origin, draft_changed=edited)
            except Exception:
                self.feedback_records.error("binding_diagnostic")
        external = row and row["enabled"] and row["function"]["type"] != "none"
        if not external and not (operation == "trigger" and edited):
            submit()
            return
        if boot is None:
            self.effects_status.set("正在读取魔杖运行状态，请稍后再试播。")
            self.runtime.request()
            self._binding_trial_mark(trace, "trial.finished")
            return

        source = "当前草稿" if operation == "preview" else "已保存绑定"
        target = "模拟魔杖" if self.simulated else f"实体魔杖 · {device}"
        effect = ""
        if self.simulated:
            effect = "\n本次仅在模拟魔杖执行，无外部动作。"
        elif external:
            effect = "\n将执行绑定中的外部功能。"
        message = (f"目标：{target} · {number} {GESTURES[number]}\n"
                   f"内容：{source} · {row_text(row, self._assets())}\n"
                   f"试播不会保存修改。{effect}")
        self.confirming = True
        self._refresh_device_controls()

        def choice(accepted):
            self.confirming = False
            self._binding_trial_mark(trace, "confirm.accept" if accepted else "confirm.cancel")
            if accepted:
                submit()
            else:
                self._binding_trial_mark(trace, "trial.finished")
            if self.play_saved.winfo_exists():
                self._refresh_device_controls()

        feedback_modal.confirm(self.root, f"试播{source}", message, choice,
                               on_open=partial(self._observe_binding_confirmation, trace=trace))

    def _binding_trial_mark(self, trace, event):
        if trace is not None:
            try:
                trace.mark(event)
            except Exception:
                self.feedback_records.error("binding_diagnostic")

    def _observe_binding_confirmation(self, window, *, trace):
        self.feedback_records._modal_open(window, "question")
        if trace is None:
            return
        try:
            from console.diagnostics.hang_dialog import observe_confirmation
            observe_confirmation(self.root, window, trace=trace)
        except Exception:
            self.feedback_records.error("binding_diagnostic")

    def _execute_binding(self, operation, number, *, device, revision, boot, draft, row, trace):
        def work(client):
            return runtime_log.execute(client, device, revision, operation, number, draft, expected_boot=boot)

        def apply(reply):
            trigger=reply["trigger_id"]
            outcome=reply["outcome"]
            message=runtime_log.CODES.get(outcome,outcome)
            if operation!="stop" and outcome in ("executed","light_failed","function_failed"):
                function="无功能" if row["function"]["type"]=="none" else ("功能已受理" if reply["function_ok"] else "功能失败")
                light="无灯效" if row["light"]["type"]=="none" else ("灯效已受理" if reply["light_ok"] else "灯效失败")
                message=f"{'模拟' if self.simulated else '实机'} #{trigger} · {function} · {light} · 最终结果见运行日志"
            badge={"executed":"已受理", "disabled":"已禁用", "no_action":"未绑定",
                   "function_failed":"功能失败", "light_failed":"灯效失败"}.get(outcome,"")
            self._recent_action=(number,badge,time.monotonic()+1.8)
            self.effects_status.set(message)
            self.runtime.note.set(message)
            self.runtime.follow=(reply["boot_id"],trigger) if trigger else None
            self.runtime.until=time.monotonic()+2.5
            self.runtime.request()

        self._trigger_pending = number
        self.effects_status.set("正在核对设备、绑定版本并请求执行…")
        try:
            self._device_job("模拟操作" if self.simulated else "实机操作", work, apply)
        finally:
            self._binding_trial_mark(trace, "trial.finished")

    def _close_device(self):
        if self._finder:
            self._finder.cancel()
        self._view_cancel.set(); self._log_cancel.set()
        self.network_panel.stop()
        if self._device_job_active or self._view_thread or self._log_thread:
            self.closing = True
            if self.busy:
                self._stop()
            return
        if self.busy:
            self.closing = True
            self._stop()
        else:
            self._destroy()

    def _destroy(self):
        if self._finder:
            self._finder.cancel()
        self.network_panel.stop()
        self._view_cancel.set(); self._log_cancel.set()
        self._draft_generation += 1
        self._binding_preview_generation += 1
        self.progressbar.stop()
        # Cancel timers here, but let each widget unregister its own Python
        # commands on destruction. root.after_cancel would delete a child
        # preview's command twice if the window closed during playback.
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.tk.call("after", "cancel", callback)
        self.sound.close()
        self._cleanup_simulation()
        self.root.destroy()
