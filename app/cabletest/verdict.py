"""Which conductors of the cable were proven good, and the overall verdict."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

OK, FAIL, WARN, UNTESTED, INFO = "OK", "FAIL", "WARN", "--", "INFO"

NAMES = {
    "set1": "High-speed pairs, set 1 (TX1/RX1)",
    "set2": "High-speed pairs, set 2 (TX2/RX2)",
    "sbu": "SBU1/SBU2 (sideband, DP AUX)",
    "d": "D+/D- (USB 2.0 pair)",
    "cc": "CC (configuration channel)",
    "vbus": "VBUS/GND (power)",
    "emarker": "E-marker chip (VCONN)",
}
ORDER = ["set1", "set2", "sbu", "d", "cc", "vbus", "emarker"]


@dataclass
class Conductor:
    key: str
    status: str
    how: str

    @property
    def name(self) -> str:
        return NAMES.get(self.key, self.key)


@dataclass
class PeripheralFacts:
    """Everything a dock / panel / display test learned, in plain values."""
    partner: bool = False                 # Type-C partner detected
    typec_known: bool = True              # this PC reports Type-C port state at all
    usb3_mbps: float = 0                  # fastest SuperSpeed device behind the cable
    usb3_label: str = ""
    usb2_mbps: float = 0                  # a USB 2.0 device (or the USB 2.0 half of a hub)
    usb2_label: str = ""
    usb3_expected: bool = False           # we saw only half of a USB 3 hub, or a known USB 3 dock
    usb2_expected: bool = False
    dp_altmode: bool = False              # DisplayPort alternate mode entered
    dp_pin: str | None = None             # C / D / E
    dp_lanes: int = 0                     # trained lanes (DPCD)
    dp_rate: str = ""
    dp_lane_ok: list[bool] = field(default_factory=list)
    dp_symbol_errors: list[int] = field(default_factory=list)
    aux_ok: bool | None = None            # None = not tried
    monitors: int = 0
    tb_lanes: int = 0                     # Thunderbolt dock link width (0 = not a TB dock)
    tb_text: str = ""
    power_in_w: float | None = None       # we charge from the cable
    power_text: str = ""
    we_source: bool = False
    emarker: str = ""
    emarker_present: bool = False
    emarker_current_a: float | None = None
    ping_failed: int = 0
    ping_sent: int = 0
    usb3_ping_failed: int = 0             # failed requests to the USB 3 device / USB 2.0 device
    power_in_a: float | None = None
    captive_cable: bool = False           # docks: the cable belongs to the dock
    usb2_ping_failed: int = 0


def _fails(n: int) -> str:
    return f", but {n} request{'s' if n != 1 else ''} failed" if n else ""


def peripheral(f: PeripheralFacts) -> list[Conductor]:
    rows: list[Conductor] = []
    # ---- set 1: single-lane USB 3 always uses it; DP lanes 2-3; TB lane 0
    if f.tb_lanes:
        rows.append(Conductor("set1", OK, f"Thunderbolt link up ({f.tb_text})"))
    elif f.usb3_mbps >= 5000:
        rows.append(Conductor("set1", WARN if f.usb3_ping_failed else OK,
                              f"USB 3 at {f.usb3_mbps / 1000:g} Gb/s ({f.usb3_label}){_fails(f.usb3_ping_failed)}"))
    elif f.dp_lanes >= 4 and len(f.dp_lane_ok) >= 4:
        good = f.dp_lane_ok[2] and f.dp_lane_ok[3]
        rows.append(Conductor("set1", OK if good else FAIL,
                              "DP lanes 2-3 locked" if good else "DP lanes 2-3 did not lock"))
    elif f.usb3_expected:
        rows.append(Conductor("set1", FAIL, "the USB 3 side never connected (only USB 2.0 came up)"))
    else:
        rows.append(Conductor("set1", UNTESTED, "nothing on this cable used these wires"))
    # ---- set 2: DP lanes 0-1 (pin C/D/E), TB lane 1
    if f.tb_lanes:
        rows.append(Conductor("set2", OK if f.tb_lanes >= 2 else FAIL,
                              "link bonded on both lanes" if f.tb_lanes >= 2
                              else "link came up on one lane only (x1)"))
    elif f.dp_lanes >= 1 and f.dp_lane_ok:
        good = all(f.dp_lane_ok[:min(2, f.dp_lanes)])
        errs = sum(f.dp_symbol_errors[:2]) if f.dp_symbol_errors else 0
        st = OK if good and not errs else (WARN if good else FAIL)
        how = (f"DP lanes 0-1 locked at {f.dp_rate}" if good else "DP lanes 0-1 did not lock")
        if errs:
            how += f", {errs} symbol errors"
        rows.append(Conductor("set2", st, how))
    elif f.dp_altmode and f.monitors:
        rows.append(Conductor("set2", FAIL, "DisplayPort mode is on but the link never trained"))
    else:
        rows.append(Conductor("set2", UNTESTED, "no display link used these wires"))
    # ---- SBU: DP AUX in alt mode, USB4/TB sideband
    if f.tb_lanes:
        rows.append(Conductor("sbu", OK, "Thunderbolt sideband works (link came up)"))
    elif f.aux_ok:
        rows.append(Conductor("sbu", OK, "DisplayPort AUX answered"))
    elif f.aux_ok is False and f.dp_altmode:
        rows.append(Conductor("sbu", FAIL, "DisplayPort AUX did not answer"))
    elif f.dp_altmode and f.monitors:
        rows.append(Conductor("sbu", OK, "monitor EDID was read over AUX"))
    else:
        rows.append(Conductor("sbu", UNTESTED, "no display or Thunderbolt link"))
    # ---- D+/D-
    if f.usb2_mbps:
        rows.append(Conductor("d", WARN if f.usb2_ping_failed else OK,
                              f"USB 2.0 at {f.usb2_mbps:g} Mb/s ({f.usb2_label}){_fails(f.usb2_ping_failed)}"))
    elif f.usb2_expected:
        rows.append(Conductor("d", FAIL, "the USB 2.0 side never connected"))
    else:
        rows.append(Conductor("d", UNTESTED, "no USB 2.0 device behind the cable"))
    # ---- CC
    anything = any(r.status == OK for r in rows) or f.power_in_w
    if f.partner:
        rows.append(Conductor("cc", OK, "the other end was detected"))
    elif anything:
        rows.append(Conductor("cc", OK, "connection came up (needs CC)"))
    elif f.typec_known:
        rows.append(Conductor("cc", FAIL, "the other end was never detected"))
    else:
        rows.append(Conductor("cc", UNTESTED, "this PC doesn't report USB-C state"))
    # ---- VBUS/GND
    if f.power_in_w:
        rows.append(Conductor("vbus", OK, f"charging through the cable: {f.power_text}"))
    elif f.we_source and f.partner:
        rows.append(Conductor("vbus", INFO, "this PC powers the other end (current not measurable)"))
    else:
        rows.append(Conductor("vbus", UNTESTED, "no power flowing through the cable"))
    # ---- e-marker
    if f.emarker_present:
        rows.append(Conductor("emarker", INFO, f.emarker))
    elif f.power_in_a and f.power_in_a > 3.0:
        # over 3 A needs a cable that is rated for it: a 5 A e-marker, unless
        # the cable is part of the dock (then the dock vouches for it)
        if f.captive_cable:
            rows.append(Conductor("emarker", INFO, f"{f.power_in_a:g} A flows, so the dock treats its cable as "
                                                  "rated over 3 A (built-in dock cables may have no chip)"))
        else:
            rows.append(Conductor("emarker", OK, f"present: {f.power_in_a:g} A needs a 5 A e-marked cable"))
    else:
        rows.append(Conductor("emarker", UNTESTED, f.emarker or "not readable on this PC"))
    return rows


def pc2pc(lanes: int, lane_gbps: int, link_text: str, both_usb4: bool, partner: bool,
          power_in_w: float | None, power_text: str, emarker: str, emarker_present: bool) -> list[Conductor]:
    rows = []
    if lanes:
        rows.append(Conductor("set1", OK, f"lane 0 of the link is up ({link_text})"))
        if lanes >= 2:
            rows.append(Conductor("set2", OK, "lane 1 is up (link bonded x2)"))
        else:
            rows.append(Conductor("set2", FAIL if both_usb4 else WARN,
                                  "link is x1: lane 1 (set 2) did not come up" if both_usb4
                                  else "link is x1 (older Thunderbolt hosts may not bond lanes)"))
        rows.append(Conductor("sbu", OK, "link came up (needs the sideband wires)"))
    else:
        rows.append(Conductor("set1", FAIL, "no Thunderbolt/USB4 link"))
        rows.append(Conductor("set2", UNTESTED, "no link"))
        rows.append(Conductor("sbu", UNTESTED, "no link"))
    rows.append(Conductor("d", UNTESTED, "can't be tested between two PCs"))
    rows.append(Conductor("cc", OK if (lanes or partner) else FAIL,
                          "the other PC was detected" if (lanes or partner) else "the other PC was never detected"))
    if power_in_w:
        rows.append(Conductor("vbus", OK, f"one PC charges the other: {power_text}"))
    else:
        rows.append(Conductor("vbus", UNTESTED, "neither PC charges the other"))
    rows.append(Conductor("emarker", INFO if emarker_present else UNTESTED, emarker or "not readable on this PC"))
    return rows


def loop(lanes: int, link_text: str, same_controller: bool, usb4: bool, partners: bool,
         power_w: float | None, power_text: str, emarker: str, emarker_present: bool) -> list[Conductor]:
    """A cable from one of this PC's Thunderbolt/USB4 ports to another."""
    rows = []
    if lanes:
        rows.append(Conductor("set1", OK, f"lane 0 of the link is up ({link_text})"))
        if lanes >= 2:
            rows.append(Conductor("set2", OK, "lane 1 is up (link bonded x2)"))
        elif same_controller:
            rows.append(Conductor("set2", UNTESTED, "both ports are on one controller, which runs a loop on lane 0 "
                                                    "only: use ports on different controllers"))
        else:
            rows.append(Conductor("set2", FAIL if usb4 else WARN,
                                  "link is x1: lane 1 (set 2) did not come up" if usb4
                                  else "link is x1 (older Thunderbolt controllers may not bond lanes)"))
        rows.append(Conductor("sbu", OK, "link came up (needs the sideband wires)"))
    else:
        rows.append(Conductor("set1", FAIL, "no Thunderbolt/USB4 link"))
        rows.append(Conductor("set2", UNTESTED, "no link"))
        rows.append(Conductor("sbu", UNTESTED, "no link"))
    rows.append(Conductor("d", UNTESTED, "can't be tested in a loop (both ends are this PC's USB host ports)"))
    rows.append(Conductor("cc", OK if (lanes or partners) else FAIL,
                          "both ports detected the cable" if (lanes or partners) else "the ports never saw each other"))
    if power_w:
        rows.append(Conductor("vbus", OK, f"one port powers the other: {power_text}"))
    else:
        rows.append(Conductor("vbus", UNTESTED, "a PC doesn't power itself through a loop"))
    rows.append(Conductor("emarker", INFO if emarker_present else UNTESTED, emarker or "not readable on this PC"))
    return rows


