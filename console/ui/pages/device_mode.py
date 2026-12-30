"""The top device selector and retirement of work owned by the old session."""

from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
import tkinter as tk
from tkinter import ttk

from console.storage.paths import round_directory
from console.device.access import RealDeviceAccess
from console.diagnostics.network_diagnostics import NetworkHistory
from console.diagnostics.runtime_log import Feed


class DeviceMode:
    def _initialize_mode(self, client_factory, simulation_factory):
        self.device_access = self._real_access = RealDeviceAccess(client_factory)
        self._simulation_factory = simulation_factory
        self._simulation_access = self._simulation_area = None
        self._switching_device = False
        self._bound_host = self.host.get()

    @property
    def device_mode(self):
        return self.device_access.mode

    @property
    def simulated(self):
        return self.device_mode == "simulation"

    def _layout_device_mode(self, parent):
        self.device_mode_label = tk.StringVar(value="实体魔杖")
        ttk.Label(parent, textvariable=self.device_mode_label, style="Blue.TLabel").pack(side="left", padx=(14, 4))
        self.device_mode_button = ttk.Button(parent, text="切换到模拟", command=self._switch_device_mode)
        self.device_mode_button.pack(side="left")

    def _mode_switch_problem(self):
        if self.critical or self.connection_epoch.lifetime.writing:
            return "实体设备操作正在写入或核对回执，请等当前阶段结束后切换。" if not self.simulated else (
                "模拟设备正在处理写入，请等当前阶段结束后切换。")
        if self.confirming or self.closing:
            return "请先完成当前确认或关闭操作。"
        return ""

    def _switch_device_mode(self):
        if reason := self._mode_switch_problem():
            self.notice(reason)
            return False
        if not self._persist():
            return False
        if not self.simulated and self._simulation_access is None:
            try:
                access = self._simulation_factory()
                if access.mode != "simulation":
                    raise ValueError("模拟魔杖需要使用模拟设备接口。")
                self._simulation_area = TemporaryDirectory(prefix="MugglesWand-Simulation-")
                self._simulation_access = access
            except (OSError, ValueError) as error:
                self.notice(str(error))
                return False
        if not self.connection_epoch.change_host():
            self.notice(self._mode_switch_problem() or "设备刚开始写入，请等当前操作结束后切换。")
            return False

        self._switching_device = True
        try:
            self._retire_device_workers()
            self._reset_device_selection()
            self._reset_device_for_host(False)
            self.runtime.feed = Feed()
            self.runtime.reset()
            if self.runtime.paused:
                self.runtime.pause()
            self.runtime.clear()
            self.runtime.meter.set("")
            self.runtime.note.set("")
            self.network_panel.history = NetworkHistory()
            self.timeline_key = None
            self._timeline()
            self._write_detail("请选择当前设备的运行事件。")
            self._clear_device_log()
            self.cmd_entry.delete(0, "end")

            if self.simulated:
                self.device_access = self._real_access
                self.storage, self._history_path, directory, host = self._real_profile
            else:
                self._real_profile = self.storage, self._history_path, self.directory.get(), self.host.get()
                self.device_access = self._simulation_access
                self.storage = Path(self._simulation_area.name).resolve()
                self._history_path = self.storage / "last-wand.json"
                directory = self.storage / "samples"
                host = self.device_access.host
            self.drafts = self.storage / "bindings"
            self.library_dir = self.storage / "library"
            self.pending_file = self.storage / "pending-ota.json"
            self.host.set(host)
            self._bound_host = host
            self.directory.set(str(directory))
            self._reset_session_files()
        finally:
            self._switching_device = False
        self.device_mode_label.set("模拟魔杖" if self.simulated else "实体魔杖")
        self.device_mode_button.configure(text="切换到实体" if self.simulated else "切换到模拟")
        self.notice("已切换到模拟魔杖 · 请点击检查或查找魔杖" if self.simulated else
                    "已切换到实体魔杖 · 请重新检查或查找魔杖")
        self.update_home()
        self.refresh()
        return True

    def _retire_device_workers(self):
        self.cancel.set()
        self.app_cancel.set()
        if self._finder:
            self._finder.cancel()
        self.pending_action = None
        if hasattr(self, "capture_keys"):
            self.begin_on_connect = False
            self.capture_command_pending = self.next_capture_gesture = None
        self.busy = self.worker = self.session = None
        self.events = Queue()
        self.session_log = None
        self.progressbar.stop()
        self.progressbar.configure(mode="determinate")
        self.background = None
        self.wizard_running = self.snapshot_ready = self.critical = False

    def _reset_session_files(self):
        self.last_verification = self.chosen = self.diagnostic_path = self.model_recovery = None
        self.return_to_gesture = self.restore_selection = None
        self.job_log = []
        self.job_progress.set(0)
        self.job_detail.set("请选择当前模式的安装任务。")
        self._pending_label()
        self._invalidate_job()
        self.training_note.set("")
        self.trial_info.set("请选择当前模式的模型。")
        self.round_result = None
        self.round_checking = False
        self._scan_ticket += 1
        self.files = {}
        self.file_tree.delete(*self.file_tree.get_children())
        self._loading_pov_form = True
        try:
            self.pov_text.set("Nox")
            self.pov_font.set("")
            self.pov_reverse.set(False)
        finally:
            self._loading_pov_form = False
        self._load_local_pov()
        self._load_personal_presets()
        self._select(0)
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._train_tab()
        if self.page_name.get() == "模型与固件":
            self.scan_library()

    def session_path(self, value):
        """Keep mutable paths in the simulation area even after dialog input."""
        path = Path(value).expanduser()
        if self.simulated:
            path = path.resolve()
            if not path.is_relative_to(self.storage):
                raise ValueError(f"模拟文件请选择此目录内的位置：{self.storage}")
        return path

    def sample_directory(self, value):
        return self.session_path(value) if self.simulated else round_directory(value)

    def _after_device(self, delay, action):
        generation = self._device_generation

        def run():
            if generation == self._device_generation and not self.closing:
                action()

        self.root.after(delay, run)
