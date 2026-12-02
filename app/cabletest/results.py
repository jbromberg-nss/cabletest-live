"""Saving results onto the boot stick (FAT32 label CABLETEST), with a RAM queue
when the stick has been pulled out."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import time

from .sysfs import Runner, Sys

LABEL = "CABLETEST"
DIRNAME = "cabletest-results"
MNT = "/run/cabletest/stick"
PENDING = "/run/cabletest/pending"

CSV_FIELDS = ["date", "time", "mode", "verdict", "pc_model", "pc_serial", "port", "other_end", "link",
              "cable_emarker", "fwd_gbps", "rev_gbps", "bidir_gbps", "set1", "set2", "sbu", "d_plus_minus",
              "cc", "vbus", "wiggle_seconds", "wiggle_hiccups", "wiggle_suspects", "headline", "notes"]


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")[:40] or "x"


def csv_row(rep: dict) -> dict:
    t = time.localtime(rep.get("started", time.time()))
    cond = {c["key"]: c["status"] for c in rep.get("conductors", [])}
    tp = rep.get("throughput", {}) or {}
    wg = rep.get("wiggle") or {}
    return {
        "date": time.strftime("%Y-%m-%d", t), "time": time.strftime("%H:%M:%S", t),
        "mode": rep.get("kind", ""), "verdict": rep.get("verdict", ""),
        "pc_model": rep.get("host", ""), "pc_serial": rep.get("serial", ""),
        "port": rep.get("port_label", ""), "other_end": rep.get("title", ""), "link": rep.get("link", ""),
        "cable_emarker": rep.get("cable", ""), "fwd_gbps": tp.get("fwd", ""), "rev_gbps": tp.get("rev", ""),
        "bidir_gbps": tp.get("bidir", ""), "set1": cond.get("set1", ""), "set2": cond.get("set2", ""),
        "sbu": cond.get("sbu", ""), "d_plus_minus": cond.get("d", ""), "cc": cond.get("cc", ""),
        "vbus": cond.get("vbus", ""), "wiggle_seconds": wg.get("seconds", ""),
        "wiggle_hiccups": len(wg.get("incidents", [])) if wg else "", "wiggle_suspects": wg.get("suspects", ""),
        "headline": rep.get("headline", ""), "notes": " | ".join(rep.get("notes", [])),
    }


def report_text(rep: dict) -> str:
    out = io.StringIO()
    t = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rep.get("started", time.time())))
    out.write(f"Cable test {t}\n")
    out.write(f"Result:     {rep.get('verdict')}  -  {rep.get('headline')}\n")
    out.write(f"Tested:     {rep.get('title')}\n")
    out.write(f"This PC:    {rep.get('host')} {rep.get('serial') or ''}  {rep.get('port_label') or ''}\n")
    for label, text in rep.get("lines", []):
        out.write(f"{label + ':':12s}{text}\n")
    out.write("\nConductors:\n")
    for c in rep.get("conductors", []):
        out.write(f"  [{c['status']:>4s}] {c['name']:38s} {c['how']}\n")
    for n in rep.get("notes", []):
        out.write(f"Note: {n}\n")
    wg = rep.get("wiggle")
    if wg:
        out.write(f"\nWiggle test: {wg.get('headline')}  [{wg.get('verdict')}]\n")
        if wg.get("suspects"):
            out.write(f"Suspects: {wg['suspects']}\n")
        for i in wg.get("incidents", []):
            out.write(f"  #{i['n']} at {i['at_s']:.1f} s ({i['worst']}): {i['summary']}\n")
            for e in i.get("events", []):
                out.write(f"       +{e['t']:.3f}s {e['severity']:6s} {e['text']}\n")
        for c in wg.get("channels", []):
            what = f"{c['what']} - " if c.get("what") else ""
            hits = f" ({c['hiccups']} hiccup{'s' if c['hiccups'] != 1 else ''})" if c.get("hiccups") else ""
            out.write(f"  {c['state']:4s} {c['label']}: {what}{c['detail']}{hits}\n")
    return out.getvalue()


class Results:
    def __init__(self, sysfs: Sys, runner: Runner | None = None):
        self.sysfs = sysfs
        self.runner = runner or Runner()
        self.last_error = ""

    # -- stick
    def device(self) -> str | None:
        if self.sysfs.root != "/":                 # simulator: <root>/stick is the stick
            d = self.sysfs.p("/stick")
            return d if os.path.isdir(d) else None
        p = self.sysfs.p(f"/dev/disk/by-label/{LABEL}")
        if os.path.exists(p):
            return os.path.realpath(p)
        r = self.runner.run(["blkid", "-L", LABEL], timeout=5)
        return r.out.strip() or None if r.rc == 0 else None

    def _mounted_at(self, dev: str) -> tuple[str, bool] | None:
        for line in (self.sysfs.read("/proc/mounts", "") or "").splitlines():
            parts = line.split()
            if len(parts) >= 4 and os.path.realpath(parts[0]) == dev:
                return parts[1].replace("\\040", " "), "rw" in parts[3].split(",")
        return None

    def _with_stick(self, fn) -> str | None:
        """Run fn(dir) with the stick's results folder; returns the folder or None."""
        if self.sysfs.root != "/":                 # simulator: plain folder
            if not self.device():
                self.last_error = "stick not plugged in"
                return None
            d = self.sysfs.p(f"/stick/{DIRNAME}")
            os.makedirs(d, exist_ok=True)
            fn(d)
            return d
        dev = self.device()
        if not dev:
            self.last_error = "stick not plugged in"
            return None
        mounted = self._mounted_at(dev)
        we_mounted = False
        if mounted:
            mnt, rw = mounted
            if not rw:
                self.runner.run(["mount", "-o", "remount,rw", mnt], timeout=10)
        else:
            os.makedirs(MNT, exist_ok=True)
            r = self.runner.run(["mount", "-t", "vfat", "-o", "rw,noatime,flush,utf8", dev, MNT], timeout=15)
            if r.rc != 0:
                self.last_error = f"can't mount the stick: {r.err.strip()}"
                return None
            mnt, we_mounted = MNT, True
        d = os.path.join(mnt, DIRNAME)
        try:
            os.makedirs(d, exist_ok=True)
            fn(d)
            os.sync()
        finally:
            if we_mounted:
                self.runner.run(["umount", MNT], timeout=20)
            elif mounted and not mounted[1]:
                self.runner.run(["mount", "-o", "remount,ro", mounted[0]], timeout=10)
        return d

    # -- saving
    def _write(self, d: str, rep: dict) -> str:
        t = time.localtime(rep.get("started", time.time()))
        kind = rep.get("kind") or "test"
        if rep.get("wiggle"):
            kind += "-wiggle"
        stem = f"{time.strftime('%Y-%m-%d_%H%M%S', t)}_{kind}_{slug(rep.get('serial') or rep.get('host') or 'pc')}"
        base, n = stem, 1
        while os.path.exists(os.path.join(d, base + ".txt")) or os.path.exists(os.path.join(d, base + ".json")):
            n += 1                                   # never overwrite a result saved in the same second
            base = f"{stem}-{n}"
        with open(os.path.join(d, base + ".txt"), "w", newline="\r\n") as f:
            f.write(report_text(rep))
        with open(os.path.join(d, base + ".json"), "w") as f:
            json.dump(rep, f, indent=1, default=str)
        path = os.path.join(d, "results.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if new:
                w.writeheader()
            w.writerow(csv_row(rep))
        return base

    def save(self, rep: dict) -> str:
        """Save one report; returns a short status line for the screen."""
        pend = self.sysfs.p(PENDING) if self.sysfs.root != "/" else PENDING
        queued = sorted(os.listdir(pend)) if os.path.isdir(pend) else []
        reps = []
        for q in queued:
            try:
                with open(os.path.join(pend, q)) as f:
                    reps.append((q, json.load(f)))
            except (OSError, ValueError):
                pass
        reps.append((None, rep))
        names: list[str] = []

        def write_all(d):
            for q, r in reps:
                names.append(self._write(d, r))
                if q:
                    os.remove(os.path.join(pend, q))
        try:
            d = self._with_stick(write_all)
        except OSError as e:
            d, self.last_error = None, f"write failed: {e.strerror}"
        if d:
            extra = f" (+{len(reps) - 1} queued)" if len(reps) > 1 else ""
            return f"saved to stick: {DIRNAME}/{names[-1]}.txt{extra}"
        os.makedirs(pend, exist_ok=True)
        with open(os.path.join(pend, f"{time.time():.3f}.json"), "w") as f:
            json.dump(rep, f, default=str)
        return f"not saved yet ({self.last_error}); kept in memory, saved when the stick is back"

    def pending(self) -> int:
        pend = self.sysfs.p(PENDING) if self.sysfs.root != "/" else PENDING
        return len(os.listdir(pend)) if os.path.isdir(pend) else 0

    def flush_pending(self) -> str | None:
        if not self.pending() or not self.device():
            return None
        pend = self.sysfs.p(PENDING) if self.sysfs.root != "/" else PENDING
        reps = []
        for q in sorted(os.listdir(pend)):
            try:
                with open(os.path.join(pend, q)) as f:
                    reps.append((q, json.load(f)))
            except (OSError, ValueError):
                pass

        def write_all(d):
            for q, r in reps:
                self._write(d, r)
                os.remove(os.path.join(pend, q))
        try:
            d = self._with_stick(write_all)
        except OSError:
            d = None
        return f"saved {len(reps)} queued result(s) to the stick" if d else None
