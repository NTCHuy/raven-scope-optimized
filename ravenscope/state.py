"""Room state machine with Static Shadow occupancy support.

Turns the continuous fused motion-energy + DC-shadow stream into stable states
with hysteresis and debouncing:

  EMPTY   - energy at/near calibrated floor AND no DC shadow shift
  STILL   - low energy with either micro-motion OR sustained DC shadow shift
  MOTION  - clear movement in the space
  ACTIVE  - vigorous / continuous movement
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional, Tuple

EMPTY = "EMPTY"
STILL = "STILL"
MOTION = "MOTION"
ACTIVE = "ACTIVE"

_ORDER = {EMPTY: 0, STILL: 1, MOTION: 2, ACTIVE: 3}


@dataclass
class StateConfig:
    still_enter: float = 0.10     # energy above this => at least STILL
    motion_enter: float = 0.28    # => MOTION
    active_enter: float = 0.62    # => ACTIVE
    dc_still_enter: float = 0.45  # DC shadow confidence that holds/enters STILL
    hysteresis: float = 0.06      # must drop this far below to step down
    debounce: int = 3             # consecutive samples required to change
    empty_hold: float = 6.0       # seconds of floor energy before declaring EMPTY


class RoomState:
    def __init__(self, cfg: Optional[StateConfig] = None):
        self.cfg = cfg or StateConfig()
        self.state = EMPTY
        self.since = time.time()
        self._pending: Optional[str] = None
        self._pending_count = 0
        self._below_floor_since: Optional[float] = None

    def reset(self, now: Optional[float] = None) -> None:
        self.state = EMPTY
        self.since = now or time.time()
        self._pending = None
        self._pending_count = 0
        self._below_floor_since = None

    def _target(self, energy: float, dc_presence: float = 0.0) -> str:
        c = self.cfg
        cur = _ORDER[self.state]

        def lvl(e: float, dc: float) -> str:
            if e >= c.active_enter:
                return ACTIVE
            if e >= c.motion_enter:
                return MOTION
            if e >= c.still_enter or dc >= c.dc_still_enter:
                return STILL
            return EMPTY

        t = lvl(energy, dc_presence)
        if _ORDER[t] < cur:
            exit_thr = {
                ACTIVE: c.active_enter - c.hysteresis,
                MOTION: c.motion_enter - c.hysteresis,
                STILL: c.still_enter - c.hysteresis,
            }
            next_lower = {ACTIVE: MOTION, MOTION: STILL, STILL: EMPTY}
            step_down_to = self.state
            for s in (ACTIVE, MOTION, STILL):
                if _ORDER[s] <= cur and energy < exit_thr[s]:
                    if s == STILL and dc_presence >= (c.dc_still_enter - 0.12):
                        break
                    step_down_to = next_lower[s]
            return step_down_to
        return t

    def update(
        self,
        energy: float,
        now: Optional[float] = None,
        dc_presence: float = 0.0,
    ) -> Tuple[str, Optional[str]]:
        """Feed one fused energy + DC shadow value. Returns (state, transition|None)."""
        now = now or time.time()
        target = self._target(energy, dc_presence)

        if target == EMPTY and self.state != EMPTY:
            if self._below_floor_since is None:
                self._below_floor_since = now
            if now - self._below_floor_since < self.cfg.empty_hold:
                target = STILL
        else:
            self._below_floor_since = None

        if target == self.state:
            self._pending = None
            self._pending_count = 0
            return self.state, None

        if target == self._pending:
            self._pending_count += 1
        else:
            self._pending = target
            self._pending_count = 1

        if self._pending_count >= self.cfg.debounce:
            prev = self.state
            self.state = target
            self.since = now
            self._pending = None
            self._pending_count = 0
            return self.state, f"{prev}->{self.state}"
        return self.state, None

    @property
    def dwell(self) -> float:
        return time.time() - self.since
