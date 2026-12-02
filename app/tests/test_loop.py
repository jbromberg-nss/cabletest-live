"""Loopback (a cable from one of this PC's ports to another), PC-to-PC role
negotiation, and stopping the wiggle test from the keyboard."""
import os
import threading
import time
import unittest

from cabletest import flows, hw, monitor as m, results, sim, ui, verdict
from cabletest.app import App
from tests.util import detect, simulated, wait_until


def rows(rep):
    return {c["key"]: c["status"] for c in rep["conductors"]}


def lines(rep):
    return dict(rep["lines"])


class LoopTest(unittest.TestCase):
    def test_two_controllers(self):
        with simulated("loop") as (s, ctx):
            snap, det = detect(ctx)
            self.assertEqual(det.kind, "loop")
            self.assertIn(" to ", det.title)
            loop = flows.LoopNet(ctx)
            rep = flows.run_loop(ctx, flows.Session(), loop, det)
            self.assertEqual(rep["verdict"], "PASS", rep["notes"])
            r = rows(rep)
            self.assertEqual(r["set1"], verdict.OK)
            self.assertEqual(r["set2"], verdict.OK)
            self.assertEqual(r["d"], verdict.UNTESTED)
            self.assertEqual(r["emarker"], verdict.INFO)
            self.assertGreater(rep["throughput"]["fwd"], 10)
            self.assertIn("different controllers", lines(rep)["Controllers"])
            self.assertIn("40 Gb/s, the most both ends support", lines(rep)["Max speed"])
            # the far end sits in its own namespace, next to the iperf3 server
            calls = ctx.runner.calls
            self.assertIn(["ip", "link", "set", "dev", "thunderbolt1", "netns", loop.NS], calls)
            self.assertTrue(any(c[:4] == ["ip", "netns", "exec", loop.NS] and "-s" in c for c in calls))
            self.assertEqual((loop.a_name, loop.b_name), ("ctloopa", "ctloopb"))
            self.assertIsNotNone(loop.far_counters())
            names = {x.name: x.netif for x in hw.take(ctx.sysfs).xdomains}
            self.assertEqual(names, {"0-1": "ctloopa", "1-1": None})

            # wiggle: traffic across the loop, both ends' counters watched
            snap = hw.take(ctx.sysfs)
            sc = flows.build_scope(ctx, snap, det, set())
            self.assertEqual(sc.netifs, ["ctloopa"])
            w = flows.Wiggle(ctx, det, sc, snap, loop=loop)
            w.start()
            self.assertTrue(wait_until(lambda: all(t.samples > 10 for t in w.mon.tputs), 5))
            s.net_errors(3, "ctloopb")
            time.sleep(0.6)
            summ = w.stop()
            self.assertEqual([t.label for t in w.mon.tputs], ["Throughput A -> B", "Throughput B -> A"])
            self.assertEqual(len(summ.incidents), 1, [i.summary() for i in summ.incidents])
            self.assertIn("ctloopb", summ.incidents[0].summary())
            self.assertEqual(summ.incidents[0].hints(), [m.SET1, m.SET2])

            # unplugged: the namespace goes, the far end's interface comes back
            loop.teardown()
            self.assertIn(["ip", "netns", "del", loop.NS], ctx.runner.calls)
            self.assertTrue(os.path.isdir(ctx.sysfs.p("/sys/class/net/ctloopb")))

    def test_same_controller(self):
        with simulated("loop-same") as (s, ctx):
            snap, det = detect(ctx)
            self.assertEqual(det.kind, "loop")
            rep = flows.run_loop(ctx, flows.Session(), flows.LoopNet(ctx), det)
            r = rows(rep)
            self.assertEqual(r["set1"], verdict.OK)
            self.assertEqual(r["set2"], verdict.UNTESTED)
            self.assertNotEqual(rep["verdict"], "FAIL")
            self.assertIn("one lane", lines(rep)["Max speed"])
            self.assertTrue(any("Test PC to PC" in n for n in rep["notes"]), rep["notes"])

    def test_one_end_only(self):
        with simulated("loop") as (s, ctx):
            s.t.rm("/sys/bus/thunderbolt/devices/1-1")
            s.t.rm("/sys/class/net/thunderbolt1")
            snap, det = detect(ctx)
            self.assertIn("waiting for the other end", det.title)
            stop = threading.Event()
            stop.set()                                     # don't wait for the other end
            rep = flows.run_loop(ctx, flows.Session(), flows.LoopNet(ctx), det, stop)
            self.assertEqual(rep["verdict"], "CHECK")
            self.assertIn("one port only", rep["headline"])

    def test_app_runs_loop(self):
        with simulated("loop") as (s, ctx):
            app = App(ctx, results.Results(ctx.sysfs, ctx.runner))
            app.tick()
            self.assertEqual(app.det.kind, "loop")
            self.assertEqual(app.loop.a_name, "ctloopa")    # network set up as soon as the loop shows
            self.assertIn("Loopback", ui.render_text(app, 30, 100))
            app.start_test(app.det)
            self.assertTrue(wait_until(lambda: app.state == "result", 15))
            self.assertEqual(app.report["kind"], "loop")
            self.assertEqual(app.report["verdict"], "PASS", app.report["notes"])
            app.start_wiggle()
            self.assertEqual(app.state, "wiggle")
            self.assertIsNotNone(app.wiggle.target)
            app.stop_wiggle()
            self.assertEqual(app.state, "result")


