"""Full-screen console UI (curses), plus a plain-text canvas used by tests and
--dump-screens. Everything is ASCII so it reads on any console font."""
from __future__ import annotations

import time

from . import __version__, monitor
from .app import LINK_WAIT_S, App

TAG = {"OK": " OK ", "FAIL": "FAIL", "WARN": "WARN", "--": " -- ", "INFO": "INFO",
       "ok": " OK ", "fail": "FAIL", "warn": "WARN", "skip": " -- ", "info": "INFO", "run": "....",
       "LOST": "LOST", "ERR": "ERR ", "WAIT": "WAIT", "OFF": " -- ", "HIT": "HIT "}
TAG_STYLE = {"OK": "ok", "ok": "ok", "FAIL": "fail", "fail": "fail", "LOST": "fail", "ERR": "warn",
             "WARN": "warn", "warn": "warn", "INFO": "info", "info": "info", "run": "info", "WAIT": "info",
             "HIT": "warn"}
VERDICT_STYLE = {"PASS": "okbg", "CHECK": "warnbg", "FAIL": "failbg"}
SPIN = "|/-\\"

FONT = {
    "P": ["####.", "#...#", "####.", "#....", "#...."],
    "A": [".###.", "#...#", "#####", "#...#", "#...#"],
    "S": [".####", "#....", ".###.", "....#", "####."],
    "F": ["#####", "#....", "####.", "#....", "#...."],
    "I": ["#####", "..#..", "..#..", "..#..", "#####"],
    "L": ["#....", "#....", "#....", "#....", "#####"],
    "C": [".####", "#....", "#....", "#....", ".####"],
    "H": ["#...#", "#...#", "#####", "#...#", "#...#"],
    "E": ["#####", "#....", "####.", "#....", "#####"],
    "K": ["#...#", "#..#.", "###..", "#..#.", "#...#"],
    "0": [".###.", "#...#", "#...#", "#...#", ".###."],
    "1": ["..#..", ".##..", "..#..", "..#..", ".###."],
    "2": [".###.", "#...#", "..##.", ".#...", "#####"],
    "3": ["####.", "....#", ".###.", "....#", "####."],
    "4": ["#..#.", "#..#.", "#####", "...#.", "...#."],
    "5": ["#####", "#....", "####.", "....#", "####."],
    "6": [".###.", "#....", "####.", "#...#", ".###."],
    "7": ["#####", "....#", "...#.", "..#..", "..#.."],
    "8": [".###.", "#...#", ".###.", "#...#", ".###."],
    "9": [".###.", "#...#", ".####", "....#", ".###."],
    " ": [".....", ".....", ".....", ".....", "....."],
}


def banner_rows(text: str) -> list[str]:
    rows = [""] * 5
    for ch in text.upper():
        g = FONT.get(ch, FONT[" "])
        for i in range(5):
            rows[i] += g[i].replace("#", "##").replace(".", "  ") + "  "
    return rows


class Canvas:
    """Minimal drawing surface; subclasses map styles to real output."""

    def __init__(self, h: int, w: int):
        self.h, self.w = h, w

    def put(self, y: int, x: int, text: str, style: str = "n"):
        raise NotImplementedError

    def bar(self, y: int, style: str):
        self.put(y, 0, " " * self.w, style)

    def banner(self, y: int, x: int, text: str, style: str) -> int:
        """Big block letters; returns the width used."""
        rows = banner_rows(text)
        for i, row in enumerate(rows):
            for j, ch in enumerate(row):
                if ch == "#":
                    self.put(y + i, x + j, " ", style)
        return max(len(r) for r in rows)


class TextCanvas(Canvas):
    def __init__(self, h=30, w=100):
        super().__init__(h, w)
        self.grid = [[" "] * w for _ in range(h)]

    def put(self, y, x, text, style="n"):
        if not (0 <= y < self.h) or x >= self.w:
            return
        if style.endswith("bg") and text.strip() == "":
            text = "#" * len(text)
        for i, ch in enumerate(text[: max(0, self.w - x)]):
            if x + i >= 0:
                self.grid[y][x + i] = ch

    def text(self) -> str:
        return "\n".join("".join(r).rstrip() for r in self.grid)


def clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: max(0, n - 1)] + "~"


def wrap(text: str, width: int) -> list[str]:
    out, line = [], ""
    for word in text.split():
        if len(line) + len(word) + 1 > width and line:
            out.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    if line:
        out.append(line)
    return out or [""]


# ------------------------------------------------------------- screens
def header(c: Canvas, app: App, title: str = ""):
    flash = time.monotonic() < app.flash_until
    c.bar(0, "flash" if flash else "title")
    left = f" CABLE TESTER {__version__}" + (f"  |  {title}" if title else "")
    right = time.strftime("%H:%M:%S ")
    c.put(0, 0, clip(left, c.w - len(right) - 1), "flash" if flash else "title")
    c.put(0, c.w - len(right), right, "flash" if flash else "title")


def footer(c: Canvas, app: App, keys: str):
    y = c.h - 1
    c.bar(y, "key")
    c.put(y, 0, clip(" " + keys, c.w), "key")
    if app.toast and time.monotonic() < app.toast_until:
        c.put(y - 1, 0, clip(" " + app.toast, c.w), "warn")


def draw_wait(c: Canvas, app: App):
    header(c, app, "waiting for a cable")
    y = 2
    c.put(y, 2, "Plug the cable in. The test starts by itself.", "b")
    y += 2
    for line in ("PC to PC:   both ends into Thunderbolt/USB4 ports of two PCs booted from tester sticks",
                 "Loopback:   both ends into two Thunderbolt/USB4 ports of this PC",
                 "            (ports on different controllers test every lane)",
                 "Chromebook: plug its USB-C cable into this PC (press C if it isn't recognised)",
                 "Dock:       plug a Dell WD19 / WD15 (or any USB-C dock) into this PC",
                 "Promethean: plug the board's USB-C cable into this PC"):
        c.put(y, 4, clip(line, c.w - 6))
        y += 1
    y += 1
    c.put(y, 2, "USB-C ports on this PC:", "b")
    y += 1
    from . import usbc
    if app.snap.ports:
        for p in app.snap.ports:
            st = usbc.pretty_port_state(p)
            c.put(y, 4, clip(f"{p.label:34s} {st}", c.w - 6), "ok" if p.partner.present else "n")
            y += 1
    else:
        c.put(y, 4, "this PC doesn't report USB-C port details (tests use what shows up)", "dim")
        y += 1
    for i, r in enumerate(app.snap.routers):
        ports = ", ".join(p.label if p else f"Thunderbolt port {u.adapter}"
                          for u in r.usb4_ports for p in [app.snap.port(u.typec_port)])
        c.put(y, 4, clip(f"{r.kind} controller {i + 1} ({r.vendor} {r.device}): {ports or 'no ports'}",
                         c.w - 6), "dim")
        y += 1
    y += 1
    det = app.det
    if det:
        left = max(0.0, 2.5 - (time.monotonic() - app.det_since))
        if not app.auto:
            when = "press Enter to test"
        elif det.signature == app.tested_sig:
            when = "already tested; Enter to test again"
        elif det.kind == "pc2pc" and not app.net.lower and det.signature[0] == "pc2pc":
            when = "waiting for the other PC to start the test"
        elif det.signature[0] == "pc2pc-wait":
            secs = max(0.0, LINK_WAIT_S - (time.monotonic() - app.det_since))
            when = (f"waiting for a Thunderbolt/USB4 link; the other PC may still be starting (testing in "
                    f"{secs:.0f} s). A Chromebook? Press C")
        else:
            when = f"testing in {left:.0f} s" if left > 0 else "starting..."
        c.put(y, 2, clip(f"Found: {det.mode_name} - {det.title}", c.w - 4), "ok")
        c.put(y + 1, 4, clip(when, c.w - 6), "info")
    else:
        c.put(y, 2, "Nothing connected yet.", "dim")
    if not app.auto:
        c.put(c.h - 3, 2, "Automatic testing is OFF (A to turn on)", "warn")
    footer(c, app, "Enter test  W wiggle test  C Chromebook  D details  A auto on/off  S shell  P power off  "
                   "R reboot")


