"""Test flows: work out what is on the other end of the cable, run the quick
test, build the report, and start/stop the wiggle monitor."""
from __future__ import annotations

import os
import platform
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from . import __version__, dp, hw, iperf, kms, monitor, peer, tbt, usbc, usbio, verdict
from .sysfs import Runner, Sys

PROMETHEAN_SVID = 0x0D48


@dataclass
class Options:
    ping_ms: float = 2.0
    stall_ms: float = 25.0
    burst_s: float = 3.0
    iperf_s: int = 8
    iperf_parallel: int = 4
    kernel_events: bool = True
    light_displays: bool = True


@dataclass
class Ctx:
    sysfs: Sys
    runner: Runner
    opts: Options = field(default_factory=Options)
    pinger_factory: object = None
    iperf_bin: str = "iperf3"
    sim: bool = False


# ------------------------------------------------------------- shared state
@dataclass
class Step:
    name: str
    state: str = "run"          # run / ok / warn / fail / skip / info
    detail: str = ""


class Session:
    """State shared between worker threads and the screen."""

    def __init__(self):
        self.lock = threading.RLock()
        self.title = ""
        self.steps: list[Step] = []
        self.status = ""
        self.log: deque[str] = deque(maxlen=400)
        self.live: str = ""            # live number (e.g. throughput) while running

    def reset(self, title: str):
        with self.lock:
            self.title = title
            self.steps = []
            self.status = ""
            self.live = ""

    def step(self, name: str, detail: str = "") -> Step:
        s = Step(name, "run", detail)
        with self.lock:
            self.steps.append(s)
        self.note(f"{name}: {detail}" if detail else name)
        return s

    def done(self, s: Step, state: str, detail: str = ""):
        with self.lock:
            s.state = state
            if detail:
                s.detail = detail
        self.note(f"  -> {state}: {s.detail}")

    def note(self, text: str):
        with self.lock:
            self.log.append(time.strftime("%H:%M:%S ") + text)

    def export_steps(self) -> list[dict]:
        with self.lock:
            return [{"name": s.name, "state": s.state, "detail": s.detail} for s in self.steps]


# ---------------------------------------------------------------- detection
@dataclass
class Detection:
    kind: str           # pc2pc / loop / dock / tbdock / panel / display / device
    title: str
    port: str | None
    reason: str
    signature: tuple

    @property
    def mode_name(self) -> str:
        return {"pc2pc": "PC to PC", "loop": "Loopback", "chromebook": "Chromebook", "dock": "Dock",
                "tbdock": "Thunderbolt dock",
                "panel": "Promethean board", "display": "USB-C display",
                "device": "USB-C device"}.get(self.kind, self.kind)


def _monitor_names(snap: hw.Snapshot) -> tuple:
    return tuple(sorted(c.name for c in snap.connected_monitors()))


def port_label_of(snap: hw.Snapshot, xd: tbt.XDomain | None) -> str:
    """The USB-C port label behind a Thunderbolt/USB4 link."""
    if not xd:
        return ""
    p = snap.port(xd.local_port.typec_port) if xd.local_port else None
    if p:
        return p.label
    return f"Thunderbolt port {xd.local_port.adapter}" if xd.local_port else f"Thunderbolt link {xd.name}"


def loop_pair(snap: hw.Snapshot) -> tuple[tbt.XDomain, tbt.XDomain] | None:
    """The two ends of a loopback cable: each port sees the other one's
    controller as its far end. On one controller both ends name the same
    controller."""
    loops = sorted(snap.loop_xdomains, key=lambda x: (x.domain, x.route))
    if len(loops) < 2:
        return None
    uuid = {r.domain: (r.unique_id or "").lower() for r in snap.routers}
    a = loops[0]
    for b in loops[1:]:
        if (a.remote_uuid or "").lower() == uuid.get(b.domain) and (b.remote_uuid or "").lower() == uuid.get(a.domain):
            return a, b
    return a, loops[1]


def controller_ports(snap: hw.Snapshot) -> list[list[str]]:
    """USB-C port labels per Thunderbolt/USB4 controller, for loopback advice."""
    out = []
    for r in snap.routers:
        labels = []
        for up in r.usb4_ports:
            p = snap.port(up.typec_port)
            labels.append(p.label if p else f"Thunderbolt port {up.adapter}")
        if labels:
            out.append(labels)
    return out


def chromebook_detection(snap: hw.Snapshot, port_name: str | None = None,
                         reason: str = "Google USB-C identity") -> Detection | None:
    """Treat what is on `port_name` (or the first attached USB-C port) as a Chromebook."""
    p = snap.port(port_name) if port_name else next((x for x in snap.ports if x.partner.present), None)
    if not p or not p.partner.present:
        return None
    xd = next((x for x in snap.peer_xdomains if x.local_port and x.local_port.typec_port == p.name), None)
    return Detection("chromebook", "Chromebook" + (" (USB4 link)" if xd else ""), p.name, reason,
                     ("chromebook", p.name, xd.name if xd else None))


def detect(snap: hw.Snapshot, boot_usb: set[str]) -> Detection | None:
    loops = snap.loop_xdomains
    if loops:
        pair = loop_pair(snap)
        a = pair[0] if pair else loops[0]
        port = a.local_port.typec_port if a.local_port else None
        title = (f"Loopback: {port_label_of(snap, pair[0])} to {port_label_of(snap, pair[1])}" if pair
                 else f"Loopback from {port_label_of(snap, a)} (waiting for the other end)")
        return Detection("loop", title, port, "Thunderbolt/USB4 link back into this PC",
                         ("loop",) + tuple(sorted(x.name for x in loops)))
    if snap.peer_xdomains:
        xd = snap.peer_xdomains[0]
        port = xd.local_port.typec_port if xd.local_port else None
        p = snap.port(port)
        if p and p.partner.vid == hw.GOOGLE_VID:
            return chromebook_detection(snap, port)
        who = " ".join(x for x in (xd.vendor, xd.device) if x) or "another PC"
        return Detection("pc2pc", f"PC to PC: {who}", port, f"Thunderbolt/USB4 XDomain {xd.name}",
                         ("pc2pc", xd.name, xd.remote_uuid))
    if snap.tbdevs:
        d = snap.tbdevs[0]
        port = d.local_port.typec_port if d.local_port else None
        devs = [u for u in snap.usb if u.busnum in snap.external_buses]
        return Detection("tbdock", hw.dock_model(snap, snap.port(port), devs), port,
                         f"Thunderbolt device {d.name}",
                         ("tbdock", d.name, tuple(sorted(u.name for u in devs)), _monitor_names(snap)))
    promethean_mon = any(c.edid.is_promethean for c in snap.connected_monitors())
    for p in snap.ports:
        if not p.partner.present:
            continue
        dp_am = p.partner.altmode(0xFF01)
        dp_on = bool(dp_am and (dp_am.active or dp_am.dp_hpd == "yes"))
        devs = p.usb_devices
        ids = {(d.vid, d.pid) for d in devs}
        sig = (p.name, tuple(sorted(d.name for d in devs)), _monitor_names(snap), dp_on)
        if p.partner.vid == hw.GOOGLE_VID:
            return chromebook_detection(snap, p.name)
        if promethean_mon or p.partner.altmode(PROMETHEAN_SVID) or ids & {(v, 0) for v in hw.PROMETHEAN_USB_VIDS} \
                or any(d.vid in hw.PROMETHEAN_USB_VIDS for d in devs):
            return Detection("panel", "Promethean board", p.name, "Promethean display/USB IDs", ("panel",) + sig)
        if p.partner.kind == "host (PC)":
            return Detection("pc2pc", "PC to PC (no Thunderbolt link yet)", p.name, "USB-C partner is a PC",
                             ("pc2pc-wait", p.name))
        hubs = [d for d in devs if d.is_hub]
        if (hubs and dp_on) or ids & hw.WD19_USB or p.partner.vid == hw.DELL_VID:
            return Detection("dock", hw.dock_model(snap, p, devs), p.name, "USB hub + DisplayPort", ("dock",) + sig)
        if dp_on:
            mons = snap.connected_monitors()
            title = mons[0].edid.label() if mons and mons[0].edid.valid else "USB-C display"
            return Detection("display", title, p.name, "DisplayPort alternate mode", ("display",) + sig)
        if devs:
            top = sorted(devs, key=lambda d: d.depth)[0]
            return Detection("device", hw.usb_label(top), p.name, "USB device", ("device",) + sig)
        return Detection("device", "USB-C device", p.name, "USB-C partner", ("device",) + sig)
    # This PC doesn't report the USB-C partner: fall back to what shows up
    if promethean_mon:
        return Detection("panel", "Promethean board", None, "Promethean EDID", ("panel", _monitor_names(snap)))
    known = [d for d in snap.usb if (d.vid, d.pid) in hw.KNOWN_USB and d.name not in boot_usb] or \
        [d for d in snap.usb if (d.vid, d.pid) in hw.WD19_USB]
    if known:
        devs = hw.usb_devices_behind(snap, None, boot_usb)
        return Detection("dock", hw.dock_model(snap, None, devs), None, "dock USB IDs",
                         ("dock", tuple(sorted(d.name for d in devs)), _monitor_names(snap)))
    return None


