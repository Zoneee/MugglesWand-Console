"""Compile real management routes with host radio, power and configuration adapters."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from tests.fixtures.firmware_stubs import DEVICE_CONTROL

SRC = Path(__file__).resolve().parents[4] / "2.Firmware/MugglesWand-src/src"
LIB = SRC.parent / ".pio/libdeps/esp32-s3-fh4r2/ArduinoJson/src"


class Management(unittest.TestCase):
    def test_pinned_requests_revision_and_non_toggling_actions(self):
        headers = {name: DEVICE_CONTROL[name] for name in ["Arduino.h", "AsyncJson.h", "ESPAsyncWebServer.h"]}
        headers["Arduino.h"] += """
struct { unsigned long long getEfuseMac(){return 1;} } ESP;
inline float temperatureRead(){return 37;}
"""
        headers["ESPAsyncWebServer.h"] = headers["ESPAsyncWebServer.h"].replace(
            " int code=0;", " void send(int n,const char*,const char *v){code=n;body=v;} int code=0;"
        )
        for h in (
            "BLE.h",
            "DeviceControl.h",
            "AP.h",
            "DeviceConfig.h",
            "Config.h",
            "EventBus.h",
            "esp_system.h",
            "esp_heap_caps.h",
            "esp_ota_ops.h",
            "HAL/HAL.h",
            "APP/APP_EspNow.h",
            "APP/APP_HomeAssistant.h",
        ):
            headers[h] = ""
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            for name, src in headers.items():
                dest = tmp / name
                dest.parent.mkdir(exist_ok=True, parents=True)
                dest.write_text(src)
            (tmp / "Management.cpp").write_text((SRC / "Service/Management.cpp").read_text())
            binary = tmp / "test"
            program = (
                r"""
#include <cassert>
#include "Arduino.h"
#include "RuntimeLog.h"
#define FIRMWARE_VER "4.4"
#define MALLOC_CAP_8BIT 1
#define MALLOC_CAP_INTERNAL 2
namespace rt { uint32_t boot(){return 42;} }
struct DeviceMqttConfig{char host[64]="",pass[64]="private",user[32]="";unsigned port=1883;};
int revision=1;bool allowed=true;
std::recursive_mutex m;
std::recursive_mutex &device_config_mutex(){return m;}
uint32_t device_config_revision(){return revision;}
bool device_control_configuration_allowed(){return allowed;}
bool network_is_sta_configured(){return true;}
bool network_espnow_allowed(){return false;}
bool APP_mqtt_connected(){return false;}
bool device_config_has_mqtt(){return false;}
bool ble_is_enabled(){return true;}
bool ble_is_connected(){return false;}
bool ble_keyboard_is_ready(){return false;}
bool espnow_is_running(){return false;}
int esp_reset_reason(){return 1;}
void esp_ota_get_app_elf_sha256(char *s,size_t){strcpy(s,"abc");}
int heap_caps_get_free_size(int){return 123;} int heap_caps_get_largest_free_block(int){return 32;}
void device_config_get_mqtt(DeviceMqttConfig*){}
void device_config_get_ble_name(char*s,size_t){strcpy(s,"Studio");}
void device_config_get_ap(char*s,size_t,char*p,size_t){strcpy(s,"AP");strcpy(p,"private");}
void device_config_get_wifi(char*s,size_t,char*p,size_t){strcpy(s,"home");strcpy(p,"private");}
bool device_config_clear_mqtt(){++revision;return true;}
bool device_config_clear_wifi(){++revision;return true;}
bool device_config_reset(){++revision;return true;}
namespace HAL {
 float MAX17048_getSOC(){return 75;}
 float MAX17048_getVoltage(){return 3.94f;}
 float MAX17048_getChangeRate(){return 1.3f;}
 bool power_getChargeStatus(){return true;}
}
enum EventID {EVENT_NONE,EVENT_SYS_BLE,EVENT_SYS_ESPNOW,EVENT_SYS_WIFI,EVENT_SYS_AP,EVENT_SYS_REBOOT,EVENT_SYS_SLEEP,EVENT_SYS_SHUTDOWN};
int writes=0;int targetValue=0;
namespace EventBus { bool publish(EventID,int n,int){++writes;targetValue=n;return true;} }
"""
                + "\n".join(
                    "bool device_config_set_" + n + "(const char*){++revision;return true;}"
                    for n in "ble_name ap_ssid ap_pass wifi_ssid wifi_pass mqtt_host mqtt_port mqtt_user mqtt_pass".split()
                )
                + r"""
#include "Management.cpp"
int main(){
 AsyncWebServer s;management_routes(s);
 AsyncWebServerRequest req;JsonDocument doc;
 s.reads.at("/api/device/telemetry")(&req);
 assert(req.code==200 && !deserializeJson(doc,req.body));
 assert(doc["battery"]==75 && doc["next_action"]==1 && doc["elf_sha256"]=="abc");
 s.reads.at("/api/device/config")(&req);
 assert(req.code==200 && req.body.find("private")==std::string::npos);
 doc.clear();doc["boot_id"]=42;doc["device_id"]="000000000001";
 auto send=[&](const char *path,int code){JsonVariant v=doc.as<JsonVariant>();s.writes.at(path)->callback(&req,v);assert(req.code==code);};
 doc["expected_revision"]=1;doc["field"]="ble";doc["value"]="new";
 allowed=false;send("/api/device/config",409);assert(revision==1);
 allowed=true;send("/api/device/config",200);send("/api/device/config",409);assert(revision==2);
 doc["request_id"]=1;doc["action"]="ble";doc["enabled"]=false;
 doc["boot_id"]=55;send("/api/device/actions",409);assert(!writes);
 doc["boot_id"]=42;send("/api/device/actions",202);send("/api/device/actions",409);assert(writes==1 && targetValue==-1);
 doc["request_id"]=2;doc["action"]="espnow";doc["enabled"]=true;send("/api/device/actions",409);assert(writes==1);
}
"""
            )
            subprocess.run(
                [
                    "g++",
                    "-std=c++17",
                    "-I",
                    str(tmp),
                    "-I",
                    str(SRC / "Service"),
                    "-I",
                    str(LIB),
                    "-x",
                    "c++",
                    "-",
                    "-o",
                    str(binary),
                ],
                input=program,
                text=True,
                check=True,
            )
            subprocess.run([str(binary)], check=True, timeout=8)
