#include "RuntimeLog.h"
constexpr int ESP_NOW_SEND_SUCCESS=0;
namespace rt { inline uint32_t boot(){return 42;} }
// Platform doubles for the real AP.cpp. No ESP core, sockets or wireless calls.
#include <cassert>
#include <cstring>
#include <cstdio>
#include <cctype>
#include <cstdint>
#include <atomic>
#include <queue>
#include <string>
#include "NetworkPolicy.h"
#include "NetworkHistory.h"
static unsigned esp_random(){return 1234;}
static uint32_t nowMs;
static uint32_t millis() {return nowMs;}
static uint32_t nowUs() {return nowMs*1000u;}
static int64_t esp_timer_get_time(){return int64_t(nowMs)*1000;}
static int esp_reset_reason(){return 1;}
using SemaphoreHandle_t = void*;
using QueueHandle_t = void*;
#define portMAX_DELAY -1
static void *xSemaphoreCreateMutex(){return (void*)1;}
static void xSemaphoreTake(void*,int){}
static void xSemaphoreGive(void*){}
static void *xQueueCreate(int,int){return (void*)1;}
static std::queue<std::string> messages;
template<class T> bool xQueueSend(void*,T* v,int){
    messages.push(std::string((char*)v,sizeof(T)));return true;
}
template<class T> bool xQueueReceive(void*,T* v,int){
    if(messages.empty())return false;
    memcpy(v,messages.front().data(),sizeof(T));messages.pop();return true;
}
template<class... T> void xTaskCreatePinnedToCore(T...){}
void vTaskDelay(int){}
int pdMS_TO_TICKS(int n){return n;}
enum {WIFI_MODE_NULL=0,WIFI_MODE_STA=1,WIFI_MODE_AP=2,WIFI_STA=1,WIFI_AP=2,WIFI_OFF=0,
    WIFI_IF_STA=0,WIFI_IF_AP=1,WL_CONNECTED=3,WIFI_SECOND_CHAN_NONE=0,ESP_OK=0,
    WIFI_REASON_ASSOC_LEAVE=8, MALLOC_CAP_INTERNAL=1,MALLOC_CAP_8BIT=2};
enum arduino_event_id_t {ARDUINO_EVENT_WIFI_STA_DISCONNECTED, ARDUINO_EVENT_WIFI_STA_GOT_IP,
 ARDUINO_EVENT_WIFI_STA_LOST_IP,ARDUINO_EVENT_WIFI_AP_STOP, ARDUINO_EVENT_WIFI_AP_STACONNECTED,ARDUINO_EVENT_WIFI_AP_STADISCONNECTED};
struct arduino_event_t {arduino_event_id_t event_id;struct {struct {uint8_t reason;} wifi_sta_disconnected;} event_info;};
struct wifi_config_t {struct {uint8_t ssid[32],password[64],channel;} sta;};
struct wifi_ap_record_t {};
struct IP {uint32_t n;operator uint32_t()const{return n;} std::string toString(){return "10.0.0.2";}};
static bool configured=true,apFail=false,online=false,attempt=false;
static int starts=0,aborts=0,radio=0,peer=-1,clientCount=0,ch=6;
static wifi_config_t conf;
struct {
 void onEvent(void(*)(arduino_event_t*)){}
 bool mode(int m){radio=m; online=false;attempt=false;return true;}
 int getMode(){return radio;}
 int status(){return online?WL_CONNECTED:0;}
 void setAutoReconnect(bool b){assert(!b);}
 bool softAP(const char*,const char*,int){assert(radio==WIFI_AP);return !apFail;}
 IP softAPIP(){return IP{radio==WIFI_AP?1u:0u};}
 IP localIP(){return IP{online?2u:0u};}
 int softAPgetStationNum(){return clientCount;}
 int RSSI(){return -76;}
 int channel(){return radio==WIFI_AP?1:ch;}
 void setHostname(const char*){}
 void macAddress(uint8_t*){}
 void begin(const char*s,const char*p,int c,void*,bool connect){
    assert(!connect && radio==WIFI_STA);strcpy((char*)conf.sta.ssid,s);
    strcpy((char*)conf.sta.password,p);conf.sta.channel=c;
 }
} WiFi;
int esp_wifi_set_channel(int,int){return 0;}
int esp_wifi_get_config(int,wifi_config_t*c){*c=conf;return 0;}
int esp_wifi_sta_get_ap_info(wifi_ap_record_t*){return online?0:1;}
int esp_wifi_disconnect(){attempt=online=false;return 0;}
int esp_wifi_connect(){assert(radio==WIFI_STA && !attempt);attempt=true;starts++;return 0;}
int heap_caps_get_free_size(int){return 80000;}
int heap_caps_get_largest_free_block(int){return 64000;}
using esp_now_send_status_t=int;
struct esp_now_peer_info_t{uint8_t peer_addr[6];int ifidx,channel;bool encrypt;};
int esp_now_init(){return 0;}
void esp_now_deinit(){peer=-1;}
void esp_now_register_send_cb(void(*)(const uint8_t*,int)){}
int esp_now_add_peer(esp_now_peer_info_t*p){peer=p->ifidx;return 0;}
int esp_now_send(const uint8_t*,const uint8_t*,size_t){return 0;}
bool device_config_has_wifi(){return configured;}
void device_config_get_wifi(char*s,size_t,char*p,size_t){strcpy(s,"fake");strcpy(p,"fake");}
void device_config_get_ap(char*,size_t,char*,size_t){}
void device_config_get_ble_name(char*n,size_t){strcpy(n,"wand");}
bool device_config_get_wifi_channel(uint8_t*c){*c=6;return true;}
bool device_config_set_wifi_channel(int){return true;}
struct {void end(){}bool begin(const char*){return true;}void addService(const char*,const char*,int){}} MDNS;
struct {template<typename...T> void printf(T...){}void println(const char*){}} DualSerial;
struct AsyncClient {
 bool connected(){return false;} void close(){}void add(const char*,size_t){}void send(){}
 template<class T>void onData(T,void*){}template<class T>void onDisconnect(T,void*){}
};
struct AsyncServer {
 AsyncServer(int){}template<class T>void onClient(T,void*){} void begin(){} void end(){}
};
bool console_submit(const char*,size_t){return true;}
void ap_web_close_all(){} void ap_web_start(){} void ap_web_stop(){} void ap_web_print(const char*,size_t){}
void imu_stream_server_start(){} void imu_stream_server_stop(){} void imu_stream_disconnect(){aborts++;}
bool network_is_sta_connected();
bool network_is_sta_enabled();
bool ap_is_running();
