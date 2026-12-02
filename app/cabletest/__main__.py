"""cabletest entry point.

  cabletest                 full-screen tester (what the boot stick runs on tty1)
  cabletest --text          plain-text quick test (+ --wiggle N for a wiggle test)
  cabletest --dump          print what the tester sees, as JSON
  cabletest --sim wd19      run against simulated hardware (wd19 wd15 tbdock pc2pc panel empty)
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time

from . import __version__, flows, hw, results, sim, ui
from .app import SETTLE_S, App
from .sysfs import Runner, Sys


def build(args) -> tuple[flows.Ctx, Results, object]:
    s = None
    if args.sim:
        s = sim.make(args.sim)
        sysfs = Sys(s.root)
        ctx = flows.Ctx(sysfs=sysfs, runner=sim.FakeRunner(s), pinger_factory=sim.FakePinger, sim=True)
        ctx.opts.kernel_events = True          # reads the fake /dev/kmsg; no netlink in a fake root
        if args.inject == "auto":
            s.auto_inject(args.inject_every)
    else:
        sysfs = Sys(args.root)
        ctx = flows.Ctx(sysfs=sysfs, runner=Runner())
    ctx.opts.ping_ms = args.ping_ms
    ctx.opts.stall_ms = args.stall_ms
    ctx.opts.light_displays = not args.no_light
    return ctx, results.Results(sysfs, ctx.runner), s


Results = results.Results


def to_jsonable(o):
    if dataclasses.is_dataclass(o):
        return {k: to_jsonable(v) for k, v in dataclasses.asdict(o).items()}
    if isinstance(o, dict):
        return {str(k): to_jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [to_jsonable(v) for v in o]
    if isinstance(o, bytes):
        return o.hex()
    return o


def text_mode(ctx: flows.Ctx, res: Results, args) -> int:
    app = App(ctx, res)
    print(f"cabletest {__version__} - {flows.host_info(ctx.sysfs)[0]}")
    det, sig, since = None, None, time.monotonic()
    end = time.monotonic() + args.wait
    while True:
        snap = hw.take(ctx.sysfs)
        app.keep_links(snap)
        det = flows.detect(snap, app.boot_usb)
        now = time.monotonic()
        if (det.signature if det else None) != sig:
            sig, since = (det.signature if det else None), now
        # same rule as the full-screen tester: wait until the connection has settled
        if (det and now - since >= SETTLE_S) or now > end:
            break
        time.sleep(0.25)
    if not det:
        print("Nothing detected on the cable.")
        return 2
    print(f"Detected: {det.title} ({det.reason})")
    printed: set[int] = set()

    def print_steps(final=False):
        with app.sess.lock:
            steps = list(app.sess.steps)
        for s in steps:
            if id(s) not in printed and (final or s.state != "run"):
                printed.add(id(s))
                print(f"  [{ui.TAG.get(s.state, s.state)}] {s.name}: {s.detail}")

    app.start_test(det)
    while app.state == "run":
        print_steps()
        time.sleep(0.1)
    print_steps(final=True)
    print()
    print(results.report_text(app.report or {}))
    print(app.saved)
    rc = 0 if (app.report or {}).get("verdict") == "PASS" else 1
    if args.wiggle:
        print(f"\nWiggle test for {args.wiggle:g} s - flex the cable now (Ctrl+C stops early)")
        app.start_wiggle()
        seen = 0
        try:
            stop_at = time.monotonic() + args.wiggle
            next_links = 0.0
            while time.monotonic() < stop_at:
                evs = list(app.wiggle.mon.log.events)
                for e in evs[seen:]:
                    print(f"  {e.clock()} +{e.t:7.3f}s {e.severity:6s} {e.text}")
                seen = len(evs)
                if time.monotonic() >= next_links:     # re-approve a dock that dropped and came back
                    next_links = time.monotonic() + 1.0
                    app.keep_links(hw.take(ctx.sysfs))
                time.sleep(0.1)
        except KeyboardInterrupt:
            pass
        app.stop_wiggle()
        print()
        print(results.report_text(app.report or {}))
        # the save runs in a thread; give it a moment
        for _ in range(50):
            if app.saved != "saving...":
                break
            time.sleep(0.1)
        print(app.saved)
        rc = 0 if (app.report or {}).get("verdict") == "PASS" else 1
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cabletest", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="/", help="read hardware from this root instead of / (tests)")
    ap.add_argument("--sim", metavar="SCENARIO", help="simulated hardware: " + " ".join(sim.SCENARIOS))
    ap.add_argument("--inject", choices=["none", "auto"], default="none", help="(sim) random cable faults")
    ap.add_argument("--inject-every", type=float, default=8.0, help="(sim) seconds between faults")
    ap.add_argument("--text", action="store_true", help="plain text instead of the full-screen UI")
    ap.add_argument("--wait", type=float, default=30, help="(text) seconds to wait for a connection")
    ap.add_argument("--wiggle", type=float, metavar="SECONDS", help="(text) run a wiggle test after the quick test")
    ap.add_argument("--dump", action="store_true", help="print what the tester sees as JSON and exit")
    ap.add_argument("--screens", action="store_true", help="(sim) print every screen as text and exit")
    ap.add_argument("--ping-ms", type=float, default=2.0, help="USB ping interval in the wiggle test (ms)")
    ap.add_argument("--stall-ms", type=float, default=25.0, help="USB answer slower than this counts as a hiccup")
    ap.add_argument("--no-light", action="store_true", help="never drive displays with a test pattern")
    ap.add_argument("--version", action="version", version=f"cabletest {__version__}")
    args = ap.parse_args(argv)

    ctx, res, s = build(args)
    peer_srv = None
    if s and args.sim == "pc2pc" and sim.free_port(5299):
        peer_srv = sim.FakePeer()
        peer_srv.start()
    try:
        if args.dump:
            snap = hw.take(ctx.sysfs)
            det = flows.detect(snap, set())
            out = {"snapshot": to_jsonable(snap), "detection": to_jsonable(det)}
            if det:
                out["scope"] = to_jsonable(flows.build_scope(ctx, snap, det, set()))
            json.dump(out, sys.stdout, indent=1, default=str)
            print()
            return 0
        if args.screens:
            return screens(ctx, res)
        if args.text or not sys.stdout.isatty():
            return text_mode(ctx, res, args)
        app = App(ctx, res)
        if os.environ.get("TERM") in (None, "", "dumb"):
            os.environ["TERM"] = "linux"
        ui.run_curses(app)
        return 0
    finally:
        if peer_srv:
            peer_srv.stop()
        if s:
            s.cleanup()


def screens(ctx: flows.Ctx, res: Results) -> int:
    """Render each screen once (simulator), for checking layouts."""
    app = App(ctx, res)
    app.last_snap = 0
    app.tick()
    print(ui.render_text(app, 30, 100))
    if not app.det:
        return 0
    app.start_test(app.det)
    while app.state == "run":
        time.sleep(0.2)
    print(ui.render_text(app, 34, 100))
    app.start_wiggle()
    time.sleep(1.5)
    print(ui.render_text(app, 34, 100))
    app.stop_wiggle()
    time.sleep(0.5)
    print(ui.render_text(app, 40, 100))
    return 0


if __name__ == "__main__":
    sys.exit(main())
