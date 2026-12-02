"""Kernel event sources: /dev/kmsg (log lines) and netlink uevents (device
add/remove/change). Both are immediate, so even a 5 ms disconnect is seen."""
from __future__ import annotations

import errno
import os
import re
import socket
import time
from dataclasses import dataclass

from .sysfs import Sys

NETLINK_KOBJECT_UEVENT = 15

# Kernel log lines that mean something went wrong on a link. Grouped by what
# part of the cable they implicate.
KMSG_PATTERNS = [
    ("usb", re.compile(
        r"usb \S+: (USB disconnect|reset \S+ USB device|device descriptor read.*error|"
        r"device not accepting address|unable to enumerate|Cannot enable|cannot reset|"
        r"hub_port_status failed|.*error -(71|110|62|32|84))|"
        r"xhci_hcd.*(ERROR|Transfer error|HC died|Timeout|not responding)|"
        r"over-current|usb_reset_and_verify|config index \d+ descriptor too short", re.I)),
    ("display", re.compile(
        r"\b(i915|xe|amdgpu|nouveau)\b.*(link train|retrain|Link Training|AUX.*(time|fail|error)|"
        r"DP.*fail|FIFO underrun|\*ERROR\*|failed to (enable|train)|channel EQ|clock recovery)", re.I)),
    ("link", re.compile(
        r"thunderbolt.*(error|timeout|fail|unplugged|lane|link down|hotplug|disconnect)", re.I)),
    ("power", re.compile(r"(ucsi|typec|tcpm).*(error|fail|timeout|hard reset|reset)", re.I)),
    ("net", re.compile(r"(thunderbolt-net|thunderbolt\d|r8152|cdc_ether).*(error|timeout|reset|down)", re.I)),
]


@dataclass
class KmsgLine:
    ts: float      # seconds since boot
    prio: int
    text: str
    kind: str      # usb/display/link/power/net, or "" if not an error pattern


def classify_kmsg(text: str) -> str:
    for kind, pat in KMSG_PATTERNS:
        if pat.search(text):
            return kind
    return ""


class Kmsg:
    """Non-blocking reader of new kernel log records."""

    def __init__(self, sysfs: Sys, from_start: bool = False):
        self.fd = -1
        try:
            self.fd = os.open(sysfs.p("/dev/kmsg"), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            if not from_start:
                os.lseek(self.fd, 0, os.SEEK_END)
        except OSError:
            self.fd = -1
        self.partial = b""
        self.history: list[KmsgLine] = []

    def fileno(self) -> int:
        return self.fd

    def read(self) -> list[KmsgLine]:
        out: list[KmsgLine] = []
        if self.fd < 0:
            return out
        while True:
            try:
                chunk = os.read(self.fd, 8192)
            except BlockingIOError:
                break
            except OSError as e:
                if e.errno == errno.EPIPE:      # records overwritten; keep going
                    continue
                if e.errno == errno.EINVAL:
                    break
                break
            if not chunk:
                break
            data = self.partial + chunk
            lines = data.split(b"\n")
            self.partial = lines.pop()
            for raw in lines:
                rec = parse_kmsg(raw.decode("utf-8", "replace"))
                if rec:
                    out.append(rec)
        self.history.extend(out)
        del self.history[:-3000]
        return out

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def parse_kmsg(line: str) -> KmsgLine | None:
    if not line or line.startswith(" "):
        return None
    head, sep, text = line.partition(";")
    if not sep:
        return None
    parts = head.split(",")
    try:
        prio = int(parts[0]) & 7
        ts = int(parts[2]) / 1e6
    except (ValueError, IndexError):
        return None
    return KmsgLine(ts=ts, prio=prio, text=text, kind=classify_kmsg(text))


@dataclass
class Uevent:
    action: str
    devpath: str
    subsystem: str
    env: dict
    t: float


INTERESTING = {"usb", "typec", "drm", "thunderbolt", "power_supply", "net", "drm_dp_aux_dev"}


def parse_uevent(data: bytes) -> Uevent | None:
    parts = data.split(b"\0")
    if not parts or b"@" not in parts[0]:
        return None
    env = {}
    for p in parts[1:]:
        k, sep, v = p.partition(b"=")
        if sep:
            env[k.decode(errors="replace")] = v.decode(errors="replace")
    action, _, devpath = parts[0].decode(errors="replace").partition("@")
    return Uevent(action=env.get("ACTION", action), devpath=env.get("DEVPATH", devpath),
                  subsystem=env.get("SUBSYSTEM", ""), env=env, t=time.monotonic())


class Uevents:
    """Kernel uevents straight from netlink (no udev needed)."""

    def __init__(self):
        self.sock = None
        try:
            s = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
            s.bind((0, 1))
            s.setblocking(False)
            self.sock = s
        except (OSError, AttributeError):
            self.sock = None

    def fileno(self) -> int:
        return self.sock.fileno() if self.sock else -1

    def read(self) -> list[Uevent]:
        out = []
        if not self.sock:
            return out
        while True:
            try:
                data = self.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            ev = parse_uevent(data)
            if ev and ev.subsystem in INTERESTING:
                out.append(ev)
        return out

    def close(self) -> None:
        if self.sock:
            self.sock.close()
            self.sock = None
