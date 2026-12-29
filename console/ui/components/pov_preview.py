"""POV image and motion demonstration using Tk's native image decoder.

The asset contains [time][LED][RGB] pixels. Reverse changes playback order and
sweep direction together; a mirrored asset changes content only. This module
does not import ImageTk, PySide or NumPy and never contacts the wand.
"""
from __future__ import annotations

from copy import deepcopy
from io import BytesIO
from pathlib import Path
import time
import tkinter as tk
from tkinter import ttk

from PIL import Image

from console.bindings.pov_library import asset_image
from console.storage.paths import ASSETS

FRAME_MS = 10
PREPARE_MS = 600
HOLD_MS = 600
REFRESH_MS = 20
BACKGROUND = "#101923"
GUIDANCE = ("① 做绑定手势，看到紫色提示后进入光绘模式。\n"
            "② 沿箭头匀速直线平扫，不用杖尖描字。\n"
            "4.3 固件请先停稳，10 秒内挥动。播完自动退出，单击可取消。")
ART_PATH = ASSETS / "wand_lineart.png"


def motion_direction(asset, reverse=False):
    """Physical wand pose and sweep; image mirroring deliberately has no role."""
    if asset["direction"] == "v_left_right":
        return ("杖尖朝上，握柄在下", "从右向左平扫" if reverse else "从左向右平扫", (-1, 0) if reverse else (1, 0))
    if asset["direction"] == "h_top_down":
        return ("杖尖朝左，握柄在右", "从下向上平扫" if reverse else "从上向下平扫", (0, -1) if reverse else (0, 1))
    raise ValueError("不支持的光绘方向")


