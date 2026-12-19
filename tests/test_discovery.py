"""Deterministic discovery on simulated links. No LAN traffic."""
import ipaddress
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wand_discovery as wd
import deployment
import deployment_v4
from preprocessing_v3 import PROFILE_HASH, PROFILE_ID

ID = "abcdef123456"
OTHER = "123456abcdef"
NAME = "wand-caf123.local"
IP = "192.168.3.25"
OLD = "192.168.3.11"


def capability(identity=ID):
    return dict(type="capabilities", device_id=identity, device_control_version=4, sample_hz=100,
                model_kind="personal", capture_protocol=2, capture_port=8081, capture_max_motion_ms=3000,
                inference_max_motion_ms=3000, supported_preprocess=[PROFILE_ID],
                capture_preprocess_hash=PROFILE_HASH, network_version=1)


def avahi(ip, name=NAME):
    return f"=;wlan0;IPv4;wand;_http._tcp;local;{name};{ip};80;\n"


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"config"/"last.json"
        self.commands = []
        self.progress = []
        self.networks = {ipaddress.ip_network("192.168.3.0/24")}
        self.advertised = avahi(IP)
        self.byname = ""
        self.api = {IP: capability()}
        self.probes = []
        self.cancel = threading.Event()
        for target, value in (("local_networks", lambda:self.networks), ("_command",self.command),
                              ("_get", self.http)):
            p = patch.object(wd,target,value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(wd.DeviceClient, "network_status",
                         lambda client:dict(mode="ap" if client.host==wd.AP_IP else "sta",
                                            last_rssi=-60,device_id=self.api[client.host]["device_id"]))
        p.start()
        self.addCleanup(p.stop)

    def command(self, args, timeout):
        self.commands.append(args)
        if args[0]=="avahi-browse":
            return self.advertised, bool(self.advertised)
        self.assertEqual(args,["getent","ahostsv4",NAME])
        return self.byname, True

    def http(self, ip, path, **_):
        self.probes.append((ip,path))
        data = self.api.get(ip)
        if data == "legacy" and path=="/":
            return 200,"Muggles' Wand, /ws, IMU"
        if data == "ota":
            if path=="/":
                return 200,"ESP32 OTA Ready\nVisit /update"
            if path=="/api/ota/identity":
                return 200,json.dumps(dict(device_id=ID,type="ota_identity",api_version=4))
        if isinstance(data,dict) and path=="/api/capabilities":
            return 200,json.dumps(data)
        return 404,""

    def find(self, **options):
        return wd.discover(self.cancel,self.progress.append,path=self.path,**options)

    def test_filters_advertisements_and_probes_only_matching_local_endpoints(self):
        self.advertised += (avahi(OLD,"printer.local")+avahi("192.168.5.15")+
                            avahi("127.0.0.1")+avahi("192.168.3.10").replace(";80;",";81;")+
                            avahi(OLD).replace("_http","_ipp")+avahi(IP))
        result=self.find()
        self.assertEqual(self.probes,[(IP,"/api/capabilities")])
        self.assertEqual(len(result.devices),1)
        wand=result.devices[0]
        self.assertEqual((wand.ip,wand.hostname,wand.device_id,wand.mode,wand.rssi),(IP,NAME,ID,"sta",-60))
        self.assertFalse(self.path.exists(),"only a successful connection may remember a device")

    def test_lost_avahi_uses_saved_hostname_and_ignores_reused_address(self):
        wd.remember(wd.Wand(OLD,NAME,ID),self.path)
        self.advertised=""
        self.byname=f"{IP} STREAM {NAME}\n{IP} DGRAM {NAME}"
        self.api[OLD]=capability(OTHER)
        result=self.find()
        self.assertEqual([w.ip for w in result.devices],[IP])
        self.assertIn("Avahi",result.note)
        self.assertEqual(set(self.probes),{(OLD,"/api/capabilities"),(IP,"/api/capabilities")})
        self.assertEqual(wd.load_last(self.path).ip,OLD)
        wd.remember(result.devices[0],self.path)
        self.assertEqual(wd.load_last(self.path).ip,IP)

    def test_connected_hotspot_and_ota_keep_station_hostname(self):
        self.networks={ipaddress.ip_network("192.168.4.0/24")}
        wd.remember(wd.Wand(IP,NAME,ID),self.path)
        self.api[wd.AP_IP]=capability()
        ap,=self.find().devices
        self.assertEqual((ap.ip,ap.mode,ap.rssi),(wd.AP_IP,"ap",None))
        wd.remember(ap,self.path)
        self.assertEqual(wd.load_last(self.path).hostname,NAME)
        self.api[wd.AP_IP]="ota"
        ota,=self.find().devices
        with patch.object(wd,"check_wand",side_effect=AssertionError("normal checks in OTA")):
            result=wd.verify(ota,self.cancel,self.progress.append)
        self.assertEqual(result.report["mode"],"ota")
        self.assertFalse(result.report["capture"])
        self.assertEqual(ota.device_id,ID)
        self.assertIn((wd.AP_IP,"/api/ota/identity"),self.probes)

    def test_malformed_cache_and_unknown_pages_are_never_wands(self):
        self.path.parent.mkdir()
        self.path.write_text('{"ip":"192.168.3.11","hostname":"--help","device_id":"abcdef123456"}')
        self.api[IP]={"device_id":ID,"capture_protocol":2}
        self.assertFalse(self.find().devices)
        self.assertNotIn((OLD,"/api/capabilities"),self.probes)
        self.api[IP]=dict(capability(),device_id="wrong")
        self.assertFalse(self.find().devices)
        self.api[IP]="printer"
        self.assertFalse(self.find().devices)

    def test_legacy_and_reassigned_advertised_address_need_explicit_selection(self):
        self.api[IP]="legacy"
        old,=self.find().devices
        self.assertTrue(old.require_choice)
        self.assertFalse(old.device_id)
        wd.remember(wd.Wand(IP,NAME,OTHER),self.path)
        self.api[IP]=capability()
        changed,=self.find().devices
        self.assertTrue(changed.require_choice)

    def test_multiple_names_and_ips_for_one_id_are_deduplicated(self):
        self.advertised+=avahi(OLD,"another-aa1122.local")
        self.api[OLD]=capability()
        self.assertEqual(len(self.find().devices),1)
        self.api[OLD]=capability(OTHER)
        self.assertEqual({w.device_id for w in self.find().devices},{ID,OTHER})

    def test_changed_identity_aborts_before_running_full_check(self):
        wand,=self.find().devices
        self.api[IP]=capability(OTHER)
        with patch.object(wd,"check_wand") as check,self.assertRaises(wd.DiscoveryError):
            wd.verify(wand,self.cancel,self.progress.append)
        check.assert_not_called()

    def test_ota_build_stops_before_compiling_for_different_wand(self):
        with patch.object(deployment_v4, "get_capabilities", return_value=capability(OTHER)), \
             patch.object(deployment_v4, "prepare_firmware") as build, \
             self.assertRaisesRegex(deployment.DeploymentError, "不再对应所选魔杖"):
            deployment_v4.deploy_v4(IP, self.path.parent, 3, self.cancel, None,
                                     action="support", selected_id=ID)
        build.assert_not_called()

    def test_cross_device_motion_handshake_aborts_selection(self):
        found,=self.find().devices
        with patch.object(deployment,"get_capabilities",return_value=capability()), \
             patch.object(deployment,"_read_hello",side_effect=deployment.IdentityMismatch("changed")), \
             patch.object(deployment,"_read_info") as read, self.assertRaises(wd.DiscoveryError):
            wd.verify(found,self.cancel,self.progress.append)
        read.assert_not_called()

    def test_retry_is_bounded_and_deadline_does_not_wait_for_slow_worker(self):
        with patch.object(wd,"_get",side_effect=[TimeoutError(),(200,json.dumps(capability()))]) as get:
            self.assertEqual(self.find().devices[0].device_id,ID)
            self.assertEqual(get.call_count,2)
        release=threading.Event()
        def slow(*args):
            release.wait(4)
            return None
        start=time.monotonic()
        try:
            with patch.object(wd,"probe",side_effect=slow):
                self.assertIn("时限",self.find(timeout=.1).note)
            self.assertLess(time.monotonic()-start,1)
        finally:
            release.set()
