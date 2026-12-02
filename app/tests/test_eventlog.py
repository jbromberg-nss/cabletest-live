"""Hiccup grouping, with hand-made events and timestamps."""
import unittest

from cabletest import monitor as m


def ev(t, sev, text="x", source="s", hints=(), ms=None, opens=None):
    return m.Event(t=t, wall=1700000000 + t, kind="usb", severity=sev, text=text, hints=tuple(hints),
                   source=source, duration_ms=ms, opens=(sev == "drop") if opens is None else opens)


class GroupingTest(unittest.TestCase):
    def setUp(self):
        self.log = m.EventLog(0)
        self.new = []
        self.log.on_hiccup = self.new.append

    def add(self, *evs):
        for e in evs:
            self.log.add(e)

    def test_burst_is_one_hiccup(self):
        self.add(ev(1.00, "glitch", "a"), ev(1.05, "glitch", "b"), ev(1.50, "glitch", "c"))
        self.assertEqual(len(self.log.incidents), 1)
        self.assertEqual(len(self.new), 1)

    def test_separate_hiccups(self):
        self.add(ev(1.0, "glitch"), ev(2.0, "glitch"), ev(3.0, "glitch"))
        self.assertEqual(len(self.log.incidents), 3)

    def test_chain_does_not_merge_storms(self):
        # a problem every 1.2 s is a new hiccup each time
        self.add(*[ev(1 + 1.2 * i, "glitch") for i in range(6)])
        self.assertEqual(len(self.log.incidents), 6)

    def test_open_loss_keeps_hiccup_open(self):
        self.add(ev(1.0, "drop", "USB gone", source="usb"),
                 ev(2.5, "glitch", "kernel noise", source="kmsg"),      # still down: same hiccup
                 ev(3.0, "back", "USB back", source="usb", ms=2000),
                 ev(4.5, "glitch", "later", source="dp"))               # all back, 1.5 s later: new
        self.assertEqual(len(self.log.incidents), 2)
        self.assertEqual(len(self.log.incidents[0].events), 3)

    def test_glitch_with_back(self):
        self.add(ev(1.0, "glitch", "lane lost", source="dp", opens=True),
                 ev(2.0, "glitch", "other", source="power"))
        self.assertEqual(len(self.log.incidents), 1)                    # lane still lost at 2.0

    def test_loss_that_never_comes_back_expires(self):
        self.add(ev(1.0, "drop", "gone", source="usb"), ev(1.0 + m.OPEN_MAX_S + 1, "glitch", "later"))
        self.assertEqual(len(self.log.incidents), 2)

    def test_back_and_info_do_not_count(self):
        self.add(ev(1.0, "back", ms=10), ev(1.1, "info"))
        self.assertEqual(self.log.incidents, [])
        self.add(ev(2.0, "glitch"), ev(2.1, "info", "context"), ev(2.2, "back", ms=200))
        self.assertEqual(len(self.log.incidents), 1)
        self.assertEqual(len(self.log.incidents[0].events), 3)

    def test_summary_and_worst(self):
        self.add(ev(1.0, "glitch", "kernel: usb 1-3: error -71", source="kmsg"),
                 ev(1.01, "glitch", "DP lane 1 lost lock", source="dp", opens=True),
                 ev(1.02, "drop", "charging stopped", source="power"),
                 ev(1.3, "back", "charging again", source="power", ms=280),
                 ev(1.3, "back", "DP lane back", source="dp", ms=290))
        inc = self.log.incidents[0]
        self.assertEqual(inc.worst, "drop")
        self.assertTrue(inc.summary().startswith("charging stopped (+2 more)"))
        self.assertIn("back after 290 ms", inc.summary())

    def test_repeats(self):
        self.add(ev(1.0, "drop", "charging stopped", source="power"), ev(1.2, "back", source="power", ms=200),
                 ev(1.5, "drop", "charging stopped", source="power"))
        self.assertIn("charging stopped 2x", self.log.incidents[0].summary())

    def test_hints_collapse_on_cc(self):
        self.add(ev(1.0, "glitch", hints=(m.SET2,)), ev(1.1, "drop", hints=(m.VBUS, m.CC)))
        self.assertEqual(self.log.incidents[0].hints(), [m.CC, m.VBUS])

    def test_hints_kept(self):
        self.add(ev(1.0, "glitch", hints=(m.SET2,)), ev(1.1, "glitch", hints=(m.SET1,)))
        self.assertEqual(self.log.incidents[0].hints(), [m.SET2, m.SET1])


if __name__ == "__main__":
    unittest.main()
