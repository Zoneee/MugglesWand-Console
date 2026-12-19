"""Click-only Linux discovery. No subnet walks and no device writes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass, replace
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from deployment import _get, check_wand, parse_capabilities, DeploymentError
from device_client import DeviceClient, DeviceError

AP_IP = "192.168.4.1"
SEARCH_SECONDS = 12
# AP.cpp builds a sanitized, configurable BLE name plus the last 3 MAC bytes.
WAND_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,22}-[0-9a-f]{6}\.local")
DEVICE_ID = re.compile(r"[0-9a-f]{12}")
READ_ERRORS = (OSError, http.client.HTTPException, ValueError, DeviceError, DeploymentError)


class DiscoveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class Wand:
    ip: str
    hostname: str = ""
    device_id: str = ""
    mode: str = "unknown"
    model: str = ""
    rssi: int | None = None
    protocol: int | None = None
    seconds: float | None = None
    control: int | None = None
    require_choice: bool = False

    @property
    def title(self):
        return self.hostname.removesuffix(".local") or "Muggles' Wand"

    @property
    def mode_label(self):
        return {"sta": "家庭 Wi-Fi", "ap": "魔杖热点", "ota": "OTA 升级模式"}.get(self.mode, "模式待确认")

    @property
    def model_label(self):
        return {"builtin": "内置模型", "personal": "个人模型"}.get(self.model, "模型未知")


@dataclass(frozen=True)
class SearchResult:
    devices: tuple[Wand, ...]
    note: str = ""


def cache_path():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config"
    return Path(base)/"MugglesWand"/"last-wand.json"


def _ipv4(value):
    try:
        ip = ipaddress.IPv4Address(value)
    except (ValueError, TypeError):
        return None
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return None
    return ip


def load_last(path=None):
    try:
        path = path or cache_path()
        if path.stat().st_size > 1024:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(isinstance(data.get(k),str) for k in ("ip","device_id","hostname")):
            return None
        if not _ipv4(data["ip"]) or not DEVICE_ID.fullmatch(data["device_id"]):
            return None
        if data["hostname"] and not WAND_NAME.fullmatch(data["hostname"]):
            return None
        return Wand(data["ip"],data["hostname"],data["device_id"])
    except (OSError, ValueError):
        return None


def remember(wand, path=None):
    """Store only verified identity and addresses, independent of training rounds."""
    if not DEVICE_ID.fullmatch(wand.device_id) or not _ipv4(wand.ip) or wand.mode == "ota":
        return
    path = path or cache_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    hostname = wand.hostname if WAND_NAME.fullmatch(wand.hostname) else ""
    if not hostname:
        old = load_last(path)
        if old and old.device_id == wand.device_id:
            hostname = old.hostname
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".last-wand-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(dict(ip=wand.ip,hostname=hostname,device_id=wand.device_id),out)
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _command(args, timeout):
    try:
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        return proc.stdout.decode("utf-8","replace"), proc.returncode == 0
    except subprocess.TimeoutExpired as exc:
        return (exc.stdout or b"").decode("utf-8","replace"), False
    except OSError:
        return "", False


def local_networks():
    text, ok = _command(["ip","-j","-4","address","show","up"], 1)
    if not ok:
        return None
    try:
        return {ipaddress.ip_network((addr["local"],addr["prefixlen"]),strict=False)
                for dev in json.loads(text) if "LOOPBACK" not in dev["flags"]
                for addr in dev.get("addr_info",[]) if addr.get("family") == "inet"}
    except (KeyError, TypeError, ValueError):
        return None


def _on_link(ip, networks):
    addr = _ipv4(ip)
    if addr is None:
        return False
    if networks is None:  # iproute2 unavailable: still allow private advertised addresses
        return addr.is_private
    return any(addr in net and addr not in (net.network_address, net.broadcast_address)
               for net in networks)


def avahi_records(text):
    for line in text.splitlines():
        fields = line.split(";",9)
        if (len(fields)<9 or fields[0]!="=" or fields[2]!="IPv4" or
                fields[4:6]!=["_http._tcp","local"] or fields[8]!="80"):
            continue
        name, ip = fields[6].lower().rstrip("."), fields[7]
        if WAND_NAME.fullmatch(name) and _ipv4(ip):
            yield ip, name


def _sources(last, cancel):
    networks = local_networks()
    if cancel.is_set():
        return {}, ""
    candidates = {}
    if networks is not None and _on_link(AP_IP,networks):
        candidates[AP_IP] = ""
    if last and _on_link(last.ip,networks):
        candidates.setdefault(last.ip,"")
    with ThreadPoolExecutor(max_workers=2) as pool:
        browse = pool.submit(_command, ["avahi-browse","-rtpk","_http._tcp"], 3.0)
        if last and last.hostname:
            text, _ = _command(["getent","ahostsv4",last.hostname], 2.5)
            for line in text.splitlines():
                ip = line.split()[0] if line.strip() else ""
                if _on_link(ip,networks):
                    candidates[ip] = last.hostname
        text, ok = browse.result()
    for ip, name in avahi_records(text):
        if _on_link(ip,networks):
            candidates[ip] = name
    note = "" if ok else "Avahi 服务发现暂不可用或超时，已尝试已知地址、主机名和热点。"
    return candidates, note


def _inspect(ip, hostname, timeout):
    status, body = _get(ip,"/api/capabilities",timeout=timeout)
    if status in (404,405):
        code, html = _get(ip,"/",timeout=timeout)
        if code != 200:
            return None
        if "ESP32 OTA Ready" in html and "/update" in html:
            code, raw = _get(ip,"/api/ota/identity",timeout=timeout)
            if code in (404,405):
                return Wand(ip,hostname,mode="ota",require_choice=True)
            info = json.loads(raw)
            if (code!=200 or not isinstance(info,dict) or info.get("type")!="ota_identity"
                    or info.get("api_version")!=4 or not isinstance(info.get("device_id"),str)
                    or not DEVICE_ID.fullmatch(info["device_id"])):
                return None
            return Wand(ip,hostname,info["device_id"],mode="ota",control=4)
        if "Muggles" in html and ("/ws" in html or "IMU" in html):
            return Wand(ip,hostname,require_choice=True)
        return None
    caps = parse_capabilities(status,body)
    ident = caps.get("device_id","")
    if (caps.get("type","capabilities")!="capabilities" or caps["capture_port"] != 8081
            or not isinstance(caps.get("model_kind",""),str)
            or not isinstance(ident,str) or (ident and not DEVICE_ID.fullmatch(ident))):
        return None
    mode, rssi = "unknown", None
    if caps.get("network_version")==1:
        try:
            state = DeviceClient(ip,timeout=timeout,retry_reads=False).network_status()
        except READ_ERRORS:
            pass  # optional telemetry must not hide a verified identity
        else:
            if state["device_id"] != ident:
                return None
            mode = state["mode"]
            if mode=="sta" and type(state.get("last_rssi")) is int:
                rssi = state["last_rssi"]
    ms = caps.get("inference_max_motion_ms",caps.get("max_motion_ms"))
    return Wand(ip,hostname,ident,mode,caps.get("model_kind",""),rssi,caps["capture_protocol"],
                ms/1000 if type(ms) is int else None,caps.get("device_control_version"),not ident)


def probe(ip, hostname, cancel, deadline):
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if cancel.is_set() or remaining <= 0:
            break
        try:
            return _inspect(ip,hostname,min(1.8,remaining))
        except READ_ERRORS:
            if attempt or cancel.wait(.3):
                break
    return None


def discover(cancel, progress, *, path=None, timeout=SEARCH_SECONDS):
    """Enumerate advertised or previously verified endpoints, never an IP range."""
    deadline = time.monotonic()+min(timeout,SEARCH_SECONDS)
    last = load_last(path)
    progress("正在查询当前网络的魔杖服务…")
    candidates, note = _sources(last,cancel)
    if cancel.is_set() or not candidates:
        return SearchResult((),note)
    progress("正在核对设备身份…")
    found = {}
    pool = ThreadPoolExecutor(max_workers=4,thread_name_prefix="wand-probe")
    try:
        pending = {pool.submit(probe,ip,name,cancel,deadline) for ip,name in candidates.items()}
        while pending and not cancel.is_set():
            remaining = deadline-time.monotonic()
            if remaining<=0:
                note += " 已到搜索时限，仅列出已响应的设备。"
                break
            done,pending = wait(pending,timeout=min(remaining,.1),return_when=FIRST_COMPLETED)
            for future in done:
                wand = future.result()
                if not wand:
                    continue
                if last and (wand.ip==last.ip or (wand.hostname and wand.hostname==last.hostname)):
                    if wand.device_id!=last.device_id:
                        # DHCP reused the old address. Only offer a newly advertised
                        # wand (or a directly joined hotspot), never auto-select it.
                        if not wand.hostname and wand.ip!=AP_IP:
                            continue
                        wand = replace(wand,require_choice=True)
                        note += " 上次的地址或主机名对应另一台设备，请确认编号。"
                    elif not wand.hostname:
                        wand = replace(wand,hostname=last.hostname)
                key = wand.device_id or wand.ip
                if key not in found or (wand.hostname and not found[key].hostname):
                    found[key] = wand
                progress(f"已发现 {len(found)} 支，正在完成身份核对…")
    finally:
        pool.shutdown(wait=False,cancel_futures=True)
    return SearchResult(tuple(sorted(found.values(),key=lambda w:(w.title,w.ip))),note.strip())


@dataclass(frozen=True)
class Checked:
    wand: Wand
    report: dict
    state: dict | None = None
    revision: int | None = None


def verify(wand, cancel, progress, *, check_revision=False):
    """Recheck before adoption. Never mutate the GUI's address on a failed check."""
    progress("正在复核所选魔杖的身份…")
    current = probe(wand.ip,wand.hostname,cancel,time.monotonic()+6)
    if (not current or current.device_id!=wand.device_id or
            (current.mode=="ota")!=(wand.mode=="ota") or current.protocol!=wand.protocol):
        raise DiscoveryError("所选地址已失效或设备身份发生变化，请重新搜索。")
    if current.mode=="ota":
        return Checked(current,dict(web=False,tcp=False,capture=False,mode="ota",
            capability_status="unknown",capabilities=None,network=None,
            details="已找到魔杖，当前处于 OTA 模式。升级期间请等待重启，未在升级时可重启回到正常控制台。"))
    if cancel.is_set():
        raise DiscoveryError("已取消")
    progress("正在检查网页、控制通道和采集握手…")
    report = check_wand(current.ip,cancel=cancel,expected_id=current.device_id)
    caps = report.get("capabilities") or {}
    if (report["mode"]!="normal" or caps.get("device_id","")!=current.device_id
            or caps.get("capture_protocol")!=current.protocol):
        raise DiscoveryError("复核没有通过，已保留原地址。请重新搜索。")
    network = report.get("network")
    if network:
        current = replace(current,mode=network["mode"],
                          rssi=network.get("last_rssi") if network["mode"]=="sta" else None)
    state = revision = None
    if current.control == 4 and not cancel.is_set():
        progress("正在读取设备状态和设置…")
        client = DeviceClient(current.ip,timeout=3)
        try:
            state = dict(settings=client.settings(),state=client.state())
        except READ_ERRORS:
            report["details"] += "\n设备设置暂未读到，可点击「读取设备状态」。"
        if check_revision and not cancel.is_set():
            try:
                doc = client.bindings()
                if not doc.get("config_error") and type(doc.get("revision")) is int:
                    revision = doc["revision"]
            except READ_ERRORS:
                pass
    return Checked(current,report,state,revision)
