"""Scroll humanizer: turn a scroll amount into timed wheel notches.

A wheel notch is a discrete event, and people do not deliver them at a fixed
rate. Scrolling looks like: a burst of a few notches that speeds up and then
slows down, a short pause, another burst. This planner produces exactly that.

Parameters live in :class:`ScrollConfig`:

* ``burst_range``: how many notches a burst contains (uniform inclusive);
* ``intra_range``: base interval between notches inside a burst, before the
  acceleration/deceleration shape is applied;
* ``burst_pause_range``: pause between bursts;
* ``accel_chars`` / ``decel_chars``: how many notches at the start and end of
  a burst are slower than the middle.

Per-notch timing also gets a lognormal jitter, and the total is always exactly
``amount`` notches so the scroll lands on the intended distance. Everything is
drawn from a seeded ``random.Random``.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass

from .events import Script, Wheel

_VERTICAL = {"up", "down"}
_HORIZONTAL = {"left", "right"}


@dataclass(frozen=True)
class ScrollConfig:
    """Parameters of the scroll timing model. Times in seconds."""

    burst_range: tuple[int, int] = (2, 8)          # notches per burst
    intra_range: tuple[float, float] = (0.030, 0.070)  # base interval inside a burst
    burst_pause_range: tuple[float, float] = (0.08, 0.32)  # pause between bursts
    accel_notches: int = 1                        # slower notches at burst start
    decel_notches: int = 2                        # slower notches at burst end
    accel_factor: float = 1.9                     # how much slower the first notch is
    decel_factor: float = 1.6                     # how much slower the last notches are
    jitter_sigma: float = 0.14                    # lognormal jitter per notch
    max_bursts: int = 40                         # hard cap so a huge amount can't run forever
    settle_s: float = 0.0                        # extra pause after the last burst

    def __post_init__(self) -> None:
        if self.burst_range[0] < 1 or self.burst_range[1] < self.burst_range[0]:
            raise ValueError("burst_range must be (lo, hi) with lo >= 1")
        if self.intra_range[0] <= 0 or self.intra_range[1] < self.intra_range[0]:
            raise ValueError("intra_range must be (lo, hi) with lo > 0")


def _lognormal(rng: random.Random, sigma: float) -> float:
    return math.exp(rng.gauss(0.0, sigma))


class ScrollPlanner:
    """Plans wheel-notch timing. Deterministic per (amount, direction, seed)."""

    def __init__(self, config: ScrollConfig | None = None, seed: int = 0) -> None:
        self.config = config or ScrollConfig()
        self.seed = seed

    def plan(self, amount: int, direction: str, seed: int | None = None) -> Script:
        """Plan ``amount`` notches of scrolling in ``direction``.

        ``amount`` is the absolute number of notches; the sign is carried by
        ``direction`` ("up", "down", "left", "right"). Returns a Script with
        exactly ``amount`` Wheel events.
        """
        if direction not in _VERTICAL | _HORIZONTAL:
            raise ValueError(f"invalid scroll direction: {direction!r}")
        amount = int(amount)
        if amount <= 0:
            return Script()
        cfg = self.config
        rng = random.Random(self.seed if seed is None else seed)
        script = Script()
        remaining = amount
        t = 0.0
        bursts = 0
        while remaining > 0:
            if bursts >= cfg.max_bursts:
                # Should not happen with sane inputs; emit the rest uniformly.
                for _ in range(remaining):
                    t += rng.uniform(*cfg.intra_range)
                    script.add(Wheel(direction, t))
                break
            size = min(remaining, rng.randint(*cfg.burst_range))
            base = rng.uniform(*cfg.intra_range)
            for k in range(size):
                factor = 1.0
                if k < cfg.accel_notches:
                    factor = cfg.accel_factor
                elif k >= size - cfg.decel_notches:
                    factor = cfg.decel_factor
                # First notch of the burst follows the inter-burst pause, so it
                # is already "slow"; the accel factor applies to the interval
                # *after* it, matching a hand that is still speeding up.
                gap = base * factor * _lognormal(rng, cfg.jitter_sigma)
                t += gap
                script.add(Wheel(direction, t))
            remaining -= size
            if remaining > 0:
                t += rng.uniform(*cfg.burst_pause_range)
            bursts += 1
        return script


# Time fields used by profile scaling (see vmctl.humanize.profiles).
TIME_FIELDS = frozenset(['intra_range', 'burst_pause_range', 'settle_s'])
