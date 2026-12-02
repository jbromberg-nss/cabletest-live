"""USB Type-C ports, partners, cable e-markers, USB Power Delivery and the USB
devices behind each port (Linux typec / power_supply / usb sysfs)."""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field

from .sysfs import Sys, bracketed

TYPEC = "/sys/class/typec"
PSY = "/sys/class/power_supply"
USBDEV = "/sys/bus/usb/devices"

# Highest USB signalling the cable's e-marker claims (Passive/Active Cable VDO bits 2:0)
CABLE_SPEED_TEXT = {
    0: "USB 2.0 only (no high-speed pairs)",
    1: "USB 5Gbps (USB 3.2 Gen 1)",
    2: "USB 10Gbps / USB4 20Gbps (Gen 2)",
    3: "USB4 40Gbps (Gen 3)",
    4: "USB4 80Gbps (Gen 4)",
}
# USB4 lane rate (Gb/s per lane) that a cable with this speed code is rated for
CABLE_LANE_GBPS = {0: 0, 1: 5, 2: 10, 3: 20, 4: 40}
CABLE_LATENCY = {1: "about 1 m or less", 2: "about 2 m", 3: "about 3 m", 4: "about 4 m",
                 5: "about 5 m", 6: "about 6 m", 7: "about 7 m", 8: "longer than 7 m",
                 9: "optical, ~100 m", 10: "optical, ~200 m", 11: "optical, ~300 m"}
UFP_TYPES = {0: "undefined", 1: "hub", 2: "peripheral", 3: "power sink device",
             5: "alternate mode adapter", 6: "VCONN-powered device"}
DFP_TYPES = {0: "undefined", 1: "hub", 2: "host (PC)", 3: "power brick"}
SVID_NAMES = {0xFF01: "DisplayPort", 0x8087: "Thunderbolt", 0x0D48: "Promethean"}


@dataclass
class EMarker:
    present: bool = False
    source: str = ""              # "identity" (full VDOs) or "ucsi" (type only)
    cable_type: str = ""          # passive / active / unknown
    vid: int | None = None
    pid: int | None = None
    pd_revision: str | None = None
    speed_code: int | None = None
    speed_text: str = ""
    lane_gbps: int | None = None  # USB4 lane rate this cable is rated for
    current_a: float | None = None
    max_volts: int | None = None
    epr: bool | None = None
    latency: str = ""
    active_kind: str = ""         # redriver / retimer / optical
    usb4: bool | None = None
    usb2: bool | None = None
    sbu: bool | None = None
    tbt3: str = ""                # Thunderbolt 3 cable mode summary, if advertised
    raw: dict = field(default_factory=dict)

    def summary(self) -> str:
        if not self.present:
            return "no e-marker found (plain cable, or this PC can't read it)"
        if self.speed_code is None:
            return f"e-marked {self.cable_type or ''} cable (details not reported by this PC)".replace("  ", " ")
        bits = [CABLE_SPEED_TEXT.get(self.speed_code, f"speed code {self.speed_code}")]
        if self.current_a:
            bits.append(f"{self.current_a:g} A")
        if self.max_volts:
            bits.append(f"{self.max_volts} V")
        if self.latency:
            bits.append(self.latency)
        if self.cable_type == "active":
            bits.append(f"active ({self.active_kind})" if self.active_kind else "active")
        if self.vid is not None:
            bits.append(f"VID {self.vid:04x}")
        return ", ".join(bits)


