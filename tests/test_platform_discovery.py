"""Windows interface enumeration and mDNS fixtures. No external traffic."""
import ipaddress
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from console.device import mdns
from console.platform import network


def dnsname(name):
    return mdns._query(name, mdns.A)[12:-4]


def record(owner, kind, payload):
    return owner + struct.pack("!HHIH", kind, 1, 120, len(payload)) + payload


def answer(*records):
    return struct.pack("!6H", 0, 0x8400, 0, len(records), 0, 0) + b"".join(records)


class PlatformDiscoveryTests(unittest.TestCase):
    def test_windows_inventory_uses_local_powershell_and_skips_unusable_interfaces(self):
        data = (
            '[{"ip":"192.168.4.9","prefix":24,"gateway":""},'
            '{"ip":"127.0.0.1","prefix":8,"gateway":""},'
            '{"ip":"192.168.9.5","prefix":24,"gateway":"192.168.9.1"}]'
        )
        with patch.object(network.sys, "platform", "win32"), patch.object(
            network, "command", return_value=(data, True)
        ) as command:
            interfaces = network.local_interfaces()
        self.assertEqual([(str(i.address), i.gateway) for i in interfaces],
                         [("192.168.4.9/24", ""), ("192.168.9.5/24", "192.168.9.1")])
        args, timeout = command.call_args.args
        self.assertTrue(args[0].lower().endswith("powershell.exe"))
        self.assertIn("Get-NetIPAddress", args[-1])
        self.assertEqual(timeout, 4)

    def test_windows_gateway_respects_os_route_source(self):
        entries = [
            network.Interface(ipaddress.ip_interface("192.168.3.10/24"), "192.168.3.1"),
            network.Interface(ipaddress.ip_interface("10.5.0.2/24"), "10.5.0.1"),
        ]
        with (
            patch.object(network, "local_interfaces", return_value=entries),
            patch.object(network.socket, "gethostbyname", return_value="192.168.3.25"),
            patch.object(network.socket, "socket") as make,
        ):
            route = make.return_value.__enter__.return_value
            route.getsockname.return_value = ("192.168.3.10", 55432)
            self.assertEqual(network.windows_gateway("wand.local"), "192.168.3.1")
            route.connect.assert_called_once_with(("192.168.3.25", 80))
            route.send.assert_not_called()
            route.getsockname.return_value = ("192.168.5.6", 55432)
            self.assertIsNone(network.windows_gateway("wand.local"))

    def test_mdns_requires_correlated_http_service_and_port_80(self):
        name = "studio-a1b2c3.local"
        instance = "studio." + mdns.SERVICE
        query_name = dnsname(mdns.SERVICE)
        compressed_instance = b"\x06studio\xc0\x0c"
        # First record's PTR RDATA and second record's owner share the service suffix.
        ptr = record(query_name, mdns.PTR, compressed_instance)
        host = record(dnsname(name), mdns.A, b"\xc0\xa8\x03\x13")
        collected = mdns._Answers()
        collected.add(answer(ptr, host))
        self.assertEqual(list(collected.missing()), [(instance, mdns.SRV)])
        collected.add(answer(record(dnsname(instance), mdns.SRV, b"\0\0\0\0\0\x51" + dnsname(name))))
        self.assertFalse(collected.devices(""))
        collected.add(answer(record(dnsname(instance), mdns.SRV, b"\0\0\0\0\0\x50" + dnsname(name))))
        self.assertEqual(collected.devices(""), {("192.168.3.19", name)})

    def test_mdns_cached_a_and_malformed_compression(self):
        name = "studio-c0ffee.local"
        collected = mdns._Answers()
        collected.add(answer(record(b"\xc0\x0c", mdns.A, b"\x7f\0\0\x01")))
        self.assertEqual(collected.addresses, {})
        collected.add(answer(record(dnsname(name), mdns.A, b"\xc0\xa8\x03\x14")))
        self.assertEqual(collected.devices(""), set())
        self.assertEqual(collected.devices(name), {("192.168.3.20", name)})
