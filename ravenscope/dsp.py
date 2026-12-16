"""Maximum-capacity signal processing for commodity WiFi RSSI sensing.

Pure Python stdlib (zero numpy/scipy dependencies) implementing:
  1. Hampel despiker with 1 dBm quantization MAD floor
  2. 1D Adaptive Kalman smoother (recovers ~0.2 dBm sub-integer resolution via
     oversampling at 20-80 Hz)
  3. Dual-baseline tracking: slow adaptive EMA + locked empty-room DC reference
     to detect Static Shadow Presence even when a person sits completely still
  4. MIMO inter-antenna differential (`ant0 - ant1`) processor that cancels
     common-mode AP TxPower / AGC jumps and exposes cross-chain correlation
  5. PHY/MAC side-channel processor (TX retries/s, bitrate drops, live SNR,
     and RX packet-counter freshness detection)
  6. Tripwire Crossing Detector: detects Fresnel-zone dip-and-rebound passages
     with adaptive depth threshold and anti-double-count cooldown
  7. Time-calibrated Hann-windowed Goertzel spectral filterbank + Motion Pace &
     Cadence estimator (`STILL` / `SLOW` / `WALKING` / `BRISK` / `SPRINT` + spm)
  8. Activity & proximity classifier
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Sequence, Tuple


def _median(values) -> float:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2.0


def _mean(values) -> float:
    return sum(values) / len(values) if values else 0.0


def _stdev(values, mean: Optional[float] = None) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    m = _mean(values) if mean is None else mean
    var = sum((v - m) ** 2 for v in values) / (n - 1)
    return math.sqrt(var)


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 6:
        return 0.0
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    num = 0.0
    dx2 = 0.0
    dy2 = 0.0
    for i in range(n):
        dx = xs[i] - mx
        dy = ys[i] - my
        num += dx * dy
        dx2 += dx * dx
        dy2 += dy * dy
    den = math.sqrt(dx2 * dy2)
    return max(-1.0, min(1.0, num / den)) if den > 1e-9 else 0.0


def _resample_uniform(
    points: Sequence[Tuple[float, float]], fs: float, max_points: int = 1024
) -> List[float]:
    """Linearly resample unevenly spaced (ts, value) pairs onto a uniform grid."""
    n = len(points)
    if n < 2 or fs <= 0.0:
        return [v for _, v in points]
    t0 = points[0][0]
    t1 = points[-1][0]
    span = t1 - t0
    if span <= 1e-6:
        return [v for _, v in points]
    count = min(max_points, max(8, int(round(span * fs)) + 1))
    dt = span / (count - 1)
    out: List[float] = []
    idx = 0
    for k in range(count):
        tk = t0 + k * dt
        while idx + 2 < n and points[idx + 1][0] < tk:
            idx += 1
        ta, va = points[idx]
        tb, vb = points[idx + 1]
        if tb > ta:
            frac = max(0.0, min(1.0, (tk - ta) / (tb - ta)))
            out.append(va + frac * (vb - va))
        else:
            out.append(vb)
    return out


def _goertzel_power(samples: Sequence[float], fs: float, freq_hz: float) -> float:
    """Hann-windowed Goertzel power spectral density estimate at `freq_hz`."""
    n = len(samples)
    if n < 8 or fs <= 0.0 or freq_hz <= 0.0 or freq_hz >= 0.49 * fs:
        return 0.0
    m = sum(samples) / n
    w = 2.0 * math.pi * freq_hz / fs
    coeff = 2.0 * math.cos(w)
    s_prev = 0.0
    s_prev2 = 0.0
    inv_nm1 = 1.0 / (n - 1)
    for i, v in enumerate(samples):
        win = 0.5 * (1.0 - math.cos(2.0 * math.pi * i * inv_nm1))
        x = (v - m) * win
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return max(0.0, power) / (n * n * 0.25)


class Hampel:
    """Rolling Hampel filter with quantization MAD floor."""

    def __init__(self, window: int = 7, k: float = 3.2, min_mad: float = 0.75):
        self.window = max(3, window | 1)
        self.k = k
        self.min_mad = min_mad
        self.buf: Deque[float] = deque(maxlen=self.window)

    def reset(self) -> None:
        self.buf.clear()

    def push(self, x: float) -> float:
        self.buf.append(x)
        if len(self.buf) < 3:
            return x
        med = _median(self.buf)
        mad = max(_median([abs(v - med) for v in self.buf]) * 1.4826, self.min_mad)
        if abs(x - med) > self.k * mad:
            return med
        return x


class ScalarKalman:
    """Lightweight 1D Kalman filter to recover sub-dBm resolution from
    1 dBm integer-quantized RSSI streams via oversampling."""

    def __init__(self, q: float = 0.08, r: float = 0.45):
        self.q = q
        self.r = r
        self.x: float = 0.0
        self.p: float = 1.0
        self._init = False

    def reset(self) -> None:
        self._init = False
        self.p = 1.0

    def push(self, z: float) -> float:
        if not self._init:
            self.x = z
            self.p = self.r
            self._init = True
            return z
        p_pred = self.p + self.q
        k = p_pred / (p_pred + self.r)
        self.x = self.x + k * (z - self.x)
        self.p = (1.0 - k) * p_pred
        return self.x


@dataclass
class LinkStats:
    """Per-access-point / per-antenna running state and derived motion metrics."""

    bssid: str
    ssid: str = ""
    last_rssi: float = 0.0
    smooth_rssi: float = 0.0
    baseline: float = 0.0
    empty_baseline: float = 0.0
    dc_shift_db: float = 0.0
    dc_presence: float = 0.0
    slope_db_s: float = 0.0
    crest_factor: float = 1.0
    energy: float = 0.0
    raw_energy: float = 0.0
    coherence: float = 0.0
    samples: int = 0
    reliable: bool = False


class LinkProcessor:
    """Turns a stream of RSSI readings for ONE access point or antenna chain
    into motion energy, sub-dBm residual, DC shadow offset, and trend slope."""

    def __init__(
        self,
        bssid: str,
        ssid: str = "",
        baseline_tau_s: float = 12.0,
        window_s: float = 2.0,
        hampel_window: int = 7,
    ):
        self.stats = LinkStats(bssid=bssid, ssid=ssid)
        self.hampel = Hampel(window=hampel_window, min_mad=0.75)
        self.kalman = ScalarKalman(q=0.09, r=0.40)
        self.baseline_tau_s = baseline_tau_s
        self.window_s = window_s
        self.detrended: Deque[Tuple[float, float]] = deque(maxlen=400)
        self.trend_buf: Deque[Tuple[float, float]] = deque(maxlen=360)
        self.noise_floor: float = 0.28
        self.dc_noise_floor: float = 0.65
        self.noise_cal: Deque[float] = deque(maxlen=2048)
        self.dc_cal: Deque[float] = deque(maxlen=2048)
        self._init = False
        self._last_ts: Optional[float] = None

    def reset_calibration(self) -> None:
        self.noise_cal.clear()
        self.dc_cal.clear()
        self.stats.empty_baseline = self.stats.baseline

    def push(
        self,
        rssi: float,
        calibrating: bool,
        ts: Optional[float] = None,
        stale_frame: bool = False,
    ) -> LinkStats:
        s = self.stats
        s.last_rssi = rssi

        # Do not feed repeated stale driver frames into Hampel/Kalman/baseline,
        # which would otherwise collapse Kalman variance and flatten despiking.
        if stale_frame and self._init and len(self.detrended) >= 6:
            if ts is not None:
                self._last_ts = ts
            return s

        s.samples += 1

        dt = 0.05
        if ts is not None and self._last_ts is not None:
            dt = max(0.004, min(2.0, ts - self._last_ts))
        if ts is not None:
            self._last_ts = ts
        now = ts if ts is not None else float(s.samples) * 0.05

        clean = self.hampel.push(rssi)
        smooth = self.kalman.push(clean)
        s.smooth_rssi = smooth

        if not self._init:
            s.baseline = smooth
            s.empty_baseline = smooth
            self._init = True
        else:
            alpha = 1.0 - math.exp(-dt / max(0.5, self.baseline_tau_s))
            s.baseline = (1.0 - alpha) * s.baseline + alpha * smooth

        residual = smooth - s.baseline

        self.detrended.append((now, residual))
        self.trend_buf.append((now, smooth))

        cutoff = now - self.window_s
        while len(self.detrended) > 12 and self.detrended[0][0] < cutoff:
            self.detrended.popleft()

        vals = [v for _, v in self.detrended]
        if len(vals) >= 4:
            ac_energy = _stdev(vals)
            peak = max(abs(v) for v in vals)
            s.crest_factor = peak / max(ac_energy, 1e-4)
        else:
            ac_energy = 0.0
            s.crest_factor = 1.0
        s.raw_energy = ac_energy

        t_cut = now - 3.0
        while len(self.trend_buf) > 10 and self.trend_buf[0][0] < t_cut:
            self.trend_buf.popleft()
        if len(self.trend_buf) >= 6:
            t0 = self.trend_buf[0][0]
            t1 = self.trend_buf[-1][0]
            span = t1 - t0
            if span >= 0.4:
                mid = len(self.trend_buf) // 2
                m_early = _mean([v for _, v in list(self.trend_buf)[:mid]])
                m_late = _mean([v for _, v in list(self.trend_buf)[mid:]])
                s.slope_db_s = (m_late - m_early) / max(0.25, span * 0.5)
            else:
                s.slope_db_s = 0.0

        if calibrating:
            self.noise_cal.append(ac_energy)
            self.dc_cal.append(smooth)
            self.noise_floor = min(
                4.0,
                max(_median(self.noise_cal) if self.noise_cal else ac_energy, 0.25),
            )
            s.empty_baseline = _median(self.dc_cal)
            s.dc_shift_db = 0.0
            s.dc_presence = 0.0
        else:
            if ac_energy < self.noise_floor:
                self.noise_floor = max(
                    0.25,
                    0.996 * self.noise_floor + 0.004 * ac_energy,
                )
            s.dc_shift_db = abs(s.baseline - s.empty_baseline)
            dc_excess = max(0.0, s.dc_shift_db - self.dc_noise_floor)
            s.dc_presence = 1.0 - math.exp(-dc_excess / max(1.2, self.dc_noise_floor))

        floor = max(self.noise_floor, 0.25)
        excess = max(0.0, ac_energy - floor)
        s.energy = 1.0 - math.exp(-excess / (1.4 * floor))
        s.coherence = min(1.0, excess / (2.8 * floor)) if floor > 0 else 0.0
        s.reliable = s.samples > 8 and floor < 6.0
        return s

    def finalize_calibration(self) -> None:
        if self.noise_cal:
            vals = sorted(self.noise_cal)
            idx = min(len(vals) - 1, int(0.75 * len(vals)))
            self.noise_floor = min(4.0, max(vals[idx], 0.25))
        if self.dc_cal:
            med = _median(self.dc_cal)
            self.stats.empty_baseline = med
            mad = _median([abs(v - med) for v in self.dc_cal]) * 1.4826
            self.dc_noise_floor = min(3.5, max(1.1, 3.0 * mad))


class MimoDifferentialProcessor:
    """Exploits 2+ MIMO antenna chains (`ant0 - ant1`) to cancel common-mode
    AP transmit-power / AGC jitter and isolate spatial multipath perturbations."""

    def __init__(self, window_s: float = 2.0):
        self.window_s = window_s
        self.hampel = Hampel(window=7, min_mad=0.5)
        self.kalman = ScalarKalman(q=0.07, r=0.35)
        self.diff_buf: Deque[Tuple[float, float]] = deque(maxlen=400)
        self.c0_buf: Deque[float] = deque(maxlen=200)
        self.c1_buf: Deque[float] = deque(maxlen=200)
        self.baseline: float = 0.0
        self.noise_floor: float = 0.22
        self.noise_cal: Deque[float] = deque(maxlen=2048)
        self._init = False
        self._last_ts: Optional[float] = None

        self.available: bool = False
        self.last_diff_db: float = 0.0
        self.last_residual: float = 0.0
        self.energy: float = 0.0
        self.raw_energy: float = 0.0
        self.correlation: float = 0.0
        self.lag_asymmetry: float = 0.0

    def reset_calibration(self) -> None:
        self.noise_cal.clear()

    def push(
        self,
        chains: Sequence[float],
        calibrating: bool,
        ts: float,
    ) -> float:
        if len(chains) < 2:
            return 0.0
        self.available = True
        c0, c1 = float(chains[0]), float(chains[1])
        if len(chains) >= 3:
            raw_diff = (c0 - c1) * 0.7 + (c0 - float(chains[2])) * 0.3
        else:
            raw_diff = c0 - c1

        dt = 0.05
        if self._last_ts is not None:
            dt = max(0.004, min(2.0, ts - self._last_ts))
        self._last_ts = ts

        clean = self.hampel.push(raw_diff)
        smooth = self.kalman.push(clean)
        self.last_diff_db = smooth

        if not self._init:
            self.baseline = smooth
            self._init = True
        else:
            alpha = 1.0 - math.exp(-dt / 10.0)
            self.baseline = (1.0 - alpha) * self.baseline + alpha * smooth

        residual = smooth - self.baseline
        self.last_residual = residual
        self.diff_buf.append((ts, residual))
        self.c0_buf.append(c0)
        self.c1_buf.append(c1)

        cutoff = ts - self.window_s
        while len(self.diff_buf) > 12 and self.diff_buf[0][0] < cutoff:
            self.diff_buf.popleft()

        vals = [v for _, v in self.diff_buf]
        ac = _stdev(vals) if len(vals) >= 4 else 0.0
        self.raw_energy = ac

        if calibrating:
            self.noise_cal.append(ac)
            self.noise_floor = min(3.0, max(_median(self.noise_cal) if self.noise_cal else ac, 0.20))
        elif ac < self.noise_floor:
            self.noise_floor = max(0.20, 0.996 * self.noise_floor + 0.004 * ac)

        floor = max(self.noise_floor, 0.20)
        excess = max(0.0, ac - floor)
        self.energy = 1.0 - math.exp(-excess / (1.25 * floor))

        if len(self.c0_buf) >= 12:
            c0l = list(self.c0_buf)
            c1l = list(self.c1_buf)
            self.correlation = _pearson(c0l, c1l)
            r_pos = _pearson(c0l[1:], c1l[:-1])
            r_neg = _pearson(c0l[:-1], c1l[1:])
            self.lag_asymmetry = r_pos - r_neg

        return self.energy

    def finalize_calibration(self) -> None:
        if self.noise_cal:
            vals = sorted(self.noise_cal)
            idx = min(len(vals) - 1, int(0.75 * len(vals)))
            self.noise_floor = min(3.0, max(vals[idx], 0.20))


class PhyTelemetryProcessor:
    """Extracts motion side-channel intelligence from free Linux MAC/PHY
    counters: TX retry bursts, MCS bitrate drops, packet freshness, and SNR."""

    def __init__(self):
        self._last_ts: Optional[float] = None
        self._last_rx_pkts: Optional[int] = None
        self._last_retries: Optional[int] = None
        self._last_failed: Optional[int] = None
        self._bitrate_ema: Optional[float] = None
        self._retry_ema: float = 0.0

        self.is_fresh_frame: bool = True
        self.retry_rate: float = 0.0
        self.bitrate_mbps: Optional[float] = None
        self.snr_db: Optional[float] = None
        self.turbulence: float = 0.0

    def push(
        self,
        ts: float,
        primary_rssi: Optional[float],
        rx_packets: Optional[int],
        tx_retries: Optional[int],
        tx_failed: Optional[int],
        rx_bitrate: Optional[float],
        tx_bitrate: Optional[float],
        noise_dbm: Optional[float],
    ) -> float:
        dt = 0.05
        if self._last_ts is not None:
            dt = max(0.004, min(5.0, ts - self._last_ts))
        self._last_ts = ts

        if rx_packets is not None:
            if self._last_rx_pkts is not None:
                self.is_fresh_frame = rx_packets != self._last_rx_pkts
            else:
                self.is_fresh_frame = True
            self._last_rx_pkts = rx_packets
        else:
            self.is_fresh_frame = True

        retry_score = 0.0
        if tx_retries is not None:
            if self._last_retries is not None and tx_retries >= self._last_retries:
                d_ret = tx_retries - self._last_retries
                inst_rate = d_ret / dt
                self._retry_ema = 0.75 * self._retry_ema + 0.25 * inst_rate
                self.retry_rate = self._retry_ema
                retry_score = 1.0 - math.exp(-self.retry_rate / 12.0)
            self._last_retries = tx_retries

        if tx_failed is not None:
            if self._last_failed is not None and tx_failed > self._last_failed:
                retry_score = min(1.0, retry_score + 0.35)
            self._last_failed = tx_failed

        rate = rx_bitrate if rx_bitrate is not None else tx_bitrate
        rate_score = 0.0
        if rate is not None and rate > 0:
            self.bitrate_mbps = rate
            if self._bitrate_ema is None:
                self._bitrate_ema = rate
            else:
                drop_frac = max(0.0, (self._bitrate_ema - rate) / max(1.0, self._bitrate_ema))
                rate_score = min(1.0, drop_frac * 2.5)
                self._bitrate_ema = 0.96 * self._bitrate_ema + 0.04 * rate

        if noise_dbm is not None and primary_rssi is not None:
            self.snr_db = primary_rssi - noise_dbm

        self.turbulence = min(1.0, 0.65 * retry_score + 0.35 * rate_score)
        return self.turbulence


class TripwireCrossingDetector:
    """Detects Fresnel-zone line crossings from RSSI dip-and-rebound pulses.

    Designed for doorway/hallway tripwire links (e.g. phone hotspot <-> laptop):
    tracks a body entering the First Fresnel Zone (sharp attenuation dip below
    the local baseline) and rebounding back, with an anti-double-count cooldown.
    """

    def __init__(self, min_dip_db: float = 2.0, cooldown_s: float = 1.8):
        self.min_dip_db = min_dip_db
        self.cooldown_s = cooldown_s
        self.count: int = 0
        self.last_dip_db: float = 0.0
        self.last_ts: float = 0.0
        self._history: Deque[float] = deque(maxlen=2000)

        self._in_dip: bool = False
        self._dip_start_ts: float = 0.0
        self._peak_dip_db: float = 0.0
        self._last_trigger_ts: float = -1e9

    def reset(self) -> None:
        self.count = 0
        self.last_dip_db = 0.0
        self.last_ts = 0.0
        self._history.clear()
        self._in_dip = False
        self._peak_dip_db = 0.0

    def rate_per_hour(self, now: float) -> float:
        cutoff = now - 3600.0
        while self._history and self._history[0] < cutoff:
            self._history.popleft()
        return float(len(self._history))

    def push(
        self,
        ts: float,
        residual_db: float,
        energy: float,
        noise_floor: float,
        calibrating: bool,
    ) -> Tuple[bool, float]:
        """Returns (just_crossed, dip_depth_db)."""
        if calibrating:
            self._in_dip = False
            self._peak_dip_db = 0.0
            return False, 0.0

        enter_thr = max(self.min_dip_db, 3.2 * noise_floor)
        exit_thr = enter_thr * 0.42
        dip = -residual_db  # positive when RSSI drops below baseline

        if not self._in_dip:
            if (ts - self._last_trigger_ts) >= self.cooldown_s and (
                dip >= enter_thr or (dip >= enter_thr * 0.72 and energy >= 0.42)
            ):
                self._in_dip = True
                self._dip_start_ts = ts
                self._peak_dip_db = dip
            return False, 0.0

        # Currently inside a Fresnel dip
        if dip > self._peak_dip_db:
            self._peak_dip_db = dip

        dur = ts - self._dip_start_ts
        rebounded = dip <= exit_thr and dur >= 0.10
        timed_out = dur >= 3.5

        if rebounded or timed_out:
            self._in_dip = False
            if self._peak_dip_db >= enter_thr * 0.85 and dur <= 4.0:
                self.count += 1
                self.last_dip_db = round(self._peak_dip_db, 1)
                self.last_ts = ts
                self._last_trigger_ts = ts
                self._history.append(ts)
                depth = self._peak_dip_db
                self._peak_dip_db = 0.0
                return True, depth
            self._peak_dip_db = 0.0

        return False, 0.0


@dataclass
class SpectralSummary:
    fs_hz: float = 0.0
    bands: Dict[str, float] = field(default_factory=lambda: {
        "sway": 0.0, "posture": 0.0, "walk": 0.0, "fast": 0.0
    })
    dominant_hz: float = 0.0
    spectrum: List[float] = field(default_factory=list)
    pace: str = "STILL"
    cadence_spm: Optional[int] = None
    cadence_conf: float = 0.0


class SpectralAnalyzer:
    """Real-time Goertzel spectral filterbank + Motion Pace & Cadence estimator.
    Uses actual measured sample rate `fs` from timestamps."""

    def __init__(self, max_seconds: float = 16.0):
        self.max_seconds = max_seconds
        self.buf: Deque[Tuple[float, float]] = deque(maxlen=2000)
        self._last_eval_ts: float = 0.0
        self.summary = SpectralSummary()

    def push(self, ts: float, value: float, energy: float = 0.0) -> SpectralSummary:
        self.buf.append((ts, value))
        cutoff = ts - self.max_seconds
        while len(self.buf) > 32 and self.buf[0][0] < cutoff:
            self.buf.popleft()

        if (ts - self._last_eval_ts) < 0.20 or len(self.buf) < 20:
            return self.summary
        self._last_eval_ts = ts

        span = self.buf[-1][0] - self.buf[0][0]
        if span < 1.2:
            return self.summary
        fs = (len(self.buf) - 1) / span
        self.summary.fs_hz = fs
        nyq = 0.45 * fs

        short_cut = ts - 4.5
        short_pts = [(t, v) for t, v in self.buf if t >= short_cut]
        if len(short_pts) < 16:
            short_pts = list(self.buf)
        short_vals = _resample_uniform(short_pts, fs)

        # 24-bin live spectrum from 0.20 Hz up to min(18.0, nyq) Hz
        f_hi = min(18.0, nyq)
        n_bins = 24
        spec_raw: List[float] = []
        freqs: List[float] = []
        if f_hi > 0.4:
            for i in range(n_bins):
                f = 0.20 + (f_hi - 0.20) * (i / max(1, n_bins - 1))
                freqs.append(f)
                spec_raw.append(_goertzel_power(short_vals, fs, f))
        else:
            spec_raw = [0.0] * n_bins
            freqs = [0.2] * n_bins

        def _band_amp(lo: float, hi: float, vals: Sequence[float]) -> float:
            hi_eff = min(hi, nyq)
            if hi_eff <= lo:
                return 0.0
            pts = min(24, max(6, int(math.ceil((hi_eff - lo) / 0.45)) + 1))
            step = (hi_eff - lo) / max(1, pts - 1)
            tot = sum(_goertzel_power(vals, fs, lo + k * step) for k in range(pts))
            return math.sqrt(tot)

        long_vals = _resample_uniform(list(self.buf), fs)
        b_sway = _band_amp(0.20, 0.70, long_vals) if span >= 5.0 else 0.0
        b_posture = _band_amp(0.70, 1.50, short_vals)
        b_walk = _band_amp(1.50, 4.50, short_vals)
        b_fast = _band_amp(4.50, min(18.0, nyq), short_vals)

        def _norm(a: float, scale: float) -> float:
            return 1.0 - math.exp(-a / scale)

        self.summary.bands = {
            "sway": round(_norm(b_sway, 0.75), 3),
            "posture": round(_norm(b_posture, 0.85), 3),
            "walk": round(_norm(b_walk, 1.05), 3),
            "fast": round(_norm(b_fast, 0.90), 3),
        }

        if spec_raw and max(spec_raw) > 1e-4:
            best_i = max(range(len(spec_raw)), key=lambda i: spec_raw[i])
            self.summary.dominant_hz = round(freqs[best_i], 2)
        else:
            self.summary.dominant_hz = 0.0

        s_peak = max(max(spec_raw) if spec_raw else 0.0, 0.15)
        self.summary.spectrum = [round(min(1.0, math.sqrt(p / s_peak)), 3) for p in spec_raw]

        # Motion Pace & Gait Cadence estimator (0.80 - 4.20 Hz = 48 - 252 spm)
        if energy < 0.14:
            self.summary.pace = "STILL"
            self.summary.cadence_spm = None
            self.summary.cadence_conf = 0.0
        else:
            gait_hi = min(4.20, nyq)
            if gait_hi > 1.0:
                grid = [0.80 + 0.10 * k for k in range(int((gait_hi - 0.80) / 0.10) + 1)]
                g_pow = [_goertzel_power(short_vals, fs, f) for f in grid]
                p_max = max(g_pow)
                p_med = _median(g_pow)
                snr = p_max / max(p_med, 1e-6)
                f_gait = grid[g_pow.index(p_max)]
            else:
                f_gait = self.summary.dominant_hz
                snr = 1.0
                p_max = 0.0

            if energy >= 0.65 and (self.summary.bands["fast"] >= 0.42 or f_gait >= 3.4):
                pace = "SPRINT"
            elif f_gait >= 2.6 and energy >= 0.35:
                pace = "BRISK"
            elif f_gait >= 1.5 and energy >= 0.24:
                pace = "WALKING"
            else:
                pace = "SLOW"
            self.summary.pace = pace

            if energy >= 0.22 and p_max > 0.015 and snr >= 2.0:
                spm = int(round(max(45.0, min(220.0, f_gait * 60.0))))
                self.summary.cadence_spm = spm
                self.summary.cadence_conf = round(min(1.0, (snr - 1.5) / 5.0), 2)
            else:
                self.summary.cadence_spm = None
                self.summary.cadence_conf = 0.0

        return self.summary


def classify_activity(
    state: str,
    energy: float,
    dc_presence: float,
    crest_factor: float,
    slope_db_s: float,
    spec: SpectralSummary,
) -> Tuple[str, str]:
    """Classify human activity and proximity trend from fused multi-band features."""
    if energy >= 0.15 and slope_db_s >= 0.45:
        proximity = "approaching"
    elif energy >= 0.15 and slope_db_s <= -0.45:
        proximity = "receding"
    else:
        proximity = "steady"

    if state == "EMPTY":
        return "EMPTY", "steady"

    b = spec.bands
    b_post = b.get("posture", 0.0)
    b_walk = b.get("walk", 0.0)
    b_fast = b.get("fast", 0.0)

    if state == "STILL":
        if dc_presence >= 0.45 and energy < 0.14:
            return "STATIC_SHADOW", proximity
        return "MICRO_MOTION", proximity

    if (crest_factor >= 2.8 and energy >= 0.35) or (b_fast >= 0.45 and b_fast > b_walk * 1.15):
        return "RAPID_BURST", proximity
    if b_walk >= 0.25 and b_walk >= b_post * 0.85:
        return "WALKING", proximity
    if b_post >= 0.20 and b_post > b_walk and state == "MOTION":
        return "MICRO_MOTION", proximity
    if state == "ACTIVE":
        return "ACTIVE_MOTION", proximity
    return "MOTION", proximity


class AnomalyZScore:
    """Adaptive z-score on the fused motion energy with debounce + cooldown."""

    def __init__(self, window: int = 400, k: float = 4.0, debounce: int = 3,
                 cooldown: int = 50):
        self.buf: Deque[float] = deque(maxlen=window)
        self.k = k
        self.debounce = debounce
        self.cooldown = cooldown
        self._hot = 0
        self._cool = 0

    def reset(self) -> None:
        self.buf.clear()
        self._hot = 0
        self._cool = 0

    def push(self, energy: float):
        if self._cool > 0:
            self._cool -= 1
        z = 0.0
        if len(self.buf) >= 30:
            m = _mean(self.buf)
            sd = _stdev(self.buf, m)
            if sd > 1e-6:
                z = (energy - m) / sd
        self.buf.append(energy)

        is_anom = False
        if z >= self.k and self._cool == 0:
            self._hot += 1
            if self._hot >= self.debounce:
                is_anom = True
                self._hot = 0
                self._cool = self.cooldown
        else:
            self._hot = max(0, self._hot - 1)
        return z, is_anom
