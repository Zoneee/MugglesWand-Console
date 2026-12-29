"""Exercise the real Tk entry points using isolated data and a simulated wand."""
import json
import threading
import unittest
from unittest.mock import patch

from tests.fixtures import center as fixtures
from tests.fixtures.device import ID
from console.models import model_install
from console.models.install_journal import InstallJournal
from console.storage.gesture_dataset import save_attempt, validate_dataset
from console.storage.round_backup import RECEIPT
from tests.fixtures.training import attempt


class TrainingRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CenterFixture()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app

    def test_resume_button_reads_only_and_blocks_conflicting_task_starts(self):
        device = self.fixture.fake
        identity = ID
        device.caps["model_install_version"] = 1
        self.fixture.read()
        self.app.go("手势训练")
        self.app._train_tab("模型训练")
        receipt = InstallJournal(self.app.storage, identity).path
        receipt.parent.mkdir()
        receipt.write_text(json.dumps({"result": str(self.fixture.tmp / "moved.json"),
                                       "seconds": 3, "digest": "d" * 64}))
        original = device.request
        entered = threading.Event()
        release = threading.Event()

        def request(method, path, body=None):
            if path != model_install.PATH:
                return original(method, path, body)
            device.calls.append((method, path))
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release the response")
            return {"device_id": identity, "boot_id": 42, "model_install_version": 1,
                    "storage_available": True, "max_model_bytes": model_install.MAX_MODEL_BYTES,
                    "active_model_kind": "personal", "active_model_install_sha256": "d" * 64,
                    "active_model_sha256": "e" * 64, "active_model_bundle_sha256": "f" * 64,
                    "pending_model_install_sha256": ""}

        self.app.refresh()
        self.assertEqual(self.app.upload_button.cget("text"), "核验上次安装")
        with patch.object(device, "request", side_effect=request), patch.object(self.app, "_check"):
            self.app.upload_button.invoke()
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(self.app.wizard_running)
                self.assertEqual(self.app.background, "核验模型安装")
                self.assertTrue(self.app.capture_buttons[0].instate(["disabled"]))
                self.app._start("采集", lambda: self.fail("capture must be busy"))
                self.assertFalse(self.app.busy)
            finally:
                release.set()
            self.fixture.pump(lambda: self.app.background is None)
        self.assertIn("已回读个人模型激活", self.app.training_note.get())
        self.assertFalse(receipt.exists())
        self.assertFalse([call for call in device.calls if call[0] != "GET"])

    def test_backup_restore_buttons_publish_and_select_a_verified_round(self):
        source = self.fixture.tmp / "round"
        save_attempt(source, 0, attempt(), True)
        self.app.go("手势训练")
        self.app.refresh()
        self.assertIn(str(source.resolve()), self.app.round_path.get())
        with (patch("console.ui.pages.training_tasks.filedialog.askdirectory", return_value=str(self.fixture.tmp)),
              patch("console.ui.pages.training_tasks.messagebox.askyesno", return_value=True)):
            self.app.backup_round_button.invoke()
            self.fixture.pump(lambda: self.app.background is None)
        backups = list(self.fixture.tmp.glob("round-备份-*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / RECEIPT).is_file())
        with (patch("console.ui.pages.training_tasks.filedialog.askdirectory", return_value=str(backups[0])),
              patch("console.ui.pages.training_tasks.messagebox.askyesno", return_value=True)):
            self.app.restore_round_button.invoke()
            self.fixture.pump(lambda: self.app.background is None)
        restored = self.app.directory.get()
        self.assertNotEqual(restored, str(source))
        self.assertEqual(validate_dataset(restored)["dataset_sha256"], validate_dataset(source)["dataset_sha256"])
