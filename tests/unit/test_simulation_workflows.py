"""Focused checks for offline ingestion, sync guards and upgrade uncertainty."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from console.device.access import SimulationDeviceAccess
from console.device.device_client import DeviceError
from console.device.session import DeviceLifetime
from console.firmware import upgrade_flow
from console.simulation import templates, upgrade
from console.simulation.motion import sample
from tests.fixtures.firmware import app_image


class SimulationWorkflowTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.storage = Path(root) / "sandbox"
        self.img = Path(root) / "选择 文件.bin"
        self.img.write_bytes(app_image())
        self.journal = self.storage / "pending.json"
        self.sim = SimulationDeviceAccess()
        self.lifetime = DeviceLifetime()
        self.events = []

    def client(self):
        return self.sim.client(self.sim.host, lifetime=self.lifetime)

    def prepare_file(self):
        return self.sim.prepare_file_upgrade(self.client(), self.sim.identity, self.storage, self.img, None)

    def install(self, job, cancel=None):
        return self.sim.install_firmware(
            job, self.client(), self.sim.host, self.journal, cancel or Event(),
            lambda name, **payload: self.events.append((name, payload)), lifetime=self.lifetime,
        )

    def test_altered_image_cancel_and_wrong_device_never_start_upload(self):
        self.sim.load_scenario("multiple")
        job = self.prepare_file()
        self.img.write_bytes(app_image(b"changed"))
        with self.assertRaisesRegex(upgrade_flow.Error, "固件内容变化"):
            self.install(job)
        self.assertFalse(self.journal.exists())
        job = self.prepare_file()
        cancel = Event()
        cancel.set()
        with self.assertRaisesRegex(upgrade_flow.Error, "已取消"):
            self.install(job, cancel)
        other = next(host for host in self.sim.devices if host != self.sim.host)
        with self.assertRaisesRegex(DeviceError, "目标已改变"):
            self.sim.install_firmware(
                job, self.sim.client(other), other, self.journal, Event(), lambda *_a, **_k: None,
                lifetime=self.lifetime,
            )
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.sim.writes["firmware_uploads"], 0)

    def test_lost_receipt_verifies_by_read_only_reconnect(self):
        self.sim.load_scenario("new_ip")
        self.sim.set_fault("receipt_lost")
        job = self.prepare_file()
        old_host = self.sim.host
        with self.assertRaisesRegex(upgrade_flow.Error, "回执丢失"):
            self.install(job)
        pending = upgrade_flow.read(self.journal)
        self.assertEqual(pending["stage"], "uncertain")
        self.assertNotEqual(self.sim.host, old_host)
        self.assertEqual(self.sim.find_reconnected(job["target"]["id"], Event()).ip, self.sim.host)
        self.assertTrue(all(upgrade.verify(pending, self.client())["checks"].values()))
        with self.assertRaisesRegex(upgrade_flow.Error, "尚待核对"):
            self.install(self.prepare_file())
        self.assertEqual(self.sim.writes["firmware_uploads"], 1)

    def test_concurrent_install_attempts_can_only_upload_once(self):
        job = self.prepare_file()
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.install, job) for _ in range(2)]
        self.assertEqual(sum(attempt.exception() is None for attempt in attempts), 1)
        failure = next(attempt.exception() for attempt in attempts if attempt.exception() is not None)
        self.assertIsInstance(failure, upgrade_flow.Error)
        self.assertIn("尚待核对", str(failure))
        self.assertEqual(self.sim.writes["firmware_uploads"], 1)

    def test_wrong_version_and_transfer_interruption_have_distinct_readback(self):
        for fault, state, boot in (("upload_interrupted", "uncertain", False), ("wrong_version", "received", True)):
            with self.subTest(fault=fault):
                self.sim.load_scenario("home")
                self.journal.unlink(missing_ok=True)
                self.sim.set_fault(fault)
                job = self.prepare_file()
                if fault == "upload_interrupted":
                    with self.assertRaisesRegex(DeviceError, "上传中断"):
                        self.install(job)
                else:
                    self.install(job)
                pending = upgrade_flow.read(self.journal)
                self.assertEqual(pending["stage"], state)
                readback = upgrade.verify(pending, self.client())
                self.assertEqual(readback["checks"]["启动周期已变化"], boot)
                self.assertFalse(readback["checks"]["模拟固件版本"])
                self.assertEqual(self.sim.writes["firmware_uploads"], 1)

    def test_legacy_requires_visible_hotspot_and_upgrade_unlocks_longer_window(self):
        self.sim.load_scenario("legacy")
        with self.assertRaisesRegex(DeviceError, "固定 3 秒"):
            self.sim.motion_seconds(self.sim.host, 5)
        with self.assertRaisesRegex(DeviceError, "切到热点"):
            self.prepare_file()
        host = self.sim.host
        self.sim.configure(host, **dict(self.sim.describe(host), hotspot_visible=False))
        with self.assertRaisesRegex(DeviceError, "热点不可见"):
            self.prepare_file()
        self.assertFalse(self.journal.exists())
        self.sim.configure(host, **dict(self.sim.describe(host), hotspot_visible=True, network="ap"))
        job = self.sim.prepare_demo_upgrade(self.client(), self.sim.identity, self.storage, 5)
        self.assertEqual(job["simulation_route"], "模拟专用热点")
        self.install(job)
        self.assertTrue(all(upgrade.verify(job, self.client())["checks"].values()))
        self.assertEqual(self.sim.motion_seconds(host, 5), 5)

    def test_template_bad_integrity_wrong_target_and_dropped_samples(self):
        target = upgrade_flow.capture_device(self.client(), self.sim.identity)
        payload = dict(format=templates.FORMAT, device_id=self.sim.identity, seconds=3,
                       templates=[dict(slot=0, id="fixture", frames=[sample(i, "sweep", i) for i in range(46)])])
        clean = dict(payload=payload, sha256=templates.digest(payload))
        bad_hash = dict(clean, sha256="wrong")
        missing_frame = deepcopy(payload)
        missing_frame["templates"][0]["frames"].pop(12)
        wrong_target = dict(payload, device_id="000000000011")
        packages = [bad_hash] + [dict(payload=p, sha256=templates.digest(p)) for p in (missing_frame, wrong_target)]
        for bad in packages:
            with self.assertRaisesRegex(ValueError, "模拟模板包无效"):
                templates.install_sync(self.sim, self.client(), target, bad, self.lifetime)
        self.assertEqual(self.sim.writes["template_installs"], 0)
        self.assertEqual(self.sim.boot, target["boot"])

        self.sim.set_fault("template_error")
        with self.assertRaisesRegex(DeviceError, "当前绑定已保留"):
            templates.install_sync(self.sim, self.client(), target, clean, self.lifetime)
        self.assertEqual(self.sim.writes["template_installs"], 0)
        self.sim.recover()
        host = templates.install_sync(self.sim, self.client(), target, clean, self.lifetime)
        self.assertEqual(self.sim.get_capabilities(host)["simulation_template"]["sha256"], clean["sha256"])
        self.assertEqual(self.client().bindings(), target["bindings"])
        self.assertEqual(self.sim.writes["template_installs"], 1)
        with self.assertRaisesRegex(DeviceError, "最长 3 秒"):
            self.sim.motion_seconds(host, 5)

    def test_optional_matcher_missing_is_never_reported_as_a_match(self):
        with (patch.dict(sys.modules, {"console.inference.alpha_trajectory": None}),
              self.assertRaisesRegex(ValueError, "没有识别结果")):
            templates.match_example(0, 3)
