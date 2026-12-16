"""Linux Monitor-Mode Raw 802.11 Radiotap Capture (requires root / sudo).

Sniffs raw 802.11 frames over AF_PACKET directly from the wireless interface
in monitor mode so EVERY nearby router, mesh node, and phone hotspot on the
selected channel becomes a live ~10 Hz passive radar illuminator — without
connecting or logging into any WiFi network.

Automatically restores the interface back to `managed` mode, re-enables
NetworkManager control, and restores original power-save state on exit.
"""

from __future__ import annotations

import atexit
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .base import CaptureBackend, Sample
from .power import PowerSaveGuard, is_root

ETH_P_ALL = 0x0003

# Standard Radiotap field (alignment, size) for present bits 0..28
_RT_FIELDS: Dict[int, Tuple[int, int]] = {
    0: (8, 8),    # TSFT
    1: (1, 1),    # Flags
    2: (1, 1),    # Rate
    3: (2, 4),    # Channel (freq u16, flags u16)
    4: (2, 2),    # FHSS
    5: (1, 1),    # dBm Antenna Signal (s8)
    6: (1, 1),    # dBm Antenna Noise (s8)
    7: (2, 2),    # Lock Quality
    8: (2, 2),    # TX Attenuation
    9: (2, 2),    # dB TX Attenuation
    10: (1, 1),   # dBm TX Power
    11: (1, 1),   # Antenna index (u8)
    12: (1, 1),   # dB Antenna Signal
    13: (1, 1),   # dB Antenna Noise
    14: (2, 2),   # RX Flags
    15: (2, 2),   # TX Flags
    16: (1, 1),   # RTS Retries
    17: (1, 1),   # Data Retries
    18: (4, 8),   # XChannel
    19: (1, 3),   # MCS
    20: (4, 8),   # A-MPDU Status
    21: (2, 12),  # VHT
    22: (8, 12),  # Timestamp
    23: (2, 12),  # HE
    24: (2, 12),  # HE-MU
    25: (2, 6),   # HE-MU-other-user
    26: (1, 1),   # 0-length PSDU
    27: (2, 4),   # L-SIG
    28: (4, 4),   # TLV
}


@dataclass
class RadiotapFrame:
    bssid: str
    ssid: str
    rssi_dbm: float
    noise_dbm: Optional[float] = None
    freq_mhz: int = 0
    chains: List[float] = field(default_factory=list)


def _align(off: int, align: int) -> int:
    rem = off % align
    return off if rem == 0 else off + (align - rem)


def _mac_str(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b[:6])


def _parse_beacon_ssid(ie_bytes: bytes) -> str:
    off = 0
    n = len(ie_bytes)
    while off + 2 <= n:
        eid = ie_bytes[off]
        elen = ie_bytes[off + 1]
        if off + 2 + elen > n:
            break
        if eid == 0:
            raw = ie_bytes[off + 2:off + 2 + elen]
            if not raw or all(x == 0 for x in raw):
                return ""
            return raw.decode("utf-8", errors="replace").strip()
        off += 2 + elen
    return ""


