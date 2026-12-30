"""MugglesWand control center. Selection is explicit, status reads are pinned."""

from console.app.background import BackgroundTasks
from console.app.tasks import pending, submit_result
from console.build_info import get_build_info
from console.device import probe
from console.device.identity import inspect_device
from console.device.session import Features
from console.storage.paths import USER_GUIDE, app_data
from pathlib import Path
import queue
import threading
import time
from dataclasses import replace
import tkinter as tk
from tkinter import ttk, messagebox

from console.ui.pages.device_mode import DeviceMode
from console.ui.pages.device_interaction import DeviceInteraction, MODE_NAMES
from console.ui.pages.training import DEFAULT_DIRECTORY
from console.ui.themes.base import install as install_theme
from console.capture.gestures import GESTURES
from console.bindings.effects import LIGHTS, FUNCTIONS
from console.device.device_client import DeviceClient, DeviceError
from console.device.access import SimulationDeviceAccess
from console.bindings.center_bindings import BindingEditor
from console.device.center_panels import Panels
from console.ui.components.controls import btn, block, enable, line
from console.ui.pages.feedback import Feedback
from console.ui.dialogs import common as dialogs
from console.ui.pages.training_tasks import Training
from console.ui.pages.library import Library
from console.ui.pages.upgrade import Upgrade
from console.device import center_device as dev
from console.bindings import binding_drafts as bd
from console.diagnostics import runtime_log as runtime_log

PAGES = ("魔杖总览", "手势与效果", "运行日志", "灯光与光绘", "手势训练", "模型与固件", "魔杖设置")
BG = "#f1f5f9"
INK = "#152c49"
BLUE = "#225bd2"


