"""End-to-end runs against the simulated hardware in cabletest.sim."""
import dataclasses
import os
import threading
import time
import unittest

from cabletest import flows, hw, monitor as m, sim, verdict
from tests.util import detect, simulated, wait_until


class DetectTest(unittest.TestCase):
    def test_wd19(self):
        with simulated("wd19") as (s, ctx):
            snap, det = detect(ctx)
            self.assertEqual((det.kind, det.port), ("dock", "port1"))
            self.assertEqual(det.title, "Dell WD19-series dock")
            sc = flows.build_scope(ctx, snap, det, set())
            self.assertEqual(sorted(sc.usb_roots), ["1-3", "3-1"])
            self.assertEqual([t.role for t in sc.pings], ["usb3", "usb2", "device"])
            self.assertEqual([t.name for t in sc.pings], ["3-1", "1-3", "1-3.3"])
            self.assertEqual([a.node for a in sc.auxes], ["/dev/drm_dp_aux2"])
            self.assertEqual(sc.pin_assignment, "D")
            self.assertEqual(sc.netifs, ["enx001122"])
            self.assertTrue(sc.psy.endswith("USBC000:002"))
            self.assertFalse(sc.covers_usb("1-6"))          # the webcam is not on the cable
            self.assertTrue(sc.covers_usb("3-1.1.2"))

    def test_wd15(self):
        with simulated("wd15") as (s, ctx):
            _, det = detect(ctx)
            self.assertEqual(det.kind, "dock")
            self.assertIn("WD15", det.title)

    def test_tbdock(self):
        with simulated("tbdock") as (s, ctx):
            snap, det = detect(ctx)
            self.assertEqual(det.kind, "tbdock")
            self.assertIn("WD19TB", det.title)
            sc = flows.build_scope(ctx, snap, det, set())
            self.assertEqual(sc.usb_buses, [5, 6])
            self.assertEqual(sc.tb_names, ["0-3"])
            self.assertTrue(sc.covers_usb("6-1.2"))

    def test_panel(self):
        with simulated("panel") as (s, ctx):
            snap, det = detect(ctx)
            self.assertEqual((det.kind, det.port), ("panel", "port0"))
            sc = flows.build_scope(ctx, snap, det, set())
            self.assertIn("touch", [t.role for t in sc.pings])

    def test_pc2pc(self):
        with simulated("pc2pc") as (s, ctx):
            snap, det = detect(ctx)
            self.assertEqual(det.kind, "pc2pc")
            sc = flows.build_scope(ctx, snap, det, set())
            self.assertEqual(sc.tb_names, ["0-1"])
            self.assertEqual(sc.netifs, ["thunderbolt0"])

    def test_empty(self):
        with simulated("empty") as (s, ctx):
            self.assertIsNone(detect(ctx)[1])


def quick(ctx):
    snap, det = detect(ctx)
    sess = flows.Session()
    rep = flows.run_peripheral(ctx, sess, snap, det, set(), None)
    return rep, {c["key"]: c for c in rep["conductors"]}


