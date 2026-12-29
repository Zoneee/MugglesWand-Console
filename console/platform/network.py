"""Read local IPv4 interface and route facts using the host's facilities."""
from dataclasses import dataclass
import ipaddress
import json
import os
import socket
import subprocess
import sys


@dataclass(frozen=True)
class Interface:
    address: ipaddress.IPv4Interface
    gateway: str = ""


def command(args, timeout):
    try:
        proc = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.stdout.decode("utf-8", "replace"), proc.returncode == 0
    except subprocess.TimeoutExpired as exc:
        return (exc.stdout or b"").decode("utf-8", "replace"), False
    except OSError:
        return "", False


_WINDOWS_INTERFACES = """
$ErrorActionPreference = 'Stop'
$routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue)
$interfaces = @(Get-NetIPInterface -AddressFamily IPv4 |
    Where-Object { $_.ConnectionState -eq 'Connected' })
$rows = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.AddressState -in @('Preferred', 'Deprecated') -and $_.InterfaceIndex -in $interfaces.InterfaceIndex
} | ForEach-Object {
    $index = $_.InterfaceIndex
    $gateway = $routes | Where-Object { $_.InterfaceIndex -eq $index -and $_.NextHop -ne '0.0.0.0' } |
        Sort-Object RouteMetric | Select-Object -First 1 -ExpandProperty NextHop
    [pscustomobject]@{ ip = $_.IPAddress; prefix = $_.PrefixLength; gateway = [string]$gateway }
})
ConvertTo-Json -InputObject $rows -Compress
"""


def _interfaces(rows):
    result = []
    for row in rows:
        try:
            addr = ipaddress.IPv4Interface(f"{row['ip']}/{row['prefix']}")
            gateway = str(ipaddress.IPv4Address(row["gateway"])) if row.get("gateway") else ""
        except (KeyError, TypeError, ValueError):
            continue
        if not (addr.ip.is_loopback or addr.ip.is_unspecified or addr.ip.is_multicast
                or addr.network.prefixlen == 0):
            result.append(Interface(addr, gateway))
    return result


def local_interfaces(timeout=4):
    if sys.platform == "win32":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        powershell = os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        output, ok = command([powershell, "-NoLogo", "-NoProfile", "-NonInteractive",
                              "-Command", _WINDOWS_INTERFACES], timeout)
        if not ok:
            return None
        try:
            return _interfaces(json.loads(output))
        except (TypeError, ValueError):
            return None
    if sys.platform.startswith("linux"):
        output, ok = command(["ip", "-j", "-4", "address", "show", "up"], min(timeout, 1))
        if not ok:
            return None
        try:
            return _interfaces(
                {"ip": addr["local"], "prefix": addr["prefixlen"]}
                for dev in json.loads(output) if "LOOPBACK" not in dev["flags"]
                for addr in dev.get("addr_info", []) if addr.get("family") == "inet"
            )
        except (KeyError, TypeError, ValueError):
            return None
    return None


def windows_gateway(hostname):
    """Ask Windows which source interface routes to the target, without sending data."""
    try:
        target = socket.gethostbyname(hostname)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((target, 80))
            source = ipaddress.IPv4Address(route.getsockname()[0])
    except (OSError, ValueError):
        return None
    gateways = {row.gateway for row in local_interfaces(timeout=2) or ()
                if row.address.ip == source and row.gateway}
    return gateways.pop() if len(gateways) == 1 else None


def windows_ping(hostname, timeout=1000):
    """Return (milliseconds or outcome, method) using the language-neutral IP Helper API."""
    import ctypes
    from ctypes import wintypes

    try:
        target = ipaddress.IPv4Address(socket.gethostbyname(hostname))
        api = ctypes.WinDLL("iphlpapi.dll", use_last_error=True)
    except (AttributeError, OSError, ValueError):
        return "unavailable", "icmp"
    create = api.IcmpCreateFile
    create.argtypes = []
    create.restype = wintypes.HANDLE
    echo = api.IcmpSendEcho
    echo.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.WORD,
                     ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    echo.restype = wintypes.DWORD
    close = api.IcmpCloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = create()
    if handle in (None, ctypes.c_void_p(-1).value):
        return "unavailable", "icmp"
    try:
        payload = ctypes.create_string_buffer(b"MugglesWand")
        reply = ctypes.create_string_buffer(256)
        ipaddr = int.from_bytes(target.packed, sys.byteorder)
        count = echo(handle, ipaddr, payload, len(payload), None, reply, len(reply), timeout)
        if count:
            # Address, status and round-trip time are the first 3 DWORDs
            # in both ICMP_ECHO_REPLY and ICMP_ECHO_REPLY32.
            responded = int.from_bytes(reply.raw[:4], sys.byteorder)
            status = int.from_bytes(reply.raw[4:8], sys.byteorder)
            elapsed = int.from_bytes(reply.raw[8:12], sys.byteorder)
            if status == 0 and responded == ipaddr:
                return elapsed, "icmp"
        else:
            status = ctypes.get_last_error()
        if status == 11010:  # IP_REQ_TIMED_OUT
            return "timeout", "icmp"
        if status in (11002, 11003, 11004, 11005):  # IP_DEST_*_UNREACHABLE
            return "unreachable", "icmp"
        return "unavailable", "icmp"
    finally:
        close(handle)
