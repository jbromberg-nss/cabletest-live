import json
import unittest

from cabletest import iperf


def lines(*evs):
    return [json.dumps(e) for e in evs]


class StreamTest(unittest.TestCase):
    def run_lines(self, mode, ls):
        res = iperf.IperfResult(mode=mode)
        seen = []
        for ln in ls:
            ev = iperf.parse_line(ln)
            if ev:
                iperf.apply_event(res, ev, lambda b, r: seen.append((b, r)))
        return res, seen

    def test_forward(self):
        res, seen = self.run_lines("fwd", ["garbage", ""] + lines(
            {"event": "start", "data": {}},
            {"event": "interval", "data": {"sum": {"bits_per_second": 1e9, "omitted": True}}},
            {"event": "interval", "data": {"sum": {"bits_per_second": 9.5e9, "omitted": False}}},
            {"event": "end", "data": {"sum_sent": {"bits_per_second": 9.6e9, "retransmits": 3, "seconds": 8},
                                      "sum_received": {"bits_per_second": 9.5e9, "seconds": 8}}}))
        self.assertTrue(res.ok)
        self.assertEqual(res.gbps, 9.5)
        self.assertEqual(res.retransmits, 3)
        self.assertEqual(seen, [(9.5e9, None)])         # omitted interval skipped
        self.assertEqual(res.text(), "9.50 Gb/s")

    def test_bidir(self):
        res, seen = self.run_lines("bidir", lines(
            {"event": "interval", "data": {"sum": {"bits_per_second": 8e9}, "sum_bidir_reverse": {"bits_per_second": 7e9}}},
            {"event": "end", "data": {"sum_sent": {"bits_per_second": 8e9}, "sum_received": {"bits_per_second": 8e9},
                                      "sum_sent_bidir_reverse": {"bits_per_second": 7e9},
                                      "sum_received_bidir_reverse": {"bits_per_second": 6.9e9}}}))
        self.assertEqual(seen, [(8e9, 7e9)])
        self.assertEqual((res.gbps, res.rev_gbps), (8.0, 6.9))
        self.assertIn("8.00 + 6.90 Gb/s", res.text())

    def test_error(self):
        res, _ = self.run_lines("fwd", lines({"event": "error", "data": "unable to connect to server"}))
        self.assertFalse(res.ok)
        self.assertIn("unable to connect", res.text())

    def test_fake_binary_round_trip(self):
        from cabletest import sim
        ipf = iperf.Iperf(sim.FakeRunner())
        res = ipf.run("127.0.0.1", "bidir", seconds=1)
        self.assertTrue(res.ok, res.error)
        self.assertGreater(res.gbps, 10)
        self.assertGreater(res.rev_gbps, 10)


if __name__ == "__main__":
    unittest.main()
