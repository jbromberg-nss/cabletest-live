"""Thunderbolt / USB4: host routers, USB4 ports, XDomain (host-to-host) links,
connected Thunderbolt devices and the thunderbolt-net interface."""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field

from .sysfs import Sys

TB = "/sys/bus/thunderbolt/devices"
NET = "/sys/class/net"
NET_COUNTERS = ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets", "rx_errors", "tx_errors",
                "rx_crc_errors", "rx_over_errors", "rx_length_errors", "rx_missed_errors",
                "rx_dropped", "tx_dropped")


@dataclass
class Usb4Port:
    name: str              # usb4_port1
    adapter: int
    link: str              # usb4 / tbt / none
    typec_port: str | None  # port0, via the "connector" link


@dataclass
class HostRouter:
    name: str              # 0-0
    domain: int
    generation: int | None
    unique_id: str | None
    vendor: str
    device: str
    nvm_version: str | None
    usb4_ports: list[Usb4Port] = field(default_factory=list)
    security: str | None = None    # domain security level: none / user / secure / dponly / usbonly / nopcie

    @property
    def kind(self) -> str:
        if self.generation is None:
            return "Thunderbolt"
        return "USB4" if self.generation >= 4 else f"Thunderbolt {self.generation}"

    @property
    def max_lane_gbps(self) -> int | None:
        """Fastest lane rate this controller can train, when we know it.

        Thunderbolt 3 and Intel's Thunderbolt 4 / USB4 controllers all do
        20 Gb/s lanes (40 Gb/s bonded). Other USB4 hosts come as 20 Gb/s or
        40 Gb/s ports and sysfs doesn't say which, so they stay unknown."""
        if self.generation == 3 or (self.generation and self.generation >= 4 and "intel" in self.vendor.lower()):
            return 20
        return None


@dataclass
class Link:
    """One router-to-router link as the kernel reports it (per-lane Gb/s)."""
    rx_speed: int | None = None
    tx_speed: int | None = None
    rx_lanes: int | None = None
    tx_lanes: int | None = None
    link_type: str = ""    # usb4 / tbt (from our USB4 port), "" if unknown

    @property
    def lanes(self) -> int:
        return max(self.rx_lanes or 0, self.tx_lanes or 0)

    @property
    def lane_gbps(self) -> int:
        return max(self.rx_speed or 0, self.tx_speed or 0)

    @property
    def total_gbps(self) -> int:
        """Aggregate rate in the faster direction."""
        tx = (self.tx_speed or 0) * (self.tx_lanes or 0)
        rx = (self.rx_speed or 0) * (self.rx_lanes or 0)
        return max(tx, rx)

    def protocol(self) -> str:
        return protocol_name(self.link_type, self.lane_gbps, self.rx_lanes or 0, self.tx_lanes or 0)


def protocol_name(link_type: str, lane_gbps: int, rx_lanes: int, tx_lanes: int) -> str:
    lanes = max(rx_lanes, tx_lanes)
    if not lane_gbps or not lanes:
        return "no link"
    gen = {10: "Gen 2", 20: "Gen 3", 40: "Gen 4"}.get(lane_gbps, f"{lane_gbps} Gb/s lanes")
    if rx_lanes != tx_lanes and lanes == 3:
        return (f"USB4 v2 {gen} asymmetric ({tx_lanes * lane_gbps}/{rx_lanes * lane_gbps} Gb/s)")
    total = lane_gbps * lanes
    if link_type == "tbt":
        return f"Thunderbolt 3 mode, {total} Gb/s ({lanes} x {lane_gbps} Gb/s)"
    if lane_gbps >= 40:
        return f"USB4 v2 {gen} x{lanes}, {total} Gb/s"
    return f"USB4 {gen} x{lanes}, {total} Gb/s"


@dataclass
class XDomain:
    """Another PC on the other end of a Thunderbolt/USB4 cable."""
    name: str              # 0-1
    domain: int
    route: int
    remote_uuid: str | None
    vendor: str
    device: str
    link: Link
    services: list[str] = field(default_factory=list)
    netif: str | None = None
    local_port: Usb4Port | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TbDevice:
    """A Thunderbolt/USB4 device (dock, display, drive) - not another PC."""
    name: str
    vendor: str
    device: str
    generation: int | None
    link: Link
    authorized: str | None
    local_port: Usb4Port | None = None


def _devtype(sysfs: Sys, name: str) -> str:
    for line in (sysfs.read(f"{TB}/{name}/uevent") or "").splitlines():
        if line.startswith("DEVTYPE="):
            return line.split("=", 1)[1]
    return ""


def _speed(sysfs: Sys, path: str) -> int | None:
    v = sysfs.read(path)
    if not v:
        return None
    m = re.match(r"(\d+)", v)
    return int(m.group(1)) if m else None


def _link(sysfs: Sys, base: str) -> Link:
    return Link(rx_speed=_speed(sysfs, f"{base}/rx_speed"), tx_speed=_speed(sysfs, f"{base}/tx_speed"),
                rx_lanes=sysfs.read_int(f"{base}/rx_lanes"), tx_lanes=sysfs.read_int(f"{base}/tx_lanes"))