class GestureApp(BindingEditor, Panels, Training, Library, Upgrade, BackgroundTasks, DeviceInteraction, DeviceMode):
    def __init__(self, root, *, client_factory=DeviceClient, storage=None, history_path=None, pov_api=None,
                 directory=None, simulation_factory=SimulationDeviceAccess):
        self.storage = (
            Path(storage)
            if storage
            else app_data()
        )
        self.drafts = self.storage / "bindings"
        self.library_dir = self.storage / "library"
        self.linked = False
        self.checked_session = None
        self.pinned_device_id = ""
        self.current_caps = {}
        self.telemetry = {}
        self.radio_channel = None
        self.network_error = self.telemetry_error = ""
        self.seen = 0
        self.next_status = 0
        self.status_inflight = False
        self.status_failures = 0
        self.want_bindings = False
        self.want_verify = False
        self.center_queue = queue.Queue()
        self.background = None
        self.snapshot_ready = False
        self.app_cancel = threading.Event()
        self.task_text = tk.StringVar(root, "就绪 · 点击查找魔杖，或输入 IP 后检查")
        self.help_hint = tk.StringVar(root)
        self.nav_buttons = {}
        self.offline_reason = "尚未连接"
        self.headline = tk.StringVar(root)
        self.page_name = tk.StringVar(root, value=PAGES[0])
        self.wizard_running = False
        self.confirming = False
        self.last_follow = None
        self.return_to_gesture = None
        self.restore_selection = None
        self.root = root
        root.title(f"魔杖控制中心 · {get_build_info().display}")
        width = min(1440, root.winfo_screenwidth() - 32)
        height = min(980, root.winfo_screenheight() - 80)
        root.geometry(f"{width}x{height}")
        root.minsize(min(width, 1150), min(height, 850))
        if root.tk.call("tk", "windowingsystem") == "win32":
            # Keep the small initial size, while preserving the normal layout
            # when this window is resized or moved to a larger monitor.
            max_width, max_height = root.maxsize()
            root.maxsize(max(max_width, 1440), max(max_height, 980))
        root.configure(background=BG)
        self._initialize_device(root, history_path)
        self._initialize_training(root, DEFAULT_DIRECTORY if directory is None else directory)
        self._initialize_mode(client_factory, simulation_factory)
        self._initialize_bindings(root)
        self._initialize_library(root, pov_api)
        self._style()
        self._layout()
        self.feedback_records.track_private_inputs()
        self._controls_ready = True
        self._bind_training()
        self._bind_library()
        self.host.trace_add("write", self._host_changed)
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.after(50, self._poll_device_events)
        self.refresh()
        self.phase.set("查找魔杖后选择左侧手势，开始采集。")
        self.notebook.select(0)
        self._page_changed()
        self.update_home()
        self.root.bind_all("<Enter>", self._hint, add="+")
        self.root.bind_all("<Leave>", lambda e: self.help_hint.set(""), add="+")
        self.root.after(100, self._center_tick)

    def _hint(self, event):
        if isinstance(event.widget, tk.Misc):
            self.help_hint.set(getattr(event.widget, "disabled_reason", ""))

    def notice(self, text):
        self.task_text.set(str(text)[:145])

    def _style(self):
        install_theme(self.root)
        s = ttk.Style(self.root)
        s.layout("Pages.TNotebook", [("Notebook.client", {"sticky": "nswe"})])
        s.layout("Pages.TNotebook.Tab", [])
        s.configure("Pages.TNotebook", background=BG, borderwidth=0, tabmargins=0)
        s.configure("TNotebook.Tab", padding=(11, 6))
        s.map(
            "TNotebook.Tab",
            background=[("selected", "#dbeafe"), ("!selected", "#e5ebf3")],
            foreground=[("selected", "#1745a0")],
        )
        s.configure("TButton", padding=(8, 4))
        s.configure("Key.TLabel", background="white", foreground=INK, font=("Noto Sans CJK SC", 14, "bold"))
        s.configure("Blue.TLabel", background="white", foreground=BLUE, font=("Noto Sans CJK SC", 11, "bold"))
        s.configure("TCombobox", fieldbackground="#ffffff", arrowsize=13)
        s.configure("Treeview", rowheight=24)
        s.configure("Treeview.Heading", padding=4)

    def _layout(self):
        root = self.root
        rail = tk.Frame(root, bg=INK, width=148)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        tk.Label(rail, text="✦  魔杖", font=("Noto Sans CJK SC", 18, "bold"), bg=INK, fg="white").pack(
            anchor="w", padx=18, pady=(17, 0)
        )
        tk.Label(
            rail, text=get_build_info().version, font=("Noto Sans CJK SC", 10), bg=INK, fg="#92bbf9"
        ).pack(anchor="w", padx=20, pady=(2, 21))
        for i, name in enumerate(PAGES):
            b = tk.Button(
                rail,
                text=f"{i + 1:02}    {name}",
                anchor="w",
                padx=10,
                pady=10,
                relief="flat",
                font=("Noto Sans CJK SC", 10, "bold"),
                bd=0,
                highlightthickness=0,
                activebackground="#285187",
                activeforeground="white",
                cursor="hand2",
                command=lambda n=name: self.go(n),
            )
            b.pack(fill="x", pady=2, padx=7)
            self.nav_buttons[name] = b
        for title, cmd in (("关于", self._about), ("使用帮助", self._help), ("网页控制台  ↗", self.open_web)):
            tk.Button(
                rail,
                text=title,
                command=cmd,
                relief="flat",
                fg="#d6e6fe",
                bg=INK,
                bd=0,
                font=("Noto Sans CJK SC", 10),
                highlightthickness=0,
                cursor="hand2",
            ).pack(side="bottom", pady=10)
        top = ttk.Frame(root, padding=(14, 8), style="Card.TFrame")
        top.pack(fill="x")
        ttk.Label(top, textvariable=self.page_name, style="Key.TLabel").pack(side="left")
        self._layout_device_mode(top)
        self.find_button = btn(top, "查找魔杖", self._find_wand, "Primary.TButton", "right")
        self.global_check = btn(top, "检查", self._check, side="right")
        self.global_host = ttk.Entry(top, textvariable=self.host, width=18)
        self.global_host.pack(side="right", padx=2)
        self.global_host.bind("<Return>", lambda _: self._check())
        ttk.Label(top, textvariable=self.headline, style="CardMuted.TLabel", wraplength=506).pack(
            side="left", padx=14
        )
        foot = ttk.Frame(root, padding=(10, 4), style="Card.TFrame")
        foot.pack(side="bottom", fill="x")
        actions = ttk.Frame(foot, style="Card.TFrame")
        actions.pack(fill="x")
        self.task_cancel = btn(actions, "取消任务", self.cancel_task, side="right")
        self.global_stop = btn(actions, "停止效果 / 退出模式", lambda: self._perform("stop"), side="right")
        self.feedback_records = Feedback(self, actions, PAGES, status_parent=foot, legacy_version=globals().get("VERSION"))
        self.foot_text = tk.StringVar()
        ttk.Label(actions, textvariable=self.foot_text, style="Card.TLabel", wraplength=650).pack(fill="x")
        self.notebook = ttk.Notebook(root, style="Pages.TNotebook")
        self.notebook.pack(fill="both", expand=True, padx=3, pady=4)
        self.pages = {}
        for name in PAGES:
            frame = ttk.Frame(self.notebook)
            self.notebook.add(frame, text=name)
            self.pages[name] = frame
        self._layout_training(self.pages["手势训练"])
        self._layout_logs(self.pages["运行日志"])
        self._layout_bindings(self.pages["手势与效果"])
        self._layout_pov(self.pages["灯光与光绘"])
        self._layout_settings(self.pages["魔杖设置"])
        self._layout_upgrade(self.pages["模型与固件"])
        self._layout_home(self._overview_view(self.pages[PAGES[0]]))
        self.config_host_entry = self.global_host
        self.notebook.bind("<<NotebookTabChanged>>", self._page_changed)

    def _overview_view(self, parent):
        view = tk.Canvas(parent, bg=BG, highlightthickness=0)
        view.feedback_viewport = True
        bar = ttk.Scrollbar(parent, orient="vertical", command=view.yview, takefocus=True)
        bar.pack(side="right", fill="y")
        view.pack(side="left", fill="both", expand=True)
        view.configure(yscrollcommand=bar.set)
        contents = ttk.Frame(view)
        item = view.create_window(0, 0, window=contents, anchor="nw")
        contents.bind("<Configure>", lambda _: view.configure(scrollregion=view.bbox(item)))
        view.bind("<Configure>", lambda event: view.itemconfigure(item, width=event.width))
        bar.bind("<Up>", lambda _: view.yview_scroll(-1, "units"))
        bar.bind("<Down>", lambda _: view.yview_scroll(1, "units"))
        bar.bind("<Prior>", lambda _: view.yview_scroll(-1, "pages"))
        bar.bind("<Next>", lambda _: view.yview_scroll(1, "pages"))
        return contents

    def _layout_home(self, parent):
        self.home_vars = {}
        row = line(parent, pad=7)
        for i, (key, title) in enumerate(
            [
                ("connection", "设备与网络"),
                ("power", "电池与蓝牙"),
                ("recognition", "日常识别"),
                ("model", "杖上模型"),
            ]
        ):
            row.columnconfigure(i, weight=1, uniform="card")
            box = ttk.Frame(row, padding=12, style="Card.TFrame")
            box.grid(row=0, column=i, sticky="nsew", padx=3)
            ttk.Label(box, text=title, style="CardMuted.TLabel").pack(anchor="w")
            a, b = tk.StringVar(), tk.StringVar()
            self.home_vars[key] = a, b
            ttk.Label(box, textvariable=a, style="Key.TLabel", wraplength=196).pack(anchor="w", pady=3)
            ttk.Label(box, textvariable=b, style="CardMuted.TLabel", wraplength=195).pack(anchor="w")
        bar = line(parent)
        for title, var, cmd in (
            ("手势识别", self.recognition_enabled, self._settings_changed),
            ("调试 · 保持唤醒", self.debug_enabled, self._settings_changed),
        ):
            w = ttk.Checkbutton(bar, text=title, variable=var, command=cmd)
            w.pack(side="left", padx=6)
            self.switches.append(w)
        self.quick_services = [btn(bar, key, lambda k=key: self.service(k)) for key in ("ble", "espnow")]
        self.managed_buttons.append(self.quick_services[0])
        self._layout_espnow_hint(parent)
        btn(bar, "刷新状态", self._read_device, side="right")
        self.home_resume = btn(bar, "恢复识别偏好", self._resume, side="right")
        current = block(parent, "最近识别与当前响应")
        self.recognized = tk.StringVar()
        self.output = tk.StringVar()
        ttk.Label(current, textvariable=self.recognized, style="Blue.TLabel", wraplength=865).pack(
            anchor="w", pady=3
        )
        ttk.Label(current, textvariable=self.output, style="Card.TLabel", wraplength=860).pack(anchor="w")
        box = block(parent, "试播手势   ·   执行杖上保存的功能和灯光")
        self.home_status = ttk.Label(
            box, textvariable=self.effects_status, style="CardMuted.TLabel", wraplength=870
        )
        self.home_status.pack(anchor="w", pady=(1, 5))
        grid = ttk.Frame(box, style="Card.TFrame")
        grid.pack(fill="x")
        self.home_play = []
        for i, name in enumerate(GESTURES):
            grid.columnconfigure(i % 5, weight=1, uniform="buttons")
            b = ttk.Button(
                grid, text=str(i) + "  " + name + "\n待读取", command=lambda n=i: self._perform("trigger", n)
            )
            b.grid(row=i // 5, column=i % 5, padx=3, pady=3, sticky="ew")
            self.home_play.append(b)
        self.home_read = ttk.Button(grid, text="读取绑定", command=self._read_bindings)
        self.home_read.grid(row=2, column=3, sticky="ew", padx=3)
        ttk.Button(grid, text="编辑绑定 →", command=lambda: self.go("手势与效果")).grid(
            row=2, column=4, sticky="ew", padx=3
        )
        events = block(parent, "最近运行事件")
        btn(events, "查看完整过程 →", self.open_trigger, side="right")
        self.recent = tk.Listbox(
            events,
            height=5,
            relief="flat",
            highlightthickness=0,
            fg=INK,
            bg="white",
            font=("Noto Sans CJK SC", 10),
            selectbackground=BLUE,
        )
        self.recent.pack(fill="x", expand=True)
        self.recent.bind("<<ListboxSelect>>", self._open_event)

    def _open_event(self, _):
        sel = self.recent.curselection()
        if self.runtime.feed.cursor[0] != self._wand_id or not sel or sel[0] >= len(self.runtime.feed.rows):
            return
        row = self.runtime.feed.rows[-1 - sel[0]]
        self.go("运行日志")
        if row["trigger_id"]:
            self.log_tabs.select(0)
            iid = f"{row['device_id']}-{row['boot_id']}-{row['trigger_id']}"
            if iid in self.groups:
                self.timeline.selection_set(iid)
                self.timeline.see(iid)
                self._detail()
        else:
            self.log_tabs.select(1)
            self.runtime.shortcut("")
            key = f"{row['boot_id']}-{row['seq']}"
            if self.runtime.tree.exists(key):
                self.runtime.tree.selection_set(key)
                self.runtime.tree.see(key)

    def go(self, name):
        self.notebook.select(self.pages[name])

    def _page_changed(self, _=None):
        if not self._controls_ready:
            return
        name = PAGES[self.notebook.index("current")]
        if name != "魔杖设置":
            self.hide_passwords()
        self.page_name.set(name)
        for key, w in self.nav_buttons.items():
            w.configure(bg=BLUE if key == name else INK, fg="white" if key == name else "#c8d9f2")
        if self.persist_timer:
            self._persist()
        if name == "模型与固件":
            self.scan_library()
        if name == "手势训练":
            self._train_tab()
        if self.linked:
            if name in ("魔杖总览", "运行日志", "手势与效果") and self._runtime_supported:
                self.runtime.request()
            if name in ("魔杖总览", "手势与效果") and self.draft is None:
                self.want_bindings = True
            self.next_status = 0

    def _help(self):
        if not dialogs.open_manual(USER_GUIDE):
            self._help_summary()

    def _about(self):
        info = get_build_info()
        lines = [f"Console 版本：{info.version}", f"构建：{info.display}"]
        if info.commit:
            lines.extend((f"构建日期（UTC）：{info.build_date}", f"Console 提交：{info.commit}"))
        self.report("关于魔杖控制中心", "\n".join(lines))

    def report(self, title, text, confirm=False):
        return dialogs.report(self.root, title, text, confirm)

    def choose(self, title, items, apply):
        def submit(value):
            try:
                apply(value)
            except (KeyError, ValueError, OSError, DeviceError) as exc:
                self.notice(exc)

        dialogs.choose(self.root, title, items, submit)

    def boot(self):
        return (self._device_state or {}).get("network", {}).get("boot_id")

    def _mode_problem(self):
        s = self._device_state or {}
        if not self.linked:
            return "请先查找并核对魔杖"
        if s.get("transitioning"):
            return "模式切换中，请等待设备确认"
        if s.get("resume_required"):
            return "异常暂停，请在总览恢复识别偏好"
        if s.get("session_id") or s.get("actual_mode") in (
            "view",
            "trial",
            "capture",
            "mouse",
            "knob",
            "pov",
            "ota",
        ):
            return "请先退出" + MODE_NAMES.get(s.get("actual_mode"), "当前会话")
        return ""

    def _motion_problem(self):
        if self.checked_session is not None and self.checked_session.features.capture:
            if not self.checked_session.features.control:
                return ""
        return self._mode_problem()

    def update_home(self):
        if not self._controls_ready:
            return
        s = self._device_state or {}
        net = s.get("network", {})
        t = self.telemetry
        model = s.get("model", {})
        info = self.runtime.info
        mode = s.get("actual_mode", "")
        active = info.get("current", {})
        if self.linked:
            ip = net.get("ip") or self.host.get()
            rssi = "热点" if net.get("mode") == "ap" else "网络待查"
            if net.get("mode") == "sta":
                rssi = f"{net['rssi']} dBm" if net.get("rssi") is not None else "信号待查"
            battery = f"{t['battery']:.0f}%" if isinstance(t.get("battery"), (float, int)) else "电量待查"
            charge = "充电中" if t.get("charging") else "电池供电" if "charging" in t else "充电待查"
            ble = (
                "蓝牙已连接"
                if t.get("ble_connected")
                else "蓝牙待连接"
                if t.get("ble")
                else "蓝牙关闭"
                if "ble" in t
                else "蓝牙待查"
            )
            rec = (
                "识别运行中"
                if s.get("recognition_running")
                else "异常暂停"
                if s.get("resume_required")
                else MODE_NAMES.get(mode, "状态待查")
            )
            if s.get("transitioning"):
                rec = "切换中"
            kind = "个人模型" if model.get("kind") == "personal" else "内置模型" if model else "未知模型"
            sec = model.get("max_motion_ms", 0) / 1000
            self.headline.set(f"{self._wand_id}  ·  {rssi}  ·  {battery} {charge}  ·  {ble}  ·  {rec}")
            network_name = net.get("wifi_ssid") if self.simulated and net.get("mode") == "sta" else None
            config_revision = ""
            if self.simulated and self.config_session == (self._wand_id, self.boot()) and self.config:
                config_revision = f"  ·  配置版本 {self.config['revision']}"
            cards = [
                (
                    ip,
                    ("家庭 Wi-Fi   " if net.get("mode") == "sta" else "")
                    + (f"{network_name}  ·  " if network_name else "")
                    + rssi
                    + config_revision
                    + "  ·  "
                    + time.strftime("%H:%M:%S", time.localtime(self.seen)),
                ),
                (battery + "  " + charge, ble),
                (
                    rec,
                    "偏好 "
                    + ("开启" if s.get("recognition_enabled") else "关闭")
                    + "  ·  "
                    + MODE_NAMES.get(s.get("target_mode", mode), "待确认"),
                ),
                (
                    f"{kind} · {sec:g} 秒",
                    t.get("firmware", info.get("firmware", self.current_caps.get("firmware", "版本待查"))),
                ),
            ]
            result = info.get("prediction")
            self.recognized.set(
                f"最近识别    {runtime_log.gesture_label(result['gesture'])}    {result['confidence']:.2%}    "
                + runtime_log.CODES.get(result["code"], result["code"])
                if result
                else ("尚无模拟手势识别结果" if self.simulated else "尚无真实手势识别结果")
            )
            phase = runtime_log.PHASES.get(info.get("phase"), "等待运行状态")
            if active:
                phase += " · " + runtime_log.label(active)
            if "remaining_ms" in info:
                phase += f" · 停稳再平扫一次，剩余 {info['remaining_ms'] / 1000:.1f} 秒"
            last = info.get("last")
            if last:
                events = self.groups.get(f"{self._wand_id}-{info.get('boot_id')}-{last['trigger_id']}")
                outcome = (
                    dev.describe_group(events)[-1]
                    if events
                    else runtime_log.CODES.get(last["code"], last["code"])
                )
                phase += f"    上次 #{last['trigger_id']} · " + runtime_log.label(last) + " · " + outcome
            self.output.set(self._mode_problem() or phase if not active else phase)
            channel = net.get("channel", self.radio_channel)
            channel_label = "信道读取失败" if self.network_error else "信道未提供"
            if channel:
                channel_label = f"信道 {channel}"
            self.network_live.set(
                f"当前运行  ·  {net.get('mode', '未知').upper()}  ·  {ip}  ·  {rssi}  ·  {channel_label}"
                + (f"  ·  {network_name}" if network_name else "")
            )
            missing = "读取失败" if self.telemetry_error else "当前固件未提供"
            mqtt = {True: "未连接", False: "未配置"}.get(t.get("mqtt_configured"), missing)
            if t.get("mqtt_connected"):
                mqtt = "已连接"
            esp = {True: "已开启", False: "已关闭"}.get(t.get("espnow"), missing)
            self.services_live.set(f"当前运行  ·  {ble}  ·  ESP-NOW {esp}  ·  HA / MQTT {mqtt}")
            self.telemetry_text.set(
                f"{charge}  {battery}   ·   {t.get('voltage', '—')} V   ·   电量趋势 {t.get('rate', '—')} %/h   ·   芯片 {t.get('temperature', '—')} °C\n"
                f"空闲内存 {t.get('free_heap', '—')} B   ·   最大连续块 {t.get('largest_block', '—')} B   ·   已开机 {int(t.get('uptime_ms', info.get('uptime_ms', 0)) // 1000)} 秒   ·   复位码 {t.get('reset_reason', '—')}\n"
                f"{ble}   ·   键盘{'可用' if t.get('keyboard') else '未确认'}   ·   ESP-NOW {esp}   ·   HA / MQTT {mqtt}"
                + ("\nESP-NOW 需要在线且信道 1" if t.get("espnow_allowed") is False else "")
                + ("\n设备遥测读取失败，稍后自动重试" if self.telemetry_error else "")
            )
        else:
            stale = (
                "上次读取 " + time.strftime("%H:%M:%S", time.localtime(self.seen))
                if self.seen
                else "点击右上角查找魔杖"
            )
            self.headline.set(self.offline_reason[:49])
            cards = [
                ("等待连接", stale),
                ("—", "电池与蓝牙待查"),
                ("状态未知", "连接后核对偏好"),
                ("—", "版本和时长待查"),
            ]
            self.recognized.set("连接魔杖后查看最近一次真实识别")
            self.output.set(self.offline_reason)
            self.telemetry_text.set("当前状态未知 · " + stale)
            self.network_live.set("当前网络 · 尚未连接")
            self.services_live.set("服务状态 · 尚未连接")
        for (a, b), (one, two) in zip(self.home_vars.values(), cards):
            a.set(one)
            b.set(two)
        title = "BLE" + (" · 开" if t.get("ble") else " · 关" if "ble" in t else " · —")
        for w in (self.quick_services[0], self.controls["ble"]):
            w.configure(text=title)
        self._refresh_espnow()
        for i, w in enumerate(self.home_play):
            desc = "待读取"
            if self._saved_rows and self._binding_id == self._wand_id:
                r = self._saved_rows[i]
                fn = r["function"]["type"]
                name = next(
                    (
                        a["name"]
                        for a in self._device_pov_assets
                        if a["id"] == r["light"]["params"].get("asset_id")
                    ),
                    LIGHTS[r["light"]["type"]],
                )
                desc = (
                    "已禁用" if not r["enabled"] else (FUNCTIONS[fn] + " · " if fn != "none" else "") + name
                )
            w.configure(text=f"{i}  {GESTURES[i]}\n{desc[:16]}")
        self.recent.delete(0, "end")
        if self.runtime.feed.cursor[0] != self._wand_id:
            self.recent.insert("end", "当前设备尚未读取事件")
            return
        if not self.runtime.feed.rows:
            self.recent.insert("end", "尚无事件 · 连接后可查看最近记录")
        for row in list(self.runtime.feed.rows)[-5:][::-1]:
            self.recent.insert("end", "    ".join(x for x in runtime_log.fields(row) if x))
            self.recent.itemconfigure(
                "end", fg={"error": "#b91c1c", "ok": "#08734a", "warn": "#a05214"}.get(row["level"], INK)
            )

    def _device_job(self, name, work, apply=None, *, verify_id=""):
        if self._runtime_blocked() and not (
            name == "网络诊断"
            and self.network_panel.running
            and not self.wizard_running
            and not self._device_job_active
        ):
            self.notice("请先结束占用设备的任务")
            return
        lifetime = self.connection_epoch.lifetime
        try:
            client = self.device_access.client(self.host.get(), lifetime=lifetime)
        except (ValueError, DeviceError) as exc:
            self.notice(exc)
            return
        gen = self._device_generation
        self.connection_epoch.invalidate_status()
        self._device_job_active = True
        self.device_job = name
        self.notice(name + "…")
        self._refresh_device_controls()

        def execute():
            lifetime.check()
            if verify_id:
                inspect_device(client, verify_id)
            return work(client)

        submit_result("wand-device", execute, lambda value, error: self.center_queue.put(
            ("job", gen, name, apply, value, error)))

    def _apply_device(self, value):
        previous = self.boot()
        was_blocked = bool(self._mode_problem())
        self._update_control_state(value)
        if not self._device_state:
            return
        text = self.device_status.get()
        for raw, name in (
            ("personal", "个人模型"),
            ("builtin", "内置模型"),
            ("boot_preference", "按启动偏好运行"),
            ("gesture_mode", "已进入特殊模式"),
            ("bindings_changed", "已更新绑定"),
            ("settings_changed", "偏好已更新"),
            ("session_finished", "运动会话已结束"),
            ("user_resume", "已恢复偏好"),
            ("session_interrupted", "会话意外中断"),
        ):
            text = text.replace(raw, name)
        self.device_status.set(text)
        new = self.boot()
        if previous is not None and previous != new:
            if self.connection_epoch.change_host():
                self._stop_device_streams()
                self.status_inflight = self.round_checking = False
            if self.checked_session and self.checked_session.boot_id != new:
                self.checked_session = replace(
                    self.checked_session, boot_id=new, features=Features(control=True), model_storage=None,
                )
                self.capabilities = None
            self.reset_config(reason="正在读取")
            self.telemetry = {}
            self.radio_channel = None
            self._binding_blocked = True
            self.want_bindings = True
            self.runtime.reset()
        self.linked = True
        if self.draft and self.draft.identity != self._wand_id:
            self._binding_blocked = True
        self.status_failures = 0
        self.seen = time.time()
        self.next_status = time.monotonic() + 3
        if value.get("caps"):
            self.current_caps = value["caps"]
            self._wand_id = self.current_caps["device_id"]
            self._runtime_supported = self.current_caps.get("runtime_version") == 1
        if "telemetry" in value:
            self.telemetry = value["telemetry"]
            self.telemetry_error = value.get("telemetry_error", "")
            self.network_error = value.get("network_error", "")
            self.radio_channel = self._device_state.get("network", {}).get("channel")
            outcome = self._espnow_result
            if outcome and outcome[1] == "channel" and self.telemetry.get("espnow_allowed") is True:
                self._espnow_result = None
        if self.current_caps.get("management_version") != 1:
            self.reset_config(clear=True, reason="当前固件未提供")
            self.management_note.set("当前固件未提供设备配置接口，可使用原网页控制台或终端。")
        elif "config" in value:
            self._set_config(value["config"])
        elif "config_error" in value:
            self.config_failed(value["config_error"])
        elif self.config_session != (self._wand_id, new):
            self.reset_config(reason="正在读取")
        self.update_home()
        if was_blocked and not self._mode_problem() and not self.busy:
            self._schedule_refresh()

    def _read_device(self):
        if self._runtime_blocked():
            return
        ident = self.pinned_device_id or self._wand_id
        access = self.device_access
        self.reset_config(reason="正在读取")

        def apply(value):
            outcome = self._espnow_result
            received = value.get("telemetry", {}).get("espnow")
            if outcome and outcome[0] == self._device_generation and outcome[1] == "unconfirmed":
                if type(received) is bool and received is not outcome[2]:
                    self._espnow_result = None
            self._apply_device(value)
            self.want_bindings = True
            self.runtime.request()

        self._device_job("读取设备状态", lambda c: access.snapshot(c, ident, True), apply)

    def _check(self, *, expected_id=None):
        if self.busy or self._device_job_active or self.wizard_running or self._finder or self._view_thread:
            return
        self.connection_mode = "unknown"
        host, expected = self.host.get(), expected_id or self.pinned_device_id or self._wand_id or None
        access, cancel = self.device_access, self.connection_epoch.lifetime.cancel
        self._device_job("魔杖检查", lambda _: access.check(host, cancel=cancel, expected_id=expected),
                         self._apply_check_result)

    def _apply_check_result(self, value, wand=None, note="", *, checked_state=None):
        if value.get("identity_changed") and self.connection_epoch.change_host():
            self._reset_device_for_host(keep_draft=bool(self.draft))
        old = self._wand_id
        session = value.get("session")
        self.checked_session = session
        self._show_checked_device(value, wand, note)
        if session is not None:
            self._wand_id = session.device_id
            if session.device_id:
                self.pinned_device_id = session.device_id
        if old and self._wand_id != old and self._wand_id:
            self._clear_bindings()
            self.runtime.reset()
            self.reset_config(clear=True)
            self.telemetry = {}
            self.radio_channel = None
        if self.connection_mode == "ota":
            self.mark_offline("OTA 模式 · 请到模型与固件继续或核验上次任务")
            return
        if not self._wand_id or (session is not None and not session.features.control):
            self._device_state = self._device_settings = None
            self._control_available = self._runtime_supported = self._check_state_pending = False
            self.mark_offline(value.get("details") or "未核实设备 · 请查找魔杖", keep_session=True)
            return
        self.current_caps = value.get("capabilities") or {}
        self.telemetry = dev.info43(value.get("info", ""))
        self.want_bindings = self._check_state_pending = self.want_verify = True
        state = checked_state if checked_state is not None else value.get("control_state")
        if state is None:
            state = probe.control_payload(value.get("state"))
        if state is not None:
            self._apply_device(dict(state, caps=self.current_caps))
        self.notice(self.device_identity.get())

    def _close_finder(self, manual):
        self._finder = None
        if self._switching_device:
            return
        self.refresh()
        if manual:
            self.global_host.focus_set()
            self.global_host.selection_range(0, "end")

    def _accept_wand(self, checked, note):
        if self._mode_switch_problem() or not self._persist():
            return False
        if self.host.get().strip() != checked.wand.ip:
            self.host.set(checked.wand.ip)
            if self.host.get().strip() != checked.wand.ip:
                return False
        elif self.pinned_device_id and (checked.wand.device_id != self.pinned_device_id or
                (self.checked_session and self.checked_session.boot_id != checked.wand.boot_id)):
            if not self._change_device_host():
                return False
        self._apply_check_result(checked.report, checked.wand, note, checked_state=checked.state)
        self.refresh()

    def _host_changed(self, *args):
        if self._switching_device:
            return
        if not self._change_device_host():
            self._switching_device = True
            try:
                self.host.set(self._bound_host)
            finally:
                self._switching_device = False
        else:
            self._bound_host = self.host.get()

    def _change_device_host(self):
        if not self.connection_epoch.change_host():
            self.notice("设备正在写入，请在当前操作结束后修改地址。")
            return False
        keep_draft = bool(self.draft and self.draft.edits and not self._persist())
        self._reset_device_selection()
        self._reset_device_for_host(keep_draft)
        self.update_home()
        return True

    def _reset_device_selection(self):
        self.checked_session = None
        self.pinned_device_id = ""
        self.connection_epoch.invalidate_status()
        self.radio_channel = None
        self.linked = False
        self.want_bindings = False
        self.want_verify = False
        self.reset_config(clear=True)
        self.telemetry = {}
        self.current_caps = {}
        self.seen = 0
        self.offline_reason = "地址发生变化，请重新检查"
        self.last_follow = None
        self._clear_device_log()
        self.cmd_history.clear()
        self.cmd_index = 0

    def mark_offline(self, why, *, keep_session=False):
        if not keep_session:
            self.checked_session = None
            self.capabilities = None
        self.connection_epoch.invalidate_status()
        self.linked = False
        self.want_verify = False
        self.reset_config()
        self._binding_blocked = True
        self._log_cancel.set()
        self.want_bindings = False
        self.runtime.summary.set("状态未知 · 请重新检查魔杖")
        self.offline_reason = str(why)
        self.device_status.set(self.offline_reason)
        self.notice(why)
        self.update_home()

    @property
    def status_ticket(self) -> int:
        return self.connection_epoch.status_ticket

    def _status_read(self):
        ident, host, gen, ticket = self._wand_id, self.host.get(), self._device_generation, self.status_ticket
        session = self.config_session
        access, lifetime = self.device_access, self.connection_epoch.lifetime
        self.status_inflight = True

        def read():
            try:
                lifetime.check()
                snap = access.snapshot(access.client(host, lifetime=lifetime), ident, config_session=session)
            except Exception as exc:
                snap = exc
            self.center_queue.put(("status", gen, ticket, snap))

        threading.Thread(target=read, daemon=True, name="wand-poll").start()

    def _center_tick(self):
        try:
            for item in pending(self.center_queue, 75):
                self._receive(item)
            if not self._runtime_read_blocked() and not self._check_state_pending:
                if self.want_bindings and not self._runtime_blocked():
                    self.want_bindings = False
                    self._read_bindings()
                elif self.want_verify and not self._runtime_blocked():
                    self.want_verify = False
                    self.verify_pending()
                elif (
                    self.linked
                    and self._wand_id
                    and not self.status_inflight
                    and time.monotonic() >= self.next_status
                ):
                    self._status_read()
                    if self._runtime_supported and self.page_name.get() in ("魔杖总览", "手势与效果"):
                        self.runtime.request()
            self.observe_button.configure(text=self.runtime.live_button.cget("text"))
            self._timeline()
            if self.runtime.follow:
                self.last_follow = self.runtime.follow
            if self.runtime.info != getattr(self, "last_runtime_info", None):
                self.last_runtime_info = self.runtime.info
                self.update_home()
            if self.runtime.info and self.runtime.info.get("bindings_revision") is not None and self.draft:
                if (
                    self.runtime.info["bindings_revision"] != self.draft.base["revision"]
                    and not self._device_job_active
                    and not self.runtime.reading
                    and not self.runtime.pending
                ):
                    self._binding_blocked = True
                    self.effects_status.set("杖上绑定版本变化，请重新读取。草稿已保留。")
            task = self.task_text.get()
            if self.background and not task.startswith(self.background):
                task = f"{self.background}中   ·   " + task
            self.foot_text.set(self.help_hint.get() or task)
        except Exception as exc:
            self.notice(str(exc))
        finally:
            if self.root.winfo_exists():
                self.root.after(180, self._center_tick)

    def _receive(self, item):
        kind = item[0]
        if kind == "status":
            _, gen, ticket, result = item
            if gen != self._device_generation:
                return
            self.status_inflight = False
            if not self.connection_epoch.accepts_status(gen, ticket) or self._runtime_read_blocked():
                return
            if isinstance(result, Exception):
                self.feedback_records.error("device_status", result)
                self.hide_passwords()
                self.status_failures += 1
                self.next_status = time.monotonic() + 2
                self.headline.set(
                    "暂未响应 · 上次状态 " + time.strftime("%H:%M:%S", time.localtime(self.seen))
                )
                if isinstance(result, dev.DeviceChanged):
                    if self.connection_epoch.change_host():
                        self._reset_device_for_host(keep_draft=bool(self.draft))
                    self.mark_offline("设备或启动周期已变化，请重新查找魔杖")
                elif self.status_failures >= 2:
                    self.mark_offline("连接待核实，请点击检查或查找魔杖")
            else:
                self._apply_device(result)
        elif kind == "job":
            _, gen, name, apply, result, error = item
            if gen != self._device_generation:
                return
            self._device_job_active = False
            self._trigger_pending = None
            if error is None and apply:
                try:
                    apply(result)
                except Exception as exc:
                    error = exc
            if error:
                self.feedback_records.error("device_job", error)
                if name == dev.ESPNOW_JOB:
                    payload = getattr(error, "payload", None)
                    code = payload.get("error") if isinstance(payload, dict) else None
                    _, _, expected = self._espnow_result
                    self._espnow_result = (self._device_generation,
                                          code if code in ("channel", "unconfirmed") else "failed", expected)
                msg = str(error)
                self.notice(msg)
                if name in ("查看密码", "读取配置", "保存设备设置", "核验安装与绑定"):
                    if isinstance(error, dev.DeviceChanged):
                        self.mark_offline(msg)
                    elif name == "查看密码":
                        self.hide_passwords()
                        self.management_note.set("密码未显示 · " + msg)
                    elif name == "核验安装与绑定":
                        self.result_label.configure(foreground="#a05214")
                        self.job_detail.set("暂时无法核实安装结果 · " + msg)
                    else:
                        self.config_failed(msg, saving=name == "保存设备设置")
                    self.refresh()
                    return
                self.effects_status.set(msg)
                self.device_status.set(msg)
                self.management_note.set(msg)
                self.runtime.note.set(msg)
                if name == "网络诊断":
                    self.network_panel.done(msg)
                if name in ("读取设备状态", "魔杖检查"):
                    self.mark_offline(msg)
                elif name == "读取设备绑定":
                    self._binding_blocked = True
                if name == "实机操作":
                    self.runtime.request()
                if self._device_state:
                    self.debug_enabled.set(self._device_state["debug_enabled"])
                    self.recognition_enabled.set(self._device_state["recognition_enabled"])
            else:
                if self.task_text.get() == name + "…":
                    self.notice(name + " · 已完成")
            self.next_status = time.monotonic() + 0.4
            self.refresh()
        elif kind == "background":
            if item[1] is self.app_cancel and self.background and item[2] == "error":
                self.feedback_records.error("background")
            self.background_event(*item[1:])
        elif kind == "scan":
            self.show_scan(*item[1:])
        elif kind == "round":
            if item[1] != self._device_generation:
                return
            self.round_checking = False
            self.round_result = item[2:]
            if not self.busy:
                self.refresh()

    def _can_perform(self):
        return bool(
            self._can_execute_binding() and not self._mode_problem() and self.draft and not self.draft.uncertain
        )

    def _perform(self, operation, number=None):
        if self._runtime_blocked() or not self.linked:
            self.notice("请重新连接设备或结束占用任务")
            return
        if operation != "stop":
            if not self._can_perform():
                self.notice(self._mode_problem() or "请先读取并核对绑定")
                return
            idx = int(self.binding_gesture.get()) if operation == "preview" else number
            row = self.draft.row(idx) if operation == "preview" else self._saved_rows[idx]
            if row["enabled"] and row["function"]["type"] != "none":
                if not messagebox.askyesno(
                    "执行模拟绑定" if self.simulated else "执行完整绑定",
                    (f"在模拟魔杖试播手势 {idx}\n" if self.simulated else f"手势 {idx} 将执行外部功能\n")
                    + f"{bd.row_text(row, self._assets())}\n确认试播？",
                    parent=self.root,
                ):
                    return
        self._execute_binding(operation, number)

    def _refresh_device_controls(self):
        if not self._controls_ready:
            return
        blocked = self._runtime_blocked()
        viewing = self._view_thread is not None
        busy = self.busy or ("升级中" if self.wizard_running else "设备任务未结束")
        special = self._mode_problem()
        managed = self._mgmt()
        for w in (
            self.global_host,
            self.find_button,
            self.global_check,
            self.home_read,
            self.bindings_read_button,
            self.state_read_button,
        ):
            enable(
                w,
                not blocked
                or (
                    not self.busy
                    and not self._device_job_active
                    and not self._finder
                    and not self.critical
                    and not viewing
                    and not self.wizard_running
                ),
                busy,
            )
        if self.simulated:
            self.global_host.configure(state="readonly")
        self.device_mode_button.disabled_reason = self._mode_switch_problem()
        self.network_panel.controls(blocked)
        for w in self.switches + [self.view_toggle]:
            motion = w in (self.view_toggle, self.view_switch)
            ok = bool(self.linked and not blocked and (not special if motion else self._device_settings))
            enable(w, (motion and viewing) or ok, special or busy)
        for w in (self.resume_button, self.home_resume):
            enable(
                w,
                self.linked and not blocked and (self._device_state or {}).get("resume_required"),
                "仅异常暂停时需要恢复",
            )
        for w in self.managed_buttons:
            enable(w, managed, "需要 4.4 固件及空闲设备")
        self._refresh_espnow()
        editable = managed and self._config_current() and self.background != "编译"
        for w in self.config_actions:
            enable(w, editable, "请先刷新设备设置并结束占用任务")
        saving_config = self._device_job_active and getattr(self, "device_job", "") == "保存设备设置"
        for key, field in self.fields.items():
            provided = (self.config or {}).get(dev.PASSWORD_FLAGS.get(key, key)) is not None
            enable(
                field,
                self.linked and provided and not saving_config and not self.wizard_running,
                "请先读取支持该字段的设备设置",
            )
        for key, button in self.password_buttons.items():
            enabled = editable and self.config.get(dev.PASSWORD_FLAGS[key]) is True
            enable(button, enabled or self.revealed_password == key, "需要已核实且已设置的密码")
        enable(
            self.global_stop,
            self.linked and self._runtime_supported and not blocked and bool(self.runtime.info or self.draft),
            "请先读取设备状态并结束占用任务",
        )
        d = self.draft
        count = len(d.edits) if d else 0
        valid = bool(
            d and not any(d.problem(i) for i in range(13)) and any(d.row(i)["enabled"] for i in range(13))
        )
        pending = self._device_job_active or self.critical
        allow = self._can_perform()
        for i, (home, play) in enumerate(zip(self.home_play, self.trigger_buttons)):
            for w in (home, play):
                enable(w, allow, special or "先读取绑定和 4.3 以上固件的状态")
            n, text, expiry = self._recent_action
            state = (
                "请求中…"
                if self._trigger_pending == i
                else text
                if n == i and expiry > time.monotonic()
                else "▶ 试播"
            )
            if str(play.cget("text")) != state:
                play.configure(text=state)
        enable(self.play_saved, allow, special or "请重新读取绑定")
        n = int(self.binding_gesture.get())
        enable(
            self.preview_device,
            allow and not d.problem(n),
            special or (d.problem(n) if d else "") or "请核实绑定",
        )
        enable(
            self.bindings_save_button,
            count
            and valid
            and self.linked
            and not special
            and not blocked
            and not self._binding_blocked
            and not d.uncertain
            and not d.base.get("config_error"),
            special or "没有修改或存在待核对的行",
        )
        self.bindings_save_button.configure(text=f"保存绑定到魔杖 · {count} 项")
        if d and d.base.get("config_error"):
            self.bindings_reset_button.pack(side="right")
        else:
            self.bindings_reset_button.pack_forget()
        for w in (self.diff_button, self.discard_all):
            enable(w, count and not pending, "没有待处理修改")
        enable(self.discard_row, d and n in d.edits and not pending, "本行没有修改")
        enable(self.color_bindings_button, d and not pending, "需要已有设备快照")
        enable(self.log_switch, not self.critical, "写入期间不可用")
        enable(
            self.pov_upload_button,
            self._pov_library and not self.draft_asset and not self._draft_pending and not blocked,
            "请先保存素材并结束当前任务",
        )
        enable(
            self.pov_add_button,
            self.draft_asset and not self._draft_pending and not self.critical,
            "先完成有效预览",
        )
        enable(
            self.task_cancel,
            (self.background or self.busy) and not self.critical,
            "写入期间不可中断，或当前无任务",
        )
        self.refresh_jobs()
        saving = self._device_job_active and getattr(self, "device_job", "") == "保存绑定到魔杖"
        if getattr(self, "form_locked", None) != saving:
            self.form_locked = saving
            for field in (
                *self.binding_controls,
                self.key_pick,
                self.parameter_entry,
                self.binding_enabled_switch,
                self.reverse_button,
                self.binding_preset_combo,
                *self.param_entries.values(),
                self.resolve_button,
            ):
                field.state(["disabled" if saving else "!disabled"])
        if self.background == "编译":
            for w in self.switches + self.managed_buttons:
                enable(w, False, "固件准备中，完成后再更改设备设置")
            enable(self.bindings_save_button, False, "正在编译固件，请稍后保存绑定")
        if self.wizard_running:
            for w in (
                *self.settings_controls,
                self.recover_button,
                self.restore_button,
                self.model_choice,
                self.promote_button,
            ):
                enable(w, False, "升级期间禁止更改输入")
        if self._device_job_active or self._finder or viewing or self.wizard_running:
            for w in (*self.capture_buttons, *self.recollect_buttons, self.trial_button):
                enable(w, False, busy)

    def _runtime_read_blocked(self):
        return (
            not self.linked
            or self.wizard_running
            or self.critical
            or self._device_job_active
            or self._finder
            or self.closing
        )

    def _runtime_blocked(self):
        return bool(self.wizard_running or self._device_busy())

    def _settings_changed(self):
        if self.linked and not self._runtime_blocked():
            self._save_preferences()

    def _space(self, event):
        if self.page_name.get() == "手势训练" and self.train_section.get() in ("手势采集", "识别试练"):
            return super()._space(event)

    def _close(self):
        if self.critical or self.connection_epoch.lifetime.writing or self.confirming:
            self.notice("正在写入或等待确认，暂不可关闭")
            return
        if not self._persist() and not messagebox.askyesno(
            "草稿尚未保存", "电脑写入失败，仍要关闭？", parent=self.root
        ):
            return
        if self.background:
            if messagebox.askyesno("任务尚未结束", "取消后台任务并保留已完成的数据？", parent=self.root):
                self.cancel_task()
            return
        self._close_device()
