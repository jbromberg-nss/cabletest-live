"""Shared helpers: a simulated PC with a context object wired to it."""
from __future__ import annotations

import contextlib
import time

from cabletest import flows, hw, sim
from cabletest.sysfs import Sys


@contextlib.contextmanager
def simulated(scenario: str):
    s = sim.make(scenario)
    ctx = flows.Ctx(sysfs=Sys(s.root), runner=sim.FakeRunner(s), pinger_factory=sim.FakePinger, sim=True)
    ctx.opts.burst_s = 0.6
    ctx.opts.iperf_s = 1
    try:
        yield s, ctx
    finally:
        s.cleanup()


def detect(ctx):
    snap = hw.take(ctx.sysfs)
    return snap, flows.detect(snap, set())


def wait_until(fn, timeout=5.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()
