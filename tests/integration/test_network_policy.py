"""Compile the production policy, no radio or device traffic."""
from pathlib import Path
import subprocess
import tempfile
import unittest

SERVICE = Path(__file__).resolve().parents[4]/"2.Firmware/MugglesWand-src/src/Service"


def run_cpp(code, *sources):
    with tempfile.TemporaryDirectory() as folder:
        binary = Path(folder)/"network"
        subprocess.run(["g++","-std=c++11","-Wall","-Wextra","-Werror","-Wno-unused-parameter","-Wno-unused-function","-I",str(SERVICE),
                        "-x","c++","-",*[str(SERVICE/s) for s in sources],"-o",str(binary)],
                       input=code, text=True, check=True)
        return subprocess.check_output([str(binary)], text=True, cwd=folder)


class RadioPolicyTests(unittest.TestCase):
    def test_driver_calls_and_interface_ownership(self):
        stubs = (Path(__file__).resolve().parents[1] / "fixtures/network_radio_host.cpp").read_text()
        code = (SERVICE/"AP.cpp").read_text()
        body = "\n".join(line for line in code.splitlines() if not line.startswith("#include"))
        run_cpp(stubs + "\n" + body + r"""
int main(){
    network_init();
    assert(radio==WIFI_STA && starts==1 && attempt && conf.sta.channel==6);
    arduino_event_t disconnected{ARDUINO_EVENT_WIFI_STA_DISCONNECTED,{{200}}};
    on_wifi_event(&disconnected);
    network_poll();
    assert(!attempt);
    nowMs=999; network_poll();assert(starts==1);
    nowMs=1000;network_poll();assert(starts==2 && conf.sta.channel==0);
    online=true;attempt=false;network_poll();assert(network_is_sta_connected());
    espnow_toggle();assert(peer==-1);
    on_wifi_event(&disconnected); // stale event across the switch
    network_select(false,"button");
    assert(radio==WIFI_AP && peer==WIFI_IF_AP && !online && aborts==1);
    assert(network_history().status().losses==0);
    uint8_t hb=0;
    assert(espnow_send_data(&hb,1));
    assert(!espnow_send_data(&hb,1));
    OnDataSent(nullptr,ESP_NOW_SEND_SUCCESS);
    assert(espnow_send_data(&hb,1));
    OnDataSent(nullptr,ESP_NOW_SEND_SUCCESS);
    for(int i=0;i<1000;i++){
        nowMs+=1000; clientCount=i%4; network_poll();
        assert(ap_is_running() && !network_is_sta_enabled() && starts==2);
    }
    network_select(false,"console");assert(aborts==1);
    network_select(true,"button");assert(peer==-1 && starts==3);
    ch=1;online=true;attempt=false;network_poll();
    assert(peer==WIFI_IF_STA && network_is_sta_connected());
    nowMs+=500; online=false;on_wifi_event(&disconnected);network_poll();
    assert(!network_is_sta_connected());
    assert(network_history().status().lastReason==200 && network_history().status().losses==1);
    nowMs+=1000;network_poll();assert(starts==4);
    nowMs+=270;attempt=false;online=true;network_poll();
    assert(network_history().status().recovery==1270);
    apFail=true;network_select(false,"button");assert(!ap_is_running());
    apFail=false;nowMs+=1000;network_poll();assert(ap_is_running() && starts==4);
    auto snap=network_history().status();
    assert(snap.losses==1 && snap.lastReason==200 && snap.mode==net::Mode::AP);
    network_suspend("ota");
    network_select(true,"button"); nowMs+=90000;network_poll();
    assert(radio==WIFI_OFF && starts==4);
    assert(network_history().status().losses==1);
}
""")

    def test_event_ring_wraps_with_cursor_and_original_reason(self):
        run_cpp(r"""
#include "NetworkHistory.h"
#include <cassert>
int main(){
    net::History history;
    net::Page page;
    for(unsigned i=1;i<=80;i++) history.append(100*i,"disconnect",60000,45000,200);
    history.page(0,page);
    assert(page.oldest==17 && page.count==8);
    for(unsigned i=17; i<=80; i+=8) {
        history.page(i-1,page);
        assert(page.count==8 && page.events[7].seq==i+7);
        assert(page.events[0].at==100*i && page.events[0].reason==200);
    }
    history.page(80,page);assert(page.count==0);
    history.page(UINT32_MAX,page);assert(page.count==0);
}
""")

    def test_boot_switch_failure_and_late_events(self):
        run_cpp(r"""
#include "NetworkPolicy.h"
#include <cassert>
using namespace net;
int main(){
    Policy p;
    p.boot(false,0);
    assert(!p.select(Mode::STA,0) && p.mode==Mode::AP);
    assert(p.start(0) && !p.start(1));
    assert(p.fail(100) && !p.start(1099) && p.start(1100));
    assert(p.up(1200) && !p.start(999999));
    p.boot(true,0);
    assert(p.mode==Mode::STA && p.start(0));
    assert(p.up(1) && !p.select(Mode::STA,2));
    unsigned old=p.epoch;
    assert(p.select(Mode::AP,3) && !p.accepts(old));
    assert(p.start(4) && p.up(5));
    for (unsigned i=0;i<10000000;i+=200) {
        assert(!p.start(i) && !p.expired(i) && p.mode==Mode::AP);
    }
    for(unsigned i=0;i<1000;i++){
        assert(p.select(Mode::STA,i) && p.start(i) && p.fail(i));
        old=p.epoch;
        assert(p.select(Mode::AP,i) && p.start(i));
        assert(!p.accepts(old) && p.mode==Mode::AP);
    }
    p.suspend();
    assert(!p.start(9999999) && !p.select(Mode::STA,9000) && !p.up(10));
}""")

    def test_backoff_timeout_stable_reset_and_rollover(self):
        run_cpp(r"""
#include "NetworkPolicy.h"
#include <cassert>
using namespace net;
int main(){
    Policy p;
    uint32_t now=0xfffffc00;
    p.boot(true,now);
    const unsigned waits[]={1,2,4,8,15,30,30,30};
    for(auto wait:waits){
        assert(p.start(now) && !p.start(now+1));
        assert(!p.expired(now+14999) && p.expired(now+15000));
        now+=15000;
        assert(p.fail(now) && !p.fail(now+1));
        assert(p.wait(now)==wait*1000 && !p.start(now+wait*1000-1));
        now+=wait*1000;
    }
    assert(p.start(now) && p.up(now));
    p.stable(now+59999); assert(p.failures>0);
    p.stable(now+60000); assert(!p.failures);
    assert(p.fail(now+60001) && p.wait(now+60001)==1000);
    assert(p.start(now+61001) && p.up(now+61002));
    assert(p.fail(now+61003) && p.wait(now+61003)==2000);
}""")
