"""A restored round keeps original training evidence and historical model identity."""
from pathlib import Path
import shutil
import tempfile
import threading
import unittest

from console.models.model_package import validate_model_package
from console.storage import gesture_dataset as dataset_v3
from console.storage.round_backup import RECEIPT, backup_round, restore_round
from console.storage.io import atomic_json
from console.training.workflow import current_model_v3, diagnostic_model
from tests.fixtures.training import attempt
from tests.fixtures import model as fixtures


class RoundBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "原始轮次"
        self.backup = self.root / "备份"
        self.restored = self.root / "恢复"
        self.cancel = threading.Event()
        self.events = []
        dataset_v3.save_attempt(self.source, 1, attempt(), True)

    def emit(self, event, **payload):
        self.events.append((event, payload))

    def test_restore_verified_samples_archives_and_unchanged_model_provenance(self):
        historical = fixtures.PackageFixture()
        historical.setUp()
        self.addCleanup(historical.doCleanups)
        archive = dataset_v3.archive_gesture(self.source, 1)
        dataset_v3.save_attempt(self.source, 0, attempt(), True)
        run = self.source / ".gesture-trainer/runs/history"
        shutil.copytree(historical.run, run)
        manifest = run / "training-result.json"
        atomic_json(self.source / ".gesture-trainer/state.json",
                    {"status": "complete", "result": manifest.relative_to(self.source).as_posix()})

        self.assertEqual(backup_round(self.source, self.backup, self.cancel, self.emit), self.backup)
        self.assertTrue((self.backup / RECEIPT).is_file())
        self.assertEqual(restore_round(self.backup, self.restored, self.cancel, self.emit), self.restored)
        self.assertFalse((self.restored / RECEIPT).exists())
        self.assertEqual(dataset_v3.validate_dataset(self.source)["dataset_sha256"],
                         dataset_v3.validate_dataset(self.restored)["dataset_sha256"])
        restored_model, _ = diagnostic_model(self.restored)
        self.assertEqual(restored_model.read_bytes(), manifest.read_bytes())
        self.assertEqual(validate_model_package(restored_model)["model_bundle_sha256"],
                         validate_model_package(manifest)["model_bundle_sha256"])
        self.assertIsNone(current_model_v3(self.restored)[0])
        self.assertEqual(dataset_v3.load_archived_attempts(self.restored, 1)[0]["archive_id"], archive["id"])
        dataset_v3.restore_gesture(self.restored, 1)
        self.assertEqual(dataset_v3.scan_dataset_v3(self.restored)[1].count, 1)
        self.assertEqual(dataset_v3.scan_dataset_v3(self.source)[1].count, 0)

    def test_changed_or_missing_backup_file_refuses_to_publish(self):
        backup_round(self.source, self.backup, self.cancel, self.emit)
        changed = self.backup / "1.csv"
        changed.write_bytes(changed.read_bytes() + b"\n")
        for absent in (False, True):
            with self.subTest(absent=absent):
                if absent:
                    changed.unlink()
                with self.assertRaisesRegex(ValueError, "摘要不符"):
                    restore_round(self.backup, self.restored, self.cancel, self.emit)
                self.assertFalse(self.restored.exists())

    def test_interruption_and_existing_destination_preserve_source(self):
        original = (self.source / "1.csv").read_bytes()

        def cancel_after_copy(event, **payload):
            if event == "progress":
                self.cancel.set()

        with self.assertRaisesRegex(ValueError, "已取消"):
            backup_round(self.source, self.backup, self.cancel, cancel_after_copy)
        self.assertFalse(self.backup.exists())
        self.assertEqual(list(self.root.glob(".round-copy-*")), [])
        self.cancel.clear()
        self.backup.mkdir()
        (self.backup / "sample").write_bytes(b"prior backup")
        with self.assertRaisesRegex(ValueError, "全新"):
            backup_round(self.source, self.backup, self.cancel, self.emit)
        self.assertEqual((self.backup / "sample").read_bytes(), b"prior backup")
        self.assertEqual((self.source / "1.csv").read_bytes(), original)
