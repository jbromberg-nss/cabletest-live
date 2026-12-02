"""USB control-transfer "pings" through usbfs: a cheap, continuous check that a
device behind the cable still answers, with per-transfer latency."""
from __future__ import annotations

import ctypes
import errno
import os
import time
from ctypes import c_uint8, c_uint16, c_uint32, c_void_p
from dataclasses import dataclass, field


class CtrlTransfer(ctypes.Structure):
    _fields_ = [("bRequestType", c_uint8), ("bRequest", c_uint8), ("wValue", c_uint16),
                ("wIndex", c_uint16), ("wLength", c_uint16), ("timeout", c_uint32),
                ("data", c_void_p)]


# _IOWR('U', 0, struct usbdevfs_ctrltransfer)
USBDEVFS_CONTROL = (3 << 30) | (ctypes.sizeof(CtrlTransfer) << 16) | (ord("U") << 8) | 0

# libc ioctl through ctypes: foreign calls release the GIL, so a transfer that
# hangs until its timeout (a cable dropout) never freezes the screen.
_libc = ctypes.CDLL(None, use_errno=True)
_ioctl = _libc.ioctl
_ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
_ioctl.restype = ctypes.c_int


@dataclass
class PingStats:
    label: str
    sent: int = 0
    failed: int = 0
    mismatched: int = 0
    slow: int = 0                  # answers slower than the stall threshold
    max_ms: float = 0.0
    total_ms: float = 0.0
    last_error: str = ""
    lat: list[float] = field(default_factory=list)

    @property
    def avg_ms(self) -> float:
        ok = self.sent - self.failed
        return self.total_ms / ok if ok else 0.0

    def p99_ms(self) -> float:
        if not self.lat:
            return 0.0
        s = sorted(self.lat)
        return s[min(len(s) - 1, int(len(s) * 0.99))]

    def summary(self) -> str:
        if not self.sent:
            return "not run"
        txt = f"{self.sent} requests, {self.failed} failed, worst {self.max_ms:.1f} ms"
        if self.mismatched:
            txt += f", {self.mismatched} corrupted"
        return txt


class UsbPinger:
    """GET_DESCRIPTOR(DEVICE) over and over; device-recipient standard requests
    are allowed through usbfs even while a kernel driver owns the device."""

    def __init__(self, node: str, label: str, stats: PingStats | None = None,
                 reference: bytes | None = None):
        self.node = node
        self.stats = stats or PingStats(label=label)
        self.fd = os.open(node, os.O_RDWR | os.O_CLOEXEC)
        self.buf = ctypes.create_string_buffer(18)
        self.reference = reference

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def ping(self, timeout_ms: int = 250, stall_ms: float = 50.0) -> tuple[bool, float, str]:
        ct = CtrlTransfer(0x80, 6, 0x0100, 0, 18, timeout_ms, ctypes.cast(self.buf, c_void_p))
        t0 = time.perf_counter()
        n = _ioctl(self.fd, USBDEVFS_CONTROL, ctypes.byref(ct))
        ms = (time.perf_counter() - t0) * 1000
        if n < 0:
            err = ctypes.get_errno()
            self.stats.sent += 1
            self.stats.failed += 1
            self.stats.last_error = errno.errorcode.get(err, str(err))
            return False, ms, describe_errno(err)
        self.stats.sent += 1
        self.stats.total_ms += ms
        self.stats.max_ms = max(self.stats.max_ms, ms)
        if len(self.stats.lat) < 200_000:
            self.stats.lat.append(ms)
        data = self.buf.raw[: n if 0 < n <= 18 else 18]
        if self.reference is None:
            self.reference = data
        elif data != self.reference:
            self.stats.mismatched += 1
            return False, ms, "descriptor came back different (corrupted data)"
        if ms > stall_ms:
            self.stats.slow += 1
            return True, ms, f"answered after {ms:.0f} ms"
        return True, ms, ""


def describe_errno(e: int | None) -> str:
    return {
        errno.EPROTO: "transfer error (-71, bad signal)",
        errno.ETIMEDOUT: "no answer (timeout)",
        errno.ENODEV: "device gone (disconnected)",
        errno.ENOENT: "device gone",
        errno.EPIPE: "stalled",
        errno.EILSEQ: "CRC error",
        errno.ESHUTDOWN: "device gone",
        errno.EOVERFLOW: "babble/overflow",
    }.get(e or 0, errno.errorcode.get(e or 0, f"error {e}"))


def ping_burst(node: str, label: str, seconds: float, stop=None) -> PingStats:
    """Ping one device as fast as it answers for `seconds` (quick test)."""
    try:
        p = UsbPinger(node, label)
    except OSError as e:
        st = PingStats(label=label, last_error=describe_errno(e.errno))
        st.failed = 1
        st.sent = 1
        return st
    end = time.monotonic() + seconds
    try:
        while time.monotonic() < end and not (stop and stop.is_set()):
            ok, _, err = p.ping()
            if not ok and "gone" in err:
                break
    finally:
        p.close()
    return p.stats
