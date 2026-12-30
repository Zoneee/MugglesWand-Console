"""The production simulation replays scenarios through real protocol readers."""

from copy import deepcopy
from threading import Event
import unittest

from console.bindings import binding_drafts
from console.device import center_device
from console.device.access import SimulationDeviceAccess
from console.device.device_client import DeviceError
from console.device.session import DeviceLifetime, SessionEnded
from console.diagnostics import runtime_log
from console.simulation.scenarios import PRESET_FAULTS, SCENARIOS


class SimulationDeviceTests(unittest.TestCase):
    def setUp(self):
        self.access = SimulationDeviceAccess()

    def test_twelve_scenarios_replay_and_can_recover(self):
        sim = self.access
        self.assertEqual(len(SCENARIOS), 12)
        for name in SCENARIOS:
            for _ in range(2):
                with self.subTest(name=name):
                    sim.load_scenario(name)
                    self.assertEqual(sim.scenario, name)
                    hosts = sim.discover(Event(), None).devices
                    self.assertEqual(len(hosts), {"no_device": 0, "multiple": 2}.get(name, 1))
                    if name == "multiple":
                        self.assertTrue(all(wand.require_choice for wand in hosts))
                        self.assertEqual(len({wand.device_id for wand in hosts}), 2)
                    if hosts:
                        report = sim.verify(hosts[0], Event(), None).report
                        self.assertEqual(report["control"], name != "legacy")
                        self.assertEqual(report["capture"], name != "legacy")
                        self.assertEqual(report["network"]["mode"], "ap" if name == "hotspot" else "sta")
                    if name in PRESET_FAULTS:
                        self.assertTrue(sim.fault_active(name))
                    if name == "network_loss":
                        sim.set_fault(name)
                        self.assertFalse(sim.discover(Event(), None).devices)
                    if name == "new_ip":
                        host = sim.host
                        self.assertNotEqual(sim.reboot(host), host)
                        self.assertFalse(sim.find_at(host, Event(), None).devices)
                    if name == "hidden_hotspot":
                        host = sim.host
                        state = sim.describe(host)
                        self.assertFalse(state["hotspot_visible"])
                        sim.configure(host, **dict(state, network="ap"))
                        self.assertFalse(sim.discover(Event(), None).devices)
                        sim.configure(host, **dict(state, network="sta"))
                    sim.recover()
                    self.assertEqual(sim.scenario, name)
                    self.assertTrue(sim.discover(Event(), None).devices)
                    self.assertFalse(sim.faults)

    def test_partial_save_and_preference_readback_after_reboot(self):
        sim = self.access
        sim.load_scenario("partial_save")
        host, ident, boot = sim.host, sim.identity, sim.boot
        client = sim.client(host)
        client.set_settings(True, True, 0)
        original = center_device.read_config(client, ident, boot)
        with self.assertRaises(center_device.ConfigSaveError) as raised:
            center_device.save_config(client, original, {"wifi": "Studio", "ap": "Second", "ble": "Third"})
        self.assertEqual(raised.exception.outcomes, {"wifi": "confirmed", "ap": "unknown", "ble": "unattempted"})
        before = sim.snapshot(client, ident, True)
        self.assertEqual(before["config"]["wifi"], "Studio")
        self.assertNotEqual(before["telemetry"]["wifi_ssid"], "Studio")
        sim.recover()
        center_device.save_config(client, before["config"], {"ap": "Second"})
        next_host = sim.reboot(host, change_address=True)
        self.assertFalse(sim.check(host)["control"])
        self.assertEqual(sim.find_reconnected(ident, Event()).ip, next_host)
        after = sim.snapshot(sim.client(next_host), ident, True)
        self.assertEqual(after["telemetry"]["wifi_ssid"], "Studio")
        self.assertEqual(after["config"]["ap"], "Second")
        self.assertTrue(after["settings"]["recognition_enabled"])
        self.assertTrue(after["settings"]["debug_enabled"])
        self.assertGreater(after["telemetry"]["boot_id"], boot)

    def test_bindings_conflict_event_paging_and_lease(self):
        sim = self.access
        lifetime = DeviceLifetime()
        client = sim.client(sim.host, lifetime=lifetime)
        original = binding_drafts.read_table(client, sim.identity)
        rows = deepcopy(original["bindings"]["bindings"])
        rows[0]["function"] = dict(type="ha", parameter="simulated_action")
        payload = dict(expected_revision=0, bindings=rows)
        sim.set_fault("binding_conflict")
        status, current = binding_drafts.commit(client, sim.identity, payload, None)
        self.assertEqual(status, "conflict")
        self.assertEqual(current["revision"], 1)
        self.assertEqual(current["bindings"][0]["function"]["type"], "none")
        sim.recover()
        status, saved = binding_drafts.commit(client, sim.identity, dict(payload, expected_revision=1), None)
        self.assertEqual(status, "saved")
        self.assertEqual(saved["bindings"], rows)
        client.set_settings(True, False, 0)
        for _ in range(20):
            sim.emit_gesture(sim.host, 0)
        info, events = runtime_log.read_batch(client, sim.identity, ("", None, 0))
        self.assertEqual([event["seq"] for event in events], list(range(1, info["newest"] + 1)))
        self.assertEqual(events[-1]["source"], "simulation")
        self.assertEqual(events[-1]["function"], "ha")
        self.assertTrue(lifetime.retire())
        with self.assertRaises(SessionEnded):
            runtime_log.execute(client, sim.identity, 2, "trigger", 0)
        self.assertEqual(sim.writes["/api/gesture-bindings"], 1)

    def test_template_fault_does_not_write_and_recovery_reuses_binding_validation(self):
        sim = self.access
        sim.load_scenario("template_error")
        client = sim.client(sim.host)
        rows = client.bindings()["bindings"]
        rows[0]["enabled"] = False
        identity = dict(expected_id=sim.identity, expected_boot=sim.boot, expected_revision=0)
        with self.assertRaisesRegex(DeviceError, "模板安装失败"):
            sim.install_template(sim.host, rows, **identity)
        self.assertEqual(client.bindings()["revision"], 0)
        sim.recover()
        sim.install_template(sim.host, rows, **identity)
        self.assertFalse(client.bindings()["bindings"][0]["enabled"])
        with self.assertRaises(DeviceError):
            sim.install_template(sim.host, rows, **identity)

    def test_preserve_recovers_identity_and_bindings_for_each_wand(self):
        sim = self.access
        sim.load_scenario("multiple")
        first, second = sim.discover(Event(), None).devices
        edited = "010203040506"
        sim.configure(first.ip, **dict(sim.describe(first.ip), device_id=edited))
        sim.client(second.ip).set_settings(True, False, 0)
        sim.load_scenario("home", preserve=True)
        sim.load_scenario("multiple", preserve=True)
        self.assertEqual(sim.identity, edited)
        self.assertTrue(sim.client(second.ip).settings()["recognition_enabled"])
        sim.load_scenario("multiple")
        self.assertEqual(sim.identity, first.device_id)
        self.assertFalse(sim.client(second.ip).settings()["recognition_enabled"])
