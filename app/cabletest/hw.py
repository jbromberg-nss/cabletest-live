"""One snapshot of everything the tester looks at, known device IDs, and the
"scope": which USB devices, displays, links and power supply sit behind the
cable under test."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

from . import dp, tbt, usbc
from .sysfs import Sys

NET = "/sys/class/net"
PCI = "/sys/bus/pci/devices"

DELL_VID = 0x413C
GOOGLE_VID = 0x18D1       # Chromebooks answer USB PD Discover Identity with Google's ID
PROMETHEAN_USB_VIDS = {0x2575}

# Labels for chips we know. Only IDs seen on real hardware are listed.
KNOWN_USB = {
    (0x413C, 0xB06E): "Dell dock controller",
    (0x413C, 0xB06F): "Dell dock HID",
    (0x0BDA, 0x5487): "dock USB 2.0 hub (Realtek)",
    (0x0BDA, 0x0487): "dock USB 3 hub (Realtek)",
    (0x0BDA, 0x5413): "dock USB 2.0 hub (Realtek)",
    (0x0BDA, 0x0413): "dock USB 3 hub (Realtek)",
    (0x0BDA, 0x5411): "USB 2.0 hub (Realtek RTS5411)",
    (0x0BDA, 0x0411): "USB 3 hub (Realtek RTS5411)",
    (0x0BDA, 0x8153): "Ethernet (Realtek RTL8153)",
    (0x0BDA, 0x402E): "dock audio (Realtek)",
    (0x0BDA, 0x4014): "dock audio (Realtek)",
}
WD19_USB = {(0x413C, 0xB06E), (0x413C, 0xB06F), (0x0BDA, 0x5487), (0x0BDA, 0x0487)}
# USB 2.0 half -> USB 3 half of dock hub chips (WD19, WD15 and similar). A dock
# hub that shows up as its USB 2.0 half alone means set 1 never connected.
USB3_HUB_PAIRS = {(0x0BDA, 0x5487): (0x0BDA, 0x0487), (0x0BDA, 0x5413): (0x0BDA, 0x0413),
                  (0x0BDA, 0x5411): (0x0BDA, 0x0411)}


def usb_label(d: usbc.UsbDev) -> str:
    known = KNOWN_USB.get((d.vid, d.pid))
    nm = d.product.strip() or d.manufacturer.strip()
    if known and nm and nm.lower() not in known.lower():
        return f"{known} \"{nm}\""
    return known or nm or "USB device"


@dataclass
class NetIf:
    name: str
    driver: str
    carrier: bool | None
    operstate: str
    speed: int | None          # Mb/s, when there is a carrier
    usb_dev: str | None        # sysfs name of the USB device for USB NICs
    mac: str
    carrier_changes: int | None


def read_netifs(sysfs: Sys) -> dict[str, NetIf]:
    out = {}
    for name in sysfs.ls(NET):
        if name == "lo":
            continue
        base = f"{NET}/{name}"
        dev = sysfs.resolve(f"{base}/device")
        usb_dev = None
        if dev:
            parts = dev.split("/")
            # .../2-1/2-1.1/2-1.1:1.0 -> 2-1.1
            for part in reversed(parts):
                if re.fullmatch(r"\d+-[\d.]+", part):
                    usb_dev = part
                    break
        carrier = sysfs.read_int(f"{base}/carrier")
        out[name] = NetIf(
            name=name, driver=sysfs.link_name(f"{base}/device/driver") or "",
            carrier=None if carrier is None else bool(carrier),
            operstate=sysfs.read(f"{base}/operstate", "") or "",
            speed=(sysfs.read_int(f"{base}/speed") if carrier else None),
            usb_dev=usb_dev, mac=sysfs.read(f"{base}/address", "") or "",
            carrier_changes=sysfs.read_int(f"{base}/carrier_changes"))
    return out


@dataclass
class Snapshot:
    t: float
    ports: list[usbc.TypecPort]
    routers: list[tbt.HostRouter]
    xdomains: list[tbt.XDomain]
    tbdevs: list[tbt.TbDevice]
    connectors: list[dp.DrmConnector]
    usb: list[usbc.UsbDev]
    netifs: dict[str, NetIf]
    battery: str | None
    ac_online: bool
    external_buses: set[int] = field(default_factory=set)   # USB buses behind Thunderbolt/USB4 PCIe

    def usb_by_name(self) -> dict[str, usbc.UsbDev]:
        return {d.name: d for d in self.usb}

    def port(self, name: str | None) -> usbc.TypecPort | None:
        for p in self.ports:
            if p.name == name:
                return p
        return None

    def router(self, domain: int) -> tbt.HostRouter | None:
        return next((r for r in self.routers if r.domain == domain), None)

    def local_uuids(self) -> set[str]:
        return {r.unique_id.lower() for r in self.routers if r.unique_id}

    def is_loop(self, xd: tbt.XDomain) -> bool:
        """The cable comes back into this PC: the far end of the link is one of
        this PC's own Thunderbolt/USB4 controllers."""
        return bool(xd.remote_uuid) and xd.remote_uuid.lower() in self.local_uuids()

    @property
    def peer_xdomains(self) -> list[tbt.XDomain]:
        """Links to another PC."""
        return [x for x in self.xdomains if not self.is_loop(x)]

    @property
    def loop_xdomains(self) -> list[tbt.XDomain]:
        """Both ends of a cable that loops from one of this PC's ports to another."""
        return [x for x in self.xdomains if self.is_loop(x)]

    def external_connectors(self) -> list[dp.DrmConnector]:
        return [c for c in self.connectors if c.external]

    def connected_monitors(self) -> list[dp.DrmConnector]:
        return [c for c in self.connectors if c.external and c.connected]


