"""Local INT8 trial: intent windows, continuous automatic boundaries, no actions."""
from __future__ import annotations
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import queue
import threading
import uuid

from console.capture.session import CaptureSession
from console.capture.wire import ProtocolError
from console.storage.io import atomic_write, json_document
from console.capture.raw_preprocessing import Segmenter as V2Segmenter, preprocess as preprocess_v2, PROFILE_ID as V2_ID
from console.capture.smooth_preprocessing import Segmenter, preprocess, PROFILE_ID


def load_trials(directory):
    results = []
    for path in sorted((Path(directory) / '.gesture-trainer/trials').glob('*.json')):
        try:
            value = json.loads(path.read_text())
            if isinstance(value, dict) and value.get('id'):
                results.append(value)
        except (OSError, ValueError):
            continue
    return sorted(results, key=lambda value: value.get('created_at', ''))


def summarize_trials(directory, bundle_hash=None, max_seconds=None):
    """Frozen automatic outcomes only; manual-window guesses never add wins."""
    groups = {}
    records = load_trials(directory)
    for record in records:
        model = record.get('model', {})
        if bundle_hash is not None and model.get('bundle_hash') != bundle_hash:
            continue
        if max_seconds is not None and model.get('max_seconds') != max_seconds:
            continue
        group_model = {key: model.get(key) for key in ('bundle_hash', 'model_sha256', 'preprocess_id', 'preprocess_hash', 'threshold', 'max_seconds')}
        group_id = hashlib.sha256(json_document(group_model, sort_keys=True)).hexdigest()
        group = groups.setdefault(group_id, {'id': group_id, 'model': group_model, 'counts':
                     {key: 0 for key in ('correct', 'wrong', 'rejected', 'no_segment', 'multiple', 'invalid', 'cancelled', 'pending')}})
        diagnostic = record.get('diagnostic_status', 'complete')
        if record.get('status') == 'cancelled' or diagnostic == 'cancelled':
            category = 'cancelled'
        elif diagnostic == 'pending':
            category = 'pending'
        elif record.get('status') != 'complete' or diagnostic == 'error':
            category = 'invalid'
        else:
            status = record.get('automatic', {}).get('status')
            category = {'none': 'no_segment', 'multiple': 'multiple'}.get(status, 'invalid')
            candidates = record.get('candidates', [])
            if status == 'single' and len(candidates) == 1:
                prediction = candidates[0].get('classification') or {}
                confidence, threshold = prediction.get('confidence'), model.get('threshold')
                if type(prediction.get('predicted')) is int and prediction['predicted'] in range(13) and isinstance(confidence, (int, float)) and math.isfinite(confidence) and isinstance(threshold, (int, float)) and math.isfinite(threshold):
                    category = ('rejected' if confidence < threshold else
                                'correct' if prediction['predicted'] == record.get('expected_gesture') else 'wrong')
        group['counts'][category] += 1
    for group in groups.values():
        counts = group['counts']
        group['valid_trials'] = sum(counts[key] for key in ('correct', 'wrong', 'rejected', 'no_segment', 'multiple'))
        group['all_finalized'] = group['valid_trials'] + counts['invalid']
        group['success_rate'] = counts['correct'] / group['valid_trials'] if group['valid_trials'] else None
    return {'groups': list(groups.values()), 'total_records': len(records)}


