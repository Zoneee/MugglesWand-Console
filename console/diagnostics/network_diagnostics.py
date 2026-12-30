"""Read-only, bounded network probes. Never send console commands or IMU start."""
import asyncio
from collections import deque
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time

from console.build_info import get_build_info
from console.device.device_client import DeviceClient, DeviceError, UnsupportedDevice, address
from console.platform.network import windows_gateway, windows_ping

STATUS_FIELDS = ("device_id boot_id uptime_ms latest_seq network_version queue_overflow mode source "
                 "phase configured auto_retry connected ap_started clients channel ip last_rssi "
                 "retry_ms retries losses last_loss reason_code reason_name recovery_ms outage_ms reset_reason").split()
EVENT_FIELDS = ("seq at_ms kind mode channel clients last_rssi retry_ms duration_ms result free_heap "
                "largest_block reason_code reason_name").split()
CAP_FIELDS = ("capture_protocol capture_port device_control_version sample_hz network_version "
              "capture_max_motion_ms capture_preprocess model_kind model_preprocess device_id "
              "model_bundle_sha256 pov_library_sha256").split()
KINDS = dict(boot="开机", button="双击切换模式", console="控制台切换模式",
             ap_start="启动热点", ap_ready="热点已开启", ap_start_failed="热点启动失败",
             ap_heap_recovery="热点内存恢复", ap_lost="热点异常停止",
             client_join="客户端加入热点", client_leave="客户端离开热点",
             sta_scan="扫描家庭网络", sta_cached="尝试上次信道", connect_requested="已发起连接",
             sta_mode_failed="无线接口启动失败", config_failed="无线配置失败",
             got_ip="获得家庭网络 IP", recovered="家庭网络恢复", driver_recovered="驱动已恢复连接",
             sta_disconnected="家庭 Wi-Fi 断开", link_lost="检测到链路中断", lost_ip="失去 IP",
             previous_attempt="旧连接事件", missing_config="未配置家庭 Wi-Fi",
             connect_failed="连接请求失败", connect_timeout="连接超时", ota="进入 OTA",
             sleep="休眠", shutdown="关机", reboot="重启", stale_retry_cancelled="取消旧重试")
REASONS = {2:"认证过期", 8:"离开关联", 15:"四次握手超时", 200:"信标超时", 201:"未找到网络",
           202:"认证失败", 203:"关联失败", 204:"握手超时", 205:"连接失败"}


def stamp():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def select_fields(data, keys):
    return {k: data[k] for k in keys if k in data and type(data[k]) in (str, int, bool, type(None))}


def reason(data):
    code = data.get("reason_code")
    if code:
        return f"{code} · {REASONS.get(code) or data.get('reason_name') or '驱动报告'}"
    loss = data.get("last_loss")
    return KINDS.get(loss,"未报告原因" if data.get("losses") else "无")