def draw_steps(c: Canvas, app: App, y: int) -> int:
    with app.sess.lock:
        steps = list(app.sess.steps)
    spin = SPIN[int(time.monotonic() * 6) % 4]
    for s in steps:
        tag = spin * 4 if s.state == "run" else TAG.get(s.state, s.state)
        c.put(y, 2, f"[{tag}]", TAG_STYLE.get(s.state, "n"))
        c.put(y, 9, clip(f"{s.name:28s} {s.detail}", c.w - 11))
        y += 1
    return y


def draw_run(c: Canvas, app: App):
    header(c, app, "testing")
    c.put(2, 2, clip(app.sess.title, c.w - 4), "b")
    y = draw_steps(c, app, 4)
    if app.sess.live:
        c.put(y + 1, 4, f"now: {app.sess.live}", "info")
    if app.sess.status and app.state == "peer":
        c.put(y + 2, 4, clip(app.sess.status, c.w - 6), "info")
    footer(c, app, "Esc cancel" if app.state == "run" else "the other PC is running the test")


def report_lines(rep: dict, width: int) -> list[tuple[str, str]]:
    """(text, style) lines below the verdict banner."""
    out: list[tuple[str, str]] = []
    for label, text in rep.get("lines", []):
        for i, ln in enumerate(wrap(text, max(20, width - 14))):
            out.append((f"{label + ':' if i == 0 else '':11s} {ln}", "n"))
    if rep.get("conductors"):
        out.append(("", "n"))
        out.append(("Conductors:", "b"))
        for cd in rep["conductors"]:
            out.append((f"[{TAG.get(cd['status'], cd['status'])}] {cd['name']:36s} {cd['how']}",
                        TAG_STYLE.get(cd["status"], "n")))
    wg = rep.get("wiggle")
    if wg:
        out.append(("", "n"))
        out.append((f"Wiggle test: {wg['headline']}", "fail" if wg["verdict"] == "FAIL" else
                    ("warn" if wg["verdict"] == "CHECK" else "ok")))
        if wg.get("suspects"):
            out.append((f"  Points at: {wg['suspects']}", "warn"))
        for inc in wg.get("incidents", [])[:40]:
            out.append((f"  #{inc['n']:<3d} {inc['at_s']:7.1f}s  {inc['summary']}",
                        "fail" if inc["worst"] == "drop" else "warn"))
        for ch in wg.get("channels", []):
            hits = f" ({ch['hiccups']} hiccup{'s' if ch['hiccups'] != 1 else ''})" if ch.get("hiccups") else ""
            out.append((f"  [{TAG.get(ch['state'], ch['state'])}] {ch['label']}: {ch['detail']}{hits}",
                        TAG_STYLE.get(ch["state"], "n")))
    for n in rep.get("notes", []):
        for i, ln in enumerate(wrap(n, width - 10)):
            out.append((("Note: " if i == 0 else "      ") + ln, "dim"))
    return out