def playback_state(rows, elapsed_ms, reverse=False):
    """Timeline independent of GUI refresh rate; 128 frames always scan in 1.28s."""
    if type(rows) is not int or not 2 <= rows <= 128:
        raise ValueError("光绘扫描帧数须为 2～128")
    elapsed_ms = max(0, float(elapsed_ms))
    duration = rows * FRAME_MS
    if elapsed_ms < PREPARE_MS:
        phase, offset, count = "prepare", 0, 0
    elif elapsed_ms < PREPARE_MS + duration:
        phase = "sweep"
        offset = min(rows - 1, int((elapsed_ms - PREPARE_MS) // FRAME_MS))
        count = offset + 1
    elif elapsed_ms < PREPARE_MS + duration + HOLD_MS:
        phase, offset, count = "hold", rows - 1, rows
    else:
        phase, offset, count = "complete", rows - 1, rows
    return {"phase": phase, "frame_index": rows - 1 - offset if reverse else offset,
            "visible_count": count, "duration_ms": duration,
            "progress": offset / (rows - 1)}


def _photo(image, master, *, transparent=False):
    """Pillow does geometry; Tk itself decodes the in-memory pixels."""
    if transparent:
        data = BytesIO()
        image.save(data, format="PNG")
        return tk.PhotoImage(master=master, data=data.getvalue(), format="png")
    image = image.convert("RGB")
    data = f"P6\n{image.width} {image.height}\n255\n".encode("ascii") + image.tobytes()
    # Keep linear LED values in the photo, compensate for display gamma in Tk.
    return tk.PhotoImage(master=master, data=data, format="PPM", gamma=2.2)


class PovPreview(ttk.Frame):
    """Reusable preview; call set_asset then play explicitly.

    The compact variant places both canvases side by side. Hidden widgets pause and
    do not restart automatically when shown. `duration_ms` is scanning time,
    excluding the visible preparation/holding instructions.
    """

    def __init__(self, parent, compact=False, *, autoplay=False):
        super().__init__(parent)
        self.compact = bool(compact)
        self.autoplay = autoplay
        self.asset = None
        self.brightness = 255
        self.reverse = False
        self.phase = "empty"
        self.frame_index = None
        self.duration_ms = 0
        self.is_playing = False
        self._clock = time.monotonic
        self._elapsed_ms = 0.0
        self._started_at = 0.0
        self._after_id = None
        self._destroyed = False
        self._base_image = None
        self._final_photo = self._motion_photo = self._wand_photo = None
        self._art = None
        self._wand_key = None
        self._caption = "选择一个光绘图案，查看成像与平扫方式"
        width = 410 if compact else 540
        self.guide_label = ttk.Label(self, text=GUIDANCE, justify="left", wraplength=width)
        if not compact:  # In the binding editor, guidance sits beside the controls.
            self.guide_label.pack(fill="x", pady=(0, 5))
        self.caption_var = tk.StringVar(self, self._caption)
        self.caption_label = ttk.Label(self, textvariable=self.caption_var, wraplength=width)
        self.caption_label.pack(fill="x", pady=(0, 3))
        views = ttk.Frame(self)
        views.pack(fill="both", expand=True)
        views.columnconfigure(0, weight=1, uniform="view")
        views.rowconfigure(1, weight=1)
        if compact:
            views.columnconfigure(1, weight=1, uniform="view")
        else:
            views.rowconfigure(3, weight=1)
        motion_row, motion_col = (0, 1) if compact else (2, 0)
        ttk.Label(views, text="完整点阵", anchor="w").grid(row=0, column=0, sticky="ew")
        ttk.Label(views, text="平扫演示 · 理想匀速模拟", anchor="w").grid(
            row=motion_row, column=motion_col, sticky="ew", pady=(0 if compact else 4, 0))
        self.final_canvas = tk.Canvas(views, width=1, height=120 if compact else 145,
                                      bg=BACKGROUND, highlightthickness=0)
        self.final_canvas.grid(row=1, column=0, sticky="nsew", padx=(0, 4 if compact else 0))
        self.motion_canvas = tk.Canvas(views, width=1, height=120 if compact else 175,
                                       bg=BACKGROUND, highlightthickness=0)
        self.motion_canvas.grid(row=motion_row+1, column=motion_col, sticky="nsew")
        self.subtitle_var = tk.StringVar(self, "准备：选择图案")
        ttk.Label(self, textvariable=self.subtitle_var, wraplength=width).pack(fill="x", pady=4)
        controls = ttk.Frame(self)
        controls.pack(fill="x")
        self.play_button = ttk.Button(controls, text="播放演示", command=self.play)
        self.play_button.pack(side="left")
        self.pause_button = ttk.Button(controls, text="暂停", command=self.pause)
        self.pause_button.pack(side="left", padx=5)
        self.replay_button = ttk.Button(controls, text="重播", command=self.replay)
        self.replay_button.pack(side="left")
        self.final_canvas.bind("<Configure>", self._resize, add="+")
        self.motion_canvas.bind("<Configure>", self._resize, add="+")
        self.bind("<Unmap>", self._unmapped, add="+")
        if autoplay:
            self.bind("<Map>", self._mapped, add="+")
        self.bind("<Destroy>", self._destroy_event, add="+")
        self._draw_empty()
        self._update_buttons()

    def set_asset(self, asset, brightness=None, reverse=False, caption=None):
        self.pause()
        self._elapsed_ms = 0
        self.reverse = bool(reverse)
        self._wand_key = None
        self._wand_photo = None
        if asset is None:
            self.asset = None
            self._base_image = None
            self.phase, self.frame_index, self.duration_ms = "empty", None, 0
            self._caption = caption or "选择一个光绘图案，查看成像与平扫方式"
            self.caption_var.set(self._caption)
            self.subtitle_var.set("准备：选择图案")
            self._draw_empty()
            self._update_buttons()
            return
        candidate = deepcopy(asset)
        motion_direction(candidate, self.reverse)
        rows, width = candidate.get("rows"), candidate.get("width")
        if type(rows) is not int or not 2 <= rows <= 128 or width != 41:
            raise ValueError("光绘必须包含 2～128 帧，每帧 41 颗灯")
        pixels = candidate.get("pixels")
        if not isinstance(pixels, list) or len(pixels) != rows or any(
                not isinstance(row, list) or len(row) != 41 or any(
                    not isinstance(rgb, (list, tuple)) or len(rgb) != 3 or any(
                        type(c) is not int or not 0 <= c <= 255 for c in rgb) for rgb in row) for row in pixels):
            raise ValueError("图案像素数据不完整，不能预览")
        brightness = candidate.get("brightness", 255) if brightness is None else brightness
        if type(brightness) is not int or not 0 <= brightness <= 255:
            raise ValueError("亮度须为 0～255")
        self.asset, self.brightness = candidate, brightness
        self._base_image = asset_image(candidate).point(lambda value: int(value * brightness / 255 + .5))
        self.duration_ms = rows * FRAME_MS
        pose, direction, _ = motion_direction(candidate, self.reverse)
        self._caption = caption or f"{candidate.get('name', '光绘')} · {self.duration_ms / 1000:.2f} 秒 · {pose}，{direction}"
        self.caption_var.set(self._caption)
        self._draw_final()
        self._render(playback_state(rows, 0, self.reverse))
        self._update_buttons()
        if self.autoplay:
            self.play()

    def _mapped(self, event):
        if event.widget is self and self.phase == "prepare" and self._elapsed_ms == 0:
            self.after_idle(self.play)

    def _update_buttons(self):
        if not self._destroyed:
            for button in (self.play_button, self.pause_button, self.replay_button):
                button.configure(state="normal" if self.asset is not None else "disabled")

    def play(self):
        if self._destroyed or self.asset is None or self.is_playing or not self.winfo_viewable():
            return
        if self.phase == "complete":
            self._elapsed_ms = 0
        self.is_playing = True
        self._started_at = self._clock() - self._elapsed_ms / 1000
        self._tick()

    def pause(self):
        if self.is_playing:
            self._elapsed_ms = max(0, (self._clock() - self._started_at) * 1000)
        self.is_playing = False
        self._cancel_timer()

    def replay(self):
        self.stop()
        self.play()

    def stop(self):
        self.pause()
        self._elapsed_ms = 0
        if self.asset is not None and not self._destroyed:
            self._render(playback_state(self.asset["rows"], 0, self.reverse))

    def _cancel_timer(self):
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    def _tick(self):
        self._cancel_timer()
        if not self.is_playing or self._destroyed:
            return
        if not self.winfo_viewable():
            self.pause()
            return
        self._elapsed_ms = max(0, (self._clock() - self._started_at) * 1000)
        state = playback_state(self.asset["rows"], self._elapsed_ms, self.reverse)
        self._render(state)
        if state["phase"] == "complete":
            self.is_playing = False
        else:
            self._after_id = self.after(REFRESH_MS, self._tick)

    def _size(self, canvas):
        return max(160, canvas.winfo_width(), int(canvas.cget("width")) if canvas.winfo_width() <= 1 else 0), max(70, canvas.winfo_height())

    def _draw_empty(self):
        for canvas in (self.final_canvas, self.motion_canvas):
            canvas.delete("all")
            width, height = self._size(canvas)
            canvas.create_text(width / 2, height / 2, text=self._caption, fill="#a6b7c9", width=max(100, width - 30), tags="placeholder")
        self._final_photo = self._motion_photo = self._wand_photo = None

    def _draw_final(self):
        if self._base_image is None:
            return
        canvas = self.final_canvas
        width, height = self._size(canvas)
        scale = min((width - 24) / self._base_image.width, (height - 18) / self._base_image.height)
        size = (max(1, round(self._base_image.width * scale)), max(1, round(self._base_image.height * scale)))
        self._final_photo = _photo(self._base_image.resize(size, Image.Resampling.NEAREST), self)
        canvas.delete("all")
        canvas.create_image(width / 2, height / 2, image=self._final_photo, tags="final_image")

    def _geometry(self):
        width, height = self._size(self.motion_canvas)
        vertical = self.asset["direction"] == "v_left_right"
        # Room for the handle, the direction arrow, and labels remains outside
        # the image. A physical 41-LED line always spans the image's short axis.
        # The supplied line art is 1920 px long, with a 1280 px LED span.
        # Reserve its entire 1.5x length, including the grip, rather than a
        # fixed margin that would clip the grip when the preview grows.
        physical_width = self._base_image.width if vertical else 41 * 1.5
        physical_height = 41 * 1.5 if vertical else self._base_image.height
        scale = min((width - 70) / physical_width, (height - 36) / physical_height)
        scale = max(.35, scale)
        image_width = max(1, round(self._base_image.width * scale))
        image_height = max(1, round(self._base_image.height * scale))
        x = (width - image_width * (1.5 if not vertical else 1)) / 2
        y = (height - image_height * (1.5 if vertical else 1)) / 2
        return x, y, image_width, image_height, scale

    def _wand(self, scale, vertical):
        key = (round(scale, 4), vertical)
        if self._wand_key == key:
            return
        self._wand_key = key
        if self._art is None:
            try:
                with Image.open(ART_PATH) as opened:
                    original = opened.convert("RGBA")
                    alpha = original.getchannel("A")
                    bbox = alpha.getbbox()
                    if not bbox:
                        return
                    # Original line art has tip on the left and grip on the
                    # right. Keep the calibrated LED span x=30..1310 intact.
                    self._art = original.crop((0, bbox[1] - 8, original.width, bbox[3] + 8))
                    recolored = Image.new("RGBA", self._art.size, (205, 219, 233, 0))
                    recolored.putalpha(self._art.getchannel("A"))
                    self._art = recolored
            except (OSError, ValueError):
                return
        factor = 41 * scale / 1280
        size = (max(1, round(self._art.width * factor)), max(3, round(self._art.height * factor)))
        art = self._art.resize(size, Image.Resampling.LANCZOS)
        # Thin strokes from the full-size line art need contrast after downsampling.
        art.putalpha(art.getchannel("A").point(lambda a: min(255, a * 5)))
        if vertical:
            art = art.rotate(-90, expand=True)
        self._wand_photo = _photo(art, self, transparent=True)

    def _render(self, state):
        self.phase, self.frame_index = state["phase"], state["frame_index"]
        pose, direction, delta = motion_direction(self.asset, self.reverse)
        label = {"prepare": f"摆好姿势 · {pose}", "sweep": f"沿箭头平扫 · {direction}",
                 "hold": "结束后停稳", "complete": "演示完成 · 再次显示需重新触发"}[self.phase]
        self.subtitle_var.set(label)
        canvas = self.motion_canvas
        canvas.delete("all")
        x, y, width, height, scale = self._geometry()
        vertical = self.asset["direction"] == "v_left_right"
        trail = Image.new("RGB", self._base_image.size)
        count = state["visible_count"]
        if count:
            start = self.asset["rows"] - count if self.reverse else 0
            end = self.asset["rows"] if self.reverse else count
            box = (start, 0, end, 41) if vertical else (0, start, 41, end)
            trail.paste(self._base_image.crop(box), box[:2])
        self._motion_photo = _photo(trail.resize((width, height), Image.Resampling.NEAREST), self)
        canvas.create_rectangle(x - 1, y - 1, x + width + 1, y + height + 1, outline="#30465c", tags="scan_area")
        canvas.create_image(x, y, anchor="nw", image=self._motion_photo, tags="scan_image")
        frame = self.frame_index
        line_x = x + (frame + .5) * width / self.asset["rows"] if vertical else x
        line_y = y if vertical else y + (frame + .5) * height / self.asset["rows"]
        self._wand(scale, vertical)
        if self._wand_photo is not None:
            offset = 30 * (41 * scale / 1280)
            if vertical:
                canvas.create_image(line_x, y - offset, anchor="n", image=self._wand_photo, tags="wand")
            else:
                canvas.create_image(x - offset, line_y, anchor="w", image=self._wand_photo, tags="wand")
        else:
            points = (line_x, y - 3, line_x, y + height + 25) if vertical else (x - 3, line_y, x + width + 25, line_y)
            canvas.create_line(*points, fill="#cddbe9", width=4, tags="wand")
        # Current LED frame comes directly from asset.pixels, including its
        # prepared mirroring. No second flip/reorientation is applied here.
        for led, rgb in enumerate(self.asset["pixels"][frame]):
            px = line_x if vertical else x + (40 - led + .5) * width / 41
            py = y + (40 - led + .5) * height / 41 if vertical else line_y
            color = "#" + "".join(f"{int(c * self.brightness / 255 + .5):02x}" for c in rgb)
            radius = max(.7, min(2.5, scale * .45))
            canvas.create_oval(px-radius, py-radius, px+radius, py+radius, fill=color, outline="", tags=("led", f"led_{led}"))
        if vertical:
            arrow = (x, y + height + 20, x + width, y + height + 20)
        else:
            arrow = (x + width + 30, y, x + width + 30, y + height)
        if self.reverse:
            arrow = (*arrow[2:], *arrow[:2])
        canvas.create_line(*arrow, fill="#9cc8f4", width=2, arrow="last", tags="direction_arrow")
        canvas.create_text(6, 2, anchor="nw", text=f"{state['visible_count']}/{self.asset['rows']} 帧", fill="#afc1d4", tags="frame_label")

    def _resize(self, _event=None):
        if self._destroyed:
            return
        width = max(160, self.winfo_width())
        self.guide_label.configure(wraplength=width)
        self.caption_label.configure(wraplength=width)
        if self.asset is None:
            self._draw_empty()
        else:
            self._draw_final()
            self._render(playback_state(self.asset["rows"], self._elapsed_ms, self.reverse))

    def _unmapped(self, event):
        if event.widget is self:
            self.pause()

    def _destroy_event(self, event):
        if event.widget is self:
            self._destroyed = True
            self.pause()

    def destroy(self):
        if self._destroyed:
            return
        self.pause()
        self._final_photo = self._motion_photo = self._wand_photo = None
        self._destroyed = True
        super().destroy()