def build_scope(ctx: Ctx, snap: hw.Snapshot, det: Detection, boot_usb: set[str]) -> hw.Scope:
    port = snap.port(det.port)
    sc = hw.Scope(kind=det.kind, title=det.title, port=det.port)
    devs: list[usbc.UsbDev] = []
    if det.kind == "pc2pc":
        sc.tb_names = [x.name for x in snap.peer_xdomains[:1]]
        sc.netifs = [x.netif for x in snap.peer_xdomains[:1] if x.netif]
    elif det.kind == "loop":
        pair = loop_pair(snap)
        sc.tb_names = [x.name for x in (pair or snap.loop_xdomains)]
        # the far end's interface lives in its own namespace (watched separately)
        sc.netifs = [pair[0].netif] if pair and pair[0].netif else []
    elif det.kind == "chromebook":
        sc.tb_names = [x.name for x in snap.peer_xdomains if x.local_port and x.local_port.typec_port == det.port]
    elif det.kind == "tbdock":
        sc.tb_names = [d.name for d in snap.tbdevs[:1]]
        sc.usb_buses = sorted(snap.external_buses)
        devs = [d for d in snap.usb if d.busnum in snap.external_buses]
    else:
        devs = hw.usb_devices_behind(snap, port, boot_usb)
        sc.usb_roots = hw.top_level(devs)
    sc.pings = hw.pick_pings(devs)
    if det.kind not in ("pc2pc", "loop", "chromebook"):
        sc.auxes = hw.dp_aux_for(ctx.sysfs, snap, port)
        sc.connectors = [c.name for c in snap.connected_monitors()]
        sc.netifs += [n.name for n in snap.netifs.values() if n.usb_dev and sc.covers_usb(n.usb_dev)]
    if port:
        sc.psy = port.power.psy or None
        am = port.partner.altmode(0xFF01)
        sc.pin_assignment = am.dp_pin_assignment if am else None
    return sc


# -------------------------------------------------------------- report bits
def host_info(sysfs: Sys) -> tuple[str, str]:
    return tbt.hostname_hint(sysfs), tbt.serial_hint(sysfs)


def new_report(ctx: Ctx, det: Detection, port: usbc.TypecPort | None) -> dict:
    host, serial = host_info(ctx.sysfs)
    return {"version": __version__, "kind": det.kind, "title": det.title, "started": time.time(),
            "host": host, "serial": serial, "port": det.port,
            "port_label": port.label if port else "", "verdict": "", "headline": "", "lines": [],
            "conductors": [], "notes": [], "throughput": {}, "link": "", "cable": "", "wiggle": None,
            "steps": [], "kernel": platform.release(), "raw": {}}


def cable_line(port: usbc.TypecPort | None) -> str:
    if not port:
        return "no USB-C details from this PC"
    txt = port.cable.summary()
    if port.cable.tbt3:
        txt += f"; {port.cable.tbt3}"
    return txt


def orientation_text(port: usbc.TypecPort | None) -> str:
    if not port or not port.orientation or port.orientation == "unknown":
        return ""
    return {"normal": "plug normal side up", "reverse": "plug flipped"}.get(port.orientation, port.orientation)


def dp_link_facts(ctx: Ctx, aux_node: str, seconds: float, stop: threading.Event | None = None) -> dict:
    """Caps, trained link, lane lock and symbol errors over `seconds`."""
    out: dict = {"ok": False}
    try:
        with dp.Aux(ctx.sysfs, aux_node) as aux:
            caps = aux.caps()
            out["caps"] = caps
            branch = aux.read(0x500, 12)
            if branch and any(branch[:3]):
                out["branch"] = f"OUI {branch[0]:02x}{branch[1]:02x}{branch[2]:02x} " + \
                    bytes(b for b in branch[3:9] if 32 <= b < 127).decode()
                if len(branch) >= 12:
                    out["branch"] += f" hw {branch[9]:x} fw {branch[10]}.{branch[11]}"
            lk = aux.link()
            out["link"] = lk
            out["ok"] = caps.revision not in ("", "0.0")
            n = lk.lanes or 0
            tr = dp.SymbolErrorTracker(n)
            locked_all = [True] * n
            reads = fails = 0
            end = time.monotonic() + seconds
            while time.monotonic() < end and not (stop and stop.is_set()):
                l2 = aux.link()
                reads += 1
                if not l2.lanes_state:
                    fails += 1
                for i in range(min(n, len(l2.lanes_state))):
                    s = l2.lanes_state[i]
                    if not (s.cr and s.eq and s.locked):
                        locked_all[i] = False
                tr.add(aux.symbol_errors())
                time.sleep(0.1)
            out.update(lane_ok=locked_all, symbol_errors=tr.errors() if tr.valid_seen else [],
                       sym_valid=tr.valid_seen, aux_reads=reads, aux_fails=fails)
    except OSError as e:
        out["error"] = e.strerror or str(e)
    return out


def ping_targets(ctx: Ctx, targets: list[hw.PingTarget], seconds: float, stop=None) -> list[usbio.PingStats]:
    stats = [usbio.PingStats(label=t.label) for t in targets]      # same order as targets
    threads = []
    factory = ctx.pinger_factory or usbio.UsbPinger

    def one(t: hw.PingTarget, s: usbio.PingStats):
        base = f"{usbc.USBDEV}/{t.name}"
        bus, dev = ctx.sysfs.read_int(f"{base}/busnum"), ctx.sysfs.read_int(f"{base}/devnum")
        if not bus or not dev:
            s.sent, s.failed, s.last_error = 1, 1, "device gone"
            return
        try:
            p = factory(ctx.sysfs.p(f"/dev/bus/usb/{bus:03d}/{dev:03d}"), t.label, s, None)
        except OSError as e:
            s.sent, s.failed, s.last_error = 1, 1, usbio.describe_errno(e.errno)
            return
        end = time.monotonic() + seconds
        try:
            while time.monotonic() < end and not (stop and stop.is_set()):
                ok, _, err = p.ping(timeout_ms=250, stall_ms=ctx.opts.stall_ms)
                if not ok and "gone" in err:
                    break
                time.sleep(ctx.opts.ping_ms / 1000)
        finally:
            p.close()
    for t, s in zip(targets, stats):
        th = threading.Thread(target=one, args=(t, s), daemon=True)
        th.start()
        threads.append(th)
    for th in threads:
        th.join()
    return stats