def draw_result(c: Canvas, app: App):
    rep = app.report or {}
    header(c, app, rep.get("title", "result"))
    v = rep.get("verdict") or "CHECK"
    style = VERDICT_STYLE.get(v, "warnbg")
    bw = c.banner(2, 2, v, style) if c.w >= 70 and c.h >= 20 else 0
    x = 2 + bw + 2 if bw else 2
    if not bw:
        c.put(2, 2, f" {v} ", style)
        x = len(v) + 5
    c.put(2, x, clip(rep.get("title", ""), c.w - x - 1), "b")
    for i, ln in enumerate(wrap(rep.get("headline", ""), max(20, c.w - x - 1))[:3]):
        c.put(3 + i, x, ln)
    if rep.get("port_label"):
        c.put(6, x, clip(rep["port_label"], c.w - x - 1), "dim")
    y0 = 8 if bw else 7
    lines = report_lines(rep, c.w - 4)
    room = c.h - y0 - 3
    app.scroll = min(app.scroll, max(0, len(lines) - room))
    for i, (ln, st) in enumerate(lines[app.scroll: app.scroll + room]):
        c.put(y0 + i, 2, clip(ln, c.w - 4), st)
    more = len(lines) - app.scroll - room
    if more > 0:
        c.put(c.h - 3, c.w - 22, f"(+{more} lines: Down)", "dim")
    c.put(c.h - 2, 2, clip(app.saved, c.w - 4), "dim")
    footer(c, app, "W wiggle test  Enter test again  C Chromebook  Up/Down scroll  D details  Esc back  "
                   "P power off")


def draw_wiggle(c: Canvas, app: App):
    w = app.wiggle
    if not w:
        return draw_wait(c, app)
    mon = w.mon
    secs = mon.now()
    header(c, app, f"WIGGLE TEST - {w.det.title}")
    incs = list(mon.log.incidents)
    n = len(incs)
    big = c.w >= 70 and c.h >= 22
    style = "okbg" if n == 0 else ("failbg" if any(i.worst == "drop" for i in incs) else "warnbg")
    if big:
        bw = c.banner(2, 2, str(n % 1000), style)
        x = bw + 5
    else:
        c.put(2, 2, f" {n} ", style)
        x = 8
    c.put(2, x, "HICCUPS" if n != 1 else "HICCUP", "b")
    c.put(3, x, clip(f"running {monitor.fmt_duration(secs)}   checks: {mon.rates()}", c.w - x - 1), "dim")
    msg = ("Flex the cable near each plug, twist it, push the plugs up/down/sideways."
           if not app.wiggle_by_peer else "Started by the other PC. Wiggle the cable.")
    for i, ln in enumerate(wrap(msg, c.w - x - 1)[:2]):
        c.put(4 + i, x, ln)
    if app.stopping:
        c.put(6, x, "Stopping...", "warn")
    else:
        c.put(6, x, "Enter or W = stop and show the result", "info")
    y = 8 if big else 6
    chans = mon.channels()
    for ch in chans:
        if y >= c.h - 6:
            break
        st = ch.shown
        c.put(y, 2, f"[{TAG.get(st, st)}]", TAG_STYLE.get(st, "n"))
        c.put(y, 9, f"{ch.events:>4d}x" if ch.events else "    .", "fail" if ch.events else "dim")
        body = f"{ch.label:22s} {ch.detail}"
        c.put(y, 16, clip(body, c.w - 18))
        if ch.what and 16 + len(body) + 4 < c.w - 2:
            c.put(y, 16 + len(body) + 2, clip(f"({ch.what})", c.w - 16 - len(body) - 4), "dim")
        y += 1
    y += 1
    if y < c.h - 3:
        c.put(y, 2, "Hiccups (newest first):" if incs else "No hiccups so far.", "b" if incs else "ok")
        y += 1
    for inc in reversed(incs):
        if y >= c.h - 2:
            break
        first = next((e for e in inc.events if e.counts), inc.events[0])
        hint = ", ".join(monitor.HINT_TEXT.get(h, h) for h in inc.hints())
        txt = f"#{inc.n:<3d} {first.clock()} +{inc.start:6.1f}s  {inc.summary()}" + (f"  -> {hint}" if hint else "")
        c.put(y, 2, clip(txt, c.w - 4), "fail" if inc.worst == "drop" else "warn")
        y += 1
    footer(c, app, "stopping..." if app.stopping else "Enter/W stop wiggle test")


def draw_details(c: Canvas, app: App):
    header(c, app, "details")
    lines = app.details()
    room = c.h - 3
    app.scroll = min(app.scroll, max(0, len(lines) - room))
    for i, ln in enumerate(lines[app.scroll: app.scroll + room]):
        c.put(2 + i, 1, clip(ln, c.w - 2))
    footer(c, app, "Up/Down/PgUp/PgDn scroll  Esc back")