def decode_emarker(id_header: int | None, product: int | None, vdo1: int | None,
                   vdo2: int | None, cable_type: str = "", pd_rev: str | None = None) -> EMarker:
    e = EMarker(present=True, source="identity", cable_type=cable_type or "", pd_revision=pd_rev)
    e.raw = {k: (f"0x{v:08x}" if v is not None else None) for k, v in
             (("id_header", id_header), ("product", product), ("vdo1", vdo1), ("vdo2", vdo2))}
    if id_header:
        e.vid = id_header & 0xFFFF
        ptype = (id_header >> 27) & 7
        if not e.cable_type:
            e.cable_type = {3: "passive", 4: "active"}.get(ptype, "unknown")
    if product:
        e.pid = (product >> 16) & 0xFFFF
    if not vdo1:
        e.source = "ucsi"
        return e
    e.speed_code = vdo1 & 7
    e.speed_text = CABLE_SPEED_TEXT.get(e.speed_code, f"speed code {e.speed_code}")
    e.lane_gbps = CABLE_LANE_GBPS.get(e.speed_code)
    e.current_a = {1: 3.0, 2: 5.0}.get((vdo1 >> 5) & 3, 3.0)
    pd3 = not pd_rev or not pd_rev.startswith("2")
    if pd3:
        e.max_volts = {0: 20, 1: 30, 2: 40, 3: 50}[(vdo1 >> 9) & 3]
        e.epr = bool((vdo1 >> 17) & 1)
    e.latency = CABLE_LATENCY.get((vdo1 >> 13) & 0xF, "")
    if e.cable_type == "active":
        e.sbu = not ((vdo1 >> 8) & 1)
        if vdo2:
            optical = bool((vdo2 >> 10) & 1)
            e.active_kind = "optical" if optical else ("retimer" if (vdo2 >> 9) & 1 else "redriver")
            e.usb4 = not ((vdo2 >> 8) & 1)
            e.usb2 = not ((vdo2 >> 5) & 1)
    else:
        e.sbu = True
        e.usb2 = True
        e.usb4 = e.speed_code >= 2
    return e


def decode_tbt3_cable(vdo: int) -> str:
    speed = (vdo >> 16) & 7
    txt = {1: "TB3 cable, USB 3 Gen 1 only", 2: "TB3 passive, 10 Gb/s lanes (20 Gb/s)",
           3: "TB3, 20 Gb/s lanes (40 Gb/s)"}.get(speed, f"TB3 speed code {speed}")
    if vdo & (1 << 21):
        txt += ", optical"
    if vdo & (1 << 22):
        txt += ", active (retimers)"
    return txt


@dataclass
class AltMode:
    svid: int
    name: str
    vdo: int | None
    active: bool | None
    dp_pin_assignment: str | None = None   # active pin assignment letter, if exposed
    dp_pin_options: str | None = None
    dp_configuration: str | None = None
    dp_hpd: str | None = None


@dataclass
class Partner:
    present: bool = False
    pd: bool | None = None
    pd_revision: str | None = None
    kind: str = ""                 # host (PC) / hub / peripheral / ...
    vid: int | None = None
    pid: int | None = None
    accessory: str | None = None
    altmodes: list[AltMode] = field(default_factory=list)
    source_pdos: list[dict] = field(default_factory=list)

    def altmode(self, svid: int) -> AltMode | None:
        for a in self.altmodes:
            if a.svid == svid:
                return a
        return None


@dataclass
class PowerContract:
    online: bool = False           # this PC is drawing power from the partner
    volts: float | None = None
    amps: float | None = None
    max_volts: float | None = None
    max_amps: float | None = None
    usb_type: str | None = None    # C / PD / PD_PPS
    psy: str = ""

    @property
    def watts(self) -> float | None:
        if self.volts and self.amps:
            return round(self.volts * self.amps, 1)
        return None

    def summary(self) -> str:
        if not self.online:
            return "not charging from this port"
        if self.watts:
            return f"{self.usb_type or 'USB'} contract {self.volts:g} V x {self.amps:g} A = {self.watts:g} W"
        return f"drawing power ({self.usb_type or 'USB'})"


@dataclass
class UsbDev:
    name: str            # sysfs name, e.g. 3-1.2
    vid: int
    pid: int
    speed_mbps: float
    product: str
    manufacturer: str
    busnum: int
    devnum: int
    is_hub: bool
    rx_lanes: int | None = None
    depth: int = 0
    removable: str = ""  # firmware's view of the port: fixed (built in) / removable / unknown

    @property
    def label(self) -> str:
        nm = self.product or self.manufacturer or "USB device"
        return f"{nm} [{self.vid:04x}:{self.pid:04x}]"


def speed_text(mbps: float) -> str:
    if mbps >= 1000:
        return f"{mbps / 1000:g} Gb/s"
    return f"{mbps:g} Mb/s"


@dataclass
class TypecPort:
    name: str                      # port0
    index: int
    data_role: str | None = None
    power_role: str | None = None
    orientation: str | None = None
    power_op_mode: str | None = None
    location: str = ""
    partner: Partner = field(default_factory=Partner)
    cable: EMarker = field(default_factory=EMarker)
    power: PowerContract = field(default_factory=PowerContract)
    usb_ports: list[str] = field(default_factory=list)   # e.g. usb3-port1
    usb_devices: list[UsbDev] = field(default_factory=list)

    @property
    def label(self) -> str:
        base = f"USB-C port {self.index + 1}"
        return f"{base} ({self.location})" if self.location else base

    def to_dict(self) -> dict:
        return asdict(self)