# --------------------------------------------------------- peripheral flow
def run_peripheral(ctx: Ctx, sess: Session, snap: hw.Snapshot, det: Detection, boot_usb: set[str],
                   stop: threading.Event | None = None) -> dict:
    port = snap.port(det.port)
    rep = new_report(ctx, det, port)
    sc = build_scope(ctx, snap, det, boot_usb)
    f = verdict.PeripheralFacts(typec_known=bool(snap.ports))
    lines: list[tuple[str, str]] = []
    notes: list[str] = rep["notes"]
    warnings: list[str] = []

    # 1. connection and cable
    st = sess.step("USB-C connection")
    if port:
        f.partner = port.partner.present
        bits = [port.label]
        o = orientation_text(port)
        if o:
            bits.append(o)
        if port.partner.pd_revision:
            bits.append(f"USB PD {port.partner.pd_revision}")
        sess.done(st, "ok" if f.partner else "fail", ", ".join(bits))
        lines.append(("Port", ", ".join(bits)))
    elif det.kind == "tbdock":
        sess.done(st, "ok", "Thunderbolt link")
    else:
        sess.done(st, "info", "this PC doesn't report USB-C port details")
    rep["cable"] = cable_line(port)
    lines.append(("Cable", rep["cable"]))
    if port:
        f.emarker = port.cable.summary()
        f.emarker_present = port.cable.present and port.cable.speed_code is not None
        f.emarker_current_a = port.cable.current_a

    # 2. Thunderbolt dock link
    if det.kind == "tbdock" and snap.tbdevs:
        d = snap.tbdevs[0]
        st = sess.step("Thunderbolt link")
        f.tb_lanes = d.link.lanes
        f.tb_text = d.link.protocol()
        rep["link"] = f.tb_text
        lines.append(("Link", f"{f.tb_text} to {d.vendor} {d.device}".strip()))
        sess.done(st, "ok" if d.link.lanes >= 2 else "warn", f.tb_text)
        if d.authorized == "0":
            level = tbt.security_of(snap.routers, d.name)
            why = (f"this PC's BIOS blocks PCIe over Thunderbolt (security level {level})"
                   if level in tbt.NO_PCIE else "the PC did not approve the dock")
            lines.append(("PCIe", f"off: {why}"))
            notes.append(f"Thunderbolt PCIe is off ({why}), so anything the dock connects over PCIe "
                         "(a Thunderbolt 3 dock's USB ports and Ethernet) is missing. That is a setting, "
                         "not the cable.")

    # 3. power
    st = sess.step("Power")
    if port and port.power.online:
        f.power_in_w = port.power.watts
        f.power_in_a = port.power.amps
        f.power_text = port.power.summary()
        sess.done(st, "ok", f.power_text)
        lines.append(("Power", f"{f.power_text} into this PC"))
    elif port and port.power_role == "source" and port.partner.present:
        f.we_source = True
        sess.done(st, "info", "this PC supplies power")
        lines.append(("Power", "this PC supplies power to the other end"))
    elif snap.ac_online and det.kind in ("dock", "tbdock", "panel"):
        sess.done(st, "info", "on AC power (can't tell which port)")
        lines.append(("Power", "this PC is on AC power (port not reported)"))
    else:
        sess.done(st, "skip", "no power through the cable")
        lines.append(("Power", "no power flowing through the cable"))

    # 4. USB devices behind the cable
    devs = [d for d in snap.usb if sc.covers_usb(d.name)]
    st = sess.step("USB devices")
    ss = sorted([d for d in devs if d.speed_mbps >= 5000], key=lambda d: (d.depth, -d.speed_mbps))
    hs = sorted([d for d in devs if 0 < d.speed_mbps <= 480], key=lambda d: (d.depth, -d.speed_mbps))
    pin = sc.pin_assignment
    if ss:
        f.usb3_mbps = max(d.speed_mbps for d in ss)
        f.usb3_label = hw.usb_label(ss[0])
    if hs:
        f.usb2_mbps = max(d.speed_mbps for d in hs)
        f.usb2_label = hw.usb_label(hs[0])
    # Docks only: USB-C monitors and boards often run 4 DP lanes with USB 2.0
    # alone, and not every PC reports the pin assignment that would show it.
    f.usb3_expected = bool(det.kind == "dock" and hs and not ss and pin not in ("C", "E")
                           and any((d.vid, d.pid) in hw.WD19_USB or (d.vid, d.pid) in hw.USB3_HUB_PAIRS
                                   for d in devs))
    f.usb2_expected = bool(ss and not hs and det.kind != "tbdock")
    f.captive_cable = det.kind in ("dock", "tbdock")
    if devs:
        top = ", ".join(f"{hw.usb_label(d)} {usbc.speed_text(d.speed_mbps)}" for d in (ss[:1] + hs[:1]))
        sess.done(st, "ok" if (ss or hs) else "warn", f"{len(devs)} devices; {top}")
        lines.append(("USB", f"{len(devs)} devices behind the cable"))
        if ss:
            lines.append(("USB 3", f"{f.usb3_label} at {usbc.speed_text(f.usb3_mbps)}"))
        if hs:
            lines.append(("USB 2.0", f"{f.usb2_label} at {usbc.speed_text(f.usb2_mbps)}"))
        if pin in ("C", "E") and not ss:
            notes.append("The dock/display uses all 4 high-speed lanes for video (pin assignment "
                         f"{pin}), so its USB runs at USB 2.0 speed. That is normal for high-resolution setups.")
    else:
        sess.done(st, "skip", "none")
    if det.kind == "panel":
        touch = hw.touch_devices(ctx.sysfs, devs)
        if touch:
            lines.append(("Touch", ", ".join(f"{hw.usb_label(d)} at {usbc.speed_text(d.speed_mbps)}"
                                             for d in touch)))
        elif devs:
            warnings.append("USB came through, but no touch controller showed up. Check which input "
                            "the panel sends touch to.")
        else:
            warnings.append("No USB devices came through from the panel, so touch won't work over this "
                            "cable: the USB 2.0 pair (D+/D-) may be broken, or the panel sends touch to "
                            "another input.")

    # 5. display
    dp_am = port.partner.altmode(0xFF01) if port else None
    f.dp_altmode = bool(dp_am and (dp_am.active or dp_am.dp_hpd == "yes")) or bool(sc.auxes)
    f.dp_pin = pin
    mons = [c for c in snap.connected_monitors() if c.name in sc.connectors]
    f.monitors = len(mons)
    burst_stop = threading.Event()
    dp_out: dict = {}
    dp_thread = None
    stress = None
    if sc.auxes:
        st_dp = sess.step("DisplayPort link", sc.auxes[0].label)
        # Make sure the link is lit; the console usually already drives it
        probe = dp_link_facts(ctx, sc.auxes[0].node, 0)
        lk = probe.get("link")
        if (not lk or not lk.lanes) and ctx.opts.light_displays and mons and not ctx.sim:
            try:
                c = mons[0]
                stress = kms.DisplayStress(f"/dev/dri/{c.card}", c.ctype, c.type_id, sess.note)
                stress.__enter__()
                time.sleep(1.0)
            except (kms.KmsError, OSError) as e:
                sess.note(f"could not light {mons[0].conn}: {e}")
                stress = None

        def dp_job():
            dp_out.update(dp_link_facts(ctx, sc.auxes[0].node, ctx.opts.burst_s, burst_stop))
        dp_thread = threading.Thread(target=dp_job, daemon=True)
        dp_thread.start()
    # 6. USB pings while the display is sampled
    pstats: list[usbio.PingStats] = []
    if sc.pings:
        st_p = sess.step("USB ping", ", ".join(t.label for t in sc.pings))
        pstats = ping_targets(ctx, sc.pings, ctx.opts.burst_s, stop)
        f.ping_sent = sum(p.sent for p in pstats)
        f.ping_failed = sum(p.failed for p in pstats)
        for t, p in zip(sc.pings, pstats):
            if t.role == "usb3":
                f.usb3_ping_failed += p.failed
            elif t.role == "usb2":
                f.usb2_ping_failed += p.failed
        worst = max((p.max_ms for p in pstats), default=0)
        bad = f.ping_failed or worst > ctx.opts.stall_ms
        sess.done(st_p, "warn" if bad else "ok", f"{f.ping_sent:,} requests, {f.ping_failed} failed, worst {worst:.1f} ms")
        lines.append(("USB ping", f"{f.ping_sent:,} requests, {f.ping_failed} failed, worst {worst:.1f} ms"))
        if f.ping_failed:
            warnings.append(f"{f.ping_failed} USB request{'s' if f.ping_failed != 1 else ''} failed during the quick test")
    if dp_thread:
        dp_thread.join(ctx.opts.burst_s + 5)
        burst_stop.set()
        if stress:
            stress.__exit__(None, None, None)
        lk: dp.DpcdLink | None = dp_out.get("link")
        caps: dp.DpcdCaps | None = dp_out.get("caps")
        f.aux_ok = bool(dp_out.get("ok"))
        if lk and lk.lanes:
            f.dp_lanes = lk.lanes
            f.dp_rate = lk.rate_name
            f.dp_lane_ok = dp_out.get("lane_ok", [])
            f.dp_symbol_errors = dp_out.get("symbol_errors", [])
            errs = sum(f.dp_symbol_errors)
            good = all(f.dp_lane_ok) and not errs
            txt = lk.text() + (f", pin assignment {pin}" if pin else "")
            txt += ", all lanes locked" if all(f.dp_lane_ok) else ", LANES NOT LOCKED"
            if dp_out.get("sym_valid"):
                txt += f", {errs} symbol errors"
            sess.done(st_dp, "ok" if good else "warn", txt)
            lines.append(("Display", txt))
            rep["link"] = rep["link"] or f"DP {lk.rate_name} x{lk.lanes}"
            lanes_short = bool(caps and caps.max_lanes and (lk.lanes or 0) < caps.max_lanes
                               and pin != "D" and not (f.usb3_mbps and lk.lanes == 2))
            rate_short = bool(caps and caps.max_rate and (lk.rate or 0) < caps.max_rate)
            if lanes_short or rate_short:
                notes.append(f"Display link trained at {lk.rate_name} x{lk.lanes}; the far end supports "
                             f"{caps.max_text()}. A lower rate can mean a marginal cable (or the PC's limit).")
            if errs:
                warnings.append(f"{errs} DisplayPort symbol errors in {ctx.opts.burst_s:g} s")
        else:
            sess.done(st_dp, "warn" if f.aux_ok else "fail",
                      "AUX answers but no lanes are trained" if f.aux_ok else
                      f"AUX did not answer ({dp_out.get('error', 'no reply')})")
            lines.append(("Display", "no trained DisplayPort link" if f.aux_ok else "DisplayPort AUX did not answer"))
        if dp_out.get("branch"):
            rep["raw"]["dp_branch"] = dp_out["branch"]
    elif f.dp_altmode and not snap.connected_monitors():
        # Seen on a WD19S with its monitor unplugged: the dock's hub keeps DP
        # mode on but drops hot-plug, so there is no link and AUX won't answer.
        lines.append(("Display", "DisplayPort mode is on, but no monitor is active, so no display link came up"))
        notes.append("To test high-speed set 2 and SBU: " + {
            "dock": "connect a monitor to the dock and turn it on",
            "tbdock": "connect a monitor to the dock and turn it on",
            "panel": "switch the board to its USB-C input"}.get(det.kind, "turn the display on and pick its USB-C input")
            + ", then test again.")
    elif f.dp_altmode:
        lines.append(("Display", "DisplayPort mode is on; this PC's AUX channel wasn't found"))
    if mons:
        lines.append(("Monitors", ", ".join(f"{c.edid.label() if c.edid.valid else c.conn} ({c.conn})" for c in mons)))

    # 7. network behind the cable
    for name in sc.netifs:
        n = snap.netifs.get(name)
        if n:
            lines.append(("Network", f"{name} ({n.driver}): " + (f"link up {n.speed} Mb/s" if n.carrier
                                                                  else "no network cable")))

    rows = verdict.peripheral(f)
    rep["conductors"] = verdict.rows_to_dict(rows)
    rep["verdict"] = verdict.overall(rows, warnings)
    rep["lines"] = lines
    notes += warnings
    rep["headline"] = peripheral_headline(det, f, rows)
    rep["raw"].update(facts=f.__dict__, scope=sc.__dict__.copy(),
                      pings=[p.__dict__ | {"lat": None} for p in pstats])
    rep["raw"]["scope"]["pings"] = [t.__dict__ for t in sc.pings]
    rep["raw"]["scope"]["auxes"] = [a.__dict__ for a in sc.auxes]
    rep["steps"] = sess.export_steps()
    return rep


