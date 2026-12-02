"""Wiggle test: watch everything behind the cable at a high rate and log every
hiccup (drop, glitch, stall) while someone flexes the cable.

Sources, fastest first:
  * USB control pings to the dock/panel hubs (every 2 ms per device, own thread)
  * DisplayPort lane lock / symbol errors over AUX (100 Hz, own thread)
  * kernel log (/dev/kmsg) and kernel uevents (netlink), as they happen
  * sysfs: USB devices and speeds, USB-C partner, power contract, battery,
    monitors, Thunderbolt link width/speed (every 20 ms, and at once on a uevent)
  * network counters (CRC errors, carrier flaps) every 100 ms
  * iperf3 throughput in 0.1 s steps (PC to PC), fed in by the flow
"""
from __future__ import annotations

import os
import queue
import re
import select
import stat
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from . import dp, events, hw, tbt, usbc, usbio
from .sysfs import Sys

# Conductor groups an event points at
SET1, SET2, D, SBU, CC, VBUS, PCIE = "set1", "set2", "d", "sbu", "cc", "vbus", "tunnel"
HINT_TEXT = {
    SET1: "high-speed pairs set 1",
    SET2: "high-speed pairs set 2",
    D: "USB 2.0 pair D+/D-",
    SBU: "SBU wires (sideband/AUX)",
    CC: "CC wire / plug contact",
    VBUS: "VBUS/GND power wires",
    PCIE: "Thunderbolt link",
}

FAST_S = 0.020       # sysfs poll period
SLOW_S = 0.100       # counters
MERGE_S = 0.75       # a problem this soon after the previous one belongs to the same hiccup
OPEN_MAX_S = 5.0     # ...and so does anything while a lost signal hasn't come back (up to this long)


def dp_lane_hint(lane: int) -> str:
    """DP alt mode (pin assignments C/D/E): lanes 0-1 ride high-speed set 2,
    lanes 2-3 ride set 1, whichever way the plug is turned."""
    return SET2 if lane < 2 else SET1


@dataclass
class Event:
    t: float                    # seconds since the monitor started
    wall: float
    kind: str                   # usb / display / aux / power / link / net / throughput / log
    severity: str               # drop / glitch / back / info
    text: str
    hints: tuple = ()
    source: str = ""
    duration_ms: float | None = None
    opens: bool = False         # a loss that a later "back" event (same source) will close

    @property
    def counts(self) -> bool:
        return self.severity in ("drop", "glitch")

    def clock(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.wall)) + f".{int(self.wall * 1000) % 1000:03d}"


@dataclass
class Incident:
    n: int
    start: float
    last: float
    events: list[Event] = field(default_factory=list)

    @property
    def worst(self) -> str:
        return "drop" if any(e.severity == "drop" for e in self.events) else "glitch"

    def hints(self) -> list[str]:
        """Most likely conductors, with whole-connection drops collapsed."""
        hs: list[str] = []
        for e in self.events:
            if e.counts:
                for h in e.hints:
                    if h not in hs:
                        hs.append(h)
        if CC in hs and len(hs) > 1:
            return [CC] + [h for h in hs if h == VBUS]
        return hs

    def summary(self) -> str:
        counted = [e for e in self.events if e.counts]
        own = [e for e in counted if e.source != "kmsg"] or counted   # our own checks before log lines
        first = next((e for e in own if e.severity == "drop"), own[0] if own else self.events[0])
        same = sum(1 for e in counted if e.text == first.text)
        more = len(counted) - same
        txt = first.text + (f" {same}x" if same > 1 else "") + (f" (+{more} more)" if more > 0 else "")
        backs = [e for e in self.events if e.severity == "back" and e.duration_ms]
        if backs:
            txt += f", back after {max(e.duration_ms for e in backs):.0f} ms"
        return txt


@dataclass
class Channel:
    key: str
    label: str
    what: str
    state: str = "OK"          # OK / LOST / ERR / WAIT / OFF (right now)
    detail: str = ""
    events: int = 0            # hiccups this channel took part in so far

    @property
    def shown(self) -> str:
        """State for display: HIT when it is fine now but had hiccups."""
        return "HIT" if self.state == "OK" and self.events else self.state

    @property
    def hits_text(self) -> str:
        return f"{self.events} hiccup{'s' if self.events != 1 else ''}" if self.events else ""


class EventLog:
    def __init__(self, t0: float):
        self.t0 = t0
        self.events: list[Event] = []
        self.incidents: list[Incident] = []
        self.lock = threading.Lock()
        self.on_hiccup = None          # callback(incident), called for new incidents
        self.open: dict[str, list[float]] = {}     # source -> losses still waiting for "back"

    def still_down(self, t: float) -> bool:
        for k in list(self.open):
            self.open[k] = [x for x in self.open[k] if t - x < OPEN_MAX_S]
            if not self.open[k]:
                del self.open[k]
        return bool(self.open)

    def add(self, ev: Event) -> "Incident | None":
        """One hiccup = one burst of problems: a problem joins the current
        hiccup if it comes within MERGE_S of the previous one, or while
        something lost in it hasn't come back yet. Returns the hiccup a
        problem was filed under."""
        new_inc = None
        joined = None
        with self.lock:
            self.events.append(ev)
            if len(self.events) > 20000:
                del self.events[:5000]
            last = self.incidents[-1] if self.incidents else None
            if ev.severity == "back" and self.open.get(ev.source):
                self.open[ev.source].pop(0)
            if ev.counts:
                if last and (ev.t - last.last <= MERGE_S or self.still_down(ev.t)):
                    last.events.append(ev)
                    last.last = ev.t
                    joined = last
                else:
                    new_inc = joined = Incident(n=len(self.incidents) + 1, start=ev.t, last=ev.t, events=[ev])
                    self.incidents.append(new_inc)
                if ev.opens:
                    self.open.setdefault(ev.source, []).append(ev.t)
            elif last and ev.t - last.last <= 30:
                last.events.append(ev)
        if new_inc and self.on_hiccup:
            self.on_hiccup(new_inc)
        return joined


