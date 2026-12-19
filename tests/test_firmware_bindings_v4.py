"""Compile actual binding, migration, JSON and deterministic effect code on host."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
FIRMWARE = ROOT / "2.Firmware/MugglesWand-src"
SOURCE = FIRMWARE / "src"

STUBS = {
    "Arduino.h": r'''#pragma once
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <mutex>
using SemaphoreHandle_t = std::recursive_mutex*;
using TaskHandle_t = void*;
constexpr int portMAX_DELAY=0;
inline SemaphoreHandle_t xSemaphoreCreateMutex(){ return new std::recursive_mutex; }
inline void xSemaphoreTake(SemaphoreHandle_t m,int){m->lock();}
inline void xSemaphoreGive(SemaphoreHandle_t m){m->unlock();}
inline TaskHandle_t xTaskGetCurrentTaskHandle(){return reinterpret_cast<void*>(1);}
''',
    "Preferences.h": r'''#pragma once
#include <map>
#include <string>
#include <vector>
#include <cstring>
inline std::map<std::string,std::vector<unsigned char>> nvs;
inline bool fail_write=false;
class Preferences {
public:
 bool begin(const char*,bool){return true;} void end(){}
 size_t getBytesLength(const char*k){return nvs[k].size();}
 size_t getBytes(const char*k,void*out,size_t n){if(nvs[k].size()!=n)return 0; memcpy(out,nvs[k].data(),n);return n;}
 size_t putBytes(const char*k,const void*data,size_t n){if(fail_write)return 0;auto*p=static_cast<const unsigned char*>(data);nvs[k]={p,p+n};return n;}
};
''',
    "Service/DualPrint.h": r'''#pragma once
#include <string>
#include <cstdio>
inline std::string printed;
struct Printer { template<class...Args> void printf(const char*format,Args...args){char b[1024];snprintf(b,sizeof(b),format,args...);printed+=b;} void println(const char*text){printed+=text;printed+='\n';} };
inline Printer DualSerial;
''',
    "Service/EventBus.h": r'''#pragma once
enum {EVENT_MAP_CHANGED};
struct EventBus {static void publish(int){}};
''',
    "Model/gesture_inference.h": "#pragma once\n#include <cstdint>\nbool gesture_inference_event_current(uint32_t);\n",
    "Service/DeviceControl.h": r'''#pragma once
#include <cstdint>
bool device_control_recognition_allowed();
bool device_control_manual_test_allowed();
bool device_control_configuration_allowed();
bool device_control_configuration_execute(bool(*)(void*),void*);
void device_control_record_result(int,float,const char*,uint32_t);
void device_control_bindings_changed();
bool device_control_execute(uint32_t,void(*)(void*),void*);
''',
}

HARNESS = r'''
#include <cassert>
#include <iostream>
#include <algorithm>
#include <string>
#include <vector>
#include "APP/GestureBinding.cpp"
int function_calls=0,light_calls=0;
bool allow=true, function_result=true, assets_available=true;
LightKind last_light=LightKind::None;
std::string outcome;
bool APP_espnow_validate(const char*p){char*end;auto n=strtoul(p,&end,0);return *p&&!*end&&n<=255;}
bool APP_ble_keyboard_validate(const char*p){return *p;}
bool APP_HomeAssistant_validate(const char*p){return *p;}
bool execute(){assert(!APP_binding_feedback_enabled());++function_calls;return function_result;}
bool APP_espnow_execute(const char*){return execute();}
bool APP_ble_keyboard_execute(const char*){return execute();}
bool APP_ble_mouse_execute(const char*){return execute();}
bool APP_ble_knob_execute(const char*){return execute();}
bool APP_HomeAssistant_execute(const char*){return execute();}
const char *APP_POV_name(const char*){return "Nox";}
bool APP_POV_asset_exists(const char*p){return assets_available&&(!strcmp(p,"builtin.muggleswand")||!strcmp(p,"builtin.nox"));}
bool APP_light_execute(const LightEffect&e,bool){++light_calls;last_light=e.kind;return true;}
bool device_control_recognition_allowed(){return allow;}
bool device_control_manual_test_allowed(){return allow;}
bool device_control_configuration_allowed(){return allow;}
int configuration_callbacks=0;
bool device_control_configuration_execute(bool(*callback)(void*),void*context){if(!allow)return false;++configuration_callbacks;return callback(context);}
bool gesture_inference_event_current(uint32_t){return true;}
int invalidations=0;
void device_control_bindings_changed(){++invalidations;}
bool device_control_execute(uint32_t,void(*callback)(void*),void*context){if(!allow)return false;callback(context);return true;}
void device_control_record_result(int,float,const char*result,uint32_t){outcome=result;}

JsonDocument snapshot(){char buffer[16384];assert(APP_binding_json(buffer,sizeof(buffer)));JsonDocument d;assert(!deserializeJson(d,buffer));return d;}
JsonDocument request(){auto d=snapshot();d["expected_revision"]=d["revision"];d.remove("revision");d.remove("schema_version");return d;}
bool update(JsonDocument &d,const char*&error){std::string json;serializeJson(d,json);return APP_binding_update_json(json.data(),json.size(),error);}
void reboot(){ready=false;APP_binding_init();}
void put16(std::vector<uint8_t>&r,size_t i,uint16_t v){r[i]=v;r[i+1]=v>>8;}
void put32(std::vector<uint8_t>&r,size_t i,uint32_t v){for(size_t n=0;n<4;++n)r[i+n]=v>>(8*n);}
std::vector<uint8_t> legacy(){
 std::vector<uint8_t> r(12+13*144+4);memcpy(r.data(),"MWG1",4);put16(r,4,1);put16(r,6,13);r[8]=16;r[9]=128;
 const char*apps[]={"ha","espnow","espnow","ble_keyboard","ble_keyboard","ble_keyboard","ble_keyboard","ble_mouse","lumos","ble_knob","ble_keyboard","ble_keyboard","pov"};
 const char*params[]={"hello","0x02","0x03","up","down","left","right","","","","a","playpause",""};
 for(int i=0;i<13;++i){strcpy((char*)r.data()+12+i*144,apps[i]);strcpy((char*)r.data()+28+i*144,params[i]);}
 uint32_t c=~0u;for(size_t i=0;i<r.size()-4;++i){c^=r[i];for(int k=0;k<8;++k)c=(c>>1)^((c&1)?0xEDB88320u:0);}put32(r,r.size()-4,~c);return r;
}
void test_bindings(){
 nvs["table"]=legacy();APP_binding_init();auto initial=snapshot();assert(initial["bindings"].size()==13);assert(initial["revision"]==1);
 assert(initial["bindings"][8]["function"]["type"]=="none");assert(initial["bindings"][8]["light"]["type"]=="illumination_toggle");
 assert(initial["bindings"][12]["light"]["params"]["asset_id"]=="builtin.muggleswand");assert(nvs["table"]==legacy());
 const char*error=nullptr;auto d=request();
 d["bindings"][0]["enabled"]=false;d["bindings"][1]["function"]["type"]="none";d["bindings"][1]["function"]["parameter"]="";
 APP_light_write(d["bindings"][1]["light"].as<JsonObject>(),light_effect_defaults(LightKind::Accio));assert(update(d,error));assert(snapshot()["revision"]==2);
 APP_binding_execute(0,1);assert(outcome=="disabled"&&function_calls==0&&light_calls==0);
 APP_binding_execute(1,1);assert(outcome=="executed"&&function_calls==0&&light_calls==1&&last_light==LightKind::Accio);
 function_result=false;APP_binding_execute(2,1);assert(outcome=="function_failed"&&function_calls==1&&light_calls==2);function_result=true;
 TriggerResult actual;
 auto persisted=nvs["table_v2"];
 assert(!APP_binding_request(1,1,nullptr,actual,error)&&!strcmp(error,"revision_conflict"));
 assert(APP_binding_request(0,2,nullptr,actual,error)&&!strcmp(actual.outcome,"disabled"));
 assert(APP_binding_request(1,2,nullptr,actual,error)&&last_light==LightKind::Accio);
 auto preview=request();auto row=preview["bindings"][1];
 row["function"]["type"]="espnow";row["function"]["parameter"]="0x03";
 APP_light_write(row["light"].as<JsonObject>(),light_effect_defaults(LightKind::Stupefy));
 std::string draft;serializeJson(row,draft);function_result=false;
 assert(APP_binding_request(1,2,draft.c_str(),actual,error)&&!actual.function_ok&&actual.light_ok&&last_light==LightKind::Stupefy);
 assert(nvs["table_v2"]==persisted&&APP_binding_revision()==2);
 assert(!APP_binding_request(2,2,draft.c_str(),actual,error));
 function_result=true;
 auto saved=nvs["table_v2"];assert(!update(d,error)&&std::string(error)=="revision_conflict");assert(nvs["table_v2"]==saved);
 d=request();for(auto b:d["bindings"].as<JsonArray>())b["enabled"]=false;assert(!update(d,error)&&std::string(error)=="all_gestures_disabled");assert(nvs["table_v2"]==saved);
 d=request();d["bindings"][0]["id"]=13;assert(!update(d,error));d=request();d["bindings"][0]["id"]=1;assert(!update(d,error));
 d=request();d["bindings"][1]["light"]["params"]["start_led"]=0;assert(!update(d,error));
 d=request();d["bindings"][12]["function"]["type"]="ble_mouse";assert(!update(d,error)&&std::string(error)=="incompatible_pov_function");
 d=request();d["bindings"][12]["light"]["params"]["asset_id"]="missing";assert(!update(d,error)&&std::string(error)=="unknown_pov_asset");
 d=request();d["bindings"][3]["enabled"]=false;fail_write=true;assert(!update(d,error)&&std::string(error)=="storage_failed");fail_write=false;assert(snapshot()["bindings"][3]["enabled"]==true&&nvs["table_v2"]==saved);
 printed.clear();APP_binding_console("bind 1 espnow 0x04");assert(printed.find("Saved: gesture 1\n")!=std::string::npos);auto after=snapshot();assert(after["bindings"][1]["light"]["type"]=="accio");assert(after["bindings"][0]["enabled"]==false);
 printed.clear();APP_binding_console("clear 1");assert(printed.find("Cleared: gesture 1\n")!=std::string::npos);after=snapshot();assert(after["bindings"][1]["light"]["type"]=="accio"&&after["bindings"][1]["function"]["type"]=="none");
 saved=nvs["table_v2"];reboot();assert(nvs["table_v2"]==saved&&snapshot()["bindings"][0]["enabled"]==false);
 assets_available=false;reboot();assert(nvs["table_v2"]==saved&&snapshot()["bindings"][12]["light"]["params"]["asset_id"]=="builtin.muggleswand");assets_available=true;
 allow=false;int old_functions=function_calls,old_lights=light_calls;APP_binding_execute(2,0);assert(outcome=="blocked"&&function_calls==old_functions&&light_calls==old_lights);
 d=request();auto before_gate=nvs["table_v2"];auto before_revision=APP_binding_revision();int callbacks=configuration_callbacks;
 assert(!update(d,error)&&std::string(error)=="busy");assert(configuration_callbacks==callbacks&&nvs["table_v2"]==before_gate&&APP_binding_revision()==before_revision);
 APP_binding_console("bind 2 espnow 4");assert(configuration_callbacks==callbacks&&nvs["table_v2"]==before_gate&&APP_binding_revision()==before_revision);allow=true;
 APP_binding_execute(13,0);assert(function_calls==old_functions);assert(APP_binding_feedback_enabled());
 assert(invalidations==3);
 nvs["table_v2"]={'b','a','d'};reboot();assert(snapshot()["config_error"]=="invalid_v2_record");auto corrupt=nvs["table_v2"];
 APP_binding_execute(2,0);assert(outcome=="config_error"&&function_calls==old_functions&&light_calls==old_lights);
 d=request();assert(!update(d,error)&&std::string(error)=="config_error_requires_reset");assert(nvs["table_v2"]==corrupt);
 APP_binding_console("bind 2 espnow 4");assert(nvs["table_v2"]==corrupt);printed.clear();APP_binding_console("reset");assert(printed.find("Gesture mappings reset to defaults\n")!=std::string::npos);assert(snapshot()["config_error"].isNull());
 JsonDocument modified;assert(!deserializeJson(modified,nvs["table_v2"].data(),nvs["table_v2"].size()));modified["bindings"][1]["light"]["params"]["brightness"]=78;
 std::string modified_json;serializeJson(modified,modified_json);assert(modified_json.size()==nvs["table_v2"].size());nvs["table_v2"]={modified_json.begin(),modified_json.end()};auto modified_record=nvs["table_v2"];
 reboot();assert(snapshot()["config_error"]=="invalid_v2_record"&&nvs["table_v2"]==modified_record);APP_binding_console("reset");
 nvs.erase("table_v2");nvs["table"]=legacy();nvs["table"][20]^=1;auto old_corrupt=nvs["table"];reboot();assert(snapshot()["config_error"]=="invalid_legacy_record");assert(nvs["table_v2"].empty()&&nvs["table"]==old_corrupt);
 d=request();d["reset"]=true;assert(update(d,error));assert(snapshot()["config_error"].isNull()&&nvs["table"]==old_corrupt);
 std::cout<<"PASS binding atomic updates, migration, revision, disable, independent light, stale asset preservation\n";
}
void test_effects(){
 for(unsigned kind=1;kind<=8;++kind){auto e=light_effect_defaults(static_cast<LightKind>(kind));assert(e.brightness==64&&light_effect_valid(e));
  LightPixel p[43],again[43];unsigned visible=0;
  for(unsigned t=0;t<e.duration_ms;t+=10){assert(light_effect_render(e,t,p,43));assert(light_effect_render(e,t,again,43));assert(!memcmp(p,again,sizeof(p)));assert(!p[0].r&&!p[0].g&&!p[0].b);assert(!p[41].r&&!p[42].g);
   for(int i=1;i<=40;++i){assert(p[i].r<=64&&p[i].g<=64&&p[i].b<=64);visible+=p[i].r+p[i].g+p[i].b;}}
  assert(visible);assert(!light_effect_render(e,e.duration_ms,p,43));for(auto c:p)assert(!c.r&&!c.g&&!c.b);
  e.start_led=e.end_led=40;assert(light_effect_render(e,100,p,1));
  e.brightness=0;assert(light_effect_render(e,100,p,43));for(auto c:p)assert(!c.r&&!c.g&&!c.b);
 }
 auto e=light_effect_defaults(LightKind::Stupefy);LightPixel forward[41],reverse[41];light_effect_render(e,300,forward,41);e.reverse=true;light_effect_render(e,300,reverse,41);
 for(int i=1;i<=40;++i)assert(!memcmp(&forward[i],&reverse[41-i],sizeof(LightPixel)));
 e.start_led=0;assert(!light_effect_valid(e));e.start_led=40;e.end_led=1;assert(!light_effect_valid(e));
 char catalog[16384];assert(APP_effect_catalog_json(catalog,sizeof(catalog)));JsonDocument d;assert(!deserializeJson(d,catalog));assert(d["effects"].size()==15);
 for(JsonObject item:d["effects"].as<JsonArray>()){JsonDocument value;value["type"]=item["type"];value["params"]=item["defaults"];const char*err=nullptr;LightEffect parsed;if(!APP_light_parse(value.as<JsonVariantConst>(),parsed,err)){serializeJson(value,std::cerr);std::cerr<<" "<<err<<"\n";assert(false);}}
 std::cout<<"PASS all eight deterministic bounded effect renders and catalog roundtrip\n";
}
int main(int argc,char**argv){if(argc>1&&std::string(argv[1])=="effects")test_effects();else if(argc>1&&std::string(argv[1])=="console"){APP_binding_init();printed.clear();APP_binding_console("bind 1 espnow 0x04");APP_binding_console("clear 1");APP_binding_console("reset");std::cout<<printed;}else test_bindings();}
'''


class FirmwareBindingV4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("g++")
        library = FIRMWARE / ".pio/libdeps/esp32-s3-fh4r2/ArduinoJson/src"
        if not compiler or not (library / "ArduinoJson.h").exists():
            raise unittest.SkipTest("C++ compiler and cached ArduinoJson are required")
        cls.temp = tempfile.TemporaryDirectory(prefix="wand-bindings-v4-")
        cls.addClassCleanup(cls.temp.cleanup)
        work = Path(cls.temp.name)
        for name, content in STUBS.items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        (work / "runner.cpp").write_text(HARNESS)
        cls.binary = work / "runner"
        result = subprocess.run(
            [compiler, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-pthread",
             "-I", str(work), "-I", str(SOURCE), "-I", str(library),
             str(work / "runner.cpp"), str(SOURCE / "APP/LightEffects.cpp"),
             str(SOURCE / "APP/EffectCatalog.cpp"), "-o", str(cls.binary)],
            capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    def test_actual_binding_atomic_storage_migration_and_independent_dispatch(self):
        result = subprocess.run([str(self.binary)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_all_effects_boundaries_directions_brightness_and_catalog_roundtrip(self):
        result = subprocess.run([str(self.binary), "effects"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_console_responses_are_consumed_by_real_web_parser(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required to execute the embedded console parser")
        lines = subprocess.check_output([str(self.binary), "console"], text=True).splitlines()
        web = (SOURCE / "Service/AP_Web.cpp").read_text()
        parser = web.split("function processMapResult(line){", 1)[1].split("\nfunction mapReset()", 1)[0]
        script = """let saved=[], resets=0, requests=0, mapSavePending=[], mapRows=[], mapStatusEl={};
function markMapRowSaved(id,ok){saved.push([id,ok]);}
function cancelMapBulk(){resets++;}
function setSubpageStatus(){}
function requestMapList(){requests++;}
function setTimeout(callback){callback();}
function processMapResult(line){""" + parser + "\n"
        script += "const accepted=" + json.dumps(lines) + ".map(processMapResult);"
        script += "process.stdout.write(JSON.stringify({saved,resets,requests,accepted}));"
        output = json.loads(subprocess.check_output([node, "-e", script], text=True))
        self.assertEqual(output["saved"], [[1, True], [1, True]])
        self.assertEqual(output["resets"], 1)
        self.assertEqual(output["requests"], 1)
        self.assertEqual(sum(output["accepted"]), 3)


if __name__ == "__main__":
    unittest.main()