def peripheral_headline(det: Detection, f: verdict.PeripheralFacts, rows) -> str:
    bits = []
    if f.tb_lanes:
        bits.append(f.tb_text)
    if f.usb3_mbps:
        bits.append(f"USB {f.usb3_mbps / 1000:g} Gb/s")
    elif f.usb2_mbps:
        bits.append("USB 2.0")
    if f.dp_lanes:
        bits.append(f"DP {f.dp_rate} x{f.dp_lanes}")
    if f.power_in_w:
        bits.append(f"{f.power_in_w:g} W")
    fails = [r.name.split(" (")[0] for r in rows if r.status == verdict.FAIL]
    if fails:
        return "Problem: " + ", ".join(fails)
    return ", ".join(bits) or "connected"


# ------------------------------------------------------------- PC to PC
def cable_facts(port: usbc.TypecPort | None) -> dict:
    """What this PC read from the cable's e-marker, to share with the other PC
    (only the end that powers the cable's chip can read it)."""
    cab = port.cable if port else None
    return {"cable": cable_line(port) if port else "", "cable_present": bool(cab and cab.present),
            "cable_lane_gbps": cab.lane_gbps if cab else None}


def emarker_view(ports: list, peer_info: dict | None = None) -> tuple[bool, str, int | None]:
    """(present, text, rated lane Gb/s) from whichever end read the e-marker."""
    for p in ports:
        if p and p.cable.present:
            return True, cable_line(p), p.cable.lane_gbps
    if peer_info and peer_info.get("cable_present"):
        return True, f"{peer_info.get('cable')} (read by the other PC)", peer_info.get("cable_lane_gbps")
    first = next((p for p in ports if p), None)
    return False, cable_line(first), None


class Pc2Pc:
    """Thunderbolt network, iperf3 server and the peer agent, kept alive for
    the whole session so either PC can start a test at any time."""

    def __init__(self, ctx: Ctx, on_message):
        self.ctx = ctx
        self.ipf = iperf.Iperf(ctx.runner, ctx.iperf_bin)
        self.server = peer.PeerServer(on_message)
        self.configured: dict[str, tuple] = {}     # ifname -> (ifindex, ip)
        self.local_ip: str | None = None
        self.peer_ip: str | None = None
        self.local_uuid: str | None = None
        self.peer_uuid: str | None = None
        self.lower = True
        self.started = False

    def start(self):
        if not self.started:
            self.started = self.server.start()

    def keep_net(self, snap: hw.Snapshot) -> str | None:
        """Make sure thunderbolt-net is up with our address. Returns the ifname."""
        if not snap.peer_xdomains:
            return None
        xd = snap.peer_xdomains[0]
        if not xd.netif:
            return None
        r = snap.router(xd.domain)
        self.local_uuid, self.peer_uuid = (r.unique_id if r else None), xd.remote_uuid
        self.lower = tbt.lower_uuid_is(self.local_uuid, xd.remote_uuid)
        self.local_ip, self.peer_ip = peer.ip_for(self.lower)
        if self.ctx.sim:
            self.peer_ip = "127.0.0.1"           # the simulated other PC listens here
        ifindex = self.ctx.sysfs.read(f"{hw.NET}/{xd.netif}/ifindex")
        want = (ifindex, self.local_ip)
        up = (self.ctx.sysfs.read(f"{hw.NET}/{xd.netif}/flags") or "0x0")
        is_up = int(up, 16) & 1 if up.startswith("0x") else False
        if self.configured.get(xd.netif) != want or not is_up:
            r = self.ctx.runner
            r.run(["ip", "link", "set", "dev", xd.netif, "mtu", "65522"], timeout=5)
            r.run(["ip", "addr", "flush", "dev", xd.netif], timeout=5)
            r.run(["ip", "addr", "add", f"{self.local_ip}/30", "dev", xd.netif], timeout=5)
            r.run(["ip", "link", "set", "dev", xd.netif, "up"], timeout=5)
            self.configured[xd.netif] = want
        self.ipf.start_server()
        return xd.netif

    def hello(self, sysfs: Sys, snap: hw.Snapshot) -> dict:
        host, serial = host_info(sysfs)
        xd = snap.peer_xdomains[0] if snap.peer_xdomains else None
        port = snap.port(xd.local_port.typec_port) if xd and xd.local_port else None
        r = snap.router(xd.domain) if xd else None
        return {"op": "hello", "version": __version__, "host": host, "serial": serial,
                "uuid": r.unique_id if r else None, "generation": r.generation if r else None,
                "max_lane_gbps": r.max_lane_gbps if r else None, "port_label": port_label_of(snap, xd),
                "link": xd.link.protocol() if xd else "", "lanes": xd.link.lanes if xd else 0,
                "power": port.power.summary() if port else "",
                "power_w": port.power.watts if port and port.power.online else None,
                "kernel": platform.release(), **cable_facts(port)}


    def me(self, sysfs: Sys, snap: hw.Snapshot) -> dict:
        """This PC's end of the cable, for showing a report the other PC made."""
        host, serial = host_info(sysfs)
        xd = snap.peer_xdomains[0] if snap.peer_xdomains else None
        port = snap.port(xd.local_port.typec_port) if xd and xd.local_port else None
        o = orientation_text(port)
        label = port_label_of(snap, xd)
        return {"host": host, "serial": serial, "port": port.name if port else None, "port_label": label,
                "port_text": (label + (f", {o}" if o else "")) if label else ""}


def wait_for(fn, timeout: float, stop: threading.Event | None = None, step: float = 0.25):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not (stop and stop.is_set()):
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


THROUGHPUT_NOTE = ("Throughput is what Thunderbolt networking reaches. The PCs' processors and network driver "
                   "limit it, so it stays below the link speed even on a perfect cable; the link speed is the "
                   "cable's result.")


def throughput_text(tp: dict) -> str:
    return (f"{tp.get('fwd', '-')} Gb/s ->, {tp.get('rev', '-')} Gb/s <-, "
            f"{tp.get('bidir', '-')} Gb/s both ways")


