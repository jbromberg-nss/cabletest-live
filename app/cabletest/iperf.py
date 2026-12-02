"""iperf3 client/server with live --json-stream parsing."""
from __future__ import annotations

import json
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .sysfs import Runner

PORT = 5201


@dataclass
class IperfResult:
    mode: str                      # fwd / rev / bidir
    ok: bool = False
    error: str = ""
    sent_bps: float = 0.0          # client -> server (fwd/bidir), server -> client (rev)
    recv_bps: float = 0.0          # what arrived
    rev_sent_bps: float = 0.0      # bidir: server -> client
    rev_recv_bps: float = 0.0
    retransmits: int | None = None
    intervals: list[float] = field(default_factory=list)
    rev_intervals: list[float] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def gbps(self) -> float:
        return round(self.recv_bps / 1e9, 2)

    @property
    def rev_gbps(self) -> float:
        return round(self.rev_recv_bps / 1e9, 2)

    def text(self) -> str:
        if not self.ok:
            return f"failed: {self.error or 'no result'}"
        if self.mode == "bidir":
            return f"{self.gbps:.2f} + {self.rev_gbps:.2f} Gb/s at the same time"
        return f"{self.gbps:.2f} Gb/s"


def parse_line(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        return json.loads(line)
    except ValueError:
        return None


def apply_event(res: IperfResult, ev: dict, on_interval=None) -> None:
    kind, data = ev.get("event"), ev.get("data")
    if kind == "interval" and isinstance(data, dict):
        s = data.get("sum") or {}
        if s.get("omitted"):
            return
        bps = float(s.get("bits_per_second") or 0)
        res.intervals.append(bps)
        rb = None
        if "sum_bidir_reverse" in data:
            rb = float((data["sum_bidir_reverse"] or {}).get("bits_per_second") or 0)
            res.rev_intervals.append(rb)
        if on_interval:
            on_interval(bps, rb)
    elif kind == "end" and isinstance(data, dict):
        ss, sr = data.get("sum_sent") or {}, data.get("sum_received") or {}
        res.sent_bps = float(ss.get("bits_per_second") or 0)
        res.recv_bps = float(sr.get("bits_per_second") or 0)
        res.retransmits = ss.get("retransmits")
        res.seconds = float(sr.get("seconds") or ss.get("seconds") or 0)
        if "sum_received_bidir_reverse" in data:
            res.rev_sent_bps = float((data.get("sum_sent_bidir_reverse") or {}).get("bits_per_second") or 0)
            res.rev_recv_bps = float((data.get("sum_received_bidir_reverse") or {}).get("bits_per_second") or 0)
        res.ok = res.recv_bps > 0
    elif kind == "error":
        res.error = str(data)


class Iperf:
    def __init__(self, runner: Runner | None = None, binary: str = "iperf3"):
        self.runner = runner or Runner()
        self.binary = binary
        self.server_proc: subprocess.Popen | None = None

    def start_server(self, bind: str | None = None, port: int = PORT) -> None:
        if self.server_proc and self.server_proc.poll() is None:
            return
        args = [self.binary, "-s", "-p", str(port)]
        if bind:
            args += ["-B", bind]
        try:
            self.server_proc = self.runner.popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.server_proc = None

    def stop_server(self) -> None:
        if self.server_proc and self.server_proc.poll() is None:
            self.server_proc.terminate()
            try:
                self.server_proc.wait(2)
            except subprocess.TimeoutExpired:
                self.server_proc.kill()
        self.server_proc = None

    def run(self, host: str, mode: str = "fwd", seconds: float = 8, parallel: int = 4,
            interval: float = 1.0, omit: int = 1, port: int = PORT, on_interval=None,
            stop: threading.Event | None = None) -> IperfResult:
        res = IperfResult(mode=mode)
        args = [self.binary, "-c", host, "-p", str(port), "-t", str(seconds), "-P", str(parallel),
                "-i", str(interval), "-O", str(omit), "--json-stream", "--connect-timeout", "3000"]
        if mode == "rev":
            args.append("-R")
        elif mode == "bidir":
            args.append("--bidir")
        try:
            proc = self.runner.popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        except OSError as e:
            res.error = f"can't run iperf3: {e.strerror}"
            return res
        stopper = None
        if stop is not None:
            def watch():
                while proc.poll() is None:
                    if stop.wait(0.1):
                        try:
                            proc.send_signal(signal.SIGINT)
                        except OSError:
                            pass
                        return
            stopper = threading.Thread(target=watch, daemon=True)
            stopper.start()
        deadline = time.monotonic() + seconds + omit + 30
        try:
            for line in proc.stdout:
                ev = parse_line(line)
                if ev:
                    apply_event(res, ev, on_interval)
                if time.monotonic() > deadline:
                    proc.kill()
                    res.error = res.error or "iperf3 hung"
                    break
        finally:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
            err = (proc.stderr.read() if proc.stderr else "") or ""
            if not res.ok and not res.error:
                res.error = err.strip().splitlines()[-1] if err.strip() else f"iperf3 exit code {proc.returncode}"
        return res
