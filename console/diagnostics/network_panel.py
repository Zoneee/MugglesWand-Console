"""Tk presentation for radio status, per-boot events and link measurements."""
import asyncio
import threading
from tkinter import filedialog, ttk
import tkinter as tk
from console.device.device_client import DeviceError
from console.device.identity import DeviceChanged
from console.diagnostics import network_diagnostics as diag


class NetworkPanel(ttk.Frame):
    def __init__(self, parent, start, *, export_path=lambda path: path):
        self.export_path = export_path
        super().__init__(parent, style="Card.TFrame", padding=12)
        self.cancel = threading.Event()
        self.running = False
        self.history = diag.NetworkHistory()
        self.current = None
        self.run = None
        self.rowconfigure(4, weight=1)
        self.columnconfigure(0, weight=1)
        bar = ttk.Frame(self, style="Card.TFrame")
        bar.grid(row=0, column=0, sticky="ew")
        self.refresh_button = ttk.Button(bar,text="刷新网络状态",command=lambda:start("refresh"))
        self.history_button = ttk.Button(bar,text="读取断线记录",command=lambda:start("events"))
        self.measure_button = ttk.Button(bar,text="开始稳定性检测",style="Primary.TButton",
                                         command=lambda:self.stop() if self.running else start("measure"))
        self.export_button = ttk.Button(bar,text="导出诊断报告…",command=self.export)
        for button in (self.refresh_button,self.history_button,self.measure_button,self.export_button):
            button.pack(side="left",padx=(0,8))
        self.message = tk.StringVar(self)
        self.mode = ttk.Label(self,style="Section.TLabel")
        self.mode.grid(row=1,column=0,sticky="w",pady=(9,4))
        self.detail = ttk.Label(self,style="Card.TLabel",justify="left",wraplength=1000)
        self.detail.grid(row=2,column=0,sticky="w")
        ttk.Label(self,textvariable=self.message,style="CardMuted.TLabel",wraplength=1000).grid(
            row=3,column=0,sticky="w",pady=(6,7))
        table = ttk.Frame(self)
        table.grid(row=4,column=0,sticky="nsew")
        self.tree = ttk.Treeview(table,columns=("time","event","reason","rssi","delay"),show="headings",height=6)
        for k,name,width in (("time","开机后",95),("event","网络事件",190),("reason","原因 / 结果",195),
                             ("rssi","最近信号",100),("delay","重试 / 恢复",135)):
            self.tree.heading(k,text=name)
            self.tree.column(k,width=width,anchor="w")
        scroll = ttk.Scrollbar(table,command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y")
        self.tree.pack(fill="both",expand=True)
        self.tree.tag_configure("error",foreground="#b91c1c")
        self.tree.tag_configure("ok",foreground="#15803d")
        self.tree.tag_configure("wait",foreground="#92400e")
        self.reset()

    def controls(self, blocked):
        for button in (self.refresh_button,self.history_button):
            button.configure(state="disabled" if blocked else "normal")
        self.measure_button.configure(state="normal" if self.running or not blocked else "disabled",
                                      text="停止检测" if self.running else "开始稳定性检测")
        self.export_button.configure(state="normal" if self.history.device_id else "disabled")

    def stop(self):
        if self.running:
            self.cancel.set()
            self.message.set("正在结束本轮检测…")

    def reset(self):
        self.stop()
        self.cancel.set()
        self.running = False
        self.run = None
        self.current = None
        self.mode.configure(text="等待设备报告当前模式",foreground="#475569")
        self.detail.configure(text="AP 仅提供魔杖热点，STA 主动连接家庭 Wi-Fi。双击底部按钮切换。")
        self.message.set("设备保留本次开机最近 64 条事件。电脑在本次会话内存中保留最近 2000 条诊断记录，"
                         "需要留存时请点击「导出诊断报告」。稳定性检测持续 60 秒，可随时停止。")
        self.tree.delete(*self.tree.get_children())

    def accept(self, snapshot, caps=None):
        n = snapshot["status"]
        identifier, boot = n["device_id"], n["boot_id"]
        self.current = identifier
        self.history.select(identifier, snapshot.get("capabilities") or caps)
        self.history.append("snapshot", dict(time=snapshot["time"], **n))
        key = (identifier, boot)
        cursor = self.history.cursor().get(key, 0)
        for item in snapshot["events"]:
            if item["seq"] > cursor:
                self.history.append("event", dict(boot_id=boot, **item))
                cursor = item["seq"]
        self.tree.delete(*self.tree.get_children())
        events = [row for kind, row in self.history.rows if kind == "event" and row["boot_id"] == boot]
        for e in reversed(events[-64:]):
            kind = e["kind"]
            wait = e.get("retry_ms",0)
            duration = e.get("duration_ms",0)
            signal = e.get("last_rssi")
            label = diag.KINDS.get(kind,kind)
            tag = "ok" if kind in ("ap_ready","got_ip","recovered","driver_recovered") else (
                "error" if e.get("reason_code") or kind in ("link_lost","lost_ip") else "wait" if wait else "")
            outcome = diag.reason(e) if e.get("reason_code") else (
                f"返回值 {e['result']}" if e.get("result") else "—")
            self.tree.insert("","end",tags=(tag,),values=(diag.clock_ms(e["at_ms"]),
                f"{e['mode'].upper()} · {label}",outcome, f"{signal} dBm" if signal else "—",
                f"恢复 {duration/1000:g} 秒" if duration else f"等待 {wait/1000:g} 秒" if wait else "—"))
        ap = n["mode"]=="ap"
        if ap:
            heading = "AP · 魔杖热点    " + ("热点已开启" if n["ap_started"] else "等待启动热点")
            live = f"家庭 Wi-Fi 已停用，当前使用魔杖热点    客户端 {n['clients']} 个"
        else:
            signal = n.get("last_rssi")
            heading = "STA · 家庭 Wi-Fi    " + ("已连接" if n["connected"] else
                f"等待重连 {n['retry_ms']/1000:g} 秒" if n["phase"]=="backoff" else "正在连接")
            live = ("最近信号 "+(f"{signal} dBm" if signal else "未知")+
                    f"    自动重连 {'开启' if n['auto_retry'] else '关闭'}    已重试 {n['retries']} 次")
        self.mode.configure(text=heading,foreground="#2563eb" if ap else "#15803d" if n["connected"] else "#b45309")
        recovery = f"{n['recovery_ms']/1000:g} 秒" if n["recovery_ms"] else "—"
        self.detail.configure(text=f"{live}    IP {n.get('ip') or '—'}    信道 {n['channel'] or '—'}\n"
            f"运行 {diag.clock_ms(n['uptime_ms'])}    意外断线 {n['losses']} 次    最近原因 {diag.reason(n)}"
            f"    上次恢复 {recovery}    设备 {identifier}")
        missing = max(0, n["latest_seq"]-cursor)
        dropped = f"已从本次会话移除最早 {self.history.dropped} 条。" if self.history.dropped else ""
        self.message.set(f"本次启动已读 {len(events)} 条，待更新 {missing} 条。"
                         + ("事件队列有缺口。" if n.get("queue_overflow") else "")
                         + dropped + "电脑会话内至多 2000 条，需留存请主动导出。")

    def begin(self, operation):
        self.cancel.set()
        self.cancel = threading.Event()
        self.run = None
        self.running = operation == "measure"
        self.message.set("正在核对网络模式和设备身份…")
        return self.cancel, self.history.cursor()

    def progress(self, row):
        if self.running and self.run and not self.cancel.is_set():
            self.history.append_sample(self.run, row)
            message = diag.summary(self.history.samples(self.run))
            self.message.set(f"检测中 {int(row['elapsed_s'])} / 60 秒    成功 / 探测次数    {message}")

    def measured(self, snapshot, caps):
        if self.running and not self.cancel.is_set():
            self.accept(snapshot, caps)
            self.run = self.history.start_measurement(snapshot)

    def done(self, error=None):
        if self.running and self.run and "finished" not in self.run:
            self.run.update(finished=diag.stamp(), cancelled=self.cancel.is_set(), interrupted=bool(error))
            self.message.set(("已停止" if self.cancel.is_set() else "检测完成") +
                             "    成功 / 探测次数    " + diag.summary(self.history.samples(self.run)))
        elif self.running and self.cancel.is_set():
            self.message.set("已停止检测。")
        self.running = False
        if error:
            self.mode.configure(text="当前状态未知 · 下方如有数据为上次读数", foreground="#b45309")
            self.message.set(str(error))

    def export(self):
        if not self.history.device_id:
            return
        path=filedialog.asksaveasfilename(parent=self.winfo_toplevel(),title="导出网络诊断报告",
            defaultextension=".json", initialfile="wand-network.json", filetypes=[("诊断报告","*.json")])
        if not path:
            return
        try:
            diag.export_report(self.export_path(path), self.history.report())
            self.message.set("诊断报告已导出。")
        except (OSError, ValueError) as exc:
            self.message.set(f"报告保存失败（{exc}）")


def run_network_check(client, operation, cancel, cursors, caps, emit, *, session=None):
    """Worker only. Each message carries the same GUI address generation."""
    def publish(kind, value):
        if not cancel.is_set():
            emit(kind, value)

    try:
        if cancel.is_set():
            return None
        snap = diag.read_snapshot(client, cursors, events=operation == "events")
        if cancel.is_set():
            return None
        status = snap["status"]
        if not caps:
            try:
                caps=client.request("GET","/api/capabilities")
            except DeviceError:
                caps={}
        if caps and caps.get("device_id") and caps["device_id"]!=status["device_id"]:
            raise DeviceError("设备身份已变化，请重新检查魔杖。")
        if session and (session.device_id != status["device_id"]
                        or (session.boot_id is not None and session.boot_id != status["boot_id"])):
            raise DeviceChanged("设备或启动周期已变化，请重新检查魔杖。")
        snap["capabilities"]=diag.select_fields(caps,diag.CAP_FIELDS)
        if operation=="measure":
            publish("measured", snap)
            host=f"[{client.host}]" if ":" in client.host else client.host
            asyncio.run(diag.stability(f"{host}:{client.port}",status,cancel,lambda row: publish("progress", row)))
        else:
            publish("snapshot", snap)
        return None
    except Exception as exc:
        return None if cancel.is_set() else str(exc)
