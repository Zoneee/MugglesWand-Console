"""Exercise the normal Tk template entry with independent complete motion inputs."""
from contextlib import ExitStack
import json
import tkinter as tk
from unittest.mock import patch

from console.inference.template_library import IMPORTED, SYNTHETIC, TemplateLibrary, example_window
from console.ui.pages.control_center import GestureApp
from tests.fixtures.center import CenterFixture
from tests.fixtures.training import personal


class TemplatePracticeTests(CenterFixture):
    def setup_panel(self):
        self.app.nav_buttons["手势训练"].invoke()
        self.pump(lambda: self.app.page_name.get() == "手势训练")
        self.app.train_tabs[3].invoke()
        pane = self.app.template_practice
        self.pump(pane.winfo_ismapped)
        pane.focus_force()
        self.pump(lambda: self.root.focus_get() is pane)
        return pane

    def press(self, button):
        focus = self.root.focus_get()
        self.key_time = getattr(self, "key_time", 100) + 4
        focus.event_generate(f"<KeyPress-{button}>", time=self.key_time)
        focus.event_generate(f"<KeyRelease-{button}>", time=self.key_time + 2)

    def record(self, pane, *, keys=False):
        self.press("space") if keys else pane.begin.invoke()
        self.pump(lambda: "完整动作已录到" in pane.status.get())
        self.press("space") if keys else pane.end.invoke()
        self.pump(lambda: pane.preview is not None and pane.trial.instate(("!disabled",)))

    def test_record_adopt_match_reject_preview_and_restart_offline(self):
        directory = self.tmp / "round"
        personal(directory)
        historical = directory / ".gesture-trainer/runs/old/model.tflite"
        historical.parent.mkdir(parents=True)
        historical.write_bytes(b"old-model-fixture")
        old_files = {file: file.read_bytes() for file in directory.rglob("*") if file.is_file()}
        library = TemplateLibrary(directory)
        pane = self.setup_panel()
        with ExitStack() as guarded:
            external = [guarded.enter_context(patch(target, side_effect=AssertionError(target)))
                        for target in ("socket.socket", "socket.getaddrinfo", "http.client.HTTPConnection",
                                       "webbrowser.open", "subprocess.Popen")]
            self.assertIn("模板 0 份", pane.summary.get())
            pane.begin.invoke()
            pane.end.invoke()
            self.assertIn("未完整结束", pane.status.get())
            self.assertTrue(pane.adopt.instate(("disabled",)))
            self.assertEqual(library.records(), ())
            self.press("d")
            self.record(pane)
            self.assertEqual(len(library.records()), 0)
            pane.trial.invoke()
            self.assertIn("没有可用模板", pane.detail.get())
            pane.adopt.invoke()
            self.assertIn("候选手势 0", pane.detail.get())

            self.record(pane, keys=True)
            self.press("space")
            self.assertIn("实际 Alpha 匹配 · 合成三轴", pane.detail.get())
            self.assertIn("候选手势 0", pane.detail.get())
            self.press("a")
            self.press("a")
            saved = library.records(0)
            self.assertEqual(len(saved), 2)
            pane.sync.invoke()
            for item in saved:
                self.assertIn(item.id, pane.detail.get())
            pane.template_picker.current(1)
            pane.template_picker.event_generate("<<ComboboxSelected>>")
            self.assertEqual(pane._saved_points(), saved[1].points)
            self.assertTrue(pane.saved_canvas.find_all())
            self.assertEqual(library.records(0), saved)

            pane.input.current(1)
            self.record(pane)
            pane.trial.invoke()
            self.assertIn("未达到", pane.detail.get())
            self.press("d")
            self.assertEqual(library.records(0), saved)
            self.press("e")
            self.assertEqual(pane.slots.current(), 1)
            pane.input.current(0)
            self.record(pane)
            pane.adopt.invoke()
            self.assertEqual(library.records(0), saved)
            self.assertEqual(len(library.records(1)), 1)
            self.assertIn("跨槽冲突 · 拒识", pane.detail.get())
            self.record(pane, keys=True)
            pane.trial.invoke()
            self.assertIn("候选槽位过于接近", pane.detail.get())
            self.assertIn("1. 0 ·", pane.detail.get())
            self.assertIn("2. 1 ·", pane.detail.get())
            self.assertIn("最高相似度 100.00 分", pane.detail.get())
            self.press("d")
            pane.begin.invoke()
            self.press("Escape")
            self.assertIsNone(pane.started)
            self.assertIsNone(pane.preview)

            self.app._destroy()
            self.root = tk.Tk()
            self.root.report_callback_exception = lambda *error: self.errors.append(error)
            self.app = GestureApp(self.root, directory=directory, storage=self.tmp / "cfg",
                                  history_path=self.tmp / "history.json", client_factory=lambda _: self.fake)
            self.pump()
            restarted = self.setup_panel()
            self.assertIn("模板 2 份", restarted.summary.get())
            restarted.sync.invoke()
            self.assertIn(saved[0].id, restarted.detail.get())
            for operation in external:
                operation.assert_not_called()
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.fake.writes)
        for file, before in old_files.items():
            self.assertEqual(file.read_bytes(), before, file)

    def test_import_rejects_missing_fields_and_keeps_originals(self):
        pane = self.setup_panel()
        window = example_window(0, 0)
        for field in ("gx", "gy", "gz", "t_us", "flags", "bias_corrected", "complete", "gyro_frame", "units"):
            with self.subTest(field=field):
                damaged = example_window(0, 0)
                if field == "complete":
                    damaged[field] = False
                elif field in ("bias_corrected", "gyro_frame", "units"):
                    del damaged[field]
                else:
                    del damaged["frames"][0][field]
                candidate = self.tmp / f"{field}.json"
                candidate.write_text(json.dumps(damaged), encoding="utf-8")
                original = candidate.read_bytes()
                with patch("tkinter.filedialog.askopenfilename", return_value=str(candidate)):
                    pane.open.invoke()
                self.assertIn("未载入新文件", pane.status.get())
                self.assertIn("重录", pane.status.get())
                self.assertIsNone(pane.clip)
                self.assertEqual(candidate.read_bytes(), original)
        legacy = self.tmp / "old.csv"
        legacy.write_bytes(b"0,1,2\n")
        with patch("tkinter.filedialog.askopenfilename", return_value=str(legacy)):
            pane.open.invoke()
        self.assertIn("旧 CSV 或模型", pane.status.get())
        self.assertEqual(legacy.read_bytes(), b"0,1,2\n")
        candidate = self.tmp / "complete.json"
        candidate.write_text(json.dumps(window), encoding="utf-8")
        original = candidate.read_bytes()
        with patch("tkinter.filedialog.askopenfilename", return_value=str(candidate)):
            pane.open.invoke()
        self.record(pane)
        self.assertTrue(pane.adopt.instate(("disabled",)))
        self.press("a")
        library = TemplateLibrary(self.tmp / "round")
        self.assertFalse(library.root.exists())
        self.press("space")
        self.assertIn("实际 Alpha 匹配 · 导入三轴", pane.detail.get())
        self.assertIn("没有可用模板", pane.detail.get())
        self.assertTrue(pane.adopt.instate(("!disabled",)))
        with patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
            self.press("a")
        confirm.assert_called_once()
        self.assertIn("已取消导入模板", pane.status.get())
        self.assertFalse(library.root.exists())
        self.assertEqual(candidate.read_bytes(), original)

        self.app.directory.set(str(self.tmp / "other"))
        with patch("tkinter.messagebox.askyesno") as confirm:
            pane.adopt.invoke()
        confirm.assert_not_called()
        self.assertIn("目录已变更", pane.status.get())
        self.assertEqual(TemplateLibrary(self.tmp / "other").records(), ())
        self.app.directory.set(str(self.tmp / "round"))
        with patch("tkinter.messagebox.askyesno", return_value=True) as confirm:
            pane.adopt.invoke()
        confirm.assert_called_once()
        item, = library.records()
        self.assertEqual(item.source, IMPORTED)
        self.assertEqual(item.window, window)
        self.assertEqual(candidate.read_bytes(), original)
        self.assertIn("候选手势 0", pane.detail.get())

    def test_selected_replacement_delete_and_restore_through_widgets(self):
        directory = self.tmp / "round"
        library = TemplateLibrary(directory)
        raw = example_window(0, 0)
        target = library.adopt(0, raw, 3, SYNTHETIC, "0" * 32)
        peer = library.adopt(0, example_window(2, 0), 3, SYNTHETIC, "1" * 32)
        other = library.adopt(1, raw, 3, SYNTHETIC, "2" * 32)
        pane = self.setup_panel()
        self.assertEqual(pane._saved_points(), target.points)
        pane.input.current(1)
        self.record(pane)
        self.assertEqual(pane._saved_points(), target.points)
        self.assertNotEqual(pane.points, target.points)
        with patch("tkinter.messagebox.askyesno", return_value=False):
            pane.replace.invoke()
        self.assertIn("已取消替换", pane.status.get())
        self.assertEqual(library.records(0), (target, peer))
        with patch("tkinter.messagebox.askyesno", return_value=True), patch(
                "console.inference.template_library.atomic_json", side_effect=OSError("simulated disk error")):
            pane.replace.invoke()
        self.assertIn("预览保留", pane.status.get())
        self.assertEqual(library.records(0), (target, peer))
        with patch("tkinter.messagebox.askyesno", return_value=True):
            pane.replace.invoke()
        replaced, persisted_peer = library.records(0)
        self.assertEqual((replaced.id, replaced.slot), (target.id, target.slot))
        self.assertNotEqual(replaced.points, target.points)
        self.assertEqual((persisted_peer, *library.records(1)), (peer, other))
        original_bytes = (library.root / "0" / f"{target.id}.json").read_bytes()

        with patch("tkinter.messagebox.askyesno", return_value=False):
            pane.delete.invoke()
        self.assertEqual(library.records(0), (replaced, peer))
        with patch("tkinter.messagebox.askyesno", return_value=True):
            pane.delete.invoke()
        self.assertEqual(library.records(0), (peer,))
        self.assertEqual(library.records(0, deleted=True), (replaced,))
        pane.sync.invoke()
        self.assertNotIn(target.id, pane.detail.get())

        self.app._destroy()
        self.root = tk.Tk()
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        self.app = GestureApp(self.root, directory=directory, storage=self.tmp / "cfg",
                              history_path=self.tmp / "history.json", client_factory=lambda _: self.fake)
        self.pump()
        restarted = self.setup_panel()
        self.assertTrue(restarted.restore.instate(("!disabled",)))
        restarted.restore.invoke()
        self.assertEqual(library.records(0), (replaced, peer))
        self.assertEqual(library.records(0, deleted=True), ())
        self.assertEqual((library.root / "0" / f"{target.id}.json").read_bytes(), original_bytes)
        self.assertEqual(restarted._saved_points(), replaced.points)
        self.assertEqual(library.records(1), (other,))
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.fake.writes)

    def test_switching_page_cancels_recording_and_keeps_completed_preview(self):
        pane = self.setup_panel()
        library = TemplateLibrary(self.tmp / "round")
        self.press("space")
        self.assertIsNotNone(pane.timer)
        self.app.train_tabs[0].invoke()
        self.pump(lambda: not pane.winfo_ismapped())
        self.assertIsNone(pane.started)
        self.assertIsNone(pane.timer)
        self.assertIsNone(pane.preview)
        self.assertIn("切页已取消", pane.status.get())
        self.app.train_tabs[3].invoke()
        self.pump(pane.winfo_ismapped)
        self.record(pane)
        preview = pane.preview
        self.app.nav_buttons["魔杖总览"].invoke()
        self.pump(lambda: not pane.winfo_ismapped())
        self.assertIs(pane.preview, preview)
        self.app.nav_buttons["手势训练"].invoke()
        self.pump(pane.winfo_ismapped)
        self.assertIs(pane.preview, preview)
        pane.focus_force()
        self.pump(lambda: self.root.focus_get() is pane)
        self.press("Escape")
        self.assertIsNone(pane.preview)
        self.assertFalse(library.root.exists())