# ---------------------------------------------------------------- watchers
class Watcher:
    def __init__(self, mon: "Monitor"):
        self.mon = mon
        self.sysfs = mon.sysfs

    def emit(self, kind, severity, text, hints=(), source="", duration_ms=None, opens=None):
        self.mon.emit(kind, severity, text, hints, source, duration_ms, opens)

    def poll(self, now: float) -> None:
        pass

    def channels(self) -> list[Channel]:
        return []


class UsbWatcher(Watcher):
    """Presence and link speed of every USB device behind the cable."""

    def __init__(self, mon, devs: list[usbc.UsbDev]):
        super().__init__(mon)
        self.base = {d.name: d for d in devs}
        self.present = {d.name: d.speed_mbps for d in devs}
        self.gone_at: dict[str, float] = {}
        self.seen_new: set[str] = set()
        self.ch = Channel("usb", "USB devices", f"{len(devs)} behind the cable")
        self.drops = 0

    def _hint(self, d: usbc.UsbDev) -> tuple:
        return (SET1,) if d.speed_mbps >= 5000 else (D,)

    def poll(self, now):
        names = set(self.sysfs.ls(usbc.USBDEV))
        gone_now = []
        for name, d in self.base.items():
            speed = None
            if name in names:
                v = self.sysfs.read(f"{usbc.USBDEV}/{name}/speed")
                try:
                    speed = float(v) if v else None
                except ValueError:
                    speed = None
            was = self.present.get(name)
            if speed is None and was is not None:
                self.present[name] = None
                self.gone_at[name] = now
                gone_now.append(d)
            elif speed is not None and was is None:
                self.present[name] = speed
                ms = (now - self.gone_at.pop(name, now)) * 1000
                self.emit("usb", "back", f"{hw.usb_label(d)} back after {ms:.0f} ms", (), "usb", ms)
                if speed < d.speed_mbps:
                    self.emit("usb", "glitch", f"{hw.usb_label(d)} came back slower: {usbc.speed_text(speed)} "
                              f"(was {usbc.speed_text(d.speed_mbps)})", self._hint(d), "usb", opens=False)
            elif speed is not None and was is not None and speed != was:
                self.present[name] = speed
                txt = f"{hw.usb_label(d)} changed speed {usbc.speed_text(was)} -> {usbc.speed_text(speed)}"
                if speed < was:
                    self.emit("usb", "drop", txt, (SET1,) if was >= 5000 else (D,), "usb")
                else:
                    self.emit("usb", "back" if speed >= d.speed_mbps else "info", txt, (), "usb")
        if gone_now:
            gone_names = {d.name for d in gone_now}
            tops = [d for d in gone_now if not any(d.name.startswith(o + ".") for o in gone_names if o != d.name)]
            for d in tops:
                below = sum(1 for o in gone_now if o.name.startswith(d.name + "."))
                extra = f" (and {below} device{'s' if below > 1 else ''} below it)" if below else ""
                self.drops += 1
                self.emit("usb", "drop", f"{hw.usb_label(d)} disconnected{extra}", self._hint(d), "usb")
        for name in names:
            if ":" in name or name.startswith("usb") or name in self.base or name in self.seen_new:
                continue
            if self.mon.scope.covers_usb(name):
                self.seen_new.add(name)
                d = usbc.read_usb_device(self.sysfs, name)
                if d:
                    self.emit("usb", "info", f"new USB device: {hw.usb_label(d)} ({usbc.speed_text(d.speed_mbps)})",
                              (), "usb")

    def channels(self):
        missing = [n for n, s in self.present.items() if s is None]
        if missing:
            self.ch.state, self.ch.detail = "LOST", f"{len(missing)} of {len(self.base)} missing"
        else:
            slow = [n for n, d in self.base.items() if (self.present.get(n) or 0) < d.speed_mbps]
            self.ch.state = "ERR" if slow else "OK"
            self.ch.detail = (f"{len(slow)} running slower than at start" if slow
                              else f"all {len(self.base)} present at full speed")
        self.ch.detail += f", {self.drops} drop{'s' if self.drops != 1 else ''}"
        return [self.ch]


