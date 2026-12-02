#!/usr/bin/env python3
"""Boot the stick image in QEMU with Secure Boot on and take screenshots.

Usage:  python3 image/vmtest.py [--image dist/cabletest-live-YYYYMMDD.img]
                                [--seconds 240] [--every 20] [--keys 60:d,90:esc]
                                [--type 100 'lsusb -t\\n'] [--no-secure-boot] [--fetch-qemu]

The VM boots a throwaway copy of the image from an emulated USB stick (xHCI),
using OVMF with Microsoft's keys enrolled, which is the same shim -> GRUB ->
kernel chain a Dell checks. Screenshots (PNG) and the serial log go to
dist/vmtest/. --keys sends key presses at the given second marks (QEMU key
names: d, esc, ret, w, alt-f2 ...). --type SECONDS TEXT types TEXT (US layout,
"\\n" for Enter), e.g. into the root shell that S opens.

QEMU comes from the system if installed. Otherwise --fetch-qemu downloads
qemu-system-x86 and ovmf (plus whatever this Debian host lacks) into the
build work folder and runs them from there, without root. No KVM is needed,
but software emulation takes a few minutes to boot.
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "image"))
import build  # noqa: E402  (shares the apt setup and work folder)

QROOT = build.WORK / "qemu-root"
QDEBS = build.WORK / "qemu-debs"
VMDIR = build.WORK / "vmtest"
OUTDIR = build.OUT / "vmtest"
QEMU_PKGS = ["qemu-system-x86", "ovmf"]


def fetch_qemu() -> None:
    """Download what this host lacks for QEMU + OVMF and unpack it into QROOT."""
    import re
    opts = [("Dir::State::status=/var/lib/dpkg/status" if o.startswith("Dir::State::status=") else o)
            for o in build.apt_opts()]
    sim = subprocess.run(["apt-get", *opts, "install", "-s", "-y", *QEMU_PKGS],
                         check=True, capture_output=True, text=True).stdout
    names = re.findall(r"^Inst (\S+) ", sim, re.M)
    QDEBS.mkdir(parents=True, exist_ok=True)
    if names:
        build.run(["apt-get", *build.apt_opts(), "download", *names], cwd=QDEBS)
    QROOT.mkdir(parents=True, exist_ok=True)
    for deb in sorted(QDEBS.glob("*.deb")):
        build.run(["dpkg-deb", "-x", deb, QROOT])


def qemu_env() -> tuple[list[str], dict[str, str], Path]:
    """QEMU command prefix, environment and the OVMF folder."""
    env = dict(os.environ)
    if shutil.which("qemu-system-x86_64") and Path("/usr/share/OVMF/OVMF_CODE_4M.secboot.fd").exists():
        return ["qemu-system-x86_64"], env, Path("/usr/share/OVMF")
    exe = QROOT / "usr/bin/qemu-system-x86_64"
    if not exe.exists():
        sys.exit("QEMU not found: install qemu-system-x86 and ovmf, or run with --fetch-qemu")
    lib = QROOT / "usr/lib/x86_64-linux-gnu"
    env["LD_LIBRARY_PATH"] = f"{lib}:{env['LD_LIBRARY_PATH']}" if env.get("LD_LIBRARY_PATH") else str(lib)
    env["QEMU_MODULE_DIR"] = str(lib / "qemu")
    return [str(exe), "-L", str(QROOT / "usr/share/qemu"), "-L", str(QROOT / "usr/share/seabios")], \
        env, QROOT / "usr/share/OVMF"


def ppm_to_png(ppm: bytes) -> bytes:
    # P6 header: magic, width, height, maxval, then one whitespace byte
    fields, pos = [], 0
    while len(fields) < 4:
        while ppm[pos:pos + 1].isspace():
            pos += 1
        if ppm[pos:pos + 1] == b"#":
            pos = ppm.index(b"\n", pos) + 1
            continue
        end = pos
        while not ppm[end:end + 1].isspace():
            end += 1
        fields.append(ppm[pos:end])
        pos = end
    pos += 1
    w, h = int(fields[1]), int(fields[2])
    raw = b"".join(b"\0" + ppm[pos + y * w * 3: pos + (y + 1) * w * 3] for y in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


SHIFTED = {'!': '1', '@': '2', '#': '3', '$': '4', '%': '5', '^': '6', '&': '7', '*': '8', '(': '9',
           ')': '0', '_': 'minus', '+': 'equal', '>': 'dot', '<': 'comma', '?': 'slash', ':': 'semicolon',
           '"': 'apostrophe', '{': 'bracket_left', '}': 'bracket_right', '|': 'backslash', '~': 'grave_accent'}
PLAIN = {' ': 'spc', '\n': 'ret', '-': 'minus', '=': 'equal', '.': 'dot', ',': 'comma', '/': 'slash',
         ';': 'semicolon', "'": 'apostrophe', '[': 'bracket_left', ']': 'bracket_right', '\\': 'backslash',
         '`': 'grave_accent', '\t': 'tab'}


def key_names(text: str) -> list[str]:
    """Characters -> QEMU sendkey names for a US keyboard."""
    out = []
    for ch in text.replace("\\n", "\n"):
        if ch.isascii() and (ch.islower() or ch.isdigit()):
            out.append(ch)
        elif ch.isascii() and ch.isupper():
            out.append(f"shift-{ch.lower()}")
        elif ch in PLAIN:
            out.append(PLAIN[ch])
        elif ch in SHIFTED:
            out.append(f"shift-{SHIFTED[ch]}")
        else:
            raise ValueError(f"can't type {ch!r}")
    return out


class Monitor:
    """QEMU's human monitor over a unix socket."""

    def __init__(self, path: Path, timeout: float = 30):
        end = time.monotonic() + timeout
        while True:
            try:
                self.s = socket.socket(socket.AF_UNIX)
                self.s.connect(str(path))
                break
            except OSError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.2)
        self.s.settimeout(30)
        self._read_prompt()

    def _read_prompt(self) -> str:
        buf = b""
        while not buf.endswith(b"(qemu) "):
            data = self.s.recv(4096)
            if not data:
                raise ConnectionError("monitor closed")
            buf += data
        return buf.decode(errors="replace")

    def cmd(self, line: str) -> str:
        self.s.sendall(line.encode() + b"\n")
        return self._read_prompt()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", type=Path, help="stick image (default: newest dist/*.img)")
    ap.add_argument("--seconds", type=float, default=240)
    ap.add_argument("--every", type=float, default=20, help="seconds between screenshots")
    ap.add_argument("--keys", default="", help="comma list of SECONDS:KEY, e.g. 120:d,150:esc")
    ap.add_argument("--type", nargs=2, action="append", default=[], metavar=("SECONDS", "TEXT"),
                    help="type TEXT at SECONDS (\\n = Enter); repeatable")
    ap.add_argument("--no-secure-boot", action="store_true")
    ap.add_argument("--fetch-qemu", action="store_true")
    ap.add_argument("--memory", default="2048")
    args = ap.parse_args()

    if args.fetch_qemu:
        fetch_qemu()
    img = args.image or max(build.OUT.glob("cabletest-live-*.img"), key=lambda p: p.stat().st_mtime, default=None)
    if not img or not img.exists():
        sys.exit("no image: build one first (python3 image/build.py)")
    prefix, env, ovmf = qemu_env()

    if VMDIR.exists():
        shutil.rmtree(VMDIR)
    VMDIR.mkdir(parents=True)
    if OUTDIR.exists():
        shutil.rmtree(OUTDIR)
    OUTDIR.mkdir(parents=True)
    stick = VMDIR / "stick.img"
    shutil.copyfile(img, stick)
    sb = not args.no_secure_boot
    code = ovmf / ("OVMF_CODE_4M.secboot.fd" if sb else "OVMF_CODE_4M.fd")
    vars_ = VMDIR / "OVMF_VARS.fd"
    shutil.copyfile(ovmf / ("OVMF_VARS_4M.ms.fd" if sb else "OVMF_VARS_4M.fd"), vars_)
    mon = VMDIR / "monitor.sock"
    serial = OUTDIR / "serial.log"

    cmd = [*prefix,
           "-machine", "q35,smm=on" if sb else "q35", "-accel", "tcg,thread=multi", "-cpu", "max",
           "-smp", "4", "-m", args.memory, "-no-reboot", "-display", "none", "-vga", "std",
           "-global", "ICH9-LPC.disable_s3=1",
           "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
           "-drive", f"if=pflash,format=raw,unit=1,file={vars_}",
           "-device", "qemu-xhci,id=xhci",
           "-drive", f"if=none,id=stick,format=raw,file={stick}",
           "-device", "usb-storage,bus=xhci.0,drive=stick,removable=on",
           "-nic", "none", "-serial", f"file:{serial}",
           "-monitor", f"unix:{mon},server,nowait"]
    if sb:
        cmd[cmd.index("-global"):cmd.index("-global")] = ["-global", "driver=cfi.pflash01,property=secure,value=on"]
    print(f"booting {img.name} ({'Secure Boot on' if sb else 'Secure Boot off'}); screenshots -> {OUTDIR}")
    qemu = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    keys = [(float(t), [k]) for t, k in (x.split(":", 1) for x in args.keys.split(",") if x)]
    keys += [(float(t), key_names(text)) for t, text in args.type]
    keys.sort(key=lambda x: x[0])
    try:
        m = Monitor(mon)
        t0 = time.monotonic()
        next_shot, n = args.every, 0
        while True:
            now = time.monotonic() - t0
            if qemu.poll() is not None:
                print(f"QEMU exited ({qemu.returncode}) after {now:.0f} s:\n{qemu.stdout.read()}")
                return 1
            while keys and keys[0][0] <= now:
                seq = keys.pop(0)[1]
                for k in seq:
                    m.cmd(f"sendkey {k} 40")
                    time.sleep(0.03)
                print(f"  {now:6.1f}s  keys {' '.join(seq)[:100]}")
            if now >= next_shot or now >= args.seconds:
                n += 1
                ppm = VMDIR / "shot.ppm"
                m.cmd(f"screendump {ppm}")
                for _ in range(50):
                    if ppm.exists() and ppm.stat().st_size > 0:
                        break
                    time.sleep(0.1)
                png = OUTDIR / f"shot-{n:02d}-{int(now):04d}s.png"
                png.write_bytes(ppm_to_png(ppm.read_bytes()))
                ppm.unlink()
                print(f"  {now:6.1f}s  {png}", flush=True)
                next_shot += args.every
            if now >= args.seconds:
                break
            time.sleep(0.2)
    finally:
        if qemu.poll() is None:
            qemu.terminate()
            try:
                qemu.wait(10)
            except subprocess.TimeoutExpired:
                qemu.kill()
    print(f"serial log: {serial}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