def draw_confirm(c: Canvas, app: App):
    what = "Power off" if app.confirm == "poweroff" else "Restart"
    y = c.h // 2 - 1
    c.put(y, 4, " " * (c.w - 8), "warnbg")
    c.put(y + 1, 4, clip(f"   {what} this PC?   Y = yes,  N = no".ljust(c.w - 8), c.w - 8), "warnbg")
    c.put(y + 2, 4, " " * (c.w - 8), "warnbg")


def draw(c: Canvas, app: App):
    st = app.state
    if st == "wait":
        draw_wait(c, app)
    elif st in ("run", "peer"):
        draw_run(c, app)
    elif st == "result":
        draw_result(c, app)
    elif st == "wiggle":
        draw_wiggle(c, app)
    elif st == "details":
        draw_details(c, app)
    if app.confirm:
        draw_confirm(c, app)


# -------------------------------------------------------------- curses
def run_curses(app: App):
    import curses

    def main(scr):
        curses.curs_set(0)
        scr.nodelay(True)
        scr.keypad(True)
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        pairs = {
            "title": (curses.COLOR_WHITE, curses.COLOR_BLUE), "ok": (curses.COLOR_GREEN, bg),
            "fail": (curses.COLOR_RED, bg), "warn": (curses.COLOR_YELLOW, bg), "info": (curses.COLOR_CYAN, bg),
            "okbg": (curses.COLOR_BLACK, curses.COLOR_GREEN), "failbg": (curses.COLOR_WHITE, curses.COLOR_RED),
            "warnbg": (curses.COLOR_BLACK, curses.COLOR_YELLOW), "key": (curses.COLOR_BLACK, curses.COLOR_WHITE),
            "flash": (curses.COLOR_WHITE, curses.COLOR_RED),
        }
        attrs = {"n": curses.A_NORMAL, "b": curses.A_BOLD, "dim": curses.A_DIM}
        for i, (name, (fg, b)) in enumerate(pairs.items(), start=1):
            curses.init_pair(i, fg, b)
            attrs[name] = curses.color_pair(i) | (curses.A_BOLD if name in ("ok", "fail", "warn", "title", "flash")
                                                  else 0)

        class CursesCanvas(Canvas):
            def put(self, y, x, text, style="n"):
                if not (0 <= y < self.h) or x >= self.w or x < 0:
                    return
                text = text[: self.w - x]
                if y == self.h - 1 and x + len(text) >= self.w:
                    text = text[: self.w - x - 1]
                try:
                    scr.addstr(y, x, text, attrs.get(style, 0))
                except curses.error:
                    pass

        keymap = {10: "enter", 13: "enter", curses.KEY_ENTER: "enter", 27: "esc", curses.KEY_UP: "up",
                  curses.KEY_DOWN: "down", curses.KEY_PPAGE: "pgup", curses.KEY_NPAGE: "pgdn",
                  curses.KEY_HOME: "home", 32: " "}
        last_draw = 0.0
        while not app.quit:
            app.tick()
            k = scr.getch()
            while k != -1:
                if k == curses.KEY_RESIZE:
                    curses.update_lines_cols()
                elif k in keymap:
                    app.key(keymap[k])
                elif 0 < k < 256 and chr(k).isprintable():
                    app.key(chr(k).lower())
                k = scr.getch()
            now = time.monotonic()
            if now - last_draw >= 0.1:
                h, w = scr.getmaxyx()
                scr.erase()
                draw(CursesCanvas(h, w), app)
                scr.refresh()
                last_draw = now
                if app.beep_pending:
                    app.beep_pending = False
                    try:
                        curses.beep()
                    except curses.error:
                        pass
            time.sleep(0.03)
    curses.wrapper(main)


def render_text(app: App, h: int = 30, w: int = 100) -> str:
    c = TextCanvas(h, w)
    draw(c, app)
    return c.text()