class PingThread(threading.Thread):
    """Hammers one USB device with GET_DESCRIPTOR and reports every failure,
    stall or disconnect. Re-opens the device when it comes back."""

    def __init__(self, mon, target: hw.PingTarget, interval_ms: float, stall_ms: float, factory):
        super().__init__(daemon=True, name=f"ping-{target.name}")
        self.mon, self.t = mon, target
        self.interval = interval_ms / 1000
        self.stall_ms = stall_ms
        self.factory = factory
        self.stats = usbio.PingStats(label=target.label)
        self.reference: bytes | None = None
        self.state = "WAIT"
        self.fail_since: float | None = None
        self.fail_count = 0
        self.last_ms = 0.0
        # the dock controller and a panel's touch chip both sit on the USB 2.0 side
        self.hint = {"usb3": (SET1,), "usb2": (D,), "device": (D,), "touch": (D,)}.get(target.role, ())
        role = {"usb3": "USB 3 pairs", "usb2": "USB 2.0 pair", "device": "dock controller",
                "touch": "touch controller"}.get(target.role, "USB")
        self.ch = Channel(f"ping-{target.name}", f"{role} ping", target.label)

    def node(self) -> str | None:
        s = self.mon.sysfs
        base = f"{usbc.USBDEV}/{self.t.name}"
        if s.read_int(f"{base}/idVendor", base=16) != self.t.vid:
            return None
        bus, dev = s.read_int(f"{base}/busnum"), s.read_int(f"{base}/devnum")
        if not bus or not dev:
            return None
        return s.p(f"/dev/bus/usb/{bus:03d}/{dev:03d}")

    def _fail(self, now, err, gone):
        self.fail_count += 1
        if self.fail_since is None:
            self.fail_since = now
            sev = "drop" if gone else "glitch"
            self.mon.emit("usb", sev, f"{self.t.label}: {err}", self.hint, self.ch.key, opens=True)
        self.state = "LOST" if gone else "ERR"

    def _ok(self, now):
        if self.fail_since is not None:
            ms = (now - self.fail_since) * 1000
            self.mon.emit("usb", "back", f"{self.t.label} answering again after {ms:.0f} ms"
                          f" ({self.fail_count} failed)", (), self.ch.key, ms)
            self.fail_since = None
            self.fail_count = 0
        self.state = "OK"

    def run(self):
        p = None
        stop = self.mon.stop_event
        while not stop.is_set():
            now = self.mon.now()
            if p is None:
                node = self.node()
                if node:
                    try:
                        p = self.factory(node, self.t.label, self.stats, self.reference)
                    except OSError as e:
                        self._fail(now, usbio.describe_errno(e.errno), True)
                        p = None
                if p is None:
                    if self.fail_since is None and self.state != "WAIT":
                        self._fail(now, "device gone (disconnected)", True)
                    stop.wait(0.005)
                    continue
            t0 = time.monotonic()
            ok, ms, err = p.ping(timeout_ms=250, stall_ms=self.stall_ms)
            self.last_ms = ms
            if self.reference is None:
                self.reference = p.reference
            now = self.mon.now()
            if ok:
                self._ok(now)
                if err:          # answered, but slowly
                    self.mon.emit("usb", "glitch", f"{self.t.label} {err}", self.hint, self.ch.key)
            else:
                gone = "gone" in err
                self._fail(now, err, gone)
                if gone:
                    p.close()
                    p = None
                    continue
            left = self.interval - (time.monotonic() - t0)
            if left > 0:
                stop.wait(left)
        if p:
            p.close()

    def channels(self):
        st = self.stats
        self.ch.state = self.state
        if self.state == "WAIT":
            self.ch.detail = "waiting for device"
        else:
            self.ch.detail = (f"{st.sent:,} pings, {st.failed} failed, {st.slow} slow, "
                              f"worst {st.max_ms:.1f} ms")
        return [self.ch]


class AuxThread(threading.Thread):
    """DisplayPort link health over AUX: lane lock (100 Hz), symbol errors
    (20 Hz) and link rate/width (4 Hz). AUX itself runs on the SBU wires."""

    def __init__(self, mon, target: hw.AuxTarget):
        super().__init__(daemon=True, name="aux")
        self.mon, self.target = mon, target
        self.aux = dp.Aux(mon.sysfs, target.node)
        self.reads = 0
        self.fails = 0
        self.fail_since: float | None = None
        self.link: dp.DpcdLink | None = None
        self.start_link: dp.DpcdLink | None = None
        self.lane_bad: dict[int, float] = {}
        self.align_bad: float | None = None
        self.sym_prev: list[int | None] | None = None
        self.sym_total = [0, 0, 0, 0]
        self.sym_cor: bool | None = None        # counters clear when read?
        self.sym_saturated = False
        self.ch_link = Channel("dp", "DisplayPort lanes", target.label)
        self.ch_aux = Channel("aux", "DisplayPort AUX", "SBU wires")

    def _aux_fail(self, now):
        self.fails += 1
        if self.fail_since is None:
            self.fail_since = now
            self.mon.emit("aux", "glitch", "DisplayPort AUX stopped answering", (SBU,), "aux", opens=True)

    def _aux_ok(self, now):
        self.reads += 1
        if self.fail_since is not None:
            ms = (now - self.fail_since) * 1000
            self.mon.emit("aux", "back", f"DisplayPort AUX answering again after {ms:.0f} ms", (), "aux", ms)
            self.fail_since = None

    def _lanes(self, now):
        b = self.aux.read(0x202, 4)
        if not b or len(b) < 4:
            self._aux_fail(now)
            return
        self._aux_ok(now)
        n = (self.link.lanes if self.link else 0) or 0
        st = dp.decode_link(b"", None, b)
        for i in range(min(n, 4)):
            s = st.lanes_state[i]
            good = s.cr and s.eq and s.locked
            if not good and i not in self.lane_bad:
                self.lane_bad[i] = now
                what = "lost clock" if not s.cr else ("lost equalization" if not s.eq else "lost symbol lock")
                self.mon.emit("display", "glitch", f"DP lane {i} {what}", (dp_lane_hint(i),), "dp", opens=True)
            elif good and i in self.lane_bad:
                ms = (now - self.lane_bad.pop(i)) * 1000
                self.mon.emit("display", "back", f"DP lane {i} locked again after {ms:.0f} ms", (), "dp", ms)
        if n > 1:
            if not st.aligned and self.align_bad is None and not self.lane_bad:
                self.align_bad = now
                self.mon.emit("display", "glitch", "DP lanes lost alignment", (SET1, SET2), "dp", opens=True)
            elif st.aligned and self.align_bad is not None:
                ms = (now - self.align_bad) * 1000
                self.align_bad = None
                self.mon.emit("display", "back", f"DP lanes aligned again after {ms:.0f} ms", (), "dp", ms)

    def _symbols(self, now):
        v = self.aux.symbol_errors()
        if not v:
            return
        n = (self.link.lanes if self.link else 0) or 0
        if self.sym_prev is None:
            self.sym_prev = v
            if any(x for x in v[:n] if x):
                # Nonzero at start: find out whether reading clears them
                v2 = self.aux.symbol_errors()
                if any(a is not None and b is not None and b < a for a, b in zip(v, v2)):
                    self.sym_cor = True
                elif v2 == v:
                    self.sym_cor = False
                self.sym_prev = v2
            return
        for i in range(min(n, 4)):
            a, b = self.sym_prev[i], v[i]
            if b is None:
                continue
            if b >= dp.SymbolErrorTracker.SATURATED and not self.sym_saturated:
                self.sym_saturated = True
                self.mon.emit("display", "glitch", f"DP lane {i} symbol error counter maxed out",
                              (dp_lane_hint(i),), "dp")
            if a is not None and b < a:
                self.sym_cor = True
            if self.sym_cor:
                new = b
            elif a is None:
                new = 0
            else:
                new = b - a
            if new > 0:
                self.sym_total[i] += new
                self.mon.emit("display", "glitch", f"DP lane {i}: {new} symbol error{'s' if new > 1 else ''}",
                              (dp_lane_hint(i),), "dp")
        self.sym_prev = v

    def _link(self, now):
        b = self.aux.read(0x100, 2)
        if not b:
            return
        lk = dp.decode_link(b, self.aux.byte(0x108), b"")
        if self.start_link is None:
            self.start_link = lk
        elif self.link and (lk.rate, lk.lanes) != (self.link.rate, self.link.lanes):
            sev = "drop" if (lk.lanes or 0) < (self.link.lanes or 0) or (lk.rate or 0) < (self.link.rate or 0) else "info"
            self.mon.emit("display", sev, f"DP link retrained: {self.link.rate_name} x{self.link.lanes}"
                          f" -> {lk.rate_name} x{lk.lanes}", (SET1, SET2) if sev == "drop" else (), "dp")
        self.link = lk

    def run(self):
        stop = self.mon.stop_event
        try:
            self.aux.__enter__()
        except OSError:
            self.ch_aux.state = "OFF"
            return
        try:
            self._link(self.mon.now())
            k = 0
            while not stop.is_set():
                now = self.mon.now()
                self._lanes(now)
                if k % 5 == 0:
                    self._symbols(now)
                if k % 25 == 0:
                    self._link(now)
                k += 1
                stop.wait(0.010)
        finally:
            self.aux.__exit__()

    def channels(self):
        lk = self.link
        if self.fail_since is not None:
            self.ch_link.state = "WAIT"
            self.ch_link.detail = "no answer"
        elif not lk or not lk.lanes:
            self.ch_link.state = "OFF"
            self.ch_link.detail = "link not active"
        else:
            self.ch_link.state = "ERR" if self.lane_bad or self.align_bad else "OK"
            errs = sum(self.sym_total)
            self.ch_link.detail = (f"{lk.rate_name} x{lk.lanes}, "
                                   f"{'lanes unlocked' if self.lane_bad else 'all lanes locked'}, "
                                   f"{errs} symbol error{'s' if errs != 1 else ''}")
        self.ch_aux.state = "ERR" if self.fail_since is not None else ("OK" if self.reads else "WAIT")
        self.ch_aux.detail = f"{self.reads:,} reads, {self.fails} failed"
        return [self.ch_link, self.ch_aux]


