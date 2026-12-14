"""Capture backend interface.

A backend's job: every time `read()` is called, return a `Sample` holding
the current RSSI (or RSSI-proxy) for every access point / antenna chain it can
see, plus any optional free PHY/MAC side-channel telemetry (MIMO chain RSSI,
TX retries, packet counters, bitrates, noise floor).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Sample:
    ts: float
    # bssid -> rssi in dBm (negative; closer to 0 = stronger).
    links: Dict[str, float] = field(default_factory=dict)
    ssids: Dict[str, str] = field(default_factory=dict)
    primary: Optional[str] = None      # the connected AP's bssid, if known
    unit: str = "dBm"                  # "dBm" or "proxy"

    # Optional rich Linux/nl80211 PHY side-channel telemetry
    chains: Dict[str, List[float]] = field(default_factory=dict)
    beacon_rssi: Optional[float] = None
    rx_packets: Optional[int] = None
    tx_packets: Optional[int] = None
    tx_retries: Optional[int] = None
    tx_failed: Optional[int] = None
    rx_bitrate: Optional[float] = None  # Mbps
    tx_bitrate: Optional[float] = None  # Mbps
    noise_dbm: Optional[float] = None   # channel noise floor in dBm
    capture_mode: str = ""              # e.g. "nl80211", "iw", "nmcli"

    @property
    def n(self) -> int:
        return len(self.links)


class CaptureBackend:
    name = "base"
    #: human description shown in the capability report / dashboard
    description = "abstract backend"
    #: what physical quantity this backend yields
    quantity = "rssi"

    def available(self) -> bool:
        """Cheap check: can this backend run on this machine right now?"""
        return False

    def read(self) -> Optional[Sample]:
        """Return a fresh Sample, or None if nothing could be read."""
        raise NotImplementedError

    def close(self) -> None:
        pass


def percent_to_pseudo_dbm(pct: float) -> float:
    """Map a 0-100 link-quality percentage to a pseudo-dBm scale so the DSP
    can treat every platform uniformly. -100 dBm (0%) .. -50 dBm (100%)."""
    pct = max(0.0, min(100.0, pct))
    return pct / 2.0 - 100.0