class TrialSession(CaptureSession):
    def __init__(self, host, directory, gesture, model_path, emit, port=8081, max_seconds=3, inference_client=None):
        self.session_id = uuid.uuid4().hex
        self._user_emit = emit
        self.model_path = Path(model_path)
        self.client = inference_client
        self.model_profile = None
        self._model_info = {}
        self._alive = False
        self._cancel = None
        self._generation = 0
        self._trial_lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='wand-trial-inference')
        self._future = None
        self._intent = None
        self._settle_at = None
        self._post = []
        self._post_quality = []
        self._catalog = deque(maxlen=64)
        self._recent = deque(maxlen=4096)
        self._published = []
        self._pending_trial = None
        super().__init__(host, directory, gesture, 2**31-1, 'manual', self._emit_trial,
                         port=port, max_seconds=max_seconds)
        self.capture_purpose = 'trial'

    def _emit_trial(self, event, **payload):
        if event == 'frames':
            payload['model_preprocess_id'] = self.model_profile
            if self.model_profile == V2_ID:
                payload['filtered_frames'] = [dict(frame) for frame in payload['frames']]
        self._user_emit(event, **payload)

    def _initialize_count(self):
        return 0  # Trial capture never initializes or appends the training dataset.

    def _prepare_model(self):
        if self.client is None:
            from console.inference.model_runtime import InferenceClient
            self.client = InferenceClient(self.model_path, cancel=self._cancel)
        manifest = self.client.manifest
        expected_bundle = getattr(self, 'expected_model_bundle', self.client.bundle_hash)
        if expected_bundle != self.client.bundle_hash:
            raise ValueError('所选诊断模型包在启动前发生变化，请重新选择；未开启设备采集')
        self.model_profile = manifest.get('preprocess_id')
        if self.model_profile not in (V2_ID, PROFILE_ID):
            raise ValueError('该模型没有受支持的 V2/V3 自动分段配置，不能用于此试练')
        seconds = 3.0 if self.model_profile == V2_ID else self.max_seconds
        self.auto = V2Segmenter() if self.model_profile == V2_ID else Segmenter(seconds)
        self._model_info = {'bundle_hash': self.client.bundle_hash,
                            'model_sha256': manifest.get('model_sha256'),
                            'preprocess_id': self.model_profile,
                            'preprocess_hash': manifest.get('preprocess_hash'),
                            'threshold': float(manifest.get('trigger_threshold', .6)),
                            'max_seconds': seconds}

    def _busy_inference(self):
        return self._future is not None and not self._future.done()

    def _commands(self):
        while True:
            try:
                command, boundary = self.commands.get_nowait()
            except queue.Empty:
                return
            if command == 'begin' and self.state == 'ready' and self.started:
                if self._busy_inference():
                    self.emit('feedback', kind='info', message='上一轮诊断仍在结束，请稍候再开始')
                    continue
                with self._trial_lock:
                    self._generation += 1
                    self._intent = {'id': uuid.uuid4().hex, 'created_at': datetime.now(timezone.utc).isoformat(),
                                    'frames': [], 'filtered_frames': [], 'initial_state': None,
                                    'invalid_reasons': [], 'complete': False, 'begin_after': boundary,
                                    'end_seq': None, 'end_t_us': None, 'duration_ms': 0}
                    self._post, self._post_quality, self._settle_at = [], [], None
                    self._begin_after, self._end_at = boundary, None
                    self.recording = self._intent['frames']
                    self.invalid_reasons = self._intent['invalid_reasons']
                    self._set_state('recording')
                    self._phase(f'请完成一个预期手势，再点击结束本次；自动状态：{self.auto.phase}')
            elif command == 'end' and self.state == 'recording':
                self._end_at = boundary
                if self._processed_sample >= boundary:
                    self._end_intent()
            elif command == 'retry' and self.state in ('preview', 'settling'):
                with self._trial_lock:
                    if self._intent is not None:
                        self._interrupted('用户重新试练，前一意图窗口未完成结算')
                    self._cancel_pending_diagnostic()
                    self._generation += 1
                    self._intent, self._settle_at, self._post = None, None, []
                    self._set_state('ready')
                    self._phase('上一轮记录已保留，准备开始新的试练')
            elif command == 'save':
                self.emit('feedback', kind='info', message='试练不会自动保存训练样本；请停止试练后确认标签并补采')

    def _end_intent(self, reason=''):
        if self.state != 'recording' or self._intent is None:
            return
        intent = self._intent
        if not intent['frames']:
            intent['invalid_reasons'].append('意图窗口没有完整运动帧')
        else:
            intent['end_seq'] = intent['frames'][-1]['seq']
            intent['end_t_us'] = intent['frames'][-1]['t_us']
            intent['duration_ms'] = (intent['end_t_us'] - intent['frames'][0]['t_us']) / 1000
            intent['begin_seq'] = intent['frames'][0]['seq']
        if reason:
            intent['ended_by_limit'] = True
            intent.setdefault('warnings', []).append(reason + '；请确认动作是否完整')
        intent['complete'] = len(intent['frames']) >= 2 and not intent['invalid_reasons']
        self.recording = []
        self._end_at = None
        self._set_state('settling')
        self._phase('意图窗口已结束，继续接收 300 ms 设备时间用于自动收尾')
        self._settle_at = (intent['end_t_us'] + 300000) if intent['end_t_us'] is not None else None
        if self._settle_at is None:
            self._settle()

    def _on_frame(self, frame, received_index=None):
        if not self.started or frame['stream_id'] != self.stream_id:
            raise ProtocolError('运动帧不属于当前数据流')
        if received_index is None:
            with self._receive_lock:
                self._received_sample += 1
                received_index = self._received_sample
        self._processed_sample = received_index
        seed = self.filter.state
        quality = None
        try:
            v3_filtered = self.filter.feed(frame)
        except ValueError as error:
            quality = str(error)
            v3_filtered = {**frame, 'gx': 0., 'gz': 0., 'flags': frame['flags'] or 1}
        derived = dict(frame) if self.model_profile == V2_ID else v3_filtered
        self.previous = frame
        self.view.append(frame)
        self._recent.append({'raw': dict(frame), 'filtered': derived, 'v3_seed': seed})
        event = self.auto.feed(frame)
        if self.state == 'ready':
            self._phase('自动截取状态：' + self.auto.phase)
        if event and event['status'] == 'complete':
            raw = event['frames']
            first = next((item for item in self._recent if item['raw']['stream_id']==raw[0]['stream_id'] and item['raw']['seq']==raw[0]['seq']), None)
            processed = preprocess_v2(raw) if self.model_profile == V2_ID else event
            self._catalog.append({'id': uuid.uuid4().hex, 'status': 'complete', 'frames': copy.deepcopy(raw),
                                  'initial_state': copy.deepcopy(first['v3_seed']) if first else None,
                                  'model_initial_state': copy.deepcopy(event.get('initial_state')),
                                  'filtered_frames': copy.deepcopy(raw if self.model_profile == V2_ID else event['filtered_frames']),
                                  'features': copy.deepcopy(processed['features']),
                                  'used_start': processed['used_start'], 'used_end': processed['used_end'],
                                  'completed_t_us': frame['t_us'], 'classification': None})
        intent = self._intent
        if self.state == 'recording' and intent is not None:
            if received_index <= self._begin_after:
                return
            if self._end_at is not None and received_index > self._end_at:
                self._end_intent()
            else:
                if not intent['frames']:
                    intent['initial_state'] = copy.deepcopy(seed)
                if intent['frames'] and frame['t_us']-intent['frames'][0]['t_us'] > self.max_seconds*1e6:
                    self._end_intent(f'意图窗口达到 {self.max_seconds:g} 秒上限并被截断')
                else:
                    intent['frames'].append(dict(frame))
                    intent['filtered_frames'].append(derived)
                    if quality and quality not in intent['invalid_reasons']:
                        intent['invalid_reasons'].append(quality)
                    if self._end_at is not None and received_index >= self._end_at:
                        self._end_intent()
                    elif len(intent['frames']) > 1 and frame['t_us']-intent['frames'][0]['t_us'] >= self.max_seconds*1e6:
                        self._end_intent(f'意图窗口达到 {self.max_seconds:g} 秒上限并被截断')
        if self.state == 'settling' and self._intent is not None:
            endpoint = self._intent['end_t_us']
            if endpoint is not None and frame['t_us'] > endpoint:
                if self._settle_at is not None and frame['t_us'] <= self._settle_at:
                    self._post.append(dict(frame))
                if quality and quality not in self._post_quality:
                    self._post_quality.append(quality)
            if self._settle_at is not None and frame['t_us'] >= self._settle_at:
                self._settle()

    def _base_result(self):
        intent = copy.deepcopy(self._intent)
        return {'id': intent['id'], 'session_id': self.session_id,
                'created_at': intent['created_at'], 'expected_gesture': self.gesture,
                'model': copy.deepcopy(self._model_info), 'intent': intent,
                'post_context': {'frames': copy.deepcopy(self._post), 'deadline_t_us': self._settle_at,
                                 'invalid_reasons': list(self._post_quality)},
                'status': 'complete' if intent['complete'] else 'invalid',
                'reason': '；'.join(intent['invalid_reasons'] + intent.get('warnings', [])), 'candidates': [],
                'manual_diagnostic': None, 'automatic': {'status': 'invalid' if not intent['complete'] else 'none', 'success': False}}

    def _settle(self):
        if self._intent is None:
            return
        trial = self._base_result()
        intent = trial['intent']
        if intent['frames']:
            first, last = intent['frames'][0], intent['frames'][-1]
            cutoff = self._settle_at if self._settle_at is not None else last['t_us']
            candidates = [copy.deepcopy(c) for c in self._catalog
                          if c['frames'][0]['stream_id']==first['stream_id']
                          and c['completed_t_us'] <= cutoff
                          and c['frames'][0]['t_us'] <= last['t_us'] and c['frames'][-1]['t_us'] >= first['t_us']]
            trial['candidates'] = candidates[:16]
            start = min([first['t_us']] + [c['frames'][0]['t_us'] for c in candidates])
            plot = [item for item in self._recent if item['raw']['stream_id']==first['stream_id'] and start<=item['raw']['t_us']<=cutoff]
            trial['plot_frames'] = [copy.deepcopy(item['raw']) for item in plot]
            trial['plot_filtered_frames'] = [copy.deepcopy(item['filtered']) for item in plot]
            trial['initial_state'] = copy.deepcopy(plot[0]['v3_seed']) if plot else None
        else:
            trial.update(plot_frames=[], plot_filtered_frames=[], initial_state=None)
        trial['input_sha256'] = hashlib.sha256(json_document({'intent': trial['intent'], 'model': trial['model'], 'candidates': trial['candidates']}, sort_keys=True)).hexdigest()
        generation = self._generation
        self._intent, self._settle_at = None, None
        trial['diagnostic_status'] = 'pending'
        self._pending_trial = copy.deepcopy(trial)
        atomic_write(self.directory / '.gesture-trainer/trials' / f"{trial['id']}.json", json_document(trial, sort_keys=True))
        self.state = 'preview'
        self.emit('manual_state',state='diagnosing')
        self._phase('正在电脑上诊断；不会触发魔杖绑定功能')
        if self._busy_inference():
            trial['diagnostic_error'] = '上一轮推理尚未完成，本轮结果未分类'
            self._publish(trial, generation)
            return
        self._future = self._executor.submit(self._classify, trial, generation)

    def _classify(self, trial, generation):
        try:
            for candidate in trial['candidates']:
                candidate['classification'] = self.client.infer(candidate['features'])
            intent = trial['intent']
            if intent['complete']:
                try:
                    features = (preprocess_v2(intent['frames'], manual=True) if self.model_profile==V2_ID else
                                preprocess(intent['frames'], manual=True, initial_state=intent['initial_state'], max_seconds=self._model_info['max_seconds']))
                    trial['manual_diagnostic'] = {'label': '手动窗口诊断，不计入自动成功',
                                                  'classification': self.client.infer(features['features'])}
                except Exception as error:
                    trial['manual_diagnostic'] = {'label': '手动窗口诊断，不计入自动成功', 'error': str(error)}
            if trial['status'] == 'complete' and not trial['post_context']['invalid_reasons']:
                count = len(trial['candidates'])
                trial['automatic']['status'] = 'none' if count==0 else 'single' if count==1 else 'multiple'
                if count==1:
                    prediction = trial['candidates'][0]['classification']
                    trial['automatic']['success'] = prediction['predicted']==self.gesture and prediction['would_trigger']
            elif trial['post_context']['invalid_reasons']:
                trial['automatic'] = {'status': 'invalid', 'success': False}
            self._publish(trial, generation)
        except Exception as error:
            trial['diagnostic_error'] = str(error)
            trial['automatic']['success'] = False
            self._publish(trial, generation)

    def _publish(self, trial, generation):
        with self._trial_lock:
            if not self._alive or generation != self._generation or (self._cancel is not None and self._cancel.is_set()):
                return
            trial['diagnostic_status'] = 'error' if trial.get('diagnostic_error') else 'complete'
            atomic_write(self.directory / '.gesture-trainer/trials' / f"{trial['id']}.json", json_document(trial, sort_keys=True))
            self._pending_trial = None
            self._published.append(trial['id'])
            self.emit('manual_state',state='preview')
            self.emit('trial_result', result=copy.deepcopy(trial))
            self._phase('试练已完成；手动诊断与自动截取结果分别显示')

    def _cancel_pending_diagnostic(self):
        if self._pending_trial is not None:
            trial = self._pending_trial
            trial['diagnostic_status'] = 'cancelled'
            atomic_write(self.directory / '.gesture-trainer/trials' / f"{trial['id']}.json", json_document(trial, sort_keys=True))
            self._pending_trial = None

    def _interrupted(self, reason):
        with self._trial_lock:
            self._generation += 1
            self._cancel_pending_diagnostic()
            if self._intent is None:
                return
            if reason not in self._intent['invalid_reasons']:
                self._intent['invalid_reasons'].append(reason)
            self._intent['complete'] = False
            trial = self._base_result()
            trial['status'], trial['reason'] = 'cancelled' if self._cancel and self._cancel.is_set() else 'invalid', reason
            trial.update(plot_frames=list(trial['intent']['frames']), plot_filtered_frames=list(trial['intent']['filtered_frames']))
            atomic_write(self.directory / '.gesture-trainer/trials' / f"{trial['id']}.json", json_document(trial, sort_keys=True))
            self._intent = None
            self.emit('trial_result', result=trial)

    def run(self, cancel):
        self._cancel = cancel
        self._alive = True
        try:
            self._prepare_model()
            super().run(cancel)
            return {'session_id': self.session_id, 'trials': list(self._published)}
        finally:
            self._alive = False
            with self._trial_lock:
                self._generation += 1
            if self.client is not None:
                self.client.close()
            self._executor.shutdown(wait=False, cancel_futures=True)
