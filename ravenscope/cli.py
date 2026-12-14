"""RavenScope Ultimate command-line entry point.

Examples
--------
    sudo python3 -m ravenscope                      # 66-80 Hz nl80211 + auto power_save off/restore
    sudo python3 -m ravenscope --no-scan-neighbors  # dedicated phone-hotspot tripwire
    sudo python3 -m ravenscope --monitor            # passive Radiotap all-AP sniffer (no WiFi login)
    sudo python3 -m ravenscope --monitor --channel 11
    python3 -m ravenscope --simulate                # preview with physics simulator
"""

from __future__ import annotations

import argparse
import os
import pwd
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser

from .capture import is_root, select_backend
from .capture.ruview_csi import probe as probe_ruview
from .engine import SensingEngine
from .server import make_server
from .state import StateConfig
from .store import Store

_BANNER = r"""
 ___                   ___
| _ \__ ___ _____ _ _ / __| __ ___ _ __  ___   RSSI-Ultimate (Linux)
|   / _` \ V / -_) ' \__ \/ _/ _ \ '_ \/ -_)  nl80211 · Radiotap · Tripwire · Pace
|_|_\__,_|\_/\___|_||_|___/\__\___/ .__/\___|  auto power_save guard · stdlib only
                                  |_|
"""


