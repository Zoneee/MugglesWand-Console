"""Worker rounds, cancellation and main-thread updates for Console jobs."""
from contextlib import ExitStack
from threading import Event

from console.app.tasks import start_worker
from console.storage.paths import BUNDLE
from console.training.workflow import current_model_v3


class BackgroundTasks:
    def start_background(self, kind, work):
        if self.background:
            return
        if kind == "安装":
            self.last_verification = None
            self.hide_passwords()
        self.result_label.configure(foreground="#225bd2")
        self.background = kind
        cancel = self.app_cancel = Event()
        self.job_progress.set(0)
        self.job_log = []
        self.notice(kind + "中…")
        self.refresh()

        lifetime = self.connection_epoch.lifetime
        write = ExitStack()

        def emit(event, **kwargs):
            if event == "critical":
                if kwargs["active"]:
                    write.enter_context(lifetime.write())
                else:
                    write.close()
            self.center_queue.put(("background", cancel, event, kwargs))

        def execute():
            with write:
                try:
                    emit("result", value=work(cancel, emit))
                except Exception as exc:
                    emit("error", error=str(exc))

        start_worker("wand-local-" + kind, execute)

    def background_event(self, owner, event, payload):
        if owner is not self.app_cancel or self.background is None:
            return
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
            self.critical = payload["active"]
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
            elif kind in self.MODEL_JOBS:
                self._model_background_result(kind, payload["value"])
            elif kind in self.ROUND_FILE_JOBS:
                self._round_file_result(kind, payload["value"])
            elif kind == "训练":
                path = payload["value"]
                current, note = current_model_v3(path.parents[3])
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
            elif self.simulated and payload["value"].get("simulation_address"):
                installed = payload["value"]
                self.job_detail.set("模拟固件已接收 · 正在以原设备身份重新连接")
                self.notice(self.job_detail.get())
                self._reconnect_simulated_upgrade(installed["simulation_address"], installed["simulation_id"])
            else:
                self.job_detail.set("已接收固件 · 切回原网络后检查，地址变化请点击查找魔杖。")
                self.notice(self.job_detail.get())
                if payload["value"].get("reconnected"):
                    self._after_device(100, self._check)
            self.refresh()
            if self.page_name.get() == "模型与固件":
                self.scan_library()

    def cancel_task(self):
        # Local motion can acknowledge cancellation after processing the current frame.
        local_motion = self.simulated and self.busy in ("采集", "试练")
        if self.critical or (self.connection_epoch.lifetime.writing and not local_motion):
            return
        if self.busy:
            self._stop()
        elif self.background:
            self.app_cancel.set()
