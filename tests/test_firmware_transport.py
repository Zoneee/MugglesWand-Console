"""Run the actual firmware stream worker on host RTOS/socket adapters.

Only the platform and IMU event source are adapted: ImuStream.cpp, its sample
queue, framing, leases and partial-write handling are compiled unchanged.
All generated files live in a temporary directory; sockets bind loopback and
an OS-selected ephemeral port. No test connects to a physical wand.
"""
from pathlib import Path
import json
import os
import select
import shutil
import socket
import subprocess
import tempfile
import time
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[3]
FIRMWARE = PROJECT_ROOT / "2.Firmware" / "MugglesWand-src"
SOURCE = FIRMWARE / "src"

PLATFORM_STUBS = {
    "Arduino.h": r'''
#pragma once
#include <cstdint>
#include <cstring>
#include <cstdio>
#include <chrono>
#include <thread>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <deque>
#include <vector>
#include <algorithm>
struct TestESP { uint64_t getEfuseMac() const { return 0xABCD000102030405ULL; } };
inline TestESP ESP;
using portMUX_TYPE = std::mutex;
#define portMUX_INITIALIZER_UNLOCKED {}
#define portENTER_CRITICAL(p) (p)->lock()
#define portEXIT_CRITICAL(p) (p)->unlock()
constexpr int pdTRUE=1, pdPASS=1;
#define pdMS_TO_TICKS(ms) (ms)
using TaskHandle_t=void*;
struct TestQueue {
    size_t cap, width;
    std::mutex lock;
    std::deque<std::vector<char>> data;
    TestQueue(size_t c,size_t w):cap(c),width(w){}
};
using QueueHandle_t=TestQueue*;
inline QueueHandle_t xQueueCreate(size_t n,size_t w){return new TestQueue(n,w);}
inline int xQueueSend(QueueHandle_t q,const void* p,int){
    std::lock_guard<std::mutex> l(q->lock);
    if(q->data.size()==q->cap)return 0;
    q->data.emplace_back((const char*)p,(const char*)p+q->width);return 1;
}
inline int xQueueReceive(QueueHandle_t q,void* p,int){
    std::lock_guard<std::mutex> l(q->lock);
    if(q->data.empty())return 0;
    memcpy(p,q->data.front().data(),q->width);q->data.pop_front();return 1;
}
inline void xQueueReset(QueueHandle_t q){std::lock_guard<std::mutex> l(q->lock);q->data.clear();}
inline unsigned long millis(){
    static auto t=std::chrono::steady_clock::now();
    return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now()-t).count();
}
inline int xTaskCreatePinnedToCore(void(*fn)(void*),const char*,int,void* arg,int,TaskHandle_t* handle,int){
    *handle=(void*)1;std::thread(fn,arg).detach();return 1;
}
inline void xTaskNotifyGive(TaskHandle_t){}
inline unsigned long ulTaskNotifyTake(int,unsigned long ms){
    std::this_thread::sleep_for(std::chrono::milliseconds(ms));return 0;
}
''',
    "esp_system.h": r'''
#pragma once
#include <atomic>
inline unsigned esp_random(){static std::atomic<unsigned> n{0x12456378};return ++n;}
''',
    "Service/DualPrint.h": "#pragma once\n",
    "Service/EventBus.h": r'''
#pragma once
enum EventID { EVENT_IMU_SET_MUX, EVENT_IMU_RESET_MUX };
namespace EventBus { bool publish(EventID,int=0); }
''',
    "lwip/sockets.h": r'''
#pragma once
#include <sys/socket.h>
#include <netinet/in.h>
#include <unistd.h>
#include <algorithm>
#include <cstdio>
inline int test_bind(int fd,const sockaddr* address,socklen_t size){
    sockaddr_in local=*(const sockaddr_in*)address;
    local.sin_addr.s_addr=htonl(INADDR_LOOPBACK);
    local.sin_port=0; // The OS chooses an unused port, never fixed 8081.
    int result=::bind(fd,(const sockaddr*)&local,size);
    if(result==0){
        socklen_t actual_size=sizeof(local);
        if(::getsockname(fd,(sockaddr*)&local,&actual_size)==0){
            std::printf("PORT %u\n",ntohs(local.sin_port));std::fflush(stdout);
        }
    }
    return result;
}
inline ssize_t test_send(int fd,const void* bytes,size_t size,int flags){
    return ::send(fd,bytes,std::min(size,size_t(11)),flags);
}
#define bind test_bind
#define send test_send
''',
    "runner.cpp": r'''
#include "Service/ImuStream.h"
#include "Service/EventBus.h"
#include "Service/DeviceControl.h"
#include "Service/DeviceControlState.h"
#include "Service/DeviceIdentity.h"
#include "Arduino.h"
#include <atomic>
#include <mutex>
#include <chrono>
#include <thread>
#include <cstdio>
#include <cstring>
std::atomic<unsigned> generation{0};
std::mutex control_mutex;
DeviceControlPolicy::State control;
void apply_later(){
    int mode=control.target;unsigned epoch=control.epoch;
    std::thread([mode,epoch]{
        std::this_thread::sleep_for(std::chrono::milliseconds(70));
        std::lock_guard<std::mutex> lock(control_mutex);
        if(control.epoch!=epoch)return;
        ++generation;imu_stream_on_mode_changed(mode);control.applied(mode,epoch,true);
    }).detach();
}
bool device_control_session_begin(const char*,const char*,uint64_t& id,const char*& error){
    std::lock_guard<std::mutex> lock(control_mutex);
    if(!control.begin(id)){error="busy";return false;}apply_later();return true;
}
bool device_control_session_end(uint64_t id,bool normal,const char*,const char*& error){
    std::lock_guard<std::mutex> lock(control_mutex);
    if(!control.end(id,normal)){error="stale_session";return false;}apply_later();return true;
}
bool device_control_session_started(uint64_t id){std::lock_guard<std::mutex> lock(control_mutex);return control.session==id && control.actual==6 && !control.transitioning;}
bool device_control_session_settled(uint64_t id){std::lock_guard<std::mutex> lock(control_mutex);return control.ended_session==id && control.ended_epoch==control.epoch && !control.transitioning;}
size_t device_control_state_json(char* out,size_t capacity){
    std::lock_guard<std::mutex> lock(control_mutex);
    return snprintf(out,capacity,"{\"actual_mode\":\"%s\",\"recognition_enabled\":true,\"resume_required\":%s}",
        control.actual==2?"recognition":control.actual==6?"capture":"stopped",control.resume_required?"true":"false");
}
namespace EventBus {
bool publish(EventID id,int mode){
    if(id==EVENT_IMU_SET_MUX){++generation;return imu_stream_on_mode_changed(mode);}
    imu_stream_on_mode_changed(-1);return true;
}
}
const char* gesture_model_preprocess_name(){return "legacy100-v1";}
const char* gesture_model_preprocess_hash(){return "legacy100-v1";}
const char* gesture_model_sha256(){return "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";}
const char* gesture_model_bundle_sha256(){return "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";}
const char* gesture_model_kind(){return "builtin";}
const char* APP_POV_library_hash(){return "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc";}
uint32_t gesture_capture_max_motion_ms(){return 4500;}
uint32_t gesture_inference_max_motion_ms(){return 1000;}
float gesture_inference_trigger_threshold(){return 0.6f;}
int main(int argc,char** argv){
    if(argc>1&&!std::strcmp(argv[1],"ota")){
        char json[384];size_t n=device_ota_identity_json(json,sizeof(json),ESP.getEfuseMac(),gesture_model_bundle_sha256(),APP_POV_library_hash(),77);
        if(!n)return 2;
        std::printf("%s",json);return 0;
    }
    if(argc>1){char json[1536];bool hello=!std::strcmp(argv[1],"hello");
        size_t n=imu_stream_capabilities_json(json,hello?512:sizeof(json),hello);
        if(!n) return 2;
        std::printf("%s",json);
        return 0;
    }
    control.actual=control.target=2;
    imu_stream_server_start();
    unsigned seen=0,seq=0;
    while(true){
        unsigned gen=generation;
        if(gen!=seen){seen=gen;seq=0;}
        imu_stream_publish(GestureV2::Frame{seq,uint64_t(seq)*10000,0.12f,-0.34f,0,0});
        ++seq;
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
}
''',
}

