"""V3 transactions, identity, migration and recoverable retakes on temp files."""
import copy
import hashlib
import json
import math
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from console.storage import gesture_dataset as data
from console.storage import legacy_dataset as dataset_v2
from console.capture.smooth_preprocessing import Filter, preprocess


def frames(start=0, count=80, stream='s', strength=.4):
    return [{'stream_id': stream, 'seq': i, 't_us': i*10000, 'gx': strength*math.sin(i/9),
             'gz': strength*.5*math.cos(i/11), 'flags': 0, 'dropped': 0} for i in range(start,start+count)]


def attempt(start=0, count=80, seed=None, **extra):
    return {'mode':'manual','status':'preview','frames':frames(start,count),
            'initial_state':Filter().state if seed is None else seed,'max_seconds':3,**extra}


class DatasetV3Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_preview_then_explicit_save_has_exact_continuous_features(self):
        filt = Filter()
        for f in frames(0,100):filt.feed(f)
        seed = filt.state
        expected = preprocess(frames(100,80),manual=True,initial_state=seed)
        preview=data.save_attempt(self.root,2,attempt(100,seed=seed))
        self.assertFalse((self.root/'2.csv').exists())
        saved=data.save_attempt(self.root,2,preview,True)
        self.assertEqual(saved['features'],expected['features'])
        self.assertEqual(saved['initial_state'],seed)
        self.assertEqual(data.validate_dataset(self.root)['counts']['2'],1)
        self.assertEqual(data.save_attempt(self.root,2,preview,True)['id'],saved['id'])
        self.assertEqual(data.validate_dataset(self.root)['counts']['2'],1)

    def test_raw_clone_different_id_has_same_group_identity(self):
        first=data.save_attempt(self.root,0,attempt(),True)
        duplicate=attempt();duplicate['id']='copied-record'
        data.save_attempt(self.root,0,duplicate,True)
        samples=data.validate_dataset(self.root)['samples']
        self.assertEqual(len(samples),2)
        self.assertNotEqual(samples[0]['id'],samples[1]['id'])
        self.assertEqual(samples[0]['group_id'],samples[1]['group_id'])
        self.assertEqual(first['group_id'],samples[0]['group_id'])

    def test_missing_initial_state_and_bad_raw_are_not_saved(self):
        item=attempt();item.pop('initial_state')
        with self.assertRaises(data.DatasetError):data.save_attempt(self.root,0,item,True)
        item=attempt();item['frames'][6]['seq']+=1
        with self.assertRaises(ValueError):data.save_attempt(self.root,0,item,True)
        self.assertFalse((self.root/'0.csv').exists())

    def test_external_csv_or_raw_tamper_is_detected(self):
        data.save_attempt(self.root,0,attempt(),True)
        p=self.root/'0.csv';before=p.read_bytes();p.write_bytes(before+b'bad\n')
        with self.assertRaises(data.DatasetError):data.validate_dataset(self.root)
        p.write_bytes(before)
        meta=json.loads((self.root/data.META_REL).read_text());raw=self.root/meta['entries'][0]['path']
        raw.write_bytes(raw.read_bytes()+b' ')
        with self.assertRaises(data.DatasetError):data.validate_dataset(self.root)

    def test_failed_multi_file_commit_rolls_back_exactly(self):
        data.save_attempt(self.root,0,attempt(),True)
        before={p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        real_atomic=data._atomic
        def fail_csv(path,content):
            if path.suffix=='.csv':raise PermissionError('disk fault')
            real_atomic(path,content)
        with patch.object(data,'_atomic',side_effect=fail_csv),self.assertRaises(PermissionError):
            data.save_attempt(self.root,0,attempt(start=100),True)
        with self.assertRaises(data.DatasetError):data.validate_dataset(self.root)
        result=data.recover_dataset(self.root)
        self.assertEqual(result['counts']['0'],1)
        after={p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(after,before)

    def test_recovery_refuses_unrelated_external_edits(self):
        data.save_attempt(self.root,0,attempt(),True)
        real_atomic=data._atomic
        def fail_meta(path,content):
            if path==self.root/data.META_REL:raise PermissionError('metadata fault')
            real_atomic(path,content)
        with patch.object(data,'_atomic',side_effect=fail_meta),self.assertRaises(PermissionError):
            data.save_attempt(self.root,0,attempt(start=100),True)
        (self.root/'0.csv').write_text('user modification')
        with self.assertRaises(data.DatasetError):data.recover_dataset(self.root)
        self.assertEqual((self.root/'0.csv').read_text(),'user modification')

    def test_archive_zeroes_only_one_class_and_restore_preserves_later_other_class(self):
        original=data.save_attempt(self.root,1,attempt(),True)
        archive=data.archive_gesture(self.root,1)
        status=data.scan_dataset_v3(self.root)[1]
        self.assertEqual(status.count,0);self.assertTrue(status.recollect)
        self.assertEqual(data.load_attempts(self.root,1),[])
        self.assertEqual(data.load_archived_attempts(self.root,1)[0]['id'],original['id'])
        other=data.save_attempt(self.root,4,attempt(start=100),True)
        other_csv=(self.root/'4.csv').read_bytes()
        data.restore_gesture(self.root,1,archive['id'])
        self.assertEqual(data.scan_dataset_v3(self.root)[1].count,1)
        self.assertFalse(data.scan_dataset_v3(self.root)[1].recollect)
        self.assertEqual((self.root/'4.csv').read_bytes(),other_csv)
        self.assertEqual(data.load_attempts(self.root,4)[0]['id'],other['id'])

    def test_restore_first_archives_new_class_samples(self):
        old=data.save_attempt(self.root,1,attempt(),True)
        archive=data.archive_gesture(self.root,1)
        new=data.save_attempt(self.root,1,attempt(start=100),True)
        self.assertFalse(data.scan_dataset_v3(self.root)[1].recollect)
        data.restore_gesture(self.root,1,archive['id'])
        self.assertEqual(data.load_attempts(self.root,1)[0]['id'],old['id'])
        self.assertIn(new['id'],[a['id']for a in data.load_archived_attempts(self.root,1)])

    def test_trial_promotion_is_explicit_training_only_and_idempotent(self):
        trial={'id':'trial-one','status':'complete','intent':{'complete':True,'frames':frames(),
               'initial_state':Filter().state},'candidates':[]}
        with self.assertRaises(data.DatasetError):data.promote_trial(self.root,trial,3,confirmed_single=False)
        first=data.promote_trial(self.root,trial,3)
        second=data.promote_trial(self.root,trial,3)
        self.assertEqual(first['id'],second['id'])
        sample=data.validate_dataset(self.root)['samples'][0]
        self.assertTrue(sample['training_only']);self.assertEqual(sample['group_id'],'trial:trial-one')
        with self.assertRaises(data.DatasetError):data.promote_trial(self.root,trial,4)
        self.assertEqual(data.scan_dataset_v3(self.root)[3].count,1)

    def test_migration_replays_exact_context_and_never_changes_source(self):
        source=self.root/'old';destination=self.root/'new'
        stream=frames(0,180)
        dataset_v2.save_attempt(source,2,{'mode':'manual','status':'preview','frames':stream[80:160]},True)
        logs=source/'.gesture-trainer/logs';logs.mkdir(parents=True)
        (logs/'capture-v2-2-test.log').write_text(''.join(json.dumps({'type':'sample',**f})+'\n' for f in stream))
        before={p.relative_to(source):hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob('*')if p.is_file()}
        migrated=data.migrate_v2(source,destination)
        self.assertEqual(migrated['counts']['2'],1)
        record=data.load_attempts(destination,2)[0]
        filt=Filter()
        for f in stream[:80]:filt.feed(f)
        self.assertEqual(record['initial_state'],filt.state)
        self.assertEqual(record['features'],preprocess(stream[80:160],manual=True,initial_state=filt.state)['features'])
        after={p.relative_to(source):hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob('*')if p.is_file()}
        self.assertEqual(before,after)

    def test_migration_missing_context_refuses_new_dataset(self):
        source=self.root/'old';destination=self.root/'new'
        dataset_v2.save_attempt(source,2,{'mode':'manual','status':'preview','frames':frames(80,80)},True)
        with self.assertRaises(data.DatasetError):data.migrate_v2(source,destination)
        self.assertFalse(destination.exists())

    def test_partial_log_without_true_stream_start_cannot_invent_filter_seed(self):
        source=self.root/'old';destination=self.root/'new'
        stream=frames(80,100)
        dataset_v2.save_attempt(source,2,{'mode':'manual','status':'preview','frames':stream[:80]},True)
        logs=source/'.gesture-trainer/logs';logs.mkdir(parents=True)
        (logs/'capture-v2-2-partial.log').write_text(''.join(json.dumps({'type':'sample',**f})+'\n' for f in stream))
        with self.assertRaises(data.DatasetError):data.migrate_v2(source,destination)
        self.assertFalse(destination.exists())

    def test_migration_cancel_removes_only_staging_and_never_publishes(self):
        source=self.root/'old';destination=self.root/'new';stream=frames(0,180)
        for start in (30,90):
            dataset_v2.save_attempt(source,2,{'mode':'manual','status':'preview','frames':stream[start:start+60]},True)
        logs=source/'.gesture-trainer/logs';logs.mkdir(parents=True)
        (logs/'capture-v2-2-full.log').write_text(''.join(json.dumps({'type':'sample',**f})+'\n'for f in stream))
        before={p.relative_to(source):p.read_bytes()for p in source.rglob('*')if p.is_file()}
        cancel=threading.Event()
        def emit(event,**payload):
            if event=='progress':cancel.set()
        with self.assertRaises(data.DatasetError):data.migrate_v2(source,destination,cancel=cancel,emit=emit)
        self.assertFalse(destination.exists());self.assertEqual(list(self.root.glob('.new-migration-*')),[])
        self.assertEqual(before,{p.relative_to(source):p.read_bytes()for p in source.rglob('*')if p.is_file()})

    def test_migration_source_log_change_stops_publication(self):
        source = self.root / 'old'
        destination = self.root / 'new'
        stream = frames(0, 180)
        dataset_v2.save_attempt(source, 2, {'mode': 'manual', 'status': 'preview', 'frames': stream[80:160]}, True)
        log = source / '.gesture-trainer/logs/capture-v2-2-full.log'
        log.parent.mkdir(parents=True)
        content = ''.join(json.dumps({'type': 'sample', **f}) + '\n' for f in stream)
        log.write_text(content)

        def emit(event, **payload):
            if event == 'progress':
                log.write_text(content + json.dumps({'type': 'end'}) + '\n')

        with self.assertRaisesRegex(data.DatasetError, '源日志内容发生变化'):
            data.migrate_v2(source, destination, emit=emit)
        self.assertFalse(destination.exists())
        self.assertIn('"type": "end"', log.read_text())

    def test_repeated_retake_and_default_restore_never_select_an_empty_backup(self):
        saved=data.save_attempt(self.root,1,attempt(),True)
        first=data.archive_gesture(self.root,1);again=data.archive_gesture(self.root,1)
        self.assertEqual(first['id'],again['id'])
        data.restore_gesture(self.root,1)
        data.restore_gesture(self.root,1)
        self.assertEqual(data.load_attempts(self.root,1)[0]['id'],saved['id'])
        self.assertEqual(data.scan_dataset_v3(self.root)[1].count,1)


if __name__=='__main__':unittest.main()
