"""Pointer humanizer: curved pointer paths with exact landings.

Two concerns are kept separate:

* **Path source** — produces a curve of (t, x, y) samples from a start to a
  target. :class:`ABCurvesPath` wraps the ABCurves continuous planner (the
  default when installed); :class:`FallbackPath` is a seeded analytic curve
  used when ABCurves is not available. Both implement :class:`PathSource`.

* **Action shaping** — clicks, double clicks, drags. These use a path source
  for the travel, then land on the exact target pixel with a short final
  correction, hold the button for a human-ish duration, and release.

Coordinates are guest screen pixels. The planner never converts to the
tablet's 0-32767 range; that is the emitter's job.

Why the landing correction: ABCurves is not a precision lander (its own docs
show one 800-count move taking ~7.9 s to settle within ~5 counts). We want
plausible travel *and* pixel-exact clicks, so the path is used for the bulk
of the travel and the last few pixels are a short, deliberate correction.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Protocol

from .events import ButtonDown, ButtonUp, PointerMove, Script

# Tablet axis maximum used by QEMU's absolute pointing devices.
TABLET_MAX = 32767


def px_to_tablet(value: int, extent: int) -> int:
    """Map a guest pixel coordinate on one axis to the 0-32767 tablet range."""
    if extent <= 0:
        raise ValueError("extent must be positive")
    return int(round(value * TABLET_MAX / max(1, extent - 1)))


class PathSource(Protocol):
    """Something that can produce a pointer path from ``start`` to ``target``."""

    def path(self, start: tuple[float, float], target: tuple[float, float],
             seed: int) -> list[tuple[float, int, int]]:  # (t_seconds, x, y)
        ...


# ---------------------------------------------------------------------------
# Fallback path: seeded analytic curve
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FallbackConfig:
    """Shape of the built-in pointer curve. Distances in pixels, times in seconds."""

    min_duration_s: float = 0.18
    duration_per_px: float = 0.0011      # seconds added per pixel of distance
    max_duration_s: float = 1.1
    curvature: float = 0.18               # max lateral bow as a fraction of distance
    overshoot: float = 0.06               # overshoot as a fraction of distance
    overshoot_px_cap: float = 24.0        # never overshoot more than this many px
    correction_s: float = 0.09            # duration of the correction back to target
    sample_hz: float = 60.0               # samples per second along the path
    speed_profile: str = "min_jerk"       # velocity profile of the travel


def _min_jerk(u: float) -> float:
    """Minimum-jerk position profile, u in [0, 1] -> [0, 1]. Smooth S-curve."""
    return u * u * u * (10.0 - 15.0 * u + 6.0 * u * u)


class FallbackPath:
    """Seeded analytic pointer path with a bow and a small overshoot.

    Used when ABCurves is not installed. Less convincing than a learned
    trajectory, but curved, speed-shaped, non-deterministic across seeds and
    deterministic for a given seed.
    """

    def __init__(self, config: FallbackConfig | None = None) -> None:
        self.config = config or FallbackConfig()

    def path(self, start, target, seed: int) -> list[tuple[float, int, int]]:
        cfg = self.config
        rng = random.Random(seed)
        x0, y0 = start
        x1, y1 = target
        dx, dy = x1 - x0, y1 - y0
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            return [(0.0, int(round(x1)), int(round(y1)))]

        duration = cfg.min_duration_s + cfg.duration_per_px * dist
        duration = min(cfg.max_duration_s, duration) * _jitter(rng, 0.12)

        # Unit vector along the travel, and its perpendicular for the bow.
        ux, uy = dx / dist, dy / dist
        px_, py_ = -uy, ux
        bow = dist * cfg.curvature * _jitter(rng, 0.25) * rng.choice((-1.0, 1.0))

        # Overshoot: land slightly past the target along the travel direction,
        # then correct back. Capped so short moves don't fly off target.
        over = min(cfg.overshoot_px_cap, dist * cfg.overshoot * _jitter(rng, 0.3))
        over = max(0.0, over)
        end_x, end_y = x1 + ux * over, y1 + uy * over

        n = max(2, int(duration * cfg.sample_hz))
        pts: list[tuple[float, int, int]] = []
        for i in range(n + 1):
            u = i / n
            s = _min_jerk(u)
            # Position along the line to the overshoot point, plus the bow.
            bx = x0 + (end_x - x0) * s
            by = y0 + (end_y - y0) * s
            # Bow peaks in the middle of the travel and is zero at both ends.
            bow_amt = bow * math.sin(math.pi * s)
            x = bx + px_ * bow_amt
            y = by + py_ * bow_amt
            pts.append((duration * u, int(round(x)), int(round(y))))
        # Correction: a short, slower move back to the exact target.
        if over > 0.5:
            m = max(2, int(cfg.correction_s * cfg.sample_hz))
            t0 = duration
            for j in range(1, m + 1):
                v = j / m
                x = end_x + (x1 - end_x) * _min_jerk(v)
                y = end_y + (y1 - end_y) * _min_jerk(v)
                pts.append((t0 + cfg.correction_s * v, int(round(x)), int(round(y))))
        # Snap the final sample to the exact target pixel.
        t_last, _, _ = pts[-1]
        pts[-1] = (t_last, int(round(x1)), int(round(y1)))
        return pts


def _jitter(rng: random.Random, sigma: float) -> float:
    return math.exp(rng.gauss(0.0, sigma))


# ---------------------------------------------------------------------------
# ABCurves path
# ---------------------------------------------------------------------------

class ABCurvesPath:
    """Pointer path backed by the ABCurves continuous planner.

    ABCurves works in its own "common angular count" space with Y up. We pick
    the gain so that one count equals one pixel and flip Y, which lets us
    treat its output as pixel coordinates directly. One planner instance is
    kept alive for the lifetime of this object (ABCurves is a persistent
    stream and is not thread-safe), so consecutive moves continue from the
    current pointer position instead of restarting cold.

    Constructing this loads the ABCurves models and compiles Numba kernels on
    first use, which can take a while; do it once at server start, not per
    action.
    """

    def __init__(self, seed: int = 0) -> None:
        try:
            import abcurves  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on install
            raise RuntimeError(
                "ABCurvesPath requires the 'abcurves' package (pip install "
                "abcurves, or the vmctl 'curves' extra)"
            ) from exc
        import abcurves

        self._abcurves = abcurves
        self._seed = seed
        self._planner = None            # type: ignore[attr-defined]
        self._pos = (0.0, 0.0)

    def _ensure(self, start: tuple[float, float]) -> None:
        if self._planner is None:
            self._planner = self._abcurves.load(seed=self._seed, initial_xy=(float(start[0]), float(-start[1])))
            self._pos = (float(start[0]), float(-start[1]))

    def path(self, start, target, seed: int) -> list[tuple[float, int, int]]:
        self._ensure(start)
        ab = self._abcurves
        # ABCurves' Y axis points up; screen pixels point down.
        sx, sy = self._pos
        tx, ty = float(target[0]), float(-target[1])
        if math.hypot(tx - sx, ty - sy) < 1.0:
            return [(0.0, int(round(target[0])), int(round(target[1])))]
        self._planner.update_target((tx, ty), timestamp_us=0)
        pts: list[tuple[float, int, int]] = []
        t_us = 0
        horizon_us = 4_000_000     # plan up to 4 s of motion per move
        near = 0                   # consecutive blocks spent within a pixel of target
        while t_us < horizon_us:
            t_us += 32_000
            out = self._planner.advance(t_us)
            xy = out["xy"]
            times = out["time_us"]
            for when, (x, y) in zip(times, xy):
                px_x = int(round(x))
                px_y = int(round(-y))
                pts.append((when / 1_000_000.0, px_x, px_y))
            if len(xy) == 0:
                break
            last = xy[-1]
            # The planner holds once it has arrived; stop after it has stayed
            # within a pixel of the target for a couple of blocks.
            if math.hypot(last[0] - tx, last[1] - ty) < 1.0:
                near += 1
                if near >= 2:
                    break
            else:
                near = 0
        # Record where the planner thinks it is for the next move.
        if pts:
            self._pos = (float(pts[-1][1]), float(-pts[-1][2]))
        return pts


# ---------------------------------------------------------------------------
# Action shaping
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PointerConfig:
    """How clicks and drags are shaped around a path. Times in seconds."""

    landing_offset_px: int = 2                    # scatter before the final correction
    hold_s: tuple[float, float] = (0.060, 0.180)  # button down -> up
    double_gap_s: tuple[float, float] = (0.085, 0.170)  # gap between the two clicks
    settle_s: float = 0.050                       # arrive -> press
    correction_s: float = 0.040                   # scatter -> exact target
    drag_speed: float = 0.55                      # drag travel runs at this speed factor


class PointerPlanner:
    """Plans mouse moves, clicks, double clicks and drags over a path source."""

    def __init__(self, source: PathSource, config: PointerConfig | None = None,
                 seed: int = 0) -> None:
        self.source = source
        self.config = config or PointerConfig()
        self.seed = seed

    # -- public API ---------------------------------------------------------

    def move(self, start, target, seed: int | None = None) -> Script:
        """Travel from ``start`` to ``target``; the pointer ends exactly on target."""
        s = self.seed if seed is None else seed
        pts = self.source.path(start, target, s)
        return Script([PointerMove(x, y, t) for t, x, y in self._exact_landing(pts, target)])

    def click(self, start, target, button: str = "left", seed: int | None = None) -> Script:
        return self._click(start, target, button, seed)

    def double_click(self, start, target, seed: int | None = None) -> Script:
        s = self.seed if seed is None else seed
        rng = random.Random(s + 1)
        first = self._click(start, target, "left", s)
        gap = rng.uniform(*self.config.double_gap_s)
        out = Script()
        out += first
        tx, ty = self._exact(target)
        # Second press at the same pixel; the pointer does not re-travel.
        t = first.end + gap
        out.add(PointerMove(tx, ty, t))
        out.add(ButtonDown("left", t))
        out.add(ButtonUp("left", t + rng.uniform(*self.config.hold_s)))
        return out

    def drag(self, start, target, button: str = "left", seed: int | None = None) -> Script:
        """Travel to ``start``-side grab point, press, drag to ``target``, release.

        The drag has two legs: a travel leg to the grab point (``start``), and
        a slower drag leg to ``target`` while the button is held. The caller
        normally passes the current pointer position as ``start`` and the
        grab location separately; see :meth:`drag_from`.
        """
        return self.drag_from(start, start, target, button, seed)

    def drag_from(self, origin, grab, release, button: str = "left",
                  seed: int | None = None) -> Script:
        """Move to ``grab``, press, drag slowly to ``release``, release."""
        s = self.seed if seed is None else seed
        cfg = self.config
        rng = random.Random(s)
        out = Script()
        # Leg 1: travel to the grab point.
        pts = self.source.path(origin, grab, s)
        if not pts:
            return Script()
        out.extend(PointerMove(x, y, t) for t, x, y in self._exact_landing(pts, grab))
        t_press = out.end + cfg.settle_s
        out.add(ButtonDown(button, t_press))
        # Leg 2: slower travel to the release point while held.
        held = self.source.path(grab, release, s + 1)
        if not held:
            out.add(ButtonUp(button, t_press + rng.uniform(*cfg.hold_s)))
            return out
        out.extend(PointerMove(x, y, t_press + t * cfg.drag_speed) for t, x, y in held)
        t_release = out.end + cfg.settle_s
        out.add(ButtonUp(button, t_release))
        return out

    # -- internals ----------------------------------------------------------

    def _click(self, start, target, button: str, seed: int | None) -> Script:
        s = self.seed if seed is None else seed
        cfg = self.config
        rng = random.Random(s)
        pts = self.source.path(start, target, s)
        if not pts:
            return Script()
        out = Script()
        # Path up to (but not including) the final landing, which we shape.
        for t, x, y in self._exact_landing(pts, target)[:-1]:
            out.add(PointerMove(x, y, t))
        t_land = out.end if out.events else 0.0
        tx, ty = self._exact(target)
        # Landing scatter: aim a pixel or two off, then correct onto the target.
        r = cfg.landing_offset_px
        off_x, off_y = rng.randint(-r, r), rng.randint(-r, r)
        if off_x or off_y:
            out.add(PointerMove(tx + off_x, ty + off_y, t_land + cfg.correction_s * 0.5))
            t_land += cfg.correction_s * 0.5
        out.add(PointerMove(tx, ty, t_land + cfg.correction_s))
        t_press = t_land + cfg.correction_s + cfg.settle_s
        out.add(ButtonDown(button, t_press))
        out.add(ButtonUp(button, t_press + rng.uniform(*cfg.hold_s)))
        return out

    def _exact_landing(self, pts, target) -> list[tuple[float, int, int]]:
        """Return ``pts`` with the final sample forced onto the exact target."""
        if not pts:
            return []
        t_last, _, _ = pts[-1]
        return pts[:-1] + [(t_last, *self._exact(target))]

    def _exact(self, target) -> tuple[int, int]:
        return int(round(target[0])), int(round(target[1]))


# Time fields used by profile scaling (see vmctl.humanize.profiles).
TIME_FIELDS = frozenset(['hold_s', 'double_gap_s', 'settle_s', 'correction_s'])
