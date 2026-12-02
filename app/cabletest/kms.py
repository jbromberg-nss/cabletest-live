"""Drive one display connector at its highest mode with a test pattern, using
the legacy KMS ioctls directly (no libdrm needed).

The console (fbcon) keeps running on the laptop's own screen; we only take a
free CRTC (or the one already driving the target connector). Closing the
device hands the display back to the console.
"""
from __future__ import annotations

import ctypes
import fcntl
import mmap
import os
from ctypes import c_char, c_uint16, c_uint32, c_uint64


def _iowr(nr: int, size: int) -> int:
    return (3 << 30) | (size << 16) | (ord("d") << 8) | nr


def _io(nr: int) -> int:
    return (ord("d") << 8) | nr


class ModeInfo(ctypes.Structure):
    _fields_ = [("clock", c_uint32), ("hdisplay", c_uint16), ("hsync_start", c_uint16),
                ("hsync_end", c_uint16), ("htotal", c_uint16), ("hskew", c_uint16),
                ("vdisplay", c_uint16), ("vsync_start", c_uint16), ("vsync_end", c_uint16),
                ("vtotal", c_uint16), ("vscan", c_uint16), ("vrefresh", c_uint32),
                ("flags", c_uint32), ("type", c_uint32), ("name", c_char * 32)]

    @property
    def refresh(self) -> float:
        if self.htotal and self.vtotal:
            return self.clock * 1000.0 / (self.htotal * self.vtotal)
        return float(self.vrefresh)

    def text(self) -> str:
        return f"{self.hdisplay}x{self.vdisplay}@{self.refresh:.0f}"


class CardRes(ctypes.Structure):
    _fields_ = [("fb_id_ptr", c_uint64), ("crtc_id_ptr", c_uint64), ("connector_id_ptr", c_uint64),
                ("encoder_id_ptr", c_uint64), ("count_fbs", c_uint32), ("count_crtcs", c_uint32),
                ("count_connectors", c_uint32), ("count_encoders", c_uint32),
                ("min_width", c_uint32), ("max_width", c_uint32),
                ("min_height", c_uint32), ("max_height", c_uint32)]


class Crtc(ctypes.Structure):
    _fields_ = [("set_connectors_ptr", c_uint64), ("count_connectors", c_uint32),
                ("crtc_id", c_uint32), ("fb_id", c_uint32), ("x", c_uint32), ("y", c_uint32),
                ("gamma_size", c_uint32), ("mode_valid", c_uint32), ("mode", ModeInfo)]


class GetEncoder(ctypes.Structure):
    _fields_ = [("encoder_id", c_uint32), ("encoder_type", c_uint32), ("crtc_id", c_uint32),
                ("possible_crtcs", c_uint32), ("possible_clones", c_uint32)]


class GetConnector(ctypes.Structure):
    _fields_ = [("encoders_ptr", c_uint64), ("modes_ptr", c_uint64), ("props_ptr", c_uint64),
                ("prop_values_ptr", c_uint64), ("count_modes", c_uint32), ("count_props", c_uint32),
                ("count_encoders", c_uint32), ("encoder_id", c_uint32), ("connector_id", c_uint32),
                ("connector_type", c_uint32), ("connector_type_id", c_uint32),
                ("connection", c_uint32), ("mm_width", c_uint32), ("mm_height", c_uint32),
                ("subpixel", c_uint32), ("pad", c_uint32)]


class FbCmd(ctypes.Structure):
    _fields_ = [("fb_id", c_uint32), ("width", c_uint32), ("height", c_uint32), ("pitch", c_uint32),
                ("bpp", c_uint32), ("depth", c_uint32), ("handle", c_uint32)]


class CreateDumb(ctypes.Structure):
    _fields_ = [("height", c_uint32), ("width", c_uint32), ("bpp", c_uint32), ("flags", c_uint32),
                ("handle", c_uint32), ("pitch", c_uint32), ("size", c_uint64)]


class MapDumb(ctypes.Structure):
    _fields_ = [("handle", c_uint32), ("pad", c_uint32), ("offset", c_uint64)]


class DestroyDumb(ctypes.Structure):
    _fields_ = [("handle", c_uint32)]


SET_MASTER = _io(0x1E)
DROP_MASTER = _io(0x1F)
GETRESOURCES = _iowr(0xA0, ctypes.sizeof(CardRes))
GETCRTC = _iowr(0xA1, ctypes.sizeof(Crtc))
SETCRTC = _iowr(0xA2, ctypes.sizeof(Crtc))
GETENCODER = _iowr(0xA6, ctypes.sizeof(GetEncoder))
GETCONNECTOR = _iowr(0xA7, ctypes.sizeof(GetConnector))
ADDFB = _iowr(0xAE, ctypes.sizeof(FbCmd))
RMFB = _iowr(0xAF, 4)
CREATE_DUMB = _iowr(0xB2, ctypes.sizeof(CreateDumb))
MAP_DUMB = _iowr(0xB3, ctypes.sizeof(MapDumb))
DESTROY_DUMB = _iowr(0xB4, ctypes.sizeof(DestroyDumb))

