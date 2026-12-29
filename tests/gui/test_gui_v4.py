"""Actual hidden Tk, local stores and explicit fake devices. No wand traffic."""
from copy import deepcopy
import gc
from pathlib import Path
import sys
import tempfile
import hashlib
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch


from console.ui.pages import training as gui_v3
from console.training import training_recipe
from tests.unit.test_training_recipe_v3 import defaults
from console.ui.pages import workspace as gui_v4
from console.device import wand_discovery as discovery
from console.ui.pages import capture as main
from console.firmware import deployment
from console.bindings import pov_library as pov
from console.device.device_client import DeviceError, UnsupportedDevice
from console.bindings.effects import LIGHTS, default_params, editable_params
from tests.unit.test_effects import bindings
from tests.unit.test_device_client import state, settings
from tests.unit.test_network_diagnostics import network, history


class FakeDevice:
    def __init__(self):
        self.current_settings = settings()
        self.current_state = state()
        self.current_bindings = bindings()
        self.writes=[]
        self.block = None
        self.failure = None
    def settings(self):
        if self.block: self.block.wait(3)
        if self.failure: raise self.failure
        return deepcopy(self.current_settings)
    def state(self):
        return deepcopy(self.current_state)
    def set_settings(self, recognition, debug, revision):
        self.writes.append((recognition,debug,revision))
        if self.failure: raise self.failure
        self.current_settings = settings(revision+1, recognition)
        self.current_settings["debug_enabled"] = debug
        self.current_state = state(revision+1, recognition)
        self.current_state["debug_enabled"] = debug
        return {"settings":self.settings(),"state":self.state()}
    def bindings(self):
        return deepcopy(self.current_bindings)
    def network_status(self):
        return dict(network(), wifi_password="not-for-export")
    def network_events(self, status, after):
        return [dict(e, secret="not-for-export") for e in history() if e["seq"]>after]
    def request(self, method, path):
        if (method,path) != ("GET","/api/capabilities"):
            raise AssertionError((method,path))
        return dict(device_id=network()["device_id"],capture_port=8081,token="not-for-export")
    def effects(self):
        return {"schema_version":1,"effects":[{"type":kind,"defaults":default_params(kind),"editable_params":editable_params(kind)} for kind in gui_v4.THEME_IDS]+[{"type":"none","defaults":{}},{"type":"pov","defaults":{"asset_id":"builtin.muggleswand","brightness":255,"reverse":False}}]}
    def pov_catalog(self):
        library=pov.builtin_library()
        return {"schema_version":1,"pov_library_sha256":library["pov_library_sha256"],
                "assets":[{key:asset[key] for key in ("id","name","brightness","sha256","direction","rows","width")} for asset in library["assets"]]}
    def save_binding(self, payload):
        self.writes.append(deepcopy(payload))
        self.current_bindings = {"schema_version":2,"revision":payload["expected_revision"]+1,"bindings":deepcopy(payload["bindings"])}
        return self.bindings()


