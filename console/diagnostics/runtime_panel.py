"""Read-only runtime viewer. Real operations are delegated to the binding page."""
import datetime
import json
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog

from console.build_info import get_build_info
from console.device.device_client import UnsupportedDevice
from console.device.identity import state_boot
from console.diagnostics import runtime_log as log

COLORS = dict(ok="#08734a", error="#b52827", warn="#98500a", info="#1558ac", pov="#763ba4", system="#526174")
FILTERS = (("category","分类",log.CATEGORIES), ("source","来源",log.SOURCES), ("level","级别",log.LEVELS),
           ("gesture","手势",{n:log.gesture_label(n) for n in range(13)}),
           ("function","功能",log.FUNCTIONS), ("light","灯效",log.LIGHTS))


class RuntimePanel:
    def __init__(self, app, page):
        self.app, self.page = app, page
        self.feed = log.Feed()
        self.info = {}
        self.live = self.paused = self.reading = self.pending = False
        self.next_read = self.until = 0
        self.follow = None
        self.quick = ""
        self.generation = 0
        self.summary = tk.StringVar(page, "请读取设备绑定后触发。实机操作会执行外部功能。")
        self.note = tk.StringVar(page, "电脑仅在本次会话保留最近 2000 条运行记录，需要留存时请点「导出日志」。")
        self.meter = tk.StringVar(page)
        self.device = tk.StringVar(page, "等待读取")
        self.filters = {}
        page.columnconfigure(0, weight=1)
        page.rowconfigure(3, weight=1)
        head = ttk.Frame(page, padding=12, style="Card.TFrame")
        head.grid(row=0,column=0,sticky="ew",padx=14,pady=(12,6))
        head.columnconfigure(0,weight=1)
        ttk.Label(head,textvariable=self.device,style="Section.TLabel").grid(row=0,column=0,sticky="w")
        ttk.Label(head,textvariable=self.summary,style="Card.TLabel",wraplength=870).grid(row=1,column=0,sticky="w",pady=(6,0))
        self.stop = ttk.Button(head,text="停止效果 / 退出模式",command=lambda:app._perform("stop"))
        self.stop.grid(row=0,column=1,rowspan=2)
        bar = ttk.Frame(page)
        bar.grid(row=1,column=0,sticky="ew",padx=14,pady=5)
        self.read_button = ttk.Button(bar,text="读取历史",command=lambda:self.request(True))
        self.live_button = ttk.Button(bar,text="开始实时观察",command=self.observe)
        self.pause_button = ttk.Button(bar,text="暂停显示",command=self.pause)
        for widget in (self.read_button,self.live_button,self.pause_button):
            widget.pack(side="left",padx=3)
        for text,fn in (("清空显示",self.clear),("导出日志…",self.export)):
            ttk.Button(bar,text=text,command=fn).pack(side="left",padx=3)
        ttk.Label(bar,textvariable=self.meter).pack(side="right")
        filters = ttk.Frame(page)
        filters.grid(row=2,column=0,sticky="ew",padx=16,pady=6)
        for i,(key,title,names) in enumerate(FILTERS):
            r,c = divmod(i,3)
            ttk.Label(filters,text=title).grid(row=r,column=c*2,sticky="w")
            var = self.filters[key] = tk.StringVar(page,"全部")
            combo = ttk.Combobox(filters,textvariable=var,values=["全部",*names.values()],width=15,state="readonly")
            combo.grid(row=r,column=c*2+1,sticky="ew",padx=(5,14),pady=3)
            if key=="light":
                self.light_box=combo
            var.trace_add("write",self.render)
        filters.columnconfigure(6,weight=1)
        self.query = tk.StringVar(page)
        self.query.trace_add("write",self.render)
        tools=ttk.Frame(filters)
        tools.grid(row=0,column=6,sticky="e")
        for title,mode in (("只看手势","gesture"),("只看灯效","light"),("只看异常","error"),("重置","")):
            ttk.Button(tools,text=title,width=8,command=lambda m=mode:self.shortcut(m)).pack(side="left",padx=1)
        search = ttk.Frame(filters)
        search.grid(row=1,column=6,sticky="ew")
        ttk.Label(search,text="搜索").pack(side="left",padx=4)
        ttk.Entry(search,textvariable=self.query).pack(side="left",fill="x",expand=True)
        box = ttk.Frame(page)
        box.grid(row=3,column=0,sticky="nsew",padx=16,pady=4)
        columns = ("开机时长","来源","分类","触发编号 / 手势","功能 / 灯效","事件与结果")
        ttk.Style().configure("Runtime.Treeview", rowheight=25)
        self.tree = ttk.Treeview(box,style="Runtime.Treeview",show="headings",columns=columns,selectmode="browse")
        for name,width in zip(columns,(115,90,90,170,185,365)):
            self.tree.heading(name,text=name)
            self.tree.column(name,width=width,stretch=name==columns[-1])
        for tag,color in COLORS.items():
            self.tree.tag_configure(tag,foreground=color)
        self.tree.bind("<<TreeviewSelect>>",self.detail)
        scroll=ttk.Scrollbar(box,command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y")
        self.tree.pack(fill="both",expand=True)
        ttk.Label(page,textvariable=self.note,wraplength=1080).grid(row=4,column=0,sticky="w",padx=16,pady=5)
        self.details = tk.Text(page,height=7,wrap="word",background="#f1f5fa",relief="flat",padx=8,pady=6,state="disabled")
        self.details.grid(row=5,column=0,sticky="ew",padx=16,pady=(0,12))
        self.displayed = {}
        self._details("选择一条记录，展开同一次触发的完整过程。时间从魔杖开机开始计算。")

    def _details(self,text):
        self.details.configure(state="normal")
        self.details.delete("1.0","end")
        self.details.insert("end",text)
        self.details.configure(state="disabled")

    def reset(self):
        self.generation += 1
        self.reading = self.live = self.pending = False
        self.live_button.configure(text="开始实时观察")
        self.until = 0
        self.follow = None
        self.info = {}
        self.device.set("地址变更 · 旧记录保留至核实新设备")
        self.summary.set("请重新读取设备绑定。")

    def observe(self):
        self.live = not self.live
        self.live_button.configure(text="结束实时观察" if self.live else "开始实时观察")
        if self.live:
            self.request()

    def pause(self):
        self.paused = not self.paused
        self.pause_button.configure(text="恢复显示" if self.paused else "暂停显示")
        if not self.paused:
            self.render()

    def clear(self):
        self.feed.rows.clear()
        self._details("已清空本地显示。点击「读取历史」可以重新加载设备记录。")
        self.render(force=True)

    def request(self, reload=False):
        if reload:
            self.feed.cursor = (*self.feed.cursor[:2],0) if not self.feed.rows else self.feed.cursor
            if not self.feed.rows:
                self.feed.gaps = 0
        self.pending=True
        self.next_read=0

    def tick(self, blocked):
        now=time.monotonic()
        self.read_button.configure(state="disabled" if blocked or self.reading else "normal")
        self.stop.configure(state="normal" if not blocked and not self.app._runtime_blocked() and self.info and self.info["device_id"]==self.app._wand_id else "disabled")
        if blocked or self.reading or self.next_read>now or not (self.live or self.pending or now<self.until):
            return
        self.pending=False
        self.reading=True
        token=self.generation
        host=self.app.host.get()
        device=self.app._wand_id
        cursor=self.feed.cursor
        generation = self.app._device_generation
        access, lifetime = self.app.device_access, self.app.connection_epoch.lifetime
        if not self.info:
            self.note.set("正在读取魔杖运行记录…")
        def worker():
            try:
                lifetime.check()
                value=log.read_batch(access.client(host, lifetime=lifetime),device,cursor)
            except Exception as exc:
                value=exc
            self.app._queue_device_event("runtime",generation=generation,token=token,value=value)
        threading.Thread(target=worker,name="runtime-reader",daemon=True).start()

    def accept(self,token,value):
        if token!=self.generation:
            return
        self.reading=False
        self.next_read=time.monotonic()+(.38 if self.until>time.monotonic() else 1.)
        if isinstance(value,Exception):
            self.next_read=time.monotonic()+2
            if isinstance(value,UnsupportedDevice) and self.live:
                self.observe()
            self.device.set("未取得实时状态 · 已保留上次记录")
            self.note.set(str(value))
            self.summary.set(str(value))
            return
        info,rows=value
        if info["device_id"] != self.app._wand_id:
            self.note.set("运行记录的设备身份未通过核对，请重新检查魔杖。")
            return
        boot = state_boot(self.app._device_state or {})
        if boot is not None and info["boot_id"] != boot:
            self.note.set("魔杖启动周期已变化。请先刷新设备状态，再读取运行记录。")
            return
        previous=self.feed.cursor[:2]
        self.info=info
        self.feed.accept(info,rows)
        if previous[0] and previous[0]!=info["device_id"]:
            self.tree.delete(*self.tree.get_children())
            self.displayed={}
            self._details("已切换设备。")
            self.render(force=True)
        self.device.set(f"{info['device_id']}  ·  {self.app.host.get()}  ·  调试{'开' if info.get('debug_enabled') else '关'}  ·  {log.MODES.get(info['mode'],info['mode'])}")
        active=info.get("current")
        phase=log.PHASES.get(info["phase"],info["phase"])
        if active:
            phase += " · "+log.label(active)
        if "remaining_ms" in info:
            phase += f" · 剩余 {info['remaining_ms']/1000:.1f} 秒"
        prediction=info.get("prediction")
        last=info.get("last")
        model=(self.app._device_state or {}).get("model",{}).get("kind")
        mode=log.MODES.get(info["mode"],info["mode"])
        device_text="已连接 · "+({"personal":"个人模型","builtin":"内置模型"}.get(model,"魔杖"))+" · "+mode
        items=[device_text,phase]
        if last:
            items.append(f"最近触发 #{last['trigger_id']} · 手势 {log.gesture_label(last['gesture'])} · {log.label(last)}")
            if last.get("code") in ("disabled","blocked","no_action","function_failed","light_failed"):
                items[-1]+=" · "+log.CODES[last["code"]]
        if prediction:
            items.append(f"最近识别 {log.gesture_label(prediction['gesture'])} {prediction['confidence']:.2%}")
        self.summary.set("   ｜   ".join(items))
        if self.follow:
            key,trigger=self.follow
            matches=[r for r in rows if r["trigger_id"]==trigger and r["boot_id"]==key and r["category"] in ("pov","light","ble","espnow","mqtt")]
            if matches:
                r=next((e for e in reversed(matches) if e["code"] in ("played_once","timeout","cancelled","play_failed")),matches[-1])
                badge={"completed":"已完成","played_once":"已完成","timeout":"已超时",
                       "cancelled":"已取消","replaced":"被覆盖","play_failed":"播放失败"}.get(r["code"])
                if badge:
                    self.app._recent_action=(r["gesture"],badge,time.monotonic()+1.8)
                self.app.effects_status.set(f"{'模拟' if self.app.simulated else '实机'} #{trigger} · {log.label(r)} · {log.fields(r)[-1]}  ｜  查看触发记录可核对功能结果")
            if active and active.get("trigger_id")==trigger and info["phase"] not in ("illumination","indicator"):
                self.until=time.monotonic()+2
            elif time.monotonic()>self.until:
                self.follow=None
        n=info["newest"]-info["oldest"]+1
        self.meter.set(f"设备 {n}/{info['capacity']}  ·  电脑 {len(self.feed.rows)}/{log.HISTORY_LIMIT}")
        warnings=[]
        if info.get("degraded"):
            warnings.append("内存降级")
        if self.feed.gaps:
            warnings.append(f"循环覆盖造成 {self.feed.gaps} 条缺口")
        if info["dropped"]:
            warnings.append(f"队列遗漏 {info['dropped']} 条")
        self.note.set(" · ".join(warnings+[f"启动标识 {info['boot_id']}","点击记录查看同次触发的执行过程"]))
        if rows or not self.displayed:
            self.render()
            if not self.paused:
                self.detail()

    def shortcut(self,mode):
        self.quick=mode
        for var in self.filters.values():
            if var.get()!="全部":
                var.set("全部")
        self.query.set("")

    def visible(self,row,fields):
        if self.quick=="gesture" and row["gesture"]<0:
            return False
        if self.quick=="light" and row["category"] not in ("pov","light"):
            return False
        if self.quick=="error" and (row["level"] not in ("warn","error") or row["code"] in ("sent_unconfirmed","published_unconfirmed")):
            return False
        for key,_,names in FILTERS:
            choice=self.filters[key].get()
            if choice!="全部" and names.get(row[key],row[key])!=choice:
                return False
        return self.query.get().strip().casefold() in (" ".join(fields)+" "+row["code"]).casefold()

    def render(self,*_,force=False):
        if self.paused and not force:
            return
        names=sorted({r["light"] for r in self.feed.rows if r["light"] not in log.LIGHTS})
        self.light_box.configure(values=["全部",*log.LIGHTS.values(),*names])
        shown={}
        for row in reversed(self.feed.rows):
            values=log.fields(row)
            if not self.visible(row,values):
                continue
            iid=f"{row['boot_id']}-{row['seq']}"
            shown[iid]=row
            if iid in self.displayed:
                continue
            tag=row["level"]
            if tag=="info":
                tag={"pov":"pov","system":"system"}.get(row["category"],"info")
            self.tree.insert("",len(shown)-1,iid=iid,values=values,tags=(tag,))
        for iid in self.displayed.keys()-shown.keys():
            self.tree.delete(iid)
        self.displayed=shown
        if self.live and not self.paused:
            self.tree.yview_moveto(0)

    def detail(self,_=None):
        selected=self.tree.selection()
        if not selected or selected[0] not in self.displayed:
            return
        row=self.displayed[selected[0]]
        rows=[r for r in self.feed.rows if r["boot_id"]==row["boot_id"] and
              r["trigger_id"]==row["trigger_id"]] if row["trigger_id"] else [row]
        self._details("\n".join("  ".join(log.fields(r)) for r in rows))

    def export(self, path=None):
        if path is None:
            path = filedialog.asksaveasfilename(parent=self.page, defaultextension=".json",
                filetypes=[("结构化日志","*.json"),("可读文本","*.txt")], initialfile="wand-runtime")
        if not path:
            return
        path = Path(path)
        rows = list(self.feed.rows)
        build = get_build_info()
        report = dict(exported=datetime.datetime.now().astimezone().isoformat(), status=self.info,
                      gaps=self.feed.gaps, events=rows, console_build=build.as_dict(),
                      device_mode=self.app.device_mode)
        if path.suffix.lower() == ".txt":
            lines = [f"Console：{build.display}"]
            if build.commit:
                lines.append(f"Console 提交：{build.commit}")
            if self.app.simulated:
                lines.append("模拟魔杖")
            lines.extend(f"{r['device_id']} {r['boot_id']}:{r['seq']}  " + "  ".join(log.fields(r)) for r in rows)
            content = "\n".join(lines)
        else:
            content = json.dumps(report, ensure_ascii=False, indent=2)
        try:
            self.app.session_path(path).write_text(content, encoding="utf-8")
            self.note.set(f"已导出 {len(rows)} 条记录至 {path}")
        except (OSError, ValueError) as exc:
            self.note.set(f"导出失败 · {exc}")
