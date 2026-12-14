"""Linux WiFi RSSI capture.

Prefers live kernel RSSI via `iw dev <iface> station dump` (no root, ~2 ms,
1 dBm resolution, and per-antenna MIMO chains when the driver exposes them),
falling back to `iw dev <iface> link` and finally `nmcli`.

Because idle Linux WiFi interfaces only refresh driver RSSI when packets arrive,
an optional low-rate background ping to the default gateway keeps fresh frames
flowing without requiring root privileges.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from typing import Optional

from .base import CaptureBackend, Sample
from .ping import _default_gateway


def _run(cmd, timeout=4.0) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        return out.stdout or ""
    except Exception:
        return ""


class LinuxBackend(CaptureBackend):
    name = "linux"
    description = "Linux iw live RSSI"
    quantity = "rssi"

    def __init__(self, iface: Optional[str] = None,
                 keepalive_ping: bool = True,
                 ping_host: Optional[str] = None):
        self.iface = iface
        self.keepalive_ping = keepalive_ping
        self.ping_host = ping_host
        self._mode: Optional[str] = None  # "iw" | "nmcli"
        self._ssid_cache: str = ""
        self._ssid_cache_t: float = 0.0
        self._ping_proc: Optional[subprocess.Popen] = None
        self._ping_started: bool = False

    def available(self) -> bool:
        if shutil.which("iw") and self._iface():
            self._mode = "iw"
            self.description = f"Linux iw live RSSI ({self.iface})"
            return True
        if shutil.which("nmcli"):
            self._mode = "nmcli"
            self.description = "Linux nmcli RSSI (cached)"
            return True
        return False

    def _iface(self) -> Optional[str]:
        if self.iface:
            return self.iface

        # Fast path: check /sys/class/net/*/wireless (no subprocess)
        net_dir = "/sys/class/net"
        try:
            for dev in sorted(os.listdir(net_dir)):
                if os.path.isdir(os.path.join(net_dir, dev, "wireless")):
                    self.iface = dev
                    return self.iface
        except OSError:
            pass

        # Fallback: parse `iw dev`
        if shutil.which("iw"):
            txt = _run(["iw", "dev"])
            m = re.search(r"Interface\s+(\S+)", txt)
            if m:
                self.iface = m.group(1)
                return self.iface

        # Fallback: find first wifi device via nmcli
        if shutil.which("nmcli"):
            txt = _run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev"])
            for line in txt.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[1] == "wifi":
                    self.iface = parts[0]
                    return self.iface
        return None

    def _ensure_keepalive_ping(self) -> None:
        if not self.keepalive_ping or self._ping_started:
            return
        self._ping_started = True
        if not shutil.which("ping"):
            return
        host = self.ping_host or _default_gateway()
        if not host:
            return
        try:
            # 0.2s is the fastest interval Linux iputils allows without root.
            # Combined with AP beacons (~10 Hz), this keeps driver RSSI fresh.
            self._ping_proc = subprocess.Popen(
                ["ping", "-i", "0.2", "-s", "8", host],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            self._ping_proc = None

    def close(self) -> None:
        proc = self._ping_proc
        self._ping_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _cached_ssid(self, iface: str) -> str:
        now = time.time()
        if self._ssid_cache and (now - self._ssid_cache_t) < 30.0:
            return self._ssid_cache
        txt = _run(["iw", "dev", iface, "link"], timeout=2.0)
        sm = re.search(r"SSID:\s*(.+)", txt)
        if sm:
            self._ssid_cache = sm.group(1).strip()
            self._ssid_cache_t = now
        return self._ssid_cache

    def read(self) -> Optional[Sample]:
        if self._mode == "iw":
            self._ensure_keepalive_ping()
            sample = self._read_iw_station()
            if sample is not None:
                return sample
            sample = self._read_iw_link()
            if sample is not None:
                return sample
            if shutil.which("nmcli"):
                return self._read_nmcli()
            return None
        return self._read_nmcli()

    def _read_iw_station(self) -> Optional[Sample]:
        iface = self._iface()
        if not iface:
            return None
        txt = _run(["iw", "dev", iface, "station", "dump"], timeout=2.0)
        if not txt.strip():
            return None
        b = re.search(r"Station\s+([0-9a-fA-F:]{17})", txt)
        # Matches e.g. "signal:  -68 [-70, -73] dBm" or "signal:  -68 dBm"
        m = re.search(
            r"^\s*signal:\s*(-?\d+)(?:\s*\[([^\]]+)\])?\s*dBm",
            txt,
            re.M,
        )
        if not m:
            m = re.search(
                r"^\s*signal avg:\s*(-?\d+)(?:\s*\[([^\]]+)\])?\s*dBm",
                txt,
                re.M,
            )
        if not m:
            return None

        bssid = b.group(1).lower() if b else "connected"
        ssid = self._cached_ssid(iface) or bssid
        s = Sample(ts=time.time(), primary=bssid, unit="dBm")

        chain_str = m.group(2) or ""
        chains = [float(x) for x in re.findall(r"-?\d+", chain_str)]
        if len(chains) >= 2:
            for i, val in enumerate(chains):
                key = f"{bssid}#ant{i}"
                s.links[key] = val
                s.ssids[key] = f"{ssid} (ant{i})"
            s.primary = f"{bssid}#ant0"
        else:
            s.links[bssid] = float(m.group(1))
            s.ssids[bssid] = ssid
        return s

    def _read_iw_link(self) -> Optional[Sample]:
        iface = self._iface()
        if not iface:
            return None
        txt = _run(["iw", "dev", iface, "link"], timeout=2.0)
        m = re.search(r"signal:\s*(-?\d+)\s*dBm", txt)
        b = re.search(r"Connected to ([0-9a-fA-F:]{17})", txt)
        sm = re.search(r"SSID:\s*(.+)", txt)
        if not m:
            return None
        bssid = b.group(1).lower() if b else "connected"
        ssid = sm.group(1).strip() if sm else ""
        if ssid:
            self._ssid_cache = ssid
            self._ssid_cache_t = time.time()
        s = Sample(ts=time.time(), primary=bssid, unit="dBm")
        s.links[bssid] = float(m.group(1))
        if ssid:
            s.ssids[bssid] = ssid
        return s

    def _read_nmcli(self) -> Optional[Sample]:
        # IN-USE,SIGNAL(0-100),SSID,BSSID — fallback when `iw` is unavailable.
        txt = _run([
            "nmcli", "-t", "-e", "no", "-f",
            "IN-USE,SIGNAL,SSID,BSSID", "dev", "wifi", "list",
        ])
        if not txt.strip():
            return None
        s = Sample(ts=time.time(), unit="dBm")
        for line in txt.splitlines():
            m = re.match(r"^(\*?):(\d+):(.*):([0-9A-Fa-f:]{17})$", line)
            if not m:
                continue
            in_use, sig, ssid, bssid = m.groups()
            try:
                pct = float(sig)
            except ValueError:
                continue
            s.links[bssid.lower()] = pct / 2.0 - 100.0
            s.ssids[bssid.lower()] = ssid
            if in_use == "*":
                s.primary = bssid.lower()
        return s if s.links else None