def main(argv=None) -> int:
    root = is_root()
    p = argparse.ArgumentParser(
        prog="raven-scope",
        description="Maximum-capacity Linux WiFi RSSI sensing radar (root-unlocked).",
    )
    p.add_argument("--backend", default="auto",
                   choices=["auto", "linux", "monitor", "macos", "windows", "ping", "simulate"],
                   help="capture backend (default: auto-detect)")
    p.add_argument("--monitor", action="store_true",
                   help="Linux root: passive Monitor-Mode Radiotap sniffer (tracks all APs on channel without connecting)")
    p.add_argument("--channel", type=int, default=None,
                   help="Linux monitor mode: WiFi channel to sniff (default: current channel)")
    p.add_argument("--simulate", action="store_true",
                   help="run the built-in physics simulator (no radio needed)")
    p.add_argument("--iface", default=None, help="WiFi interface name override")
    p.add_argument("--ping-host", default=None,
                   help="host for ping fallback / Linux RSSI keepalive ping (default: gateway)")
    p.add_argument("--no-keepalive-ping", action="store_true",
                   help="Linux: disable gateway pings used to keep driver RSSI fresh")
    p.add_argument("--probe-hz", type=float, default=None,
                   help="Linux: keepalive probe rate in Hz (default: 80 with sudo, 20 without)")
    p.add_argument("--target", action="append", default=[],
                   help="pin specific SSID/BSSID illuminator(s) to weave your web (repeatable)")
    p.add_argument("--no-scan-neighbors", action="store_true",
                   help="Linux: disable passive background neighbor-AP scan dump")
    p.add_argument("--keep-power-save", action="store_true",
                   help="Linux root: do not automatically toggle WiFi power_save off")
    p.add_argument("--allow-sudo", action="store_true",
                   help="macOS: permit `sudo wdutil` for faster RSSI")
    p.add_argument("--interval", type=float, default=None,
                   help="seconds between samples (default: 0.015 with sudo, 0.05 without)")
    p.add_argument("--calibrate", type=float, default=20.0,
                   help="baseline calibration seconds (default 20)")
    p.add_argument("--db", default="ravenscope.db", help="SQLite log path")
    p.add_argument("--no-store", action="store_true", help="disable logging")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8731)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--headless", action="store_true",
                   help="no server/UI; print live telemetry to the terminal")
    args = p.parse_args(argv)

    if args.simulate:
        kind = "simulate"
    elif args.monitor:
        kind = "monitor"
    else:
        kind = args.backend

    interval = args.interval if args.interval is not None else (0.015 if root and kind != "simulate" else 0.05)

    print(_BANNER)
    try:
        backend = select_backend(
            kind=kind,
            iface=args.iface,
            allow_sudo=args.allow_sudo,
            ping_host=args.ping_host,
            keepalive_ping=not args.no_keepalive_ping,
            probe_hz=args.probe_hz,
            scan_neighbors=not args.no_scan_neighbors,
            manage_power_save=not args.keep_power_save,
            channel=args.channel,
        )
    except RuntimeError as e:
        print(f"  ✗ {e}", file=sys.stderr)
        return 2

    rv = probe_ruview()
    print(f"  capture backend : {backend.name} — {backend.description}")
    print(f"  root privileges : {'active (auto power_save off -> auto restore on exit)' if root else 'non-root (run with sudo for 80 Hz + auto power_save off)'}")
    print(f"  sample interval : {interval:.3f}s ({1.0/max(0.005, interval):.1f} Hz target)   calibration: {args.calibrate:.0f}s")
    if backend.name == "linux" and not args.no_keepalive_ping:
        eff_probe = getattr(backend, "probe_hz", 20.0)
        mode_s = "native root ICMP" if root else "staggered non-root ICMP"
        print(f"  keepalive probe : {eff_probe:.0f} Hz ({mode_s})")
    if backend.quantity == "proxy":
        print("  note            : using ping-jitter proxy (no RSSI tool found)")
    print()

    store = None if args.no_store else Store(args.db)
    engine = SensingEngine(
        backend=backend,
        store=store,
        interval=interval,
        calibrate_seconds=args.calibrate,
        state_cfg=StateConfig(),
        ruview_note=rv.note,
        ruview_installed=rv.installed,
        target_filters=args.target,
    )

    httpd = None
    shutdown_flag = threading.Event()

    def _handle_signal(signum, frame):
        shutdown_flag.set()
        if httpd is not None:
            threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)

    engine.start()

    if args.headless:
        try:
            return _headless_loop(engine, shutdown_flag)
        finally:
            engine.stop()
            if store:
                store.close()
            if root and backend.name in ("linux", "monitor"):
                print("  ✓ WiFi interface / power_save restored.")

    httpd = make_server(engine, store, host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}/"
    print(f"  ▶ dashboard live at  {url}")
    print("    (Ctrl-C to stop & restore WiFi power_save)\n")
    if not args.no_browser:
        threading.Timer(0.8, lambda: _open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopping…")
    finally:
        httpd.shutdown()
        engine.stop()
        if store:
            store.close()
        if root and backend.name in ("linux", "monitor"):
            print("  ✓ WiFi interface / power_save restored.")
    return 0


def _open(url: str) -> None:
    """Open URL in the user's normal desktop browser, even when launched via sudo."""
    try:
        if is_root() and sys.platform.startswith("linux"):
            sudo_user = os.environ.get("SUDO_USER", "").strip()
            if sudo_user and sudo_user != "root" and shutil.which("xdg-open"):
                pw = pwd.getpwnam(sudo_user)
                env = os.environ.copy()
                env.setdefault("DISPLAY", ":0")
                env["HOME"] = pw.pw_dir
                env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{pw.pw_uid}")
                xauth = os.path.join(pw.pw_dir, ".Xauthority")
                if not env.get("XAUTHORITY") and os.path.exists(xauth):
                    env["XAUTHORITY"] = xauth
                cmd = f"xdg-open {shlex.quote(url)} >/dev/null 2>&1 &"
                subprocess.Popen(
                    ["su", "-s", "/bin/sh", sudo_user, "-c", cmd],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            return
        webbrowser.open(url)
    except Exception:
        pass


def _headless_loop(engine, shutdown_flag: threading.Event) -> int:
    try:
        while not shutdown_flag.is_set():
            s = engine.get_snapshot()
            bar = "█" * int(min(1.0, s.get("energy", 0)) * 20)
            cal = " [cal]" if s.get("calibrating") else ""
            spm = f" {s['cadence_spm']}spm" if s.get("cadence_spm") else ""
            xings = s.get("crossings", 0)
            sys.stdout.write(
                f"\r{s.get('state','?'):>6} {s.get('pace','STILL'):<7}{spm:<7} "
                f"E={s.get('energy',0):.2f} |{bar:<20}| "
                f"X={xings} {s.get('dominant_hz',0):.1f}Hz "
                f"({s.get('fs_hz',0):.0f}Hz){cal}   "
            )
            sys.stdout.flush()
            shutdown_flag.wait(0.25)
    except KeyboardInterrupt:
        print("\n  stopping…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