CLOCK_HARNESS = r'''
#include "Service/ImuStream.h"
#include <cassert>
#include <iostream>
int main(){
    ImuSampleClock clock;
    for(unsigned i=0;i<450;++i){
        clock.batch(1000+i*10000ULL);
        auto f=clock.sample(static_cast<uint16_t>(65000+i*625));
        assert(f.seq==i && f.t_us==i*10000ULL && f.flags==0);
    }
    clock.batch(4501000);
    auto gap=clock.sample(static_cast<uint16_t>(65000+451*625));
    assert(gap.flags & ImuSampleClock::CLOCK_GAP);
    clock.invalidate();
    auto error=clock.sample(static_cast<uint16_t>(65000+452*625));
    assert(error.flags & ImuSampleClock::SENSOR_ERROR);
    clock.batch(5201000);
    auto ambiguous=clock.sample(static_cast<uint16_t>(65000+453*625));
    assert(ambiguous.flags & ImuSampleClock::CLOCK_GAP);
    clock.reset();
    auto first=clock.sample(12345);
    assert(first.seq==0 && first.t_us==0 && first.flags==0);
    auto duplicate=clock.sample(12345);
    assert(duplicate.t_us==10000 && (duplicate.flags & ImuSampleClock::CLOCK_GAP));
    std::cout << "PASS: actual FIFO clock invariants\n";
}
'''


