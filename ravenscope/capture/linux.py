"""Maximum-capacity Linux WiFi RSSI capture (Linux Mint / Ubuntu / Debian).

Root-unlocked (`sudo`) Ultimate mode:
  - Automatically disables WiFi power saving (`iw dev <iface> set power_save off`)
    for zero-doze frame reception and guarantees restoring the original state on exit.
  - Unlocks native high-rate ICMP probing up to 100 Hz (`ping -i 0.0125 -s 8`,
    default 80 Hz when root) with a single low-overhead worker.
  - Talks directly to the kernel via persistent AF_NETLINK / nl80211 (~0.15 ms/read)
    for instantaneous RSSI, MIMO antenna chains, TX retries, bitrates, neighbor
    AP scan dumps (0.01 dBm resolution), and channel noise floor (SNR).

Non-root fallback:
  - Still uses direct nl80211 with staggered 20 Hz non-root gateway pings.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Dict, List, Optional, Tuple

from .base import CaptureBackend, Sample
from .nl80211 import BssReading, NL80211Client, StationReading
from .ping import _default_gateway
from .power import PowerSaveGuard, is_root


def _run(cmd, timeout=4.0) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        return out.stdout or ""
    except Exception:
        return ""


def parse_iw_station_dump(txt: str) -> Optional[StationReading]:
    """Parse `iw dev <iface> station dump` into a full StationReading."""
    if not txt or not txt.strip():
        return None
    b = re.search(r"Station\s+([0-9a-fA-F:]{17})", txt)
    bssid = b.group(1).lower() if b else "connected"
    r = StationReading(bssid=bssid)

    m_sig = re.search(
        r"^\s*signal:\s*(-?\d+)(?:\s*\[([^\]]+)\])?\s*dBm", txt, re.M
    )
    if m_sig:
        r.signal = float(m_sig.group(1))
        if m_sig.group(2):
            r.chains = [float(x) for x in re.findall(r"-?\d+", m_sig.group(2))]

    m_avg = re.search(
        r"^\s*signal avg:\s*(-?\d+)(?:\s*\[([^\]]+)\])?\s*dBm", txt, re.M
    )
    if m_avg:
        r.signal_avg = float(m_avg.group(1))
        if m_avg.group(2):
            r.chains_avg = [float(x) for x in re.findall(r"-?\d+", m_avg.group(2))]

    m_bcn = re.search(r"^\s*beacon signal avg:\s*(-?\d+)\s*dBm", txt, re.M)
    if m_bcn:
        r.beacon_signal_avg = float(m_bcn.group(1))

    for field_name, pat in (
        ("rx_packets", r"^\s*rx packets:\s*(\d+)"),
        ("tx_packets", r"^\s*tx packets:\s*(\d+)"),
        ("tx_retries", r"^\s*tx retries:\s*(\d+)"),
        ("tx_failed", r"^\s*tx failed:\s*(\d+)"),
    ):
        mm = re.search(pat, txt, re.M)
        if mm:
            setattr(r, field_name, int(mm.group(1)))

    m_rxr = re.search(r"^\s*rx bitrate:\s*([\d.]+)\s*MBit/s", txt, re.M)
    if m_rxr:
        r.rx_bitrate = float(m_rxr.group(1))
    m_txr = re.search(r"^\s*tx bitrate:\s*([\d.]+)\s*MBit/s", txt, re.M)
    if m_txr:
        r.tx_bitrate = float(m_txr.group(1))

    if r.signal is None and r.signal_avg is None and not r.chains:
        return None
    return r


def parse_iw_scan_dump(txt: str) -> List[BssReading]:
    """Parse `iw dev <iface> scan dump` into BssReading entries."""
    out: List[BssReading] = []
    if not txt or not txt.strip():
        return out
    blocks = re.split(r"(?m)^BSS\s+", txt)
    for blk in blocks[1:]:
        m_mac = re.match(r"([0-9a-fA-F:]{17})", blk)
        if not m_mac:
            continue
        bssid = m_mac.group(1).lower()
        m_sig = re.search(r"^\s*signal:\s*(-?[\d.]+)\s*dBm", blk, re.M)
        if not m_sig:
            continue
        m_ssid = re.search(r"^\s*SSID:\s*(.*)$", blk, re.M)
        m_freq = re.search(r"^\s*freq:\s*(\d+)", blk, re.M)
        m_seen = re.search(r"^\s*last seen:\s*(\d+)\s*ms ago", blk, re.M)
        out.append(BssReading(
            bssid=bssid,
            ssid=(m_ssid.group(1).strip() if m_ssid else ""),
            rssi_dbm=float(m_sig.group(1)),
            freq_mhz=(int(m_freq.group(1)) if m_freq else 0),
            seen_ms_ago=(int(m_seen.group(1)) if m_seen else 0),
        ))
    return out


class LinuxBackend(CaptureBackend):
    name = "linux"
    description = "Linux nl80211 live RSSI"
    quantity = "rssi"

    def __init__(
        self,
        iface: Optional[str] = None,
        keepalive_ping: bool = True,
        ping_host: Optional[str] = None,
        probe_hz: Optional[float] = None,
        scan_neighbors: bool = True,
        manage_power_save: bool = True,
    ):
        self.iface = iface
        self.keepalive_ping = keepalive_ping
        self.ping_host = ping_host
        self.root_active: bool = is_root()
        if probe_hz is None:
            self.probe_hz = 80.0 if self.root_active else 20.0
        else:
            max_hz = 100.0 if self.root_active else 20.0
            self.probe_hz = min(max_hz, max(0.0, float(probe_hz)))
        self.scan_neighbors = scan_neighbors
        self.manage_power_save = manage_power_save

        self._mode: Optional[str] = None  # "nl80211" | "iw" | "nmcli"
        self._ifindex: Optional[int] = None
        self._nl: Optional[NL80211Client] = None
        self._nl_aux: Optional[NL80211Client] = None
        self._ps_guard: Optional[PowerSaveGuard] = None
        self.power_save_disabled: bool = False

        self._ssid_cache: str = ""
        self._ssid_cache_t: float = 0.0

        self._ping_procs: List[subprocess.Popen] = []
        self._workers_started: bool = False

        self._aux_stop = threading.Event()
        self._aux_thread: Optional[threading.Thread] = None
        self._aux_lock = threading.Lock()
        self._neighbors: Dict[str, Tuple[float, str, float]] = {}
        self._noise_dbm: Optional[float] = None

    def available(self) -> bool:
        iface = self._iface()
        if iface:
            try:
                self._ifindex = socket.if_nametoindex(iface)
            except OSError:
                self._ifindex = None

            if self._ifindex is not None:
                nl = NL80211Client(timeout=0.35)
                if nl.open():
                    self._nl = nl
                    self._mode = "nl80211"
                    tag = "root" if self.root_active else "user"
                    self.description = f"Linux nl80211 ({iface} · {tag})"
                    return True
                nl.close()

            if shutil.which("iw"):
                self._mode = "iw"
                self.description = f"Linux iw live RSSI ({iface})"
                return True

        if shutil.which("nmcli"):
            self._mode = "nmcli"
            self.description = "Linux nmcli RSSI (cached)"
            return True
        return False

    def _iface(self) -> Optional[str]:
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

        if shutil.which("iw"):
            txt = _run(["iw", "dev"])
            m = re.search(r"Interface\s+(\S+)", txt)
            if m:
                self.iface = m.group(1)
                return self.iface

        if shutil.which("nmcli"):
            txt = _run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev"])
            for line in txt.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[1] == "wifi":
                    self.iface = parts[0]
                    return self.iface
        return None

    def _ensure_background_workers(self) -> None:
        if not self._workers_started:
            self._workers_started = True
            if self.manage_power_save and self.root_active and self.iface:
                self._ps_guard = PowerSaveGuard(self.iface)
                self.power_save_disabled = self._ps_guard.disable()
                if self.power_save_disabled:
                    self.description = (
                        f"Linux nl80211 ({self.iface} · root · ps:off)"
                        if self._mode == "nl80211"
                        else f"Linux iw ({self.iface} · root · ps:off)"
                    )
            self._start_keepalive_pool()
            self._start_aux_worker()

    def _start_keepalive_pool(self) -> None:
        if not self.keepalive_ping or self.probe_hz <= 0:
            return
        if not shutil.which("ping"):
            return
        host = self.ping_host or _default_gateway()
        if not host:
            return

        if self.root_active:
            # Root unlocks sub-200ms ICMP intervals directly (up to 100 Hz)
            interval_s = max(0.01, 1.0 / self.probe_hz)
            try:
                proc = subprocess.Popen(
                    ["ping", "-i", f"{interval_s:.4f}", "-s", "8", host],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._ping_procs.append(proc)
            except Exception:
                pass
            return

        # Non-root Linux iputils caps each ping process at 0.2s (5 Hz).
        # Stagger up to 4 workers to reach 20 Hz without root.
        n_workers = min(4, max(1, int(round(self.probe_hz / 5.0))))
        stagger = 0.2 / n_workers

        def _spawn_staggered():
            for i in range(n_workers):
                if self._aux_stop.is_set():
                    break
                try:
                    proc = subprocess.Popen(
                        ["ping", "-i", "0.2", "-s", "8", host],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self._ping_procs.append(proc)
                except Exception:
                    break
                if i + 1 < n_workers:
                    self._aux_stop.wait(stagger)

        threading.Thread(target=_spawn_staggered, daemon=True).start()

    def _start_aux_worker(self) -> None:
        if not self.scan_neighbors and self._mode != "nl80211":
            return
        if self._aux_thread is not None:
            return
        self._aux_thread = threading.Thread(target=self._aux_loop, daemon=True)
        self._aux_thread.start()

    def _aux_loop(self) -> None:
        if self._mode == "nl80211":
            aux = NL80211Client(timeout=0.5)
            if aux.open():
                self._nl_aux = aux
        last_survey = 0.0
        while not self._aux_stop.is_set():
            now = time.time()
            if self.scan_neighbors:
                bss_list: List[BssReading] = []
                if self._nl_aux is not None and self._ifindex is not None:
                    bss_list = self._nl_aux.get_scan_dump(self._ifindex)
                elif shutil.which("iw") and self.iface:
                    bss_list = parse_iw_scan_dump(
                        _run(["iw", "dev", self.iface, "scan", "dump"], timeout=2.0)
                    )
                if bss_list:
                    fresh: Dict[str, Tuple[float, str, float]] = {}
                    for b in bss_list:
                        if b.seen_ms_ago <= 15000:
                            fresh[b.bssid] = (b.rssi_dbm, b.ssid, now)
                    with self._aux_lock:
                        self._neighbors = fresh

            if (
                self._nl_aux is not None
                and self._ifindex is not None
                and (now - last_survey) >= 5.0
            ):
                noise = self._nl_aux.get_survey_noise(self._ifindex)
                if noise is not None:
                    with self._aux_lock:
                        self._noise_dbm = noise
                last_survey = now

            self._aux_stop.wait(1.5)

    def close(self) -> None:
        self._aux_stop.set()
        for proc in list(self._ping_procs):
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self._ping_procs.clear()
        if self._nl is not None:
            self._nl.close()
            self._nl = None
        if self._nl_aux is not None:
            self._nl_aux.close()
            self._nl_aux = None
        if self._ps_guard is not None:
            self._ps_guard.restore()
            self._ps_guard = None

    def _cached_ssid(self, iface: str) -> str:
        now = time.time()
        if self._ssid_cache and (now - self._ssid_cache_t) < 30.0:
            return self._ssid_cache
        if shutil.which("iw"):
            txt = _run(["iw", "dev", iface, "link"], timeout=2.0)
            sm = re.search(r"SSID:\s*(.+)", txt)
            if sm:
                self._ssid_cache = sm.group(1).strip()
                self._ssid_cache_t = now
        return self._ssid_cache

    def _station_to_sample(self, st: StationReading, mode: str) -> Sample:
        iface = self.iface or ""
        bssid = st.bssid
        ssid = self._cached_ssid(iface) or bssid
        now = time.time()
        mode_tag = f"{mode}-root" if self.root_active else mode
        s = Sample(
            ts=now,
            primary=bssid,
            unit="dBm",
            beacon_rssi=st.beacon_signal_avg,
            rx_packets=st.rx_packets,
            tx_packets=st.tx_packets,
            tx_retries=st.tx_retries,
            tx_failed=st.tx_failed,
            rx_bitrate=st.rx_bitrate,
            tx_bitrate=st.tx_bitrate,
            capture_mode=mode_tag,
        )

        chains = st.chains if len(st.chains) >= 2 else (
            st.chains_avg if len(st.chains_avg) >= 2 else []
        )
        if len(chains) >= 2:
            s.chains[bssid] = list(chains)
            for i, val in enumerate(chains):
                key = f"{bssid}#ant{i}"
                s.links[key] = val
                s.ssids[key] = f"{ssid} (ant{i})"
            s.primary = f"{bssid}#ant0"
        else:
            val = st.signal if st.signal is not None else (
                st.signal_avg if st.signal_avg is not None else -70.0
            )
            s.links[bssid] = float(val)
            s.ssids[bssid] = ssid

        with self._aux_lock:
            s.noise_dbm = self._noise_dbm
            neighbors = dict(self._neighbors)

        for nb_bssid, (nb_rssi, nb_ssid, nb_ts) in neighbors.items():
            if nb_bssid == bssid or (now - nb_ts) > 12.0:
                continue
            s.links[nb_bssid] = nb_rssi
            s.ssids[nb_bssid] = nb_ssid or nb_bssid

        return s

    def read(self) -> Optional[Sample]:
        if self._mode == "nl80211":
            self._ensure_background_workers()
            if self._nl is not None and self._ifindex is not None:
                stations = self._nl.get_stations(self._ifindex)
                if stations:
                    return self._station_to_sample(stations[0], "nl80211")
            sample = self._read_iw_station()
            if sample is not None:
                return sample
            sample = self._read_iw_link()
            if sample is not None:
                return sample
            if shutil.which("nmcli"):
                return self._read_nmcli()
            return None

        if self._mode == "iw":
            self._ensure_background_workers()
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
        if not iface or not shutil.which("iw"):
            return None
        txt = _run(["iw", "dev", iface, "station", "dump"], timeout=2.0)
        st = parse_iw_station_dump(txt)
        if st is None:
            return None
        return self._station_to_sample(st, "iw")

    def _read_iw_link(self) -> Optional[Sample]:
        iface = self._iface()
        if not iface or not shutil.which("iw"):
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
        s = Sample(ts=time.time(), primary=bssid, unit="dBm", capture_mode="iw-link")
        s.links[bssid] = float(m.group(1))
        if ssid:
            s.ssids[bssid] = ssid
        return s

    def _read_nmcli(self) -> Optional[Sample]:
        txt = _run([
            "nmcli", "-t", "-e", "no", "-f",
            "IN-USE,SIGNAL,SSID,BSSID", "dev", "wifi", "list",
        ])
        if not txt.strip():
            return None
        s = Sample(ts=time.time(), unit="dBm", capture_mode="nmcli")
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
