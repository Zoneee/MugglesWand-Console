"""Trial boundary and promotion tests; deterministic local model worker fixtures."""
import copy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from console.inference.trial import TrialSession,load_trials,summarize_trials
from console.capture.smooth_preprocessing import PROFILE_ID,PROFILE_HASH,preprocess
from console.capture.raw_preprocessing import PROFILE_ID as V2_ID,PROFILE_HASH as V2_HASH
from console.storage import gesture_dataset as data
from console.storage.io import atomic_write, json_document
from console.capture import session as capture_v3
from tests.fixtures.capture import frame,LocalV2Wand

class FakeClient:
    def __init__(self,profile=PROFILE_ID,block=False):
        self.manifest={'preprocess_id':profile,'preprocess_hash':PROFILE_HASH if profile==PROFILE_ID else V2_HASH,
                       'model_sha256':'fixture-model','trigger_threshold':.6,'runtime_policy':{'max_seconds':3}}
        self.bundle_hash='fixture-bundle';self.calls=[];self.started=threading.Event();self.release=threading.Event()
        if not block:self.release.set()
    def infer(self,features):
        self.calls.append(copy.deepcopy(features));self.started.set()
        if not self.release.wait(4):raise TimeoutError('fixture inference timeout')
        return {'predicted':0,'confidence':.9,'threshold':.6,'would_trigger':True,'scores':[.9]+[.008]*12,
                'top2':[{'class':0,'score':.9},{'class':1,'score':.008}],'bundle_hash':self.bundle_hash}
    def close(self):self.release.set()

class TrialTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.events=[];self.client=FakeClient()
        self.session=self.make(self.client)
    def make(self,client,max_seconds=3):
        session=TrialSession('ignored',self.root,0,self.root/'model.json',self.emit,
                             max_seconds=max_seconds,inference_client=client)
        session._alive=True;session._cancel=threading.Event();session.started=True;session.stream_id='s'
        session._prepare_model()
        self.addCleanup(self.close_session,session)
        return session
    def close_session(self,session):
        session._alive=False;session.client.close();session._executor.shutdown(wait=True,cancel_futures=True)
    def emit(self,event,**payload):self.events.append((event,payload))
    def command(self,name):self.session.command(name);self.session._commands()
    def feed(self,values):
        for value in values:self.session._on_frame(value)
    def wait(self,predicate,timeout=4):
        end=time.monotonic()+timeout
        while not predicate()and time.monotonic()<end:time.sleep(.01)
        self.assertTrue(predicate())
    def result(self):
        self.wait(lambda:any(event=='trial_result'for event,_ in self.events))
        return [payload['result']for event,payload in self.events if event=='trial_result'][-1]
    def prepare(self):self.feed([frame(i,0)for i in range(30)]);self.command('begin')
    def test_no_auto_segment_can_have_correct_manual_diagnostic_without_success(self):
        self.prepare();self.feed([frame(i,.02)for i in range(30,70)]);self.command('end')
        self.feed([frame(i,0)for i in range(70,100)])
        result=self.result()
        self.assertEqual(result['automatic'],{'status':'none','success':False})
        self.assertEqual(result['manual_diagnostic']['classification']['predicted'],0)
        self.assertEqual(result['candidates'],[])
        self.assertEqual(len(result['post_context']['frames']),30)
        self.assertEqual(result['intent']['end_seq'],69)
        self.assertFalse(data.is_v3(self.root));self.assertFalse(list(self.root.glob('*.csv')))
    def test_one_real_auto_segment_uses_its_own_range_and_threshold(self):
        self.prepare();self.feed([frame(i,.6)for i in range(30,90)]);self.command('end')
        self.feed([frame(i,0)for i in range(90,120)])
        result=self.result()
        self.assertEqual(result['automatic'],{'status':'single','success':True})
        candidate=result['candidates'][0]
        expected=preprocess(candidate['frames'],initial_state=candidate['model_initial_state'])
        self.assertEqual(candidate['features'],expected['features'])
        self.assertEqual(candidate['filtered_frames'],expected['filtered_frames'])
        self.assertLess(candidate['frames'][0]['seq'],result['intent']['begin_seq'])
        self.assertEqual(len(result['plot_frames']),len(result['plot_filtered_frames']))
        self.assertEqual(result['model']['bundle_hash'],'fixture-bundle')
    def test_multiple_auto_segments_are_not_selected_for_a_flattering_score(self):
        self.prepare();self.feed([frame(i,.6)for i in range(30,50)]+[frame(i,0)for i in range(50,120)]+[frame(i,.6)for i in range(120,140)])
        self.command('end');self.feed([frame(i,0)for i in range(140,170)])
        result=self.result()
        self.assertEqual(len(result['candidates']),2)
        self.assertEqual(result['automatic'],{'status':'multiple','success':False})
        saved=data.promote_trial(self.root,result,0,confirmed_single=True)
        self.assertTrue(saved['training_only']);self.assertEqual(saved['frames'],result['intent']['frames'])
    def test_late_auto_completion_never_rewrites_frozen_result(self):
        self.prepare();self.feed([frame(i,6)for i in range(30,90)]);self.command('end')
        self.feed([frame(i,0)for i in range(90,120)])
        result=self.result();original=copy.deepcopy(result)
        self.assertEqual(result['automatic']['status'],'none')
        self.feed([frame(i,0)for i in range(120,170)])
        self.assertGreaterEqual(len(self.session._catalog),1)
        self.assertEqual(len([e for e,_ in self.events if e=='trial_result']),1)
        self.assertEqual(load_trials(self.root)[0],original)
    def test_retry_discards_late_worker_result_but_preserves_raw_trial(self):
        client=FakeClient(block=True);self.session=self.make(client)
        self.prepare();self.feed([frame(i,.02)for i in range(30,70)]);self.command('end');self.feed([frame(i,0)for i in range(70,100)])
        self.assertTrue(client.started.wait(2));self.command('retry');client.release.set()
        self.wait(lambda:self.session._future.done())
        self.assertFalse(any(event=='trial_result'for event,_ in self.events))
        retained=load_trials(self.root)
        self.assertEqual(len(retained),1);self.assertEqual(retained[0]['diagnostic_status'],'cancelled')
        self.assertEqual(len(retained[0]['intent']['frames']),40)
    def test_v2_model_uses_raw_plot_and_fixed_auto_policy(self):
        self.session=self.make(FakeClient(V2_ID),max_seconds=5)
        self.assertEqual(self.session._model_info['max_seconds'],3)
        self.prepare();self.feed([frame(i,.6)for i in range(30,90)]);self.command('end');self.feed([frame(i,0)for i in range(90,120)])
        result=self.result()
        self.assertEqual(result['plot_frames'],result['plot_filtered_frames'])
        self.assertEqual(result['candidates'][0]['frames'],result['candidates'][0]['filtered_frames'])
    def test_v3_uses_selected_duration_not_training_bundle_duration(self):
        self.session=self.make(FakeClient(),max_seconds=5)
        self.assertEqual(self.session.auto.max_seconds,5)
        self.assertEqual(self.session._model_info['max_seconds'],5)

    def test_selected_model_pin_change_is_rejected_before_transport_start(self):
        session=TrialSession('must-not-connect',self.root,0,self.root/'model.json',self.emit,inference_client=FakeClient())
        session.expected_model_bundle='different-package'
        with self.assertRaises(ValueError):session.run(threading.Event())
        self.assertFalse(session.started)

    def test_trial_summary_counts_only_actual_auto_outcomes_in_separate_groups(self):
        model=copy.deepcopy(self.session._model_info)
        def write(name,status='complete',diagnostic='complete',auto='single',predicted=0,confidence=.9,seconds=3):
            record={'id':name,'created_at':name,'model':{**model,'max_seconds':seconds},'status':status,
                    'diagnostic_status':diagnostic,'expected_gesture':0,'automatic':{'status':auto,'success':True},
                    'manual_diagnostic':{'classification':{'predicted':0,'confidence':.99,'would_trigger':True}},
                    'candidates':[{'classification':{'predicted':predicted,'confidence':confidence}}] if auto=='single'else[]}
            atomic_write(self.root/'.gesture-trainer/trials'/f'{name}.json',json_document(record, sort_keys=True))
        write('correct');write('wrong',predicted=2);write('rejected',confidence=.5)
        write('none',auto='none');write('multiple',auto='multiple');write('bad-data',status='invalid')
        write('cancelled',diagnostic='cancelled');write('pending',diagnostic='pending');write('long-policy',seconds=5)
        result=summarize_trials(self.root,bundle_hash=model['bundle_hash'],max_seconds=3)
        self.assertEqual(len(result['groups']),1)
        group=result['groups'][0]
        self.assertEqual(group['counts'],{'correct':1,'wrong':1,'rejected':1,'no_segment':1,'multiple':1,'invalid':1,'cancelled':1,'pending':1})
        self.assertEqual(group['valid_trials'],5);self.assertEqual(group['all_finalized'],6);self.assertEqual(group['success_rate'],.2)
        self.assertEqual(len(summarize_trials(self.root)['groups']),2)
    def test_duration_limit_is_warning_and_explicit_confirmed_promotion_is_allowed(self):
        self.session=self.make(FakeClient(),max_seconds=1)
        self.prepare();self.feed([frame(i,.02)for i in range(30,131)])
        self.feed([frame(i,0)for i in range(131,161)])
        result=self.result()
        self.assertTrue(result['intent']['ended_by_limit']);self.assertTrue(result['intent']['complete'])
        self.assertEqual(result['status'],'complete')
        with self.assertRaises(data.DatasetError):data.promote_trial(self.root,result,0,max_seconds=1,confirmed_single=False)
        saved=data.promote_trial(self.root,result,0,max_seconds=1,confirmed_single=True)
        self.assertEqual(saved['duration_ms'],1000)
    def test_quality_error_disallows_whole_intent_promotion(self):
        self.prepare();self.feed([frame(i,.4)for i in range(30,50)]+[frame(55,.4)])
        self.command('end');self.feed([frame(i,0)for i in range(56,86)])
        result=self.result();self.assertFalse(result['intent']['complete']);self.assertFalse(result['automatic']['success'])
        with self.assertRaises(data.DatasetError):data.promote_trial(self.root,result,0)

    def test_bad_post_context_invalidates_auto_outcome_not_complete_manual_evidence(self):
        self.prepare();self.feed([frame(i,.02)for i in range(30,70)]);self.command('end')
        self.feed([frame(70,0,flags=1)]+[frame(i,0)for i in range(71,100)])
        result=self.result()
        self.assertTrue(result['intent']['complete']);self.assertEqual(result['status'],'complete')
        self.assertTrue(result['post_context']['invalid_reasons'])
        self.assertEqual(result['automatic'],{'status':'invalid','success':False})
        self.assertEqual(result['manual_diagnostic']['classification']['predicted'],0)
        saved=data.promote_trial(self.root,result,0,confirmed_single=True)
        self.assertEqual(saved['status'],'saved')

    def test_trial_sample_watchdog_ignores_pongs_before_first_and_midmotion(self):
        for moving in(False,True):
            with self.subTest(moving=moving):
                errors=[];directory=self.root/str(moving)
                with LocalV2Wand()as server,patch.object(capture_v3,'TIMEOUT_SECONDS',.18),patch.object(capture_v3,'PING_SECONDS',.025),patch.object(capture_v3,'POLL_SECONDS',.01):
                    session=TrialSession('127.0.0.1',directory,0,directory/'model.json',self.emit,port=server.port,inference_client=FakeClient())
                    def run():
                        try:session.run(threading.Event())
                        except Exception as error:errors.append(error)
                    worker=threading.Thread(target=run);worker.start();self.wait(lambda:session.started)
                    if moving:
                        session.command('begin');self.wait(lambda:session.state=='recording')
                        server.send_frames([frame(i,.6)for i in range(20)]);self.wait(lambda:len(session.recording)==20)
                    worker.join(3);self.assertFalse(worker.is_alive());self.assertFalse(session.reader_thread.is_alive())
                    self.wait(lambda:any(p['type']=='stop'for p in server.commands))
                    self.assertGreaterEqual(sum(p['type']=='ping'for p in server.commands),2)
                self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],TimeoutError)
                self.assertFalse(data.is_v3(directory))
                if moving:
                    retained=load_trials(directory);self.assertEqual(len(retained),1)
                    self.assertFalse(retained[0]['intent']['complete']);self.assertEqual(len(retained[0]['intent']['frames']),20)
    def test_local_trial_only_sends_capture_protocol_never_remote_gesture_commands(self):
        cancel=threading.Event();errors=[]
        with LocalV2Wand()as server:
            session=TrialSession('127.0.0.1',self.root,0,self.root/'model.json',self.emit,
                                 port=server.port,inference_client=FakeClient())
            def run():
                try:session.run(cancel)
                except Exception as error:errors.append(error)
            worker=threading.Thread(target=run);worker.start();self.wait(lambda:session.started)
            server.send_frames([frame(i,0)for i in range(30)]);self.wait(lambda:session._processed_sample==30)
            session.command('begin');self.wait(lambda:session.state=='recording')
            server.send_frames([frame(i,.02)for i in range(30,70)]);self.wait(lambda:len(session.recording)==40)
            session.command('end');self.wait(lambda:session.state=='settling')
            server.send_frames([frame(i,0)for i in range(70,100)]);self.result()
            cancel.set();worker.join(4);self.assertFalse(worker.is_alive());self.assertEqual(errors,[])
            self.wait(lambda:any(p['type']=='stop'for p in server.commands))
            self.assertTrue(set(p['type']for p in server.commands)<={'start','ping','stop'})
        self.assertFalse(data.is_v3(self.root));self.assertFalse(list(self.root.glob('*.csv')))

if __name__=='__main__':unittest.main()