def parse_radiotap_frame(raw: bytes) -> Optional[RadiotapFrame]:
    """Parse raw AF_PACKET bytes (Radiotap header + 802.11 MAC frame)."""
    if len(raw) < 18:
        return None
    ver, _, rt_len = struct.unpack_from("<BBH", raw, 0)
    if ver != 0 or rt_len < 8 or rt_len >= len(raw):
        return None

    # Collect all extended present bitmaps (bit 31 = another word follows)
    presents: List[int] = []
    off = 4
    while off + 4 <= rt_len:
        word = struct.unpack_from("<I", raw, off)[0]
        presents.append(word)
        off += 4
        if not (word & (1 << 31)):
            break

    signals: List[float] = []
    noise_dbm: Optional[float] = None
    freq_mhz = 0

    in_vendor_ns = False
    for idx, word in enumerate(presents):
        if idx > 6:
            break
        if in_vendor_ns:
            # Vendor namespace resets only when Radiotap Namespace (bit 29) appears
            if word & (1 << 29):
                in_vendor_ns = False
            continue
        stop_parse = False
        for bit in range(29):
            if not (word & (1 << bit)):
                continue
            spec = _RT_FIELDS.get(bit)
            if spec is None:
                stop_parse = True
                break
            align, size = spec
            off = _align(off, align)
            if off + size > rt_len:
                stop_parse = True
                break
            if bit == 3 and freq_mhz == 0:
                freq_mhz = struct.unpack_from("<H", raw, off)[0]
            elif bit == 5:
                val = float(struct.unpack_from("<b", raw, off)[0])
                if -110.0 <= val <= -5.0:
                    signals.append(val)
            elif bit == 6 and noise_dbm is None:
                val = float(struct.unpack_from("<b", raw, off)[0])
                if -120.0 <= val <= -40.0:
                    noise_dbm = val
            off += size
        if stop_parse:
            break
        if word & (1 << 30):
            # Vendor Namespace: 2-byte aligned, 3-byte OUI + 1-byte subns + 2-byte skip_len
            off = _align(off, 2)
            if off + 6 > rt_len:
                break
            skip_len = struct.unpack_from("<H", raw, off + 4)[0]
            off += 6 + skip_len
            in_vendor_ns = True

    if not signals:
        return None

    # Parse 802.11 MAC header immediately following Radiotap
    mac = raw[rt_len:]
    if len(mac) < 24:
        return None
    fc = struct.unpack_from("<H", mac, 0)[0]
    ftype = (fc >> 2) & 0x3
    fsub = (fc >> 4) & 0xF

    # Keep only AP-originated frames so randomized client MACs do not pollute _aps.
    ta = _mac_str(mac[10:16])
    addr3 = _mac_str(mac[16:22])
    if ftype == 0:
        # Management: Beacon (8), Probe Response (5), or AP-transmitted (TA == BSSID)
        if fsub not in (5, 8) and ta != addr3:
            return None
        bssid = addr3
    elif ftype == 2:
        # Data: accept only FromDS=1, ToDS=0 (AP -> station), where addr2 is BSSID
        to_ds = (fc >> 8) & 1
        from_ds = (fc >> 9) & 1
        if not (from_ds == 1 and to_ds == 0):
            return None
        bssid = ta
    else:
        return None

    if bssid == "ff:ff:ff:ff:ff:ff" or bssid == "00:00:00:00:00:00":
        return None

    ssid = ""
    # Beacon (type=0, subtype=8) or Probe Response (type=0, subtype=5)
    if ftype == 0 and fsub in (5, 8) and len(mac) > 36:
        ssid = _parse_beacon_ssid(mac[36:])

    # If multiple signal entries exist, first is combined or ant0, rest are chains
    primary_sig = signals[0]
    chains = signals[1:] if len(signals) >= 3 else (signals if len(signals) == 2 else [])
    return RadiotapFrame(
        bssid=bssid,
        ssid=ssid,
        rssi_dbm=primary_sig,
        noise_dbm=noise_dbm,
        freq_mhz=freq_mhz,
        chains=chains,
    )


def _run(cmd, timeout: float = 4.0) -> Tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "")
    except Exception:
        return -1, ""