class QuickTestTest(unittest.TestCase):
    def test_wd19_pass(self):
        with simulated("wd19") as (s, ctx):
            rep, rows = quick(ctx)
            self.assertEqual(rep["verdict"], "PASS", rep["notes"])
            for k in ("set1", "set2", "sbu", "d", "cc", "vbus"):
                self.assertEqual(rows[k]["status"], verdict.OK, (k, rows[k]))

    def test_wd19_dead_lane(self):
        with simulated("wd19") as (s, ctx):
            img = s.aux["/dev/drm_dp_aux2"]
            sim.set_lanes(img, 2, True, bad_lane=1)
            s.write_aux("/dev/drm_dp_aux2")
            rep, rows = quick(ctx)
            self.assertEqual(rows["set2"]["status"], verdict.FAIL)
            self.assertEqual(rep["verdict"], "FAIL")

    def test_wd19_usb3_half_missing(self):
        with simulated("wd19") as (s, ctx):
            s.drop_usb(["3-1", "3-1.1", "3-1.1.2"])
            rep, rows = quick(ctx)
            self.assertEqual(rows["set1"]["status"], verdict.FAIL)
            self.assertEqual(rows["d"]["status"], verdict.OK)

    def test_wd15_usb3_half_missing(self):
        # the WD15's hub chip shows up as USB 2.0 only: its SuperSpeed wires failed
        with simulated("wd15") as (s, ctx):
            s.drop_usb(["3-1", "3-1.2"])
            rep, rows = quick(ctx)
            self.assertEqual(rows["set1"]["status"], verdict.FAIL, rows["set1"])
            self.assertEqual(rows["d"]["status"], verdict.OK)
            self.assertEqual(rep["verdict"], "FAIL")

    def test_panel(self):
        with simulated("panel") as (s, ctx):
            rep, rows = quick(ctx)
            self.assertEqual(rep["verdict"], "PASS", rep["notes"])
            self.assertEqual(rows["set1"]["status"], verdict.OK)      # DP lanes 2-3 (pin C)
            self.assertIn(("Touch", "ActivPanel Touch at 12 Mb/s"), [tuple(x) for x in rep["lines"]])

    def test_panel_without_usb(self):
        with simulated("panel") as (s, ctx):
            s.drop_usb(["1-1", "1-1.2"])
            rep, rows = quick(ctx)
            self.assertEqual(rep["verdict"], "CHECK")
            self.assertTrue(any("touch won't work" in n for n in rep["notes"]))

    def test_tbdock(self):
        with simulated("tbdock") as (s, ctx):
            rep, rows = quick(ctx)
            self.assertEqual(rep["verdict"], "PASS", rep["notes"])
            self.assertEqual(rows["set2"]["status"], verdict.OK)


class ThunderboltApprovalTest(unittest.TestCase):
    """The stick has no Thunderbolt service (boltd), so the tester approves
    devices itself; otherwise a Thunderbolt 3 dock gets no PCIe tunnel."""
    AUTH = "/sys/bus/thunderbolt/devices/0-3/authorized"

    def make_app(self, ctx):
        from cabletest.app import App
        from cabletest.results import Results
        return App(ctx, Results(ctx.sysfs, ctx.runner))

    def test_approves_waiting_dock(self):
        with simulated("tbdock") as (s, ctx):
            self.assertIsNone(ctx.sysfs.write(self.AUTH, "0"))
            app = self.make_app(ctx)
            app.keep_links(hw.take(ctx.sysfs))
            self.assertEqual(ctx.sysfs.read(self.AUTH), "1")
            self.assertEqual(app.tb_refused, {})

    @unittest.skipIf(os.geteuid() == 0, "root can write a read-only file")
    def test_bios_blocks_pcie(self):
        with simulated("tbdock") as (s, ctx):
            ctx.sysfs.write("/sys/bus/thunderbolt/devices/domain0/security", "usbonly")
            ctx.sysfs.write(self.AUTH, "0")
            os.chmod(ctx.sysfs.p(self.AUTH), 0o444)      # the kernel refuses the write
            app = self.make_app(ctx)
            app.keep_links(hw.take(ctx.sysfs))
            self.assertIn("0-3", app.tb_refused)
            rep, _ = quick(ctx)
            self.assertIn(("PCIe", "off: this PC's BIOS blocks PCIe over Thunderbolt (security level usbonly)"),
                          [tuple(x) for x in rep["lines"]])
            self.assertTrue(any("not the cable" in n for n in rep["notes"]))
            # unplugged and plugged back in: try again
            app.keep_links(dataclasses.replace(hw.take(ctx.sysfs), tbdevs=[]))
            self.assertEqual(app.tb_refused, {})


