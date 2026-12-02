import unittest

from cabletest import dp, sim, usbc


class EdidTest(unittest.TestCase):
    def test_promethean(self):
        e = dp.parse_edid(sim.edid_block("PRW", 1, "ActivPanel", 3840, 2160))
        self.assertTrue(e.valid)
        self.assertEqual(e.manufacturer, "PRW")
        self.assertEqual(e.name, "ActivPanel")
        self.assertTrue(e.is_promethean)
        self.assertTrue(e.preferred.startswith("3840x2160@"))
        self.assertEqual(e.label(), "PRW ActivPanel")

    def test_ordinary_monitor(self):
        e = dp.parse_edid(sim.edid_block("GSM", 0x76F6, "LG ULTRAWIDE", 2560, 1080))
        self.assertFalse(e.is_promethean)
        self.assertEqual(e.product_code, 0x76F6)
        self.assertEqual(e.label(), "GSM LG ULTRAWIDE")

    def test_garbage(self):
        self.assertFalse(dp.parse_edid(b"").valid)
        self.assertFalse(dp.parse_edid(b"\x00" * 128).valid)
        bad = bytearray(sim.edid_block("ACR", 1, "X"))
        bad[127] ^= 1
        self.assertFalse(dp.parse_edid(bytes(bad)).valid)


class DpcdTest(unittest.TestCase):
    def test_link_locked(self):
        lk = dp.decode_link(bytes([0x1E, 0x82]), 0x01, bytes([0x77, 0x00, 0x01, 0x01]))
        self.assertEqual((lk.rate, lk.lanes, lk.rate_name), (8.1, 2, "HBR3"))
        self.assertTrue(lk.all_locked())
        self.assertTrue(lk.aligned)
        self.assertIn("HBR3 x2 (16.2 Gb/s raw, 12.96 Gb/s video)", lk.text())

    def test_lane_lost(self):
        lk = dp.decode_link(bytes([0x14, 0x84]), 0x01, bytes([0x17, 0x77, 0x00, 0x01]))
        self.assertEqual(lk.lanes, 4)
        self.assertFalse(lk.all_locked())
        self.assertFalse(lk.lanes_state[1].eq)
        self.assertTrue(lk.lanes_state[0].locked)

    def test_uhbr(self):
        lk = dp.decode_link(bytes([0x01, 0x84]), 0x02, bytes([0x77, 0x77, 0x01, 0x01]))
        self.assertEqual(lk.coding, "128b/132b")
        self.assertEqual(lk.rate, 10.0)
        self.assertEqual(dp.decode_uhbr(0x02, 0x07), [10.0, 13.5, 20.0])
        self.assertEqual(dp.decode_uhbr(0x00, 0x07), [])

    def test_caps(self):
        img = sim.dpcd_image(max_rate=0x1E, max_lanes=4)
        c = dp.decode_caps(bytes(img[0:16]), bytes(img[0x2200:0x2210]))
        self.assertEqual((c.revision, c.max_rate, c.max_lanes), ("1.4", 8.1, 4))
        self.assertEqual(c.max_text(), "HBR3 x4")

    def test_symbol_errors(self):
        self.assertEqual(dp.decode_symbol_errors(bytes([5, 0x80, 0, 0, 0xFF, 0xFF, 0, 0x80])),
                         [5, None, 0x7FFF, 0])

    def test_tracker_cumulative(self):
        t = dp.SymbolErrorTracker(2)
        for r in ([0, 0], [3, 0], [7, 0]):
            t.add(r)
        self.assertFalse(t.clear_on_read())
        self.assertEqual(t.errors(), [7, 0])

    def test_tracker_clear_on_read(self):
        t = dp.SymbolErrorTracker(2)
        for r in ([5, 0], [2, 0], [1, 0]):
            t.add(r)
        self.assertTrue(t.clear_on_read())
        self.assertEqual(t.errors(), [3, 0])

    def test_tracker_saturated_and_invalid(self):
        t = dp.SymbolErrorTracker(2)
        t.add([None, 0])
        self.assertTrue(t.valid_seen)
        t.add([None, 0x7FFF])
        self.assertEqual(t.errors(), [0, 0x7FFF])


class EmarkerTest(unittest.TestCase):
    def test_passive_5a_usb4(self):
        e = usbc.decode_emarker((3 << 27) | 0x2E1A, None, 3 | (2 << 5) | (1 << 13), 0)
        self.assertEqual((e.cable_type, e.speed_code, e.current_a, e.max_volts), ("passive", 3, 5.0, 20))
        self.assertTrue(e.usb4)
        self.assertIn("5 A", e.summary())
        self.assertIn("about 1 m or less", e.summary())

    def test_usb2_only_3a(self):
        e = usbc.decode_emarker((3 << 27) | 0x1234, None, 0 | (1 << 5), 0)
        self.assertEqual(e.speed_code, 0)
        self.assertEqual(e.current_a, 3.0)
        self.assertFalse(e.usb4)

    def test_active_optical(self):
        e = usbc.decode_emarker((4 << 27) | 0x8087, None, 3 | (1 << 5) | (1 << 8), 1 << 10)
        self.assertEqual(e.cable_type, "active")
        self.assertFalse(e.sbu)
        self.assertEqual(e.active_kind, "optical")
        self.assertIn("active (optical)", e.summary())

    def test_absent(self):
        self.assertIn("no e-marker", usbc.EMarker().summary())


if __name__ == "__main__":
    unittest.main()
