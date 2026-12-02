"""The tester's state machine: waiting -> quick test -> results -> wiggle test,
plus the PC-to-PC peer agent. The screen (ui.py) only draws this state and
forwards keys."""
from __future__ import annotations

import threading
import time
import traceback

from . import dp, flows, hw, peer, tbt, usbc
from .results import Results

SETTLE_S = 2.5            # connection must be stable this long before a test starts
UNPLUG_S = 2.0            # results go back to "waiting" after the cable is out this long
PASSIVE_WAIT_S = 25       # PC to PC: the higher-UUID PC waits this long for the other to drive
LINK_WAIT_S = 45          # PC to PC: the other PC is there but no link yet (it may still be booting)
READY_EVERY_S = 5         # PC to PC: the waiting PC tells the other one it is ready this often
KEY_GUARD_S = 1.0         # after a wiggle test stops, ignore the stop key repeated for this long


class App:
    def __init__(self, ctx: flows.Ctx, results: Results):
        self.ctx = ctx
        self.results = results
        self.sess = flows.Session()
        self.lock = threading.RLock()
        self.state = "wait"                  # wait / run / peer / result / wiggle / details / confirm
        self.prev_state = "wait"
        self.snap = hw.take(ctx.sysfs)
        self.boot_usb = {d.name for d in self.snap.usb}
        self.det: flows.Detection | None = None
        self.det_sig = None
        self.det_since = time.monotonic()
        self.cur_det: flows.Detection | None = None
        self.tested_sig = None
        self.empty_since: float | None = None
        self.auto = True
        self.worker: threading.Thread | None = None
        self.stop_worker = threading.Event()
        self.report: dict | None = None
        self.wiggle: flows.Wiggle | None = None
        self.wiggle_by_peer = False
        self.saved = ""
        self.toast = ""
        self.toast_until = 0.0
        self.flash_until = 0.0
        self.beep_pending = False
        self.scroll = 0
        self.confirm: str | None = None
        self.last_snap = 0.0
        self.last_flush = time.monotonic()
        self.peer_host = ""
        self.quit = False
        self.stopping = False                  # a wiggle test is being stopped
        self.key_guard_until = 0.0             # ignore repeated Enter/W until then
        self.last_ready = 0.0
        self.chromebook_port: str | None = None  # the user said (C) a Chromebook is on this port
        self.tb_refused: dict[str, str] = {}   # Thunderbolt devices the kernel wouldn't approve -> why
        self.net = flows.Pc2Pc(ctx, self.on_peer_message)
        self.loop = flows.LoopNet(ctx)
        self.loop.reset()                      # left over from before a crash restart
        if not ctx.sim:
            self.net.start()

    # ------------------------------------------------------------ helpers
    def say(self, text: str, secs: float = 4.0):
        self.toast, self.toast_until = text, time.monotonic() + secs

    def _hiccup(self, inc):
        self.flash_until = time.monotonic() + 0.7
        self.beep_pending = True

    # -------------------------------------------------------------- tick
    def tick(self):
        now = time.monotonic()
        with self.lock:
            busy = self.state == "run" and self.cur_det is not None and self.cur_det.kind not in ("pc2pc", "loop")
            period = 0.5 if self.state in ("wait", "result", "details") else 1.0
            if not busy and now - self.last_snap >= period:
                self.snap = hw.take(self.ctx.sysfs)
                self.last_snap = now
                self.keep_links(self.snap)
                det = self._chromebook_override(flows.detect(self.snap, self.boot_usb))
                sig = det.signature if det else None
                if sig != self.det_sig:
                    self.det_sig, self.det_since = sig, now
                self.det = det
                self._auto(now)
            if self.state == "run" and self.worker and not self.worker.is_alive():
                self.worker = None
            self._ready(now)
            if now - self.last_flush > 10 and self.results.pending():
                self.last_flush = now
                msg = self.results.flush_pending()
                if msg:
                    self.say(msg)

    def keep_links(self, snap: hw.Snapshot):
        """What Windows' Thunderbolt service would do: approve Thunderbolt devices
        (no PCIe tunnel otherwise) and keep the PC-to-PC network up."""
        here = {d.name for d in snap.tbdevs}
        for name in [n for n in self.tb_refused if n not in here]:
            del self.tb_refused[name]           # unplugged: try again when it's back
        for d in snap.tbdevs:
            if d.authorized == "0" and d.name not in self.tb_refused:
                err = tbt.approve(self.ctx.sysfs, d.name)
                if err:
                    self.tb_refused[d.name] = err
        try:
            self.net.keep_net(snap)
            if snap.loop_xdomains:
                self.loop.ensure(snap)          # also repairs it after the link dropped and came back
            self.loop.tidy(snap, busy=self.state in ("run", "wiggle") and bool(self.cur_det)
                           and self.cur_det.kind == "loop")
        except OSError:
            pass

    def _chromebook_override(self, det: flows.Detection | None) -> flows.Detection | None:
        """Keep treating the port as a Chromebook (C key) until it is unplugged."""
        if not self.chromebook_port:
            return det
        forced = flows.chromebook_detection(self.snap, self.chromebook_port, "chosen with C")
        if not forced:
            self.chromebook_port = None
            return det
        return forced

    def test_as_chromebook(self):
        port = self.det.port if self.det else None
        det = flows.chromebook_detection(self.snap, port, "chosen with C") or \
            flows.chromebook_detection(self.snap, None, "chosen with C")
        if not det:
            self.say("Plug the Chromebook's USB-C cable into this PC first")
            return
        self.chromebook_port = det.port
        self.det, self.det_sig = det, det.signature
        self.start_test(det)

    def _ready(self, now: float):
        """PC to PC, on the PC that waits for the other to drive: say we're up,
        so a PC that finished its test before this one booted runs it again."""
        det = self.det
        if self.state != "wait" or not det or det.signature[0] != "pc2pc" or self.net.lower \
                or not self.net.peer_ip or now - self.last_ready < READY_EVERY_S or self.ctx.sim:
            return
        self.last_ready = now
        threading.Thread(target=self._send, args=({"op": "ready", "uuid": self.net.local_uuid},),
                         daemon=True).start()

    def _we_drive(self, msg: dict) -> bool:
        """The PC with the lower Thunderbolt ID sends and measures."""
        theirs, ours = msg.get("uuid"), self.net.local_uuid
        if theirs and ours:
            return tbt.lower_uuid_is(ours, theirs)
        return self.net.lower

    def _tested_pc2pc(self) -> bool:
        rep = self.report
        return bool(rep and rep.get("kind") == "pc2pc" and rep.get("throughput"))

    def _auto(self, now: float):
        det = self.det
        if self.state == "result":
            if det is None:
                if self.empty_since is None:
                    self.empty_since = now
                elif now - self.empty_since >= UNPLUG_S:
                    self.state, self.tested_sig, self.empty_since = "wait", None, None
                return
            self.empty_since = None
        if self.state not in ("wait", "result") or not det or not self.auto:
            return
        if det.signature == self.tested_sig or now - self.det_since < SETTLE_S:
            return
        if det.kind == "pc2pc":
            if det.signature[0] == "pc2pc-wait" and now - self.det_since < LINK_WAIT_S:
                return                       # give the Thunderbolt link time to come up
            if det.signature[0] == "pc2pc" and not self.net.lower and now - self.det_since < PASSIVE_WAIT_S:
                return                       # the other PC drives; wait for its hello
        self.start_test(det)

    # -------------------------------------------------------------- tests
    def start_test(self, det: flows.Detection | None = None):
        det = det or self.det
        if not det:
            self.say("Nothing detected on the cable yet")
            return
        if self.worker and self.worker.is_alive():
            return
        self.cur_det = det
        self.tested_sig = det.signature
        self.sess.reset(det.title)
        self.state = "run"
        self.scroll = 0
        self.stop_worker.clear()
        snap = self.snap

        def job():
            try:
                if det.kind == "pc2pc":
                    rep = flows.run_pc2pc(self.ctx, self.sess, self.net, det, self.stop_worker,
                                          send_status=self._send_status, loop=self.loop)
                elif det.kind == "loop":
                    rep = flows.run_loop(self.ctx, self.sess, self.loop, det, self.stop_worker)
                elif det.kind == "chromebook":
                    rep = flows.run_chromebook(self.ctx, self.sess, det, self.stop_worker)
                else:
                    rep = flows.run_peripheral(self.ctx, self.sess, snap, det, self.boot_usb, self.stop_worker)
            except Exception as e:
                rep = flows.new_report(self.ctx, det, snap.port(det.port))
                rep.update(verdict="CHECK", headline=f"The test crashed: {e!r}",
                           notes=traceback.format_exc().splitlines()[-6:])
                self.sess.note(traceback.format_exc())
            if rep is None:                  # the other PC runs the test and sends the results here
                with self.lock:
                    if self.state == "run":
                        self.state = "peer"
                return
            self.finish(rep)
        self.worker = threading.Thread(target=job, daemon=True, name="test")
        self.worker.start()

    def finish(self, rep: dict, send_to_peer: bool = True, source: str = "worker"):
        """source: "worker" (our own test) or "peer" (results the other PC sent)."""
        if source == "worker" and self.stop_worker.is_set() and self.state != "run":
            return                               # cancelled, or the other PC took over
        self.saved = "saving..."
        with self.lock:
            self.report = rep
            if self.state in ("run", "peer"):
                self.state = "result"
                self.scroll = 0
        try:
            self.saved = self.results.save(rep)
        except Exception as e:                       # never lose the screen over a save problem
            self.saved = f"not saved: {e!r}"
        if send_to_peer and rep.get("kind") == "pc2pc" and self.net.peer_ip and not self.ctx.sim:
            threading.Thread(target=self._send, args=({"op": "result", "report": rep},), daemon=True).start()

    def cancel(self):
        self.stop_worker.set()
        self.state = "wait"
        self.tested_sig = self.det_sig

    def _send_status(self, client: peer.PeerClient, text: str):
        if client and client.sock:
            client.request({"op": "status", "text": text, "steps": self.sess.export_steps(),
                            "title": self.sess.title}, timeout=3)

    def _send(self, msg: dict) -> dict | None:
        c = peer.PeerClient(self.net.peer_ip)
        if not c.connect(5):
            return None
        try:
            return c.request(msg, timeout=10)
        finally:
            c.close()

    # ------------------------------------------------------------ wiggle
    def start_wiggle(self, by_peer: bool = False):
        det = self.det or self.cur_det
        if not det:
            self.say("Plug something in first: nothing to watch")
            return
        if self.wiggle:
            return
        snap = hw.take(self.ctx.sysfs)
        if det.kind == "loop":
            try:
                self.loop.ensure(snap)              # traffic across the loop while it's wiggled
            except OSError:
                pass
            snap = hw.take(self.ctx.sysfs)
        scope = flows.build_scope(self.ctx, snap, det, self.boot_usb)
        w = flows.Wiggle(self.ctx, det, scope, snap,
                         self.net if det.kind == "pc2pc" and not by_peer else None, on_hiccup=self._hiccup,
                         loop=self.loop)
        self.wiggle = w
        self.wiggle_by_peer = by_peer
        self.cur_det = det
        self.state = "wiggle"
        self.key_guard_until = time.monotonic() + 0.6     # a double-tapped W doesn't stop it right away
        w.start()

    def request_stop_wiggle(self):
        """Stop from a key press. Stopping takes a moment (the load and the
        other PC wind down), so it runs in the background while the screen
        says so, and repeated presses are ignored."""
        if self.stopping or not self.wiggle or time.monotonic() < self.key_guard_until:
            return
        self.stopping = True

        def job():
            try:
                self.stop_wiggle()
            finally:
                self.stopping = False
                self.key_guard_until = time.monotonic() + KEY_GUARD_S
        threading.Thread(target=job, daemon=True, name="wiggle-stop").start()

    def stop_wiggle(self) -> dict | None:
        w = self.wiggle
        if not w:
            return None
        summary = w.stop()
        self.wiggle = None
        snap = hw.take(self.ctx.sysfs)
        rep = flows.wiggle_report(self.ctx, w.det, summary, self.report, snap, w.peer_summary)
        self.report = rep
        self.tested_sig = self.det_sig
        self.key_guard_until = time.monotonic() + KEY_GUARD_S
        self.state = "result"
        self.scroll = 0
        self.saved = "saving..."
        threading.Thread(target=lambda: setattr(self, "saved", self.results.save(rep)), daemon=True).start()
        return summary.to_dict()

    # ------------------------------------------------------- peer agent
    def on_peer_message(self, msg: dict) -> dict | None:
        op = msg.get("op")
        if op == "hello":
            self.peer_host = f"{msg.get('host', '')} {msg.get('serial', '')}".strip()
            with self.lock:
                if self.state == "wiggle":
                    return {"op": "busy", "wiggle": True, "why": "a wiggle test is running on the other PC"}
                if self.state == "run" and self.cur_det and self.cur_det.kind == "pc2pc":
                    if self._we_drive(msg):
                        # both PCs started at once: this one goes first and sends the results
                        return {"op": "busy", "why": "the other PC is already running the test"}
                    self.stop_worker.set()          # the other PC goes first
                if self.state in ("wait", "result", "run", "peer"):
                    det = self.det if self.det and self.det.kind == "pc2pc" else \
                        flows.Detection("pc2pc", "PC to PC", None, "peer", ("pc2pc",))
                    self.cur_det = det
                    self.tested_sig = det.signature
                    self.sess.reset(f"PC to PC: test run by {self.peer_host or 'the other PC'}")
                    self.state = "peer"
            return self.net.hello(self.ctx.sysfs, hw.take(self.ctx.sysfs))
        if op == "ready":
            with self.lock:
                if self.state in ("wait", "result") and self.auto and self.det and self.det.kind == "pc2pc" \
                        and self._we_drive(msg) and not self._tested_pc2pc():
                    self.start_test(self.det)
            return {"op": "ok"}
        if op == "status":
            with self.sess.lock:
                self.sess.status = msg.get("text", "")
                self.sess.steps = [flows.Step(s["name"], s["state"], s["detail"]) for s in msg.get("steps", [])]
            return {"op": "ok"}
        if op == "result":
            rep = flows.mirror_report(dict(msg.get("report") or {}),
                                      self.net.me(self.ctx.sysfs, hw.take(self.ctx.sysfs)))
            with self.lock:
                if self.state != "wiggle":
                    self.state = "peer"
            self.finish(rep, send_to_peer=False, source="peer")
            return {"op": "ok"}
        if op == "wiggle_start":
            with self.lock:
                if self.state != "wiggle":
                    self.start_wiggle(by_peer=True)
            return {"op": "ok"}
        if op == "wiggle_stop":
            with self.lock:
                if self.wiggle and self.wiggle_by_peer:
                    return {"op": "ok", "summary": self.stop_wiggle()}
            return {"op": "ok"}
        if op == "ping":
            return {"op": "pong"}
        return {"op": "error", "error": f"unknown op {op}"}

    # -------------------------------------------------------------- keys
    def key(self, k: str):
        """k: 'enter', 'esc', 'up', 'down', 'pgup', 'pgdn', or a lowercase letter."""
        if self.confirm:
            if k == "y":
                what, self.confirm = self.confirm, None
                self.power(what)
            elif k in ("n", "esc", "enter"):
                self.confirm = None
            return
        st = self.state
        if k in ("up", "down", "pgup", "pgdn", "home"):
            step = {"up": -1, "down": 1, "pgup": -10, "pgdn": 10}.get(k, 0)
            self.scroll = 0 if k == "home" else max(0, self.scroll + step)
            return
        if st == "wiggle":
            if k in ("enter", "esc", " ", "q", "w"):
                self.request_stop_wiggle()
            return
        if st == "result" and k in ("enter", "w", " ") and time.monotonic() < self.key_guard_until:
            return                               # the key that stopped the wiggle test, pressed twice
        if st == "details":
            if k in ("esc", "d", "enter", "q"):
                self.state = self.prev_state
                self.scroll = 0
            return
        if st == "run":
            if k == "esc":
                self.cancel()
            return
        if k == "enter":
            self.start_test()
        elif k == "w":
            self.start_wiggle()
        elif k == "c":
            self.test_as_chromebook()
        elif k == "d":
            self.prev_state, self.state, self.scroll = st, "details", 0
        elif k == "esc" and st == "result":
            self.state = "wait"
        elif k == "a":
            self.auto = not self.auto
            self.say("Automatic testing " + ("on" if self.auto else "off"))
        elif k == "p":
            self.confirm = "poweroff"
        elif k == "r":
            self.confirm = "reboot"
        elif k == "s":
            self.ctx.runner.run(["chvt", "2"], timeout=3)
        elif k == "q" and self.ctx.sim:
            self.quit = True

    def power(self, what: str):
        if self.ctx.sim:
            self.quit = True
            return
        self.say("Shutting down..." if what == "poweroff" else "Restarting...", 30)
        self.ctx.runner.run(["systemctl", what], timeout=10)

    # --------------------------------------------------------- details
    def details(self) -> list[str]:
        s = self.snap
        out = [f"Tester {flows.__version__}   kernel {flows.platform.release()}   "
               f"{flows.host_info(self.ctx.sysfs)[0]} {flows.host_info(self.ctx.sysfs)[1]}", ""]
        out.append("USB-C ports:")
        for p in s.ports:
            out.append(f"  {p.label}: {usbc.pretty_port_state(p)}")
            out.append(f"     data {p.data_role}, power {p.power_role}, orientation {p.orientation}, "
                       f"op mode {p.power_op_mode}, usb ports {', '.join(p.usb_ports) or '-'}")
            if p.partner.present:
                pr = p.partner
                out.append(f"     partner: {pr.kind or '?'}, PD {pr.pd_revision or '-'}, VID "
                           f"{usbc.short_hex(pr.vid)}, altmodes: "
                           + ", ".join(f"{a.name}{' (active)' if a.active else ''}"
                                       f"{' pin ' + a.dp_pin_assignment if a.dp_pin_assignment else ''}"
                                       for a in pr.altmodes))
            out.append(f"     cable: {p.cable.summary()}" + (f"; {p.cable.tbt3}" if p.cable.tbt3 else ""))
            if p.power.psy:
                out.append(f"     power: {p.power.summary()} [{p.power.psy}]")
        if not s.ports:
            out.append("  (none reported: this PC has no UCSI/Type-C driver data)")
        out.append("")
        out.append("Thunderbolt / USB4:")
        for r in s.routers:
            out.append(f"  host {r.name}: {r.kind} {r.vendor} {r.device} NVM {r.nvm_version or '-'}; ports "
                       + ", ".join(f"{u.name}={u.link}->{u.typec_port or '?'}" for u in r.usb4_ports))
        for x in s.xdomains:
            out.append(f"  other PC {x.name}: {x.vendor} {x.device}, {x.link.protocol()}, net {x.netif or '-'}")
        for d in s.tbdevs:
            out.append(f"  device {d.name}: {d.vendor} {d.device}, {d.link.protocol()}, authorized {d.authorized}")
        if not (s.routers or s.xdomains or s.tbdevs):
            out.append("  (none)")
        out.append("")
        out.append("Displays:")
        for c in s.external_connectors():
            out.append(f"  {c.name}: {c.status}{' ' + c.edid.label() if c.edid.valid else ''}"
                       f"{'  aux ' + c.aux + ' (' + (c.aux_name or '') + ')' if c.aux else ''}"
                       f"{'  typec ' + c.typec_port if c.typec_port else ''}")
        out.append("")
        out.append("USB devices:")
        for d in sorted(s.usb, key=lambda d: d.name):
            ext = " [behind Thunderbolt]" if d.busnum in s.external_buses else ""
            out.append(f"  {d.name:12s} {d.vid:04x}:{d.pid:04x} {usbc.speed_text(d.speed_mbps):>9s}  "
                       f"{hw.usb_label(d)}{ext}")
        out.append("")
        out.append("Network:")
        for n in s.netifs.values():
            out.append(f"  {n.name}: {n.driver} carrier {n.carrier} {n.speed or ''} usb {n.usb_dev or '-'}")
        if self.det:
            out += ["", f"Detected: {self.det.mode_name}: {self.det.title} ({self.det.reason})"]
        out += ["", "Session log:"] + [f"  {ln}" for ln in list(self.sess.log)[-60:]]
        return out
