"""Capture backends + autodetection."""

from __future__ import annotations

import sys
from typing import Optional

from .base import CaptureBackend, Sample
from .linux import LinuxBackend
from .macos import MacOSBackend
from .monitor import MonitorBackend
from .ping import PingBackend
from .power import PowerSaveGuard, is_root
from .simulate import SimulateBackend
from .windows import WindowsBackend

__all__ = [
    "CaptureBackend", "Sample", "select_backend",
    "LinuxBackend", "MonitorBackend", "MacOSBackend", "WindowsBackend",
    "PingBackend", "SimulateBackend", "PowerSaveGuard", "is_root",
]


def _native_backend(
    iface: Optional[str],
    allow_sudo: bool,
    keepalive_ping: bool = True,
    ping_host: Optional[str] = None,
    probe_hz: Optional[float] = None,
    scan_neighbors: bool = True,
    manage_power_save: bool = True,
) -> Optional[CaptureBackend]:
    plat = sys.platform
    if plat.startswith("linux"):
        b = LinuxBackend(
            iface=iface,
            keepalive_ping=keepalive_ping,
            ping_host=ping_host,
            probe_hz=probe_hz,
            scan_neighbors=scan_neighbors,
            manage_power_save=manage_power_save,
        )
    elif plat == "darwin":
        b = MacOSBackend(iface=iface, allow_sudo=allow_sudo)
    elif plat == "win32":
        b = WindowsBackend()
    else:
        return None
    return b if b.available() else None


def select_backend(
    kind: str = "auto",
    iface: Optional[str] = None,
    allow_sudo: bool = False,
    ping_host: Optional[str] = None,
    keepalive_ping: bool = True,
    probe_hz: Optional[float] = None,
    scan_neighbors: bool = True,
    manage_power_save: bool = True,
    channel: Optional[int] = None,
) -> CaptureBackend:
    """Pick a capture backend.

    kind: auto | linux | monitor | macos | windows | ping | simulate
    """
    kind = (kind or "auto").lower()
    if kind == "simulate":
        return SimulateBackend()
    if kind == "monitor":
        b = MonitorBackend(iface=iface, channel=channel)
        if not b.available():
            raise RuntimeError(
                "monitor backend requires Linux + root (`sudo`) + `iw`/`ip`"
            )
        return b
    if kind == "ping":
        b = PingBackend(host=ping_host)
        if not b.available():
            raise RuntimeError("ping backend unavailable: no default gateway")
        return b
    if kind == "linux":
        b = LinuxBackend(
            iface=iface,
            keepalive_ping=keepalive_ping,
            ping_host=ping_host,
            probe_hz=probe_hz,
            scan_neighbors=scan_neighbors,
            manage_power_save=manage_power_save,
        )
        if not b.available():
            raise RuntimeError("linux backend unavailable on this machine")
        return b
    if kind == "macos":
        b = MacOSBackend(iface=iface, allow_sudo=allow_sudo)
        if not b.available():
            raise RuntimeError("macos backend unavailable on this machine")
        return b
    if kind == "windows":
        b = WindowsBackend()
        if not b.available():
            raise RuntimeError("windows backend unavailable on this machine")
        return b

    native = _native_backend(
        iface,
        allow_sudo,
        keepalive_ping=keepalive_ping,
        ping_host=ping_host,
        probe_hz=probe_hz,
        scan_neighbors=scan_neighbors,
        manage_power_save=manage_power_save,
    )
    if native is not None:
        return native
    ping = PingBackend(host=ping_host)
    if ping.available():
        return ping
    raise RuntimeError(
        "No capture backend available. Try --backend ping, or --simulate to "
        "preview the dashboard."
    )