MODE_TYPE_PREFERRED = 1 << 3
CONNECTED = 1
CONNECTOR_TYPES = {1: "VGA", 2: "DVI-I", 3: "DVI-D", 4: "DVI-A", 10: "DP", 11: "HDMI-A",
                   12: "HDMI-B", 13: "TV", 14: "eDP", 15: "Virtual", 16: "DSI", 17: "DPI", 20: "USB"}


class KmsError(Exception):
    pass


def _arr(ctype, n):
    return (ctype * max(n, 1))()


class Kms:
    def __init__(self, card_node: str):
        self.card_node = card_node
        try:
            self.fd = os.open(card_node, os.O_RDWR | os.O_CLOEXEC)
        except OSError as e:
            raise KmsError(f"can't open {card_node}: {e.strerror}") from e
        self.fb_id = 0
        self.handle = 0
        self.map: mmap.mmap | None = None
        self.crtc_id = 0

    def _ioctl(self, req: int, obj) -> None:
        fcntl.ioctl(self.fd, req, obj, True)

    def take_master(self) -> None:
        try:
            fcntl.ioctl(self.fd, SET_MASTER, 0)
        except OSError as e:
            raise KmsError("another program is controlling the display") from e

    def resources(self) -> tuple[list[int], list[int], list[int]]:
        res = CardRes()
        self._ioctl(GETRESOURCES, res)
        crtcs, conns, encs = (_arr(c_uint32, res.count_crtcs), _arr(c_uint32, res.count_connectors),
                              _arr(c_uint32, res.count_encoders))
        n = (res.count_crtcs, res.count_connectors, res.count_encoders)
        res2 = CardRes(crtc_id_ptr=ctypes.addressof(crtcs), connector_id_ptr=ctypes.addressof(conns),
                       encoder_id_ptr=ctypes.addressof(encs), count_crtcs=n[0],
                       count_connectors=n[1], count_encoders=n[2])
        self._ioctl(GETRESOURCES, res2)
        return list(crtcs[:min(n[0], res2.count_crtcs)]), list(conns[:min(n[1], res2.count_connectors)]), \
            list(encs[:min(n[2], res2.count_encoders)])

    def connector(self, cid: int) -> dict:
        c = GetConnector(connector_id=cid)
        self._ioctl(GETCONNECTOR, c)            # probes the connector
        nm, ne = c.count_modes, c.count_encoders
        modes, encs = _arr(ModeInfo, nm), _arr(c_uint32, ne)
        c2 = GetConnector(connector_id=cid, modes_ptr=ctypes.addressof(modes), count_modes=nm,
                          encoders_ptr=ctypes.addressof(encs), count_encoders=ne)
        self._ioctl(GETCONNECTOR, c2)
        got = min(nm, c2.count_modes)
        return {
            "id": cid,
            "type": CONNECTOR_TYPES.get(c2.connector_type, str(c2.connector_type)),
            "type_id": c2.connector_type_id,
            "connected": c2.connection == CONNECTED,
            "encoder_id": c2.encoder_id,
            "encoders": list(encs[:min(ne, c2.count_encoders)]),
            "modes": [ModeInfo.from_buffer_copy(modes[i]) for i in range(got)],
        }

    def encoder(self, eid: int) -> GetEncoder:
        e = GetEncoder(encoder_id=eid)
        self._ioctl(GETENCODER, e)
        return e

    def crtc(self, crtc_id: int) -> Crtc:
        c = Crtc(crtc_id=crtc_id)
        self._ioctl(GETCRTC, c)
        return c

    def find_connector(self, ctype: str, type_id: int) -> dict:
        _, conns, _ = self.resources()
        for cid in conns:
            info = self.connector(cid)
            if info["type"] == ctype and info["type_id"] == type_id:
                return info
        raise KmsError(f"connector {ctype}-{type_id} not found")

    def pick_crtc(self, conn: dict) -> int:
        crtcs, _, _ = self.resources()
        if conn["encoder_id"]:
            enc = self.encoder(conn["encoder_id"])
            if enc.crtc_id:
                return enc.crtc_id
        for eid in conn["encoders"]:
            enc = self.encoder(eid)
            for i, crtc_id in enumerate(crtcs):
                if enc.possible_crtcs & (1 << i) and not self.crtc(crtc_id).mode_valid:
                    return crtc_id
        raise KmsError("no free display pipe for this connector")

    def make_fb(self, width: int, height: int) -> None:
        cd = CreateDumb(width=width, height=height, bpp=32)
        self._ioctl(CREATE_DUMB, cd)
        self.handle = cd.handle
        fb = FbCmd(width=width, height=height, pitch=cd.pitch, bpp=32, depth=24, handle=cd.handle)
        self._ioctl(ADDFB, fb)
        self.fb_id = fb.fb_id
        md = MapDumb(handle=cd.handle)
        self._ioctl(MAP_DUMB, md)
        self.map = mmap.mmap(self.fd, cd.size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE,
                             offset=md.offset)
        draw_pattern(self.map, width, height, cd.pitch)

    def set_mode(self, crtc_id: int, conn_id: int, mode: ModeInfo) -> None:
        ids = (c_uint32 * 1)(conn_id)
        c = Crtc(set_connectors_ptr=ctypes.addressof(ids), count_connectors=1, crtc_id=crtc_id,
                 fb_id=self.fb_id, mode_valid=1, mode=mode)
        self._ioctl(SETCRTC, c)
        self.crtc_id = crtc_id

    def close(self) -> None:
        try:
            if self.map is not None:
                self.map.close()
            if self.fb_id:
                fcntl.ioctl(self.fd, RMFB, c_uint32(self.fb_id), True)
            if self.handle:
                self._ioctl(DESTROY_DUMB, DestroyDumb(handle=self.handle))
        except OSError:
            pass
        try:
            fcntl.ioctl(self.fd, DROP_MASTER, 0)
        except OSError:
            pass
        os.close(self.fd)
        self.fd = -1