class GuiV4Tests(unittest.TestCase):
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
        self.device=FakeDevice()
        self.deployments=[]
        def deploy(*args,**kwargs):
            self.deployments.append((args,kwargs))
            return {"uploaded":True,"reconnected":False}
        with patch.object(main,"DEFAULT_DATA_DIR",self.directory),patch.object(gui_v3,"DEFAULT_DIRECTORY",self.directory):
            self.app=gui_v4.GestureApp(self.root,client_factory=lambda _host:self.device,deploy_callback=deploy,
                                       history_path=self.directory.parent/"last-wand.json")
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
        self.app._read_device();self.pump(lambda:not self.app._v4_busy)
    def read_bindings(self):
        self.app._read_bindings();self.pump(lambda:not self.app._v4_busy)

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
        from tests.integration.test_runtime43 import Simulated
        sim=Simulated()
        sim.count=3
        self.device.request=sim.request
        self.show_page("手势效果")
        self.read_bindings()
        a=self.app
        self.pump(lambda:len(a.runtime.feed.rows)==3)
        for size in ("1150x850","1440x980"):
            self.root.geometry(size+"+10000+10000")
            self.root.update()
            self.assert_visible(a.stop_effect,a.preview_device,*a.trigger_buttons)
        self.assertFalse(sim.actions)
        for i,button in enumerate(a.trigger_buttons):
            button.invoke()
            button.invoke()
            self.pump(lambda:not a._v4_busy)
            self.assertEqual(len(sim.actions),i+1)
            self.assertEqual(sim.actions[-1][1]["gesture"],i)
            self.assertNotIn("binding",sim.actions[-1][1])
        a.binding_parameter.set("new_event")
        a.preview_device.invoke()
        self.pump(lambda:not a._v4_busy)
        self.assertEqual(sim.actions[-1][0],"/api/gestures/preview")
        self.assertEqual(sim.actions[-1][1]["binding"]["function"]["parameter"],"new_event")
        self.assertEqual(a._bindings["bindings"][0]["function"]["parameter"],"wand_0")
        self.assertFalse(self.device.writes)
        self.show_page("运行日志")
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
        self.pump(lambda:not a._v4_busy)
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
        self.read_bindings()
        self.assertTrue(self.app.preview_device.instate(["disabled"]))
        self.assertIn("4.3",self.app.runtime.summary.get())
        self.app._perform("trigger",0)
        self.assertFalse(self.device.writes)

    def test_all_themes_autoplay_on_both_pages_with_visible_pixels_and_no_writes(self):
        a = self.app
        self.show_page("灯光光绘", 0)
        for binding, preview in ((False, a.theme_preview), (True, a.binding_theme)):
            if binding:
                self.show_page("手势效果")
                self.read_bindings()
            for index, kind in enumerate(gui_v4.THEME_IDS):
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
                                        a.binding_apply_button if binding else a.theme_save_button)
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
            self.show_page("采集训练")
            self.assertIsNone(preview.timer)
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.device.writes or self.deployments)

    def test_names_preview_both_sizes_pause_on_leave_and_calibration_is_local(self):
        a = self.app
        self.show_page("灯光光绘", 1)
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
        calibration = next(w for w in dialog.winfo_children() if isinstance(w, gui_v4.PovPreview))
        self.assertTrue(calibration.final_canvas.find_withtag("final_image"))
        self.assertEqual(calibration.asset["source"]["text"], "F12")
        dialog.destroy()
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.device.writes or self.deployments)

    def test_draft_validation_and_explicit_save_use_latest_text_and_options(self):
        a = self.app
        self.show_page("灯光光绘", 1)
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
        self.assertEqual(pov.load_library(self.directory/".gesture-trainer/pov-library.json")["assets"][-1], draft)
        self.assertIsNone(a.draft_asset)
        self.assertFalse(self.device.writes or self.deployments)

    def test_binding_preview_matches_hash_brightness_and_direction_or_reports_missing(self):
        a = self.app
        self.show_page("手势效果")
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
                                a.binding_apply_button, a.reverse_button, a.binding_guide,*a.trigger_buttons)
        a._device_pov_assets[-1]["sha256"] = "0"*64
        a._pov_binding_changed()
        self.pump(lambda:"没有匹配" in a.binding_preview_status.get())
        self.assertIsNone(preview.asset)
        self.assertFalse(preview.final_canvas.find_withtag("final_image"))
        self.assertFalse(self.device.writes or self.deployments)

    def test_color_template_uses_all_thirteen_once_and_keeps_device_preview_exact(self):
        old=pov.mono_library()
        self.device.pov_catalog=lambda:dict(assets=[{k:v for k,v in a.items() if k!='pixels'} for a in old['assets']])
        self.show_page("手势效果")
        self.read_bindings()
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
        self.show_page("灯光光绘", 1)
        entered, release, delivered = threading.Event(), threading.Event(), threading.Event()
        make, send = pov.make_text_asset, a._put_v4
        def delayed(*args, **kwargs):
            entered.set()
            release.wait(5)
            return make(*args, **kwargs)
        def relay(kind, **kwargs):
            send(kind, **kwargs)
            if kind == "pov_draft":
                delivered.set()
        with patch.object(pov, "make_text_asset", delayed), patch.object(a, "_put_v4", relay):
            a.pov_text.set("ABC")
            self.pump(entered.is_set)
            a.pov_list.selection_set(3)
            a.pov_list.event_generate("<<ListboxSelect>>")
            self.root.update()
            release.set()
            self.pump(lambda: delivered.is_set() and a._v4_queue.empty())
        self.assertEqual(a.pov_preview.asset["name"], "Lumos")
        self.assertIsNone(a.draft_asset)
        self.assertTrue(a.pov_add_button.instate(("disabled",)))
        self.assertFalse(self.directory.exists())

    def test_five_pages_preserve_capture_and_start_without_writing_device(self):
        self.assertEqual(self.root.title(), "魔杖工具 · 4.3")
        self.assertEqual(self.app.heading_label.cget("text"), self.root.title())
        self.assertIn("手势效果", self.app.heading_hint.cget("text"))
        self.assertEqual(self.app.binding_tree["columns"], ("enabled", "function", "light", "trigger"))
        self.assertEqual([self.app.notebook.tab(tab,"text") for tab in self.app.notebook.tabs()], ["采集训练","手势效果","灯光光绘","魔杖配置","运行日志"])
        self.assertEqual(len(self.app.capture_buttons),13)
        self.assertEqual(self.device.writes,[])
        self.assertEqual(self.app.pov_list.size(),5)
        self.assertFalse(self.directory.exists())
        self.assertTrue(self.app.recognition_switch.instate(("disabled",)))

    def discovered(self, wand, revision=None):
        summary = dict(mode="normal", web=True, tcp=True, control=True, capture=True, details="checked",
                       capabilities=dict(device_id=wand.device_id), capability_status="supported")
        return discovery.Checked(wand, summary, dict(state=state(),settings=settings()), revision)

    def test_find_click_only_and_one_device_updates_both_pages(self):
        a = self.app
        wand = discovery.Wand("192.168.3.25","wand-caf123.local","abcdef123456","sta","personal",-64,2,3,4)
        with patch.object(discovery,"discover",return_value=discovery.SearchResult((wand,))) as search, \
             patch.object(discovery,"verify",return_value=self.discovered(wand)) as verify:
            self.show_page("采集训练")
            self.assert_visible(a.find_button,a.host_entry,a.check_button)
            self.show_page("魔杖配置")
            a.host.set("192.168.4.1")
            self.root.update()
            search.assert_not_called()
            self.assert_visible(a.config_find_button,a.config_host_entry,a.state_read_button)
            a.config_find_button.invoke()
            self.pump(lambda:a._finder is None)
            search.assert_called_once()
            verify.assert_called_once()
            self.assertEqual(a.config_host_entry.get(),wand.ip)
            self.assertEqual(a.host_entry.get(),wand.ip)
            self.assertEqual(a.capabilities["device_id"],wand.device_id)
            self.assertIn("个人模型",a.device_identity.get())
            self.assertIn("控制 ✓",a.connection.get())
            self.assertEqual(discovery.load_last(a._history_path).ip,wand.ip)
            self.assertEqual(self.device.writes,[])

    def test_find_multiple_never_preselects_even_remembered_and_rechecks_choice(self):
        a = self.app
        self.show_page("采集训练")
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
        self.show_page("采集训练")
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
            a.config_find_button.invoke()
            self.assertFalse(a._log_cancel.is_set())
            a._finder.cancel_button.invoke()
            self.pump(worker_done.is_set)
            self.assertFalse(a._log_cancel.is_set())
            self.assertEqual(old,a.host.get())
            self.assertFalse(a._history_path.exists())
            search.assert_called_once()
            verify.assert_not_called()

    def test_find_preserves_applied_and_unapplied_edits_on_ip_change_and_blocks_conflict(self):
        self.show_page("采集训练")
        self.read_bindings()
        a=self.app
        a.binding_parameter.set("edited")
        a._apply_binding()
        self.root.update()
        a.binding_parameter.set("still_typing")
        draft=deepcopy(a._bindings)
        for revision,blocked in [(8,False),(9,True),(None,True)]:
            wand=discovery.Wand("192.0.2."+str(4+(revision or 0)),device_id=a._binding_id)
            with patch.object(discovery,"discover",return_value=discovery.SearchResult((wand,))), \
                 patch.object(discovery,"verify",return_value=self.discovered(wand,revision)) as verify:
                a.find_button.invoke()
                self.pump(lambda:a._finder is None)
                self.assertTrue(verify.call_args.kwargs["check_revision"])
                self.assertEqual(a.host.get(),wand.ip)
                self.assertEqual(a._bindings,draft)
                self.assertEqual(a.binding_parameter.get(),"still_typing")
                self.assertTrue(a._binding_dirty)
                self.assertEqual(a.bindings_save_button.instate(("disabled",)),blocked)
        a._save_bindings()
        self.assertFalse(self.device.writes)

    def test_find_switch_requires_confirmation_for_unapplied_edit(self):
        self.show_page("采集训练")
        self.read_bindings()
        a=self.app
        a.binding_parameter.set("in_progress")
        previous=a.host.get()
        new=discovery.Wand("192.0.2.7",device_id="123456789abc")
        with patch.object(discovery,"discover",return_value=discovery.SearchResult((new,))), \
             patch.object(discovery,"verify",return_value=self.discovered(new)), \
             patch.object(gui_v4.messagebox,"askyesno",side_effect=[False,True]) as confirm:
            a.find_button.invoke()
            self.pump(lambda:a._finder is None)
            self.assertEqual(confirm.call_count,1)
            self.assertEqual(a.host.get(),previous)
            self.assertEqual(a.binding_parameter.get(),"in_progress")
            self.assertFalse(a._log_cancel.is_set())
            a.find_button.invoke()
            self.pump(lambda:a._finder is None)
            self.assertEqual(confirm.call_count,2)
            self.assertEqual(a.host.get(),new.ip)
            self.assertTrue(a._log_cancel.is_set())
            self.assertIsNone(a._bindings)
            self.assertEqual(a.binding_parameter.get(),"")
            self.assertFalse(self.device.writes)

    def test_find_no_results_manual_entry_and_ota_do_not_issue_normal_commands(self):
        self.show_page("魔杖配置")
        a=self.app
        before=a.host.get()
        with patch.object(discovery,"discover",return_value=discovery.SearchResult((),"Avahi 暂不可用")):
            a.config_find_button.invoke()
            f=a._finder
            self.pump(lambda: "Avahi" in f.detail.cget("text"))
            self.assertTrue(f.manual_button.winfo_ismapped())
            f.manual_button.invoke()
            self.assertEqual(a.host.get(),before)
            self.assertTrue(a.config_host_entry.selection_present())
        ota=discovery.Wand(discovery.AP_IP,device_id="123456789abc",mode="ota")
        with patch.object(discovery,"discover",return_value=discovery.SearchResult((ota,))), \
             patch.object(discovery,"probe",return_value=ota),patch.object(a,"_read_device") as read:
            a.config_find_button.invoke()
            self.pump(lambda:a._finder is None)
            self.assertEqual(a.connection_mode,"ota")
            self.assertIn("OTA",a.device_status.get())
            self.assertTrue(a.legacy_upgrade_button.instate(("disabled",)))
            self.assertIsNone(a.capabilities)
            read.assert_not_called()

    def test_find_buttons_are_locked_during_conflicting_operations(self):
        a=self.app
        with patch.object(discovery,"discover") as search:
            for field,value in (("busy","采集"),("busy","试练"),("busy","升级网络"),
                                ("critical",True),("_v4_busy",True),("_view_thread",object())):
                with patch.object(a,field,value):
                    a._refresh_v4()
                    for b in (a.find_button,a.config_find_button):
                        self.assertTrue(b.instate(("disabled",)))
                        b.invoke()
            search.assert_not_called()

    def test_find_reused_ip_stops_binding_and_settings_writes(self):
        self.read_bindings()
        a=self.app
        a.binding_parameter.set("edited")
        a._apply_binding()
        self.device.request=lambda *args: dict(device_id="ffffffffffff")
        a._save_bindings()
        self.pump(lambda:not a._v4_busy)
        self.assertEqual(self.device.writes,[])
        self.assertTrue(a._binding_dirty)
        self.assertIn("重新查找",a.device_status.get())
        self.read()
        a.recognition_switch.invoke()
        self.pump(lambda:not a._v4_busy)
        self.assertEqual(self.device.writes,[])
        self.assertIn("重新查找",a.device_status.get())

    def test_network_events_export_retains_boot_and_excludes_private_fields(self):
        self.show_page("魔杖配置")
        a=self.app
        panel=a.network_panel
        self.read()
        for size in ("1150x850","1440x980"):
            self.root.geometry(size+"+10000+10000")
            panel.history_button.invoke()
            self.pump(lambda:not a._v4_busy)
            self.assert_visible(panel.measure_button,panel.export_button,panel.tree)
            self.assertEqual(len(panel.tree.get_children()),4)
        self.assertIn("信标超时",panel.detail.cget("text"))
        self.device.network_status=lambda:dict(network("ap"),boot_id=43)
        panel.refresh_button.invoke()
        self.pump(lambda:not a._v4_busy)
        self.assertIn("家庭 Wi-Fi 已停用",panel.detail.cget("text"))
        self.assertFalse(panel.tree.get_children())
        path=self.directory.parent/"network.json"
        with patch.object(gui_v4.filedialog,"asksaveasfilename",return_value=str(path)):
            panel.export_button.invoke()
        content=path.read_text()
        self.assertNotIn("not-for-export",content)
        report=gui_v4.json.loads(content)
        self.assertEqual(report["capabilities"]["capture_port"],8081)
        self.assertEqual([e["boot_id"] for e in report["events"]],[42]*4)
        self.assertFalse(self.device.writes or self.deployments)

    def test_http_work_does_not_block_tk_and_setting_uses_readback(self):
        self.device.block=threading.Event()
        self.app._read_device()
        heartbeats=[];self.root.after(20,lambda:heartbeats.append(1))
        self.pump(lambda:bool(heartbeats))
        self.assertTrue(self.app._v4_busy)
        self.device.block.set();self.pump(lambda:not self.app._v4_busy)
        self.assertTrue(self.app.recognition_enabled.get())
        self.app.recognition_switch.invoke()
        self.pump(lambda:not self.app._v4_busy)
        self.assertEqual(self.device.writes,[(False,True,2)])
        self.assertFalse(self.app.recognition_enabled.get())
        self.assertIn("已停止",self.app.device_status.get())

    def test_legacy_failure_disables_v4_only_and_uncertain_write_is_not_retried(self):
        self.device.failure=UnsupportedDevice("需要第四版")
        self.read()
        self.assertFalse(self.app._v4_supported)
        self.assertTrue(self.app.train_button.instate(("!disabled",)))
        self.device.failure=None;self.read()
        self.device.failure=DeviceError("结果未知",status=409)
        self.app.recognition_switch.invoke();self.pump(lambda:not self.app._v4_busy)
        self.assertEqual(len(self.device.writes),1)
        self.assertTrue(self.app.recognition_switch.instate(("disabled",)))
        self.assertIn("结果未知",self.app.device_status.get())

    def test_none_none_and_disabled_are_separate_and_full_save_keeps_ids(self):
        self.read_bindings()
        self.app.binding_function.set("无功能")
        self.app.binding_light.set("无灯效")
        self.app.binding_enabled.set(True)
        self.app._apply_binding()
        row=self.app._bindings["bindings"][0]
        self.assertTrue(row["enabled"])
        self.assertEqual(row["function"]["type"],"none")
        self.app._save_bindings();self.pump(lambda:not self.app._v4_busy)
        payload=self.device.writes[-1]
        self.assertEqual([r["id"] for r in payload["bindings"]],list(range(13)))
        self.assertEqual(payload["expected_revision"],8)
        self.assertFalse(self.app._binding_dirty)
        self.assertEqual(self.app._bindings["revision"],9)

    def test_pov_choice_uses_installed_assets_and_name_brightness(self):
        self.read_bindings()
        self.app.binding_light.set("光绘");self.app._effect_changed()
        self.app.effect_values["asset_id"].set("Nox · builtin.nox")
        self.app._pov_binding_changed()
        self.assertEqual(self.app._editor_params("pov")["brightness"],64)
        self.app.effect_values["asset_id"].set("custom.not-installed")
        with self.assertRaisesRegex(ValueError,"已经安装"):
            self.app._editor_params("pov")

    def test_local_theme_copy_does_not_link_rows_and_pov_upload_is_explicit(self):
        self.read_bindings()
        self.app.theme_list.selection_clear(0,"end");self.app.theme_list.selection_set(0);self.app._theme_selected()
        with patch.object(gui_v4.simpledialog,"askstring",return_value="我的亮光"):
            self.app._save_theme()
        self.assertTrue(self.app._presets_path().is_file())
        self.assertEqual(self.device.writes,[])
        self.app.binding_preset.set("9. 我的亮光");self.app._binding_preset_changed()
        self.app._apply_binding()
        saved=deepcopy(self.app._bindings["bindings"][0]["light"]["params"])
        self.app._personal_presets[0]["params"]["colors"][0]="#001122"
        self.assertEqual(self.app._bindings["bindings"][0]["light"]["params"],saved)
        self.app._copy_pov()
        self.assertEqual(len(self.app._pov_library["assets"]),5)
        self.assertFalse((self.directory/".gesture-trainer/pov-library.json").exists())
        self.app.pov_add_button.invoke()
        self.assertEqual(len(self.app._pov_library["assets"]),6)
        self.assertEqual(self.deployments,[])
        self.app._upload_pov()
        self.assertEqual(self.app.busy,"光绘上传")
        self.pump(lambda:not self.app.busy)
        self.assertEqual(self.deployments[0][1]["action"],"pov")
        self.assertEqual(len(self.deployments[0][1]["pov_library"]["assets"]),6)

    def test_corrupt_bindings_require_explicit_recovery_not_normal_save(self):
        self.device.current_bindings["config_error"]="invalid_v2_record"
        self.read_bindings()
        self.assertTrue(self.app.bindings_save_button.instate(("disabled",)))
        self.assertTrue(self.app.bindings_reset_button.instate(("!disabled",)))
        with patch.object(gui_v4.messagebox,"askyesno",return_value=False):
            self.app._restore_bindings()
        self.assertEqual(self.device.writes,[])
        with patch.object(gui_v4.messagebox,"askyesno",return_value=True):
            self.app._restore_bindings();self.pump(lambda:not self.app._v4_busy)
        self.assertTrue(self.device.writes[-1]["reset"])

    def test_upload_rechecks_current_training_round_instead_of_cached_path(self):
        self.app.result_path = self.directory/"old-training-result.json"
        with patch.object(gui_v4,"current_model_v3",return_value=(None,"最新训练轮次失败，不能回退")):
            self.app._upload()
        self.assertEqual(self.deployments,[])
        self.assertIn("最新训练轮次失败",self.app.feedback.get())

    def test_ota_invalidates_cached_device_state_until_readback(self):
        self.read()
        self.assertTrue(self.app._v4_supported)
        self.app._emit("critical",active=True)
        self.pump(lambda:not self.app._v4_supported)
        self.assertIsNone(self.app._device_state)
        self.assertTrue(self.app.recognition_switch.instate(("disabled",)))
        self.app._emit("critical",active=False)

    def _manual_image(self):
        path = self.directory.parent/"manual-firmware.bin"
        image = bytearray(320)
        image[0:2] = bytes((0xe9,1))
        image[12:14] = (9).to_bytes(2,"little")
        image[28:32] = (256).to_bytes(4,"little")
        image[32:36] = (0xabcd5432).to_bytes(4,"little")
        path.write_bytes(image)
        return path

    def test_manual_ota_pins_normal_v4_device_and_current_content_identity(self):
        path = self._manual_image()
        caps = dict(device_control_version=4,device_id="aabbccddeeff",
                    model_bundle_sha256="b"*64,pov_library_sha256="c"*64)
        with patch.object(gui_v4.filedialog,"askopenfilename",return_value=str(path)), \
             patch.object(gui_v4.messagebox,"askyesno",return_value=True), \
             patch.object(deployment,"_root_mode",return_value="normal"), \
             patch.object(deployment,"get_capabilities",return_value=caps) as read, \
             patch.object(deployment,"upload_firmware",return_value={"uploaded":True,"reconnected":False}) as upload:
            self.app._raw_upload();self.pump(lambda:not self.app.busy)
        read.assert_called_once_with(self.app.host.get())
        self.assertEqual(upload.call_args.kwargs,dict(expected_device_id="aabbccddeeff",
            expected_model_bundle="b"*64,expected_pov_library="c"*64,
            expected_firmware_sha256=hashlib.sha256(path.read_bytes()).hexdigest()))

    def test_manual_ota_direct_address_skips_normal_capability_probe(self):
        path = self._manual_image()
        with patch.object(gui_v4.filedialog,"askopenfilename",return_value=str(path)), \
             patch.object(gui_v4.messagebox,"askyesno",return_value=True), \
             patch.object(deployment,"_root_mode",return_value="ota"), \
             patch.object(deployment,"get_capabilities") as read, \
             patch.object(deployment,"upload_firmware",return_value={"uploaded":True,"reconnected":False}) as upload:
            self.app._raw_upload();self.pump(lambda:not self.app.busy)
        read.assert_not_called()
        self.assertEqual(set(upload.call_args.kwargs),{"expected_firmware_sha256"})

    def test_manual_ota_legacy_identity_stays_manual_but_network_error_stops(self):
        path = self._manual_image()
        for response, should_upload in ((deployment.LegacyFirmwareError("old"),True),(OSError("offline"),False)):
            with self.subTest(response=type(response).__name__), \
                 patch.object(gui_v4.filedialog,"askopenfilename",return_value=str(path)), \
                 patch.object(gui_v4.messagebox,"askyesno",return_value=True), \
                 patch.object(deployment,"_root_mode",return_value="normal"), \
                 patch.object(deployment,"get_capabilities",side_effect=response), \
                 patch.object(deployment,"upload_firmware",return_value={"uploaded":True,"reconnected":False}) as upload:
                self.app._raw_upload();self.pump(lambda:not self.app.busy)
                if should_upload:
                    upload.assert_called_once()
                    self.assertEqual(set(upload.call_args.kwargs),{"expected_firmware_sha256"})
                else:
                    upload.assert_not_called()


if __name__=="__main__":unittest.main()
