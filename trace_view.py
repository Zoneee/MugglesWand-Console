"""Time-domain signals and an explicitly approximate angular-motion view."""
from __future__ import annotations

import csv
import math
from pathlib import Path
import re
import tkinter as tk
from tkinter import ttk


def trace_segments(frames):
    """Integrate each intact segment only; never join across lost observations."""
    segments, current = [], []
    previous = None
    origin = next((f.get("t_us") for f in frames if isinstance(f, dict) and isinstance(f.get("t_us"), int)), 0)
    x = y = 0.0
    for frame in frames:
        try:
            if frame.get("flags", 0) or any(not math.isfinite(float(frame[key])) for key in ("gx", "gz")):
                raise ValueError()
            if type(frame.get("t_us")) is not int:
                raise ValueError()
            gap = previous is not None and (
                frame.get("stream_id") != previous.get("stream_id")
                or (frame["seq"] - previous["seq"]) & 0xffffffff != 1
                or not 5000 <= frame["t_us"] - previous["t_us"] <= 15000
                or frame.get("dropped", 0) != previous.get("dropped", 0))
            if gap:
                if current:
                    segments.append(current)
                current, previous, x, y = [], None, 0.0, 0.0
            if previous is not None:
                seconds = (frame["t_us"] - previous["t_us"]) / 1e6
                x += .5 * (frame["gx"] + previous["gx"]) * seconds
                y -= .5 * (frame["gz"] + previous["gz"]) * seconds
            current.append(((frame["t_us"] - origin) / 1e6, frame["gx"], frame["gz"], x, y))
            previous = frame
        except (KeyError, TypeError, ValueError, OverflowError):
            if current:
                segments.append(current)
            current, previous, x, y = [], None, 0.0, 0.0
    if current:
        segments.append(current)
    return segments


def _legacy_frame(index, gx, gz, stream, flags=0):
    return {"seq": index, "t_us": index * 10000, "gx": gx, "gz": gz,
            "stream_id": stream, "dropped": 0, "flags": flags}


def legacy_attempts(directory: Path, gesture: int, include_csv=True):
    """Diagnostic only: never make these records eligible for V2 training."""
    directory = Path(directory)
    records = []
    path = directory / f"{gesture}.csv"
    if include_csv and path.is_file():
        try:
            with path.open(newline="", encoding="utf-8-sig") as handle:
                for index, row in enumerate(csv.reader(handle), 1):
                    if len(row) != 201 or int(row[0]) != gesture:
                        continue
                    values = list(map(float, row[1:]))
                    if not all(map(math.isfinite, values)):
                        continue
                    frames = [_legacy_frame(i, values[i*2], values[i*2+1], f"legacy-{index}") for i in range(100)]
                    records.append({"id": f"legacy-csv-{index}", "gesture": gesture, "mode": "legacy",
                                    "status": "legacy", "row": index, "frames": frames,
                                    "created_at": "旧版 CSV", "time_estimated": True,
                                    "reason": "旧版100帧样本；按标称100Hz显示，不可混入V2训练"})
        except (ValueError, OSError):
            pass
    paths = set(directory.glob(f"capture-{gesture}-*.log"))
    paths.update((directory / ".gesture-trainer/logs").glob(f"capture-{gesture}-*.log"))
    for path in sorted(paths):
        frames = []
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    text = line.strip()
                    if not re.match(r"^[+\-]?(?:\d|\.\d|nan|inf)", text, re.I):
                        continue
                    flags = 0
                    try:
                        values = [float(value) for value in text.split(",")]
                        if len(values) != 3 or not all(map(math.isfinite, values)) or values[2] not in range(5):
                            raise ValueError()
                        gx, gz = values[:2]
                    except ValueError:
                        gx = gz = 0.0
                        flags = 1
                    frames.append(_legacy_frame(len(frames), gx, gz, path.name, flags))
        except OSError:
            continue
        if frames:
            records.append({"id": path.name, "gesture": gesture, "mode": "legacy",
                            "status": "legacy", "frames": frames, "time_estimated": True,
                            "created_at": path.stem.replace(f"capture-{gesture}-", ""),
                            "reason": "历史录制会话，仅供诊断；缺少设备时间/序号，不能恢复精确时间或用于V2训练"})
    return records


