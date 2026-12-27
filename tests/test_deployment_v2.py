"""Second-stage model binding and first-stage preservation, without a device."""
import hashlib
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import deployment
from dataset_v2 import save_attempt, validate_dataset
from preprocessing import PROFILE_HASH, PROFILE_ID
import test_deployment as fixtures


class DeploymentV2Tests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DeploymentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.cancel = threading.Event()
        self.emit = lambda *_args, **_kwargs: None

    def test_capture_support_preserves_source_model_parameters_and_profile(self):
        source, compiler = self.fixture.source_and_compiler()
        profile = source / "src/Model/gesture_model_profile.h"
        profile.write_text('#define GESTURE_MODEL_PREPROCESS_VERSION 1\n')
        before = deployment._source_hashes(source)
        with patch.object(deployment, "local_pio_command", return_value=[sys.executable, str(compiler)]):
            artifact = deployment.prepare_capture_firmware(source, self.root/"support", self.cancel, self.emit)
        self.assertEqual(artifact.read_bytes(), fixtures.app_image(b"fresh"))
        for name in ("gesture_model.h", "gesture_inference.cpp", "gesture_model_profile.h"):
            self.assertEqual((source/"src/Model"/name).read_bytes(),
                             (self.root/"support/source/src/Model"/name).read_bytes())
        self.assertEqual(before, deployment._source_hashes(source))
        self.assertEqual(json.loads((artifact.parent/"firmware.json").read_text())["kind"], "capture_support")

    def v2_manifest(self):
        data, result, old = self.fixture.manifest()
        for path in data.glob("*.csv"):
            path.unlink()
        for gesture in range(13):
            for _ in range(3):
                frames = [{"stream_id": "fixture", "seq": i, "t_us": i*10000,
                           "gx": .1, "gz": 0., "flags": 0, "dropped": 0} for i in range(3)]
                save_attempt(data, gesture, {"id": uuid.uuid4().hex, "mode": "manual", "status": "preview", "frames": frames}, save_sample=True)
        meta = validate_dataset(data, require_complete=True)
        for name in ("dataset_version", "capture_protocol", "preprocess_id", "preprocess_hash",
                     "preprocess_profile", "raw_snapshot", "dataset_sha256", "counts"):
            old[name] = meta[name]
        result.write_text(json.dumps(old))
        return data, result, old

    def test_v2_model_build_binds_profile_and_preserves_original(self):
        data, result, manifest = self.v2_manifest()
        source, compiler = self.fixture.source_and_compiler()
        profile = source / "src/Model/gesture_model_profile.h"
        profile.write_text('#define GESTURE_MODEL_PREPROCESS_VERSION 1\n')
        original = deployment._source_hashes(source)
        with patch.object(deployment, "local_pio_command", return_value=[sys.executable, str(compiler)]):
            artifact = deployment.prepare_firmware(source, result, self.root/"model", self.cancel, self.emit)
        new_profile = (artifact.parent/"source/src/Model/gesture_model_profile.h").read_text()
        defines = dict(line.split(maxsplit=2)[1:] for line in new_profile.splitlines() if line.startswith("#define "))
        self.assertEqual(defines["GESTURE_MODEL_PREPROCESS_VERSION"], "2")
        self.assertEqual(json.loads(defines["GESTURE_MODEL_PREPROCESS_NAME"]), PROFILE_ID)
        self.assertEqual(json.loads(defines["GESTURE_MODEL_PREPROCESS_HASH"]), PROFILE_HASH)
        self.assertEqual(original, deployment._source_hashes(source))
        raw = data / next(iter(manifest["raw_snapshot"]))
        raw.write_text(raw.read_text()+" ")
        with self.assertRaises(deployment.DeploymentError):
            deployment.validate_training_result(result, data)

    def test_capabilities_validate_capture_profile_separately_from_old_model(self):
        body = {"capture_protocol": 2, "capture_port": 8081, "sample_hz": 100,
                "max_motion_ms": 3000, "supported_preprocess": ["legacy100-v1", PROFILE_ID],
                "capture_preprocess_hash": PROFILE_HASH, "model_preprocess": "legacy100-v1",
                "model_preprocess_hash": "legacy100-v1"}
        with patch.object(deployment, "_get", return_value=(200, json.dumps(body))):
            self.assertEqual(deployment.get_capabilities("127.0.0.1")["capture_port"], 8081)
        body["capture_preprocess_hash"] = "mismatched"
        with patch.object(deployment, "_get", return_value=(200, json.dumps(body))):
            with self.assertRaises(deployment.DeploymentError):
                deployment.get_capabilities("127.0.0.1")

    def test_only_404_is_legacy_not_a_transient_server_failure(self):
        with patch.object(deployment, "_get", return_value=(404, "missing")):
            with self.assertRaises(deployment.LegacyFirmwareError):
                deployment.get_capabilities("127.0.0.1")
        with patch.object(deployment, "_get", return_value=(500, "temporary failure")):
            with self.assertRaises(deployment.DeploymentError) as caught:
                deployment.get_capabilities("127.0.0.1")
            self.assertNotIsInstance(caught.exception, deployment.LegacyFirmwareError)


if __name__ == "__main__":
    unittest.main()