def _location(sysfs: Sys, path: str) -> str:
    pl = f"{path}/physical_location"
    panel = sysfs.read(f"{pl}/panel")
    if not panel or panel == "unknown":
        return ""
    horiz = sysfs.read(f"{pl}/horizontal_position") or ""
    where = {"left": "left side", "right": "right side", "back": "back", "front": "front",
             "top": "top", "bottom": "bottom"}.get(panel, panel)
    if panel == "left":
        where += {"left": ", rear", "right": ", front", "center": ", middle"}.get(horiz, "")
    elif panel == "right":
        where += {"left": ", front", "right": ", rear", "center": ", middle"}.get(horiz, "")
    if sysfs.read(f"{pl}/dock") == "yes":
        where += " (dock)"
    return where


def _pdos(sysfs: Sys, pd_path: str) -> list[dict]:
    """Source capabilities of a partner from /sys/class/usb_power_delivery."""
    out = []
    caps = f"{pd_path}/source-capabilities"
    for ent in sysfs.ls(caps):
        m = re.match(r"(\d+):(\w+)", ent)
        if not m:
            continue
        d = {"index": int(m.group(1)), "type": m.group(2)}
        for attr in ("voltage", "maximum_voltage", "minimum_voltage", "maximum_current",
                     "maximum_power", "operational_current"):
            v = sysfs.read(f"{caps}/{ent}/{attr}")
            if v:
                d[attr] = v
        out.append(d)
    return sorted(out, key=lambda d: d["index"])


def read_partner(sysfs: Sys, port: str) -> Partner:
    base = f"{TYPEC}/{port}-partner"
    if not sysfs.exists(base):
        return Partner(present=False)
    p = Partner(present=True)
    p.pd = sysfs.read(f"{base}/supports_usb_power_delivery") == "yes"
    rev = sysfs.read(f"{base}/usb_power_delivery_revision")
    p.pd_revision = rev if rev and rev != "0.0" else None
    p.accessory = sysfs.read(f"{base}/accessory_mode")
    if p.accessory == "none":
        p.accessory = None
    hdr = sysfs.read_int(f"{base}/identity/id_header")
    if hdr:
        p.vid = hdr & 0xFFFF
        ufp = (hdr >> 27) & 7
        dfp = (hdr >> 23) & 7
        if dfp == 2 or ((hdr >> 31) & 1 and ufp == 0):
            p.kind = "host (PC)"
        elif ufp in UFP_TYPES and ufp:
            p.kind = UFP_TYPES[ufp]
        elif dfp in DFP_TYPES and dfp:
            p.kind = DFP_TYPES[dfp]
    prod = sysfs.read_int(f"{base}/identity/product")
    if prod:
        p.pid = (prod >> 16) & 0xFFFF
    for ent in sysfs.ls(base):
        if not ent.startswith(f"{port}-partner."):
            continue
        am = f"{base}/{ent}"
        svid = sysfs.read_int(f"{am}/svid", base=16)
        if svid is None:
            continue
        act = sysfs.read(f"{am}/active")
        a = AltMode(svid=svid, name=SVID_NAMES.get(svid, f"SVID {svid:04x}"),
                    vdo=sysfs.read_int(f"{am}/vdo"), active=None if act is None else act == "yes")
        if sysfs.isdir(f"{am}/displayport"):
            pins = sysfs.read(f"{am}/displayport/pin_assignment")
            a.dp_pin_options = pins
            a.dp_pin_assignment = bracketed(pins) if pins and "[" in pins else None
            a.dp_configuration = bracketed(sysfs.read(f"{am}/displayport/configuration"))
            a.dp_hpd = sysfs.read(f"{am}/displayport/hpd")
        p.altmodes.append(a)
    pd = sysfs.resolve(f"{base}/usb_power_delivery")
    if pd:
        p.source_pdos = _pdos(sysfs, pd)
    return p