def chromebook(lanes: int, link_text: str, attached: bool, power_ok: bool, power_text: str,
               emarker: str, emarker_present: bool) -> list[Conductor]:
    """A Chromebook (or any computer that isn't running the tester) on the other end."""
    rows = []
    if lanes:
        rows.append(Conductor("set1", OK, f"lane 0 of the USB4 link is up ({link_text})"))
        rows.append(Conductor("set2", OK, "lane 1 is up (link bonded x2)") if lanes >= 2 else
                    Conductor("set2", WARN, "link is x1: lane 1 (set 2) didn't come up, or the Chromebook "
                                            "doesn't bond lanes with another computer"))
        rows.append(Conductor("sbu", OK, "link came up (needs the sideband wires)"))
    else:
        why = "no USB4 link (normal: most Chromebook ports are USB 3, which needs a USB device at one end)"
        rows += [Conductor("set1", UNTESTED, why), Conductor("set2", UNTESTED, why),
                 Conductor("sbu", UNTESTED, "no USB4 link or display")]
    rows.append(Conductor("d", UNTESTED, "two computers don't exchange USB data"))
    rows.append(Conductor("cc", OK if attached else FAIL, "the Chromebook was detected and negotiated over CC"
                          if attached else "the Chromebook was never detected"))
    rows.append(Conductor("vbus", OK if power_ok else UNTESTED, power_text))
    rows.append(Conductor("emarker", INFO if emarker_present else UNTESTED, emarker or "not readable on this PC"))
    return rows


