"""Bounded DNS-SD discovery for the wand's existing _http._tcp.local service."""

from contextlib import ExitStack
from dataclasses import dataclass, field
import ipaddress
import re
import secrets
import select
import socket
import struct
import time

SERVICE = "_http._tcp.local"
GROUP = ("224.0.0.251", 5353)
WAND_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,22}-[0-9a-f]{6}\.local")
MAX_RECORDS = 128
MAX_PACKETS = 96
MAX_INTERFACES = 16
DEFAULT_INTERFACE = "0.0.0.0"
A, PTR, SRV = 1, 12, 33


def _name(packet, offset):
    labels = []
    end = None
    visited = set()
    while offset < len(packet) and offset not in visited:
        visited.add(offset)
        size = packet[offset]
        if size == 0:
            return ".".join(labels).lower(), end if end is not None else offset + 1
        if size & 0xC0 == 0xC0:
            if offset + 1 >= len(packet):
                break
            if end is None:
                end = offset + 2
            offset = ((size & 0x3F) << 8) | packet[offset + 1]
            continue
        if size > 63 or offset + 1 + size > len(packet) or len(labels) >= 127:
            break
        labels.append(packet[offset + 1:offset + 1 + size].decode("ascii", "replace"))
        offset += size + 1
    raise ValueError("invalid DNS name")


def _query(name, kind, transaction=0):
    encoded = b"".join(bytes((len(label),)) + label.encode("ascii") for label in name.split("."))
    # A query from an ephemeral port is answered by unicast (legacy mDNS).
    return struct.pack("!6H", transaction, 0, 1, 0, 0, 0) + encoded + b"\0" + struct.pack("!2H", kind, 1)


def _records(packet):
    _, flags, questions, answers, authorities, extra = struct.unpack_from("!6H", packet)
    total = answers + authorities + extra
    if flags & 0xF80F != 0x8000 or questions > 8 or total > MAX_RECORDS:
        return
    offset = 12
    for _ in range(questions):
        _, offset = _name(packet, offset)
        offset += 4
    for _ in range(total):
        owner, offset = _name(packet, offset)
        kind, cls, ttl, size = struct.unpack_from("!HHIH", packet, offset)
        offset += 10
        end = offset + size
        if end > len(packet):
            raise ValueError("truncated DNS record")
        if cls & 0x7FFF == 1 and ttl:
            if kind == PTR and owner == SERVICE:
                target, consumed = _name(packet, offset)
                if consumed == end and target.endswith("." + SERVICE):
                    yield kind, owner, target
            elif kind == SRV and owner.endswith("." + SERVICE) and size >= 7:
                port = struct.unpack_from("!H", packet, offset + 4)[0]
                host, consumed = _name(packet, offset + 6)
                if port == 80 and consumed == end and WAND_NAME.fullmatch(host):
                    yield kind, owner, host
            elif kind == A and size == 4 and WAND_NAME.fullmatch(owner):
                yield kind, owner, str(ipaddress.IPv4Address(packet[offset:end]))
        offset = end


@dataclass
class _Answers:
    instances: set = field(default_factory=set)
    targets: dict = field(default_factory=dict)
    addresses: dict = field(default_factory=dict)

    def add(self, packet):
        try:
            records = tuple(_records(packet))
        except (ValueError, struct.error):
            return
        for kind, owner, value in records:
            if kind == PTR:
                self.instances.add(value)
            elif kind == SRV:
                self.targets.setdefault(owner, set()).add(value)
            else:
                self.addresses.setdefault(owner, set()).add(value)

    def devices(self, cached_name):
        names = {host for instance in self.instances for host in self.targets.get(instance, ())}
        if cached_name:
            names.add(cached_name)
        return {(ip, name) for name in names for ip in self.addresses.get(name, ())}

    def missing(self):
        for instance in sorted(self.instances):
            if instance not in self.targets:
                # A service-instance label may include dots or non-ASCII. Use only
                # names the simple DNS encoder can represent without ambiguity.
                label = instance.removesuffix("." + SERVICE)
                if re.fullmatch(r"[a-z0-9][a-z0-9 -]{0,62}", label):
                    yield instance, SRV
            for target in sorted(self.targets.get(instance, ())):
                if target not in self.addresses:
                    yield target, A


def _send(stream, name, kind, transaction):
    try:
        stream.sendto(_query(name, kind, transaction), GROUP)
    except OSError:
        pass


def browse(addresses, cached_name, cancel, *, timeout=2):
    """Query only the HTTP service and bounded follow-up records, never an IP range."""
    started = time.monotonic()
    deadline = started + timeout
    answers = _Answers()
    transaction = secrets.randbelow(65535) + 1
    with ExitStack() as stack:
        streams = {}
        for ip in sorted(set(addresses))[:MAX_INTERFACES]:
            if cancel.is_set():
                return ()
            try:
                stream = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                stream.bind((ip, 0))
                if ip != DEFAULT_INTERFACE:
                    stream.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                stream.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
                stream.setblocking(False)
            except OSError:
                continue
            streams[stream] = ip
            _send(stream, SERVICE, PTR, transaction)
            if cached_name:
                _send(stream, cached_name, A, transaction)
        asked = set()
        for _ in range(MAX_PACKETS):
            remaining = deadline - time.monotonic()
            if cancel.is_set() or not streams or remaining <= 0:
                break
            ready, _, _ = select.select(list(streams), [], [], min(0.1, remaining))
            for stream in ready:
                try:
                    packet, peer = stream.recvfrom(4096)
                except OSError:
                    continue
                if peer[1] == GROUP[1] and int.from_bytes(packet[:2], "big") == transaction:
                    answers.add(packet)
            for query in answers.missing():
                if query not in asked and len(asked) < 24:
                    asked.add(query)
                    for stream in streams:
                        _send(stream, *query, transaction)
    return () if cancel.is_set() else sorted(answers.devices(cached_name))