def measure_throughput(ctx: Ctx, sess: Session, ipf: iperf.Iperf, host: str, stop: threading.Event | None,
                       status, labels: tuple[str, str]) -> tuple[dict, list[str]]:
    """iperf3 one way, the other way, then both ways at once.
    Returns (Gb/s per mode, problems)."""
    tp: dict = {}
    warnings: list[str] = []
    for mode, label in (("fwd", labels[0]), ("rev", labels[1]), ("bidir", "Throughput both ways at once")):
        if stop and stop.is_set():
            break
        st = sess.step(label)
        status(label)
        res = ipf.run(host, mode, seconds=ctx.opts.iperf_s, parallel=ctx.opts.iperf_parallel, interval=0.5,
                      stop=stop, on_interval=lambda b, r: setattr(sess, "live", f"{(b + (r or 0)) / 1e9:.2f} Gb/s"))
        sess.live = ""
        sess.done(st, "ok" if res.ok else "fail", res.text())
        if res.ok:
            tp[mode] = res.gbps if mode != "bidir" else round(res.gbps + res.rev_gbps, 2)
            if mode == "bidir":
                tp["bidir_split"] = [res.gbps, res.rev_gbps]
        else:
            warnings.append(f"{label}: {res.error}")
    return tp, warnings


def rx_errors(before: dict[str, int] | None, after: dict[str, int] | None) -> int:
    """Receive errors between two counter readings. thunderbolt-net's
    rx_errors already includes its CRC, length, overrun and missed errors."""
    if not before or not after:
        return 0
    d = tbt.counter_delta(before, after)
    return d.get("rx_errors") or d.get("rx_crc_errors", 0)


def problem_headline(rows: list[verdict.Conductor], link_text: str, tp: dict) -> str:
    fails = [r.name.split(" (")[0] for r in rows if r.status == verdict.FAIL]
    if fails:
        return "Problem: " + ", ".join(fails) + f" ({link_text})"
    best = max(tp.get("fwd", 0), tp.get("rev", 0)) if tp else 0
    return link_text + (f"; {best:.2f} Gb/s measured" if tp else "")


def run_pc2pc(ctx: Ctx, sess: Session, net: Pc2Pc, det: Detection, stop: threading.Event | None = None,
              send_status=None, loop: "LoopNet | None" = None) -> dict | None:
    """Drive a PC to PC test. Returns the report, or None when it turns out
    the other PC is running the test (it sends its results when done)."""
    snap = hw.take(ctx.sysfs)
    st = sess.step("Thunderbolt/USB4 link")
    if not snap.xdomains:
        snap2 = wait_for(lambda: (lambda s: s if s.xdomains else None)(hw.take(ctx.sysfs)), 20, stop)
        snap = snap2 or hw.take(ctx.sysfs)
    if loop and snap.loop_xdomains and not snap.peer_xdomains:
        # the "other PC" is this PC: the cable goes from one of its ports to another
        sess.done(st, "info", "the cable comes back into this PC")
        det2 = detect(snap, set())
        if det2 and det2.kind == "loop":
            sess.reset(det2.title)
            return run_loop(ctx, sess, loop, det2, stop)
    port = snap.port(det.port)
    rep = new_report(ctx, det, port)
    rep["cable"] = cable_line(port)
    if not snap.peer_xdomains:
        sess.done(st, "fail", "no link came up")
        rows = verdict.pc2pc(0, 0, "", False, bool(port and port.partner.present), None, "",
                             port.cable.summary() if port else "", bool(port and port.cable.present))
        rep.update(conductors=verdict.rows_to_dict(rows), verdict="FAIL",
                   headline="The other PC was detected but no Thunderbolt/USB4 link came up",
                   lines=[("Cable", rep["cable"])],
                   notes=["Likely causes: the cable isn't Thunderbolt/USB4 capable (USB 2.0 or charge-only "
                          "cables can't link), high-speed set 1 or SBU is broken, or one PC has no "
                          "Thunderbolt/USB4 port.",
                          "If the other PC was still starting up, the test runs again by itself once its "
                          "Thunderbolt link is up.",
                          "If the other end is a Chromebook, press C to test it as one."])
        rep["steps"] = sess.export_steps()
        return rep
    xd = snap.peer_xdomains[0]
    router = snap.router(xd.domain)
    port = snap.port(xd.local_port.typec_port) if xd.local_port else port
    rep["port_label"] = port_label_of(snap, xd)
    link = xd.link
    rep["link"] = link.protocol()
    sess.done(st, "ok" if link.lanes >= 2 else "warn", link.protocol())
    lines = [("Link", link.protocol()), ("Other PC", " ".join(x for x in (xd.vendor, xd.device) if x) or "?")]
    if port:
        o = orientation_text(port)
        lines.insert(1, ("Port", port.label + (f", {o}" if o else "")))
    tp: dict = {}
    warnings: list[str] = []
    notes: list[str] = []
    # network and the other PC's tester
    st = sess.step("Thunderbolt network")
    ifname = wait_for(lambda: net.keep_net(hw.take(ctx.sysfs)), 10, stop)
    client: peer.PeerClient | None = None
    peer_info: dict | None = None
    if not ifname:
        sess.done(st, "fail", "the other PC offers no network service (is it running this stick?)")
    else:
        carrier = wait_for(lambda: ctx.sysfs.read_int(f"{hw.NET}/{ifname}/carrier") == 1, 15, stop)
        sess.done(st, "ok" if carrier else "warn", f"{ifname} {net.local_ip} -> {net.peer_ip}"
                  + ("" if carrier else " (no carrier yet)"))
        st = sess.step("Other PC's tester")
        client = peer.PeerClient(net.peer_ip)
        if client.connect(45, stop):
            peer_info = client.request(net.hello(ctx.sysfs, snap))
        if peer_info and peer_info.get("op") == "busy":
            if not peer_info.get("wiggle"):
                # both PCs started at once and the other one goes first; it sends the results
                sess.done(st, "info", peer_info.get("why") or "the other PC is running the test")
                client.close()
                return None
            sess.done(st, "warn", "the other PC is running a wiggle test; throughput skipped")
            notes.append("The other PC is running a wiggle test. Stop it there, then press Enter here to "
                         "test again.")
            peer_info = None
        elif not peer_info:
            sess.done(st, "warn", "no answer; link checked, throughput skipped")
        else:
            sess.done(st, "ok", f"{peer_info.get('host', '?')} {peer_info.get('serial', '')}".strip())
            sess.done(sess.step("Roles"), "info", "this PC sends and measures (lower Thunderbolt ID); "
                                                  "the other PC answers and shows the same results")
            other = (f"{peer_info.get('host')} {peer_info.get('serial') or ''}, "
                     f"{peer_info.get('port_label') or ''}").strip(", ")
            lines = [(k, other if k == "Other PC" else v) for k, v in lines]
    if peer_info:
        if peer_info.get("version") and peer_info["version"] != __version__:
            notes.append(f"The two PCs run different tester versions ({__version__} and {peer_info['version']}); "
                         "sticks made from the same image give the most reliable results.")
        before = tbt.net_counters(ctx.sysfs, ifname)

        def status(text):
            sess.status = text
            if send_status:
                send_status(client, text)
        tp, problems = measure_throughput(ctx, sess, net.ipf, net.peer_ip, stop, status,
                                          ("Throughput this PC -> other", "Throughput other -> this PC"))
        warnings += problems
        after = tbt.net_counters(ctx.sysfs, ifname)
        errs = rx_errors(before, after)
        if errs:
            warnings.append(f"{errs} receive errors on {ifname} during the test")
        best = max([v for k, v in tp.items() if k in ("fwd", "rev")], default=0)
        if link.total_gbps >= 20 and tp and best < 1.5:
            warnings.append(f"Throughput ({best} Gb/s) is far below the {link.total_gbps} Gb/s link")
        rep["raw"]["net_counters"] = tbt.counter_delta(before, after)
    if client:
        client.close()
    # the cable: our e-marker reading, or the other PC's (only one end can read it)
    em_present, em_text, em_lane = emarker_view([port], peer_info)
    rep["cable"] = em_text
    lines.append(("Cable", em_text))
    hosts = [router.max_lane_gbps if router else None, (peer_info or {}).get("max_lane_gbps")]
    sp_state, sp_text = verdict.link_speed(link.lane_gbps, link.lanes, min(hosts) if all(hosts) else None, em_lane)
    lines.append(("Max speed", sp_text))
    if sp_state == verdict.WARN:
        warnings.append(f"Link speed: {sp_text}")
    if tp:
        lines.append(("Throughput", throughput_text(tp)))
        notes.append(THROUGHPUT_NOTE)
    both_usb4 = ((router.generation if router else None) or 0) >= 4 and \
        ((peer_info or {}).get("generation") or 0) >= 4
    pw = port.power if port else None
    rows = verdict.pc2pc(link.lanes, link.lane_gbps, link.protocol(), both_usb4, True,
                         pw.watts if pw and pw.online else (peer_info or {}).get("power_w"),
                         pw.summary() if pw and pw.online else (peer_info or {}).get("power", ""),
                         em_text, em_present)
    rep["conductors"] = verdict.rows_to_dict(rows)
    rep["verdict"] = verdict.overall(rows, warnings)
    rep["throughput"] = tp
    rep["lines"] = lines
    rep["notes"] += notes + warnings
    if not peer_info and not notes:
        rep["notes"].append("Throughput not measured: boot the other PC from a tester stick too.")
    rep["headline"] = problem_headline(rows, link.protocol(), tp)
    rep["peer"] = peer_info or {}
    rep["steps"] = sess.export_steps()
    return rep


