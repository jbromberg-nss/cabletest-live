import csv
import os
import unittest

from cabletest import results
from tests.util import simulated


def report(**kw):
    rep = {"kind": "dock", "title": "Dell WD19-series dock", "started": 1763500000.0, "host": "Dell Latitude 7450",
           "serial": "ABC123", "port_label": "USB-C port 2", "verdict": "PASS", "headline": "USB 10 Gb/s",
           "lines": [("Power", "90 W")], "notes": ["a note"], "throughput": {"fwd": 18.3},
           "conductors": [{"key": "set1", "status": "OK", "how": "USB 3", "name": "High-speed pairs, set 1"}],
           "wiggle": None}
    rep.update(kw)
    return rep


class ResultsTest(unittest.TestCase):
    def test_text_and_csv(self):
        txt = results.report_text(report())
        self.assertIn("Result:     PASS", txt)
        self.assertIn("Power:      90 W", txt)
        self.assertIn("Note: a note", txt)
        row = results.csv_row(report())
        self.assertEqual(row["set1"], "OK")
        self.assertEqual(row["fwd_gbps"], 18.3)
        self.assertEqual(set(row), set(results.CSV_FIELDS))

    def test_save_and_queue(self):
        with simulated("empty") as (s, ctx):
            r = results.Results(ctx.sysfs, ctx.runner)
            msg = r.save(report())
            self.assertTrue(msg.startswith("saved to stick"), msg)
            d = ctx.sysfs.p(f"/stick/{results.DIRNAME}")
            files = sorted(os.listdir(d))
            self.assertEqual(len([f for f in files if f.endswith(".txt")]), 1)
            with open(os.path.join(d, [f for f in files if f.endswith(".txt")][0]), "rb") as f:
                self.assertIn(b"\r\n", f.read())                       # Notepad-friendly
            # pull the stick: the next result waits in memory
            os.rename(ctx.sysfs.p("/stick"), ctx.sysfs.p("/stick-out"))
            msg = r.save(report(verdict="FAIL", started=1763500100.0))
            self.assertIn("not saved yet", msg)
            self.assertEqual(r.pending(), 1)
            self.assertIsNone(r.flush_pending())
            # plug it back: the queued result is written first
            os.rename(ctx.sysfs.p("/stick-out"), ctx.sysfs.p("/stick"))
            self.assertIsNotNone(r.flush_pending())
            self.assertEqual(r.pending(), 0)
            with open(os.path.join(d, "results.csv")) as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([x["verdict"] for x in rows], ["PASS", "FAIL"])


if __name__ == "__main__":
    unittest.main()
