"""Compile and execute the portable firmware state policy, without a device."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[3] / "2.Firmware/MugglesWand-src/src"
HARNESS = r'''
#include "Service/DeviceControlState.h"
#include <cassert>
using DeviceControlPolicy::State;
void acknowledge(State& s){assert(s.applied(s.target,s.epoch,true));}
int main(){
 State s; s.request(s.base()); acknowledge(s); assert(s.recognizing());
 assert(s.begin(1)); auto old=s.epoch; assert(!s.recognizing()); acknowledge(s);
 assert(s.end(1,true)); assert(!s.applied(6,old,true)); acknowledge(s); assert(s.recognizing());
 assert(s.begin(2)); acknowledge(s); s.preferences(false,false);
 assert(s.end(2,true)); acknowledge(s); assert(s.actual==-1 && !s.recognizing());
 s.preferences(true,true); acknowledge(s); assert(s.recognizing());
 assert(s.begin(3)); acknowledge(s); assert(s.end(3,false)); acknowledge(s);
 assert(s.resume_required && s.recognition && s.actual==-1);
 assert(s.begin(4)); acknowledge(s); assert(!s.end(3,true)); assert(s.session==4);
 assert(s.end(4,true)); acknowledge(s); assert(s.resume_required && s.actual==-1);
 assert(s.resume()); acknowledge(s); assert(s.recognizing());
 s.request(3); acknowledge(s); assert(!s.begin(5));
 s.preferences(false,true); acknowledge(s); assert(s.actual==-1);
 auto stale=s.epoch; s.request(2); auto newer=s.epoch; s.request(-1);
 assert(!s.applied(2,newer,true)); assert(!s.applied(-1,stale,true)); acknowledge(s);
 // A complete reboot reloads preferences but not an interruption latch.
 State reboot; reboot.recognition=s.recognition; reboot.debug=s.debug;
 reboot.request(reboot.base()); acknowledge(reboot);
 assert(!reboot.resume_required && reboot.actual==-1 && reboot.debug);
}
'''

class DeviceControlPolicyTests(unittest.TestCase):
    def test_real_policy_restoration_preferences_aborts_and_epochs(self):
        compiler = shutil.which("g++") or shutil.which("clang++")
        if not compiler:
            self.skipTest("C++ compiler unavailable")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "test.cpp"
            binary = Path(directory) / "test"
            source.write_text(HARNESS)
            built = subprocess.run([compiler, "-std=c++11", "-Wall", "-Wextra", "-Werror", "-I", str(SOURCE), str(source), "-o", str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(built.returncode, 0, built.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
