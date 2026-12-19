"""Execute real DeviceControl.cpp with file-backed NVS and host HTTP adapters."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[3] / "2.Firmware/MugglesWand-src/src"
STUBS = {
"Arduino.h": r'''
#pragma once
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cstddef>
#include <mutex>
#include <string>
using String=std::string;
using SemaphoreHandle_t=std::recursive_mutex*;
constexpr int portMAX_DELAY=0;
inline SemaphoreHandle_t xSemaphoreCreateRecursiveMutex(){return new std::recursive_mutex;}
inline void xSemaphoreTakeRecursive(SemaphoreHandle_t m,int){m->lock();}
inline void xSemaphoreGiveRecursive(SemaphoreHandle_t m){m->unlock();}
inline unsigned millis(){return 123;}
''',
"Service/DualPrint.h": r'''
#pragma once
struct Printer { template<class... T> void printf(const char*,T...){} };
static Printer DualSerial;
''',
"Service/EventBus.h": r'''
#pragma once
#include <cstdint>
enum EventID{EVENT_IMU_SET_MUX,EVENT_IMU_RESET_MUX,EVENT_IMU_STATUS_CHANGED,EVENT_DEVICE_SETTINGS_CHANGED};
namespace EventBus{bool publish(EventID,int32_t=0,int32_t=0);}
''',
"Model/gesture_inference.h": r'''
#pragma once
#include <cstdint>
void gesture_inference_set_enabled(bool);
bool gesture_inference_event_current(uint32_t);
inline const char* gesture_model_kind(){return "personal";}
inline const char* gesture_model_bundle_sha256(){return "bundle";}
inline const char* gesture_model_sha256(){return "model";}
inline const char* gesture_model_preprocess_name(){return "smooth100-v3";}
inline const char* gesture_model_preprocess_hash(){return "profile";}
inline float gesture_inference_trigger_threshold(){return .6f;}
inline unsigned gesture_inference_max_motion_ms(){return 3000;}
''',
"Service/AP.h": r'''
#pragma once
#include "Service/NetworkHistory.h"
inline net::History &network_history(){static net::History h;return h;}
inline bool network_is_sta_connected(){return false;}
inline bool ap_is_running(){return true;}
''',
"WiFi.h": r'''
#pragma once
#include "Arduino.h"
struct TestIP{String toString(){return "192.168.4.1";}};
struct TestWiFi{TestIP localIP(){return {};}TestIP softAPIP(){return {};}int RSSI(){return -42;}};
static TestWiFi WiFi;
''',
"esp_system.h": r'''
#pragma once
inline unsigned esp_random(){static unsigned n=100;return ++n;}
''',
"Preferences.h": r'''
#pragma once
#include <fstream>
#include <cstdlib>
#include <string>
class Preferences {
 std::string path;
public:
 bool begin(const char*,bool){path=std::getenv("WAND_TEST_NVS_FILE");return true;}
 size_t getBytesLength(const char*){std::ifstream f(path,std::ios::binary|std::ios::ate);return f?size_t(f.tellg()):0;}
 size_t getBytes(const char*,void* out,size_t n){std::ifstream f(path,std::ios::binary);f.read((char*)out,n);return f.gcount();}
 size_t putBytes(const char*,const void* bytes,size_t n){if(std::getenv("WAND_TEST_FAIL_WRITE"))return 0;std::ofstream f(path,std::ios::binary|std::ios::trunc);f.write((const char*)bytes,n);return f?n:0;}
 void end(){}
};
''',
"ESPAsyncWebServer.h": r'''
#pragma once
#include "Arduino.h"
#include <functional>
#include <map>
#include <ArduinoJson.h>
enum {HTTP_GET=1,HTTP_PUT=2,HTTP_POST=3};
struct AsyncWebServerResponse{int code;String body;void addHeader(const char*,const char*){}};
struct AsyncWebServerRequest{
 int code=0;String body;
 AsyncWebServerResponse* beginResponse(int c,const char*,const String& b){return new AsyncWebServerResponse{c,b};}
 void send(AsyncWebServerResponse* p){code=p->code;body=p->body;delete p;}
};
class AsyncCallbackJsonWebHandler;
class AsyncWebServer{
public:
 std::map<std::string,std::function<void(AsyncWebServerRequest*)>> reads;
 std::map<std::string,AsyncCallbackJsonWebHandler*> writes;
 void on(const char* path,int,std::function<void(AsyncWebServerRequest*)> f){reads[path]=f;}
 void addHandler(AsyncCallbackJsonWebHandler*);
};
''',
"AsyncJson.h": r'''
#pragma once
#include "ESPAsyncWebServer.h"
class AsyncCallbackJsonWebHandler{
public:
 std::string uri;int method=0;
 std::function<void(AsyncWebServerRequest*,JsonVariant&)> callback;
 AsyncCallbackJsonWebHandler(const char* p,decltype(callback) c):uri(p),callback(c){}
 void setMethod(int m){method=m;}void setMaxContentLength(int){}
};
inline void AsyncWebServer::addHandler(AsyncCallbackJsonWebHandler* h){writes[h->uri]=h;}
''',
"runner.cpp": r'''
#include "Service/DeviceControl.h"
#include "Service/EventBus.h"
#include "AsyncJson.h"
#include <vector>
#include <iostream>
#include <cassert>
#include <thread>
#include <atomic>
#include <chrono>
struct Change{int mode;uint32_t epoch;};
std::vector<Change> changes;
std::vector<bool> light_commands;
uint32_t generation=0;bool inference=false;
bool reject_commands=false;
void gesture_inference_set_enabled(bool value){inference=value;++generation;}
bool gesture_inference_event_current(uint32_t value){return inference&&value==generation;}
namespace EventBus{bool publish(EventID id,int32_t mode,int32_t epoch){
 if(reject_commands&&(id==EVENT_IMU_SET_MUX||id==EVENT_IMU_RESET_MUX))return false;
 if(id==EVENT_IMU_SET_MUX||id==EVENT_IMU_RESET_MUX)changes.push_back({id==EVENT_IMU_RESET_MUX?-1:mode,uint32_t(epoch)});return true;
}}
void drain(){for(auto c:changes)if(device_control_transition_current(c.mode,c.epoch))device_control_mode_applied(c.mode,c.epoch,true);changes.clear();}
int main(int argc,char** argv){
 device_control_init();device_control_boot();drain();
 AsyncWebServer server;device_control_register_routes(server);
 AsyncWebServerRequest response;
 if(argc>1&&std::string(argv[1])=="put"){
  JsonDocument doc;deserializeJson(doc,argv[2]);JsonVariant v=doc.as<JsonVariant>();
  server.writes["/api/device/settings"]->callback(&response,v);drain();
 }else if(argc>1&&std::string(argv[1])=="epochs"){
  auto original=generation;device_control_record_result(0,.9,"recognized",original);
  const char* error=nullptr;uint64_t session=42;
  assert(device_control_session_begin("capture","test",session,error));
  assert(!device_control_recognition_allowed());
  drain();assert(device_control_session_started(session));
  assert(device_control_session_end(session,true,"finished",error));drain();
  assert(device_control_recognition_allowed());
  device_control_record_result(1,.99,"stale",original);
  server.reads["/api/device/state"](&response);
 }else if(argc>1&&std::string(argv[1])=="queuefail"){
  reject_commands=true;const char* error=nullptr;uint64_t session=999;
  assert(!device_control_session_begin("capture","test",session,error));
  assert(std::string(error)=="imu_unavailable");
  assert(device_control_recognition_allowed());
  assert(!device_control_session_current(session));
  server.reads["/api/device/state"](&response);
 }else if(argc>1&&std::string(argv[1])=="dispatch"){
  uint32_t accepted=generation,action=device_control_action_epoch();
  device_control_record_result(0,.9,"recognized",accepted);
  assert(device_control_execute(accepted,[](void* context){
   assert(device_control_mode_enter(5));
   device_control_record_result(0,-1,"executed",*(uint32_t*)context);
  },&accepted));
  assert(device_control_action_epoch()==action); // keyboard+POV stays valid.
  drain();server.reads["/api/device/state"](&response);
  const char* error=nullptr;
  assert(device_control_set_settings(false,true,UINT32_MAX,error));drain();
  assert(device_control_action_epoch()!=action);
  bool ran=false;
  assert(!device_control_execute(accepted,[](void* p){*(bool*)p=true;},&ran));
  assert(!ran);
 }else if(argc>1&&std::string(argv[1])=="configrace"){
  std::atomic<bool> entered{false},release{false},ota_done{false};unsigned binding_revision=77;
  struct Context{std::atomic<bool>* entered;std::atomic<bool>* release;unsigned* revision;} context{&entered,&release,&binding_revision};
  std::thread commit([&]{assert(device_control_configuration_execute([](void* pointer)->bool{
   auto* c=(Context*)pointer;c->entered->store(true);
   while(!c->release->load())std::this_thread::yield();
   device_control_bindings_changed(); // Nested control call during commit.
   *c->revision=88;return true;
  },&context));});
  while(!entered.load())std::this_thread::yield();
  std::thread ota([&]{device_control_suspend("ota");assert(binding_revision==88);ota_done=true;});
  std::this_thread::sleep_for(std::chrono::milliseconds(25));assert(!ota_done.load());
  release=true;commit.join();ota.join();drain();
  assert(!device_control_configuration_execute([](void*)->bool{assert(false);return true;},nullptr));
  assert(binding_revision==88);server.reads["/api/device/state"](&response);
 }else if(argc>1&&std::string(argv[1])=="configafterota"){
  device_control_suspend("ota");drain();
  bool committed=false;
  assert(!device_control_configuration_execute([](void* p)->bool{*(bool*)p=true;return true;},&committed));
  assert(!committed);server.reads["/api/device/state"](&response);
 }else if(argc>1&&std::string(argv[1])=="moderace"){
  device_control_set_mode_cleanup([]{light_commands.push_back(false);});
  assert(device_control_mode_enter(5));drain();
  std::atomic<bool> entered{false},release{false},off_done{false};
  struct Context{std::atomic<bool>* entered;std::atomic<bool>* release;} context{&entered,&release};
  std::thread motion([&]{assert(device_control_mode_execute(5,[](void* pointer){
   auto* c=(Context*)pointer;c->entered->store(true);
   while(!c->release->load())std::this_thread::yield();
   light_commands.push_back(true); // A POV fire is queued by this callback.
  },&context));});
  while(!entered.load())std::this_thread::yield();
  std::thread disabling([&]{const char* error=nullptr;assert(device_control_set_settings(false,true,UINT32_MAX,error));off_done=true;});
  std::this_thread::sleep_for(std::chrono::milliseconds(25));assert(!off_done.load());
  release=true;motion.join();disabling.join();drain();
  assert(light_commands.size()==2&&light_commands[0]&&!light_commands[1]);
  assert(!device_control_mode_execute(5,[](void*){light_commands.push_back(true);},nullptr));
  assert(!light_commands.back());
  server.reads["/api/device/state"](&response);
 }else if(argc>1&&std::string(argv[1])=="race"){
  uint32_t accepted=generation;std::atomic<bool> entered{false},release{false},off_done{false};
  struct Context{std::atomic<bool>* entered;std::atomic<bool>* release;} context{&entered,&release};
  std::thread executing([&]{assert(device_control_execute(accepted,[](void* pointer){
   auto* c=(Context*)pointer;c->entered->store(true);
   while(!c->release->load())std::this_thread::yield();
  },&context));});
  while(!entered.load())std::this_thread::yield();
  std::thread disabling([&]{const char* error=nullptr;assert(device_control_set_settings(false,true,UINT32_MAX,error));off_done=true;});
  std::this_thread::sleep_for(std::chrono::milliseconds(25));assert(!off_done.load());
  release=true;executing.join();disabling.join();drain();
  assert(!device_control_execute(accepted,[](void*){},nullptr));
  server.reads["/api/device/state"](&response);
 }else server.reads["/api/device/state"](&response);
 std::cout<<response.code<<"\n"<<response.body<<"\n";
}
''',
}

class DeviceControlFirmwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("g++") or shutil.which("clang++")
        library = SOURCE.parent / ".pio/libdeps/esp32-s3-fh4r2/ArduinoJson/src"
        if not compiler or not (library / "ArduinoJson.h").is_file():
            raise unittest.SkipTest("Native compiler and cached ArduinoJson required")
        cls.temp = tempfile.TemporaryDirectory(prefix="wand-device-control-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.folder = Path(cls.temp.name)
        for name, content in STUBS.items():
            path = cls.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        cls.binary = cls.folder / "control"
        result = subprocess.run([compiler, "-std=c++17", "-Wall", "-Wextra", "-pthread", "-I", str(cls.folder), "-I", str(SOURCE), "-I", str(library), str(SOURCE / "Service/DeviceControl.cpp"), str(cls.folder / "runner.cpp"), "-o", str(cls.binary)], capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    def setUp(self):
        self.nvs = self.folder / f"nvs-{self._testMethodName}"
        self.env = {**os.environ, "WAND_TEST_NVS_FILE": str(self.nvs)}

    def run_control(self, *args, fail_write=False):
        env = {**self.env, **({"WAND_TEST_FAIL_WRITE": "1"} if fail_write else {})}
        run = subprocess.run([str(self.binary), *args], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        code, payload = run.stdout.split("\n", 1)
        return int(code), json.loads(payload)

    def test_missing_defaults_debug_on_and_saved_false_survives_process_restart(self):
        _, initial = self.run_control()
        self.assertTrue(initial["recognition_enabled"])
        self.assertTrue(initial["debug_enabled"])
        self.assertEqual(initial["actual_mode"], "recognition")
        code, update = self.run_control("put", json.dumps({"recognition_enabled": False, "debug_enabled": False, "expected_revision": 1}))
        self.assertEqual(code, 200)
        self.assertEqual(update["settings"]["revision"], 2)
        self.assertTrue(self.nvs.is_file())
        _, rebooted = self.run_control()
        self.assertFalse(rebooted["recognition_enabled"])
        self.assertFalse(rebooted["debug_enabled"])
        self.assertEqual(rebooted["actual_mode"], "stopped")
        self.assertEqual(rebooted["settings_revision"], 2)

    def test_invalid_storage_stops_and_keeps_reason_visible_after_boot(self):
        self.nvs.write_bytes(b"corrupt configuration")
        _, state = self.run_control()
        self.assertFalse(state["recognition_enabled"])
        self.assertEqual(state["actual_mode"], "stopped")
        self.assertEqual(state["reason"], "settings_invalid")

    def test_http_revision_and_write_failure_leave_settings_unchanged(self):
        data = {"recognition_enabled": False, "debug_enabled": False, "expected_revision": 99}
        code, failed = self.run_control("put", json.dumps(data))
        self.assertEqual((code, failed["error"]), (409, "revision_conflict"))
        self.assertFalse(self.nvs.exists())
        data["expected_revision"] = 1
        code, failed = self.run_control("put", json.dumps(data), fail_write=True)
        self.assertEqual((code, failed["error"]), (503, "settings_save_failed"))
        self.assertTrue(failed["settings"]["recognition_enabled"])
        self.assertTrue(failed["settings"]["debug_enabled"])
        self.assertEqual(failed["settings"]["revision"], 1)

    def test_stale_result_cannot_replace_current_result_after_capture(self):
        _, state = self.run_control("epochs")
        self.assertEqual(state["last_result"]["gesture"], 0)
        self.assertEqual(state["last_result"]["outcome"], "recognized")
        self.assertTrue(state["recognition_running"])

    def test_accepted_mode_dispatch_keeps_result_and_independent_action_token(self):
        _, state = self.run_control("dispatch")
        self.assertEqual(state["actual_mode"], "pov")
        self.assertEqual(state["last_result"]["outcome"], "executed")
        self.assertAlmostEqual(state["last_result"]["confidence"], .9)

    def test_disable_is_serialized_with_dispatch_and_blocks_old_generation(self):
        _, state = self.run_control("race")
        self.assertFalse(state["recognition_enabled"])
        self.assertEqual(state["actual_mode"], "stopped")

    def test_failed_start_enqueue_keeps_previous_inference_mode(self):
        _, state = self.run_control("queuefail")
        self.assertEqual(state["actual_mode"], "recognition")
        self.assertTrue(state["recognition_running"])
        self.assertIsNone(state["session_id"])
        self.assertFalse(state["resume_required"])

    def test_mode_motion_cannot_relight_pov_after_disable_cleanup(self):
        _, state = self.run_control("moderace")
        self.assertFalse(state["recognition_enabled"])
        self.assertEqual(state["actual_mode"], "stopped")

    def test_ota_waits_for_configuration_commit_before_exposing_identity(self):
        _, state = self.run_control("configrace")
        self.assertEqual(state["actual_mode"], "ota")
        self.assertFalse(state["recognition_running"])

    def test_configuration_cannot_commit_after_ota_has_started(self):
        _, state = self.run_control("configafterota")
        self.assertEqual(state["actual_mode"], "ota")