@unittest.skipUnless(os.name == "posix", "Firmware socket host adapters require POSIX")
class FirmwareTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = shutil.which("g++") or shutil.which("clang++")
        if not cls.compiler:
            raise unittest.SkipTest("Host C++ compiler g++/clang++ is not installed")
        cls.temporary = tempfile.TemporaryDirectory(prefix="wand-firmware-transport-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.work = Path(cls.temporary.name)

    def compile(self, command):
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_actual_fifo_clock_wraps_gaps_errors_and_reset(self):
        harness = self.work / "clock.cpp"
        binary = self.work / "clock"
        harness.write_text(CLOCK_HARNESS)
        self.compile([self.compiler, "-std=c++11", "-Wall", "-Wextra", "-Werror",
                      "-I", str(SOURCE), str(harness), "-o", str(binary)])
        result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_actual_worker_partial_writes_overflow_and_lifecycle(self):
        library = FIRMWARE / ".pio/libdeps/esp32-s3-fh4r2/ArduinoJson/src"
        if not (library / "ArduinoJson.h").is_file():
            self.skipTest("PlatformIO ArduinoJson dependency cache is unavailable; run the firmware dependency setup first")
        stubs = self.work / "platform"
        for name, content in PLATFORM_STUBS.items():
            path = stubs / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        binary = self.work / "transport"
        self.compile([self.compiler, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-pthread",
                      "-I", str(stubs), "-I", str(SOURCE), "-I", str(library),
                      str(SOURCE / "Service/ImuStream.cpp"),
                      str(SOURCE / "Model/GesturePreprocess.cpp"),
                      str(SOURCE / "Model/GesturePreprocessV3.cpp"),
                      str(stubs / "runner.cpp"), "-o", str(binary)])
        caps = json.loads(subprocess.check_output([str(binary), "caps"], text=True))
        self.assertEqual(caps["model_sha256"], "a" * 64)
        self.assertEqual(caps["model_bundle_sha256"], "b" * 64)
        self.assertEqual(caps["pov_library_sha256"], "c" * 64)
        ota_identity = json.loads(subprocess.check_output([str(binary), "ota"], text=True))
        self.assertEqual(caps["device_id"], "000102030405")
        self.assertRegex(caps["device_id"], r"^[0-9a-f]{12}$")
        self.assertEqual(ota_identity["device_id"], caps["device_id"])
        self.assertEqual(ota_identity["model_bundle_sha256"], caps["model_bundle_sha256"])
        self.assertEqual(ota_identity["pov_library_sha256"], caps["pov_library_sha256"])
        self.assertEqual(ota_identity["bindings_revision"], 77)
        self.assertEqual(caps["capture_max_motion_ms"], 4500)
        self.assertEqual(caps["inference_max_motion_ms"], 1000)
        self.assertEqual(caps["trigger_threshold"], 0.6)
        self.assertIn("smooth100-v3", caps["supported_preprocess"])
        process = subprocess.Popen([str(binary)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.stop_child, process)
        ready, _, _ = select.select([process.stdout], [], [], 5)
        self.assertTrue(ready, "Host stream worker did not bind its loopback port")
        address = process.stdout.readline().decode("ascii").strip().split()
        self.assertEqual(address[0], "PORT")
        port = int(address[1])
        sock = self.connect(port)
        self.addCleanup(sock.close)
        stream = sock.makefile("rb")
        self.addCleanup(stream.close)

        def message():
            raw = stream.readline(513)
            self.assertTrue(raw.endswith(b"\n"), raw)
            self.assertLessEqual(len(raw), 512)
            return json.loads(raw)

        hello = message()
        self.assertEqual((hello["type"], hello["protocol"]), ("hello", 2))
        self.assertTrue(hello["session_finish"])
        self.assertEqual(hello["device_control_version"], 4)
        self.assertEqual(hello["capture_preprocess"], "smooth100-v3")
        self.assertEqual(hello["capture_max_motion_ms"], 4500)
        self.assertNotIn("model_bundle_sha256", hello)
        self.assertRegex(hello["capture_preprocess_hash"], r"^[0-9a-f]{64}$")
        self.assertEqual(hello["model_preprocess"], "legacy100-v1")
        sock.sendall(b'{"type":"sta')
        time.sleep(0.02)
        sock.sendall(b'rt","protocol":2}\n{"type":"ping","id":19}\n')
        started = None
        saw_pong = saw_loss = saw_sequence_gap = False
        previous_seq = previous_dropped = None
        last_ping = time.monotonic()
        deadline = time.monotonic() + 30
        samples_seen = 0
        while time.monotonic() < deadline and not (saw_loss and saw_sequence_gap and saw_pong and samples_seen > 10):
            item = message()
            if item["type"] == "started":
                started = item["stream_id"]
            elif item["type"] == "pong":
                saw_pong = True
            elif item["type"] == "sample":
                self.assertIsNotNone(started, "Sample arrived before start acknowledgement")
                self.assertEqual(item["stream_id"], started)
                self.assertEqual(item["t_us"], item["seq"] * 10000)
                self.assertAlmostEqual(item["gx"], 0.12, places=6)
                self.assertAlmostEqual(item["gz"], -0.34, places=6)
                if previous_seq is not None:
                    saw_sequence_gap |= item["seq"] != previous_seq + 1
                    self.assertGreaterEqual(item["dropped"], previous_dropped)
                previous_seq, previous_dropped = item["seq"], item["dropped"]
                samples_seen += 1
                saw_loss |= item["dropped"] > 0
            if time.monotonic() - last_ping > 1:
                sock.sendall(b'{"type":"ping"}\n')
                last_ping = time.monotonic()
        self.assertTrue(saw_loss and saw_sequence_gap and samples_seen > 10 and saw_pong,
                        "Slow socket did not expose producer queue loss with a sequence gap")
        with socket.create_connection(("127.0.0.1", port), timeout=3) as second:
            with second.makefile("rb") as second_stream:
                raw = second_stream.readline(513)
                self.assertTrue(raw.endswith(b"\n"), "Busy response was truncated by a partial send")
                busy = json.loads(raw)
                self.assertEqual((busy["type"], busy["code"]), ("error", "busy"))
        before_finish = time.monotonic()
        sock.sendall(json.dumps({"type": "finish", "id": 77, "session_id": started}).encode() + b"\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            item = message()
            if item["type"] == "finished":
                self.assertEqual(item["id"], 77)
                self.assertEqual(item["actual_mode"], "recognition")
                self.assertFalse(item["resume_required"])
                self.assertGreaterEqual(time.monotonic() - before_finish, .06)
                break
        else:
            self.fail("Firmware did not acknowledge stop")
        sock.sendall(b'{"type":"ping","id":78}\n')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            item = message()
            self.assertNotEqual(item["type"], "sample", "Samples continued after stopped acknowledgement")
            if item["type"] == "pong" and item["id"] == 78:
                break
        else:
            self.fail("Firmware did not answer ping after stop")
        sock.sendall(b'{"type":"start"}\n')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            item = message()
            self.assertNotEqual(item["type"], "sample", "Restarted stream sent a sample before started")
            if item["type"] == "started":
                self.assertNotEqual(item["stream_id"], started)
                second_session = item["session_id"]
                break
        else:
            self.fail("Firmware did not acknowledge a new stream")
        # An old finish must not stop the new owner's producer.
        sock.sendall(json.dumps({"type": "finish", "id": 91, "session_id": started}).encode() + b"\n")
        saw_stale = False
        while True:
            item = message()
            if item["type"] == "error" and item["id"] == 91:
                self.assertEqual(item["code"], "stale_session")
                saw_stale = True
            if saw_stale and item["type"] == "sample":
                self.assertEqual(item["stream_id"], second_session)
                break
        sock.sendall(json.dumps({"type": "abort", "id": 92, "session_id": second_session}).encode() + b"\n")
        while True:
            item = message()
            if item["type"] == "aborted":
                self.assertEqual(item["id"], 92)
                self.assertEqual(item["actual_mode"], "stopped")
                self.assertTrue(item["resume_required"])
                break
        sock.sendall(b'{"type":"start"}\n')
        while message()["type"] != "started":
            pass
        sock.sendall(b'{"type":"stop","id":93}\n')
        while True:
            item = message()
            if item["type"] == "stopped":
                self.assertEqual(item["id"], 93)
                break

    @staticmethod
    def connect(port):
        deadline = time.monotonic() + 3
        while True:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=3)
                return sock
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    @staticmethod
    def stop_child(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


if __name__ == "__main__":
    unittest.main()
