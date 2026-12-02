"""Talking to the tester on the other PC over the Thunderbolt network:
JSON lines over TCP port 5299. The PC whose host-router UUID sorts lower
drives the test; the other one shows progress and the same results."""
from __future__ import annotations

import json
import socket
import threading
import time

PORT = 5299
NET = "10.77.0.0/30"


def ip_for(lower: bool) -> tuple[str, str]:
    """(our address, peer address)."""
    return ("10.77.0.1", "10.77.0.2") if lower else ("10.77.0.2", "10.77.0.1")


class PeerServer:
    """Accepts connections from the other tester; `handler(msg) -> reply|None`."""

    def __init__(self, handler, bind: str = "0.0.0.0", port: int = PORT):
        self.handler = handler
        self.bind, self.port = bind, port
        self.sock: socket.socket | None = None
        self.stop_event = threading.Event()
        self.clients: list[socket.socket] = []
        self.thread: threading.Thread | None = None

    def start(self) -> bool:
        if self.sock:
            return True
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((self.bind, self.port))
            s.listen(4)
            s.settimeout(0.5)
        except OSError:
            s.close()
            return False
        self.sock = s
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._accept, daemon=True, name="peer-accept")
        self.thread.start()
        return True

    def _accept(self):
        while not self.stop_event.is_set():
            try:
                c, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.clients.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True, name="peer-conn").start()

    def _serve(self, c: socket.socket):
        f = c.makefile("rwb", buffering=0)
        try:
            for raw in f:
                try:
                    msg = json.loads(raw.decode())
                except ValueError:
                    continue
                try:
                    reply = self.handler(msg)
                except Exception as e:                 # never kill the connection on a bug
                    reply = {"op": "error", "error": repr(e)}
                if reply is not None:
                    reply.setdefault("id", msg.get("id"))
                    f.write((json.dumps(reply) + "\n").encode())
        except OSError:
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass
            if c in self.clients:
                self.clients.remove(c)

    def stop(self):
        self.stop_event.set()
        for c in list(self.clients):
            try:
                c.close()
            except OSError:
                pass
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)      # wakes accept() so the port is free right away
            except OSError:
                pass
            self.sock.close()
            self.sock = None
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(1.0)
        self.thread = None


class PeerClient:
    def __init__(self, host: str, port: int = PORT):
        self.host, self.port = host, port
        self.sock: socket.socket | None = None
        self.f = None
        self.lock = threading.Lock()
        self.next_id = 1

    def connect(self, timeout: float = 60, stop: threading.Event | None = None) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end and not (stop and stop.is_set()):
            try:
                s = socket.create_connection((self.host, self.port), timeout=2)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.sock = s
                self.f = s.makefile("rwb", buffering=0)
                return True
            except OSError:
                time.sleep(0.5)
        return False

    def request(self, msg: dict, timeout: float = 10) -> dict | None:
        with self.lock:
            if not self.sock:
                return None
            msg = dict(msg, id=self.next_id)
            self.next_id += 1
            try:
                self.sock.settimeout(timeout)
                self.f.write((json.dumps(msg) + "\n").encode())
                while True:
                    raw = self.f.readline()
                    if not raw:
                        self.close()
                        return None
                    try:
                        rep = json.loads(raw.decode())
                    except ValueError:
                        continue
                    if rep.get("id") == msg["id"]:
                        return rep
            except OSError:
                self.close()
                return None

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        self.sock = None
        self.f = None