@unittest.skipUnless(sim.free_port(5299), "port 5299 busy")
class Pc2PcRolesTest(unittest.TestCase):
    def run_with(self, hello):
        fake = sim.FakePeer(hello)
        self.assertTrue(fake.start())
        try:
            with simulated("pc2pc") as (s, ctx):
                snap, det = detect(ctx)
                net = flows.Pc2Pc(ctx, lambda msg: None)
                return flows.run_pc2pc(ctx, flows.Session(), net, det), net, ctx
        finally:
            fake.stop()

    def test_other_pc_goes_first(self):
        rep, _, _ = self.run_with({"op": "busy", "why": "the other PC is already running the test"})
        self.assertIsNone(rep)

    def test_other_pc_in_wiggle_test(self):
        rep, _, _ = self.run_with({"op": "busy", "wiggle": True, "why": "a wiggle test is running"})
        self.assertFalse(rep["throughput"])
        self.assertTrue(any("wiggle test" in n for n in rep["notes"]), rep["notes"])

    def test_emarker_read_by_other_pc(self):
        rep, net, ctx = self.run_with({"cable": "USB4 40 Gb/s, 5 A e-marker", "cable_present": True,
                                       "cable_lane_gbps": 20})
        self.assertEqual(rep["verdict"], "PASS", rep["notes"])
        self.assertTrue(rep["cable"].endswith(flows.READ_BY_PEER))
        self.assertEqual(rows(rep)["emarker"], verdict.INFO)
        self.assertIn("the most both ends support", lines(rep)["Max speed"])
        self.assertIn("Roles", [st["name"] for st in rep["steps"]])

        # the other PC shows the same result from its side
        me = {"host": "Dell Inc. Latitude 5450", "serial": "SIMPEER", "port": "port1",
              "port_label": "USB-C port 1 (right side)", "port_text": "USB-C port 1 (right side), plug flipped"}
        out = flows.mirror_report(rep, me)
        self.assertEqual(out["host"], "Dell Inc. Latitude 5450")
        self.assertEqual(out["cable"], "USB4 40 Gb/s, 5 A e-marker")
        self.assertEqual(out["throughput"]["fwd"], rep["throughput"]["rev"])
        self.assertEqual(out["throughput"]["rev"], rep["throughput"]["fwd"])
        self.assertIn("SIMTAG1", lines(out)["Other PC"])
        self.assertEqual(lines(out)["Port"], me["port_text"])
        self.assertEqual(lines(out)["Cable"], "USB4 40 Gb/s, 5 A e-marker")
        names = [st["name"] for st in out["steps"]]
        self.assertEqual(names.index("Throughput other -> this PC"), [st["name"] for st in rep["steps"]].index(
            "Throughput this PC -> other"))
        self.assertTrue(any("Test run by the other PC" in n for n in out["notes"]))

    def test_slower_than_cable_and_hosts(self):
        rep, _, _ = self.run_with({"cable": "USB4 80 Gb/s e-marker", "cable_present": True, "cable_lane_gbps": 40,
                                   "max_lane_gbps": 40})
        self.assertIn("40 Gb/s", lines(rep)["Max speed"])            # the sim link: 2 x 20 Gb/s
        self.assertEqual(rep["verdict"], "PASS", rep["notes"])       # this PC tops out at 20 Gb/s lanes


