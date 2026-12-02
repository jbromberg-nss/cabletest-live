"""Filesystem access with a root prefix, so tests and the simulator can point
every hardware read at a fake /sys, /dev and /proc tree."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass


class Sys:
    def __init__(self, root: str = "/"):
        self.root = os.path.abspath(root)

    def p(self, path: str) -> str:
        """Real path for a path in the (possibly fake) root."""
        return os.path.join(self.root, path.lstrip("/"))

    def unp(self, real: str) -> str:
        """Inverse of p(): real path -> path inside the root."""
        real = os.path.abspath(real)
        if self.root == "/":
            return real
        if real == self.root:
            return "/"
        if real.startswith(self.root + "/"):
            return real[len(self.root):]
        return real

    def read(self, path: str, default: str | None = None) -> str | None:
        try:
            with open(self.p(path), "rb") as f:
                return f.read().decode("utf-8", "replace").strip()
        except OSError:
            return default

    def read_bytes(self, path: str) -> bytes | None:
        try:
            with open(self.p(path), "rb") as f:
                return f.read()
        except OSError:
            return None

    def read_int(self, path: str, default: int | None = None, base: int = 0) -> int | None:
        v = self.read(path)
        if v is None or v == "":
            return default
        try:
            return int(v.split()[0], base)
        except ValueError:
            return default

    def write(self, path: str, value: str) -> str | None:
        """Write a sysfs attribute. Returns None on success, else the reason it failed."""
        try:
            with open(self.p(path), "w") as f:
                f.write(value)
            return None
        except OSError as e:
            return e.strerror or str(e)

    def ls(self, path: str) -> list[str]:
        try:
            return sorted(os.listdir(self.p(path)))
        except OSError:
            return []

    def exists(self, path: str) -> bool:
        return os.path.exists(self.p(path))

    def isdir(self, path: str) -> bool:
        return os.path.isdir(self.p(path))

    def resolve(self, path: str) -> str | None:
        """Follow symlinks; return the resolved path inside the root."""
        real = self.p(path)
        if not os.path.lexists(real):
            return None
        return self.unp(os.path.realpath(real))

    def link_name(self, path: str) -> str | None:
        """Basename of where a symlink points (e.g. 'port0' for .../connector)."""
        r = self.resolve(path)
        return os.path.basename(r) if r else None


def bracketed(value: str | None) -> str | None:
    """'[host] device' -> 'host'; plain values pass through."""
    if not value:
        return value
    for tok in value.split():
        if tok.startswith("[") and tok.endswith("]"):
            return tok[1:-1]
    return value.strip()


@dataclass
class CmdResult:
    rc: int
    out: str
    err: str


class Runner:
    """Runs external commands. The simulator swaps in a fake."""

    def run(self, args: list[str], timeout: float = 30, input: str | None = None) -> CmdResult:
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=input)
            return CmdResult(p.returncode, p.stdout, p.stderr)
        except FileNotFoundError:
            return CmdResult(127, "", f"{args[0]}: not found")
        except subprocess.TimeoutExpired as e:
            return CmdResult(124, e.stdout or "" if isinstance(e.stdout, str) else "", "timeout")

    def popen(self, args: list[str], **kw) -> subprocess.Popen:
        return subprocess.Popen(args, **kw)