class MonitorBackend(CaptureBackend):
    name = "monitor"
    description = "Linux Monitor-Mode Radiotap (root)"
    quantity = "rssi"

    def __init__(self, iface: Optional[str] = None, channel: Optional[int] = None):
        self.iface = iface
        self.channel = channel
        self._sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._active_monitor: bool = False
        self._restored: bool = False
        self._nm_managed_before: bool = False
        self._ps_guard: Optional[PowerSaveGuard] = None

        # Live table: bssid -> (rssi, ssid, last_ts, chains)
        self._aps: Dict[str, Tuple[float, str, float, List[float]]] = {}
        self._noise_dbm: Optional[float] = None
        self._rx_packets: int = 0

    def _detect_iface(self) -> Optional[str]:
        if self.iface:
            return self.iface
        net_dir = "/sys/class/net"
        try:
            for dev in sorted(os.listdir(net_dir)):
                if os.path.isdir(os.path.join(net_dir, dev, "wireless")):
                    self.iface = dev
                    return self.iface
        except OSError:
            pass
        return None

    def _current_channel(self, iface: str) -> int:
        _, out = _run(["iw", "dev", iface, "info"])
        m = re.search(r"channel\s+(\d+)", out)
        return int(m.group(1)) if m else 11

    def available(self) -> bool:
        if not is_root():
            return False
        if not shutil.which("iw") or not shutil.which("ip"):
            return False
        iface = self._detect_iface()
        if not iface:
            return False
        ch = self.channel or self._current_channel(iface)
        self.channel = ch
        self.description = f"Linux Radiotap monitor ({iface} ch {ch})"
        return True

    def _enter_monitor(self) -> bool:
        if self._active_monitor or not self.iface:
            return self._active_monitor
        iface = self.iface
        self._ps_guard = PowerSaveGuard(iface)
        self._ps_guard.disable()

        if shutil.which("nmcli"):
            _, out = _run(["nmcli", "-t", "-f", "DEVICE,STATE", "dev"])
            for line in out.splitlines():
                if line.startswith(f"{iface}:") and "unmanaged" not in line:
                    self._nm_managed_before = True
                    _run(["nmcli", "dev", "set", iface, "managed", "no"])
                    break

        _run(["ip", "link", "set", iface, "down"])
        rc, _ = _run(["iw", "dev", iface, "set", "type", "monitor"])
        if rc != 0:
            self._restore_managed()
            return False
        _run(["ip", "link", "set", iface, "up"])
        if self.channel:
            _run(["iw", "dev", iface, "set", "channel", str(self.channel)])

        self._active_monitor = True
        self._restored = False
        atexit.register(self.close)
        return True

    def _restore_managed(self) -> None:
        if self._restored or not self.iface:
            return
        self._restored = True
        iface = self.iface
        if self._active_monitor:
            _run(["ip", "link", "set", iface, "down"])
            _run(["iw", "dev", iface, "set", "type", "managed"])
            _run(["ip", "link", "set", iface, "up"])
            self._active_monitor = False
        if self._nm_managed_before and shutil.which("nmcli"):
            _run(["nmcli", "dev", "set", iface, "managed", "yes"])
            self._nm_managed_before = False
        if self._ps_guard is not None:
            self._ps_guard.restore()

    def _ensure_sniffer(self) -> bool:
        if self._thread is not None:
            return True
        if not self._enter_monitor():
            return False
        try:
            sock = socket.socket(
                socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL)
            )
            sock.bind((self.iface, 0))
            sock.settimeout(0.2)
            self._sock = sock
        except OSError:
            self._restore_managed()
            return False
        self._thread = threading.Thread(target=self._sniff_loop, daemon=True)
        self._thread.start()
        return True

    def _sniff_loop(self) -> None:
        while not self._stop.is_set() and self._sock is not None:
            try:
                raw = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            frame = parse_radiotap_frame(raw)
            if frame is None:
                continue
            now = time.time()
            with self._lock:
                self._rx_packets += 1
                prev = self._aps.get(frame.bssid)
                ssid = frame.ssid or (prev[1] if prev else "")
                self._aps[frame.bssid] = (frame.rssi_dbm, ssid, now, frame.chains)
                if frame.noise_dbm is not None:
                    self._noise_dbm = frame.noise_dbm

    def read(self) -> Optional[Sample]:
        if not self._ensure_sniffer():
            return None
        now = time.time()
        with self._lock:
            aps = dict(self._aps)
            noise = self._noise_dbm
            rx_pkts = self._rx_packets

        if not aps:
            return None

        # Keep APs heard in the last 5 seconds
        fresh = {b: v for b, v in aps.items() if (now - v[2]) <= 5.0}
        if not fresh:
            return None

        strongest = max(fresh.items(), key=lambda kv: kv[1][0])[0]
        s = Sample(
            ts=now,
            primary=strongest,
            unit="dBm",
            rx_packets=rx_pkts,
            noise_dbm=noise,
            capture_mode=f"radiotap-ch{self.channel}",
        )
        for bssid, (rssi, ssid, _, chains) in fresh.items():
            s.links[bssid] = rssi
            s.ssids[bssid] = ssid or bssid
            if len(chains) >= 2:
                s.chains[bssid] = list(chains)
        return s

    def close(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self._restore_managed()