def clock_ms(ms):
    seconds = max(0, int(ms)//1000)
    return f"{seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}"


def read_snapshot(client, cursors, *, events=False):
    status = client.network_status()
    boot = (status["device_id"], status["boot_id"])
    after = cursors.get(boot, 0)
    rows = client.network_events(status, after) if events else []
    return dict(time=stamp(), status=select_fields(status, STATUS_FIELDS),
                events=[select_fields(row, EVENT_FIELDS) for row in rows])


HISTORY_LIMIT = 2000


class NetworkHistory:
    """In-memory report for the current device, bounded across all record kinds."""

    def __init__(self):
        self.rows = deque(maxlen=HISTORY_LIMIT)
        self.device_id = ""
        self.capabilities = {}
        self.dropped = 0

    def select(self, identity, capabilities):
        if self.device_id != identity:
            self.rows.clear()
            self.device_id = identity
            self.capabilities = {}
            self.dropped = 0
        if capabilities and capabilities.get("device_id") == identity:
            self.capabilities = select_fields(capabilities, CAP_FIELDS)

    def append(self, kind, row):
        if len(self.rows) == HISTORY_LIMIT:
            self.dropped += 1
        self.rows.append((kind, row))

    def cursor(self):
        return {(self.device_id, row["boot_id"]): row["seq"]
                for kind, row in self.rows if kind == "event"}

    def start_measurement(self, snapshot):
        status = snapshot["status"]
        run = dict(started=snapshot["time"], boot_id=status["boot_id"], mode=status["mode"])
        self.append("measurement", run)
        return run

    def append_sample(self, run, sample):
        self.append("sample", (run, sample))

    def samples(self, run):
        return [row[1] for kind, row in self.rows if kind == "sample" and row[0] is run]

    def report(self):
        runs = {}
        for kind, row in self.rows:
            if kind == "measurement":
                runs.setdefault(id(row), dict(row, samples=[]))
            elif kind == "sample":
                run, sample = row
                runs.setdefault(id(run), dict(run, samples=[]))["samples"].append(sample)
        return dict(
            device_id=self.device_id, capabilities=self.capabilities,
            snapshots=[row for kind, row in self.rows if kind == "snapshot"],
            events=[row for kind, row in self.rows if kind == "event"],
            measurements=list(runs.values()),
        )


def export_report(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".network-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            build = get_build_info()
            json.dump(dict(data, tool=build.version, exported_at=stamp(), console_build=build.as_dict()),
                      output, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def gateway_for(hostname):
    """Choose the gateway on the wand's interface instead of an unrelated VPN."""
    if sys.platform == "win32":
        return windows_gateway(hostname)
    if not sys.platform.startswith("linux"):
        return None
    try:
        def routes(*args):
            return json.loads(subprocess.check_output(["ip","-j","-4","route",*args],
                              timeout=2,stderr=subprocess.DEVNULL))
        target = socket.gethostbyname(hostname)
        route = routes("get",target)[0]
        ip = route.get("gateway") or routes("show","default","dev",route["dev"])[0]["gateway"]
        return str(ipaddress.IPv4Address(ip))
    except (OSError, subprocess.SubprocessError, IndexError, ValueError, KeyError):
        return None


def ping(hostname, port=80):
    if sys.platform == "win32":
        result = windows_ping(hostname)
        if result[0] != "unavailable":
            return result
    elif sys.platform.startswith("linux"):
        try:
            p = subprocess.run(["ping", "-n", "-c", "1", "-W", "1", "--", hostname],
                               env=dict(os.environ, LC_ALL="C"), capture_output=True, text=True, timeout=1.6)
            match = re.search(r"time[=<]([0-9.]+)", p.stdout)
            if p.returncode == 0 and match:
                return round(float(match[1]), 2), "icmp"
            if p.returncode == 1:
                return "timeout", "icmp"
        except subprocess.TimeoutExpired:
            return "timeout", "icmp"
        except (OSError, ValueError):
            pass
    if port is None:
        return "unavailable", "icmp"
    # TCP is a separate reachability measurement when ICMP cannot be run.
    start = time.monotonic()
    try:
        with socket.create_connection((hostname, port), timeout=1.0):
            pass
    except ConnectionRefusedError:
        return round((time.monotonic() - start) * 1000, 2), "tcp_refused"
    except TimeoutError:
        return "timeout", "tcp"
    except OSError:
        return "unavailable", "tcp"
    return round((time.monotonic() - start) * 1000, 2), "tcp"


class ConsoleHeartbeat:
    def __init__(self, host, port):
        self.uri = f"ws://[{host}]:{port}/ws" if ":" in host else f"ws://{host}:{port}/ws"
        self.socket = None
        self.next_try = 0.
        self.delay = 1

    async def close(self):
        if self.socket:
            try:
                await self.socket.close()
            except Exception:
                pass
            self.socket = None

    async def probe(self, seq):
        try:
            import websockets
        except ImportError:
            return "unavailable"
        if time.monotonic() < self.next_try:
            return "backoff"
        start = time.monotonic()
        try:
            if self.socket is None:
                self.socket = await websockets.connect(self.uri,open_timeout=1.5,close_timeout=.25,
                                                       ping_interval=None, compression=None, max_queue=16)
            token = f"{seq}:{int(time.time()*1000)}"
            await self.socket.send("\x01PING:"+token)
            while True:
                message = await self.socket.recv()
                if isinstance(message,str) and message.startswith("\x01PONG:"+token+":"):
                    self.delay = 1
                    return round((time.monotonic()-start)*1000,2)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.close()
            self.next_try = time.monotonic()+self.delay
            self.delay = min(8,self.delay*2)
            return "disconnected"


async def stability(host, initial, cancel, publish, *, duration=60, interval=2):
    hostname,port = address(host)
    sta = initial["mode"] == "sta"
    gateway = await asyncio.to_thread(gateway_for,hostname) if sta else None
    client = DeviceClient(host,timeout=1.5,retry_reads=False)
    console = ConsoleHeartbeat(hostname,port)
    started = time.monotonic()
    deadline = started + duration
    seq = 0

    def light_read():
        t = time.monotonic()
        try:
            status = client.network_status()
        except UnsupportedDevice:
            return "unavailable", None
        except DeviceError as exc:
            return ("timeout" if isinstance(exc.__cause__, TimeoutError) else "error"), None
        return round((time.monotonic()-t)*1000,2), status

    try:
        while not cancel.is_set() and time.monotonic() < deadline:
            seq += 1
            t = time.monotonic()
            row = dict(time=stamp(), elapsed_s=round(t-started,2))
            probes = [asyncio.to_thread(ping,hostname,port), asyncio.to_thread(light_read),
                      asyncio.wait_for(console.probe(seq),timeout=1.7)]
            if gateway:
                probes.append(asyncio.to_thread(ping, gateway, None))
            values = await asyncio.gather(*probes,return_exceptions=True)
            row["wand_ms"],row["wand_method"] = values[0] if not isinstance(values[0],Exception) else ("unavailable","unknown")
            api, status = values[1] if not isinstance(values[1],Exception) else ("unavailable",None)
            row["api_ms"] = api
            row["console_ms"] = values[2] if not isinstance(values[2],Exception) else "timeout"
            if sta:
                row["gateway_ms"],row["gateway_method"] = values[3] if gateway and not isinstance(values[3],Exception) else ("unavailable","unknown")
            if status:
                if any(status[k]!=initial[k] for k in ("device_id","mode","boot_id")):
                    raise DeviceError("设备、启动周期或模式已改变，已结束本次检测。")
                row["last_rssi"] = status.get("last_rssi")
                row["losses"] = status["losses"]
            if cancel.is_set():
                break
            publish(row)
            until = min(deadline,t+interval)
            while not cancel.is_set() and time.monotonic()<until:
                await asyncio.sleep(min(.1,until-time.monotonic()))
    finally:
        await console.close()


def summary(rows):
    parts=[]
    for field,label in (("gateway_ms","网关"),("wand_ms","魔杖"),("api_ms","状态接口"),("console_ms","控制台")):
        values=[row[field] for row in rows if field in row]
        if not values:
            continue
        if field in ("gateway_ms","wand_ms"):
            methods={row.get(field[:-3]+"_method","").split("_")[0] for row in rows}
            label+=" "+"/".join(sorted(m.upper() for m in methods if m in ("icmp","tcp")))
        ok = [v for v in values if isinstance(v,(int,float))]
        measured = [v for v in values if v not in ("unavailable","backoff")]
        parts.append(f"{label} {len(ok)}/{len(measured)}" if measured else f"{label} 不可测")
    return "  ·  ".join(parts)
