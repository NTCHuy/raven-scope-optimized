"""Traffic stimulus: keep downlink frames flowing so kernel RSSI stays fresh.

Linux reports "signal of the last received frame". On an idle link that is a
beacon every ~100 ms at best, and many drivers only update the station signal
on *data* frames. More received frames per second = more independent channel
measurements per second = more information. We therefore elicit small echo
replies from the gateway at a configurable rate (default 50 Hz, ~4 KB/s).

Preferred path: an unprivileged ICMP datagram socket (no root, no subprocess;
allowed by `net.ipv4.ping_group_range` on all mainstream distros). Fallback:
the system `ping` binary at the fastest interval it accepts (modern iputils
permits 2 ms for normal users, older versions 200 ms).
"""

from __future__ import annotations

import shutil
import socket
import struct
import subprocess
import threading
import time
from typing import Optional


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return ~s & 0xFFFF


class TrafficStimulus:
    def __init__(self, host: str, rate_hz: float = 50.0):
        self.host = host
        self.rate_hz = max(1.0, rate_hz)
        self.mode = "off"
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> str:
        sock = self._open_icmp()
        if sock is not None:
            self.mode = f"icmp {self.rate_hz:.0f} Hz"
            self._thread = threading.Thread(
                target=self._icmp_loop, args=(sock,), daemon=True)
            self._thread.start()
            return self.mode
        if self._start_ping_binary():
            return self.mode
        self.mode = "off"
        return self.mode

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # -- ICMP datagram socket ---------------------------------------------
    def _open_icmp(self) -> Optional[socket.socket]:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM,
                              socket.IPPROTO_ICMP)
            s.setblocking(False)
            s.connect((self.host, 0))
            return s
        except Exception:
            return None

    def _icmp_loop(self, sock: socket.socket) -> None:
        period = 1.0 / self.rate_hz
        seq = 0
        nxt = time.monotonic()
        try:
            while not self._stop.is_set():
                seq = (seq + 1) & 0xFFFF
                hdr = struct.pack("!BBHHH", 8, 0, 0, 0, seq)
                payload = b"rvn"
                pkt = struct.pack("!BBHHH", 8, 0,
                                  _checksum(hdr + payload), 0, seq) + payload
                try:
                    sock.send(pkt)
                except OSError:
                    pass
                # drain replies so the socket buffer never fills
                while True:
                    try:
                        sock.recv(512)
                    except OSError:
                        break
                nxt += period
                delay = nxt - time.monotonic()
                if delay > 0:
                    self._stop.wait(delay)
                else:
                    nxt = time.monotonic()
        finally:
            try:
                sock.close()
            except Exception:
                pass

    # -- ping binary fallback ---------------------------------------------
    def _start_ping_binary(self) -> bool:
        if not shutil.which("ping"):
            return False
        for interval in (max(0.002, 1.0 / self.rate_hz), 0.2):
            try:
                proc = subprocess.Popen(
                    ["ping", "-q", "-i", f"{interval:g}", "-s", "8", self.host],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                return False
            time.sleep(0.3)
            if proc.poll() is None:
                self._proc = proc
                self.mode = f"ping {1.0 / interval:.0f} Hz"
                return True
        return False
