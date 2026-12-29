"""Local LED previews shared by the gesture editor and the theme library."""
import time
import tkinter as tk
from tkinter import ttk

from console.bindings.effects import (
    brightness_percent,
    effect_directions,
    render_effect,
    validate_params,
)

# Convert linear LED intensities for the display only, as in the POV canvas.
DISPLAY = tuple(round(255 * (n / 255) ** (1 / 2.2)) for n in range(256))


def motion_label(kind, params):
    return {"lumos": "渐亮 · 保持 · 淡出", "patronus": "呼吸明暗",
            "protego": "← 中央向两端 →", "incendio": "随机闪动"}.get(
                kind, effect_directions(kind)[params["direction"]])


class ThemePreview(ttk.Frame):
    def __init__(self, parent, *, compact=False):
        super().__init__(parent, style="Card.TFrame")
        self.canvas = tk.Canvas(self, width=360, height=88 if compact else 135,
                                background="#0b1220", highlightthickness=0)
        self.canvas.pack(fill="x")
        controls = ttk.Frame(self, style="Card.TFrame")
        controls.pack(fill="x", pady=(6, 0))
        self.pause_button = ttk.Button(controls, text="暂停", command=self.toggle)
        self.pause_button.pack(side="left")
        self.replay_button = ttk.Button(controls, text="重播", command=self.replay)
        self.replay_button.pack(side="left", padx=6)
        ttk.Label(controls, text="电脑模拟，不点亮魔杖", style="CardMuted.TLabel").pack(side="left")
        self.kind = self.params = self.timer = None
        self.elapsed = 0
        self.paused = False
        self.message = ""
        self.canvas.bind("<Configure>", self._draw)
        self.canvas.bind("<Map>", lambda _: self._start())
        self.canvas.bind("<Unmap>", lambda _: self._stop())
        self.bind("<Destroy>", lambda _: self._stop())
        self.clear("选择灯效即可预览")

    def clear(self, message):
        self._stop()
        self.kind = self.params = None
        self.message = message
        self.pause_button.configure(text="暂停", state="disabled")
        self.replay_button.configure(state="disabled")
        self._draw()

    def show(self, kind, params):
        self._stop()
        self.params = validate_params(kind, params)
        self.kind = kind
        self.paused = False
        self.pause_button.configure(text="暂停", state="normal")
        self.replay_button.configure(state="normal")
        # The first frame of several effects is completely dark.
        self.elapsed = self.params["duration_ms"] // 4
        self._draw()
        self._start()

    def toggle(self):
        self.paused = not self.paused
        self.pause_button.configure(text="继续" if self.paused else "暂停")
        if self.paused:
            self._stop()
        else:
            self._start()

    def replay(self):
        self._stop()
        self.elapsed = 0
        self.paused = False
        self.pause_button.configure(text="暂停")
        self._start()

    def _stop(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None

    def _start(self):
        if not self.params or self.paused or self.timer is not None or not self.canvas.winfo_viewable():
            return
        self.started = time.monotonic() - self.elapsed / 1000
        self._tick()

    def _tick(self):
        self.timer = None
        if not self.canvas.winfo_viewable():
            return
        self.elapsed = round((time.monotonic() - self.started) * 1000) % (self.params["duration_ms"] + 300)
        self._draw()
        self.timer = self.after(30, self._tick)

    def _draw(self, _event=None):
        c = self.canvas
        width, height = c.winfo_width(), c.winfo_height()
        if width <= 1:
            width, height = int(c.cget("width")), int(c.cget("height"))
        c.delete("all")
        if not self.params:
            c.create_text(width / 2, height / 2, width=width-28, text=self.message, fill="#cbd5e1")
            return
        colors = render_effect(self.kind, self.params, self.elapsed)
        step = (width - 30) / len(colors)
        top, bottom = height * .2, height * .55
        for index, rgb in enumerate(colors):
            x = 15 + (index + .5) * step
            color = "#%02x%02x%02x" % tuple(DISPLAY[v] for v in rgb)
            radius = step * .37
            if any(rgb):
                c.create_rectangle(x-step/2, top-4, x+step/2, bottom+4,
                                   fill="#%02x%02x%02x" % tuple(DISPLAY[v]//4 for v in rgb), outline="")
            c.create_rectangle(x-radius, top, x+radius, bottom, fill=color,
                               outline="" if any(rgb) else "#28384c", tags="led")
        y = height * .78
        c.create_text(14, y, anchor="w", text="握柄", fill="#a5b4c9")
        c.create_text(width-14, y, anchor="e", text="杖尖", fill="#a5b4c9")
        c.create_text(width/2, y, text=f"{motion_label(self.kind, self.params)}  ·  "
                      f"{self.params['duration_ms']/1000:g} 秒  ·  {brightness_percent(self.params['brightness'])}%",
                      fill="#e2e8f0", tags="caption")