def external_usb_buses(sysfs: Sys) -> set[int]:
    """USB buses whose controller is a PCIe device behind a Thunderbolt/USB4
    port (the kernel marks those PCI devices 'removable')."""
    out = set()
    for ent in sysfs.ls(usbc.USBDEV):
        m = re.fullmatch(r"usb(\d+)", ent)
        if not m:
            continue
        path = sysfs.resolve(f"{usbc.USBDEV}/{ent}")
        if not path:
            continue
        parts = path.split("/")
        for i in range(len(parts) - 1, 0, -1):
            if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.\d", parts[i]):
                if sysfs.read("/".join(parts[:i + 1]) + "/removable") == "removable":
                    out.add(int(m.group(1)))
                break
    return out


def take(sysfs: Sys) -> Snapshot:
    routers = tbt.host_routers(sysfs)
    return Snapshot(
        t=time.monotonic(), ports=usbc.read_ports(sysfs), routers=routers,
        xdomains=tbt.xdomains(sysfs, routers), tbdevs=tbt.tb_devices(sysfs, routers),
        connectors=dp.connectors(sysfs), usb=usbc.all_usb_devices(sysfs),
        netifs=read_netifs(sysfs), battery=usbc.battery_status(sysfs),
        ac_online=usbc.any_ac_online(sysfs), external_buses=external_usb_buses(sysfs))


# --------------------------------------------------------------------- scope
@dataclass
class PingTarget:
    name: str          # sysfs device name (2-1)
    vid: int
    pid: int
    role: str          # "usb3" / "usb2" / "device"
    label: str


@dataclass
class AuxTarget:
    node: str          # /dev/drm_dp_aux1
    connector: str     # card1-DP-1
    label: str


@dataclass
class Scope:
    """What is behind the cable under test."""
    kind: str                                   # pc2pc / dock / tbdock / panel / display / device
    title: str
    port: str | None = None                     # typec port name
    usb_roots: list[str] = field(default_factory=list)
    usb_buses: list[int] = field(default_factory=list)
    pings: list[PingTarget] = field(default_factory=list)
    auxes: list[AuxTarget] = field(default_factory=list)
    connectors: list[str] = field(default_factory=list)     # connected external connectors at start
    tb_names: list[str] = field(default_factory=list)
    netifs: list[str] = field(default_factory=list)
    psy: str | None = None
    pin_assignment: str | None = None
    dp_lanes: int | None = None

    def covers_usb(self, name: str) -> bool:
        m = re.match(r"(\d+)-", name)
        if m and int(m.group(1)) in self.usb_buses:
            return True
        return any(name == r or name.startswith(r + ".") for r in self.usb_roots)


def usb_devices_behind(snap: Snapshot, port: usbc.TypecPort | None,
                       baseline: set[str] | None = None) -> list[usbc.UsbDev]:
    """USB devices behind a Type-C port, best source first."""
    if port and port.usb_ports:
        # this PC says which USB lines belong to the port: trust it, even when
        # nothing is on them (a missing USB half is a finding, not a reason to guess)
        return port.usb_devices
    ext = [d for d in snap.usb if d.busnum in snap.external_buses]
    if ext:
        return ext
    if baseline is not None:
        new = [d for d in snap.usb if d.name not in baseline and d.removable != "fixed"]
        if new:
            return new
    # Last resort: known dock/panel chips and everything under them
    roots = {d.name for d in snap.usb
             if (d.vid, d.pid) in KNOWN_USB or d.vid in PROMETHEAN_USB_VIDS}
    tops = {r for r in roots if not any(r.startswith(o + ".") for o in roots if o != r)}
    return [d for d in snap.usb if any(d.name == t or d.name.startswith(t + ".") for t in tops)]