def mode_order(modes: list[ModeInfo]) -> list[ModeInfo]:
    """Highest bandwidth first; preferred mode wins ties."""
    return sorted(modes, key=lambda m: (m.clock, bool(m.type & MODE_TYPE_PREFERRED), m.refresh),
                  reverse=True)


def draw_pattern(buf, width: int, height: int, pitch: int) -> None:
    """Colour bars over a 1-pixel black/white checkerboard (XRGB8888)."""
    bars = [(255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0),
            (255, 0, 255), (255, 0, 0), (0, 0, 255), (16, 16, 16)]
    row = bytearray()
    for x in range(width):
        r, g, b = bars[min(x * len(bars) // width, len(bars) - 1)]
        row += bytes((b, g, r, 0))
    row = bytes(row) + bytes(pitch - width * 4)
    white, black = b"\xff\xff\xff\x00", b"\x00\x00\x00\x00"
    check_a = (white + black) * (width // 2) + white * (width % 2)
    check_b = (black + white) * (width // 2) + black * (width % 2)
    check_a += bytes(pitch - len(check_a))
    check_b += bytes(pitch - len(check_b))
    split = height * 2 // 3
    for y in range(height):
        off = y * pitch
        if y < split:
            buf[off:off + pitch] = row
        else:
            buf[off:off + pitch] = check_a if y % 2 else check_b


class DisplayStress:
    """Context manager: light `connector` (e.g. DP-1) at its best mode."""

    def __init__(self, card_node: str, ctype: str, type_id: int, log=lambda s: None):
        self.card_node, self.ctype, self.type_id, self.log = card_node, ctype, type_id, log
        self.kms: Kms | None = None
        self.mode_text = ""
        self.tried: list[str] = []

    def __enter__(self):
        self.kms = Kms(self.card_node)
        try:
            self.kms.take_master()
            conn = self.kms.find_connector(self.ctype, self.type_id)
            if not conn["connected"]:
                raise KmsError("display is not connected")
            if not conn["modes"]:
                raise KmsError("display reports no modes")
            crtc_id = self.kms.pick_crtc(conn)
            last_err = None
            for mode in mode_order(conn["modes"])[:6]:
                self.tried.append(mode.text())
                try:
                    if self.kms.fb_id:
                        self.kms.close()
                        self.kms = Kms(self.card_node)
                        self.kms.take_master()
                    self.kms.make_fb(mode.hdisplay, mode.vdisplay)
                    self.kms.set_mode(crtc_id, conn["id"], mode)
                    self.mode_text = mode.text()
                    self.log(f"display set to {self.mode_text}")
                    return self
                except OSError as e:
                    last_err = e
                    self.log(f"mode {mode.text()} refused: {e.strerror}")
            raise KmsError(f"display refused every mode ({last_err.strerror if last_err else '?'})")
        except BaseException:
            self.kms.close()
            self.kms = None
            raise

    def __exit__(self, *exc):
        if self.kms:
            self.kms.close()
            self.kms = None
