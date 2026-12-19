"""Run the actual LED engine and illumination APP with a host queue/clock."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "2.Firmware/MugglesWand-src/src"

STUBS = {
    "Arduino.h": r'''#pragma once
#include <cstdint>
#include <cstring>
#include <mutex>
#include <deque>
#include <vector>
using SemaphoreHandle_t=std::recursive_mutex*;
using TaskHandle_t=void*;
using TickType_t=uint32_t;
constexpr int portMAX_DELAY=0,pdTRUE=1,pdPASS=1,INPUT=0,OUTPUT=1;
inline uint32_t now_ms=0;
inline uint32_t millis(){return now_ms;}
inline unsigned random16(unsigned){return 1000;}
inline unsigned random8(unsigned,unsigned){return 255;}
inline void pinMode(int,int){} inline void digitalWrite(int,int){}
inline SemaphoreHandle_t xSemaphoreCreateMutex(){return new std::recursive_mutex;}
inline void xSemaphoreTake(SemaphoreHandle_t m,int){m->lock();}
inline void xSemaphoreGive(SemaphoreHandle_t m){m->unlock();}
struct Queue {size_t size,capacity; std::deque<std::vector<uint8_t>> entries;};
using QueueHandle_t=Queue*;
inline QueueHandle_t xQueueCreate(size_t n,size_t size){return new Queue{size,n,{}};}
inline int xQueueSend(QueueHandle_t q,const void*p,int){if(q->entries.size()>=q->capacity)return 0;auto*b=(const uint8_t*)p;q->entries.emplace_back(b,b+q->size);return 1;}
inline int xQueueReceive(QueueHandle_t q,void*p,int){if(q->entries.empty())return 0;memcpy(p,q->entries.front().data(),q->size);q->entries.pop_front();return 1;}
inline void vQueueDelete(QueueHandle_t q){delete q;}
inline TickType_t xTaskGetTickCount(){return now_ms;}
inline TickType_t pdMS_TO_TICKS(unsigned n){return n;}
struct FrameComplete{};
inline void vTaskDelayUntil(TickType_t*,TickType_t){throw FrameComplete{};}
inline void vTaskDelete(TaskHandle_t){}
inline void xTaskCreatePinnedToCore(void(*)(void*),const char*,int,void*,int,TaskHandle_t*out,int){if(out)*out=(void*)1;}
''',
    "FastLED.h": r'''#pragma once
#include <cstdint>
struct CRGB {
 enum {Black=0,White=0xFFFFFF,Blue=0x0000FF,Red=0xFF0000,Purple=0x800080,Green=0x008000};
 uint8_t r,g,b;
 CRGB(uint32_t c=0):r(c>>16),g(c>>8),b(c){}
 CRGB(uint8_t red,uint8_t green,uint8_t blue):r(red),g(green),b(blue){}
 void nscale8(uint8_t scale){r=unsigned(r)*scale/255;g=unsigned(g)*scale/255;b=unsigned(b)*scale/255;}
 CRGB&operator+=(const CRGB&c){r=unsigned(r)+c.r>255?255:r+c.r;g=unsigned(g)+c.g>255?255:g+c.g;b=unsigned(b)+c.b>255?255:b+c.b;return *this;}
};
inline uint8_t scale8(uint8_t a,uint8_t b){return unsigned(a)*b/255;}
inline void fill_solid(CRGB*p,unsigned n,CRGB c){for(unsigned i=0;i<n;++i)p[i]=c;}
struct WS2812{};constexpr int GRB=0;
struct FastLEDClass {
 template<class T,int PIN,int ORDER>void addLeds(CRGB*,unsigned){}
 void setBrightness(unsigned){}void clear(){}void show(){}
};inline FastLEDClass FastLED;
''',
    "Config.h": "#pragma once\n#define WS2812_LED_COUNT 41\n#define PIN_WS2812 1\n#define PIN_WS2812_EN 2\n",
    "Service/DualPrint.h": "#pragma once\n",
    "freertos/FreeRTOS.h": '#pragma once\n#include "Arduino.h"\n',
    "freertos/task.h": '#pragma once\n#include "Arduino.h"\n',
    "freertos/queue.h": '#pragma once\n#include "Arduino.h"\n',
}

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
