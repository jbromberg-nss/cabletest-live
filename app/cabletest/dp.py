"""DRM display connectors, EDID and DisplayPort DPCD (link rate, lanes, lane
status, symbol error counters) read through /dev/drm_dp_auxN."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .sysfs import Sys

DRM = "/sys/class/drm"
INTERNAL_TYPES = {"eDP", "LVDS", "DSI", "Virtual", "Writeback", "DPI", "SPI"}
LINK_RATES = {0x06: 1.62, 0x0A: 2.7, 0x14: 5.4, 0x1E: 8.1}          # 8b/10b, Gb/s per lane
UHBR_RATES = {0x01: 10.0, 0x02: 13.5, 0x04: 20.0}                    # 128b/132b
RATE_NAMES = {1.62: "RBR", 2.7: "HBR", 5.4: "HBR2", 8.1: "HBR3", 10.0: "UHBR10",
              13.5: "UHBR13.5", 20.0: "UHBR20"}


@dataclass
class Edid:
    manufacturer: str = ""
    product_code: int = 0
    serial: int = 0
    name: str = ""
    serial_text: str = ""
    year: int | None = None
    preferred: str = ""          # e.g. 3840x2160@60
    valid: bool = False

    @property
    def is_promethean(self) -> bool:
        return self.manufacturer == "PRW" or "promethean" in self.name.lower()

    def label(self) -> str:
        nm = self.name or f"{self.manufacturer} {self.product_code:04x}"
        return nm if not self.manufacturer or self.manufacturer in nm else f"{self.manufacturer} {nm}"


def parse_edid(b: bytes | None) -> Edid:
    e = Edid()
    if not b or len(b) < 128 or b[:8] != bytes([0, 255, 255, 255, 255, 255, 255, 0]):
        return e
    e.valid = sum(b[:128]) % 256 == 0
    v = (b[8] << 8) | b[9]
    e.manufacturer = "".join(chr(((v >> s) & 31) + 64) for s in (10, 5, 0))
    e.product_code = b[10] | (b[11] << 8)
    e.serial = int.from_bytes(b[12:16], "little")
    e.year = b[17] + 1990 if b[17] else None
    for off in (54, 72, 90, 108):
        d = b[off:off + 18]
        if d[0] == 0 and d[1] == 0:
            text = d[5:18].split(b"\n", 1)[0].decode("ascii", "replace").strip()
            if d[3] == 0xFC:
                e.name = text
            elif d[3] == 0xFF:
                e.serial_text = text
        elif off == 54:
            pclk = (d[0] | (d[1] << 8)) * 10_000
            h = d[2] | ((d[4] & 0xF0) << 4)
            hb = d[3] | ((d[4] & 0x0F) << 8)
            vv = d[5] | ((d[7] & 0xF0) << 4)
            vb = d[6] | ((d[7] & 0x0F) << 8)
            if pclk and h and vv:
                hz = pclk / ((h + hb) * (vv + vb))
                e.preferred = f"{h}x{vv}@{hz:.0f}"
    return e


@dataclass
class DrmConnector:
    name: str             # card1-DP-1
    card: str             # card1
    conn: str             # DP-1
    ctype: str            # DP / HDMI-A / eDP ...
    type_id: int
    status: str
    enabled: str
    edid: Edid
    modes: list[str]
    aux: str | None = None
    aux_name: str | None = None
    typec_port: str | None = None
    connector_id: int | None = None

    @property
    def external(self) -> bool:
        return self.ctype not in INTERNAL_TYPES

    @property
    def connected(self) -> bool:
        return self.status == "connected"


def connectors(sysfs: Sys) -> list[DrmConnector]:
    out = []
    for ent in sysfs.ls(DRM):
        m = re.fullmatch(r"(card\d+)-(.+)-(\d+)", ent)
        if not m:
            continue
        base = f"{DRM}/{ent}"
        c = DrmConnector(name=ent, card=m.group(1), conn=f"{m.group(2)}-{m.group(3)}",
                         ctype=m.group(2), type_id=int(m.group(3)),
                         status=sysfs.read(f"{base}/status", "unknown") or "unknown",
                         enabled=sysfs.read(f"{base}/enabled", "") or "",
                         edid=parse_edid(sysfs.read_bytes(f"{base}/edid")),
                         modes=(sysfs.read(f"{base}/modes", "") or "").split())
        c.connector_id = sysfs.read_int(f"{base}/connector_id")
        for sub in sysfs.ls(base):
            if sub.startswith("drm_dp_aux"):
                c.aux = f"/dev/{sub}"
                c.aux_name = sysfs.read(f"{base}/{sub}/name")
        if not c.aux:
            # Older layout: look the parent up from the aux class side
            for aux in sysfs.ls("/sys/class/drm_dp_aux_dev"):
                parent = sysfs.resolve(f"/sys/class/drm_dp_aux_dev/{aux}/device")
                if parent and os.path.basename(parent) == ent:
                    c.aux = f"/dev/{aux}"
                    c.aux_name = sysfs.read(f"/sys/class/drm_dp_aux_dev/{aux}/name")
        c.typec_port = sysfs.link_name(f"{base}/typec_connector")
        out.append(c)
    return out


# ---------------------------------------------------------------------- DPCD
@dataclass
class DpcdCaps:
    revision: str = ""
    max_rate: float | None = None
    max_lanes: int | None = None
    tps3: bool = False
    tps4: bool = False
    uhbr: list[float] = field(default_factory=list)

    def max_text(self) -> str:
        if not self.max_rate or not self.max_lanes:
            return "unknown"
        top = max([self.max_rate, *self.uhbr])
        return f"{RATE_NAMES.get(top, top)} x{self.max_lanes}"


@dataclass
class LaneState:
    cr: bool
    eq: bool
    locked: bool


@dataclass
class DpcdLink:
    rate: float | None = None
    lanes: int | None = None
    coding: str = "8b/10b"
    lanes_state: list[LaneState] = field(default_factory=list)
    aligned: bool | None = None
    in_sync: bool | None = None

    @property
    def rate_name(self) -> str:
        return RATE_NAMES.get(self.rate, f"{self.rate} Gb/s") if self.rate else "?"

    @property
    def raw_gbps(self) -> float:
        return round((self.rate or 0) * (self.lanes or 0), 2)

    @property
    def payload_gbps(self) -> float:
        eff = 0.8 if self.coding == "8b/10b" else 128 / 132
        return round(self.raw_gbps * eff, 2)

    def all_locked(self) -> bool:
        n = self.lanes or 0
        return n > 0 and len(self.lanes_state) >= n and all(
            s.cr and s.eq and s.locked for s in self.lanes_state[:n])

    def text(self) -> str:
        if not self.lanes:
            return "no link"
        return f"{self.rate_name} x{self.lanes} ({self.raw_gbps:g} Gb/s raw, {self.payload_gbps:g} Gb/s video)"


def decode_caps(b: bytes, ext: bytes | None = None) -> DpcdCaps:
    c = DpcdCaps()
    if len(b) < 4:
        return c
    src = ext if ext and len(ext) >= 4 and ext[1] else b
    c.revision = f"{b[0] >> 4}.{b[0] & 0xF}"
    c.max_rate = LINK_RATES.get(src[1]) or LINK_RATES.get(b[1])
    c.max_lanes = src[2] & 0x1F
    c.tps3 = bool(src[2] & 0x40)
    c.tps4 = bool(src[3] & 0x80)
    return c


def decode_uhbr(b2206: int | None, b2215: int | None) -> list[float]:
    """128b/132b support (DPCD 0x2206 bit1) and UHBR rates (0x2215 bits 0..2)."""
    if not b2206 or not (b2206 & 0x02) or b2215 is None:
        return []
    return [r for bit, r in ((0, 10.0), (2, 13.5), (1, 20.0)) if b2215 & (1 << bit)]


def decode_link(b100: bytes, b108: int | None, b202: bytes) -> DpcdLink:
    lk = DpcdLink()
    if len(b100) >= 2:
        coding_128 = b108 is not None and (b108 & 0x02)
        lk.coding = "128b/132b" if coding_128 else "8b/10b"
        lk.rate = (UHBR_RATES if coding_128 else LINK_RATES).get(b100[0])
        lk.lanes = b100[1] & 0x1F
    if len(b202) >= 4:
        nib = [b202[0] & 0xF, b202[0] >> 4, b202[1] & 0xF, b202[1] >> 4]
        lk.lanes_state = [LaneState(bool(n & 1), bool(n & 2), bool(n & 4)) for n in nib]
        lk.aligned = bool(b202[2] & 1)
        lk.in_sync = bool(b202[3] & 1)
    return lk


def decode_symbol_errors(b: bytes) -> list[int | None]:
    """0x210..0x217: per lane 15-bit count, bit 15 = valid."""
    out: list[int | None] = []
    for i in range(0, min(len(b), 8), 2):
        v = b[i] | (b[i + 1] << 8)
        out.append(v & 0x7FFF if v & 0x8000 else None)
    return out


class Aux:
    """Read-only DPCD access through /dev/drm_dp_auxN."""

    def __init__(self, sysfs: Sys, node: str):
        self.node = node
        self.path = sysfs.p(node)
        self.fd: int | None = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def read(self, addr: int, n: int) -> bytes | None:
        try:
            if self.fd is None:
                with self:
                    return os.pread(self.fd, n, addr)
            return os.pread(self.fd, n, addr)
        except OSError:
            return None

    def byte(self, addr: int) -> int | None:
        b = self.read(addr, 1)
        return b[0] if b else None

    def caps(self) -> DpcdCaps:
        base = self.read(0x000, 16) or b""
        ext = None
        if len(base) > 0x0E and base[0x0E] & 0x80:
            ext = self.read(0x2200, 16)
        c = decode_caps(base, ext)
        c.uhbr = decode_uhbr(self.byte(0x2206), self.byte(0x2215))
        return c

    def link(self) -> DpcdLink:
        return decode_link(self.read(0x100, 2) or b"", self.byte(0x108), self.read(0x202, 4) or b"")

    def symbol_errors(self) -> list[int | None]:
        return decode_symbol_errors(self.read(0x210, 8) or b"")


class SymbolErrorTracker:
    """Per-lane symbol errors over a test window.

    The DP spec says the counters clear when read, but some sinks keep them
    cumulative. Readings that ever go down mean clear-on-read (sum the samples
    after the first); otherwise the counter is cumulative (last minus first).
    A saturated counter (0x7fff) always counts as errors.
    """

    SATURATED = 0x7FFF

    def __init__(self, lanes: int):
        self.lanes = lanes
        self.readings: list[list[int | None]] = []

    def add(self, counts: list[int | None]) -> None:
        self.readings.append((list(counts) + [None] * self.lanes)[: self.lanes])

    @property
    def valid_seen(self) -> bool:
        return any(v is not None for r in self.readings for v in r)

    def baseline(self) -> list[int]:
        return [v or 0 for v in self.readings[0]] if self.readings else [0] * self.lanes

    def clear_on_read(self) -> bool:
        for lane in range(self.lanes):
            vals = [r[lane] for r in self.readings if r[lane] is not None]
            if any(b < a for a, b in zip(vals, vals[1:])):
                return True
        return False

    def errors(self) -> list[int]:
        out = []
        cor = self.clear_on_read()
        for lane in range(self.lanes):
            vals = [r[lane] for r in self.readings if r[lane] is not None]
            if len(vals) < 2:
                out.append(0)
            elif any(v >= self.SATURATED for v in vals[1:]):
                out.append(self.SATURATED)
            elif cor:
                out.append(sum(vals[1:]))
            else:
                out.append(max(vals[-1] - vals[0], 0))
        return out
