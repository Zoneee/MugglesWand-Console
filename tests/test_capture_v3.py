"""V3 capture keeps raw evidence and continuous filter seeds with local transport."""
import copy
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from capture_v3 import CaptureSession
import capture_v3
from preprocessing_v3 import Filter, preprocess
import dataset_v3 as data
from test_capture_v2 import LocalV2Wand,frame

class CaptureV3Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.events=[]
        self.session=CaptureSession('ignored',self.root,0,5,'manual',self.emit)
        self.session.started=True;self.session.stream_id='s';data.ensure_dataset(self.root)
    def emit(self,event,**payload):self.events.append((event,payload))
    def command(self,value):self.session.command(value);self.session._commands()
    def feed(self,values):
        for value in values:self.session._on_frame(value)
    def wait(self,predicate,timeout=4):
        end=time.monotonic()+timeout
        while not predicate()and time.monotonic()<end:time.sleep(.01)
        self.assertTrue(predicate())
    def test_manual_preserves_raw_and_seed_reproduces_live_filter(self):
        prefix=[frame(i,.5)for i in range(60)]
        body=[frame(i,.2)for i in range(60,110)]
        original=copy.deepcopy(body)
        self.feed(prefix);seed=self.session.filter.state
        self.command('begin');self.feed(body);self.command('end')
        preview=self.session.preview
        self.assertEqual(preview['frames'],original)
        self.assertEqual(preview['initial_state'],seed)
        expected=preprocess(body,manual=True,initial_state=seed)
        self.assertEqual(preview['filtered_frames'],expected['filtered_frames'])
        self.assertEqual(preview['features'],expected['features'])
        self.assertFalse((self.root/'0.csv').exists())
        self.command('save');self.assertEqual(data.validate_dataset(self.root)['counts']['0'],1)
    def test_five_second_window_is_not_cut_at_v2_limit_and_live_view_holds_it(self):
        self.session=CaptureSession('ignored',self.root,0,5,'manual',self.emit,max_seconds=5)
        self.session.started=True;self.session.stream_id='s'
        self.command('begin');self.feed([frame(i,.3)for i in range(502)])
        self.assertEqual(self.session.state,'preview')
        self.assertEqual(self.session.preview['duration_ms'],5000)
        self.assertEqual(len(self.session.preview['frames']),501)
        self.assertGreaterEqual(len(self.session.view),501)
        self.assertEqual(self.session.count,0)
    def test_gap_rejects_current_then_clean_retry_can_save(self):
        self.command('begin');self.feed([frame(i)for i in range(20)])
        self.feed([frame(25)]);self.command('end')
        self.assertEqual(self.session.preview['status'],'rejected')
        self.command('save');self.assertEqual(self.session.count,0)
        self.command('retry');self.feed([frame(26),frame(27)])
        self.command('begin');self.feed([frame(i)for i in range(28,60)]);self.command('end');self.command('save')
        self.assertEqual(self.session.count,1)
    def test_automatic_event_and_saved_features_replay_exactly(self):
        self.session=CaptureSession('ignored',self.root,0,5,'auto',self.emit)
        self.session.started=True;self.session.stream_id='s'
        self.feed([frame(i,0)for i in range(30)]+[frame(i,.6)for i in range(30,80)]+[frame(i,0)for i in range(80,125)])
        self.assertEqual(self.session.count,1)
        saved=data.load_attempts(self.root,0)[0]
        self.assertEqual(saved['features'],preprocess(saved['frames'],initial_state=saved['initial_state'])['features'])
    def test_known_v2_raw_socket_stream_is_accepted_and_emits_raw_plus_filtered(self):
        cancel=threading.Event();errors=[]
        with LocalV2Wand()as server:
            session=CaptureSession('127.0.0.1',self.root,2,1,'manual',self.emit,port=server.port)
            def run():
                try:session.run(cancel)
                except Exception as error:errors.append(error)
            worker=threading.Thread(target=run);worker.start();self.wait(lambda:session.started)
            server.send_frames([frame(i,.5)for i in range(30)])
            self.wait(lambda:session._processed_sample==30)
            session.command('begin');self.wait(lambda:session.state=='recording')
            server.send_frames([frame(i,.1)for i in range(30,80)])
            self.wait(lambda:len(session.recording)==50)
            session.command('end');self.wait(lambda:session.state=='preview')
            session.command('save');worker.join(4)
            self.assertFalse(worker.is_alive());self.assertEqual(errors,[])
        views=[payload for event,payload in self.events if event=='frames']
        self.assertTrue(views)
        for view in views:
            self.assertEqual(len(view['frames']),len(view['filtered_frames']))
            self.assertIn('initial_state',view)
        self.assertEqual(data.scan_dataset_v3(self.root)[2].count,1)

    def test_auto_sample_watchdog_ignores_continuous_pongs_before_first_and_midmotion(self):
        for moving in (False,True):
            with self.subTest(moving=moving):
                errors=[];directory=self.root/str(moving)
                with LocalV2Wand()as server,patch.object(capture_v3,'TIMEOUT_SECONDS',.18),patch.object(capture_v3,'PING_SECONDS',.025),patch.object(capture_v3,'POLL_SECONDS',.01):
                    session=CaptureSession('127.0.0.1',directory,0,1,'auto',self.emit,port=server.port)
                    def run():
                        try:session.run(threading.Event())
                        except Exception as error:errors.append(error)
                    worker=threading.Thread(target=run);worker.start();self.wait(lambda:session.started)
                    if moving:
                        server.send_frames([frame(i,0)for i in range(30)]+[frame(i,.6)for i in range(30,60)])
                        self.wait(lambda:session.segmenter.active)
                    worker.join(3);self.assertFalse(worker.is_alive());self.assertFalse(session.reader_thread.is_alive())
                    self.wait(lambda:any(p['type']=='stop'for p in server.commands))
                    self.assertGreaterEqual(sum(p['type']=='ping'for p in server.commands),2)
                self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],TimeoutError)
                self.assertEqual(data.scan_dataset_v3(directory)[0].count,0)
                if moving:self.assertEqual(data.load_attempts(directory,0)[0]['status'],'interrupted')

if __name__=='__main__':unittest.main()
