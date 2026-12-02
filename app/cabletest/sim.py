"""Simulated hardware for development and tests: a fake /sys + /dev tree for a
few real-world setups, fake USB pings, a fake iperf3 and a fake peer PC, and a
fault injector that makes the "cable" glitch."""
from __future__ import annotations

import json
import os
import random
import shutil
import socket
import tempfile
import threading
import time

from . import peer, usbio
from .sysfs import CmdResult, Runner

DP_AUX_SIZE = 0x2400
DIP_UNTIL = 0.0          # the fake iperf3 reports a throughput dip until this time


def edid_block(mfg: str, product: int, name: str, w: int = 1920, h: int = 1080) -> bytes:
    b = bytearray(128)
    b[0:8] = bytes([0, 255, 255, 255, 255, 255, 255, 0])
    v = ((ord(mfg[0]) - 64) << 10) | ((ord(mfg[1]) - 64) << 5) | (ord(mfg[2]) - 64)
    b[8], b[9] = v >> 8, v & 0xFF
    b[10], b[11] = product & 0xFF, product >> 8
    b[17], b[18], b[19] = 30, 1, 4
    pclk = 14850                                # 148.5 MHz, 1080p60 timing
    hb, vb = 280, 45
    d = bytearray(18)
    d[0], d[1] = pclk & 0xFF, pclk >> 8
    d[2], d[3], d[4] = w & 0xFF, hb & 0xFF, ((w >> 8) << 4) | (hb >> 8)
    d[5], d[6], d[7] = h & 0xFF, vb & 0xFF, ((h >> 8) << 4) | (vb >> 8)
    b[54:72] = d
    nm = bytearray(18)
    nm[3] = 0xFC
    txt = name.encode()[:13]
    nm[5:5 + len(txt)] = txt
    if len(txt) < 13:
        nm[5 + len(txt)] = 0x0A
        for i in range(5 + len(txt) + 1, 18):
            nm[i] = 0x20
    b[72:90] = nm
    for off in (90, 108):
        b[off + 3] = 0x10
    b[127] = (-sum(b[:127])) & 0xFF
    return bytes(b)


def dpcd_image(max_rate=0x1E, max_lanes=4, lanes=2, rate=0x1E, branch=b"SYNAS") -> bytearray:
    m = bytearray(DP_AUX_SIZE)
    m[0x000] = 0x14
    m[0x001] = max_rate
    m[0x002] = 0xC0 | max_lanes
    m[0x003] = 0x81
    m[0x00E] = 0x80
    m[0x2200:0x2210] = m[0x000:0x010]
    m[0x2200 + 0x0E] = 0
    m[0x100] = rate
    m[0x101] = 0x80 | lanes
    m[0x108] = 0x01
    set_lanes(m, lanes, True)
    for i in range(4):
        m[0x210 + 2 * i], m[0x211 + 2 * i] = 0x00, 0x80     # count 0, valid
    m[0x500:0x503] = bytes([0x90, 0xCC, 0x24])
    m[0x503:0x503 + len(branch)] = branch
    m[0x509], m[0x50A], m[0x50B] = 0x10, 5, 2
    return m


def set_lanes(m: bytearray, lanes: int, good: bool, bad_lane: int | None = None):
    nib = [0x7 if (i < lanes and good and i != bad_lane) else (0x1 if i < lanes else 0) for i in range(4)]
    m[0x202] = nib[0] | (nib[1] << 4)
    m[0x203] = nib[2] | (nib[3] << 4)
    m[0x204] = 0x01 if good and bad_lane is None else 0x00
    m[0x205] = 0x01