def read_cable(sysfs: Sys, port: str) -> EMarker:
    base = f"{TYPEC}/{port}-cable"
    if not sysfs.exists(base):
        return EMarker(present=False)
    ctype = sysfs.read(f"{base}/type") or ""
    pd_rev = sysfs.read(f"{base}/usb_power_delivery_revision")
    pd_rev = pd_rev if pd_rev and pd_rev != "0.0" else None
    idp = f"{base}/identity"
    e = decode_emarker(sysfs.read_int(f"{idp}/id_header"), sysfs.read_int(f"{idp}/product"),
                       sysfs.read_int(f"{idp}/product_type_vdo1"),
                       sysfs.read_int(f"{idp}/product_type_vdo2"), ctype, pd_rev)
    # Thunderbolt 3 cable mode on either plug
    for plug in sysfs.ls(TYPEC):
        if not plug.startswith(f"{port}-plug"):
            continue
        for ent in sysfs.ls(f"{TYPEC}/{plug}"):
            if not ent.startswith(f"{plug}."):
                continue
            if sysfs.read_int(f"{TYPEC}/{plug}/{ent}/svid", base=16) == 0x8087:
                vdo = sysfs.read_int(f"{TYPEC}/{plug}/{ent}/vdo")
                if vdo is not None:
                    e.tbt3 = decode_tbt3_cable(vdo)
    return e


def _ucsi_psy_map(sysfs: Sys) -> dict[str, str]:
    """typec port name -> UCSI power-supply name.

    The psy is named ucsi-source-psy-<ucsi device><connector number>; typec
    ports registered by the same UCSI device are numbered in connector order.
    """
    by_dev: dict[str, list[tuple[int, str]]] = {}
    for port in sysfs.ls(TYPEC):
        if re.fullmatch(r"port\d+", port):
            dev = sysfs.link_name(f"{TYPEC}/{port}/device")
            if dev:
                by_dev.setdefault(dev, []).append((int(port[4:]), port))
    out = {}
    for psy in sysfs.ls(PSY):
        if not psy.startswith("ucsi-source-psy-"):
            continue
        dev = sysfs.link_name(f"{PSY}/{psy}/device")
        rest = psy[len("ucsi-source-psy-"):]
        if not dev or not rest.startswith(dev):
            continue
        try:
            num = int(rest[len(dev):])
        except ValueError:
            continue
        ports = sorted(by_dev.get(dev, []))
        if 1 <= num <= len(ports):
            out[ports[num - 1][1]] = psy
    return out


def read_power(sysfs: Sys, psy: str) -> PowerContract:
    base = f"{PSY}/{psy}"
    pc = PowerContract(psy=psy)
    pc.online = (sysfs.read_int(f"{base}/online", 0) or 0) > 0

    def scaled(attr):
        v = sysfs.read_int(f"{base}/{attr}")
        return round(v / 1e6, 2) if v else None
    pc.volts = scaled("voltage_now")
    pc.amps = scaled("current_now")
    pc.max_volts = scaled("voltage_max")
    pc.max_amps = scaled("current_max")
    pc.usb_type = bracketed(sysfs.read(f"{base}/usb_type"))
    return pc


def read_usb_device(sysfs: Sys, name: str, depth: int = 0) -> UsbDev | None:
    base = f"{USBDEV}/{name}"
    vid = sysfs.read_int(f"{base}/idVendor", base=16)
    pid = sysfs.read_int(f"{base}/idProduct", base=16)
    if vid is None or pid is None:
        return None
    try:
        speed = float(sysfs.read(f"{base}/speed", "0") or 0)
    except ValueError:
        speed = 0.0
    return UsbDev(name=name, vid=vid, pid=pid, speed_mbps=speed,
                  product=sysfs.read(f"{base}/product", "") or "",
                  manufacturer=sysfs.read(f"{base}/manufacturer", "") or "",
                  busnum=sysfs.read_int(f"{base}/busnum", 0) or 0,
                  devnum=sysfs.read_int(f"{base}/devnum", 0) or 0,
                  is_hub=(sysfs.read(f"{base}/bDeviceClass") == "09"),
                  rx_lanes=sysfs.read_int(f"{base}/rx_lanes"), depth=depth,
                  removable=sysfs.read(f"{base}/removable", "") or "")


def usb_tree(sysfs: Sys, root_name: str) -> list[UsbDev]:
    """A USB device and all devices below it (names like 3-1, 3-1.2, ...)."""
    out = []
    for ent in sysfs.ls(USBDEV):
        if ":" in ent:
            continue
        if ent == root_name or ent.startswith(root_name + "."):
            d = read_usb_device(sysfs, ent, depth=ent.count("."))
            if d:
                out.append(d)
    return sorted(out, key=lambda d: (d.depth, d.name))