def link_speed(lane_gbps: int, lanes: int, hosts_lane_max: int | None, cable_lane_max: int | None,
               lanes_possible: int = 2) -> tuple[str, str]:
    """How fast the cable went, against what both ends and its e-marker allow.

    Returns (status, text). The status is WARN only when there is evidence
    the cable underperforms: both ends and the cable's own e-marker are rated
    for faster lanes than the link trained at. A cable that isn't rated for
    more (or whose rating we can't read) gets INFO."""
    total = lane_gbps * lanes
    if not total:
        return UNTESTED, "no link"
    top = hosts_lane_max * lanes_possible if hosts_lane_max else None
    if hosts_lane_max and lane_gbps < hosts_lane_max:
        if cable_lane_max and cable_lane_max > lane_gbps:
            return WARN, (f"{total} Gb/s, but the cable's e-marker claims {cable_lane_max * lanes_possible} Gb/s and "
                          f"both ends support {top} Gb/s: the cable is likely worn or damaged")
        if cable_lane_max:
            return INFO, (f"{total} Gb/s: all its e-marker claims ({cable_lane_max * lanes_possible} Gb/s); "
                          f"both ends could do {top} Gb/s")
        return INFO, (f"{total} Gb/s, while both ends support {top} Gb/s: the cable is rated for "
                      f"{total} Gb/s, or it is a faster cable that can't hold full speed")
    if top and total >= top:
        return OK, f"{total} Gb/s, the most both ends support"
    return OK, f"{total} Gb/s"


def overall(rows: list[Conductor], warnings: list[str] | None = None, wiggle_verdict: str | None = None) -> str:
    if any(r.status == FAIL for r in rows) or wiggle_verdict == "FAIL":
        return "FAIL"
    if any(r.status == WARN for r in rows) or warnings or wiggle_verdict == "CHECK":
        return "CHECK"
    return "PASS"


def rows_to_dict(rows: list[Conductor]) -> list[dict]:
    return [dict(asdict(r), name=r.name) for r in rows]
