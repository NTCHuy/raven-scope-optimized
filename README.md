# RavenScope (Linux-Optimized)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/social-card.png">
    <source media="(prefers-color-scheme: dark)" srcset="docs/social-card-dark.png">
    <img src="docs/social-card-dark.png" alt="RavenScope — WiFi motion radar" width="100%">
  </picture>
</p>

<p align="center">
  <img alt="Python 3.8+" src="https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white">
  <img alt="Dependencies: none" src="https://img.shields.io/badge/dependencies-none-2fe3cf">
  <img alt="Platforms" src="https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-8a7dff">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-22c55e">
</p>

> **Turn the WiFi you already have into a live motion, presence, and Fresnel-zone tripwire radar — zero extra hardware, zero pip dependencies.**

RavenScope watches the signal strength (RSSI), MIMO antenna chains, and MAC/PHY side-channels of the access points around a laptop. A moving body perturbs the multipath field between the laptop and nearby routers or hotspots; RavenScope's pure-Python DSP pipeline extracts that signal from the noise and turns it into live room state (`EMPTY / STILL / MOTION / ACTIVE`), Fresnel tripwire crossing counts, motion pace/cadence estimates, and anomaly alerts on a local browser dashboard.

This optimized fork adds a pure-Python Linux `AF_NETLINK / nl80211` backend (~0.15 ms/read), passive `--monitor` Radiotap sniffing, unprivileged ICMP keepalive stimulus, automatic `power_save` disable/restore under `sudo`, custom Illuminator Web AP pinning (`--target` or click-to-pin in the UI), MIMO `ant0 - ant1` differential cancellation, and a time-calibrated Goertzel spectral filterbank.

![RavenScope detecting motion](docs/dashboard-motion.png)

![RavenScope escalating to continuous activity](docs/dashboard-active.png)

## Quick start

Requires Python 3.8+ and nothing else — no `pip install`, no compiler, no external packages.

```bash
git clone https://github.com/NTCHuy/raven-scope-optimized.git
cd raven-scope-optimized
python3 -m ravenscope
```

For maximum Linux performance (66–80 Hz probing + automatic `power_save off` with guaranteed restore on exit):

```bash
sudo python3 -m ravenscope
```

The dashboard opens at **http://127.0.0.1:8731**. To preview with the built-in physics simulator (no WiFi required):

```bash
python3 -m ravenscope --simulate
```

## What it can and cannot do — honestly

| Capability | Status | Notes |
|---|---|---|
| Presence (room empty vs occupied) | ✅ Live | AC variance + locked DC static-shadow baseline |
| Motion energy & activity tier | ✅ Live | Windowed AC stdev + MIMO differential + PHY turbulence |
| Fresnel tripwire crossings | ✅ Live | Dip-and-rebound passage counter with cooldown |
| Motion pace & gait cadence | ✅ Live | Uniformly resampled Goertzel filterbank (0.8–4.2 Hz) |
| Coarse through-wall motion | ✅ Live\* | Works best when movement crosses the laptop↔AP line |
| Coarse multi-AP sectoring | ✅ Live\* | Requires ≥2 distinct physical APs (meaningless on 1 AP) |
| Anomaly alarm | ✅ Live | Adaptive z-score with debounce + cooldown |
| Breathing / heart rate | 🔒 Locked | Requires fine-grained **CSI**, not commodity RSSI |
| Pose / skeleton / imaging | 🔒 Locked | Requires CSI hardware (e.g. ESP32-S3 + RuView) |

\* Coarse motion and presence only ("something moved", not "who or how many"). Reliability depends on wall thickness and AP placement.

## Usage

```bash
# Auto-detect backend, calibrate (default 20s), open dashboard
python3 -m ravenscope

# Linux root: 66-80 Hz nl80211 + auto power_save off/restore
sudo python3 -m ravenscope

# Dedicated phone-hotspot Fresnel tripwire (skip neighbor scans)
sudo python3 -m ravenscope --no-scan-neighbors

# Passive Monitor-Mode Radiotap sniffer (no WiFi login required)
sudo python3 -m ravenscope --monitor --channel 11

# Pin specific SSID/BSSID illuminators to weave a custom web
sudo python3 -m ravenscope --target "MyRouter" --target "aa:bb:cc:dd:ee:ff"

# Headless terminal telemetry (no web server)
python3 -m ravenscope --headless

# Longer baseline calibration (default 20s)
python3 -m ravenscope --calibrate 30
```

You can also install the `raven-scope` console script with `pip install -e .`.

### Calibration matters

During the initial calibration window (default 20 s), RavenScope learns the room's quiet AC noise floor and locked DC empty-room baseline. **Stay still or leave the room during calibration** for clean separation between `EMPTY`, `STILL` (static shadow), `MOTION`, and `ACTIVE`.

### VPN note

An active VPN routes IP traffic into a virtual tunnel (`tun`/`utun`), which can mute the `ping` fallback backend or prevent gateway keepalive probes from hitting the local AP. Disable the VPN if detection appears flat.

## How it works

```
WiFi RSSI + MIMO chains + MAC/PHY counters (nl80211 / Radiotap / iw / OS fallback)
   → Stale-frame gate (skip repeated driver frames before filtering)
   → Hampel despiker (with 0.75 dBm quantization MAD floor)
   → 1D Scalar Kalman smoother (sub-dBm oversampling recovery)
   → Dual baseline (slow adaptive EMA + locked empty-room DC shadow)
   → Windowed AC stdev + MIMO (ant0 - ant1) differential + PHY turbulence
   → Physical-AP fusion (prevents MIMO chain double-counting)
   → Tripwire crossing detector + uniformly resampled Goertzel pace/cadence
   → Hysteretic RoomState machine + anomaly z-score
   → WAL SQLite log + throttled SSE stream → frosted-glass dashboard
```

## Testing

Run the pure-stdlib test suite:

```bash
python3 -m unittest discover -s tests -v
```

## Privacy

Everything runs locally. The optional SQLite log (`--db PATH`, or `--no-store` to disable) stores only aggregate signal statistics and state transitions—never packet payloads.

## Credits & License

Built on the RSSI sensing concept from [RuView](https://github.com/ruvnet/ruview) and forked from [tmanish/raven-scope](https://github.com/tmanish/raven-scope). Licensed under MIT — see [LICENSE](LICENSE).