class TypecWatcher(Watcher):
    """Attach state, PD contract, battery and the DP hot-plug line."""

    def __init__(self, mon, port: usbc.TypecPort | None, psy: str | None):
        super().__init__(mon)
        self.port = port.name if port else None
        self.psy = psy
        self.partner = bool(port and port.partner.present)
        self.partner_gone: float | None = None
        p0 = usbc.read_power(self.sysfs, psy) if psy else None
        self.online = bool(p0 and p0.online)
        self.volts = p0.volts if p0 else None
        self.start_power = p0
        self.power_gone: float | None = None
        self.battery = usbc.battery_status(self.sysfs)
        self.ac = usbc.any_ac_online(self.sysfs)
        self.ac_gone: float | None = None
        self.hpd = self._hpd()
        self.hpd_low: float | None = None
        self.ch_cc = Channel("cc", "USB-C attach", port.label if port else "no USB-C port info")
        self.ch_pwr = Channel("power", "Power", p0.summary() if p0 else "")

    def _hpd(self) -> str | None:
        if not self.port:
            return None
        base = f"{usbc.TYPEC}/{self.port}-partner"
        for ent in self.sysfs.ls(base):
            v = self.sysfs.read(f"{base}/{ent}/displayport/hpd")
            if v is not None:
                return v
        return None

    def poll(self, now):
        if self.port:
            present = self.sysfs.exists(f"{usbc.TYPEC}/{self.port}-partner")
            if self.partner and not present:
                self.partner_gone = now
                self.emit("power", "drop", "USB-C connection dropped (the other end detached)", (CC,), "cc")
            elif present and not self.partner and self.partner_gone is not None:
                ms = (now - self.partner_gone) * 1000
                self.partner_gone = None
                self.emit("power", "back", f"USB-C reattached after {ms:.0f} ms", (), "cc", ms)
            self.partner = present
            hpd = self._hpd()
            if self.hpd == "yes" and hpd == "no":
                self.hpd_low = now
                self.emit("display", "drop", "DisplayPort hot-plug signal went low", (SBU, CC), "dp")
            elif hpd == "yes" and self.hpd == "no" and self.hpd_low is not None:
                ms = (now - self.hpd_low) * 1000
                self.hpd_low = None
                self.emit("display", "back", f"DisplayPort hot-plug back after {ms:.0f} ms", (), "dp", ms)
            if hpd is not None:
                self.hpd = hpd
        if self.psy:
            p = usbc.read_power(self.sysfs, self.psy)
            if self.online and not p.online:
                self.power_gone = now
                self.emit("power", "drop", "charging through the cable stopped", (VBUS, CC), "power")
            elif p.online and not self.online:
                ms = (now - self.power_gone) * 1000 if self.power_gone is not None else None
                self.power_gone = None
                self.emit("power", "back", "charging again" + (f" after {ms:.0f} ms" if ms else ""),
                          (), "power", ms)
            elif p.online and self.online and p.volts and self.volts and abs(p.volts - self.volts) >= 1:
                self.emit("power", "glitch", f"power contract changed {self.volts:g} V -> {p.volts:g} V",
                          (CC, VBUS), "power")
            self.online = p.online
            if p.volts:
                self.volts = p.volts
            self.ch_pwr.what = p.summary()
        ac = usbc.any_ac_online(self.sysfs)
        if self.ac and not ac and not self.psy:
            self.ac_gone = now
            self.emit("power", "drop", "AC power lost", (VBUS, CC), "power")
        elif ac and not self.ac and self.ac_gone is not None and not self.psy:
            ms = (now - self.ac_gone) * 1000
            self.ac_gone = None
            self.emit("power", "back", f"AC power back after {ms:.0f} ms", (), "power", ms)
        self.ac = ac
        bat = usbc.battery_status(self.sysfs)
        if bat and self.battery and bat != self.battery and bat == "Discharging":
            # with a USB-C power supply to watch, its own drop event is the hiccup
            sev = "glitch" if not self.psy or self.online else "info"
            self.emit("power", sev, f"battery switched to discharging (was {self.battery.lower()})",
                      (VBUS,), "power", opens=False)
        if bat:
            self.battery = bat

    def channels(self):
        out = []
        if self.port:
            self.ch_cc.state = "OK" if self.partner else "LOST"
            self.ch_cc.detail = "attached" if self.partner else "detached"
            out.append(self.ch_cc)
        if self.psy or self.start_power:
            self.ch_pwr.state = "OK" if self.online or not (self.start_power and self.start_power.online) else "LOST"
            self.ch_pwr.detail = ("charging" if self.online else "not charging") + (
                f", battery {self.battery.lower()}" if self.battery else "")
            out.append(self.ch_pwr)
        return out


