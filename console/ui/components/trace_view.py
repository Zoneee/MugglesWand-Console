"""Time-domain signals and an explicitly approximate angular-motion view."""
from __future__ import annotations

import math
import tkinter as tk
from collections import OrderedDict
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


class StableTraceView(TraceView):
    def __init__(self, parent):
        self.filtered_frames = []
        self.ranges = []
        self.show_raw = False
        self.live = False
        self.wave_limit = 1.0
        self.path_limit = .5
        self._points = OrderedDict()
        self._last = None
        self._xy = (0.0, 0.0)
        self._origin = None
        self._segment = 0
        super().__init__(parent)

    def reset_view(self):
        self.wave_limit, self.path_limit = 1.0, .5
        self._points.clear()
        self._last, self._origin = None, None
        self._xy = (0.0, 0.0)
        self._segment = 0

    @staticmethod
    def _key(frame):
        return frame.get("stream_id"), frame.get("seq"), frame.get("t_us")

    def set_data(self, frames, used_range=None, estimated=False, *, filtered_frames=None,
                 initial_state=None, live=False, ranges=None, reset=False):
        if reset or not live or not self.live:
            self.reset_view()
        self.frames = list(frames)
        self.used_range, self.estimated, self.live = used_range, estimated, live
        self.ranges = list(ranges or [])
        if filtered_frames is not None:
            self.filtered_frames = list(filtered_frames)
        elif estimated:
            self.filtered_frames = list(frames)
        else:
            from console.capture.smooth_preprocessing import Filter
            smoother = Filter(initial_state)
            self.filtered_frames = []
            for frame in frames:
                try:
                    self.filtered_frames.append(smoother.feed(frame))
                except ValueError:
                    self.filtered_frames.append({**frame, "flags": frame.get("flags", 0) or 1})
                    smoother = Filter()
        if len(self.filtered_frames) != len(self.frames):
            raise ValueError("显示信号与原始帧数量不一致")
        if used_range and frames:
            a, b = used_range
            if type(a) is int and type(b) is int and 0 <= a <= b < len(frames):
                self.ranges.append({"label": "模型输入", "start_us": frames[a]["t_us"],
                                    "end_us": frames[b]["t_us"], "color": "#dcfce7"})
        self.draw()

    def _live_segments(self):
        # Cache integrated points by device identity. Sliding the viewport does
        # not integrate the same frame twice or re-anchor its first sample.
        for frame in self.filtered_frames:
            key = self._key(frame)
            if key in self._points:
                continue
            t = frame.get("t_us")
            if self._last and frame.get("stream_id") == self._last.get("stream_id") and isinstance(t, int) and t <= self._last["t_us"]:
                continue
            valid = (isinstance(t, int) and not frame.get("flags", 0)
                     and all(isinstance(frame.get(k), (int, float)) and math.isfinite(frame[k]) for k in ("gx", "gz")))
            previous = self._last
            joined = valid and previous is not None and not previous.get("flags", 0) and (
                frame.get("stream_id") == previous.get("stream_id")
                and (frame["seq"] - previous["seq"]) & 0xffffffff == 1
                and 5000 <= t - previous["t_us"] <= 15000
                and frame.get("dropped", 0) == previous.get("dropped", 0))
            if self._origin is None and isinstance(t, int):
                self._origin = t
            x, y = self._xy
            if joined:
                dt = (t - previous["t_us"]) / 1e6
                x += .5 * (frame["gx"] + previous["gx"]) * dt
                y -= .5 * (frame["gz"] + previous["gz"]) * dt
            else:
                self._segment += 1
                x = y = 0.0
            self._xy, self._last = (x, y), frame
            self._points[key] = (self._segment, ((t-self._origin)/1e6, frame["gx"], frame["gz"], x, y)) if valid else None
            while len(self._points) > 4096:
                self._points.popitem(last=False)
        segments, current, group = [], [], None
        for frame in self.filtered_frames:
            value = self._points.get(self._key(frame))
            if value is None or value[0] != group:
                if current:
                    segments.append(current)
                current = []
                group = value[0] if value else None
            if value:
                current.append(value[1])
        if current:
            segments.append(current)
        return segments

    def draw(self):
        if not hasattr(self, "wave"):
            return
        for canvas in (self.wave, self.path):
            canvas.delete("all")
        segments = self._live_segments() if self.live else trace_segments(self.filtered_frames)
        points = [point for segment in segments for point in segment]
        if not points:
            for canvas in (self.wave, self.path):
                canvas.create_text(max(110, canvas.winfo_width()/2), max(80, canvas.winfo_height()/2),
                                   text="数据质量异常，查看提示" if self.frames else "暂无信号 · 连接后实时显示", fill="#64748b")
            return
        self.wave_limit = max(self.wave_limit, max(abs(p[c]) for p in points for c in (1, 2))*1.1)
        if self.show_raw:
            finite_raw = [abs(f[k]) for f in self.frames for k in ("gx", "gz")
                          if isinstance(f.get(k), (int, float)) and math.isfinite(f[k])]
            self.wave_limit = max(self.wave_limit, max(finite_raw, default=0)*1.1)
        self.path_limit = max(self.path_limit, max(abs(p[c]) for p in points for c in (3, 4))*1.1)
        gaps = len(segments) > 1 or any(f.get("flags") for f in self.frames)
        self.note.set(("旧数据时间为100Hz假设；" if self.estimated else "")
                      + ("有数据缺口，曲线已断开；" if gaps else "")
                      + "相对角运动轨迹，不是精确笔尖位置。录制时量程只扩大。")
        self._wave(segments, points)
        self._path(segments)

    def _wave(self, segments, points):
        canvas = self.wave
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if min(width, height) < 80:
            return
        left, right, top, bottom = 48, width-12, 40, height-34
        t0, t1 = points[0][0], max(points[-1][0], points[0][0]+.05)
        xx = lambda t: left+(t-t0)/(t1-t0)*(right-left)
        yy = lambda v: (top+bottom)/2-v/self.wave_limit*(bottom-top)/2
        origin = self._origin if self.live else self.frames[0]["t_us"]
        annotations = []
        for index, area in enumerate(self.ranges):
            lo, hi = (area["start_us"]-origin)/1e6, (area["end_us"]-origin)/1e6
            if hi < t0 or lo > t1:
                continue
            x0, x1 = xx(max(lo, t0)), xx(min(hi, t1))
            canvas.create_rectangle(x0, top+index*5, x1, bottom, fill=area.get("color", "#dbeafe"), outline="")
            annotations.append((x0+3, min(bottom-8, top+9+index*12), area["label"]))
        canvas.create_rectangle(left, yy(.15), right, yy(-.15), fill="#ecfdf5", outline="")
        for x, y, label in annotations:
            canvas.create_text(x, y, text=label, anchor="w", fill="#334155", font=("Noto Sans CJK SC", 8))
        for value in (-self.wave_limit, 0, self.wave_limit):
            y = yy(value)
            canvas.create_line(left, y, right, y, fill="#dbe3ec")
            canvas.create_text(left-4, y, text=f"{value:.1f}", anchor="e", fill="#64748b", font=("Noto Sans CJK SC", 8))
        for i in range(4):
            t = t0+(t1-t0)*i/3
            canvas.create_text(xx(t), bottom+13, text=f"{t:.2f}", fill="#64748b", font=("Noto Sans CJK SC", 8))
        if self.show_raw:
            raw = trace_segments(self.frames)
            shift = (self.frames[0]["t_us"]-origin)/1e6
            for column, color in ((1, "#93b4ed"), (2, "#c4b5db")):
                for segment in raw:
                    coordinates = [v for p in segment for v in (xx(p[0]+shift), yy(p[column]))]
                    if len(coordinates) >= 4:
                        canvas.create_line(*coordinates, fill=color, width=1, dash=(2, 2))
        for column, color, label, offset in ((1, "#2563eb", "gx", 0), (2, "#9333ea", "gz", 60)):
            canvas.create_text(left+offset, 14, text="━ "+label, anchor="w", fill=color)
            for segment in segments:
                coordinates = [v for p in segment for v in (xx(p[0]), yy(p[column]))]
                if len(coordinates) >= 4:
                    canvas.create_line(*coordinates, fill=color, width=2)
        canvas.create_text(left, 29, text="浅绿：静止阈值参考  ±0.15 rad/s", anchor="w", fill="#64748b", font=("Noto Sans CJK SC", 8))
        canvas.create_text(width/2, height-3, text="设备采样时间 / 秒", anchor="s", fill="#64748b", font=("Noto Sans CJK SC", 8))

    def _path(self, segments):
        canvas = self.path
        width, height = canvas.winfo_width(), canvas.winfo_height()
        scale = max(1, min(width-55, height-70))/(2*self.path_limit)
        xx = lambda x: width/2+x*scale
        yy = lambda y: (height+10)/2+y*scale
        canvas.create_line(15, yy(0), width-15, yy(0), fill="#dbe3ec")
        canvas.create_line(xx(0), 35, xx(0), height-25, fill="#dbe3ec")
        canvas.create_text(10, 14, text="● 起点   ■ 当前位置／终点", anchor="w", fill="#475569")
        for segment in segments:
            coords = [v for p in segment for v in (xx(p[3]), yy(p[4]))]
            if len(coords) >= 4:
                canvas.create_line(*coords, fill="#2563eb", width=2)
            x, y = xx(segment[0][3]), yy(segment[0][4])
            canvas.create_oval(x-4, y-4, x+4, y+4, fill="#16a34a", outline="")
            x, y = xx(segment[-1][3]), yy(segment[-1][4])
            canvas.create_rectangle(x-4, y-4, x+4, y+4, fill="#7c3aed", outline="")
        canvas.create_text(width/2, height-9, text=f"等比例 · ±{self.path_limit:.2f} rad", fill="#64748b", font=("Noto Sans CJK SC", 8))
