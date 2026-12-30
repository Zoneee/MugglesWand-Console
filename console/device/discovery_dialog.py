"""Cancellable modal search. Workers hand plain data back to the Tk thread."""
import queue
import threading
import tkinter as tk
from tkinter import ttk

from console.device import wand_discovery as discovery


class FindWand(tk.Toplevel):
    def __init__(self, parent, accept, close, *, check_revision, cache_path, access):
        super().__init__(parent)
        self.withdraw()
        self.title("查找魔杖")
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda _: self.cancel())
        self.accept, self.close = accept, close
        self.check_revision, self.cache_path, self.access = check_revision, cache_path, access
        self.stop = threading.Event()
        self.messages = queue.SimpleQueue()
        self.devices = ()
        self.note = ""
        self.timer = None
        self.finished = False
        body = ttk.Frame(self, padding=20, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        self.title_line = ttk.Label(body, style="Section.TLabel")
        self.title_line.pack(anchor="w")
        self.detail = ttk.Label(body, style="CardMuted.TLabel", wraplength=705, justify="left")
        self.detail.pack(fill="x", pady=(6,12))
        self.bar = ttk.Progressbar(body, mode="indeterminate")
        table = ttk.Frame(body)
        self.table = table
        self.listing = ttk.Treeview(table, show="headings", height=6, selectmode="browse",
                                    columns=("name","address","mode","signal","model"))
        for key,label,width in (("name","设备名称",205),("address","IP 地址",140),
                                ("mode","模式",115),("signal","信号",85),("model","模型",110)):
            self.listing.heading(key,text=label,anchor="w")
            self.listing.column(key,width=width,anchor="w")
        scroll = ttk.Scrollbar(table,command=self.listing.yview)
        scroll.pack(side="right",fill="y")
        self.listing.configure(yscrollcommand=scroll.set)
        self.listing.pack(fill="both",expand=True)
        self.listing.bind("<<TreeviewSelect>>", self._selected)
        self.listing.bind("<Double-1>", lambda _: self.connect_button.invoke())
        self.identity = ttk.Label(table, style="CardMuted.TLabel", wraplength=680)
        self.identity.pack(fill="x",pady=(9,0))
        controls = ttk.Frame(body, style="Card.TFrame")
        controls.pack(side="bottom", fill="x", pady=(16,0))
        self.connect_button = ttk.Button(controls, text="连接所选魔杖", style="Primary.TButton",
                                          command=self._choose)
        self.cancel_button = ttk.Button(controls, text="取消", command=self.cancel)
        self.cancel_button.pack(side="right", padx=6)
        self.retry_button = ttk.Button(controls, text="重新搜索", command=self.search)
        self.manual_button = ttk.Button(controls, text="在主界面手动输入", command=lambda: self.cancel(True))
        self.manual_button.pack(side="right", before=self.cancel_button)
        direct = ttk.Frame(body, style="Card.TFrame")
        direct.pack(side="bottom", fill="x", pady=(8, 0))
        if self.access.mode == "real":
            ttk.Button(direct, text="检查魔杖热点 192.168.4.1",
                   command=lambda: self._check_ip(discovery.AP_IP)).pack(side="left")
        self.ip_entry = ttk.Entry(direct, width=20)
        self.ip_entry.pack(side="left", padx=(16, 5))
        self.ip_entry.bind("<Return>", lambda _: self._check_ip(self.ip_entry.get()))
        ttk.Button(direct, text="检查手填 IP",
                   command=lambda: self._check_ip(self.ip_entry.get())).pack(side="left")
        self.resizable(False,False)
        self.search()
        self.deiconify()
        self.grab_set()
        self.timer=self.after(40,self._poll)

    def _position(self, height):
        parent=self.master
        w=760
        x=max(0,parent.winfo_rootx()+(parent.winfo_width()-w)//2)
        y=max(0,parent.winfo_rooty()+(parent.winfo_height()-height)//2)
        self.geometry(f"{w}x{height}+{x}+{y}")

    def _run(self, task):
        self.table.pack_forget()
        for button in (self.connect_button, self.retry_button):
            button.pack_forget()
        self.bar.pack(fill="x")
        self.bar.start(16)
        self._position(248)
        # New queue/token for each round. Late results can never select a device.
        self.stop.set()
        self.stop=threading.Event()
        self.messages=queue.SimpleQueue()
        output, stop = self.messages, self.stop

        def worker():
            try:
                value = task(stop,lambda message:output.put(("progress",message)))
                if not stop.is_set():
                    output.put(("result", value))
            except discovery.DiscoveryError as exc:
                output.put(("error",str(exc)))
            except Exception as exc:
                output.put(("error",f"当前网络或设备响应异常（{type(exc).__name__}），请重新搜索。"))
        threading.Thread(target=worker,name="wand-discovery",daemon=True).start()

    def search(self):
        self.title_line.configure(text="正在查找魔杖")
        self.detail.configure(text="正在识别电脑当前网络…")
        self.devices=()
        self.note=""
        path=self.cache_path
        self._run(lambda cancel,progress:self.access.discover(cancel,progress,path=path))

    def _check_ip(self, ip):
        self.title_line.configure(text="正在检查指定 IP")
        self.detail.configure(text="请确认电脑已连接相应的 Wi-Fi。")
        self.devices = ()
        self.note = ""
        self._run(lambda cancel, progress: self.access.find_at(ip, cancel, progress, path=self.cache_path))

    def _selected(self, _event=None):
        selected=self.listing.selection()
        if not selected or not self.devices:
            self.identity.configure(text="请选择设备，核对编号后再连接。")
            self.connect_button.configure(state="disabled")
            return
        wand=self.devices[int(selected[0])]
        identity = "编号 "+wand.device_id if wand.device_id else "旧版 · 身份未核实"
        protocol = f"采集协议 {wand.protocol}" if wand.protocol else "普通采集不可用"
        self.identity.configure(text=f"{identity}   ·   {wand.firmware_label}   ·   {protocol}")
        self.connect_button.configure(state="normal")

    def _choose(self):
        chosen=self.listing.selection()
        if chosen:
            self._verify(self.devices[int(chosen[0])])

    def _verify(self, wand):
        self.title_line.configure(text=f"已找到 {wand.title}    {wand.ip}")
        self.detail.configure(text="正在核对设备…")
        revision=self.check_revision
        self._run(lambda cancel,progress:self.access.verify(wand,cancel,progress,check_revision=revision))

    def _display(self, result):
        self.devices,self.note=result.devices,result.note
        if len(self.devices)==1 and not self.devices[0].require_choice and self.devices[0].device_id:
            self._verify(self.devices[0])
            return
        if not self.devices:
            if self.access.mode == "simulation":
                self._empty("当前场景没有找到模拟魔杖", "可在模拟面板恢复网络或切换场景，然后重新搜索。")
                return
            self._empty("当前网络中没有找到魔杖",
                "家庭 Wi-Fi：确认电脑和魔杖在同一网络，再点「重新搜索」。\n"
                "魔杖热点：双击魔杖底部按钮切换，电脑连接热点后点「检查魔杖热点 192.168.4.1」。\n"
                "已知 IP 时，可直接手填并检查。")
            return
        self.title_line.configure(text=f"已发现 {len(self.devices)} 支魔杖")
        self.detail.configure(text=self.note or "请从列表中选择。没有设备编号的旧版魔杖需要手动确认。")
        self.listing.delete(*self.listing.get_children())
        for i,wand in enumerate(self.devices):
            label = wand.title if wand.device_id else "旧版 · 身份未核实"
            signal = "—" if wand.rssi is None else f"{wand.rssi} dBm"
            self.listing.insert("", "end", iid=str(i),values=(label,wand.ip,wand.mode_label,signal,wand.model_label))
        self._selected()
        self.table.pack(fill="both",expand=True)
        self.connect_button.pack(side="right",before=self.cancel_button)
        self.retry_button.pack(side="left")
        self._position(400)

    def _empty(self, title, message):
        self.title_line.configure(text=title)
        self.detail.configure(text=message+("\n"+self.note if self.note else ""))
        self.retry_button.pack(side="left")
        self._position(308)

    def _poll(self):
        self.timer=None
        while not self.finished:
            try:
                kind,payload=self.messages.get_nowait()
            except queue.Empty:
                break
            if kind=="progress":
                self.detail.configure(text=payload)
                continue
            self.bar.stop()
            self.bar.pack_forget()
            if kind=="error":
                self._empty("未连接到所选魔杖",payload)
            elif isinstance(payload,discovery.SearchResult):
                self._display(payload)
            else:
                if self.accept(payload, self.note) is not False:
                    self.cancel()
                    return
                self._empty("未切换设备", "可重新搜索或检查其他地址。")
        if not self.finished:
            self.timer=self.after(40,self._poll)

    def cancel(self, manual=False):
        if self.finished:
            return
        self.finished=True
        self.stop.set()
        self.bar.stop()
        if self.timer is not None:
            self.after_cancel(self.timer)
        self.grab_release()
        self.destroy()
        self.close(manual)