class Tree:
    """Builds the fake root."""

    def __init__(self, root: str):
        self.root = root

    def p(self, path: str) -> str:
        return os.path.join(self.root, path.lstrip("/"))

    def file(self, path: str, content="", mode: str = "w"):
        full = self.p(path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb" if isinstance(content, (bytes, bytearray)) else "w") as f:
            f.write(content if isinstance(content, (bytes, bytearray)) else f"{content}\n" if content != "" else "")

    def attrs(self, path: str, **kv):
        for k, v in kv.items():
            self.file(f"{path}/{k}", v)

    def dir(self, path: str):
        os.makedirs(self.p(path), exist_ok=True)

    def link(self, path: str, target: str):
        full = self.p(path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if os.path.lexists(full):
            os.remove(full)
        os.symlink(self.p(target), full)

    def rm(self, path: str):
        full = self.p(path)
        if os.path.islink(full) or os.path.isfile(full):
            os.remove(full)
        elif os.path.isdir(full):
            shutil.rmtree(full)


PCI_TCSS = "/sys/devices/pci0000:00/0000:00:0d.0"
PCI_PCH = "/sys/devices/pci0000:00/0000:00:14.0"


class Sim:
    def __init__(self, scenario: str, root: str | None = None):
        self.scenario = scenario
        self.root = root or tempfile.mkdtemp(prefix=f"cabletest-sim-{scenario}-")
        self.t = Tree(self.root)
        self.usb: dict[str, dict] = {}       # name -> attrs, for drop/return
        self.devnum = 10
        self.aux: dict[str, bytearray] = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.log: list[str] = []
        self.build()

    # ----------------------------------------------------------- building
    def build(self):
        t = self.t
        t.attrs("/sys/class/dmi/id", sys_vendor="Dell Inc.", product_name="Latitude 7450",
                product_serial="SIMTAG1")
        t.file("/dev/kmsg", "")
        t.dir("/stick")                  # the boot stick (results go here); remove it to "unplug"
        t.dir("/sys/class/typec")
        t.dir("/sys/bus/usb/devices")
        t.dir("/sys/class/drm")
        t.dir("/sys/class/net")
        t.dir("/sys/bus/thunderbolt/devices")
        for bus, pci in ((1, PCI_PCH), (2, PCI_PCH), (3, PCI_TCSS), (4, PCI_TCSS)):
            t.dir(f"{pci}/usb{bus}")
            t.link(f"/sys/bus/usb/devices/usb{bus}", f"{pci}/usb{bus}")
        # internal stuff that must never be blamed on the cable
        self.add_usb("1-6", 0x0C45, 0x6A1B, 480, "Integrated_Webcam_FHD", fixed=True)
        self.add_usb("1-10", 0x8087, 0x0036, 12, "Bluetooth", fixed=True)
        t.attrs("/sys/class/power_supply/BAT0", type="Battery", status="Charging", capacity=80)
        t.attrs("/sys/class/power_supply/AC", type="Mains", online=0)
        self.add_drm("card1-eDP-1", "connected", edid_block("SHP", 0x1523, "LQ140M1JW49"), aux=0,
                     aux_name="AUX A/DDI A/PHY A")
        for i in (1, 2):
            self.add_drm(f"card1-DP-{i}", "disconnected", None, aux=i,
                         aux_name=f"AUX USBC{i}/DDI TC{i}/PHY TC{i}", typec=f"port{i - 1}")
        self.ucsi = "/sys/devices/platform/USBC000:00"
        t.dir(self.ucsi)
        for i in (0, 1):
            self.add_port(i)
        if self.scenario == "tbdock" or self.scenario == "pc2pc":
            self.add_router()
        getattr(self, f"scn_{self.scenario.replace('-', '_')}", lambda: None)()

    def add_port(self, i: int):
        t = self.t
        base = f"/sys/class/typec/port{i}"
        t.attrs(base, data_role="[host] device", power_role="[source] sink", orientation="unknown",
                power_operation_mode="default")
        t.link(f"{base}/device", self.ucsi)
        t.attrs(f"{base}/physical_location", panel="left" if i < 2 else "right",
                horizontal_position=["right", "left"][i % 2], dock="no")
        psy = f"/sys/class/power_supply/ucsi-source-psy-USBC000:00{i + 1}"
        t.attrs(psy, type="USB", online=0, voltage_now=5000000, current_now=0, voltage_max=5000000,
                current_max=3000000, usb_type="[C] PD PD_PPS")
        t.link(f"{psy}/device", self.ucsi)

    def add_router(self, domain: int = 0, uuid: str = "10000000-0000-0000-0000-00000000aaaa",
                   ports=((1, "port0"), (3, "port1"))):
        t = self.t
        t.attrs(f"/sys/bus/thunderbolt/devices/domain{domain}", security="user",
                uevent="DEVTYPE=thunderbolt_domain")
        base = f"/sys/bus/thunderbolt/devices/{domain}-0"
        t.attrs(base, generation=4, unique_id=uuid, vendor_name="Intel",
                device_name="Meteor Lake", nvm_version="0.0", uevent="DEVTYPE=thunderbolt_domain_router")
        for n, port in ports:
            t.attrs(f"{base}/usb4_port{n}", link="none")
            t.link(f"{base}/usb4_port{n}/connector", f"/sys/class/typec/{port}")

    def xdomain(self, name: str, remote_uuid: str, lanes: int, netif: str):
        """Another host on the far end of a Thunderbolt/USB4 link (here: this PC itself)."""
        xd = f"/sys/bus/thunderbolt/devices/{name}"
        self.t.attrs(xd, uevent="DEVTYPE=thunderbolt_xdomain", unique_id=remote_uuid, vendor_name="Dell Inc.",
                     device_name="Latitude 7450", rx_speed="20.0 Gb/s", tx_speed="20.0 Gb/s",
                     rx_lanes=lanes, tx_lanes=lanes)
        self.t.attrs(f"{xd}/{name}.0", key="network")
        self.netif(netif, driver="thunderbolt-net", carrier=1, dev_path=f"{xd}/{name}.0")

    def add_usb(self, name, vid, pid, speed, product, manufacturer="", hub=False, fixed=False, bus=None):
        bus = bus or int(name.split("-")[0])
        self.devnum += 1
        a = dict(idVendor=f"{vid:04x}", idProduct=f"{pid:04x}", speed=f"{speed:g}", product=product,
                 manufacturer=manufacturer, busnum=bus, devnum=self.devnum, bDeviceClass="09" if hub else "00",
                 removable="fixed" if fixed else "removable")
        self.usb[name] = a
        self._write_usb(name)

    def _write_usb(self, name):
        a = self.usb[name]
        self.t.attrs(f"/sys/bus/usb/devices/{name}", **a)
        self.t.file(f"/dev/bus/usb/{int(a['busnum']):03d}/{int(a['devnum']):03d}", "")

    def add_drm(self, name, status, edid, aux=None, aux_name="", typec=None):
        t = self.t
        base = f"/sys/class/drm/{name}"
        t.attrs(base, status=status, enabled="enabled" if status == "connected" else "disabled",
                modes="1920x1080\n1280x720" if status == "connected" else "", connector_id=100 + len(os.listdir(t.p("/sys/class/drm"))))
        t.file(f"{base}/edid", edid or b"")
        if aux is not None:
            t.attrs(f"{base}/drm_dp_aux{aux}", name=aux_name)
            img = dpcd_image(lanes=0) if status != "connected" else dpcd_image(lanes=4)
            if "eDP" in name:
                img = dpcd_image(lanes=4)
            self.aux[f"/dev/drm_dp_aux{aux}"] = img
            t.file(f"/dev/drm_dp_aux{aux}", bytes(img))
        if typec:
            t.link(f"{base}/typec_connector", f"/sys/class/typec/{typec}")

    def write_aux(self, node: str):
        with open(self.t.p(node), "r+b") as f:
            f.write(bytes(self.aux[node]))

    def partner(self, port: int, vid: int, kind_bits: int, dp_pin: str | None, hpd: str = "yes",
                pd_rev="3.0", cable_vdo: int | None = None):
        t = self.t
        base = f"/sys/class/typec/port{port}-partner"
        t.attrs(base, supports_usb_power_delivery="yes", usb_power_delivery_revision=pd_rev,
                accessory_mode="none")
        t.attrs(f"{base}/identity", id_header=f"0x{(kind_bits | vid):08x}", product="0x00000000", cert_stat="0x0")
        if dp_pin:
            am = f"{base}/port{port}-partner.0"
            t.attrs(am, svid="ff01", vdo="0x001c0045", active="yes")
            opts = " ".join(f"[{x}]" if x == dp_pin else x for x in ("C", "D", "E"))
            t.attrs(f"{am}/displayport", pin_assignment=opts, configuration="source [sink]", hpd=hpd)
        t.attrs(f"/sys/class/typec/port{port}", orientation="reverse", data_role="[host] device")
        if cable_vdo is not None:
            cb = f"/sys/class/typec/port{port}-cable"
            t.attrs(cb, type="passive", usb_power_delivery_revision="3.0", plug_type="type-c")
            t.attrs(f"{cb}/identity", id_header=f"0x{(3 << 27) | 0x2E1A:08x}", product="0x00000000",
                    product_type_vdo1=f"0x{cable_vdo:08x}", product_type_vdo2="0x0")

    def power_in(self, port: int, volts: float, amps: float):
        psy = f"/sys/class/power_supply/ucsi-source-psy-USBC000:00{port + 1}"
        self.t.attrs(psy, online=1, voltage_now=int(volts * 1e6), current_now=int(amps * 1e6),
                     voltage_max=int(volts * 1e6), current_max=int(amps * 1e6), usb_type="C [PD] PD_PPS")
        self.t.attrs(f"/sys/class/typec/port{port}", power_role="source [sink]")
        self.t.attrs("/sys/class/power_supply/AC", online=1)

    def netif(self, name, usb_dev=None, driver="r8152", carrier=0, dev_path=None):
        t = self.t
        base = f"/sys/class/net/{name}"
        if dev_path is None:
            dev_path = f"/sys/bus/usb/devices/{usb_dev}/{usb_dev}:1.0"
        t.dir(dev_path)
        t.dir(f"/sys/bus/drivers/{driver}")
        t.link(f"{dev_path}/driver", f"/sys/bus/drivers/{driver}")
        t.attrs(base, carrier=carrier, operstate="up" if carrier else "down", ifindex=7, flags="0x1003",
                address="aa:bb:cc:00:11:22", carrier_changes=0, speed=1000 if carrier else -1)
        for c in ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets", "rx_errors", "tx_errors", "rx_crc_errors",
                  "rx_over_errors", "rx_length_errors", "rx_missed_errors", "rx_dropped", "tx_dropped"):
            t.file(f"{base}/statistics/{c}", 0)
        t.link(f"{base}/device", dev_path)

    # ---------------------------------------------------------- scenarios
    def scn_wd19(self):
        # Dell WD19 on port 1, as seen on a Latitude 7450: USB 3 half on the
        # Type-C xHCI (bus 3), USB 2.0 half on the PCH xHCI (bus 1), MST monitors.
        self.partner(1, 0x413C, (1 << 27) | (1 << 23) | (1 << 30), "D",
                     cable_vdo=(2 << 0) | (2 << 5) | (0 << 9) | (1 << 13))
        self.power_in(1, 20.0, 4.5)
        self.t.dir("/sys/class/typec/port1/usb3-port1")
        self.t.dir("/sys/class/typec/port1/usb1-port3")
        self.add_usb("3-1", 0x0BDA, 0x0487, 10000, "Dell dock", "Dell Inc.", hub=True)
        self.add_usb("3-1.1", 0x0BDA, 0x0413, 5000, "Dell dock", "Dell Inc.", hub=True)
        self.add_usb("3-1.1.2", 0x0BDA, 0x8153, 5000, "USB 10/100/1000 LAN", "Realtek")
        self.add_usb("1-3", 0x0BDA, 0x5487, 480, "Dell dock", "Dell Inc.", hub=True)
        self.add_usb("1-3.1", 0x0BDA, 0x5413, 480, "Dell dock", "Dell Inc.", hub=True)
        self.add_usb("1-3.1.1", 0x0BDA, 0x402E, 480, "USB Audio", "Generic")
        self.add_usb("1-3.3", 0x413C, 0xB06E, 480, "Dell dock", "Dell Inc.")
        self.add_usb("1-3.4", 0x413C, 0xB06F, 480, "Dell dock", "Dell Inc.")
        self.netif("enx001122", "3-1.1.2", carrier=0)
        img = self.aux["/dev/drm_dp_aux2"]
        img[:] = dpcd_image(max_rate=0x1E, max_lanes=4, lanes=2, rate=0x1E)
        self.write_aux("/dev/drm_dp_aux2")
        self.add_drm("card1-DP-5", "connected", edid_block("ACR", 0x032E, "V246HL"))
        self.add_drm("card1-DP-6", "connected", edid_block("GSM", 0x76F6, "LG ULTRAWIDE", 2560, 1080))

    def scn_wd15(self):
        self.partner(1, 0x413C, (1 << 27) | (1 << 30), "D")
        self.power_in(1, 20.0, 3.25)
        self.t.dir("/sys/class/typec/port1/usb3-port1")
        self.t.dir("/sys/class/typec/port1/usb1-port3")
        self.add_usb("3-1", 0x0BDA, 0x0411, 5000, "4-Port USB 3.0 Hub", "Generic", hub=True)
        self.add_usb("3-1.2", 0x0BDA, 0x8153, 5000, "USB 10/100/1000 LAN", "Realtek")
        self.add_usb("1-3", 0x0BDA, 0x5411, 480, "4-Port USB 2.0 Hub", "Generic", hub=True)
        self.add_usb("1-3.1", 0x0BDA, 0x4014, 480, "Dell USB Audio", "Generic")
        self.netif("enx001122", "3-1.2", carrier=1)
        img = self.aux["/dev/drm_dp_aux2"]
        img[:] = dpcd_image(max_rate=0x14, max_lanes=4, lanes=2, rate=0x14)
        self.write_aux("/dev/drm_dp_aux2")
        self.add_drm("card1-DP-5", "connected", edid_block("DEL", 0xA0C4, "DELL P2419H"))

    def scn_panel(self):
        self.partner(0, 0x2575, (5 << 27) | (1 << 30), "C", cable_vdo=(3 << 0) | (2 << 5) | (1 << 13))
        self.power_in(0, 20.0, 3.25)
        self.t.dir("/sys/class/typec/port0/usb1-port1")
        self.add_usb("1-1", 0x05E3, 0x0610, 480, "USB2.1 Hub", "GenesysLogic", hub=True)
        self.add_usb("1-1.2", 0x2575, 0x0402, 12, "ActivPanel Touch", "Promethean")
        img = self.aux["/dev/drm_dp_aux1"]
        img[:] = dpcd_image(max_rate=0x14, max_lanes=4, lanes=4, rate=0x14, branch=b"PRWDP")
        self.write_aux("/dev/drm_dp_aux1")
        self.t.attrs("/sys/class/drm/card1-DP-1", status="connected", enabled="enabled",
                     modes="3840x2160\n1920x1080")
        self.t.file("/sys/class/drm/card1-DP-1/edid", edid_block("PRW", 0x0001, "ActivPanel", 3840, 2160))

    def scn_pc2pc(self):
        t = self.t
        self.partner(0, 0x8087, (2 << 23) | (1 << 31), None)
        t.attrs("/sys/bus/thunderbolt/devices/0-0/usb4_port1", link="usb4")
        xd = "/sys/bus/thunderbolt/devices/0-1"
        t.attrs(xd, uevent="DEVTYPE=thunderbolt_xdomain", unique_id="20000000-0000-0000-0000-00000000bbbb",
                vendor_name="Dell Inc.", device_name="Latitude 5450", rx_speed="20.0 Gb/s", tx_speed="20.0 Gb/s",
                rx_lanes=2, tx_lanes=2)
        t.attrs(f"{xd}/0-1.0", key="network")
        self.netif("thunderbolt0", driver="thunderbolt-net", carrier=1, dev_path=f"{xd}/0-1.0")

    def scn_loop(self):
        # A cable from port 0 (controller 0) to port 2 (controller 1), as on
        # Meteor Lake, whose two Thunderbolt controllers each own ports.
        a, c = "10000000-0000-0000-0000-00000000aaaa", "10000000-0000-0000-0000-00000000cccc"
        self.add_port(2)
        self.add_router(0, a, ((1, "port0"), (3, "port1")))
        self.add_router(1, c, ((1, "port2"),))
        host = (2 << 23) | (1 << 31)
        self.partner(0, 0x8087, host, None, cable_vdo=(3 << 0) | (2 << 5) | (1 << 13))
        self.partner(2, 0x8087, host, None)
        self.t.attrs("/sys/bus/thunderbolt/devices/0-0/usb4_port1", link="usb4")
        self.t.attrs("/sys/bus/thunderbolt/devices/1-0/usb4_port1", link="usb4")
        self.xdomain("0-1", c, 2, "thunderbolt0")
        self.xdomain("1-1", a, 2, "thunderbolt1")

    def scn_loop_same(self):
        # Both ends on one controller: the kernel keeps the link on one lane.
        a = "10000000-0000-0000-0000-00000000aaaa"
        self.add_router(0, a)
        host = (2 << 23) | (1 << 31)
        self.partner(0, 0x8087, host, None)
        self.partner(1, 0x8087, host, None)
        for n in (1, 3):
            self.t.attrs(f"/sys/bus/thunderbolt/devices/0-0/usb4_port{n}", link="usb4")
        self.xdomain("0-1", a, 1, "thunderbolt0")
        self.xdomain("0-3", a, 1, "thunderbolt1")

    def scn_chromebook(self):
        # A Chromebook on port 1, powering this PC at 5 V like Chrome EC sources do.
        self.partner(1, 0x18D1, (2 << 23) | (1 << 31), None, cable_vdo=(1 << 0) | (1 << 5) | (1 << 13))
        self.power_in(1, 5.0, 3.0)

    def scn_tbdock(self):
        t = self.t
        self.partner(1, 0x413C, (1 << 27) | (1 << 30), None)
        self.power_in(1, 20.0, 6.5)
        t.attrs("/sys/bus/thunderbolt/devices/0-0/usb4_port3", link="tbt")
        d = "/sys/bus/thunderbolt/devices/0-3"
        t.attrs(d, uevent="DEVTYPE=thunderbolt_device", vendor_name="Dell", device_name="WD19TB Thunderbolt Dock",
                generation=3, rx_speed="20.0 Gb/s", tx_speed="20.0 Gb/s", rx_lanes=2, tx_lanes=2, authorized=1)
        pci = "/sys/devices/pci0000:00/0000:00:07.0/0000:20:00.0/0000:21:02.0/0000:22:00.0"
        t.attrs(pci, removable="removable")
        for bus in (5, 6):
            t.dir(f"{pci}/usb{bus}")
            t.link(f"/sys/bus/usb/devices/usb{bus}", f"{pci}/usb{bus}")
        self.add_usb("6-1", 0x0BDA, 0x0487, 10000, "Dell dock", "Dell Inc.", hub=True, bus=6)
        self.add_usb("6-1.2", 0x0BDA, 0x8153, 5000, "USB 10/100/1000 LAN", "Realtek", bus=6)
        self.add_usb("5-1", 0x0BDA, 0x5487, 480, "Dell dock", "Dell Inc.", hub=True, bus=5)
        self.add_usb("5-1.3", 0x413C, 0xB06E, 480, "Dell dock", "Dell Inc.", bus=5)
        self.netif("enx001122", "6-1.2", carrier=1)
        img = self.aux["/dev/drm_dp_aux2"]
        img[:] = dpcd_image(max_rate=0x1E, max_lanes=4, lanes=4, rate=0x1E)
        self.write_aux("/dev/drm_dp_aux2")
        self.add_drm("card1-DP-5", "connected", edid_block("DEL", 0x4128, "DELL U2720Q", 3840, 2160))

    def scn_empty(self):
        pass

    # ----------------------------------------------------------- faults
    def kmsg(self, text: str, prio: int = 3):
        ts = int(time.monotonic() * 1e6)
        with open(self.t.p("/dev/kmsg"), "a") as f:
            f.write(f"{prio},{len(self.log)},{ts},-;{text}\n")
        self.log.append(text)

    def drop_usb(self, names: list[str]):
        for n in names:
            a = self.usb.get(n)
            if a:
                self.t.rm(f"/sys/bus/usb/devices/{n}")
                self.t.rm(f"/dev/bus/usb/{int(a['busnum']):03d}/{int(a['devnum']):03d}")

    def return_usb(self, names: list[str]):
        for n in names:
            a = self.usb.get(n)
            if a:
                self.devnum += 1
                a["devnum"] = self.devnum
                self._write_usb(n)

    def fail_pings(self, name: str, secs: float):
        a = self.usb.get(name)
        if a:
            node = self.t.p(f"/dev/bus/usb/{int(a['busnum']):03d}/{int(a['devnum']):03d}")
            with open(node + ".fail", "w") as f:
                f.write(str(time.monotonic() + secs))

    def aux_node(self) -> str | None:
        for node, img in self.aux.items():
            if img[0x101] & 0x1F and node != "/dev/drm_dp_aux0":
                return node
        return None

    def symbol_errors(self, lane: int, n: int):
        node = self.aux_node()
        if not node:
            return
        img = self.aux[node]
        cur = img[0x210 + 2 * lane] | ((img[0x211 + 2 * lane] & 0x7F) << 8)
        cur = min(cur + n, 0x7FFF)
        img[0x210 + 2 * lane], img[0x211 + 2 * lane] = cur & 0xFF, 0x80 | (cur >> 8)
        self.write_aux(node)

    def lane_glitch(self, lane: int, secs: float):
        node = self.aux_node()
        if not node:
            return
        img = self.aux[node]
        n = img[0x101] & 0x1F
        set_lanes(img, n, True, bad_lane=lane)
        self.write_aux(node)
        time.sleep(secs)
        set_lanes(img, n, True)
        self.write_aux(node)

    def power_blip(self, port: int, secs: float):
        psy = f"/sys/class/power_supply/ucsi-source-psy-USBC000:00{port + 1}"
        self.t.attrs(psy, online=0)
        self.t.attrs("/sys/class/power_supply/BAT0", status="Discharging")
        time.sleep(secs)
        self.t.attrs(psy, online=1)
        self.t.attrs("/sys/class/power_supply/BAT0", status="Charging")

    def usb3_dropout(self, secs: float):
        names = sorted((n for n, a in self.usb.items() if float(a["speed"]) >= 5000), key=len)
        if not names:
            return
        self.kmsg(f"usb {names[0]}: USB disconnect, device number {self.usb[names[0]]['devnum']}", 6)
        self.drop_usb(names)
        time.sleep(secs)
        self.return_usb(names)
        self.kmsg(f"usb {names[0]}: new SuperSpeed Plus Gen 2x1 USB device number {self.devnum} using xhci_hcd", 6)

    def tb_dir(self) -> str | None:
        base = self.t.p("/sys/bus/thunderbolt/devices")
        for d in sorted(os.listdir(base)) if os.path.isdir(base) else []:
            if not d.endswith("-0") and "-" in d and "." not in d and ":" not in d:
                return f"/sys/bus/thunderbolt/devices/{d}"
        return None

    def tb_lane_drop(self, secs: float):
        d = self.tb_dir()
        if not d:
            return
        self.t.attrs(d, rx_lanes=1, tx_lanes=1)
        self.kmsg("thunderbolt 0-0:1.1: lane bonding failed, link is x1", 4)
        time.sleep(secs)
        self.t.attrs(d, rx_lanes=2, tx_lanes=2)

    def net_dirs(self) -> list[str]:
        """Every interface, also those moved into a (fake) network namespace."""
        out = []
        for net in ["/sys/class/net"] + [f"{FakeRunner.NS_DIR}/{ns}/sys/class/net" for ns in
                                         sorted(os.listdir(self.t.p(FakeRunner.NS_DIR)))
                                         if os.path.isdir(self.t.p(FakeRunner.NS_DIR))]:
            out += [f"{net}/{i}" for i in sorted(os.listdir(self.t.p(net)))] if os.path.isdir(self.t.p(net)) else []
        return out

    def net_errors(self, n: int, ifname: str | None = None):
        for d in self.net_dirs():
            if ifname and os.path.basename(d) != ifname:
                continue
            f = self.t.p(f"{d}/statistics/rx_crc_errors")
            if os.path.exists(f):
                with open(f) as fh:
                    cur = int(fh.read().strip() or 0)
                with open(f, "w") as fh:
                    fh.write(f"{cur + n}\n")
                return

    def partner_blip(self, port: int, secs: float):
        """The other end detaches for a moment (a CC wire losing contact)."""
        base = self.t.p(f"/sys/class/typec/port{port}-partner")
        if not os.path.isdir(base):
            return
        os.rename(base, base + ".gone")
        time.sleep(secs)
        os.rename(base + ".gone", base)

    def tput_dip(self, secs: float):
        global DIP_UNTIL
        DIP_UNTIL = time.monotonic() + secs

    def faults(self) -> tuple[str, ...]:
        if self.scenario in ("pc2pc", "loop", "loop-same"):
            return ("tb_lane", "tput_dip", "net_crc")
        if self.scenario == "tbdock":
            return ("tb_lane", "usb3_dropout", "usb2_errors", "dp_errors", "power")
        if self.scenario == "chromebook":
            return ("power", "cc_drop")
        if self.scenario == "panel":
            return ("usb2_errors", "dp_errors", "dp_lane", "power")
        return ("usb3_dropout", "usb2_errors", "dp_errors", "dp_lane", "power")

    def inject(self, kind: str):
        try:
            if kind == "usb3_dropout":
                self.usb3_dropout(0.35)
            elif kind == "usb2_errors":
                hs = sorted((n for n, a in self.usb.items() if float(a["speed"]) <= 480 and a["removable"] != "fixed"),
                            key=len)
                if hs:
                    self.fail_pings(hs[0], 0.04)
                    self.kmsg(f"usb {hs[0]}: device descriptor read/64, error -71")
            elif kind == "dp_errors":
                self.symbol_errors(random.choice([0, 1]), random.randint(1, 40))
            elif kind == "dp_lane":
                self.lane_glitch(1, 0.06)
            elif kind == "power":
                self.power_blip(1 if self.scenario.startswith(("wd", "tb", "chromebook")) else 0, 0.3)
            elif kind == "tb_lane":
                self.tb_lane_drop(0.25)
            elif kind == "net_crc":
                self.net_errors(random.randint(1, 5))
            elif kind == "tput_dip":
                self.tput_dip(0.4)
            elif kind == "cc_drop":
                self.partner_blip(1, 0.2)
        except OSError as e:            # the test may have torn the tree down
            self.log.append(f"inject {kind}: {e}")

    def auto_inject(self, every: float = 8.0):
        def loop():
            while not self.stop.wait(every * random.uniform(0.6, 1.4)):
                self.inject(random.choice(self.faults()))
        threading.Thread(target=loop, daemon=True, name="sim-inject").start()

    def cleanup(self):
        self.stop.set()
        shutil.rmtree(self.root, ignore_errors=True)


class FakePinger(usbio.UsbPinger):
    """Answers like a healthy device unless the simulator marks it failing or
    removes its /dev node."""

    def ping(self, timeout_ms: int = 250, stall_ms: float = 50.0):
        t0 = time.perf_counter()
        time.sleep(0.0002)
        st = self.stats
        st.sent += 1
        if not os.path.exists(self.node):
            st.failed += 1
            return False, 0.0, usbio.describe_errno(19)
        try:
            with open(self.node + ".fail") as f:
                until = float(f.read() or 0)
            if time.monotonic() < until:
                st.failed += 1
                return False, 1.0, usbio.describe_errno(71)
        except (OSError, ValueError):
            pass
        ms = (time.perf_counter() - t0) * 1000
        st.total_ms += ms
        st.max_ms = max(st.max_ms, ms)
        if self.reference is None:
            self.reference = b"sim"
        return True, ms, ""


# ------------------------------------------------------- fake iperf3 / peer
class FakeProc:
    def __init__(self, args):
        self.args = args
        self.pid = 0
        self.returncode = None
        self._stop = threading.Event()
        mode = "bidir" if "--bidir" in args else ("rev" if "-R" in args else "fwd")
        secs = float(args[args.index("-t") + 1]) if "-t" in args else 10
        interval = float(args[args.index("-i") + 1]) if "-i" in args else 1
        self.lines = self._gen(mode, min(secs, 3600), interval)
        self.stdout = self
        self.stderr = None

    def _gen(self, mode, secs, interval):
        rate = 18.2e9 if mode != "rev" else 17.6e9
        t, total, n = 0.0, 0.0, 0
        while t < min(secs, 2.0 if secs < 3600 else secs) and not self._stop.is_set():
            time.sleep(min(interval, 0.25) / 4)
            bps = rate * random.uniform(0.95, 1.05) * (0.08 if time.monotonic() < DIP_UNTIL else 1)
            d = {"sum": {"start": t, "end": t + interval, "bits_per_second": bps, "omitted": False}}
            if mode == "bidir":
                d["sum_bidir_reverse"] = {"bits_per_second": bps * 0.9}
            yield json.dumps({"event": "interval", "data": d}) + "\n"
            t += interval
            total += bps
            n += 1
        avg = total / max(n, 1)
        end = {"sum_sent": {"bits_per_second": avg, "retransmits": 0, "seconds": t},
               "sum_received": {"bits_per_second": avg * 0.999, "seconds": t}}
        if mode == "bidir":
            end["sum_sent_bidir_reverse"] = {"bits_per_second": avg * 0.9}
            end["sum_received_bidir_reverse"] = {"bits_per_second": avg * 0.899}
        yield json.dumps({"event": "end", "data": end}) + "\n"
        self.returncode = 0

    def __iter__(self):
        return self.lines

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def send_signal(self, sig):
        self._stop.set()

    def kill(self):
        self._stop.set()
        self.returncode = -9

    def terminate(self):
        self.kill()

    def read(self):
        return ""


class FakeRunner(Runner):
    """Records commands. With a Sim it also acts out the "ip" commands that
    move, rename and number network interfaces in the fake /sys, including
    network namespaces (kept under NS_DIR, each with its own sys/class/net)."""

    NS_DIR = "/run/fake-netns"

    def __init__(self, sim: "Sim | None" = None):
        self.calls: list[list[str]] = []
        self.sim = sim
        self.next_pid = 4000

    def run(self, args, timeout=30, input=None):
        self.calls.append(list(args))
        if self.sim and args[:1] == ["ip"]:
            return self._ip(list(args[1:]))
        return CmdResult(0, "", "")

    def _ns_net(self, ns: str) -> str:
        return f"{self.NS_DIR}/{ns}/sys/class/net"

    def _ip(self, a: list[str]) -> CmdResult:
        t = self.sim.t
        ns = None
        if a[:1] == ["-n"]:
            ns, a = a[1], a[2:]
        net = self._ns_net(ns) if ns else "/sys/class/net"
        if a[:2] == ["netns", "add"]:
            t.dir(self._ns_net(a[2]))
        elif a[:2] == ["netns", "del"]:
            src = self._ns_net(a[2])
            if not os.path.isdir(t.p(src)):
                return CmdResult(1, "", f'Cannot remove namespace file "/run/netns/{a[2]}"')
            for i, name in enumerate(sorted(os.listdir(t.p(src)))):
                dst = name if not os.path.lexists(t.p(f"/sys/class/net/{name}")) else f"dev{i}"
                os.rename(t.p(f"{src}/{name}"), t.p(f"/sys/class/net/{dst}"))
            t.rm(f"{self.NS_DIR}/{a[2]}")
        elif a[:3] == ["link", "set", "dev"] and len(a) >= 6:
            dev = a[3]
            if not os.path.isdir(t.p(f"{net}/{dev}")):
                return CmdResult(1, "", f'Cannot find device "{dev}"')
            if a[4] == "netns":
                t.dir(self._ns_net(a[5]))
                os.rename(t.p(f"{net}/{dev}"), t.p(f"{self._ns_net(a[5])}/{dev}"))
            elif a[4] == "name":
                if os.path.lexists(t.p(f"{net}/{a[5]}")):
                    return CmdResult(2, "", "RTNETLINK answers: File exists")
                os.rename(t.p(f"{net}/{dev}"), t.p(f"{net}/{a[5]}"))
        return CmdResult(0, "", "")

    def popen(self, args, **kw):
        self.calls.append(list(args))
        args = list(args)
        ns = None
        if args[:3] == ["ip", "netns", "exec"]:
            ns, args = args[3], args[4:]
        if args and "iperf3" in args[0]:
            proc = FakeProc(["-t", "0"]) if "-s" in args else FakeProc(args)
            self.next_pid += 1
            proc.pid = self.next_pid
            if ns and self.sim:
                # what "ip netns exec" gives the process: the namespace's own /sys
                self.sim.t.link(f"/proc/{proc.pid}/root", f"{self.NS_DIR}/{ns}")
            return proc
        raise OSError(2, "not available in the simulator")


class FakePeer:
    """The other PC's tester, on 127.0.0.1. `hello` overrides fields of its
    answer to a hello, e.g. {"op": "busy"} or the cable it read."""

    def __init__(self, hello: dict | None = None):
        self.msgs: list[dict] = []
        self.hello = hello or {}
        self.server = peer.PeerServer(self.handle, bind="127.0.0.1")

    def handle(self, msg):
        self.msgs.append(msg)
        op = msg.get("op")
        if op == "hello":
            return {"op": "hello", "host": "Dell Inc. Latitude 5450", "serial": "SIMPEER", "generation": 4,
                    "uuid": "20000000-0000-0000-0000-00000000bbbb", "max_lane_gbps": 20,
                    "port_label": "USB-C port 1 (right side)", "cable": "", "cable_present": False,
                    "link": "USB4 Gen 3 x2, 40 Gb/s", "lanes": 2, **self.hello}
        if op == "wiggle_stop":
            return {"op": "ok", "summary": {"incidents": [], "headline": "No hiccups"}}
        return {"op": "ok"}

    def start(self) -> bool:
        return self.server.start()

    def stop(self):
        self.server.stop()


SCENARIOS = ("wd19", "wd15", "tbdock", "pc2pc", "loop", "loop-same", "chromebook", "panel", "empty")


def make(scenario: str, root: str | None = None) -> Sim:
    if not hasattr(Sim, f"scn_{scenario.replace('-', '_')}"):
        raise SystemExit(f"unknown scenario {scenario!r}; try: {' '.join(SCENARIOS)}")
    return Sim(scenario, root)


def free_port(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False
