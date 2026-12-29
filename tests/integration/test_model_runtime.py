"""Real subprocess cancellation without loading TensorFlow or contacting a device."""
from __future__ import annotations
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

TOOL=Path(__file__).resolve().parents[2]
if str(TOOL) not in sys.path:sys.path.insert(0,str(TOOL))
from tests.unit import test_model_package as fixtures
from console.inference import model_runtime
from console.inference.model_runtime import InferenceClient


class RuntimeCancellationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.PackageTests();self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root;self.path=self.fixture.path
        self.cancel=threading.Event()

    def worker(self, ready=False):
        executable=self.root/'model_runtime.py'
        self.pid_path=self.root/'child.pid';self.request_path=self.root/'request-received'
        source=f'#!{sys.executable}\nimport os,time,json,sys\nfrom pathlib import Path\n'
        source+=f'Path({str(self.pid_path)!r}).write_text(str(os.getpid()))\n'
        if ready:
            source+=f'print(json.dumps({{"type":"ready","bundle_hash":{self.fixture.manifest["model_bundle_sha256"]!r}}}),flush=True)\n'
            source+='sys.stdin.readline()\n'
            source+=f'Path({str(self.request_path)!r}).write_text("received")\n'
        source+='while True: time.sleep(.1)\n'
        executable.write_text(source)
        scripts = patch.object(model_runtime, 'python_module',
                               return_value=[sys.executable, str(executable)])
        scripts.start()
        self.addCleanup(scripts.stop)
        return Path(sys.executable)

    def wait_for(self, predicate):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline and not predicate():time.sleep(.01)
        self.assertTrue(predicate())

    def test_silent_startup_is_cancelled_promptly_and_child_reaped(self):
        worker=self.worker();errors=[]
        def start():
            try:InferenceClient(self.path,python=worker,timeout=60,cancel=self.cancel)
            except Exception as error:errors.append(error)
        thread=threading.Thread(target=start);thread.start()
        self.wait_for(self.pid_path.exists)
        pid=int(self.pid_path.read_text());began=time.monotonic();self.cancel.set();thread.join(2)
        self.assertFalse(thread.is_alive(),'startup ignored cancellation')
        self.assertLess(time.monotonic()-began,2)
        self.assertEqual(len(errors),1);self.assertIn('取消',str(errors[0]))
        if os.name == "posix":
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_pending_inference_cancellation_closes_session_and_prevents_reuse(self):
        worker=self.worker(ready=True)
        client=InferenceClient(self.path,python=worker,cancel=self.cancel);self.addCleanup(client.close)
        errors=[]
        def infer():
            try:client.infer([[0.,0.]]*100)
            except Exception as error:errors.append(error)
        thread=threading.Thread(target=infer);thread.start()
        self.wait_for(self.request_path.exists)
        self.cancel.set();thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors),1);self.assertIn('取消',str(errors[0]))
        self.assertIsNotNone(client.process.poll())
        with self.assertRaisesRegex(RuntimeError,'关闭'):
            client.infer([[0.,0.]]*100)

    def test_already_cancelled_start_never_launches_a_child(self):
        worker=self.worker();self.cancel.set()
        with self.assertRaisesRegex(RuntimeError,'取消'):
            InferenceClient(self.path,python=worker,cancel=self.cancel)
        self.assertFalse(self.pid_path.exists())


if __name__=='__main__':unittest.main()
