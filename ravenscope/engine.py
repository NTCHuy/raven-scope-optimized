"""The sensing engine: turns raw WiFi readings into rich room intelligence.

Runs in a background thread. Each tick it:
  1. reads a Sample (RSSI, MIMO chains, PHY counters, neighbor APs, noise floor),
  2. updates per-link DSP (Hampel -> Kalman sub-dBm -> dual baseline -> AC/DC/slope),
  3. filters to the user's selected illuminator web (if any are pinned),
  4. updates MIMO spatial differential (`ant0 - ant1`) + PHY side-channel turbulence,
  5. updates Tripwire Crossing Detector (Fresnel dip-and-rebound passages),
  6. runs time-calibrated Goertzel spectral analysis + Motion Pace/Cadence estimator,
  7. fuses all active channels into room energy, static shadow presence, and activity,
  8. drives the room state machine + anomaly detector + SQLite log + live SSE snapshot.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set

from .capture import CaptureBackend
from .dsp import (
    AnomalyZScore,
    LinkProcessor,
    MimoDifferentialProcessor,
    PhyTelemetryProcessor,
    SpectralAnalyzer,
    TripwireCrossingDetector,
    classify_activity,
)
from .fusion import base_ap_id, dominant_sector, fuse_energy, sector_energies
from .state import RoomState, StateConfig
from .store import Store

_SECTOR_NAMES = ["left", "center", "right"]


@dataclass
class Snapshot:
    ts: float = 0.0
    energy: float = 0.0
    z: float = 0.0
    state: str = "EMPTY"
    activity: str = "EMPTY"
    proximity: str = "steady"
    dwell: float = 0.0
    n_links: int = 0
    n_aps: int = 0
    n_reliable: int = 0
    selected_count: int = 0
    calibrating: bool = True
    calib_remaining: float = 0.0
    backend: str = ""
    backend_desc: str = ""
    capture_mode: str = ""
    unit: str = "dBm"
    fs_hz: float = 0.0
    sector: str = ""
    sector_conf: float = 0.0
    sectors: List[float] = field(default_factory=list)
    bands: Dict[str, float] = field(default_factory=lambda: {
        "sway": 0.0, "posture": 0.0, "walk": 0.0, "fast": 0.0
    })
    dominant_hz: float = 0.0
    spectrum: List[float] = field(default_factory=list)
    crossings: int = 0
    crossings_hr: float = 0.0
    last_crossing_dip_db: float = 0.0
    pace: str = "STILL"
    cadence_spm: Optional[int] = None
    cadence_conf: float = 0.0
    mimo_available: bool = False
    mimo_diff_db: float = 0.0
    mimo_energy: float = 0.0
    mimo_corr: float = 0.0
    dc_shift_db: float = 0.0
    dc_presence: float = 0.0
    phy_turbulence: float = 0.0
    retry_rate: float = 0.0
    bitrate_mbps: Optional[float] = None
    snr_db: Optional[float] = None
    links: List[dict] = field(default_factory=list)
    ruview_note: str = ""
    ruview_installed: bool = False

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class SensingEngine:
    def __init__(
        self,
        backend: CaptureBackend,
        store: Optional[Store] = None,
        interval: float = 0.05,
        calibrate_seconds: float = 20.0,
        state_cfg: Optional[StateConfig] = None,
        ruview_note: str = "",
        ruview_installed: bool = False,
        target_filters: Optional[List[str]] = None,
    ):
        self.backend = backend
        self.store = store
        self.interval = max(0.008, float(interval))
        self.calibrate_seconds = max(0.0, float(calibrate_seconds))
        self.procs: Dict[str, LinkProcessor] = {}
        self.order: List[str] = []
        self._last_seen: Dict[str, float] = {}
        self._last_evict: float = 0.0
        self._last_push: float = 0.0
        self._push_interval: float = 0.05  # Cap SSE state pushes at ~20 Hz
        self.selected_links: Set[str] = set()
        self.target_filters: List[str] = [
            t.strip().lower() for t in (target_filters or []) if t and t.strip()
        ]
        self.mimo = MimoDifferentialProcessor()
        self.phy = PhyTelemetryProcessor()
        self.tripwire = TripwireCrossingDetector()
        self.spectral = SpectralAnalyzer()
        self.room = RoomState(state_cfg)
        self.anomaly = AnomalyZScore()
        self.snapshot = Snapshot(
            backend=backend.name,
            backend_desc=backend.description,
            ruview_note=ruview_note,
            ruview_installed=ruview_installed,
        )
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._listeners: List[Callable[[dict], None]] = []
        self._t_start = 0.0
        self._calib_done = False

    def start(self) -> None:
        self._t_start = time.time()
        self._calib_done = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        try:
            self.backend.close()
        except Exception:
            pass

    def recalibrate(self, seconds: Optional[float] = None) -> None:
        with self._lock:
            if seconds is not None:
                self.calibrate_seconds = max(3.0, float(seconds))
            self._t_start = time.time()
            self._calib_done = False
            for p in self.procs.values():
                p.reset_calibration()
            self.mimo.reset_calibration()
            self.anomaly.reset()
            self.room.reset()

    def reset_crossings(self) -> None:
        with self._lock:
            self.tripwire.reset()

    def toggle_link(self, bssid: str) -> List[str]:
        with self._lock:
            if bssid in self.selected_links:
                self.selected_links.remove(bssid)
            else:
                self.selected_links.add(bssid)
            return sorted(self.selected_links)

    def set_selected_links(self, bssids: List[str]) -> List[str]:
        with self._lock:
            self.selected_links = {b for b in bssids if b}
            return sorted(self.selected_links)

    def get_selected_links(self) -> List[str]:
        with self._lock:
            return sorted(self.selected_links)

    def clear_selected_links(self) -> None:
        with self._lock:
            self.selected_links.clear()
            self.target_filters.clear()

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def get_snapshot(self) -> dict:
        with self._lock:
            return self.snapshot.to_dict()

    def _run(self) -> None:
        while not self._stop.is_set():
            tick = time.time()
            elapsed = tick - self._t_start
            calibrating = elapsed < self.calibrate_seconds

            sample = None
            try:
                sample = self.backend.read()
            except Exception:
                sample = None

            if sample and sample.links:
                self._process(sample, calibrating)

            if not calibrating and not self._calib_done:
                for p in self.procs.values():
                    p.finalize_calibration()
                self.mimo.finalize_calibration()
                self._calib_done = True

            dt = time.time() - tick
            sleep_s = max(0.0, self.interval - dt)
            if sleep_s > 0:
                self._stop.wait(sleep_s)

    def _matches_target(self, bssid: str, ssid: str) -> bool:
        if not self.target_filters:
            return False
        bl = bssid.lower()
        sl = (ssid or "").lower()
        return any(t in bl or (sl and t in sl) for t in self.target_filters)

    def _process(self, sample, calibrating: bool) -> None:
        primary_key = sample.primary or next(iter(sample.links))
        primary_rssi = sample.links.get(primary_key)

        phy_turb = self.phy.push(
            ts=sample.ts,
            primary_rssi=primary_rssi,
            rx_packets=sample.rx_packets,
            tx_retries=sample.tx_retries,
            tx_failed=sample.tx_failed,
            rx_bitrate=sample.rx_bitrate,
            tx_bitrate=sample.tx_bitrate,
            noise_dbm=sample.noise_dbm,
        )
        stale_primary = not self.phy.is_fresh_frame

        for bssid, rssi in sample.links.items():
            ssid = sample.ssids.get(bssid, "")
            self._last_seen[bssid] = sample.ts
            if bssid not in self.procs:
                self.procs[bssid] = LinkProcessor(bssid, ssid=ssid)
                self.order.append(bssid)
                if self._matches_target(bssid, ssid):
                    with self._lock:
                        self.selected_links.add(bssid)
            is_primary_chain = (bssid == primary_key) or ("#ant" in bssid)
            self.procs[bssid].push(
                rssi,
                calibrating,
                ts=sample.ts,
                stale_frame=(stale_primary and is_primary_chain),
            )

        with self._lock:
            pinned = set(self.selected_links)

        # Periodically evict transient unseen links to bound memory and SSE size
        if (sample.ts - self._last_evict) >= 5.0:
            self._last_evict = sample.ts
            stale_keys = [
                b for b in self.procs
                if b not in pinned and (sample.ts - self._last_seen.get(b, 0.0)) > 60.0
            ]
            for b in stale_keys:
                self.procs.pop(b, None)
                self._last_seen.pop(b, None)
            if stale_keys:
                stale_set = set(stale_keys)
                self.order = [b for b in self.order if b not in stale_set]

        all_stats = {b: p.stats for b, p in self.procs.items()}
        active_pinned = {b for b in pinned if b in all_stats}

        if active_pinned:
            active_stats = {b: all_stats[b] for b in active_pinned}
            active_order = [b for b in self.order if b in active_pinned]
        else:
            active_stats = all_stats
            active_order = list(self.order)

        # MIMO differential only applies if its AP is in the active web
        mimo_e = 0.0
        use_mimo = False
        if sample.chains:
            mimo_bssid, first_chains = next(iter(sample.chains.items()))
            if not active_pinned or any(b.startswith(mimo_bssid) for b in active_pinned):
                mimo_e = self.mimo.push(first_chains, calibrating, ts=sample.ts)
                use_mimo = self.mimo.available

        # PHY side-channel applies to the connected AP
        use_phy = (not active_pinned) or (primary_key in active_pinned) or any(
            "#ant" in b for b in active_pinned
        )
        eff_phy_turb = phy_turb if use_phy else 0.0

        fused, n_reliable, dc_presence, max_dc_shift = fuse_energy(
            active_stats, mimo_energy=mimo_e, phy_turbulence=eff_phy_turb
        )
        sec_e = sector_energies(active_stats, active_order, sectors=3)
        sec_idx, sec_conf = dominant_sector(sec_e)

        z, is_anom = self.anomaly.push(fused)
        state, transition = self.room.update(
            fused, now=sample.ts, dc_presence=dc_presence
        )

        # Pick the primary link inside the active web for tripwire + spectrum
        if active_pinned:
            focus_key = max(active_pinned, key=lambda b: all_stats[b].last_rssi)
        else:
            focus_key = primary_key
        p_proc = self.procs.get(focus_key)
        p_st = p_proc.stats if p_proc else None
        p_res = (p_st.smooth_rssi - p_st.baseline) if p_st else 0.0
        p_floor = p_proc.noise_floor if p_proc else 0.35

        # If weaving a multi-link web, also check the sharpest dip across active links
        worst_res = p_res
        worst_floor = p_floor
        if active_pinned and len(active_pinned) > 1:
            for b in active_pinned:
                pr = self.procs[b]
                r_b = pr.stats.smooth_rssi - pr.stats.baseline
                if r_b < worst_res:
                    worst_res = r_b
                    worst_floor = pr.noise_floor

        crossed, dip_db = self.tripwire.push(
            ts=sample.ts,
            residual_db=worst_res,
            energy=fused,
            noise_floor=worst_floor,
            calibrating=calibrating,
        )

        spec_input = self.mimo.last_residual if use_mimo else p_res
        spec = self.spectral.push(sample.ts, spec_input, energy=fused)

        crest = max((st.crest_factor for st in active_stats.values()), default=1.0)
        slope = p_st.slope_db_s if p_st else 0.0
        activity, proximity = classify_activity(
            state=state,
            energy=fused,
            dc_presence=dc_presence,
            crest_factor=crest,
            slope_db_s=slope,
            spec=spec,
        )

        links_view = []
        for b in self.order:
            st = self.procs[b].stats
            links_view.append({
                "bssid": b,
                "ssid": st.ssid or "(hidden)",
                "rssi": round(st.last_rssi, 1),
                "smooth_rssi": round(st.smooth_rssi, 2),
                "dc_shift": round(st.dc_shift_db, 2),
                "energy": round(st.energy, 3),
                "coherence": round(st.coherence, 3),
                "reliable": st.reliable,
                "selected": b in active_pinned,
            })
        # Show pinned links first, then sort by signal strength
        links_view.sort(key=lambda d: (d["selected"], d["rssi"]), reverse=True)

        snap = Snapshot(
            ts=sample.ts,
            energy=round(fused, 4),
            z=round(z, 2),
            state=state,
            activity=activity,
            proximity=proximity,
            dwell=round(self.room.dwell, 1),
            n_links=len(active_stats) if active_pinned else len(sample.links),
            n_aps=len({base_ap_id(b) for b in active_stats}),
            n_reliable=n_reliable,
            selected_count=len(active_pinned),
            calibrating=calibrating,
            calib_remaining=max(
                0.0, self.calibrate_seconds - (time.time() - self._t_start)
            ),
            backend=self.backend.name,
            backend_desc=self.backend.description,
            capture_mode=sample.capture_mode or self.backend.name,
            unit=sample.unit,
            fs_hz=round(spec.fs_hz, 1),
            sector=_SECTOR_NAMES[sec_idx] if sec_idx >= 0 else "",
            sector_conf=round(sec_conf, 2),
            sectors=[round(x, 3) for x in sec_e],
            bands=dict(spec.bands),
            dominant_hz=spec.dominant_hz,
            spectrum=list(spec.spectrum),
            crossings=self.tripwire.count,
            crossings_hr=round(self.tripwire.rate_per_hour(sample.ts), 1),
            last_crossing_dip_db=self.tripwire.last_dip_db,
            pace=spec.pace,
            cadence_spm=spec.cadence_spm,
            cadence_conf=spec.cadence_conf,
            mimo_available=use_mimo,
            mimo_diff_db=round(self.mimo.last_diff_db, 2) if use_mimo else 0.0,
            mimo_energy=round(self.mimo.energy, 3) if use_mimo else 0.0,
            mimo_corr=round(self.mimo.correlation, 2) if use_mimo else 0.0,
            dc_shift_db=round(max_dc_shift, 2),
            dc_presence=round(dc_presence, 2),
            phy_turbulence=round(eff_phy_turb, 3),
            retry_rate=round(self.phy.retry_rate, 1) if use_phy else 0.0,
            bitrate_mbps=(
                round(self.phy.bitrate_mbps, 1)
                if (use_phy and self.phy.bitrate_mbps is not None) else None
            ),
            snr_db=(
                round(self.phy.snr_db, 1)
                if (use_phy and self.phy.snr_db is not None) else None
            ),
            links=links_view,
            ruview_note=self.snapshot.ruview_note,
            ruview_installed=self.snapshot.ruview_installed,
        )
        with self._lock:
            self.snapshot = snap
            listeners = list(self._listeners)

        if self.store:
            self.store.log_sample(sample.ts, fused, state, len(active_stats), z)
            if transition:
                self.store.log_event(sample.ts, "transition", f"{transition} ({activity})")
            if crossed:
                self.store.log_event(
                    sample.ts, "crossing", f"#{self.tripwire.count} · dip -{dip_db:.1f} dB"
                )
            if is_anom:
                self.store.log_event(
                    sample.ts, "anomaly", f"z={z:.1f} energy={fused:.2f} {activity}"
                )

        if transition:
            self._emit_event("transition", f"{transition} · {activity}", sample.ts)
        if crossed:
            self._emit_event(
                "crossing", f"#{self.tripwire.count} · dip -{dip_db:.1f} dB", sample.ts
            )
        if is_anom:
            self._emit_event("anomaly", f"z={z:.1f} · {activity}", sample.ts)

        should_push = (
            (sample.ts - self._last_push) >= self._push_interval
            or bool(transition)
            or bool(crossed)
            or bool(is_anom)
        )
        if should_push and listeners:
            self._last_push = sample.ts
            payload = snap.to_dict()
            for fn in listeners:
                try:
                    fn(payload)
                except Exception:
                    pass

    def _emit_event(self, kind: str, detail: str, ts: float) -> None:
        ev = {"_event": kind, "detail": detail, "ts": ts}
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(ev)
            except Exception:
                pass