READ_BY_PEER = " (read by the other PC)"
MIRROR_STEPS = {"Throughput this PC -> other": "Throughput other -> this PC",
                "Throughput other -> this PC": "Throughput this PC -> other"}


def _swap_reader(text: str, present: bool) -> str:
    """Whose e-marker reading it is, seen from the other end."""
    if text.endswith(READ_BY_PEER):
        return text[:-len(READ_BY_PEER)]
    return text + READ_BY_PEER if present and text else text


def mirror_report(rep: dict, me: dict) -> dict:
    """The driving PC's report as the other PC shows and saves it: this PC's
    name and port, the throughput directions swapped."""
    out = dict(rep)
    driver = ", ".join(x for x in (f"{rep.get('host') or ''} {rep.get('serial') or ''}".strip(),
                                   rep.get("port_label") or "") if x)
    out.update(host=me.get("host", ""), serial=me.get("serial", ""), port_label=me.get("port_label", ""),
               port=me.get("port"))
    em = next((c for c in rep.get("conductors", []) if c.get("key") == "emarker"), None)
    present = bool(em and em.get("status") == verdict.INFO)
    out["cable"] = _swap_reader(rep.get("cable") or "", present)
    out["conductors"] = [dict(c, how=_swap_reader(c.get("how") or "", present)) if c is em else c
                         for c in rep.get("conductors", [])]
    steps = []
    for st in rep.get("steps", []):
        st = dict(st, name=MIRROR_STEPS.get(st.get("name"), st.get("name")))
        if st["name"] == "Roles":
            st["detail"] = "the other PC sends and measures (lower Thunderbolt ID); this PC answers"
        steps.append(st)
    out["steps"] = steps
    tp = dict(rep.get("throughput") or {})
    fwd, rev = tp.pop("fwd", None), tp.pop("rev", None)
    if rev is not None:
        tp["fwd"] = rev
    if fwd is not None:
        tp["rev"] = fwd
    if tp.get("bidir_split"):
        tp["bidir_split"] = list(reversed(tp["bidir_split"]))
    out["throughput"] = tp
    lines = []
    for k, v in rep.get("lines", []):
        if k == "Other PC":
            v = driver or v
        elif k == "Port":
            v = me.get("port_text") or v
        elif k == "Cable":
            v = out["cable"]
        elif k == "Throughput" and tp:
            v = throughput_text(tp)
        lines.append((k, v))
    out["lines"] = lines
    out["notes"] = list(rep.get("notes", [])) + [f"Test run by the other PC ({driver or '?'})."]
    out["peer"] = {"host": rep.get("host"), "serial": rep.get("serial"), "port_label": rep.get("port_label")}
    return out


# ------------------------------------------------------------ Chromebook
def chromebook_power(port: usbc.TypecPort | None) -> tuple[bool, str]:
    """(power wire proven, text). A PD contract can only exist once the sink
    saw VBUS, so it proves the power wire whichever way the power flows."""
    if not port or not port.partner.present:
        return False, "no connection"
    if port.power.online:
        return True, f"the Chromebook powers this PC: {port.power.summary()}"
    if port.power_role == "source":
        if port.power_op_mode == "usb_power_delivery":
            return True, "this PC powers the Chromebook (USB PD contract)"
        return False, (f"this PC offers power ({port.power_op_mode or 'USB-C default'}), but without a USB PD "
                       "contract that doesn't prove the power wire")
    return False, "no power flows either way"


def watch_attach(ctx: Ctx, port: str, psy: str | None, seconds: float, stop: threading.Event | None = None,
                 probe=None, probe_s: float = 0.0) -> tuple[list[str], object]:
    """Poll the USB-C attach and charging state for `seconds`; returns what
    dropped. Meanwhile `probe()` runs every 0.5 s for up to `probe_s` until it
    finds something, which is returned too."""
    problems: list[str] = []
    base = f"{usbc.TYPEC}/{port}-partner"
    was_on = bool(psy and usbc.read_power(ctx.sysfs, psy).online)
    attached, charging = True, was_on
    found = None
    t0 = time.monotonic()
    next_probe = t0
    while not (stop and stop.is_set()):
        now = time.monotonic()
        if probe and found is None and now - t0 < probe_s and now >= next_probe:
            found = probe()
            next_probe = now + 0.5
        if now - t0 >= seconds and (found is not None or not probe or now - t0 >= probe_s):
            break
        a = ctx.sysfs.exists(base)
        if attached and not a:
            problems.append("the USB-C connection dropped")
        attached = a
        if was_on:
            c = usbc.read_power(ctx.sysfs, psy).online
            if charging and not c:
                problems.append("charging through the cable stopped")
            charging = c
        time.sleep(0.02)
    return problems, found


def run_chromebook(ctx: Ctx, sess: Session, det: Detection, stop: threading.Event | None = None) -> dict:
    """What this PC can check with a Chromebook on the other end. The
    Chromebook can't run the tester, so its side stays silent: no USB data,
    no throughput, just the USB-C attach, power, e-marker and USB4 link."""
    snap = hw.take(ctx.sysfs)
    port = snap.port(det.port)
    rep = new_report(ctx, det, port)
    attached = bool(port and port.partner.present)
    st = sess.step("USB-C connection")
    if attached:
        pr = port.partner
        who = "Google USB-C identity" if pr.vid == hw.GOOGLE_VID else "chosen with C"
        bits = [who, f"USB PD {pr.pd_revision}" if pr.pd_revision else "no USB PD",
                f"this PC is the USB {port.data_role or '?'}"]
        sess.done(st, "ok", ", ".join(bits))
    else:
        sess.done(st, "fail", "nothing attached")
    st = sess.step("Power")
    power_ok, power_text = chromebook_power(port)
    sess.done(st, "ok" if power_ok else "info", power_text)
    st_link = sess.step("USB4 link")
    st = sess.step("Connection steady")

    def usb4():
        s2 = hw.take(ctx.sysfs)
        return next((x for x in s2.peer_xdomains if x.local_port and x.local_port.typec_port == det.port), None)
    drops, xd = [], None
    if attached and det.port:
        # watch the attach and power for the whole test, while a USB4 link gets time to come up
        drops, xd = watch_attach(ctx, det.port, port.power.psy, ctx.opts.burst_s, stop, usb4, 6)
    link = xd.link if xd else None
    lanes = link.lanes if link else 0
    sess.done(st_link, "ok" if lanes else "info", link.protocol() if lanes else
              "none (normal for a Chromebook with USB 3 ports)")
    sess.done(st, "fail" if drops else "ok", "; ".join(drops) or "no drops")
    em_present, em_text, em_lane = emarker_view([port])
    rep["cable"] = em_text
    o = orientation_text(port)
    lines = [("Port", (port.label + (f", {o}" if o else "")) if port else "?"), ("Power", power_text),
             ("USB4 link", link.protocol() if lanes else "none"), ("Cable", em_text)]
    warnings = list(drops)
    if lanes:
        rep["link"] = link.protocol()
        sp_state, sp_text = verdict.link_speed(link.lane_gbps, lanes, None, em_lane)
        lines.append(("Max speed", sp_text))
        if sp_state == verdict.WARN:
            warnings.append(f"Link speed: {sp_text}")
    rows = verdict.chromebook(lanes, link.protocol() if link else "", attached, power_ok, power_text,
                              em_text, em_present)
    rep["conductors"] = verdict.rows_to_dict(rows)
    rep["verdict"] = verdict.overall(rows, warnings)
    rep["lines"] = lines
    rep["notes"] += ["A Chromebook can't run the tester, so this checks what this PC sees: the USB-C attach "
                     "(CC), power (VBUS), the e-marker and, on Chromebooks with USB4 ports, the USB4 link. The "
                     "USB 2.0 and USB 3 data wires need a USB device at one end: test the cable with a dock or "
                     "PC to PC for those.",
                     "Press W and wiggle the cable at the Chromebook's port: every drop of the USB-C connection "
                     "or of power shows up as a hiccup."] + warnings
    if not power_ok and attached:
        rep["notes"].append("To check the power wire too, plug the Chromebook's charger into the Chromebook "
                            "(it may then power this PC) or test again after it has charged a little.")
    fails = [r.name.split(" (")[0] for r in rows if r.status == verdict.FAIL]
    rep["headline"] = ("Problem: " + ", ".join(fails)) if fails else ", ".join(
        x for x in ("USB-C attach OK", "power OK" if power_ok else "", link.protocol() if lanes else "") if x)
    rep["steps"] = sess.export_steps()
    return rep