class TraceView(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent, style="Card.TFrame")
        self.columnconfigure(0, weight=1, uniform="plots")
        self.columnconfigure(1, weight=1, uniform="plots")
        self.rowconfigure(1, weight=1)
        ttk.Label(self, text="两路运动信号 · rad/s", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(self, text="相对挥动轨迹", style="Section.TLabel").grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.wave = tk.Canvas(self, height=300, background="#f8fafc", highlightthickness=0)
        self.path = tk.Canvas(self, height=300, background="#f8fafc", highlightthickness=0)
        self.wave.grid(row=1, column=0, sticky="nsew", padx=(0, 5), pady=(6, 0))
        self.path.grid(row=1, column=1, sticky="nsew", padx=(5, 0), pady=(6, 0))
        self.note = tk.StringVar(value="根据角运动绘制，用于比较重复动作；不是精确笔尖位置。")
        ttk.Label(self, textvariable=self.note, style="CardMuted.TLabel", wraplength=720).grid(row=2, column=0, columnspan=2, sticky="w", pady=(5, 0))
        self.frames = []
        self.used_range = None
        self.estimated = False
        self.wave.bind("<Configure>", lambda _event: self.draw())
        self.path.bind("<Configure>", lambda _event: self.draw())

    def set_data(self, frames, used_range=None, estimated=False):
        self.frames = list(frames)
        self.used_range, self.estimated = used_range, estimated
        self.draw()

    def draw(self):
        for canvas in (self.wave, self.path):
            canvas.delete("all")
        segments = trace_segments(self.frames)
        if not segments:
            for canvas in (self.wave, self.path):
                canvas.create_text(max(100, canvas.winfo_width()/2), max(70, canvas.winfo_height()/2),
                                   text="已收到数据，但质量异常\n请查看下方提示" if self.frames else "暂无信号\n连接后即可实时显示", fill="#64748b", justify="center")
            return
        all_points = [point for segment in segments for point in segment]
        gaps = max(0, len(segments)-1) + sum(bool(frame.get("flags")) for frame in self.frames)
        self.note.set(("历史数据：时间仅为100Hz假设；" if self.estimated else "")
                      + ("有数据缺口，图中已断开；" if gaps else "")
                      + "轨迹根据角运动积分绘制，不是精确笔尖位置。")
        self._draw_wave(segments, all_points)
        self._draw_path(segments, all_points)

    def _draw_wave(self, segments, points):
        canvas = self.wave
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if min(width, height) < 60:
            return
        left, right, top, bottom = 46, width-14, 30, height-32
        t0, t1 = min(p[0] for p in points), max(p[0] for p in points)
        t1 = max(t1, t0+.05)
        limit = max(.2, max(abs(p[c]) for p in points for c in (1, 2)) * 1.1)
        xx = lambda t: left + (t-t0)/(t1-t0)*(right-left)
        yy = lambda value: (top+bottom)/2 - value/limit*(bottom-top)/2
        if self.used_range and self.frames:
            a, b = self.used_range
            if isinstance(a, int) and isinstance(b, int) and 0 <= a <= b < len(self.frames):
                origin = self.frames[0]["t_us"]
                lo = xx((self.frames[a]["t_us"]-origin)/1e6)
                hi = xx((self.frames[b]["t_us"]-origin)/1e6)
                canvas.create_rectangle(left, top, max(left, lo), bottom, fill="#e2e8f0", outline="")
                canvas.create_rectangle(min(right, hi), top, right, bottom, fill="#e2e8f0", outline="")
        for fraction in (-1, 0, 1):
            y = yy(limit*fraction)
            canvas.create_line(left, y, right, y, fill="#dbe3ec")
            canvas.create_text(left-5, y, text=f"{limit*fraction:.1f}", anchor="e", fill="#64748b", font=("Noto Sans CJK SC", 8))
        for i in range(4):
            t = t0 + (t1-t0)*i/3
            x = xx(t)
            canvas.create_text(x, bottom+13, text=f"{t:.2f}", fill="#64748b", font=("Noto Sans CJK SC", 8))
        canvas.create_text(width/2, height-4, text="标称时间 / 秒" if self.estimated else "设备采样时间 / 秒", anchor="s", fill="#64748b", font=("Noto Sans CJK SC", 8))
        for column, color, name, offset in ((1, "#2563eb", "gx", 0), (2, "#9333ea", "gz", 65)):
            canvas.create_text(left+offset, 14, text="━ " + name, fill=color, anchor="w", font=("Noto Sans CJK SC", 9))
            for segment in segments:
                stride = max(1, len(segment)//1200)
                subset = segment[::stride]
                if subset[-1] != segment[-1]:
                    subset.append(segment[-1])
                coordinates = [value for p in subset for value in (xx(p[0]), yy(p[column]))]
                if len(coordinates) >= 4:
                    canvas.create_line(*coordinates, fill=color, width=2)
                else:
                    x, y = coordinates
                    canvas.create_oval(x-2, y-2, x+2, y+2, fill=color, outline="")

    def _draw_path(self, segments, points):
        canvas = self.path
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if min(width, height) < 60:
            return
        xmin, xmax = min(p[3] for p in points), max(p[3] for p in points)
        ymin, ymax = min(p[4] for p in points), max(p[4] for p in points)
        scale = min((width-50)/max(.05, xmax-xmin), (height-65)/max(.05, ymax-ymin)) * .85
        xx = lambda x: width/2 + (x-(xmin+xmax)/2)*scale
        yy = lambda y: (height-20)/2 + (y-(ymin+ymax)/2)*scale
        canvas.create_text(12, 14, text="● 起点   ■ 终点／当前位置", fill="#475569", anchor="w", font=("Noto Sans CJK SC", 9))
        canvas.create_line(10, (height-20)/2, width-10, (height-20)/2, fill="#e2e8f0")
        canvas.create_line(width/2, 30, width/2, height-25, fill="#e2e8f0")
        for segment in segments:
            stride = max(1, len(segment)//1200)
            subset = segment[::stride]
            if subset[-1] != segment[-1]:
                subset.append(segment[-1])
            coordinates = [value for p in subset for value in (xx(p[3]), yy(p[4]))]
            if len(coordinates) >= 4:
                canvas.create_line(*coordinates, fill="#2563eb", width=2)
            x, y = xx(segment[0][3]), yy(segment[0][4])
            canvas.create_oval(x-4, y-4, x+4, y+4, fill="#16a34a", outline="")
            x, y = xx(segment[-1][3]), yy(segment[-1][4])
            canvas.create_rectangle(x-4, y-4, x+4, y+4, fill="#7c3aed", outline="")
        canvas.create_text(width/2, height-9, text="等比例显示 · 每个完整数据段独立积分", fill="#64748b", font=("Noto Sans CJK SC", 8))
