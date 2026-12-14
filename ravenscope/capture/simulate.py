"""Physics-grounded RSSI + MIMO + PHY telemetry simulator.

Models a 2x2 MIMO connected AP plus neighboring routers at different bearings:
  - 1 dBm integer quantization (matching real Linux WiFi drivers)
  - Common-mode AP power drift + Gaussian thermal jitter
  - Scripted occupancy: walking (2.4 Hz Fresnel crossings), quiet sitting
    (DC shadow offset + subtle 18 BPM / 0.30 Hz near-field breathing modulation
    on the MIMO antenna differential), rapid burst/lunge (6 Hz transient + TX
    retries + bitrate drop), and empty room.
"""

from __future__ import annotations

import math
import random
import time
from typing import List, Optional

from .base import CaptureBackend, Sample


class _AP:
    def __init__(self, bssid: str, ssid: str, base: float, bearing: float):
        self.bssid = bssid
        self.ssid = ssid
        self.base = base
        self.bearing = bearing
        self.drift = 0.0


class SimulateBackend(CaptureBackend):
    name = "simulate"
    description = "Physics simulator (2x2 MIMO + PHY)"
    quantity = "rssi"

    def __init__(self, seed: Optional[int] = None, n_aps: int = 4):
        self.rng = random.Random(seed)
        names = ["HomeMesh-5G", "NETGEAR47", "eero-upstairs", "Linksys00231", "ATT-Guest"]
        self.aps: List[_AP] = []
        for i in range(n_aps):
            self.aps.append(_AP(
                bssid=f"02:00:00:00:00:{i:02x}",
                ssid=names[i % len(names)],
                base=-46.0 - i * 8.0,
                bearing=(360.0 / n_aps) * i,
            ))
        self.t0 = time.time()
        self._rx_pkts = 1000
        self._tx_pkts = 1000
        self._tx_retries = 10
        self.period = 95.0

    def available(self) -> bool:
        return True

    def _phase(self, t: float):
        tt = t % self.period
        # (mode, bearing_deg, intensity)
        if tt < 22:
            return "empty", 0.0, 0.0
        if tt < 40:
            return "walking", 25.0, 0.72
        if tt < 68:
            return "breathing", 25.0, 0.14
        if tt < 76:
            return "burst", 200.0, 1.0
        return "empty", 0.0, 0.0

    def read(self) -> Optional[Sample]:
        now = time.time()
        t = now - self.t0
        mode, bearing, inten = self._phase(t)

        self._rx_pkts += 1
        self._tx_pkts += 1
        if mode == "burst":
            self._tx_retries += self.rng.randint(1, 3)
            rx_rate = 260.0 + self.rng.uniform(-40, 20)
        elif mode == "walking":
            if self.rng.random() < 0.25:
                self._tx_retries += 1
            rx_rate = 585.0 + self.rng.uniform(-30, 30)
        else:
            rx_rate = 866.7

        primary_ap = self.aps[0]
        s = Sample(
            ts=now,
            unit="dBm",
            primary=f"{primary_ap.bssid}#ant0",
            rx_packets=self._rx_pkts,
            tx_packets=self._tx_pkts,
            tx_retries=self._tx_retries,
            tx_failed=0,
            rx_bitrate=rx_rate,
            tx_bitrate=rx_rate,
            noise_dbm=-95.0,
            capture_mode="simulate-mimo",
        )

        # Primary AP modeled as 2x2 MIMO with common-mode drift + spatial diff
        common_drift = 0.6 * math.sin(t * 0.07)
        dc_shadow = -2.8 if mode in ("walking", "breathing", "burst") else 0.0
        ant0 = primary_ap.base + common_drift + dc_shadow + self.rng.gauss(0, 0.35)
        ant1 = primary_ap.base - 3.0 + common_drift + dc_shadow * 0.6 + self.rng.gauss(0, 0.35)

        if mode == "walking":
            wobble = math.sin(2.0 * math.pi * 2.4 * t) * 2.6
            ant0 += wobble + self.rng.gauss(0, 1.2)
            ant1 -= wobble * 0.7 + self.rng.gauss(0, 1.2)
        elif mode == "breathing":
            # 18 BPM = 0.30 Hz subtle differential chest modulation
            breath = math.sin(2.0 * math.pi * 0.30 * t) * 0.85
            ant0 += breath
            ant1 -= breath * 0.85
        elif mode == "burst":
            fast = math.sin(2.0 * math.pi * 6.2 * t) * 4.5
            ant0 += fast + self.rng.gauss(0, 2.2)
            ant1 -= fast * 0.9 + self.rng.gauss(0, 2.2)

        # Quantize to 1 dBm integers like real Linux WiFi cards!
        q0 = float(round(ant0))
        q1 = float(round(ant1))
        s.chains[primary_ap.bssid] = [q0, q1]
        s.links[f"{primary_ap.bssid}#ant0"] = q0
        s.ssids[f"{primary_ap.bssid}#ant0"] = f"{primary_ap.ssid} (ant0)"
        s.links[f"{primary_ap.bssid}#ant1"] = q1
        s.ssids[f"{primary_ap.bssid}#ant1"] = f"{primary_ap.ssid} (ant1)"

        # Neighbor APs
        for ap in self.aps[1:]:
            ap.drift = max(-2.0, min(2.0, ap.drift + self.rng.gauss(0, 0.02)))
            val = ap.base + ap.drift + self.rng.gauss(0, 0.45)
            if inten > 0:
                d = abs((ap.bearing - bearing + 180) % 360 - 180)
                w = max(0.0, math.cos(math.radians(min(d, 90))))
                if mode == "walking":
                    val += w * math.sin(2.0 * math.pi * 2.4 * t + ap.bearing) * 2.2
                elif mode == "burst":
                    val += w * (math.sin(2.0 * math.pi * 6.2 * t) * 3.8 + self.rng.gauss(0, 1.8))
            s.links[ap.bssid] = round(val, 2)
            s.ssids[ap.bssid] = ap.ssid

        return s
