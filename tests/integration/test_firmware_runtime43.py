"""Run the firmware HTTP routes and the single-sweep renderer without hardware."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.integration.test_firmware_lights_v4 import STUBS as LED
from tests.integration.test_device_control_firmware import STUBS as WEB

SRC = Path(__file__).resolve().parents[4] / "2.Firmware/MugglesWand-src/src"
JSON = SRC.parent / ".pio/libdeps/esp32-s3-fh4r2/ArduinoJson/src"


class FirmwareRuntime(unittest.TestCase):
    def run_source(self, stubs, program):
        with tempfile.TemporaryDirectory() as path:
            root=Path(path)
            for name,content in stubs.items():
                file=root/name
                file.parent.mkdir(exist_ok=True,parents=True)
                file.write_text(content)
            binary=root/"main"
            subprocess.run(["g++","-std=c++17","-I",str(root),"-I",str(SRC),"-I",str(SRC/"Service"),"-I",str(JSON),
                            "-x","c++","-","-o",str(binary)],input=program,text=True,check=True)
            subprocess.run([str(binary)],check=True,timeout=8)

    def test_real_pov_with_led_task_and_button(self):
        stubs=dict(LED)
        stubs["Service/EventBus.h"]=""
        stubs["Service/DualPrint.h"]= "#pragma once\nstruct { template<class...T>void printf(T...){} void println(const char*){} } DualSerial;"
        self.run_source(stubs,r"""
#include <cassert>
#define WAND_RUNTIME_HOST
#include "Service/RuntimeLog.h"
namespace rt {
    Trace current(){return {};}
    void log(const char*,const char*,Trace,Level,int32_t,int32_t,int32_t){}
    void layer(Layer,Trace,bool){}
    void dispatch(Trace){}
    void pov(Trace,const char*,uint32_t){}
    uint32_t next_id(){static uint32_t id=0;return ++id;}
}
#include "HAL/HAL_WS2812.cpp"
#include "APP/APP_Lumos.cpp"
#include "APP/APP_POV.cpp"
int mode=-1, exits=0;
bool device_control_mode_enter(int8_t m,void (*fn)()){mode=m;fn();return true;}
bool device_control_mode_execute(int8_t m,void (*fn)(void*),void *p){
    if(mode!=m)return false;
    fn(p);return true;
}
void device_control_mode_exit(int8_t){mode=-1;++exits;}
void frame(){try{ws2812_task(nullptr);}catch(FrameComplete&){now_ms+=10;}}
int main(){
    HAL::ws2812_init();
    assert(POV_ASSET_COUNT >= 5 && kPovAssets[4].pattern.rows == 128);
    assert(APP_POV_start(kPovAssets[4].id,64,false));
    APP_POV_on_imu_data(1,0);frame();assert(!exclusive_layer);
    for(int i=0;i<25;++i){
        APP_POV_on_imu_data(0,0);frame();
        assert(leds[40].r==128 && leds[40].b==128);
    }
    APP_POV_on_imu_data(.5f,0);
    for(int i=0;i<128;++i){
        APP_POV_on_imu_data(1,0);frame();
        assert(bool(exclusive_layer)==(i<127));
    }
    APP_POV_tick();frame();
    assert(exits==1 && !APP_POV_in_mode() && !mode_layer);
    for(int i=0;i<50;++i){APP_POV_on_imu_data(i%2,0);frame();}
    assert(!exclusive_layer && exits==1);
    assert(APP_POV_start("builtin.star",255,false));APP_POV_tick();
    now_ms+=10000;APP_POV_tick();frame();
    assert(exits==2 && !APP_POV_in_mode() && !exclusive_layer && !mode_layer);
    assert(APP_POV_start("builtin.star",255,false));APP_POV_mode_exit();frame();
    assert(exits==3 && !mode_layer);
    HAL::ws2812_stop();
}
""")

    def test_real_history_and_http_dispatch(self):
        stubs=dict(WEB)
        stubs.pop("runner.cpp")
        stubs["Arduino.h"]+=r"""