def host_routers(sysfs: Sys) -> list[HostRouter]:
    out = []
    for name in sysfs.ls(TB):
        m = re.fullmatch(r"(\d+)-0", name)
        if not m:
            continue
        base = f"{TB}/{name}"
        hr = HostRouter(name=name, domain=int(m.group(1)),
                        generation=sysfs.read_int(f"{base}/generation"),
                        unique_id=sysfs.read(f"{base}/unique_id"),
                        vendor=sysfs.read(f"{base}/vendor_name", "") or "",
                        device=sysfs.read(f"{base}/device_name", "") or "",
                        nvm_version=sysfs.read(f"{base}/nvm_version"),
                        security=sysfs.read(f"{TB}/domain{m.group(1)}/security"))
        for ent in sysfs.ls(base):
            pm = re.fullmatch(r"usb4_port(\d+)", ent)
            if pm:
                hr.usb4_ports.append(Usb4Port(
                    name=ent, adapter=int(pm.group(1)),
                    link=sysfs.read(f"{base}/{ent}/link", "none") or "none",
                    typec_port=sysfs.link_name(f"{base}/{ent}/connector")))
        hr.usb4_ports.sort(key=lambda p: p.adapter)
        out.append(hr)
    return out


def _local_port(routers: list[HostRouter], domain: int, route: int) -> Usb4Port | None:
    first_hop = route & 0xFF
    for hr in routers:
        if hr.domain == domain:
            for p in hr.usb4_ports:
                if p.adapter == first_hop:
                    return p
    return None


def netif_for(sysfs: Sys, xd_name: str) -> str | None:
    for ifname in sysfs.ls(NET):
        dev = sysfs.resolve(f"{NET}/{ifname}/device")
        if dev and xd_name in dev.split("/"):
            return ifname
        # some kernels put the service device one level deeper
        if dev and any(part.startswith(xd_name + ".") for part in dev.split("/")):
            return ifname
    return None


def xdomains(sysfs: Sys, routers: list[HostRouter] | None = None) -> list[XDomain]:
    routers = routers if routers is not None else host_routers(sysfs)
    out = []
    for name in sysfs.ls(TB):
        m = re.fullmatch(r"(\d+)-([0-9a-f]+)", name)
        if not m or name.endswith("-0") or _devtype(sysfs, name) != "thunderbolt_xdomain":
            continue
        base = f"{TB}/{name}"
        domain, route = int(m.group(1)), int(m.group(2), 16)
        xd = XDomain(name=name, domain=domain, route=route,
                     remote_uuid=sysfs.read(f"{base}/unique_id"),
                     vendor=sysfs.read(f"{base}/vendor_name", "") or "",
                     device=sysfs.read(f"{base}/device_name", "") or "",
                     link=_link(sysfs, base))
        xd.local_port = _local_port(routers, domain, route)
        if xd.local_port:
            xd.link.link_type = xd.local_port.link
        for ent in sysfs.ls(base):
            if ent.startswith(name + "."):
                key = sysfs.read(f"{base}/{ent}/key")
                if key:
                    xd.services.append(key)
        xd.netif = netif_for(sysfs, name)
        out.append(xd)
    return out


def tb_devices(sysfs: Sys, routers: list[HostRouter] | None = None) -> list[TbDevice]:
    routers = routers if routers is not None else host_routers(sysfs)
    out = []
    for name in sysfs.ls(TB):
        m = re.fullmatch(r"(\d+)-([0-9a-f]+)", name)
        if not m or name.endswith("-0") or _devtype(sysfs, name) != "thunderbolt_device":
            continue
        base = f"{TB}/{name}"
        d = TbDevice(name=name, vendor=sysfs.read(f"{base}/vendor_name", "") or "",
                     device=sysfs.read(f"{base}/device_name", "") or "",
                     generation=sysfs.read_int(f"{base}/generation"), link=_link(sysfs, base),
                     authorized=sysfs.read(f"{base}/authorized"))
        d.local_port = _local_port(routers, int(m.group(1)), int(m.group(2), 16))
        if d.local_port:
            d.link.link_type = d.local_port.link
        out.append(d)
    return out


# Security levels where the PC's firmware never allows PCIe over Thunderbolt.
NO_PCIE = ("dponly", "usbonly", "nopcie")


def approve(sysfs: Sys, name: str) -> str | None:
    """Approve a Thunderbolt device so the kernel builds its PCIe tunnel.

    Windows (Thunderbolt Control Center) and desktop Linux (boltd) ask the user
    before doing this. The boot stick has neither, and without approval a
    Thunderbolt 3 dock's USB ports and Ethernet (which hang off PCIe) never
    appear. Returns None, or why the kernel refused."""
    return sysfs.write(f"{TB}/{name}/authorized", "1")


def security_of(routers: list[HostRouter], name: str) -> str | None:
    """Security level of the domain a device ("0-3") sits in."""
    dom = name.split("-", 1)[0]
    return next((r.security for r in routers if str(r.domain) == dom), None)


def net_counters(sysfs: Sys, ifname: str | None, net_dir: str = NET) -> dict[str, int]:
    """Interface counters. net_dir points elsewhere for an interface in
    another network namespace."""
    if not ifname:
        return {}
    out = {}
    for c in NET_COUNTERS:
        v = sysfs.read_int(f"{net_dir}/{ifname}/statistics/{c}")
        if v is not None:
            out[c] = v
    return out


def counter_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {k: after[k] - before.get(k, 0) for k in after if k in before}


def lower_uuid_is(local: str | None, remote: str | None) -> bool:
    """True if `local` sorts first; the lower-UUID host drives the test and
    takes 10.77.0.1 (same tie-break the kernel uses for lane bonding)."""
    return (local or "").lower() < (remote or "").lower()


def hostname_hint(sysfs: Sys) -> str:
    vendor = sysfs.read("/sys/class/dmi/id/sys_vendor", "") or ""
    prod = sysfs.read("/sys/class/dmi/id/product_name", "") or ""
    name = f"{vendor} {prod}".strip()
    return re.sub(r"\s+", " ", name) or os.uname().nodename


def serial_hint(sysfs: Sys) -> str:
    # Dell service tag lives in product_serial (root-only on real systems)
    return (sysfs.read("/sys/class/dmi/id/product_serial", "") or "").strip()