# ------------------------------------------------------------- loopback
class LoopNet:
    """The network across a loopback cable.

    Both ends of the cable are this PC, so two thunderbolt-net interfaces
    come up. If both stayed in one network namespace the kernel would hand
    the traffic over internally and the cable would carry nothing, so the
    far end's interface moves into its own namespace, next to the iperf3
    server. Both ends get fixed names so the wiggle test can follow them
    when a dropped link comes back as new interfaces."""

    NS = "cabletest-loop"
    A_IF, B_IF = "ctloopa", "ctloopb"
    A_IP, B_IP = "10.77.1.1", "10.77.1.2"

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.ipf = iperf.Iperf(ctx.runner, ctx.iperf_bin)
        self.lock = threading.RLock()
        self.server = None                  # iperf3 -s inside the namespace
        self.ns = False
        self.far_in_ns = False
        self.a_name: str | None = None
        self.b_name: str | None = None
        self.configured: tuple | None = None
        self.gone_since: float | None = None

    def _ip(self, *args):
        return self.ctx.runner.run(["ip", *args], timeout=5)

    def reset(self):
        """Clear what an earlier run of the tester left behind (systemd restarts it after a crash)."""
        with self.lock:
            r = self.ctx.runner.run(["ip", "netns", "pids", self.NS], timeout=5)
            for pid in (r.out or "").split():
                if pid.isdigit():
                    try:
                        os.kill(int(pid), 15)
                    except OSError:
                        pass
            self._ip("netns", "del", self.NS)
            self.server = None
            self.ns = self.far_in_ns = False
            self.configured = None
            self.a_name = self.b_name = None

    def ensure(self, snap: hw.Snapshot) -> str | None:
        """Set up both ends, or repair them after the link dropped and came back.
        Returns what is still missing, or None when the network is ready."""
        with self.lock:
            pair = loop_pair(snap)
            if not pair:
                return "the link isn't up on both ports"
            a, b = pair
            if not self.ns:
                self._ip("netns", "add", self.NS)          # fails harmlessly if it's already there
                self._ip("-n", self.NS, "link", "set", "dev", "lo", "up")
                self.ns = True
            if b.netif:            # the far end's interface showed up here: first time, or after a drop
                r = self._ip("link", "set", "dev", b.netif, "netns", self.NS)
                if r.rc != 0:
                    return f"can't move {b.netif} into its own namespace ({(r.err or '').strip() or r.rc})"
                name = b.netif
                if name != self.B_IF and self._ip("-n", self.NS, "link", "set", "dev", name,
                                                  "name", self.B_IF).rc == 0:
                    name = self.B_IF
                for args in (("link", "set", "dev", name, "mtu", "65522"), ("addr", "flush", "dev", name),
                             ("addr", "add", f"{self.B_IP}/30", "dev", name), ("link", "set", "dev", name, "up")):
                    self._ip("-n", self.NS, *args)
                self.far_in_ns = True
                self.b_name = name
            elif not self.far_in_ns:
                return f"no network interface on {port_label_of(snap, b)} yet"
            if not a.netif:
                return f"no network interface on {port_label_of(snap, a)} yet"
            name = a.netif
            if name != self.A_IF:
                self._ip("link", "set", "dev", name, "down")          # only a downed interface can be renamed
                if self._ip("link", "set", "dev", name, "name", self.A_IF).rc == 0:
                    name = self.A_IF
            self.a_name = name
            ifindex = self.ctx.sysfs.read(f"{hw.NET}/{name}/ifindex")
            flags = self.ctx.sysfs.read(f"{hw.NET}/{name}/flags") or "0x0"
            up = flags.startswith("0x") and int(flags, 16) & 1
            if self.configured != (name, ifindex) or not up:
                for args in (("link", "set", "dev", name, "mtu", "65522"), ("addr", "flush", "dev", name),
                             ("addr", "add", f"{self.A_IP}/30", "dev", name), ("link", "set", "dev", name, "up")):
                    self._ip(*args)
                self.configured = (name, ifindex)
            self._start_server()
            return None

    def _start_server(self):
        if self.server and self.server.poll() is None:
            return
        try:
            self.server = self.ctx.runner.popen(
                ["ip", "netns", "exec", self.NS, self.ctx.iperf_bin, "-s", "-p", str(iperf.PORT)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.server = None

    def far_dir(self) -> str | None:
        """/sys/class/net as the namespace sees it. "ip netns exec" mounts a
        /sys for the namespace, and the iperf3 server it started runs inside
        that mount, so its /proc/<pid>/root shows it."""
        srv = self.server
        pid = getattr(srv, "pid", None) if srv is not None and srv.poll() is None else None
        return f"/proc/{pid}/root{hw.NET}" if pid else None

    def far_counters(self) -> dict[str, int] | None:
        d = self.far_dir()
        return tbt.net_counters(self.ctx.sysfs, self.b_name, net_dir=d) if d and self.b_name else None

    def tidy(self, snap: hw.Snapshot, busy: bool = False):
        """Take the namespace down a few seconds after the loop is unplugged."""
        if not self.ns:
            return
        if snap.loop_xdomains or busy:
            self.gone_since = None
            return
        now = time.monotonic()
        if self.gone_since is None:
            self.gone_since = now
        elif now - self.gone_since > 5:
            self.teardown()

    def teardown(self):
        with self.lock:
            srv, self.server = self.server, None
            if srv is not None and srv.poll() is None:
                srv.terminate()
                try:
                    srv.wait(2)
                except subprocess.TimeoutExpired:
                    srv.kill()
            if self.ns:
                self._ip("netns", "del", self.NS)       # moves the far end back, if it's still there
            self.ns = self.far_in_ns = False
            self.configured = None
            self.gone_since = None
            self.a_name = self.b_name = None


def run_loop(ctx: Ctx, sess: Session, loop: LoopNet, det: Detection,
             stop: threading.Event | None = None) -> dict:
    """A cable from one of this PC's Thunderbolt/USB4 ports to another."""
    st = sess.step("Thunderbolt/USB4 link")
    snap = hw.take(ctx.sysfs)
    if not loop_pair(snap):
        snap2 = wait_for(lambda: (lambda s: s if loop_pair(s) else None)(hw.take(ctx.sysfs)), 20, stop)
        snap = snap2 or hw.take(ctx.sysfs)
    pair = loop_pair(snap)
    port = snap.port(det.port)
    rep = new_report(ctx, det, port)
    groups = controller_ports(snap)
    if not pair:
        one = snap.loop_xdomains[0] if snap.loop_xdomains else None
        em_present, em_text, _ = emarker_view([port])
        sess.done(st, "fail", f"only {port_label_of(snap, one)} has a link" if one else "no link came up")
        # one end reporting the link means it trained; the other end's side just isn't there (yet)
        rows = verdict.loop(one.link.lanes if one else 0, one.link.protocol() if one else "", True, False,
                            bool(port and port.partner.present), None, "", em_text, em_present)
        rep.update(conductors=verdict.rows_to_dict(rows), verdict="CHECK" if one else "FAIL",
                   headline=("The link came up on one port only" if one else
                             "The cable loops back into this PC, but no Thunderbolt/USB4 link came up"),
                   lines=[("Cable", em_text)],
                   notes=["Unplug both ends, plug them back in and test again. Both ports must be "
                          "Thunderbolt/USB4 ports; a USB 2.0 or charge-only cable can't link."])
        rep["steps"] = sess.export_steps()
        return rep
    a, b = pair
    pa = snap.port(a.local_port.typec_port) if a.local_port else None
    pb = snap.port(b.local_port.typec_port) if b.local_port else None
    ra, rb = snap.router(a.domain), snap.router(b.domain)
    same = a.domain == b.domain
    lanes = min(a.link.lanes, b.link.lanes) if b.link.lanes else a.link.lanes
    lane_gbps = min(a.link.lane_gbps, b.link.lane_gbps) if b.link.lane_gbps else a.link.lane_gbps
    link = a.link
    rep["port_label"] = port_label_of(snap, a)
    rep["link"] = link.protocol()
    sess.done(st, "ok" if lanes >= 2 or same else "warn", link.protocol())
    em_present, em_text, em_lane = emarker_view([pa, pb])
    rep["cable"] = em_text

    def end(p, xd):
        o = orientation_text(p)
        return port_label_of(snap, xd) + (f", {o}" if o else "")
    lines = [("Link", link.protocol()), ("Ports", f"A = {end(pa, a)}; B = {end(pb, b)}"),
             ("Controllers", "both ports on one Thunderbolt/USB4 controller" if same
              else "the two ports are on different controllers"),
             ("Cable", em_text)]
    # network: the far end in its own namespace, then iperf3 across the cable
    st = sess.step("Loopback network")
    problem = [""]

    def ready():
        problem[0] = loop.ensure(hw.take(ctx.sysfs)) or ""
        return not problem[0]
    tp: dict = {}
    warnings: list[str] = []
    notes: list[str] = []
    if not wait_for(ready, 15, stop, step=0.5):
        sess.done(st, "warn", f"{problem[0]}; link checked, throughput skipped")
        notes.append(f"Throughput not measured: the network across the loop didn't come up ({problem[0]}).")
    else:
        carrier = wait_for(lambda: ctx.sysfs.read_int(f"{hw.NET}/{loop.a_name}/carrier") == 1, 15, stop)
        sess.done(st, "ok" if carrier else "warn", f"{loop.a_name} {loop.A_IP} -> {loop.B_IP} (port B in its "
                  "own network namespace)" + ("" if carrier else ", no carrier yet"))
        before_a, before_b = tbt.net_counters(ctx.sysfs, loop.a_name), loop.far_counters()

        def status(text):
            sess.status = text
        tp, problems = measure_throughput(ctx, sess, loop.ipf, loop.B_IP, stop, status,
                                          ("Throughput port A -> B", "Throughput port B -> A"))
        warnings += problems
        after_a, after_b = tbt.net_counters(ctx.sysfs, loop.a_name), loop.far_counters()
        for errs, where in ((rx_errors(before_a, after_a), "port A"), (rx_errors(before_b, after_b), "port B")):
            if errs:
                warnings.append(f"{errs} receive errors at {where} during the test")
        rep["raw"]["net_counters"] = {"a": tbt.counter_delta(before_a, after_a),
                                      "b": tbt.counter_delta(before_b or {}, after_b or {})}
    hosts = [ra.max_lane_gbps if ra else None, rb.max_lane_gbps if rb else None]
    sp_state, sp_text = verdict.link_speed(lane_gbps, lanes, min(hosts) if all(hosts) else None, em_lane,
                                           1 if same and lanes < 2 else 2)
    if same and lanes < 2 and sp_state == verdict.OK:
        sp_text = (f"lane 0 at {lane_gbps} Gb/s; a loop on one controller uses one lane, so the cable's "
                   f"two-lane speed isn't shown here")
    lines.append(("Max speed", sp_text))
    if sp_state == verdict.WARN:
        warnings.append(f"Link speed: {sp_text}")
    if tp:
        lines.append(("Throughput", throughput_text(tp)))
        notes.append("In a loop this PC sends and receives at the same time, so throughput is lower than PC to "
                     "PC. " + THROUGHPUT_NOTE)
    if same and lanes < 2:
        if len(groups) >= 2:
            notes.append("Both ports are on the same Thunderbolt/USB4 controller. The kernel keeps a loop like "
                         "that on one lane, so set 2 wasn't tested. To test every wire, loop between ports on "
                         "different controllers: " + "; ".join(f"controller {i + 1} has {', '.join(g)}"
                                                               for i, g in enumerate(groups)) + ".")
        else:
            notes.append("Both ports are on this PC's only Thunderbolt/USB4 controller, which keeps a loop on one "
                         "lane, so set 2 can't be tested here. Test PC to PC to cover every wire.")
    usb4 = all(((r.generation if r else None) or 0) >= 4 for r in (ra, rb))
    pw = next((p for p in (pa, pb) if p and p.power.online and p.power.watts), None)
    rows = verdict.loop(lanes, link.protocol(), same, usb4,
                        bool((pa and pa.partner.present) or (pb and pb.partner.present)),
                        pw.power.watts if pw else None, pw.power.summary() if pw else "", em_text, em_present)
    rep["conductors"] = verdict.rows_to_dict(rows)
    rep["verdict"] = verdict.overall(rows, warnings)
    rep["throughput"] = tp
    rep["lines"] = lines
    rep["notes"] += notes + warnings
    rep["headline"] = problem_headline(rows, link.protocol(), tp)
    rep["steps"] = sess.export_steps()
    return rep


# --------------------------------------------------------------- wiggle
class Wiggle:
    """A running wiggle test (monitor + optional throughput load)."""

    def __init__(self, ctx: Ctx, det: Detection, scope: hw.Scope, snap: hw.Snapshot,
                 net: Pc2Pc | None = None, on_hiccup=None, loop: LoopNet | None = None):
        self.ctx, self.det, self.scope = ctx, det, scope
        self.mon = monitor.Monitor(ctx.sysfs, scope, snap, ping_interval_ms=ctx.opts.ping_ms,
                                   stall_ms=ctx.opts.stall_ms, pinger_factory=ctx.pinger_factory,
                                   use_kernel_events=ctx.opts.kernel_events)
        self.mon.log.on_hiccup = on_hiccup
        self.net = net if det.kind == "pc2pc" else None
        self.loop = loop if det.kind == "loop" else None
        self.load_thread: threading.Thread | None = None
        self.peer_summary: dict | None = None
        self.client: peer.PeerClient | None = None
        # traffic across the cable while it is wiggled: (iperf3, far address, repair, labels)
        self.target = None
        if self.loop and self.loop.a_name:
            lp = self.loop
            self.target = (lp.ipf, lp.B_IP, lambda: lp.ensure(hw.take(ctx.sysfs)),
                           ("Throughput A -> B", "Throughput B -> A"))
            if lp.b_name and lp.far_dir():
                # the far end's network counters and carrier, inside its namespace
                self.mon.slow.append(monitor.NetWatcher(self.mon, [lp.b_name], net_dir=lp.far_dir))
        elif self.net and self.net.peer_ip:
            nt = self.net
            self.target = (nt.ipf, nt.peer_ip, lambda: nt.keep_net(hw.take(ctx.sysfs)),
                           ("Throughput ->", "Throughput <-"))

    def start(self):
        self.mon.start()
        if self.target:
            fwd = self.mon.enable_throughput(self.target[3][0])
            rev = self.mon.enable_throughput(self.target[3][1])
            self.load_thread = threading.Thread(target=self._load, args=(fwd, rev), daemon=True)
            self.load_thread.start()
        if self.net and self.net.peer_ip:
            self.client = peer.PeerClient(self.net.peer_ip)
            if self.client.connect(3):
                self.client.request({"op": "wiggle_start"}, timeout=3)

    def _load(self, fwd, rev):
        stop = self.mon.stop_event
        ipf, host, repair, _ = self.target
        while not stop.is_set():
            res = ipf.run(host, "bidir", seconds=86400, parallel=2, interval=0.1, omit=0,
                          stop=stop, on_interval=lambda b, r: (fwd.add(b), rev.add(r or 0)))
            if stop.is_set():
                break
            self.mon.emit("throughput", "glitch", f"throughput test stopped ({res.error or 'connection lost'}); "
                          "restarting", (), "tput")
            stop.wait(1.0)
            try:
                repair()
            except OSError:
                pass

    def stop(self) -> monitor.WiggleSummary:
        self.mon.stop()
        if self.load_thread:
            self.load_thread.join(5)
        if self.client:
            if not self.client.sock:
                self.client.connect(3)
            rep = self.client.request({"op": "wiggle_stop"}, timeout=5)
            if rep:
                self.peer_summary = rep.get("summary")
            self.client.close()
        return self.mon.summary()


def wiggle_report(ctx: Ctx, det: Detection, summary: monitor.WiggleSummary, base: dict | None,
                  snap: hw.Snapshot, peer_summary: dict | None = None) -> dict:
    port = snap.port(det.port)
    rep = dict(base) if base and base.get("kind") == det.kind else new_report(ctx, det, port)
    rep = {**rep, "notes": list(rep.get("notes", [])), "lines": list(rep.get("lines", []))}
    rep["started"] = time.time()
    rep["wiggle"] = summary.to_dict()
    if peer_summary:
        rep["wiggle"]["other_pc"] = peer_summary
        if peer_summary.get("incidents"):
            rep["notes"].append(f"The other PC saw {len(peer_summary['incidents'])} hiccup(s) too.")
    rows = [verdict.Conductor(c["key"], c["status"], c["how"]) for c in rep.get("conductors", [])]
    rep["verdict"] = verdict.overall(rows, None, summary.verdict) if rows else summary.verdict
    if summary.incidents:
        rep["headline"] = summary.headline() + (f"; suspect {summary.suspects()}" if summary.suspects() else "")
    else:
        rep["headline"] = summary.headline() + (f"; {base['headline']}" if base and base.get("headline") else "")
    return rep
