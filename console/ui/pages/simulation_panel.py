"""Controls for the local simulation, reachable from every Console page."""

import tkinter as tk
from tkinter import ttk

from console.capture.gestures import GESTURES
from console.device.device_client import DeviceError
from console.simulation.scenarios import FAULTS, SCENARIOS


class SimulationPanel(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.access = app.device_access
        self.title("模拟控制面板")
        self.transient(app.root)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        form = ttk.Frame(self, padding=14)
        form.pack(fill="both", expand=True)
        self.message = tk.StringVar(self)
        self.scenario = tk.StringVar(self, SCENARIOS[self.access.scenario])
        self.keep = tk.BooleanVar(self, True)
        self._choice(form, 0, "预设场景", self.scenario, SCENARIOS.values())
        ttk.Checkbutton(form, text="保留已保存的模拟数据", variable=self.keep).grid(row=0, column=2, padx=8)
        self.load_button = self._button(form, 0, 3, "应用场景", self.load)
        self.reset_button = self._button(form, 0, 4, "重置场景", lambda: self.load(reset=True))

        self.device_id = tk.StringVar(self)
        self.name = tk.StringVar(self)
        self.version = tk.StringVar(self)
        self.battery = tk.StringVar(self)
        self.managed = tk.BooleanVar(self)
        self.charging = tk.BooleanVar(self)
        self.hotspot_visible = tk.BooleanVar(self)
        self.network = tk.StringVar(self)
        for row, (label, value) in enumerate((
            ("设备 ID", self.device_id), ("名称", self.name), ("版本", self.version), ("电量 %", self.battery),
        ), 1):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=4)
            ttk.Entry(form, textvariable=value, width=30).grid(row=row, column=1, sticky="ew")
        for row, (label, value) in enumerate((
            ("启用管理、绑定和采集能力", self.managed), ("充电中", self.charging), ("热点可见", self.hotspot_visible),
        ), 1):
            ttk.Checkbutton(form, text=label, variable=value).grid(row=row, column=2, columnspan=2, sticky="w",
                                                                   padx=8)
        self._choice(form, 5, "当前网络", self.network, ("sta", "ap"))
        ttk.Label(form, text="sta 家庭 Wi-Fi   /   ap 魔杖热点").grid(row=5, column=2, columnspan=2, sticky="w", padx=8)
        self.apply_button = self._button(form, 5, 4, "应用设备状态", self.configure_wand)

        self.fault = tk.StringVar(self, FAULTS["network_loss"])
        self._choice(form, 6, "注入故障", self.fault, FAULTS.values())
        self.arm_button = self._button(form, 6, 2, "触发故障", self.arm)
        self.recover_button = self._button(form, 6, 3, "恢复网络及故障", self.recover)
        self.reboot_button = self._button(form, 6, 4, "模拟重启", self.reboot)
        self.change_address = tk.BooleanVar(self)
        self.gesture = tk.StringVar(self, "0 · " + GESTURES[0])
        self._choice(form, 7, "手势事件", self.gesture, [f"{i} · {name}" for i, name in enumerate(GESTURES)])
        self.gesture_button = self._button(form, 7, 2, "模拟识别", self.trigger)
        ttk.Checkbutton(form, text="重启后换地址", variable=self.change_address).grid(row=7, column=4)
        self.link_button = self._button(form, 7, 3, "断开 / 重连", self.toggle_link)
        ttk.Label(form, textvariable=self.message, wraplength=665).grid(row=8, column=0, columnspan=5,
                                                                        sticky="w", pady=(10, 0))
        ttk.Label(form, text=f"模拟文件目录  {app.storage}", wraplength=665).grid(
            row=9, column=0, columnspan=5, sticky="w", pady=(4, 0))
        self.bind("<FocusIn>", self._on_focus)
        self._shown_host = None
        self.update_form()

    def _choice(self, form, row, label, var, values):
        ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=4)
        ttk.Combobox(form, textvariable=var, state="readonly", width=28, values=tuple(values)).grid(
            row=row, column=1, sticky="ew")

    def _button(self, form, row, col, label, callback):
        button = ttk.Button(form, text=label, command=lambda: self._run(callback))
        button.grid(row=row, column=col, padx=3, pady=4)
        return button

    def _run(self, callback):
        if not self.app.simulated or self.app.device_access is not self.access:
            self.destroy()
            return
        try:
            callback()
        except (DeviceError, ValueError, OSError) as error:
            self.message.set(str(error))

    def _on_focus(self, _):
        if self._shown_host != self._host():
            self.update_form()

    def _host(self):
        host = self.app.host.get()
        try:
            self.access.describe(host)
        except DeviceError:
            return self.access.host
        return host

    def update_form(self):
        self._shown_host = self._host()
        for key, value in self.access.describe(self._shown_host).items():
            getattr(self, key).set(value)
        self.change_address.set(self.access.scenario == "new_ip")
        if self.access.scenario in FAULTS:
            self.fault.set(FAULTS[self.access.scenario])
        self.message.set("当前场景 · " + SCENARIOS[self.access.scenario])

    def load(self, reset=False):
        value = next(key for key, label in SCENARIOS.items() if label == self.scenario.get())
        self.app._reset_simulation(value, preserve=self.keep.get() and not reset)
        self.update_form()
        instructions = {
            "network_loss": "连接模拟魔杖后，点「触发故障」模拟途中断网。",
            "new_ip": "连接模拟魔杖后，点「模拟重启」更换地址。",
            "hidden_hotspot": "家庭网络可发现模拟魔杖。切到 ap 后模拟热点不可见。",
        }
        self.message.set(instructions.get(value, "已应用模拟场景，请从正常入口查找或检查魔杖。"))

    def configure_wand(self):
        self.app._simulation_idle()
        host = self._host()
        self.access.configure(host, device_id=self.device_id.get().strip(), name=self.name.get(),
                              version=self.version.get(), managed=self.managed.get(), battery=int(self.battery.get()),
                              charging=self.charging.get(), network=self.network.get(),
                              hotspot_visible=self.hotspot_visible.get())
        self.app._change_device_host()
        self.app._check()
        self.message.set("已应用设备状态，正在重新核对。")

    def arm(self):
        fault = next(key for key, label in FAULTS.items() if label == self.fault.get())
        self.access.set_fault(fault, host=self._host())
        if fault == "network_loss":
            self.app._simulation_disconnect("模拟途中断网 · 可在面板恢复。")
        self.message.set("已触发 · " + FAULTS[fault])

    def recover(self):
        self.access.recover()
        self.app.runtime.request()
        self.message.set("已恢复模拟设备。需要时请查找或重新检查。")

    def reboot(self):
        self.app._simulation_idle()
        host = self._host()
        updated = self.access.reboot(host, change_address=self.change_address.get())
        self.app._simulation_disconnect("模拟重启完成 · 请通过查找或检查重新连接。")
        self.message.set("模拟启动周期已更新" + ("，地址已变化，请查找魔杖。" if updated != host else "。"))

    def toggle_link(self):
        self.app._simulation_idle()
        if self.app.linked:
            self.app._simulation_disconnect("已断开模拟连接 · 可重新检查或查找。")
        else:
            self.app._check()

    def trigger(self):
        if not self.app.linked or self.app._runtime_blocked():
            raise DeviceError("请先连接空闲的模拟魔杖")
        number = int(self.gesture.get().split(" · ", 1)[0])
        trigger_id = self.access.emit_gesture(self.app.host.get(), number)
        self.app.runtime.request()
        self.message.set(f"模拟手势已进入事件流 · #{trigger_id}")
