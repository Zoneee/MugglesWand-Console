from copy import deepcopy
import json
from pathlib import Path
import sys
import shutil
import subprocess
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from effects import (combination, edit_binding, validate_bindings, save_presets, load_presets,
                     brightness_percent, brightness_wire, default_params, render_effect)


def bindings():
    return {"schema_version": 2, "revision": 8, "bindings": [
        {"id": i, "enabled": True, "function": {"type": "ha", "parameter": f"wand_{i}"},
         "light": {"type": "none", "params": {}}} for i in range(13)]}


def params():
    return dict(colors=["#ff0000"], brightness=64, duration_ms=1000, period_ms=1000,
                start_led=1, end_led=40, tail=10, direction="forward")


class EffectsTests(unittest.TestCase):
    def test_function_and_light_selections_form_all_four_combinations_directly(self):
        original = bindings()
        selected = [
            ("none", "none", "无功能和灯光"),
            ("ha", "none", "仅功能"),
            ("none", "lumos", "仅灯效"),
            ("ha", "lumos", "功能与灯效"),
        ]
        for function, light, expected in selected:
            with self.subTest(function=function, light=light):
                row = edit_binding(original, 6, function, "wand_6" if function == "ha" else "stale",
                                   light, params() if light != "none" else {"stale": True})["bindings"][6]
                self.assertTrue(row["enabled"])
                self.assertEqual(combination(row), expected)
                self.assertEqual(row["function"]["parameter"], "wand_6" if function == "ha" else "")
                self.assertEqual(row["light"]["params"], params() if light != "none" else {})

    def test_enabled_none_none_is_independent_and_retains_other_twelve(self):
        original = bindings()
        result = edit_binding(original, 5, "none", "", "none", {})
        self.assertTrue(result["bindings"][5]["enabled"])
        self.assertEqual(combination(result["bindings"][5]), "无功能和灯光")
        self.assertEqual(result["bindings"][:5]+result["bindings"][6:], original["bindings"][:5]+original["bindings"][6:])
        self.assertEqual(original["bindings"][5]["function"]["type"], "ha")

    def test_disable_preserves_configuration_and_reenable(self):
        original = bindings()
        off = edit_binding(original, 0, "ha", "wand_0", "none", {}, enabled=False)
        self.assertEqual(off["bindings"][0]["function"], original["bindings"][0]["function"])
        self.assertEqual(combination(off["bindings"][0]), "仅功能")
        on = edit_binding(off, 0, "ha", "wand_0", "none", {}, enabled=True)
        self.assertEqual(on, original)

    def test_all_disabled_and_motion_mode_conflict_are_rejected(self):
        original = bindings()
        for row in original["bindings"][1:]:
            row["enabled"] = False
        with self.assertRaisesRegex(ValueError, "至少"):
            edit_binding(original, 0, "ha", "wand_0", "none", {}, enabled=False)
        with self.assertRaisesRegex(ValueError, "光绘"):
            edit_binding(bindings(), 1, "ble_mouse", "", "pov", {"asset_id": "builtin.nox", "brightness": 64, "reverse": False})

    def test_preset_store_and_binding_copies_are_not_live_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"presets.json"
            saved = {"id": "mine", "name": "我的火焰", "type": "incendio", "params": params()}
            save_presets(path, [saved])
            restored = load_presets(path)
            edited = edit_binding(bindings(), 3, "none", "", "incendio", restored[0]["params"])
            restored[0]["params"]["colors"][0] = "#00ff00"
            self.assertEqual(edited["bindings"][3]["light"]["params"]["colors"], ["#ff0000"])
            self.assertEqual(load_presets(path)[0]["params"]["colors"], ["#ff0000"])
            self.assertEqual(len(list(Path(tmp).iterdir())), 1)

    def test_bad_ids_do_not_shift_user_gesture_numbers(self):
        original = bindings()
        original["bindings"][0]["id"] = 13
        with self.assertRaises(ValueError):
            validate_bindings(original)

    def test_percent_display_preserves_all_existing_wire_brightness_values(self):
        self.assertEqual(brightness_percent(64), "25")
        for value in range(256):
            self.assertEqual(brightness_wire(brightness_percent(value)), value)

    def test_preview_matches_actual_portable_firmware_renderer(self):
        compiler = shutil.which("g++")
        if compiler is None:
            self.skipTest("g++ 不可用；无法运行固件渲染器共享向量")
        source = Path(__file__).resolve().parents[3]/"2.Firmware/MugglesWand-src/src/APP"
        harness = '''#include "LightEffects.h"
#include <iostream>
int main(){ unsigned times[]={0,20,61,180,333,512,599,899,999,1199,1799,2399,3599,3999,8000};
for(int k=1;k<=8;++k){ auto e=light_effect_defaults(static_cast<LightKind>(k));
for(unsigned t:times){LightPixel p[41]; light_effect_render(e,t,p,41,1);
std::cout<<light_effect_id(e.kind)<<" "<<t;
for(auto c:p) std::cout<<" "<<int(c.r)<<","<<int(c.g)<<","<<int(c.b);
std::cout<<"\\n";}}}
'''
        with tempfile.TemporaryDirectory() as folder:
            folder=Path(folder); cpp=folder/"preview.cpp"; binary=folder/"preview"
            cpp.write_text(harness)
            subprocess.run([compiler,"-std=c++11","-I",str(source),str(cpp),str(source/"LightEffects.cpp"),"-o",str(binary)],check=True,capture_output=True)
            rows=subprocess.run([str(binary)],check=True,capture_output=True,text=True).stdout.splitlines()
        self.assertEqual(len(rows),8*15)
        for row in rows:
            kind,elapsed,*pixels=row.split()
            firmware=[tuple(map(int,p.split(","))) for p in pixels]
            preview=render_effect(kind,default_params(kind),int(elapsed))
            # C++ rounds float32; the desktop uses double precision, at most one level differs.
            self.assertLessEqual(max(abs(a-b) for px,py in zip(firmware,preview) for a,b in zip(px,py)),1,(kind,elapsed))


if __name__ == "__main__":
    unittest.main()