class NegotiationTest(unittest.TestCase):
    def app(self, ctx):
        a = App(ctx, results.Results(ctx.sysfs, ctx.runner))
        a.tick()
        a.net.local_uuid = "10000000-0000-0000-0000-00000000aaaa"
        return a

    def test_hello_while_busy(self):
        with simulated("pc2pc") as (s, ctx):
            app = self.app(ctx)
            app.state = "wiggle"
            self.assertEqual(app.on_peer_message({"op": "hello", "uuid": "f"})["op"], "busy")
            # both started at once: the lower Thunderbolt ID keeps going
            app.state, app.cur_det = "run", app.det
            r = app.on_peer_message({"op": "hello", "uuid": "20000000-0000-0000-0000-00000000bbbb"})
            self.assertEqual(r["op"], "busy")
            self.assertEqual(app.state, "run")
            # ... and the higher one gives way and follows
            r = app.on_peer_message({"op": "hello", "uuid": "00000000-0000-0000-0000-000000000001"})
            self.assertEqual(r["op"], "hello")
            self.assertEqual(app.state, "peer")
            self.assertTrue(app.stop_worker.is_set())
            # its own (cancelled) run is dropped, the other PC's result is shown
            app.finish({"kind": "pc2pc", "verdict": "FAIL", "headline": "mine"})
            self.assertEqual(app.state, "peer")
            app.on_peer_message({"op": "result", "report": {"kind": "pc2pc", "verdict": "PASS", "headline": "theirs",
                                                            "lines": [], "notes": [], "throughput": {"fwd": 1.0}}})
            self.assertEqual(app.state, "result")
            self.assertEqual(app.report["headline"], "theirs")

    def test_ready_restarts_the_driver(self):
        with simulated("pc2pc") as (s, ctx):
            app = self.app(ctx)
            started = []
            app.start_test = lambda det=None: started.append(det)
            app.state = "result"
            app.report = {"kind": "pc2pc", "throughput": {}}
            app.on_peer_message({"op": "ready", "uuid": "00000000-0000-0000-0000-000000000001"})
            self.assertEqual(started, [])                     # the other PC drives
            app.on_peer_message({"op": "ready", "uuid": "20000000-0000-0000-0000-00000000bbbb"})
            self.assertEqual(len(started), 1)
            app.report = {"kind": "pc2pc", "throughput": {"fwd": 18.0}}
            app.on_peer_message({"op": "ready", "uuid": "20000000-0000-0000-0000-00000000bbbb"})
            self.assertEqual(len(started), 1)                 # already tested properly


class WiggleKeysTest(unittest.TestCase):
    def test_w_starts_and_stops(self):
        with simulated("wd19") as (s, ctx):
            app = App(ctx, results.Results(ctx.sysfs, ctx.runner))
            app.tick()
            app.key("w")
            self.assertEqual(app.state, "wiggle")
            app.key("w")                                    # double tap: keeps running
            self.assertEqual(app.state, "wiggle")
            app.key_guard_until = 0
            app.key("w")
            self.assertTrue(app.stopping)
            self.assertIn("Stopping", ui.render_text(app, 30, 100))
            self.assertTrue(wait_until(lambda: app.state == "result" and not app.stopping, 10))
            self.assertIsNotNone(app.report["wiggle"])
            app.key("w")                                    # pressed once too often: ignored
            app.key("enter")
            self.assertEqual(app.state, "result")
            self.assertIsNone(app.worker)
            app.key_guard_until = 0
            app.key("w")
            self.assertEqual(app.state, "wiggle")
            app.stop_wiggle()