class DrmWatcher(Watcher):
    """Monitors on the far side: connected / disconnected."""

    def __init__(self, mon, connectors: list[dp.DrmConnector]):
        super().__init__(mon)
        self.names = {c.name: c.edid.label() if c.edid.valid else c.conn for c in connectors if c.connected}
        self.state = {n: True for n in self.names}
        self.gone: dict[str, float] = {}
        self.ch = Channel("mon", "Monitors", ", ".join(self.names.values()) or "none")

    def poll(self, now):
        for name, label in self.names.items():
            st = self.sysfs.read(f"{dp.DRM}/{name}/status")
            up = st == "connected"
            if self.state[name] and not up:
                self.gone[name] = now
                self.emit("display", "drop", f"monitor {label} disconnected", (SET1, SET2, SBU), "mon")
            elif up and not self.state[name]:
                ms = (now - self.gone.pop(name, now)) * 1000
                self.emit("display", "back", f"monitor {label} back after {ms:.0f} ms", (), "mon", ms)
            self.state[name] = up
        # MST monitors come back under new connector names; follow them
        for ent in self.sysfs.ls(dp.DRM):
            if ent in self.names or not re.fullmatch(r"card\d+-(DP|HDMI-A|DVI-D)-\d+", ent):
                continue
            if self.sysfs.read(f"{dp.DRM}/{ent}/status") == "connected":
                e = dp.parse_edid(self.sysfs.read_bytes(f"{dp.DRM}/{ent}/edid"))
                label = e.label() if e.valid else ent.split("-", 1)[1]
                back = [n for n, lb in self.names.items() if lb == label and not self.state[n]]
                self.names[ent] = label
                self.state[ent] = True
                if back:
                    old = back[0]
                    ms = (now - self.gone.pop(old, now)) * 1000
                    self.state[old] = None          # replaced
                    self.emit("display", "back", f"monitor {label} back after {ms:.0f} ms", (), "mon", ms)
                else:
                    self.emit("display", "info", f"monitor {label} connected", (), "mon")

    def channels(self):
        live = [n for n, s in self.state.items() if s]
        lost = [n for n, s in self.state.items() if s is False]
        if not self.names:
            return []
        self.ch.state = "LOST" if lost else "OK"
        self.ch.detail = f"{len(live)} connected" + (f", {len(lost)} lost" if lost else "")
        return [self.ch]


class TbWatcher(Watcher):
    """Thunderbolt/USB4 link: present, lanes and lane speed."""

    def __init__(self, mon, names: list[str]):
        super().__init__(mon)
        self.names = names
        self.links = {n: self._read(n) for n in names}
        self.start = dict(self.links)
        self.gone: dict[str, float] = {}
        self.lane_lost: dict[str, float] = {}
        self.ch = Channel("tb", "Thunderbolt/USB4 link", ", ".join(names))

    def _read(self, name):
        base = f"{tbt.TB}/{name}"
        if not self.sysfs.exists(base):
            return None
        return tbt._link(self.sysfs, base)

    def poll(self, now):
        for n in self.names:
            lk = self._read(n)
            old = self.links.get(n)
            if old and not lk:
                self.gone[n] = now
                self.emit("link", "drop", "Thunderbolt/USB4 link went down", (SET1, SBU, CC), "tb")
            elif lk and not old:
                ms = (now - self.gone.pop(n, now)) * 1000
                self.emit("link", "back", f"Thunderbolt/USB4 link back after {ms:.0f} ms ({lk.protocol()})",
                          (), "tb", ms)
            elif lk and old:
                if lk.lanes < old.lanes:
                    self.lane_lost.setdefault(n, now)
                    self.emit("link", "drop", f"link lost a lane: x{old.lanes} -> x{lk.lanes}", (SET2,), "tb")
                elif lk.lanes > old.lanes:
                    t0 = self.lane_lost.pop(n, None)
                    ms = (now - t0) * 1000 if t0 is not None else None
                    self.emit("link", "back", f"link back to x{lk.lanes}" + (f" after {ms:.0f} ms" if ms else ""),
                              (), "tb", ms)
                if lk.lane_gbps and old.lane_gbps and lk.lane_gbps != old.lane_gbps:
                    slower = lk.lane_gbps < old.lane_gbps
                    self.emit("link", "drop" if slower else "back", f"lane speed {old.lane_gbps} -> {lk.lane_gbps} Gb/s",
                              (SET1, SET2) if slower else (), "tb")
            self.links[n] = lk

    def channels(self):
        lks = [lk for lk in self.links.values() if lk]
        if not self.names:
            return []
        if len(lks) < len(self.names):
            self.ch.state, self.ch.detail = "LOST", "link down"
        else:
            lk = lks[0]
            st = self.start.get(self.names[0])
            worse = st and (lk.lanes < st.lanes or lk.lane_gbps < st.lane_gbps)
            self.ch.state = "ERR" if worse else "OK"
            self.ch.detail = lk.protocol()
        return [self.ch]


