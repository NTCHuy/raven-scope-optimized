"""Multi-AP, MIMO-differential, and PHY side-channel fusion + coarse bearing.

Combines:
  - Per-AP / per-antenna RSSI motion energy (strongest reliable illuminator so
    quiet or stale links cannot dilute a real perturbation)
  - MIMO spatial differential energy (common-mode AGC/TxPower rejected)
  - PHY/MAC side-channel turbulence (TX retry bursts + bitrate drops)
  - Cross-link simultaneous perturbation reinforcement
  - Static shadow DC presence (baseline shift from empty-room calibration)
"""

from __future__ import annotations

from typing import Dict, List, Tuple

from .dsp import LinkStats


def base_ap_id(bssid: str) -> str:
    """Strip `#antN` suffix so MIMO chains map to their parent physical AP."""
    return bssid.split("#ant", 1)[0]


def fuse_energy(
    links: Dict[str, LinkStats],
    mimo_energy: float = 0.0,
    phy_turbulence: float = 0.0,
) -> Tuple[float, int, float, float]:
    """Fuse per-link RSSI energy, MIMO differential energy, and PHY turbulence.

    Returns (fused_energy in 0..1, n_reliable_links, dc_presence in 0..1, max_dc_shift_db).
    """
    eligible = [s for s in links.values() if s.samples >= 5]
    if not eligible:
        return min(1.0, max(mimo_energy, 0.25 * phy_turbulence)), 0, 0.0, 0.0

    pool = [s for s in eligible if s.reliable] or eligible

    # Group by physical AP so MIMO chains (#ant0/#ant1) of one AP do not
    # double-count as independent access points for multi_bonus.
    ap_energies_map: Dict[str, float] = {}
    for s in pool:
        ap = base_ap_id(s.bssid)
        prev = ap_energies_map.get(ap)
        if prev is None or s.energy > prev:
            ap_energies_map[ap] = s.energy

    ap_energies = sorted(ap_energies_map.values(), reverse=True)
    peak_link = ap_energies[0]

    # Cross-AP simultaneous perturbation reinforcement: when 2+ distinct
    # physical APs move together, confidence is higher than single-link jitter.
    multi_bonus = 0.0
    if len(ap_energies) >= 2 and ap_energies[1] > 0.12:
        multi_bonus = min(0.12, 0.25 * ap_energies[1])

    # MIMO differential cancels common-mode AP power/AGC jumps; let it drive
    # or reinforce detection when it sees a crisp spatial perturbation.
    base = max(peak_link, mimo_energy * 0.95)
    if peak_link > 0.08 and mimo_energy > 0.08:
        base = min(1.0, base + 0.12 * min(peak_link, mimo_energy))

    # PHY side-channel (TX retries / bitrate drops) provides a subtle boost
    # during deep multipath fades even when integer RSSI barely moves.
    phy_boost = 0.18 * phy_turbulence

    fused = min(1.0, base + multi_bonus + phy_boost)
    n_reliable = sum(1 for s in links.values() if s.reliable)
    dc_presence = max((s.dc_presence for s in pool), default=0.0)
    max_dc_shift = max((s.dc_shift_db for s in pool), default=0.0)
    return fused, n_reliable, dc_presence, max_dc_shift


def sector_energies(
    links: Dict[str, LinkStats],
    order: List[str],
    sectors: int = 3,
) -> List[float]:
    """Split discovered APs into N ordered sectors and average motion energy in
    each. With the default 3 sectors this reads as left / center / right."""
    out = [0.0] * sectors
    counts = [0] * sectors
    n = len(order)
    if n == 0:
        return out
    for i, bssid in enumerate(order):
        st = links.get(bssid)
        if not st:
            continue
        sec = min(sectors - 1, int(i * sectors / max(1, n)))
        out[sec] += st.energy
        counts[sec] += 1
    return [out[i] / counts[i] if counts[i] else 0.0 for i in range(sectors)]


def dominant_sector(sector_e: List[float]) -> Tuple[int, float]:
    if not sector_e:
        return -1, 0.0
    idx = max(range(len(sector_e)), key=lambda i: sector_e[i])
    total = sum(sector_e) or 1.0
    confidence = sector_e[idx] / total
    return idx, confidence
