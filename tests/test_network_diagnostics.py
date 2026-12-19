import asyncio
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import network_diagnostics as diag
from device_client import DeviceError


def network(mode="sta"):
    return dict(mode=mode,device_id="012345abcdef",boot_id=42,uptime_ms=267109,
                network_version=1,latest_seq=4,queue_overflow=0,configured=True,
                connected=mode=="sta",ap_started=mode=="ap",auto_retry=mode=="sta",
                source="button",phase="online",clients=1,channel=1 if mode=="ap" else 10,
                ip="192.168.4.1" if mode=="ap" else "192.0.2.8",last_rssi=-79,
                retry_ms=0,losses=1,retries=2,last_loss="sta_disconnected",
                reason_code=200,reason_name="BEACON_TIMEOUT",recovery_ms=7210,reset_reason=1)


def history():
    return [dict(seq=i,at_ms=at,mode="sta",kind=kind,reason_code=code,
                 last_rssi=-79,retry_ms=wait,duration_ms=duration,free_heap=45000,largest_block=23000)
            for i,(at,kind,code,wait,duration) in enumerate([
              (58612,"sta_disconnected",200,1000,0),(59612,"sta_scan",0,0,0),
              (63822,"sta_scan",0,0,0),(65822,"recovered",0,0,7210)],1)]


class DiagnosticTests(unittest.TestCase):
    def test_ap_never_probes_home_gateway_and_cancel_quits(self):
        for mode in ("ap","sta"):
            status=network(mode)
            cancel=threading.Event()
            samples=[]
            def receive(row):
                samples.append(row)
                cancel.set()
            with patch.object(diag,"gateway_for",return_value="192.0.2.1") as gateway, \
                 patch.object(diag,"ping",return_value=(50,"icmp")) as probe, \
                 patch.object(diag.DeviceClient,"network_status",return_value=status), \
                 patch.object(diag.ConsoleHeartbeat,"probe",return_value=50):
                asyncio.run(diag.stability("127.0.0.1",status,cancel,receive))
                self.assertEqual(len(samples),1)
                self.assertEqual(gateway.call_count,int(mode=="sta"))
                self.assertEqual(probe.call_count,1+int(mode=="sta"))
                self.assertEqual("gateway_ms" in samples[0],mode=="sta")

    def test_mode_change_interrupts_measurement(self):
        with patch.object(diag,"ping",return_value=(2,"icmp")), \
             patch.object(diag.DeviceClient,"network_status",return_value=network("sta")), \
             patch.object(diag.ConsoleHeartbeat,"probe",return_value=22), \
             self.assertRaisesRegex(DeviceError,"改变"):
            asyncio.run(diag.stability("127.0.0.1",network("ap"),threading.Event(),self.fail))

    def test_icmp_permission_and_timeouts_are_distinct(self):
        with patch.object(diag.subprocess,"run") as ping, patch.object(diag.socket,"create_connection") as conn:
            ping.return_value.stdout=""
            ping.return_value.returncode=1
            self.assertEqual(diag.ping("127.0.0.1"), ("timeout","icmp"))
            conn.assert_not_called()
            ping.return_value.returncode=2
            conn.side_effect=ConnectionRefusedError()
            _, method=diag.ping("127.0.0.1")
            self.assertEqual(method,"tcp_refused")
            self.assertIn("TCP",diag.summary([dict(wand_ms=1,wand_method=method)]))

    def test_console_heartbeat_echo_only_without_configuration_commands(self):
        async def local():
            import websockets
            messages=[]
            async def reply(ws):
                msg=await ws.recv()
                messages.append(msg)
                await ws.send("ignored configuration log")
                await ws.send(msg.replace("PING","PONG")+":0:0:50:3800:0:0:2")
            async with websockets.serve(reply,"127.0.0.1",0) as server:
                probe=diag.ConsoleHeartbeat("127.0.0.1",server.sockets[0].getsockname()[1])
                self.assertIsInstance(await asyncio.wait_for(probe.probe(1),2),float)
                await probe.close()
                self.assertEqual(len(messages),1)
                self.assertRegex(messages[0],r"^\x01PING:1:\d+$")
        asyncio.run(local())
