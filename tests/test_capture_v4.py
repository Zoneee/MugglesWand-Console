"""Exercise the real collector against a loopback V4 lease protocol peer."""
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from capture_v3 import CaptureSession
from preprocessing_v3 import PROFILE_ID, PROFILE_HASH


class Peer:
    def __init__(self, corrupt=False, wrong_ack=False):
        self.corrupt,self.wrong_ack=corrupt,wrong_ack
        self.commands=[]
        self.listener=socket.socket()
        self.listener.bind(('127.0.0.1',0));self.listener.listen(1)
        self.listener.settimeout(5)
        self.port=self.listener.getsockname()[1]
        self.thread=threading.Thread(target=self.run,daemon=True)
        self.errors=[]

    def run(self):
        try:
            conn,_=self.listener.accept()
            with conn,conn.makefile('rb') as reader:
                conn.settimeout(5)
                def send(p):conn.sendall((json.dumps(p)+'\n').encode())
                send(dict(type='hello',protocol=2,capture_preprocess=PROFILE_ID,capture_preprocess_hash=PROFILE_HASH,
                          device_control_version=4,session_finish=True))
                for line in reader:
                    p=json.loads(line);self.commands.append(p)
                    if p['type']=='start':
                        started = json.dumps(dict(type='started', stream_id='s', session_id='lease-123')) + '\n'
                        conn.sendall(started.encode() + (b'not-json\n' if self.corrupt else b''))
                    elif p['type'] in ('finish','abort'):
                        if self.corrupt and p['type'] == 'abort':
                            # The aborted reader may already have closed the socket.
                            return
                        send(dict(type='finished' if p['type']=='finish' else 'aborted',id=p['id'],
                                  session_id='wrong' if self.wrong_ack else p['session_id'],actual_mode='inference'))
                    elif p['type']=='ping':send(dict(type='pong'))
        except Exception as e:self.errors.append(e)
        finally:self.listener.close()

    def __enter__(self):self.thread.start();return self
    def __exit__(self,*_):
        self.thread.join(6)
        if self.thread.is_alive():raise AssertionError('loopback server did not stop')
        if self.errors:raise self.errors[0]


class CaptureLeaseTests(unittest.TestCase):
    def run_session(self,peer):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        events,errors=[],[]
        session=CaptureSession('127.0.0.1',temporary.name,0,5,'manual',lambda event,**p:events.append((event,p)),port=peer.port)
        cancel=threading.Event()
        def work():
            try:session.run(cancel)
            except Exception as e:errors.append(e)
        worker=threading.Thread(target=work);worker.start()
        until=time.monotonic()+4
        while not session.started and worker.is_alive() and time.monotonic()<until:time.sleep(.01)
        self.assertTrue(session.started)
        if not peer.corrupt:cancel.set()
        worker.join(6)
        self.assertFalse(worker.is_alive())
        return session,events,errors

    def test_normal_user_cancel_waits_for_matching_finish_and_never_sends_inference(self):
        with Peer() as peer:
            session,events,errors=self.run_session(peer)
        self.assertEqual(errors,[])
        self.assertEqual([p['type']for p in peer.commands],['start','finish'])
        self.assertEqual(peer.commands[0]['purpose'],'capture')
        self.assertEqual(peer.commands[1]['session_id'],'lease-123')
        self.assertTrue(any(e=='device_session_released'for e,_ in events))
        self.assertEqual(session.count,0)

    def test_protocol_failure_aborts_instead_of_restoring(self):
        with Peer(corrupt=True) as peer:
            _,events,errors=self.run_session(peer)
        self.assertEqual(len(errors),1)
        self.assertEqual([p['type']for p in peer.commands],['start','abort'])
        self.assertFalse(any(p['type']=='finish'for p in peer.commands))

    def test_wrong_session_ack_is_not_success_and_is_not_retried(self):
        with Peer(wrong_ack=True) as peer:
            _,events,errors=self.run_session(peer)
        self.assertEqual(errors,[])
        self.assertEqual([p['type']for p in peer.commands],['start','finish'])
        self.assertFalse(any(e=='device_session_released'for e,_ in events))
        self.assertTrue(any('尚未确认'in p.get('message','')for _,p in events))


if __name__=='__main__':unittest.main()
