"""Exercise the exact firmware policy without a radio, flash or an attached wand."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import runtime_log as log
from device_client import DeviceError, UnsupportedDevice

SRC = Path(__file__).resolve().parents[3] / '2.Firmware/MugglesWand-src/src'


class RuntimeFirmware(unittest.TestCase):
    def test_pov_deadline_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'test'
            subprocess.run(['g++', '-std=c++17', '-I', str(SRC), '-x', 'c++', '-', '-o', str(exe)],
                           input=r"""
#include "APP/Sweep.h"
#include "Service/RuntimeLog.h"
#include <cassert>
int main() {
    Sweep s;
    s.enter(0);
    assert(!s.motion(10, 0.4f));
    for(unsigned i=20;i<=210;i+=10) assert(!s.motion(i,0));
    assert(!s.motion(220,0.25f)); // interrupted before 200ms
    for(unsigned i=230;i<=430;i+=10) assert(!s.motion(i,0));
    assert(s.armed && s.motion(440,0.21f));
    for(unsigned i=450;i<16000;i+=10) assert(!s.motion(i,i%20 ? 0 : 1));
    assert(!s.expired(15000)); // never abort an already running animation
    s.enter(0xfffffff0);
    assert(!s.expired(9983) && s.expired(9984));
    s.enter(0);
    s.motion(10,0);s.motion(500,0);assert(!s.armed); // gap
    assert(!s.motion(10001,1));
    rt::Event entries[256];
    for(auto n:{64,256}) {
        rt::History h{entries, unsigned(n)};
        for(int i=0;i<300;i++) h.append({});
        assert(h.oldest()==301-n && !h.find(300-n) && h.find(300)->seq==300);
        assert(h.find(h.oldest())->seq==h.oldest());
    }
    rt::Ticket gate;
    assert(!gate.claim(42,43,1));
    assert(gate.claim(42,42,1) && !gate.claim(42,42,1));
    assert(!gate.claim(42,42,3) && gate.claim(42,42,2));
}
""", text=True, check=True)
            subprocess.run([str(exe)], check=True)


ID = "abcdef123456"


class Simulated:
    def __init__(self):
        self.count, self.boot, self.actions = 300, 42, []
        self.lost = False
        self.result = None

    def request(self, method, path, body=None):
        data = dict(runtime_version=1, secret="private", boot_id=self.boot, capacity=256, dropped=0,
                    oldest=max(1,self.count-255), newest=self.count, device_id=ID, mode="recognition",
                    phase="idle", uptime_ms=1000, next_request_id=len(self.actions)+1,
                    bindings_revision=8, receipt=self.result)
        if method=="GET":
            if path=="/api/runtime/status":
                return data
            if path=="/api/capabilities":
                return dict(runtime_version=1,device_id=ID)
            assert path.startswith("/api/runtime/events?after=")
            n=max(data["oldest"],int(path.split("=")[-1])+1)
            return dict(data,events=[dict(ms=i*10,seq=i,source="tool",category="light",code="render",
                                  light="Nox",function="none",macro="private",gesture=2,trigger_id=1,level="info")
                                  for i in range(n,min(n+12,self.count+1))])
        assert method=="POST"
        self.actions.append((path,body))
        self.result=dict(request_id=body["request_id"],client_token=body["client_token"],
                         outcome="stopped" if path=="/api/effects/stop" else "executed",trigger_id=0 if path=="/api/effects/stop" else 3,function_ok=True,light_ok=True)
        if self.lost:
            if self.lost=="restart":
                self.boot+=1
            raise DeviceError("timeout")
        return dict(self.result,device_id=ID,boot_id=self.boot)


class RuntimeProtocol(unittest.TestCase):
    def test_incremental_reconnect_wrap_and_limits(self):
        fake=Simulated()
        feed=log.Feed()
        for _ in range(2):
            feed.accept(*log.read_batch(fake,ID,feed.cursor))
        self.assertEqual((feed.gaps,len(feed.rows)),(44,256))
        fake.count=600
        feed.accept(*log.read_batch(fake,ID,feed.cursor))
        self.assertEqual((feed.gaps,len(feed.rows)),(88,512))
        for boot in range(43,51):
            fake.boot=boot
            fake.count=256
            feed.accept(*log.read_batch(fake,ID,feed.cursor))
        self.assertEqual(len(feed.rows),2000)
        self.assertEqual(feed.cursor,(ID,50,256))

    def test_lost_reply_read_only_reconciliation(self):
        fake=Simulated()
        fake.lost=True
        self.assertEqual(log.execute(fake,ID,8,"trigger",12)["trigger_id"],3)
        self.assertEqual(len(fake.actions),1)
        fake.lost="restart"
        with self.assertRaisesRegex(DeviceError,"未重发"):
            log.execute(fake,ID,8,"preview",1,{"id":1})
        self.assertEqual(len(fake.actions),2)

    def test_preflight_and_legacy(self):
        fake=Simulated()
        for args in [(ID,7,"trigger",1), ("000000000000",8,"trigger",1), (ID,8,"trigger",13)]:
            with self.assertRaises(DeviceError):
                log.execute(fake,*args)
        self.assertFalse(fake.actions)
        def legacy(*_):
            raise UnsupportedDevice("missing")
        fake.request=legacy
        with self.assertRaisesRegex(UnsupportedDevice,"4.3"):
            log.execute(fake,ID,8,"trigger",1)

    def test_no_fake_confidence_and_result_vocabulary(self):
        fake=Simulated()
        info,rows=log.read_batch(fake,ID,("",None,0))
        self.assertNotIn("private",str((info,rows)))
        self.assertNotIn("置信度",str(log.fields(rows[0])))
        cnn=dict(rows[0],source="model",category="cnn",code="below_threshold",a=437000,b=600000,c=4600)
        self.assertIn("43.70%",str(log.fields(cnn)))
        self.assertIn("未执行绑定",str(log.fields(cnn)))
        self.assertIn("对端执行未确认",str(log.fields(dict(rows[0],code="sent_unconfirmed"))))
