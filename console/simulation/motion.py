"""Feed ordinary capture and trial sessions with a local demonstration stream."""

import math
from pathlib import Path
from uuid import uuid4

from console.capture.session import CaptureSession
from console.capture.smooth_preprocessing import PROFILE_HASH, PROFILE_ID
from console.device.session import SessionEnded
from console.inference.trial import TrialSession


def sample(seq, stream_id, position, *, flags=0, gesture=0):
    """Deterministic synthetic rates: short sweeps and a four-second sample."""
    length = motion_length(gesture)
    angle = gesture * 2 * math.pi / 13
    phase = math.pi * position / length
    if not 0 <= position < length:
        return dict(stream_id=stream_id, seq=seq, t_us=seq * 10000, flags=flags, dropped=0, gx=0.0, gz=0.0)
    return dict(stream_id=stream_id, seq=seq, t_us=seq * 10000, flags=flags, dropped=0,
                gx=1.6 * math.sin(phase) * math.cos(angle) - 0.9 * math.sin(2 * phase) * math.sin(angle),
                gz=1.6 * math.sin(phase) * math.sin(angle) + 0.9 * math.sin(2 * phase) * math.cos(angle))


def motion_length(gesture):
    return 400 if gesture == 12 else 45


class LocalMotion:
    def bind_simulation(self, access, host, lifetime, expected_id=None):
        self.access, self.simulation_host, self.lifetime = access, host, lifetime
        self.simulation_id = expected_id
        return self

    def run(self, cancel):
        if cancel.is_set():
            return 0
        with self.lifetime.write():
            self.count = self._initialize_count()
        if self.count >= self.target:
            return self.count
        with self.access.motion_lease(self.simulation_host, self.capture_purpose, self.simulation_id) as read_fault:
            self.stream_id = uuid4().hex
            self.started = True
            self._set_state("ready")
            self._phase("模拟运动流已连接，请开始本次录制" if self.mode == "manual" else "模拟自动采集已连接")
            seq, position, previous = 0, None, "ready"
            cycle = motion_length(self.gesture) + 85
            try:
                while self.count < self.target and not cancel.wait(0.01):
                    failed = read_fault()
                    with self.lifetime.write():
                        self._commands()
                    if self.state == "recording" and previous != "recording":
                        position = -25 if self.capture_purpose == "trial" else 0
                    previous = self.state
                    index = seq % cycle - 28 if self.mode == "auto" else position if position is not None else -1
                    if failed and index == 12:
                        seq += 1
                    motion = sample(seq, self.stream_id, index, flags=2 if failed and index > 12 else 0,
                                    gesture=self.gesture)
                    with self.lifetime.write():
                        self._on_frame(motion)
                    seq += 1
                    if position is not None:
                        position += 1
            except Exception as error:
                self._finish_interrupted(str(error))
                raise
            else:
                if cancel.is_set():
                    self._finish_interrupted("模拟运动会话已停止")
            finally:
                self.started = False
        return self.count

    def _finish_interrupted(self, message):
        try:
            with self.lifetime.write():
                self._interrupted(message)
        except SessionEnded:
            pass


class SimulatedCapture(LocalMotion, CaptureSession):
    """Use the production validation, preview, acceptance and archive code."""

    def _finish_manual(self, reason="", interrupted=False):
        if reason and not interrupted and motion_length(self.gesture) > self.max_seconds * 100:
            self.invalid_reasons.append(f"模拟动作在 {self.max_seconds:g} 秒上限内尚未结束")
        super()._finish_manual(reason, interrupted)


class DemoInference:
    """Fixed answer for exercising the trial UI, with no inference runtime."""

    bundle_hash = "simulation-demo"
    manifest = dict(preprocess_id=PROFILE_ID, preprocess_hash=PROFILE_HASH, trigger_threshold=0.6)

    def __init__(self, gesture):
        self.gesture = gesture

    def infer(self, _):
        return dict(predicted=self.gesture, prediction=self.gesture, score=0.92, confidence=0.92,
                    accepted=True, would_trigger=True, simulated=True)

    def close(self):
        pass


class SimulatedTrial(TrialSession, SimulatedCapture):
    """Use real segmentation and storage with an explicitly simulated result."""

    def __init__(self, host, directory, gesture, emit, *, max_seconds):
        super().__init__(host, directory, gesture, Path("simulation-demo"), emit, max_seconds=max_seconds,
                         inference_client=DemoInference(gesture))

    def _prepare_model(self):
        super()._prepare_model()
        self._model_info["simulated"] = True

    def _publish(self, trial, generation):
        try:
            with self.lifetime.write():
                super()._publish(trial, generation)
        except SessionEnded:
            pass