class ChromebookTest(unittest.TestCase):
    def test_quick_test_and_wiggle(self):
        with simulated("chromebook") as (s, ctx):
            snap, det = detect(ctx)
            self.assertEqual(det.kind, "chromebook")
            rep = flows.run_chromebook(ctx, flows.Session(), det)
            self.assertEqual(rep["verdict"], "PASS", rep["notes"])
            r = rows(rep)
            self.assertEqual((r["cc"], r["vbus"], r["emarker"]), (verdict.OK, verdict.OK, verdict.INFO))
            self.assertEqual((r["set1"], r["d"]), (verdict.UNTESTED, verdict.UNTESTED))
            self.assertIn("the Chromebook powers this PC", lines(rep)["Power"])
            sc = flows.build_scope(ctx, snap, det, set())
            self.assertEqual(sc.auxes, [])
            w = flows.Wiggle(ctx, det, sc, snap)
            w.start()
            time.sleep(0.3)
            s.partner_blip(1, 0.15)
            time.sleep(0.4)
            summ = w.stop()
            self.assertEqual(len(summ.incidents), 1, [i.summary() for i in summ.incidents])
            self.assertIn(m.CC, summ.incidents[0].hints())

    def test_drop_during_quick_test(self):
        with simulated("chromebook") as (s, ctx):
            snap, det = detect(ctx)
            threading.Timer(0.2, s.partner_blip, (1, 0.1)).start()
            rep = flows.run_chromebook(ctx, flows.Session(), det)
            self.assertEqual(rep["verdict"], "CHECK")
            self.assertIn("the USB-C connection dropped", rep["notes"])

    def test_c_key_when_not_recognised(self):
        with simulated("chromebook") as (s, ctx):
            # no Google ID: looks like any other computer
            s.t.attrs("/sys/class/typec/port1-partner/identity", id_header=f"0x{(2 << 23) | (1 << 31):08x}")
            app = App(ctx, results.Results(ctx.sysfs, ctx.runner))
            app.tick()
            self.assertEqual(app.det.kind, "pc2pc")
            app.key("c")
            self.assertEqual(app.det.kind, "chromebook")
            self.assertTrue(wait_until(lambda: app.state == "result", 10))
            self.assertEqual(app.report["kind"], "chromebook")
            app.last_snap = 0
            app.tick()
            self.assertEqual(app.det.kind, "chromebook")     # sticks until unplugged
            s.t.rm("/sys/class/typec/port1-partner")
            app.last_snap = 0
            app.tick()
            self.assertIsNone(app.chromebook_port)


class LinkSpeedTest(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(verdict.link_speed(20, 2, 20, 20)[0], verdict.OK)
        self.assertIn("the most both ends", verdict.link_speed(20, 2, 20, 20)[1])
        st, txt = verdict.link_speed(10, 2, 20, 20)
        self.assertEqual(st, verdict.WARN)
        self.assertIn("worn or damaged", txt)
        self.assertEqual(verdict.link_speed(10, 2, 20, 10)[0], verdict.INFO)
        self.assertEqual(verdict.link_speed(10, 2, 20, None)[0], verdict.INFO)
        self.assertEqual(verdict.link_speed(0, 0, 20, 20)[0], verdict.UNTESTED)
        self.assertEqual(verdict.link_speed(20, 2, None, None), (verdict.OK, "40 Gb/s"))


class DockNoMonitorTest(unittest.TestCase):
    def test_message(self):
        with simulated("wd15") as (s, ctx):
            s.aux["/dev/drm_dp_aux2"][0] = 0                 # nothing answers: no monitor on the dock
            s.write_aux("/dev/drm_dp_aux2")
            s.t.attrs("/sys/class/drm/card1-DP-5", status="disconnected", enabled="disabled")
            snap, det = detect(ctx)
            rep = flows.run_peripheral(ctx, flows.Session(), snap, det, set())
            self.assertIn("no monitor is active", lines(rep)["Display"])
            self.assertTrue(any("connect a monitor to the dock" in n for n in rep["notes"]), rep["notes"])


class ResultNamesTest(unittest.TestCase):
    def test_unique(self):
        with simulated("empty") as (s, ctx):
            r = results.Results(ctx.sysfs, ctx.runner)
            rep = {"kind": "dock", "started": 1763500000.0, "serial": "ABC", "verdict": "PASS", "lines": [],
                   "conductors": [], "notes": [], "wiggle": None}
            r.save(rep)
            r.save(rep)
            r.save(dict(rep, wiggle={"headline": "No hiccups", "verdict": "PASS"}))
            d = ctx.sysfs.p(f"/stick/{results.DIRNAME}")
            txt = sorted(f for f in os.listdir(d) if f.endswith(".txt"))
            self.assertEqual(len(txt), 3, txt)
            self.assertTrue(any(f.endswith("_dock_ABC-2.txt") for f in txt), txt)
            self.assertTrue(any("_dock-wiggle_ABC" in f for f in txt), txt)


if __name__ == "__main__":
    unittest.main()