class NetWatcher(Watcher):
    """Carrier flaps and error counters of the network links behind the cable."""

    COUNTERS = ("rx_crc_errors", "rx_errors", "tx_errors", "rx_over_errors", "rx_length_errors")

    def __init__(self, mon, ifnames: list[str], net_dir=None):
        super().__init__(mon)
        self.ifs = ifnames
        # where the interfaces are: /sys/class/net, or a function that finds
        # another network namespace's view of it (loopback's far end)
        self.net_dir = net_dir or hw.NET
        self.base = {i: self._read(i) for i in ifnames}
        self.prev = dict(self.base)
        self.gone_at: dict[str, float] = {}
        # thunderbolt-net runs over this cable's high-speed pairs; a dock's USB
        # Ethernet counts errors on the LAN cable, so those are only logged
        self.tbnet = {i: "thunderbolt" in self._driver(i) for i in ifnames}
        self.chs = {i: Channel(f"net-{i}", f"Network {i}",
                               self._driver(i) + ("" if self.tbnet[i] else ", LAN side - not this cable"))
                    for i in ifnames}

    def _dir(self) -> str | None:
        return self.net_dir() if callable(self.net_dir) else self.net_dir

    def _driver(self, i):
        d = self._dir()
        return (self.sysfs.link_name(f"{d}/{i}/device/driver") or "") if d else ""

    def _read(self, i):
        d = self._dir()
        base = f"{d}/{i}"
        if not d or not self.sysfs.exists(base):
            return None
        d = {c: self.sysfs.read_int(f"{base}/statistics/{c}") or 0 for c in self.COUNTERS}
        d["carrier"] = self.sysfs.read_int(f"{base}/carrier")
        d["carrier_changes"] = self.sysfs.read_int(f"{base}/carrier_changes") or 0
        d["rx_bytes"] = self.sysfs.read_int(f"{base}/statistics/rx_bytes") or 0
        return d

    def poll(self, now):
        for i in self.ifs:
            cur, old = self._read(i), self.prev.get(i)
            tb = self.tbnet.get(i, False)
            hints = (SET1, SET2) if tb else ()
            if cur and old:
                if old.get("carrier") and not cur.get("carrier"):
                    self.emit("net", "drop" if tb else "info", f"{i}: network link went down", hints, f"net-{i}")
                elif cur.get("carrier") and old.get("carrier") == 0:
                    self.emit("net", "back", f"{i}: network link back", (), f"net-{i}")
                for c in self.COUNTERS:
                    dlt = cur[c] - old[c]
                    if dlt > 0 and not (c == "rx_errors" and cur["rx_crc_errors"] > old["rx_crc_errors"]):
                        self.emit("net", "glitch" if tb else "info", f"{i}: {dlt} {c.replace('_', ' ')}",
                                  hints, f"net-{i}")
            elif old and not cur:
                # a dock NIC vanishing is a consequence of its USB device dropping (reported there)
                self.gone_at[i] = now
                self.emit("net", "drop" if tb else "info", f"{i}: network interface disappeared", hints, f"net-{i}")
            elif cur and not old and i in self.gone_at:
                ms = (now - self.gone_at.pop(i)) * 1000
                self.emit("net", "back", f"{i}: network interface back after {ms:.0f} ms", (), f"net-{i}", ms)
            self.prev[i] = cur

    def channels(self):
        out = []
        for i, ch in self.chs.items():
            cur, base = self.prev.get(i), self.base.get(i)
            if not cur:
                ch.state, ch.detail = "LOST", "gone"
            else:
                errs = sum(cur[c] - (base or cur)[c] for c in self.COUNTERS)
                flaps = cur["carrier_changes"] - (base or cur)["carrier_changes"]
                ch.state = "OK" if cur.get("carrier") else "OFF"
                ch.detail = ("link up" if cur.get("carrier") else "no link") + f", {errs} errors, {flaps} flaps"
                if errs and self.tbnet.get(i):
                    ch.state = "ERR"
            out.append(ch)
        return out


class ThroughputWatcher:
    """Fed with iperf3 0.1 s intervals; flags dips against the recent median."""

    def __init__(self, mon, label: str = "Throughput"):
        self.mon = mon
        self.label = label
        self.window: deque[float] = deque(maxlen=50)
        self.samples = 0
        self.dips = 0
        self.in_dip: float | None = None
        self.last_bps = 0.0
        self.min_bps: float | None = None
        self.ch = Channel(f"tput-{label}", label, "iperf3, 0.1 s steps")

    def add(self, bps: float) -> None:
        now = self.mon.now()
        self.samples += 1
        self.last_bps = bps
        med = statistics.median(self.window) if len(self.window) >= 10 else None
        if med and med > 100e6 and bps < med * 0.5:
            if self.in_dip is None:
                self.in_dip = now
                self.dips += 1
                self.mon.emit("throughput", "glitch", f"{self.label} dipped to {bps / 1e9:.2f} Gb/s "
                              f"(normal {med / 1e9:.2f})", (SET1, SET2), self.ch.key, opens=True)
        else:
            if self.in_dip is not None:
                ms = (now - self.in_dip) * 1000
                self.mon.emit("throughput", "back", f"{self.label} recovered after {ms:.0f} ms", (), self.ch.key, ms)
                self.in_dip = None
            self.window.append(bps)
        if self.samples > 10:
            self.min_bps = bps if self.min_bps is None else min(self.min_bps, bps)

    def channels(self):
        if not self.samples:
            self.ch.state, self.ch.detail = "WAIT", "starting"
        else:
            self.ch.state = "ERR" if self.in_dip is not None else "OK"
            self.ch.detail = f"{self.last_bps / 1e9:.2f} Gb/s now, {self.dips} dips"
        return [self.ch]


