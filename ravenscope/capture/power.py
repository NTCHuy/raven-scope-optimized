"""Safe, idempotent Linux WiFi power-save guard.

Disables WiFi power saving (`iw dev <iface> set power_save off`) when running
with root privileges so the radio never dozes between beacons, and guarantees
restoring the exact original power-save state on clean exit, Ctrl-C, SIGTERM,
or interpreter shutdown (`atexit`).
"""

from __future__ import annotations

import atexit
import os
import re
import shutil
import subprocess
from typing import Optional


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _run_iw(args, timeout: float = 3.0) -> TupleResult:
    try:
        p = subprocess.run(
            ["iw", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except Exception as e:
        return -1, "", str(e)


TupleResult = tuple


class PowerSaveGuard:
    """Manages `iw dev <iface> set power_save off` with automatic restore."""

    def __init__(self, iface: str):
        self.iface = iface
        self.original_state: Optional[str] = None  # "on" | "off" | None
        self.active: bool = False
        self._restored: bool = False
        self._atexit_registered: bool = False

    def get_state(self) -> Optional[str]:
        if not shutil.which("iw"):
            return None
        rc, out, _ = _run_iw(["dev", self.iface, "get", "power_save"])
        if rc != 0:
            return None
        m = re.search(r"Power save:\s*(on|off)", out, re.I)
        return m.group(1).lower() if m else None

    def disable(self) -> bool:
        """Disable power-save if running as root. Returns True if off now."""
        if not is_root() or not shutil.which("iw"):
            return False
        cur = self.get_state()
        self.original_state = cur
        if cur == "off":
            self.active = False
            return True
        rc, _, _ = _run_iw(["dev", self.iface, "set", "power_save", "off"])
        if rc == 0:
            self.active = True
            self._restored = False
            if not self._atexit_registered:
                atexit.register(self.restore)
                self._atexit_registered = True
            return True
        return False

    def restore(self) -> bool:
        """Restore power-save to its original state if we turned it off."""
        if self._restored or not self.active:
            return False
        self._restored = True
        self.active = False
        if not is_root() or not shutil.which("iw"):
            return False
        target = self.original_state or "on"
        rc, _, _ = _run_iw(["dev", self.iface, "set", "power_save", target])
        return rc == 0