def top_level(devs: list[usbc.UsbDev]) -> list[str]:
    names = {d.name for d in devs}
    return sorted(n for n in names if not any(n.startswith(o + ".") for o in names if o != n))


def pick_pings(devs: list[usbc.UsbDev]) -> list[PingTarget]:
    """The shallowest USB 3 device (proves the SuperSpeed pairs) and the
    shallowest USB 2 device (proves D+/D-), plus a Dell dock controller."""
    out = []
    by_depth = sorted(devs, key=lambda d: (d.depth, d.name))
    ss = next((d for d in by_depth if d.speed_mbps >= 5000), None)
    hs = next((d for d in by_depth if 0 < d.speed_mbps <= 480), None)
    if ss:
        out.append(PingTarget(ss.name, ss.vid, ss.pid, "usb3", f"{usb_label(ss)} ({usbc.speed_text(ss.speed_mbps)})"))
    if hs:
        out.append(PingTarget(hs.name, hs.vid, hs.pid, "usb2", f"{usb_label(hs)} ({usbc.speed_text(hs.speed_mbps)})"))
    extra = (next((d for d in by_depth if (d.vid, d.pid) == (DELL_VID, 0xB06E)), None)
             or next((d for d in by_depth if d.vid in PROMETHEAN_USB_VIDS), None))
    if extra and not any(t.name == extra.name for t in out):
        role = "touch" if extra.vid in PROMETHEAN_USB_VIDS else "device"
        out.append(PingTarget(extra.name, extra.vid, extra.pid, role,
                              f"{usb_label(extra)} ({usbc.speed_text(extra.speed_mbps)})"))
    return out


def touch_devices(sysfs: Sys, devs: list[usbc.UsbDev]) -> list[usbc.UsbDev]:
    """Devices that look like a panel's touch controller: a Promethean USB ID,
    or anything with a HID interface (touch screens enumerate as HID)."""
    out = []
    for d in devs:
        if d.is_hub:
            continue
        if d.vid in PROMETHEAN_USB_VIDS:
            out.append(d)
            continue
        base = f"{usbc.USBDEV}/{d.name}"
        for ent in sysfs.ls(base):
            if ent.startswith(f"{d.name}:") and sysfs.read(f"{base}/{ent}/bInterfaceClass") == "03":
                out.append(d)
                break
    return out


def dp_aux_for(sysfs: Sys, snap: Snapshot, port: usbc.TypecPort | None) -> list[AuxTarget]:
    """AUX channel of the physical DP connector that drives this Type-C port.

    Reads through it reach the first device on the cable (the dock's MST hub or
    the panel's DP receiver), so its lane status describes this cable."""
    cands = []
    for c in snap.external_connectors():
        if c.ctype != "DP" or not c.aux or (c.aux_name or "").upper().startswith("DPMST"):
            continue
        if port and c.typec_port and c.typec_port != port.name:
            continue                      # wired to a different USB-C port
        try:
            with dp.Aux(sysfs, c.aux) as aux:
                rev = aux.byte(0x000)
                lanes = aux.byte(0x101)
        except OSError:
            continue
        if not rev:
            continue                      # nothing answers on this AUX channel
        score = 0
        if port and c.typec_port == port.name:
            score += 100
        if lanes and lanes & 0x1F:
            score += 40
        nm = (c.aux_name or "").upper()
        if "USBC" in nm or re.search(r"\bTC\d", nm):
            score += 10
        if c.connected:
            score += 5
        cands.append((score, c))
    cands.sort(key=lambda sc: -sc[0])
    return [AuxTarget(node=c.aux, connector=c.name, label=f"{c.conn} ({c.aux_name or 'AUX'})")
            for _, c in cands[:1]]


def dock_model(snap: Snapshot, port: usbc.TypecPort | None, devs: list[usbc.UsbDev]) -> str:
    for d in snap.tbdevs:
        nm = f"{d.vendor} {d.device}".strip()
        if nm:
            return nm
    texts = " ".join(f"{d.product} {d.manufacturer}" for d in devs)
    m = re.search(r"\b(WD\d{2}[A-Z0-9]*)\b", texts, re.I)
    if m:
        return f"Dell {m.group(1).upper()} dock"
    ids = {(d.vid, d.pid) for d in devs}
    if ids & WD19_USB:
        return "Dell WD19-series dock"
    dell_partner = bool(port and port.partner.vid == DELL_VID)
    if (0x0BDA, 0x5411) in ids and ((0x0BDA, 0x4014) in ids or dell_partner):
        return "Dell dock (WD15 or similar)"
    if dell_partner:
        return "Dell dock"
    return "USB-C dock"
