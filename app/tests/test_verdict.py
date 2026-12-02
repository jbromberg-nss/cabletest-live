import unittest

from cabletest import verdict as v


def wd19(**kw):
    f = v.PeripheralFacts(partner=True, usb3_mbps=10000, usb3_label="hub", usb2_mbps=480, usb2_label="hub2",
                          dp_altmode=True, dp_pin="D", dp_lanes=2, dp_rate="HBR3", dp_lane_ok=[True, True],
                          dp_symbol_errors=[0, 0], aux_ok=True, monitors=2, power_in_w=90, power_in_a=4.5,
                          power_text="90 W", captive_cable=True)
    for k, val in kw.items():
        setattr(f, k, val)
    return {r.key: r for r in v.peripheral(f)}, f


class PeripheralTest(unittest.TestCase):
    def test_all_good(self):
        rows, _ = wd19()
        for k in ("set1", "set2", "sbu", "d", "cc", "vbus"):
            self.assertEqual(rows[k].status, v.OK, k)
        self.assertEqual(rows["emarker"].status, v.INFO)
        self.assertEqual(v.overall(list(rows.values())), "PASS")

    def test_dp_lane_1_dead(self):
        rows, _ = wd19(dp_lane_ok=[True, False])
        self.assertEqual(rows["set2"].status, v.FAIL)
        self.assertEqual(v.overall(list(rows.values())), "FAIL")

    def test_symbol_errors_warn(self):
        rows, _ = wd19(dp_symbol_errors=[4, 0])
        self.assertEqual(rows["set2"].status, v.WARN)
        self.assertIn("4 symbol errors", rows["set2"].how)

    def test_usb3_half_missing(self):
        rows, _ = wd19(usb3_mbps=0, usb3_expected=True)
        self.assertEqual(rows["set1"].status, v.FAIL)

    def test_usb2_half_missing(self):
        rows, _ = wd19(usb2_mbps=0, usb2_expected=True)
        self.assertEqual(rows["d"].status, v.FAIL)

    def test_failed_pings_point_at_the_pair(self):
        rows, _ = wd19(usb2_ping_failed=3)
        self.assertEqual(rows["d"].status, v.WARN)
        self.assertEqual(rows["set1"].status, v.OK)
        rows, _ = wd19(usb3_ping_failed=1)
        self.assertEqual(rows["set1"].status, v.WARN)
        self.assertIn("1 request failed", rows["set1"].how)

    def test_pin_c_panel_uses_all_lanes(self):
        rows, _ = wd19(usb3_mbps=0, dp_pin="C", dp_lanes=4, dp_lane_ok=[True, True, False, True],
                       dp_symbol_errors=[0, 0, 0, 0])
        self.assertEqual(rows["set1"].status, v.FAIL)        # lanes 2-3 ride set 1
        self.assertEqual(rows["set2"].status, v.OK)

    def test_aux_dead(self):
        rows, _ = wd19(aux_ok=False)
        self.assertEqual(rows["sbu"].status, v.FAIL)

    def test_emarker_from_current(self):
        rows, _ = wd19(captive_cable=False, power_in_a=5.0)
        self.assertEqual(rows["emarker"].status, v.OK)
        rows, _ = wd19(captive_cable=False, power_in_a=3.0, power_in_w=60)
        self.assertEqual(rows["emarker"].status, v.UNTESTED)
        rows, _ = wd19(captive_cable=True, power_in_a=3.25)
        self.assertEqual(rows["emarker"].status, v.INFO)

    def test_nothing_connected(self):
        rows = {r.key: r for r in v.peripheral(v.PeripheralFacts())}
        self.assertEqual(rows["cc"].status, v.FAIL)
        self.assertEqual(rows["set1"].status, v.UNTESTED)

    def test_tb_dock_x1(self):
        rows, _ = wd19(tb_lanes=1, tb_text="TB3 x1")
        self.assertEqual(rows["set2"].status, v.FAIL)


class Pc2PcTest(unittest.TestCase):
    def rows(self, lanes, both_usb4=True, power=None):
        return {r.key: r for r in v.pc2pc(lanes, 20, "USB4", both_usb4, True, power, "", "", False)}

    def test_x2(self):
        r = self.rows(2)
        self.assertEqual([r[k].status for k in ("set1", "set2", "sbu", "cc")], [v.OK] * 4)
        self.assertEqual(r["d"].status, v.UNTESTED)
        self.assertEqual(r["vbus"].status, v.UNTESTED)

    def test_x1(self):
        self.assertEqual(self.rows(1)["set2"].status, v.FAIL)
        self.assertEqual(self.rows(1, both_usb4=False)["set2"].status, v.WARN)

    def test_no_link(self):
        r = self.rows(0)
        self.assertEqual(r["set1"].status, v.FAIL)
        self.assertEqual(v.overall(list(r.values())), "FAIL")

    def test_power(self):
        self.assertEqual(self.rows(2, power=60)["vbus"].status, v.OK)


class OverallTest(unittest.TestCase):
    def test_rules(self):
        ok = [v.Conductor("set1", v.OK, "")]
        self.assertEqual(v.overall(ok), "PASS")
        self.assertEqual(v.overall(ok, ["note"]), "CHECK")
        self.assertEqual(v.overall(ok, wiggle_verdict="CHECK"), "CHECK")
        self.assertEqual(v.overall(ok, wiggle_verdict="FAIL"), "FAIL")
        self.assertEqual(v.overall(ok + [v.Conductor("d", v.WARN, "")]), "CHECK")
        self.assertEqual(v.overall(ok + [v.Conductor("d", v.FAIL, "")]), "FAIL")


if __name__ == "__main__":
    unittest.main()
