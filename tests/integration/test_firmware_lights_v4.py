"""Run the actual LED engine and illumination APP with a host queue/clock."""
from tests.fixtures.firmware_stubs import LIGHTS as STUBS
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "2.Firmware/MugglesWand-src/src"

HARNESS = r'''
#include <cassert>
#include <iostream>
#include "HAL/HAL_WS2812.cpp"
#include "APP/APP_Lumos.cpp"
#include "APP/LightEffects.cpp"
#include "APP/APP_LightRuntime.cpp"
#include "HAL/WS2812_Animation/AnimPOV.hpp"
bool APP_POV_in_mode(){return false;}
void APP_POV_mode_exit(){}
bool APP_POV_start(const char*,uint8_t,bool){return true;}
int destroyed=0;
class TestLayer:public AnimationBase {
 uint32_t color;int index;bool once;
public:
 TestLayer(uint32_t c,int i,bool one=false):color(c),index(i),once(one){}
 ~TestLayer()override{++destroyed;}
 void update(CRGB*p,uint16_t n)override{if(index<0)fill_solid(p,n,CRGB(color));else p[index]=CRGB(color);if(once)_isFinished=true;}
};
void frame(){try{ws2812_task(nullptr);}catch(FrameComplete&){now_ms+=10;}}
bool color(int i,uint32_t c){return leds[i].r==((c>>16)&255)&&leds[i].g==((c>>8)&255)&&leds[i].b==(c&255);}
int main(){
 HAL::ws2812_init();HAL::ws2812_set_overlay(new TestLayer(CRGB::Green,0));
 APP_Lumos_trigger(CRGB::White);frame();assert(color(40,CRGB::White)&&color(0,CRGB::Green));
 APP_Lumos_mode_indicator(CRGB::Blue);frame();assert(color(40,CRGB::Blue)&&color(0,CRGB::Green));
 APP_Lumos_trigger(CRGB::White);frame();assert(color(40,CRGB::Blue));
 APP_Lumos_clear_mode_indicator();frame();assert(color(40,CRGB::Black));
 APP_Lumos_trigger(CRGB::White);APP_Lumos_mode_indicator(CRGB::Red);frame();assert(color(40,CRGB::Red));
 APP_Lumos_clear_mode_indicator();frame();assert(color(40,CRGB::White));
 APP_Lumos_mode_indicator(CRGB::Red);HAL::ws2812_start_fx(new TestLayer(0x123456,40));
 APP_light_stop_transient();frame();assert(color(40,CRGB::White)&&color(0,CRGB::Green));
 HAL::ws2812_start_fx(new TestLayer(0x123456,40,true));frame();assert(color(40,0x123456));frame();assert(color(40,CRGB::White));
 APP_Lumos_mode_indicator(CRGB::Purple);frame();
 CRGB pattern[2][41];for(int i=0;i<41;++i){pattern[0][i]=CRGB(255,0,0);pattern[1][i]=CRGB(0,0,255);}
 POVPatternInfo info={"test",&pattern[0][0],2,41};
 HAL::ws2812_set_background(new TestLayer(CRGB::White,-1));
 HAL::ws2812_start_exclusive(new AnimPOV(&info,true,64));frame();
 for(int i=0;i<41;++i)assert(color(i,0x000040));
 frame();for(int i=0;i<41;++i)assert(color(i,0x400000));
 frame();assert(color(40,CRGB::Purple)&&color(0,CRGB::Green));
 APP_light_execute(light_effect_defaults(LightKind::LightsOff));frame();assert(color(40,CRGB::Purple));
 HAL::ws2812_set_background(nullptr);APP_Lumos_clear_mode_indicator();frame();assert(color(40,CRGB::Black));
 auto limit=layer_queue->capacity;layer_queue->capacity=0;
 assert(!APP_light_execute(light_effect_defaults(LightKind::Stupefy)));
 assert(!APP_light_execute(light_effect_defaults(LightKind::IlluminationToggle)));
 layer_queue->capacity=limit;
 int before=destroyed;HAL::ws2812_start_fx(new TestLayer(1,1));HAL::ws2812_start_fx(new TestLayer(2,2));HAL::ws2812_stop();
 assert(destroyed==before+3); // queued animations plus retained status overlay
 assert(!bg_layer&&!fx_layer&&!overlay_layer&&!illumination_layer&&!mode_layer&&!exclusive_layer);
 std::cout<<"PASS actual engine: user shadow, mode priority, finite FX restore, POV exclusive/reverse/brightness, queued cleanup\n";
}
'''

class FirmwareLightsV4Tests(unittest.TestCase):
    def test_actual_engine_layer_priority_restoration_and_pov(self):
        compiler = shutil.which("g++")
        if not compiler:
            self.skipTest("Host C++ compiler unavailable")
        with tempfile.TemporaryDirectory(prefix="wand-lights-v4-") as directory:
            work = Path(directory)
            for name, content in STUBS.items():
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            (work / "runner.cpp").write_text(HARNESS)
            binary = work / "runner"
            result = subprocess.run([compiler, "-std=c++17", "-Wall", "-Wextra", "-Werror",
                                     "-I", str(work), "-I", str(SOURCE), str(work / "runner.cpp"),
                                     "-o", str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

if __name__ == "__main__":
    unittest.main()
