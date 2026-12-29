"""Stream-health messages must not overwrite completed capture/trial outcomes."""
from pathlib import Path
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from console.ui.pages import training as gui_v3
from console.ui.pages import capture as main
from console.capture.session import CaptureSession
from console.capture.smooth_preprocessing import PROFILE_ID, PROFILE_HASH


class QualityFeedbackGuiTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root_path = Path(temporary.name)
        self.directory = self.root_path / 'round'
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f'Tk display unavailable: {error}')
        self.root.withdraw()
        self.callback_errors = []
        self.root.report_callback_exception = lambda *error: self.callback_errors.append(error)
        with patch.object(main, 'DEFAULT_DATA_DIR', self.directory), patch.object(gui_v3, 'DEFAULT_DIRECTORY', self.directory):
            self.app = gui_v3.GestureApp(self.root)
        self.app.busy = '采集'
        self.app.session = object()
        self.app.manual_state = 'ready'
        self.app.session_log = self.root_path / 'gui.log'
        self.played = []
        self.sound_patch = patch.object(self.app.sound, 'play', side_effect=self.played.append)
        self.sound_patch.start()
        self.app.sound_enabled.set(True)
        self.addCleanup(self.destroy)

    def destroy(self):
        self.sound_patch.stop()
        self.app.cancel.set()
        try:
            self.app._destroy()
        except tk.TclError:
            pass

    def drain(self):
        deadline = time.monotonic() + 3
        while not self.app.events.empty() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.005)
        self.root.update()
        self.assertTrue(self.app.events.empty())
        self.assertEqual(self.callback_errors, [])

    def feedback(self, message, kind='info', source=None, recovery=False):
        payload = {'message': message, 'kind': kind}
        if source is not None:
            payload['source'] = source
        if recovery:
            payload['recovery'] = True
        self.app._emit('feedback', **payload)
        self.drain()

    def test_idle_alignment_recovery_replaces_only_stream_status_neutrally(self):
        before_count = self.app.counter.get()
        before_statuses = {key: value.count for key, value in self.app.statuses.items()}
        warning = '传感器正在对齐，请先握稳片刻'
        healthy = '传感器数据已恢复正常，可以继续录制'
        self.feedback(warning, source='stream')
        self.assertEqual(self.app.feedback.get(), warning)
        self.assertEqual(self.app.feedback_label.cget('style'), 'CardMuted.TLabel')
        self.feedback(healthy, source='stream', recovery=True)
        self.assertEqual(self.app.feedback.get(), healthy)
        self.assertEqual(self.app.feedback_label.cget('style'), 'CardMuted.TLabel')
        self.assertEqual(self.app.counter.get(), before_count)
        self.assertEqual({key: value.count for key, value in self.app.statuses.items()}, before_statuses)
        self.assertNotIn('success', self.played)
        self.assertEqual(list(self.directory.glob('*.csv')), [])
        text = self.app.log_text.get('1.0', 'end')
        persisted = self.app.session_log.read_text()
        for message in (warning, healthy):
            self.assertEqual(text.count(message), 1)
            self.assertEqual(persisted.count(message), 1)

    def test_recovery_does_not_replace_an_intervening_failure_result(self):
        self.feedback('传感器正在对齐，请先握稳片刻', source='stream')
        failure = '本次未保存：采样序号不连续，请重录'
        self.feedback(failure, kind='error')
        before_count = self.app.counter.get()
        self.feedback('实时数据已经恢复', source='stream', recovery=True)
        self.assertEqual(self.app.feedback.get(), failure)
        self.assertEqual(self.app.feedback_label.cget('style'), 'Error.TLabel')
        self.assertEqual(self.app.counter.get(), before_count)
        self.assertNotEqual(getattr(self.app, 'feedback_source', None), 'stream')
        self.assertNotIn('success', self.played)

    def test_stream_fault_then_recovery_never_replaces_failed_preview(self):
        self.app._emit('preview', attempt={
            'id': 'failed-preview', 'mode': 'manual', 'status': 'rejected',
            'frames': [], 'reason': '采样序号不连续', 'invalid_reasons': ['采样序号不连续'],
        })
        self.app._emit('manual_state', state='preview')
        self.drain()
        failure = '本次动作数据有缺口，不能保存'
        self.feedback(failure, kind='error')
        before_count = self.app.counter.get()
        self.feedback('当前帧有传感器质量标记', kind='error', source='stream')
        self.feedback('后续数据恢复正常', source='stream', recovery=True)
        self.assertEqual(self.app.feedback.get(), failure)
        self.assertEqual(self.app.feedback_label.cget('style'), 'Error.TLabel')
        self.assertEqual(self.app.preview['status'], 'rejected')
        self.assertTrue(self.app.save_button.instate(('disabled',)))
        self.assertEqual(self.app.counter.get(), before_count)
        self.assertEqual(list(self.directory.glob('*.csv')), [])

    def test_recovery_does_not_replace_saved_result_or_play_another_success(self):
        self.feedback('等待传感器对齐', source='stream')
        saved = '已保存第 2／5 条'
        self.feedback(saved, kind='success')
        count = self.app.counter.get()
        played = list(self.played)
        self.feedback('实时采样已恢复', source='stream', recovery=True)
        self.assertEqual(self.app.feedback.get(), saved)
        self.assertEqual(self.app.feedback_label.cget('style'), 'Success.TLabel')
        self.assertEqual(self.app.counter.get(), count)
        self.assertEqual(self.played.count('success'), played.count('success'))

    def test_final_trial_result_survives_stream_fault_and_recovery(self):
        self.feedback('等待传感器对齐', source='stream')
        classification = {'prediction': 0, 'score': .8, 'accepted': True,
                          'top2': [{'class': 0, 'score': .8}, {'class': 1, 'score': .1}]}
        trial = {'id': 'completed-trial', 'expected_gesture': 0, 'status': 'complete',
                 'model': {'bundle_hash': 'a'*64, 'preprocess_id': PROFILE_ID,
                           'preprocess_hash': PROFILE_HASH, 'max_seconds': 3},
                 'intent': {'frames': [], 'duration_ms': 0}, 'plot_frames': [], 'plot_filtered_frames': [],
                 'candidates': [], 'automatic': {'status': 'none', 'success': False},
                 'manual_diagnostic': {'classification': classification}}
        self.app.busy, self.app.manual_state = '试练', 'preview'
        self.app._emit('trial_result', result=trial)
        self.drain()
        final_text, final_phase = self.app.feedback.get(), self.app.phase.get()
        self.assertIn('手动窗口诊断', final_text)
        self.assertEqual(final_phase, '未完成自动截取')
        self.feedback('空闲流报告一个质量标记', kind='error', source='stream')
        self.feedback('实时数据恢复正常', source='stream', recovery=True)
        self.assertEqual(self.app.feedback.get(), final_text)
        self.assertEqual(self.app.phase.get(), final_phase)
        self.assertEqual(self.app.last_trial['automatic'], {'status': 'none', 'success': False})
        self.assertNotIn('success', self.played)

    def test_idle_real_current_frame_fault_is_red_and_recovery_is_neutral(self):
        error = '当前帧传感器数据无效，尚不能录制'
        self.feedback(error, kind='error', source='stream')
        self.assertEqual(self.app.feedback.get(), error)
        self.assertEqual(self.app.feedback_label.cget('style'), 'Error.TLabel')
        self.feedback('当前采样已恢复正常', source='stream', recovery=True)
        self.assertEqual(self.app.feedback.get(), '当前采样已恢复正常')
        self.assertEqual(self.app.feedback_label.cget('style'), 'CardMuted.TLabel')
        self.assertNotIn('success', self.played)

    def test_recovery_without_a_prior_stream_warning_is_not_a_new_result(self):
        self.feedback('上次动作等待人工确认', kind='info')
        before = self.app.feedback.get()
        self.feedback('当前采样已恢复正常', source='stream', recovery=True)
        self.assertEqual(self.app.feedback.get(), before)
        self.assertNotIn('success', self.played)

    def test_actual_idle_collector_to_gui_recovers_and_logs_each_transition_once(self):
        events = []
        def emit(event, **payload):
            events.append((event, payload))
            self.app._emit(event, **payload)
        session = CaptureSession('unused', self.directory, 0, 5, 'manual', emit)
        session.started, session.stream_id = True, 'fixture-stream'
        self.app.session = session
        initial_count = self.app.counter.get()
        for index in range(25):
            session._on_frame({'stream_id': 'fixture-stream', 'seq': index, 't_us': index*10000,
                               'gx': .02, 'gz': -.01, 'dropped': 0, 'flags': 4 if index < 4 else 0})
        self.drain()
        feedback = [payload for event, payload in events if event == 'feedback']
        warnings = [payload for payload in feedback if payload.get('source') == 'stream' and not payload.get('recovery')]
        recovery = [payload for payload in feedback if payload.get('source') == 'stream' and payload.get('recovery')]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(len(recovery), 1)
        self.assertEqual(self.app.feedback.get(), recovery[0]['message'])
        self.assertEqual(self.app.feedback_label.cget('style'), 'CardMuted.TLabel')
        log = self.app.log_text.get('1.0', 'end')
        for payload in warnings + recovery:
            self.assertEqual(log.count(payload['message']), 1)
        self.assertFalse(any(event == 'saved' for event, _ in events))
        self.assertEqual(session.count, 0)
        self.assertEqual(self.app.counter.get(), initial_count)
        self.assertFalse(list(self.directory.glob('*.csv')))
        self.assertNotIn('success', self.played)


if __name__ == '__main__':
    unittest.main()