# ------------------------------------------------------------------ monitor
class Monitor:
    def __init__(self, sysfs: Sys, scope: hw.Scope, snap: hw.Snapshot, *, ping_interval_ms: float = 2.0,
                 stall_ms: float = 25.0, pinger_factory=None, use_kernel_events: bool = True):
        self.sysfs = sysfs
        self.scope = scope
        self.t0 = time.monotonic()
        self.wall0 = time.time()
        self.stop_event = threading.Event()
        self.log = EventLog(self.t0)
        self.q: queue.Queue = queue.Queue()
        self.kmsg_lines: deque[str] = deque(maxlen=400)
        self.kmsg_last: dict[str, float] = {}
        self.kmsg_suppressed = 0
        self.uevents = 0
        self.polls = 0
        self.hits: dict[str, set[int]] = {}     # channel key -> hiccups it took part in
        self.thread: threading.Thread | None = None
        port = snap.port(scope.port)
        devs = [d for d in snap.usb if scope.covers_usb(d.name)]
        self.watchers: list[Watcher] = [UsbWatcher(self, devs), TypecWatcher(self, port, scope.psy)]
        mons = [c for c in snap.connected_monitors() if c.name in scope.connectors]
        if mons:
            self.watchers.append(DrmWatcher(self, mons))
        self.slow: list[Watcher] = []
        if scope.tb_names:
            self.watchers.append(TbWatcher(self, scope.tb_names))
        if scope.netifs:
            self.slow.append(NetWatcher(self, scope.netifs))
        factory = pinger_factory or usbio.UsbPinger
        self.pingers = [PingThread(self, t, ping_interval_ms, stall_ms, factory) for t in scope.pings]
        self.auxes = [AuxThread(self, a) for a in scope.auxes]
        self.tputs: list[ThroughputWatcher] = []
        self.kmsg = events.Kmsg(sysfs) if use_kernel_events else None
        self.uev = events.Uevents() if use_kernel_events and sysfs.root == "/" else None
        self.usb_ctrl = self._controllers()

    # -- helpers
    def now(self) -> float:
        return time.monotonic() - self.t0

    def emit(self, kind, severity, text, hints=(), source="", duration_ms=None, opens=None):
        """opens: this loss will be closed by a later "back" from the same
        source (default: every "drop" is such a loss)."""
        self.q.put(Event(t=self.now(), wall=time.time(), kind=kind, severity=severity, text=text,
                         hints=tuple(hints), source=source, duration_ms=duration_ms,
                         opens=(severity == "drop") if opens is None else opens))

    def _controllers(self) -> set[str]:
        """PCI names of the USB controllers that serve the scope, for kmsg filtering."""
        out = set()
        for ent in self.sysfs.ls(usbc.USBDEV):
            m = re.fullmatch(r"usb(\d+)", ent)
            if not m:
                continue
            bus = int(m.group(1))
            if bus in self.scope.usb_buses or any(r.startswith(f"{bus}-") for r in self.scope.usb_roots):
                path = self.sysfs.resolve(f"{usbc.USBDEV}/{ent}") or ""
                pci = [p for p in path.split("/")
                       if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.\d", p)]
                if pci:
                    out.add(pci[-1])
        return out

    def enable_throughput(self, label: str = "Throughput") -> ThroughputWatcher:
        w = ThroughputWatcher(self, label)
        self.tputs.append(w)
        return w

    # -- kernel log
    def _kmsg_relevant(self, line: events.KmsgLine) -> bool:
        if not line.kind:
            return False
        txt = line.text
        m = re.match(r"usb (\d+-[\d.]+):", txt)
        if m:
            return self.scope.covers_usb(m.group(1))
        m = re.match(r"(r8152|cdc_ether|cdc_ncm|ax88179\w*) (\d+-[\d.]+)", txt)
        if m:
            return self.scope.covers_usb(m.group(2))
        m = re.match(r"xhci_hcd (\S+):", txt)
        if m:
            return not self.usb_ctrl or m.group(1) in self.usb_ctrl
        return True

    def _handle_kmsg(self, lines):
        for ln in lines:
            self.kmsg_lines.append(f"[{ln.ts:10.3f}] {ln.text}")
            if not self._kmsg_relevant(ln):
                continue
            key = ln.kind + re.sub(r"\d+", "#", ln.text)[:60]
            now = self.now()
            if now - self.kmsg_last.get(key, -9) < 1.0:
                self.kmsg_suppressed += 1
                continue
            self.kmsg_last[key] = now
            hints = {"usb": (), "display": (), "link": (), "power": (CC,), "net": ()}.get(ln.kind, ())
            sev = "glitch"
            if "disconnect" in ln.text.lower() and ln.kind == "usb":
                sev = "info"       # UsbWatcher reports the disconnect itself
            self.emit(ln.kind if ln.kind != "link" else "link", sev, f"kernel: {ln.text[:160]}", hints, "kmsg")

    # -- main loop
    def start(self) -> None:
        for p in self.pingers:
            p.start()
        for a in self.auxes:
            a.start()
        self.thread = threading.Thread(target=self._run, daemon=True, name="monitor")
        self.thread.start()

    def _run(self):
        rlist = []
        kmsg_poll = False
        if self.kmsg and self.kmsg.fileno() >= 0:
            try:
                if stat.S_ISCHR(os.fstat(self.kmsg.fileno()).st_mode):
                    rlist.append(self.kmsg)
                else:
                    kmsg_poll = True
            except OSError:
                pass
        if self.uev and self.uev.fileno() >= 0:
            rlist.append(self.uev)
        next_fast = next_slow = 0.0
        while not self.stop_event.is_set():
            now = time.monotonic()
            timeout = max(0.0, min(next_fast, next_slow) - now)
            trigger = False
            if rlist:
                try:
                    ready, _, _ = select.select(rlist, [], [], timeout)
                except (OSError, ValueError):
                    ready = []
            else:
                self.stop_event.wait(timeout)
                ready = []
            if self.uev in ready:
                evs = self.uev.read()
                self.uevents += len(evs)
                trigger = bool(evs)
            if self.kmsg in ready or kmsg_poll:
                self._handle_kmsg(self.kmsg.read())
            now = time.monotonic()
            if trigger or now >= next_fast:
                rel = now - self.t0
                for w in self.watchers:
                    try:
                        w.poll(rel)
                    except Exception as e:                # keep watching whatever happens
                        self.emit("log", "info", f"watcher error: {e!r}", (), "monitor")
                self.polls += 1
                next_fast = now + FAST_S
            if now >= next_slow:
                for w in self.slow:
                    try:
                        w.poll(now - self.t0)
                    except Exception as e:
                        self.emit("log", "info", f"watcher error: {e!r}", (), "monitor")
                next_slow = now + SLOW_S
            self._drain()
        self._drain()

    def _drain(self):
        while True:
            try:
                ev = self.q.get_nowait()
            except queue.Empty:
                return
            inc = self.log.add(ev)
            if inc:
                self.hits.setdefault(ev.source, set()).add(inc.n)

    def stop(self) -> None:
        self.stop_event.set()
        for th in [*self.pingers, *self.auxes, self.thread]:
            if th and th.is_alive():
                th.join(timeout=1.0)
        self._drain()
        if self.kmsg:
            self.kmsg.close()
        if self.uev:
            self.uev.close()

    # -- views
    def channels(self) -> list[Channel]:
        out = []
        for p in self.pingers:
            out += p.channels()
        for a in self.auxes:
            out += a.channels()
        for w in [*self.watchers, *self.slow]:
            out += w.channels()
        for t in self.tputs:
            out += t.channels()
        for ch in out:
            ch.events = len(self.hits.get(ch.key, ()))
        return out

    def rates(self) -> str:
        secs = max(self.now(), 0.001)
        pings = sum(p.stats.sent for p in self.pingers)
        aux = sum(a.reads for a in self.auxes)
        bits = [f"sysfs {self.polls / secs:.0f}/s"]
        if pings:
            bits.append(f"USB {pings / secs:.0f}/s")
        if aux:
            bits.append(f"AUX {aux / secs:.0f}/s")
        return ", ".join(bits)

    def summary(self) -> "WiggleSummary":
        incs = list(self.log.incidents)
        verdict = "FAIL" if any(i.worst == "drop" for i in incs) else ("CHECK" if incs else "PASS")
        hints: dict[str, int] = {}
        for i in incs:
            for h in i.hints():
                hints[h] = hints.get(h, 0) + 1
        return WiggleSummary(seconds=self.now(), incidents=incs, channels=self.channels(),
                             pings=[p.stats for p in self.pingers],
                             symbol_errors=[a.sym_total[:(a.link.lanes if a.link else 0) or 0] for a in self.auxes],
                             verdict=verdict, hint_counts=hints, events=list(self.log.events))


@dataclass
class WiggleSummary:
    seconds: float
    incidents: list[Incident]
    channels: list[Channel]
    pings: list[usbio.PingStats]
    symbol_errors: list[list[int]]
    verdict: str
    hint_counts: dict[str, int]
    events: list[Event]

    def headline(self) -> str:
        n = len(self.incidents)
        dur = fmt_duration(self.seconds)
        if not n:
            return f"No hiccups in {dur} of wiggling"
        drops = sum(1 for i in self.incidents if i.worst == "drop")
        return (f"{n} hiccup{'s' if n > 1 else ''} in {dur}"
                + (f" ({drops} dropout{'s' if drops > 1 else ''})" if drops else " (no full dropouts)"))

    def suspects(self) -> str:
        if not self.hint_counts:
            return ""
        ranked = sorted(self.hint_counts.items(), key=lambda kv: -kv[1])
        return ", ".join(f"{HINT_TEXT.get(h, h)} ({c}x)" for h, c in ranked)

    def to_dict(self) -> dict:
        return {
            "seconds": round(self.seconds, 1), "verdict": self.verdict, "headline": self.headline(),
            "suspects": self.suspects(),
            "incidents": [{"n": i.n, "at_s": round(i.start, 3), "worst": i.worst, "summary": i.summary(),
                           "hints": i.hints(),
                           "events": [{"t": round(e.t, 3), "kind": e.kind, "severity": e.severity,
                                       "text": e.text, "ms": e.duration_ms} for e in i.events]}
                          for i in self.incidents],
            "channels": [{"label": c.label, "what": c.what, "state": c.shown, "detail": c.detail,
                          "hiccups": c.events} for c in self.channels],
            "pings": [{"label": p.label, "sent": p.sent, "failed": p.failed, "slow": p.slow,
                       "worst_ms": round(p.max_ms, 2), "avg_ms": round(p.avg_ms, 3)} for p in self.pings],
            "symbol_errors": self.symbol_errors,
        }


def fmt_duration(s: float) -> str:
    s = int(round(s))
    if s < 60:
        return f"{s} s"
    return f"{s // 60} min {s % 60:02d} s"
