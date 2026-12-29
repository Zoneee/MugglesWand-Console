"""No capture data or physical device is needed to exercise install recovery."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import threading
import unittest

from console.models import model_install as protocol
from console.models.install_journal import InstallJournal
from console.device.device_client import DeviceError
from tests.unit import test_model_package as fixtures


DEVICE = "123456abcdef"
OTHER = "fedcba654321"


class Wand:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []
        self.lose_upload = False
        self.persist_upload = True
        self.lose_reboot = False
        self.activate_on_reboot = True
        self.status = {
            "model_install_version": 1, "device_id": DEVICE, "boot_id": 7, "storage_available": True,
            "max_model_bytes": protocol.MAX_MODEL_BYTES, "active_model_install_sha256": "",
            "pending_model_install_sha256": "", "active_model_sha256": "",
            "active_model_bundle_sha256": "", "active_model_kind": "builtin",
        }

    def activate(self):
        self.status.update(
            active_model_install_sha256=self.payload.digest, active_model_sha256=self.payload.model_sha256,
            active_model_bundle_sha256=self.payload.bundle_sha256, active_model_kind="personal",
            pending_model_install_sha256="", boot_id=8,
        )

    def request(self, method, path, data=None):
        self.calls.append((method, path))
        if path == "/api/capabilities":
            return {key: self.status[key] for key in ("device_id", "model_install_version")}
        if path == protocol.PATH:
            return self.status.copy()
        if path == "/api/device/telemetry":
            return {key: self.status[key] for key in ("device_id", "boot_id")} | {"next_action": 81}
        if path == "/api/device/actions":
            assert data == dict(device_id=DEVICE, boot_id=7, request_id=81, action="reboot")
            if self.activate_on_reboot:
                self.activate()
            if self.lose_reboot:
                raise DeviceError("reboot receipt lost")
            return {"accepted": True}
        raise AssertionError((method, path))

    def post_model(self, content, identity, boot, digest):
        self.calls.append(("POST", protocol.PATH))
        assert (content, identity, boot, digest) == (self.payload.content, DEVICE, 7, self.payload.digest)
        if self.persist_upload:
            self.status["pending_model_install_sha256"] = digest
        if self.lose_upload:
            raise DeviceError("upload receipt lost")
        return 202, self.status.copy()

    @property
    def writes(self):
        return [path for method, path in self.calls if method == "POST"]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PackageTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.original = self.fixture.run / "training-result.json"
        self.payload = protocol.encode(self.original, 3)
        storage = TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.storage = Path(storage.name)
        self.journal = InstallJournal(self.storage, DEVICE)
        self.wand = Wand(self.payload)
        self.cancel = threading.Event()

    @staticmethod
    def emit(event, **values):
        pass

    def reconnect(self, identity, target, cancel):
        return protocol.read_status(self.wand, identity)

    def start(self, reconnect=None):
        return self.journal.start(self.wand, self.payload, self.original, 3, self.cancel, self.emit,
                                  reconnect=reconnect or self.reconnect)

    def continue_install(self, check, source=None):
        return self.journal.continue_install(self.wand, check, self.cancel, self.emit,
                                             reconnect=self.reconnect, source=source)

    def legacy(self):
        self.journal.path.parent.mkdir()
        self.journal.path.write_text(json.dumps({"result": str(self.original), "seconds": 3,
                                                "digest": self.payload.digest}))

    def test_lost_replies_can_be_verified_after_source_is_moved(self):
        self.wand.lose_upload = self.wand.lose_reboot = True
        with self.assertRaisesRegex(DeviceError, "unreachable"):
            self.start(lambda *_: (_ for _ in ()).throw(DeviceError("unreachable")))
        self.assertEqual(self.wand.writes, [protocol.PATH, "/api/device/actions"])
        record = json.loads(self.journal.path.read_bytes())
        self.assertEqual((record["device_id"], record["digest"], record["model_sha256"], record["bundle_sha256"]),
                         (DEVICE, self.payload.digest, self.payload.model_sha256, self.payload.bundle_sha256))
        self.original.parent.rename(self.original.parent.with_name("moved"))
        self.wand.calls.clear()
        self.assertEqual(self.journal.verify(self.wand).action, "verified")
        self.assertTrue(self.journal.path.is_file())
        self.assertEqual(self.journal.verify(self.wand, settle=True).action, "verified")
        self.assertFalse(self.journal.path.exists())
        self.assertEqual(self.wand.writes, [])
        self.assertEqual(len(list(self.journal.path.parent.glob("archive/*.json"))), 1)

    def test_matching_pending_activates_without_model_source(self):
        original_post = self.wand.post_model

        def stop_after_upload(*args):
            result = original_post(*args)
            self.cancel.set()
            return result

        self.wand.post_model = stop_after_upload
        with self.assertRaisesRegex(DeviceError, "等待激活"):
            self.start()
        self.cancel.clear()
        self.original.unlink()
        check = self.journal.verify(self.wand)
        self.assertEqual(check.action, "activate")
        self.assertEqual(self.continue_install(check)["active_model_install_sha256"], self.payload.digest)
        self.assertEqual(self.wand.writes, [protocol.PATH, "/api/device/actions"])

    def test_success_receipt_alone_cannot_settle_the_journal(self):
        def stale_receipt(*_):
            self.wand.calls.append(("POST", protocol.PATH))
            state = self.wand.status.copy()
            return 200, state | {
                "active_model_kind": "personal", "active_model_install_sha256": self.payload.digest,
                "active_model_sha256": self.payload.model_sha256,
                "active_model_bundle_sha256": self.payload.bundle_sha256,
            }

        self.wand.post_model = stale_receipt
        with self.assertRaisesRegex(DeviceError, "独立回读不一致"):
            self.start()
        self.assertEqual(self.wand.writes, [protocol.PATH])
        self.assertTrue(self.journal.path.is_file())

    def test_unknown_upload_without_receipt_is_never_replayed(self):
        self.wand.persist_upload = False
        self.wand.lose_upload = True
        with self.assertRaisesRegex(DeviceError, "receipt lost"):
            self.start()
        check = self.journal.verify(self.wand)
        self.assertEqual(check.action, "archive")
        with self.assertRaisesRegex(ValueError, "先核验"):
            self.continue_install(check)
        self.wand.status["pending_model_install_sha256"] = "a" * 64
        with self.assertRaisesRegex(DeviceError, "另一份"):
            self.journal.archive_abnormal(self.wand)
        self.wand.status["pending_model_install_sha256"] = ""
        archived = self.journal.archive_abnormal(self.wand)
        self.assertTrue(archived.is_file())
        self.assertEqual(self.wand.writes, [protocol.PATH])

    def test_unknown_reboot_is_never_replayed(self):
        self.wand.lose_reboot = True
        self.wand.activate_on_reboot = False
        with self.assertRaisesRegex(DeviceError, "尚未读到"):
            self.start()
        check = self.journal.verify(self.wand)
        self.assertEqual(check.action, "wait")
        with self.assertRaisesRegex(ValueError, "先核验"):
            self.continue_install(check)
        self.assertEqual(self.wand.writes, [protocol.PATH, "/api/device/actions"])
        self.wand.activate()
        self.assertEqual(self.journal.verify(self.wand, settle=True).action, "verified")

    def test_damaged_record_requires_fresh_empty_status_and_matching_archive_confirmation(self):
        self.journal.path.parent.mkdir()
        self.journal.path.write_bytes(b"invalid JSON")
        self.wand.status["storage_available"] = False
        self.assertEqual(self.journal.verify(self.wand).action, "blocked")
        self.wand.status["storage_available"] = True
        check = self.journal.verify(self.wand)
        self.assertEqual(check.action, "archive")
        self.journal.path.write_bytes(b"replaced record")
        with self.assertRaisesRegex(DeviceError, "记录已变化"):
            self.journal.archive_abnormal(self.wand, expected=check)
        updated = self.journal.verify(self.wand)
        path = self.journal.archive_abnormal(self.wand, expected=updated)
        self.assertEqual(path.read_bytes(), b"replaced record")
        self.assertEqual(self.wand.writes, [])

    def test_prepared_task_accepts_only_same_package_at_new_path(self):
        self.wand.status["storage_available"] = False
        with self.assertRaisesRegex(DeviceError, "存储暂不可用"):
            self.start()
        self.wand.status["storage_available"] = True
        check = self.journal.verify(self.wand)
        self.assertEqual(check.action, "upload")
        other = self.original.parent.with_name("replacement")
        shutil.copytree(self.original.parent, other)
        alternate = other / self.original.name
        data = json.loads(alternate.read_bytes())
        data["mean"][0] += 1
        data.pop("model_bundle_sha256", None)
        alternate.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "摘要不一致"):
            self.continue_install(check, alternate)
        self.assertEqual(self.wand.writes, [])
        self.assertTrue(self.journal.path.exists())
        shutil.copyfile(self.original, alternate)
        self.original.unlink()
        self.assertEqual(self.continue_install(check, alternate)["active_model_sha256"], self.payload.model_sha256)

    def test_legacy_record_can_verify_without_a_model_but_does_not_guess_reboot(self):
        self.legacy()
        self.original.unlink()
        self.wand.status["pending_model_install_sha256"] = self.payload.digest
        self.assertEqual(self.journal.verify(self.wand).action, "wait")
        self.wand.activate()
        self.assertEqual(self.journal.verify(self.wand, settle=True).action, "verified")
        self.assertEqual(self.wand.writes, [])

    def test_readback_refuses_wrong_device_or_runtime_hash(self):
        self.wand.status["storage_available"] = False
        with self.assertRaises(DeviceError):
            self.start()
        self.wand.activate()
        self.wand.status["device_id"] = OTHER
        with self.assertRaisesRegex(DeviceError, "身份不一致"):
            self.journal.verify(self.wand, settle=True)
        self.wand.status["device_id"] = DEVICE
        for key in ("active_model_sha256", "active_model_bundle_sha256", "active_model_install_sha256"):
            with self.subTest(key=key):
                old = self.wand.status[key]
                self.wand.status[key] = "b" * 64
                self.assertNotEqual(self.journal.verify(self.wand, settle=True).action, "verified")
                self.assertTrue(self.journal.path.is_file())
                self.wand.status[key] = old
        self.assertEqual(self.wand.writes, [])

    def test_concurrent_start_cannot_write_over_an_unconfirmed_task(self):
        entered = threading.Event()
        release = threading.Event()
        original_post = self.wand.post_model

        def wait_for_second(*args):
            entered.set()
            if not release.wait(3):
                raise AssertionError("second task did not release the test barrier")
            return original_post(*args)

        self.wand.post_model = wait_for_second
        self.wand.persist_upload = False
        self.wand.lose_upload = True
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.start)
            self.assertTrue(entered.wait(3))
            second = workers.submit(self.start)
            release.set()
            with self.assertRaisesRegex(DeviceError, "receipt lost"):
                first.result(timeout=5)
            with self.assertRaisesRegex(DeviceError, "已有本机安装记录"):
                second.result(timeout=5)
        self.assertEqual(self.wand.writes, [protocol.PATH])