def port_usb_devices(sysfs: Sys, port: str) -> tuple[list[str], list[UsbDev]]:
    """USB ports linked to this Type-C connector, and the devices on them."""
    usb_ports = [e for e in sysfs.ls(f"{TYPEC}/{port}") if re.fullmatch(r"usb\d+-port\d+", e)]
    devs: list[UsbDev] = []
    for up in usb_ports:
        m = re.fullmatch(r"usb(\d+)-port(\d+)", up)
        devs += usb_tree(sysfs, f"{m.group(1)}-{m.group(2)}")
    if not usb_ports:
        # Fallback: root-hub ports whose "connector" link points at this port
        for ent in sysfs.ls(USBDEV):
            if re.fullmatch(r"\d+-\d+", ent) and sysfs.link_name(f"{USBDEV}/{ent}/port/connector") == port:
                usb_ports.append(ent)
                devs += usb_tree(sysfs, ent)
    return usb_ports, devs


def all_usb_devices(sysfs: Sys) -> list[UsbDev]:
    out = []
    for ent in sysfs.ls(USBDEV):
        if ":" in ent or ent.startswith("usb"):
            continue
        d = read_usb_device(sysfs, ent, depth=ent.count("."))
        if d:
            out.append(d)
    return out


def read_ports(sysfs: Sys) -> list[TypecPort]:
    psy_map = _ucsi_psy_map(sysfs)
    ports = []
    for name in sysfs.ls(TYPEC):
        if not re.fullmatch(r"port\d+", name):
            continue
        base = f"{TYPEC}/{name}"
        tp = TypecPort(name=name, index=int(name[4:]))
        tp.data_role = bracketed(sysfs.read(f"{base}/data_role"))
        tp.power_role = bracketed(sysfs.read(f"{base}/power_role"))
        tp.orientation = sysfs.read(f"{base}/orientation")
        tp.power_op_mode = sysfs.read(f"{base}/power_operation_mode")
        tp.location = _location(sysfs, base)
        tp.partner = read_partner(sysfs, name)
        tp.cable = read_cable(sysfs, name)
        if name in psy_map:
            tp.power = read_power(sysfs, psy_map[name])
        tp.usb_ports, tp.usb_devices = port_usb_devices(sysfs, name)
        ports.append(tp)
    ports.sort(key=lambda p: p.index)
    # Number ports 1..n for people, in kernel order
    return ports


def battery_status(sysfs: Sys) -> str | None:
    for psy in sysfs.ls(PSY):
        if sysfs.read(f"{PSY}/{psy}/type") == "Battery":
            return sysfs.read(f"{PSY}/{psy}/status")
    return None


def any_ac_online(sysfs: Sys) -> bool:
    for psy in sysfs.ls(PSY):
        t = sysfs.read(f"{PSY}/{psy}/type")
        if t in ("Mains", "USB") and sysfs.read_int(f"{PSY}/{psy}/online", 0):
            return True
    return False


def find_input_events(sysfs: Sys, usb_names: list[str]) -> list[str]:
    """/dev/input/eventN nodes belonging to the given USB devices."""
    out = []
    for ev in sysfs.ls("/sys/class/input"):
        if not ev.startswith("event"):
            continue
        dev = sysfs.resolve(f"/sys/class/input/{ev}/device")
        if not dev:
            continue
        parts = dev.split("/")
        if any(n in parts for n in usb_names):
            out.append(f"/dev/input/{ev}")
    return out


def usbfs_path(d: UsbDev) -> str:
    return f"/dev/bus/usb/{d.busnum:03d}/{d.devnum:03d}"


def short_hex(v: int | None) -> str:
    return f"{v:04x}" if v is not None else "?"


def pretty_port_state(p: TypecPort) -> str:
    if not p.partner.present:
        if p.cable.present:
            return "cable plugged in, nothing on the other end"
        return "empty"
    bits = []
    kind = p.partner.kind
    if any(a.svid == 0xFF01 and a.active for a in p.partner.altmodes):
        bits.append("display (DisplayPort)")
    elif kind:
        bits.append(kind)
    else:
        bits.append("device attached")
    if p.power.online:
        bits.append(f"charging {p.power.watts:g} W" if p.power.watts else "charging")
    elif p.power_role == "source":
        bits.append("we supply power")
    if p.usb_devices:
        fastest = max(d.speed_mbps for d in p.usb_devices)
        bits.append(f"USB {speed_text(fastest)}")
    return ", ".join(bits)


def basename(path: str) -> str:
    return os.path.basename(path.rstrip("/"))