class MonitorTest(unittest.TestCase):
    """Inject one fault at a time and check what the wiggle monitor makes of it."""

    def setUp(self):
        self.cm = simulated("wd19")
        self.s, self.ctx = self.cm.__enter__()
        snap, det = detect(self.ctx)
        sc = flows.build_scope(self.ctx, snap, det, set())
        self.mon = m.Monitor(self.ctx.sysfs, sc, snap, ping_interval_ms=2, stall_ms=25,
                             pinger_factory=sim.FakePinger)
        self.mon.start()
        wait_until(lambda: all(p.stats.sent > 20 for p in self.mon.pingers), 3)

    def tearDown(self):
        self.mon.stop()
        self.cm.__exit__(None, None, None)

    def settle(self):
        """Wait until everything is back and the next fault can't merge."""
        wait_until(lambda: not self.mon.log.still_down(self.mon.now()), 5)
        time.sleep(m.MERGE_S + 0.3)

    def last(self, n):
        self.assertEqual(len(self.mon.log.incidents), n, [i.summary() for i in self.mon.log.incidents])
        return self.mon.log.incidents[-1]

    def test_faults(self):
        time.sleep(0.3)
        self.assertEqual(self.mon.log.incidents, [])

        self.s.usb3_dropout(0.35)
        wait_until(lambda: any("answering again" in e.text for e in self.mon.log.events), 3)
        self.settle()
        inc = self.last(1)
        self.assertEqual(inc.worst, "drop")
        self.assertEqual(inc.hints(), [m.SET1])
        self.assertTrue(any("back after" in e.text for e in inc.events))

        self.s.lane_glitch(1, 0.06)
        self.settle()
        inc = self.last(2)
        self.assertEqual(inc.hints(), [m.SET2])
        self.assertIn("DP lane 1", inc.summary())

        self.s.power_blip(1, 0.3)
        self.settle()
        inc = self.last(3)
        self.assertEqual(inc.worst, "drop")
        self.assertEqual(inc.hints(), [m.CC, m.VBUS])
        self.assertIn("charging", inc.summary())

        self.s.symbol_errors(0, 5)
        self.settle()
        inc = self.last(4)
        self.assertEqual(inc.hints(), [m.SET2])
        self.assertIn("DP lane 0: 5 symbol errors", inc.summary())

        self.s.inject("usb2_errors")
        self.settle()
        inc = self.last(5)
        self.assertEqual(inc.hints(), [m.D])

        summ = self.mon.summary()
        self.assertEqual(summ.verdict, "FAIL")
        self.assertIn("5 hiccups", summ.headline())
        ch = {c.key: c for c in summ.channels}
        self.assertEqual(ch["ping-3-1"].events, 1)
        self.assertEqual(ch["dp"].events, 2)
        self.assertEqual(ch["power"].events, 1)
        self.assertEqual(ch["ping-1-3"].events, 1)
        self.assertEqual(ch["ping-1-3"].shown, "HIT")
        d = summ.to_dict()
        self.assertEqual(len(d["incidents"]), 5)

    def test_quiet(self):
        time.sleep(1.0)
        summ = self.mon.summary()
        self.assertEqual(summ.verdict, "PASS")
        self.assertTrue(summ.headline().startswith("No hiccups"))
        self.assertGreater(sum(p.sent for p in summ.pings), 300)


@unittest.skipUnless(sim.free_port(5299), "port 5299 busy")
class Pc2PcTest(unittest.TestCase):
    def test_throughput_and_wiggle(self):
        with simulated("pc2pc") as (s, ctx):
            fake = sim.FakePeer()
            self.assertTrue(fake.start())
            try:
                snap, det = detect(ctx)
                net = flows.Pc2Pc(ctx, lambda msg: None)
                sess = flows.Session()
                rep = flows.run_pc2pc(ctx, sess, net, det)
                self.assertEqual(rep["verdict"], "PASS", rep["notes"])
                self.assertGreater(rep["throughput"]["fwd"], 10)
                self.assertIn("bidir", rep["throughput"])
                rows = {c["key"]: c["status"] for c in rep["conductors"]}
                self.assertEqual(rows["set2"], verdict.OK)
                self.assertEqual(rows["d"], verdict.UNTESTED)

                sc = flows.build_scope(ctx, snap, det, set())
                w = flows.Wiggle(ctx, det, sc, snap, net)
                w.start()
                wait_until(lambda: all(t.samples > 15 for t in w.mon.tputs), 5)
                s.tb_lane_drop(0.2)
                time.sleep(1.2)
                s.tput_dip(0.4)
                time.sleep(1.5)
                summ = w.stop()
                self.assertEqual(len(summ.incidents), 2, [i.summary() for i in summ.incidents])
                self.assertEqual(summ.incidents[0].hints(), [m.SET2])
                self.assertIn("dipped", summ.incidents[1].summary())
                self.assertEqual(w.peer_summary, {"incidents": [], "headline": "No hiccups"})
                self.assertIn({"op": "wiggle_start"}, [{k: v for k, v in x.items() if k == "op"}
                                                       for x in fake.msgs])
            finally:
                fake.stop()


if __name__ == "__main__":
    unittest.main()