#include <cstdlib>
using TaskHandle_t=void*;
using QueueHandle_t=void*;
using portMUX_TYPE=int;
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(x)
#define portEXIT_CRITICAL(x)
#define pdPASS 1
#define pdTRUE 1
#define pdMS_TO_TICKS(x) x
inline void *xTaskGetCurrentTaskHandle(){return (void*)1;}
inline void *xQueueCreate(int,int){return (void*)1;}
inline int xQueueReceive(void*,void*,int){return 0;}
inline int xQueueSend(void*,void*,int){return 1;}
inline void vQueueDelete(void*){}
inline int xTaskCreatePinnedToCore(void(*)(void*),const char*,int,void*,int,void*,int){return 1;}
inline unsigned esp_random(){return 42;}
inline int esp_reset_reason(){return 1;}
struct {unsigned long long getEfuseMac(){return 1;}} ESP;
"""
        stubs["Config.h"]='#define FIRMWARE_VER "4.3"'
        stubs["esp_heap_caps.h"]="""
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
inline void *heap_caps_malloc(size_t,int){return nullptr;}
"""
        stubs["ESPAsyncWebServer.h"]=stubs["ESPAsyncWebServer.h"].replace(" int code=0;", """
 void send(int c,const char*,const char *b){code=c;body=b;}
 bool hasParam(const char*){return true;}
 AsyncWebServerRequest *getParam(const char*){return this;}
 String value(){return "2";}
 int code=0;""")
        stubs["DualPrint.h"]=stubs["Service/DualPrint.h"].replace("void printf(const char*,T...){}","void printf(const char*,T...){++prints;}")
        stubs["RuntimeLog.cpp"]=(SRC/"Service/RuntimeLog.cpp").read_text()
        self.run_source(stubs,r"""
#include <cassert>
#define WAND_RUNTIME_HOST
int prints=0;
#include "RuntimeLog.cpp"
bool debug=false;
int calls=0;
bool device_control_debug_enabled(){return debug;}
bool device_control_mode_active(int8_t){return false;}
bool device_control_manual_test_allowed(){return true;}
bool device_control_recognition_allowed(){return true;}
bool device_control_configuration_execute(bool (*callback)(void *),void *p){return callback(p);}
uint32_t APP_binding_revision(){return 7;}
bool APP_binding_request(int id,uint32_t rev,const char *draft,TriggerResult &out,const char *&error){
    assert(rev==7 && id==2);
    ++calls; assert(bool(draft)==(calls==2));out.outcome="executed";out.trigger_id=calls;error=nullptr;return true;
}
bool APP_POV_in_mode(){return false;} void APP_POV_mode_exit(){}
bool APP_ble_mouse_in_mode(){return false;} void APP_ble_mouse_mode_exit(){}
bool APP_ble_volume_in_mode(){return false;} void APP_ble_volume_mode_exit(){}
bool APP_light_stop(){return true;}
int main(){
    rt::init();
    AsyncWebServer web; rt::routes(web);
    AsyncWebServerRequest r;
    JsonDocument doc;
    auto get=[&](const char *p){web.reads.at(p)(&r);assert(r.code==200 && !deserializeJson(doc,r.body));};
    rt::Event ev;ev.category="cnn"; ev.code="below_threshold";ev.trace.id=99;ev.a=437000;
    rt::store(ev);assert(!prints);
    debug=true;
    ev.category="binding";ev.code="disabled";ev.trace.id=100;
    for(int i=0;i<70;i++)rt::store(ev);
    assert(prints==70);
    get("/api/runtime/status");
    assert(doc["capacity"]==64);
    assert(doc["degraded"]==true);
    assert(doc["prediction"]["confidence"].as<double>()>.436999 && doc["prediction"]["confidence"].as<double>()<.437001);
    assert(doc["last"]["trigger_id"]==100 && doc["last"]["confidence"].isNull());
    get("/api/runtime/events");
    assert(doc["events"].size()==12 && doc["events"][0]["seq"]==8);
    auto post=[&](const char *path,int code){
        JsonVariant v=doc.as<JsonVariant>();
        web.writes.at(path)->callback(&r,v);assert(r.code==code);
    };
    doc.clear();
    doc["boot_id"]=42;doc["request_id"]=1;doc["client_token"]=18;doc["expected_revision"]=7;doc["gesture"]=2;
    doc["device_id"]="000000000002";post("/api/gestures/trigger",409);
    doc["device_id"]="000000000001";post("/api/gestures/trigger",200);post("/api/gestures/trigger",409);
    doc["request_id"]=2;doc["binding"]["id"]=2;post("/api/gestures/preview",200);
    doc["request_id"]=3;post("/api/effects/stop",200);assert(calls==2);
    get("/api/runtime/status");assert(doc["receipt"]["outcome"]=="stopped" && doc["next_request_id"]==4);
}
""")
