"""Actual hidden Tk, local stores and explicit fake devices. No wand traffic."""
from copy import deepcopy
import gc
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from console.training import training_recipe
from tests.fixtures.training import defaults
from console.ui.pages.control_center import GestureApp
from console.ui.components.pov_preview import PovPreview
from tkinter import messagebox, simpledialog
from console.bindings.effects import THEME_IDS
from tests.fixtures.device import Sim44
from console.device import wand_discovery as discovery
from console.bindings import pov_library as pov
from console.bindings.effects import LIGHTS
from tests.fixtures.device import bindings
from tests.fixtures.device import state, settings



class LibraryAndBindingTests(unittest.TestCase):
    def setUp(self):
        # Reclaim the previous test's Tcl interpreter on its owning thread
        # before the simulated device allocates a large pixel library.
        gc.collect()
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.directory=Path(temporary.name)/"round"
        original = self.directory.parent / "default-fixture"
        defaults(original)
        default_source = patch.object(training_recipe, "DEFAULT_ORIGINAL_DIR", original)
        default_source.start()
        self.addCleanup(default_source.stop)
        self.root=tk.Tk();self.root.withdraw()
        self.errors=[]
        self.root.report_callback_exception=lambda *e:self.errors.append(e)
        self.device = Sim44()
        self.deployments = []
        self.app = GestureApp(self.root, client_factory=lambda _host: self.device, directory=self.directory,
                              storage=self.directory.parent / "profile",
                              history_path=self.directory.parent / "last-wand.json")
        self.app.sound_enabled.set(False)
        self.addCleanup(self.destroy)
    def destroy(self):
        if self.device.block:self.device.block.set()
        self.app.cancel.set();self.app._view_cancel.set();self.app._log_cancel.set()
        if self.app.worker:self.app.worker.join(3)
        self.app._destroy()
        self.assertEqual(self.errors, [])
    def pump(self,predicate,seconds=5):
        deadline=time.monotonic()+seconds
        while not predicate() and time.monotonic()<deadline:
            self.root.update();time.sleep(.01)
        self.root.update()
        self.assertTrue(predicate(),self.app.device_status.get())
        self.assertEqual(self.errors,[])
    def read(self):
        self.app._apply_device(dict(state=self.device.state(), settings=self.device.settings(), caps=self.device.caps))
    def read_bindings(self):
        self.read()
        self.app._read_bindings()
        self.pump(lambda: not self.app._device_job_active and self.app.draft is not None)

    def show_page(self, name, subpage=None):
        self.root.geometry("1150x850+10000+10000")
        self.root.deiconify()
        self.app.notebook.select(self.app.pages[name])
        if subpage is not None:
            self.app.light_tabs.select(subpage)
        self.root.update()

    def assert_visible(self, *widgets):
        for widget in widgets:
            self.assertTrue(widget.winfo_viewable(), str(widget))
            for axis, dimension in (("rootx", "width"), ("rooty", "height")):
                start = getattr(widget, "winfo_"+axis)()
                end = start + getattr(widget, "winfo_"+dimension)()
                parent = widget.master
                while parent is not None:
                    origin = getattr(parent, "winfo_"+axis)()
                    self.assertGreaterEqual(start, origin, str(widget))
                    self.assertLessEqual(end, origin + getattr(parent, "winfo_"+dimension)(), str(widget))
                    parent = parent.master

    def test_runtime_thirteen_real_buttons_and_unsaved_preview(self):
        from tests.fixtures.device import Simulated
        sim=Simulated()
        sim.count=3
        self.device.sim = sim
        self.show_page("手势与效果")
        self.read_bindings()
        a=self.app
        self.pump(lambda:len(a.runtime.feed.rows)==3)
        for size in ("1150x850","1440x980"):
            self.root.geometry(size+"+10000+10000")
            self.root.update()
            self.assert_visible(a.global_stop,a.preview_device,*a.trigger_buttons)
        self.assertFalse(sim.actions)
        for i,button in enumerate(a.trigger_buttons):
            with patch("console.ui.dialogs.feedback_modal.confirm",
                       side_effect=lambda _root, _title, _message, result, **_: result(True)):
                button.invoke()
                button.invoke()
            self.pump(lambda:not a._device_job_active)
            self.assertEqual(len(sim.actions),i+1)
            self.assertEqual(sim.actions[-1][1]["gesture"],i)
            self.assertNotIn("binding",sim.actions[-1][1])
        a.binding_parameter.set("new_event")
        with patch("console.ui.dialogs.feedback_modal.confirm",
                   side_effect=lambda _root, _title, _message, result, **_: result(True)):
            a.preview_device.invoke()
        self.pump(lambda:not a._device_job_active)
        self.assertEqual(sim.actions[-1][0],"/api/gestures/preview")
        self.assertEqual(sim.actions[-1][1]["binding"]["function"]["parameter"],"new_event")
        self.assertEqual(a._saved_rows[0]["function"]["parameter"], "wand_0")
        self.assertFalse(self.device.writes)
        self.show_page("运行日志")
        a.log_tabs.select(1)
        self.root.update()
        self.assert_visible(a.runtime.tree,a.runtime.details,a.runtime.stop)
        a.runtime.pause()
        sim.count=8
        a.runtime.request()
        self.pump(lambda:len(a.runtime.feed.rows)==8)
        self.assertEqual(len(a.runtime.displayed),3)
        a.runtime.pause()
        self.assertEqual(len(a.runtime.displayed),8)
        a.runtime.tree.selection_set("42-3")
        a.runtime.detail()
        self.assertIn("Nox",a.runtime.details.get("1.0","end"))
        a.runtime.shortcut("error")
        self.assertFalse(a.runtime.displayed)
        a.runtime.shortcut("light")
        self.assertEqual(len(a.runtime.displayed),8)
        a.runtime.stop.invoke()
        self.pump(lambda:not a._device_job_active)
        self.assertEqual(sim.actions[-1][0],"/api/effects/stop")
        for ext in ["txt","json"]:
            dst=self.directory.parent/("log."+ext)
            with patch("console.diagnostics.runtime_panel.filedialog.asksaveasfilename",return_value=str(dst)):
                a.runtime.export()
            self.assertIn("Nox",dst.read_text())
            self.assertNotIn("private",dst.read_text())
        a.runtime.clear()
        self.assertFalse(a.runtime.feed.rows)
        self.assertEqual(sim.count,8)

    def test_runtime_legacy_device_has_no_external_fallback(self):
        self.device.caps["runtime_version"] = 0
        self.read_bindings()
        self.assertTrue(self.app.preview_device.instate(["disabled"]))
        self.assertFalse(self.app._runtime_supported)
        self.app._perform("trigger",0)
        self.assertFalse(self.device.writes)

    def test_all_themes_autoplay_on_both_pages_with_visible_pixels_and_no_writes(self):
        a = self.app
        self.show_page("灯光与光绘", 0)
        for binding, preview in ((False, a.theme_preview), (True, a.binding_theme)):
            if binding:
                self.show_page("手势与效果")
                self.read_bindings()
            for index, kind in enumerate(THEME_IDS):
                with self.subTest(binding=binding, kind=kind):
                    if binding:
                        combo = a.binding_controls[1]
                        combo.set(LIGHTS[kind])
                        combo.event_generate("<<ComboboxSelected>>")
                    else:
                        a.theme_list.selection_clear(0, "end")
                        a.theme_list.selection_set(index)
                        a.theme_list.event_generate("<<ListboxSelect>>")
                    self.root.update()
                    self.assert_visible(preview.canvas, preview.pause_button, preview.replay_button,
                                        a.preview_device if binding else a.theme_save_button)
                    self.assertEqual(preview.kind, kind)
                    self.assertIsNotNone(preview.timer)
                    leds = preview.canvas.find_withtag("led")
                    self.assertEqual(len(leds), 41)
                    self.assertTrue(any(preview.canvas.itemcget(i, "fill") != "#000000" for i in leds))
                    self.assertIn("秒", preview.canvas.itemcget("caption","text"))
                    if kind == "hogwarts":
                        # The four bands advance towards lower LED numbers.
                        self.assertIn("杖尖 → 握柄", preview.canvas.itemcget("caption","text"))
                        values = a.effect_values if binding else a.theme_values
                        self.assertEqual(values["direction"].get(), "杖尖 → 握柄")
                        self.assertEqual(preview.params["direction"], "forward")
                    preview.pause_button.invoke()
                    self.assertIsNone(preview.timer)
            preview.replay_button.invoke()
            self.assertIsNotNone(preview.timer)
            values = a.effect_values if binding else a.theme_values
            values["brightness"].set("80")
            self.pump(lambda: "80%" in preview.canvas.itemcget("caption","text"))
            values["brightness"].set("999")
            self.pump(lambda: not preview.canvas.find_withtag("led"))
            values["brightness"].set("25")
            self.pump(lambda: preview.timer is not None)
            self.show_page("手势训练")
            self.assertIsNone(preview.timer)
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.device.writes or self.deployments)

    def test_names_preview_both_sizes_pause_on_leave_and_calibration_is_local(self):
        a = self.app
        self.show_page("灯光与光绘", 1)
        preview = a.pov_preview
        self.assertEqual(preview.asset["name"], "Nox")
        self.assertEqual(preview.duration_ms, 1280)
        self.pump(lambda: preview.is_playing)
        initial = preview._base_image.tobytes()
        a.pov_list.selection_clear(0, "end")
        a.pov_list.selection_set(3)
        a.pov_list.event_generate("<<ListboxSelect>>")
        self.root.update()
        self.assertEqual(preview.asset["name"], "Lumos")
        self.assertEqual(a.pov_text.get(), "Lumos")
        self.assertNotEqual(preview._base_image.tobytes(), initial)
        self.assertTrue(preview.is_playing)
        for size in ("1150x850","1440x980"):
            self.root.geometry(size+"+10000+10000")
            self.root.update()
            self.assert_visible(preview.final_canvas, preview.motion_canvas, preview.play_button,
                                preview.replay_button, a.pov_add_button, a.pov_upload_button)
            self.assertTrue(preview.final_canvas.find_withtag("final_image"))
            self.assertTrue(preview.motion_canvas.find_withtag("wand"))
        a.light_tabs.select(0)
        self.root.update()
        self.assertFalse(preview.is_playing)
        a.light_tabs.select(1)
        self.root.update()
        preview.replay_button.invoke()
        self.assertTrue(preview.is_playing)
        a._calibrate()
        self.root.update()
        dialog = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
        calibration = next(w for w in dialog.winfo_children() if isinstance(w, PovPreview))
        self.assertTrue(calibration.final_canvas.find_withtag("final_image"))
        self.assertEqual(calibration.asset["source"]["text"], "F12")
        dialog.destroy()
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.device.writes or self.deployments)

    def test_draft_validation_and_explicit_save_use_latest_text_and_options(self):
        a = self.app
        self.show_page("灯光与光绘", 1)
        a.pov_text.set("F")
        a.pov_text.set("F12")
        a.pov_color.set("#00ff00")
        a.pov_direction.set("杖水平，向下挥")
        self.assertIsNone(a.draft_asset)
        self.pump(lambda: a.draft_asset is not None)
        self.assertEqual(a.pov_preview.asset["source"]["text"], "F12")
        self.assertEqual(a.pov_preview._base_image.getextrema(), ((0,0),(0,64),(0,0)))
        self.assertIn("握柄在右", a.pov_preview.caption_var.get())
        a.pov_reverse_button.invoke()
        self.assertIn("从下向上", a.pov_preview.caption_var.get())
        self.assertEqual(a.pov_preview.asset["pixels"], a.draft_asset["pixels"])
        a.pov_text.set(" ")
        self.pump(lambda: not a._draft_pending)
        self.assertIsNone(a.pov_preview.asset)
        self.assertIn("字符", a.pov_status.get())
        self.assertTrue(a.pov_add_button.instate(("disabled",)))
        a.pov_direction.set("杖竖直，向右挥")
        a.pov_text.set("Hello")
        self.pump(lambda: a.draft_asset is not None)
        self.assertFalse(self.directory.exists())
        draft = deepcopy(a.draft_asset)
        a.pov_add_button.invoke()
        self.assertEqual(pov.load_library(a._pov_path())["assets"][-1], draft)
        self.assertIsNone(a.draft_asset)
        self.assertFalse(self.device.writes or self.deployments)

    def test_binding_preview_matches_hash_brightness_and_direction_or_reports_missing(self):
        a = self.app
        self.show_page("手势与效果")
        self.read_bindings()
        a.binding_light.set("光绘")
        a._effect_changed()
        a.effect_values["asset_id"].set("Nox · builtin.nox")
        a._pov_binding_changed()
        preview = a.binding_pov_preview
        self.pump(lambda: preview.asset and preview.asset["name"] == "Nox")
        self.assertEqual(preview.brightness,64)
        a.effect_values["brightness"].set("80")
        a.reverse_button.invoke()
        self.pump(lambda: preview.reverse and preview.brightness == 204)
        self.assertIn("从右向左",preview.caption_var.get())
        for size in ("1150x850","1440x980"):
            self.root.geometry(size+"+10000+10000")
            self.root.update()
            self.assert_visible(preview.final_canvas, preview.motion_canvas, preview.play_button,
                                a.preview_device, a.reverse_button, a.binding_guide,*a.trigger_buttons)
        a._device_pov_assets[-1]["sha256"] = "0"*64
        a._pov_binding_changed()
        self.pump(lambda:"没有匹配" in a.binding_preview_status.get())
        self.assertIsNone(preview.asset)
        self.assertFalse(preview.final_canvas.find_withtag("final_image"))
        self.assertFalse(self.device.writes or self.deployments)

    def test_color_template_uses_all_thirteen_once_and_keeps_device_preview_exact(self):
        old=pov.mono_library()
        self.device.pov_catalog=lambda:dict(assets=[{k:v for k,v in a.items() if k!='pixels'} for a in old['assets']])
        self.show_page("手势与效果")
        self.read_bindings()
        with patch.object(messagebox, "askyesno", return_value=True):
            self.app.color_bindings_button.invoke()
        self.root.update()
        rows=self.app._bindings['bindings']
        self.assertTrue(all(row["enabled"] and row['function']==dict(type='none',parameter='') for row in rows))
        self.assertEqual([r['light']['params'].get('asset_id',r['light']['type']) for r in rows],
          ['patronus','builtin.lumos','builtin.nox','stupefy','incendio','accio','expelliarmus',
           'builtin.rainbow','lumos','hogwarts','builtin.star','protego','builtin.muggleswand'])
        self.app.binding_tree.selection_set("2")
        preview=self.app.binding_pov_preview
        self.pump(lambda: preview.asset is not None and preview.asset["name"]=="Nox")
        self.assertEqual(preview.asset['sha256'],old['assets'][4]['sha256'])
        self.assertNotEqual(preview.asset['sha256'],self.app.pov_preview.asset['sha256'])
        self.assertIn("原白色版",self.app.binding_preview_status.get())
        self.assertEqual(self.device.writes,[])
        self.assertEqual(self.device.current_bindings,bindings())

    def test_custom_pixels_require_the_installed_id_and_hash_even_with_matching_names(self):
        find = self.app._find_preview_asset
        original = pov.make_text_asset("F12", name="Nox")
        copy = pov.make_text_asset("XYZ", name="Nox")
        local = pov.add_asset(pov.builtin_library(), copy)
        backup = self.directory/".gesture-trainer/deployments/one/pov-library.json"
        pov.save_library(backup, pov.add_asset(pov.builtin_library(), original))
        args = (pov, local, [self.directory])
        self.assertEqual(find(*args, original["id"], original["sha256"]), original)
        self.assertIsNone(find(*args, copy["id"], original["sha256"]))
        local["assets"][-1]["pixels"][0][0][0] ^= 1
        self.assertIsNone(find(*args, copy["id"], copy["sha256"]))

    def test_slow_draft_cannot_replace_later_library_selection(self):
        a = self.app
        self.show_page("灯光与光绘", 1)
        entered, release, delivered = threading.Event(), threading.Event(), threading.Event()
        make, send = pov.make_text_asset, a._queue_device_event
        def delayed(*args, **kwargs):
            entered.set()
            release.wait(5)
            return make(*args, **kwargs)
        def relay(kind, **kwargs):
            send(kind, **kwargs)
            if kind == "pov_draft":
                delivered.set()
        with patch.object(pov, "make_text_asset", delayed), patch.object(a, "_queue_device_event", relay):
            a.pov_text.set("ABC")
            self.pump(entered.is_set)
            a.pov_list.selection_set(3)
            a.pov_list.event_generate("<<ListboxSelect>>")
            self.root.update()
            release.set()
            self.pump(lambda: delivered.is_set() and a._device_events.empty())
        self.assertEqual(a.pov_preview.asset["name"], "Lumos")
        self.assertIsNone(a.draft_asset)
        self.assertTrue(a.pov_add_button.instate(("disabled",)))
        self.assertFalse(self.directory.exists())


    def discovered(self, wand, revision=None):
        summary = dict(mode="normal", web=True, tcp=True, control=True, capture=True, details="checked",
                       capabilities=dict(device_id=wand.device_id), capability_status="supported")
        return discovery.Checked(wand, summary, dict(state=state(),settings=settings()), revision)


    def test_find_multiple_never_preselects_even_remembered_and_rechecks_choice(self):
        a = self.app
        self.show_page("手势训练")
        first = discovery.Wand("192.0.2.3","a-010203.local","123456abcdef")
        second = discovery.Wand("192.0.2.5","b-112233.local","abcdef123456")
        discovery.remember(first,a._history_path)
        with patch.object(discovery,"discover",return_value=discovery.SearchResult((first,second))), \
             patch.object(discovery,"verify",side_effect=discovery.DiscoveryError("身份已变化")) as verify:
            previous=a.host.get()
            a.find_button.invoke()
            f=a._finder
            self.pump(lambda:f.table.winfo_ismapped())
            self.assertFalse(f.listing.selection())
            self.assertTrue(f.connect_button.instate(("disabled",)))
            verify.assert_not_called()
            f.listing.selection_set("1")
            self.root.update()
            self.assertIn(second.device_id,f.identity.cget("text"))
            f.connect_button.invoke()
            self.pump(lambda:f.manual_button.winfo_ismapped())
            self.assertEqual(verify.call_args.args[0],second)
            self.assertEqual(a.host.get(),previous)
            self.assertEqual(discovery.load_last(a._history_path).device_id,first.device_id)
            f.cancel_button.invoke()
            self.assertIsNone(a._finder)

    def test_find_cancel_ignores_late_result_and_does_not_stop_logging(self):
        self.show_page("手势训练")
        a=self.app
        pending,worker_done=threading.Event(),threading.Event()
        def slow(stop,*args,**kwargs):
            pending.set()
            stop.wait(3)
            worker_done.set()
            return discovery.SearchResult((discovery.Wand("192.0.2.5",device_id="abcdef123456"),))
        old=a.host.get()
        with patch.object(discovery,"discover",side_effect=slow) as search, patch.object(discovery,"verify") as verify:
            a.find_button.invoke()
            self.pump(pending.is_set)
            a.find_button.invoke()
            self.assertFalse(a._log_cancel.is_set())
            a._finder.cancel_button.invoke()
            self.pump(worker_done.is_set)
            self.assertFalse(a._log_cancel.is_set())
            self.assertEqual(old,a.host.get())
            self.assertFalse(a._history_path.exists())
            search.assert_called_once()
            verify.assert_not_called()









    def test_none_none_and_disabled_are_separate_and_full_save_keeps_ids(self):
        self.read_bindings()
        self.app.binding_function.set("无功能")
        self.app.binding_light.set("无灯效")
        self.app.binding_enabled.set(True)
        row=self.app._bindings["bindings"][0]
        self.assertTrue(row["enabled"])
        self.assertEqual(row["function"]["type"],"none")
        with patch.object(self.app, "report", return_value=True):
            self.app._save_bindings()
        self.pump(lambda:not self.app._device_job_active)
        payload=self.device.writes[-1]
        self.assertEqual([r["id"] for r in payload["bindings"]],list(range(13)))
        self.assertEqual(payload["expected_revision"],8)
        self.assertFalse(self.app.draft.edits)
        self.assertEqual(self.app._bindings["revision"],9)

    def test_pov_choice_uses_installed_assets_and_name_brightness(self):
        self.read_bindings()
        self.app.binding_light.set("光绘");self.app._effect_changed()
        self.app.effect_values["asset_id"].set("Nox · builtin.nox")
        self.app._pov_binding_changed()
        self.assertEqual(self.app._editor_params("pov")["brightness"],64)
        self.app.effect_values["asset_id"].set("custom.not-installed")
        with self.assertRaisesRegex(ValueError,"重新选择"):
            self.app._editor_params("pov")

    def test_local_theme_copy_does_not_link_rows_and_pov_upload_is_explicit(self):
        self.read_bindings()
        self.app.theme_list.selection_clear(0,"end");self.app.theme_list.selection_set(0);self.app._theme_selected()
        with patch.object(simpledialog,"askstring",return_value="我的亮光"):
            self.app._save_theme()
        self.assertTrue(self.app._presets_path().is_file())
        self.assertEqual(self.device.writes,[])
        self.app.binding_preset.set("9. 我的亮光");self.app._binding_preset_changed()
        saved=deepcopy(self.app._bindings["bindings"][0]["light"]["params"])
        self.app._personal_presets[0]["params"]["colors"][0]="#001122"
        self.assertEqual(self.app._bindings["bindings"][0]["light"]["params"],saved)
        self.app._copy_pov()
        self.assertEqual(len(self.app._pov_library["assets"]),5)
        self.assertFalse(self.app._pov_path().exists())
        self.app.pov_add_button.invoke()
        self.assertEqual(len(self.app._pov_library["assets"]),6)
        self.assertEqual(self.deployments,[])
        self.app._upload_pov()
        self.pump(lambda: self.app.page_name.get() == "模型与固件")
        self.assertEqual(self.app.page_name.get(), "模型与固件")
        self.assertIsNone(self.app.busy)



    def test_ota_invalidates_cached_device_state_until_readback(self):
        self.read()
        self.assertTrue(self.app._control_available)
        self.app._emit("critical",active=True)
        self.pump(lambda:not self.app._control_available)
        self.assertIsNone(self.app._device_state)
        self.assertTrue(self.app.recognition_switch.instate(("disabled",)))
        self.app._emit("critical",active=False)
