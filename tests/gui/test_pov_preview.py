"""Real Tk POV previews, including the system Python without PIL.ImageTk."""
from copy import deepcopy
import importlib.abc
import json
import os
from pathlib import Path
import subprocess
import sys
import tkinter as tk
from tkinter import ttk
import unittest

MODULE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(MODULE))
from console.bindings import pov_library
from console.ui.components.pov_preview import PovPreview, FRAME_MS, PREPARE_MS, HOLD_MS, motion_direction, playback_state


def asset(rows=128, direction="v_left_right", mirror=False):
    # Distinct row/LED channels reveal transposes, reversal and endpoint errors.
    pixels = [[[i % 256, j * 6, (i + j) % 256] for j in range(41)] for i in range(rows)]
    if mirror:
        pixels = list(reversed(pixels)) if direction == "v_left_right" else [list(reversed(row)) for row in pixels]
    return {"id": "custom.test", "name": "F12", "rows": rows, "width": 41,
            "direction": direction, "brightness": 255, "mirror": mirror, "pixels": pixels}


class TimelineTests(unittest.TestCase):
    def test_128_frames_are_1280_ms_without_diluting_firmware_cadence(self):
        for reverse in (False, True):
            for i in range(128):
                state = playback_state(128, PREPARE_MS + i * 10, reverse)
                self.assertEqual(state["phase"], "sweep")
                self.assertEqual(state["frame_index"], 127-i if reverse else i)
                self.assertEqual(state["visible_count"], i+1)
                self.assertEqual(state["duration_ms"], 1280)
            self.assertEqual(playback_state(128, PREPARE_MS+1279.99, reverse)["phase"], "sweep")
            self.assertEqual(playback_state(128, PREPARE_MS+1280, reverse)["phase"], "hold")
            self.assertEqual(playback_state(128, PREPARE_MS+1280+HOLD_MS, reverse)["phase"], "complete")

    def test_mirror_changes_content_without_changing_pose_or_sweep(self):
        for direction in ("v_left_right", "h_top_down"):
            normal, mirrored = asset(direction=direction), asset(direction=direction, mirror=True)
            self.assertNotEqual(pov_library.asset_image(normal).tobytes(), pov_library.asset_image(mirrored).tobytes())
            for reverse in (False, True):
                self.assertEqual(motion_direction(normal, reverse), motion_direction(mirrored, reverse))


class TkPreviewTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.geometry("760x700+10000+10000")
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.preview = PovPreview(self.root)
        self.preview.pack(fill="both", expand=True)
        self.root.update()
        self.clock = 100.0
        self.preview._clock = lambda: self.clock
        self.addCleanup(self.close)

    def close(self):
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        self.assertEqual(self.errors, [])

    def advance(self, elapsed_ms):
        self.clock = self.preview._started_at + elapsed_ms / 1000
        self.preview._tick()

    def test_four_physical_directions_use_actual_frame_pixels_and_native_photos(self):
        for direction in ("v_left_right", "h_top_down"):
            for reverse in (False, True):
                with self.subTest(direction=direction, reverse=reverse):
                    value = asset(direction=direction)
                    original = deepcopy(value)
                    self.preview.set_asset(value, brightness=128, reverse=reverse)
                    self.root.update()
                    self.assertFalse(self.preview.is_playing)
                    self.assertIsInstance(self.preview._final_photo, tk.PhotoImage)
                    self.assertIsInstance(self.preview._wand_photo, tk.PhotoImage)
                    self.assertTrue(self.preview.final_canvas.find_withtag("final_image"))
                    self.assertTrue(self.preview.motion_canvas.find_withtag("wand"))
                    wand_box = self.preview.motion_canvas.bbox("wand")
                    self.assertGreaterEqual(wand_box[0], 0)
                    self.assertGreaterEqual(wand_box[1], 0)
                    self.assertLessEqual(wand_box[2], self.preview.motion_canvas.winfo_width())
                    self.assertLessEqual(wand_box[3], self.preview.motion_canvas.winfo_height())
                    points = self.preview.motion_canvas.coords("direction_arrow")
                    dx, dy = points[2]-points[0], points[3]-points[1]
                    expected = motion_direction(value, reverse)[2]
                    self.assertEqual((0 if dx == 0 else (1 if dx > 0 else -1),
                                      0 if dy == 0 else (1 if dy > 0 else -1)), expected)
                    self.preview.play()
                    self.advance(PREPARE_MS + 500.01)
                    index = 77 if reverse else 50
                    self.assertEqual(self.preview.frame_index, index)
                    rgb = original["pixels"][index][3]
                    expected_color = "#" + "".join(f"{int(c*128/255+.5):02x}" for c in rgb)
                    self.assertEqual(self.preview.motion_canvas.itemcget("led_3", "fill"), expected_color)
                    self.assertEqual(self.preview._base_image.getpixel((index, 37) if direction == "v_left_right" else (37, index)),
                                     tuple(int(c*128/255+.5) for c in rgb))
                    self.assertEqual(value, original, "Preview must not mutate the saved pixels")
                    self.assertIn("沿箭头", self.preview.subtitle_var.get())
                    self.assertIn("不用杖尖描字", self.preview.guide_label.cget("text"))

    def test_play_pause_resume_replay_complete_and_destroy_cancel_timers(self):
        self.preview.set_asset(asset())
        self.preview.play()
        self.assertEqual(self.preview.phase, "prepare")
        self.advance(PREPARE_MS + 500.01)
        self.preview.pause()
        self.assertFalse(self.preview.is_playing)
        self.assertIsNone(self.preview._after_id)
        old_frame = self.preview.frame_index
        self.clock += 60
        self.preview.play()
        self.assertEqual(self.preview.frame_index, old_frame)
        self.advance(PREPARE_MS + 1280.01)
        self.assertEqual(self.preview.phase, "hold")
        self.assertEqual(self.preview.frame_index, 127)
        self.assertEqual(self.preview._motion_photo.get(0, 0), self.preview._base_image.getpixel((0, 0)))
        self.advance(PREPARE_MS + 1280 + HOLD_MS + .01)
        self.assertEqual(self.preview.phase, "complete")
        self.assertFalse(self.preview.is_playing)
        self.assertIsNone(self.preview._after_id)
        self.preview.replay()
        self.assertEqual(self.preview.phase, "prepare")
        timer = self.preview._after_id
        self.assertIsNotNone(timer)
        self.preview.destroy()
        self.assertNotIn(timer, self.root.tk.splitlist(self.root.tk.call("after", "info")))
        self.assertIsNone(self.preview._after_id)

    def test_hidden_notebook_page_pauses_and_does_not_restart_while_offscreen(self):
        self.preview.destroy()
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True)
        visible, other = ttk.Frame(notebook), ttk.Frame(notebook)
        notebook.add(visible, text="光绘")
        notebook.add(other, text="其他")
        self.preview = PovPreview(visible, compact=True)
        self.preview.pack(fill="both", expand=True)
        self.preview._clock = lambda: self.clock
        self.root.update()
        self.preview.set_asset(asset())
        self.preview.play()
        self.assertTrue(self.preview.is_playing)
        timer = self.preview._after_id
        notebook.select(other)
        self.root.update()
        self.assertFalse(self.preview.winfo_viewable())
        self.assertFalse(self.preview.is_playing)
        self.assertIsNone(self.preview._after_id)
        self.assertNotIn(timer, self.root.tk.splitlist(self.root.tk.call("after", "info")))
        self.preview.play()
        self.assertIsNone(self.preview._after_id)
        notebook.select(visible)
        self.root.update()
        self.assertFalse(self.preview.is_playing)
        self.preview.play()
        self.assertTrue(self.preview.is_playing)

    def test_missing_asset_clears_both_views_and_owned_images(self):
        self.preview.set_asset(asset())
        self.preview.play()
        self.preview.set_asset(None, caption="设备有此图案，但本机缺少可验证的像素备份")
        self.assertIsNone(self.preview._after_id)
        self.assertIsNone(self.preview._final_photo)
        self.assertIsNone(self.preview._motion_photo)
        for canvas in (self.preview.final_canvas, self.preview.motion_canvas):
            self.assertTrue(canvas.find_withtag("placeholder"))
            self.assertFalse(canvas.find_withtag("final_image"))
            self.assertFalse(canvas.find_withtag("scan_image"))

    def test_mirrored_content_keeps_wand_and_arrow_geometry(self):
        for direction in ("v_left_right", "h_top_down"):
            for reverse in (False, True):
                self.preview.set_asset(asset(direction=direction), reverse=reverse)
                geometry = [self.preview.motion_canvas.coords(tag) for tag in ("wand", "direction_arrow", "led_0", "led_40")]
                image = self.preview._base_image.tobytes()
                self.preview.set_asset(asset(direction=direction, mirror=True), reverse=reverse)
                self.assertNotEqual(self.preview._base_image.tobytes(), image)
                self.assertEqual([self.preview.motion_canvas.coords(tag) for tag in ("wand", "direction_arrow", "led_0", "led_40")], geometry)

    def test_system_python_renders_when_imagetk_import_is_unavailable(self):
        system_python = Path("/usr/bin/python3")
        if not system_python.exists():
            self.skipTest("System Python unavailable")
        script = r'''
import importlib.abc, sys, tkinter as tk
class NoImageTk(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname == 'PIL.ImageTk':
            raise ImportError('System ImageTk is intentionally unavailable')
sys.meta_path.insert(0,NoImageTk())
from console.ui.components.pov_preview import PovPreview
from console.bindings.pov_library import builtin_library
root=tk.Tk();root.withdraw()
preview=PovPreview(root,compact=True);preview.pack();preview.set_asset(builtin_library()['assets'][-1])
assert isinstance(preview._final_photo,tk.PhotoImage)
assert preview._final_photo.width()>0
assert 'PIL.ImageTk' not in sys.modules
root.destroy()
print('native Tk images OK')
'''
        env = dict(os.environ, PYTHONPATH=str(MODULE), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([str(system_python), "-c", script], env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("native Tk images OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
