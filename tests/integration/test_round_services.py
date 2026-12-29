"""Capture and trial preparation run with injected transports and without Tk."""
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock

from console.capture.service import prepare_capture
from console.inference.service import prepare_trial
from console.storage.gesture_dataset import load_archived_attempts, save_attempt, scan_dataset_v3
from tests.unit.test_dataset_v3 import attempt
from tests.unit import test_model_package as fixtures


class RoundServicesTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.cancel = threading.Event()
        self.emit = Mock()
        self.factory = Mock()
        self.capabilities = {"device_id": "original", "network_version": 1, "capture_port": 8181}
        self.read = Mock(return_value=self.capabilities)

    def prepare_capture(self, check, recollect=True):
        return prepare_capture("target", "target.lan", self.directory, 1, 5, "manual", 3, "original",
                               self.cancel, self.emit, read_capabilities=self.read,
                               check_capture=check, recollect=recollect, session_factory=self.factory)

    def test_retake_archives_only_after_identity_capture_and_cancellation_checks(self):
        old = save_attempt(self.directory, 1, attempt(), True)
        check = Mock(return_value={"capture": True, "capabilities": {"device_id": "different"}})
        with self.assertRaisesRegex(ValueError, "未归档或清零"):
            self.prepare_capture(check)
        check.return_value["capabilities"]["device_id"] = "original"
        self.cancel.set()
        with self.assertRaisesRegex(ValueError, "原数据保留"):
            self.prepare_capture(check)
        self.factory.assert_not_called()
        self.assertEqual(scan_dataset_v3(self.directory)[1].count, 1)

        self.cancel.clear()
        session = self.prepare_capture(check)
        self.assertEqual(session.expected_device_id, "original")
        self.factory.assert_called_once_with("target.lan", self.directory, 1, 5, "manual", self.emit,
                                             port=8181, max_seconds=3)
        self.emit.assert_called_once_with("saved", gesture=1, count=0, recollect=True)
        self.assertEqual(load_archived_attempts(self.directory, 1)[0]["id"], old["id"])
        self.assertEqual(scan_dataset_v3(self.directory)[1].count, 0)

    def test_trial_pins_model_and_device_across_transport_setup(self):
        model = fixtures.PackageTests()
        model.setUp()
        self.addCleanup(model.doCleanups)
        identity = model.manifest["model_bundle_sha256"]
        self.capabilities.update(model_bundle_sha256=identity, model_preprocess="smooth100-v3",
                                 inference_max_motion_ms=3000, trigger_threshold=0.6)
        session = prepare_trial("target", "target.lan", self.directory, 1, model.path, 3, "original",
                                self.cancel, self.emit, read_capabilities=self.read, session_factory=self.factory)
        self.assertEqual(session.expected_device_id, "original")
        self.assertEqual(session.expected_model_bundle, identity)
        self.assertIn("与设备模型及策略一致", self.emit.call_args.kwargs["message"])
        self.capabilities["device_id"] = "different"
        with self.assertRaisesRegex(ValueError, "魔杖身份已改变"):
            prepare_trial("target", "target.lan", self.directory, 1, model.path, 3, "original",
                          self.cancel, self.emit, read_capabilities=self.read, session_factory=self.factory)
        self.factory.assert_called_once()
