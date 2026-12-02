"""Every screen renders at small and large sizes without crashing."""
import time
import unittest

from cabletest import results, ui
from cabletest.app import App
from tests.util import simulated, wait_until

SIZES = [(24, 80), (30, 100), (50, 160), (12, 40), (6, 20)]


class UiTest(unittest.TestCase):
    def render_all(self, app):
        out = {}
        for h, w in SIZES:
            txt = ui.render_text(app, h, w)
            lines = txt.splitlines()
            self.assertLessEqual(len(lines), h)
            self.assertTrue(all(len(x) <= w for x in lines), (h, w))
            out[(h, w)] = txt
        return out

    def test_screens(self):
        with simulated("wd19") as (s, ctx):
            app = App(ctx, results.Results(ctx.sysfs, ctx.runner))
            app.tick()
            self.assertIn("Found: Dock", self.render_all(app)[(30, 100)])
            app.start_test(app.det)
            self.assertTrue(wait_until(lambda: app.state == "result", 15))
            scr = self.render_all(app)[(50, 160)]
            self.assertIn("Conductors:", scr)
            self.assertIn("####", scr)                               # big PASS banner
            app.start_wiggle()
            time.sleep(0.4)
            s.lane_glitch(1, 0.05)
            time.sleep(0.3)
            scr = self.render_all(app)[(50, 160)]
            self.assertIn("HICCUP", scr)
            self.assertIn("DP lane 1", scr)
            app.stop_wiggle()
            self.assertTrue(wait_until(lambda: app.state == "result", 5))
            self.assertIn("Wiggle test: 1 hiccup", self.render_all(app)[(50, 160)])
            app.key("d")
            self.assertEqual(app.state, "details")
            self.render_all(app)
            app.key("esc")
            app.key("p")
            self.assertTrue(app.confirm)
            self.render_all(app)
            app.key("n")
            self.assertFalse(app.confirm)

    def test_empty(self):
        with simulated("empty") as (s, ctx):
            app = App(ctx, results.Results(ctx.sysfs, ctx.runner))
            app.tick()
            self.assertIn("Plug the cable in", self.render_all(app)[(30, 100)])


if __name__ == "__main__":
    unittest.main()
