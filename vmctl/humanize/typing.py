"""Typing humanizer: turn a string into timed keystrokes.

Speed model (parameters live in :class:`TypingConfig`):

1. **Per-string target.** The string's overall target speed depends only on
   its length: ``base_wpm`` (80) at zero characters, rising linearly to
   ``max_wpm`` (200) at ``ramp_length`` characters (500), flat above that.

2. **Within-string shape.** The speed a person sustains over one string is not
   constant. People rattle off the first word or two quickly (they already
   know what they are typing), slow to a minimum, then settle into the
   string's target. Modeled as a piecewise curve over character position:

   * fast start: ``start_wpm`` for the first ``start_chars`` characters;
   * dip: linear drop to ``dip_wpm`` at ``dip_at`` characters;
   * recovery: linear climb from ``dip_wpm`` to the string target at
     ``recover_at`` characters, then flat at the target.

   For strings shorter than ``recover_at`` the shape is compressed to fit, so
   a short string still shows fast start -> dip -> climb.

3. **Word-level humanization.** The curve gives a *local* speed. Each word
   then draws its own multiplier from a lognormal distribution around 1.0,
   so some words come out faster and some slower than the trend. Keys inside
   a word draw a second, smaller multiplier.

4. **Inter-key interval.** WPM is converted to a per-key interval with the
   standard 5-characters-per-word convention: ``interval_s = 12 / wpm``
   (60 s / (wpm * 5 chars)). Shifted characters, punctuation and the space
   after a word get slightly longer.

Strings at or above ``paste_chars``, and strings containing characters with
no key mapping, are returned as a single :class:`Paste` event instead of
keystrokes.

Everything is drawn from a seeded ``random.Random``, so the same string and
seed always produce the same keystroke timing.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass

from .events import KeyDown, KeyUp, Paste, Script

# Characters typed slightly slower than plain letters, as people do.
_SLOW_CHARS = set(" \t\n.,;:!?-_()[]{}'\"@#$%&*+=/\\|<>~`^")


@dataclass(frozen=True)
class TypingConfig:
    """Parameters of the typing speed model. Times in seconds, speeds in WPM."""

    base_wpm: float = 80.0          # target for a very short string
    max_wpm: float = 200.0          # target once the string reaches ramp_length
    ramp_length: int = 500          # characters at which the target hits max_wpm
    start_wpm: float = 200.0        # speed of the fast start
    start_chars: int = 15           # length of the fast start (about two words)
    dip_wpm: float = 60.0           # minimum speed after the fast start
    dip_at: int = 25                # character position of the minimum
    recover_at: int = 90            # position where the string target is regained
    word_sigma: float = 0.22        # lognormal spread of per-word speed
    key_sigma: float = 0.10         # extra lognormal spread per key
    min_wpm: float = 20.0           # floor, so slow draws never stall
    paste_chars: int = 500          # at/above this length, paste instead of type
    key_hold_s: float = 0.045       # key down -> key up
    shifted_hold_s: float = 0.060   # hold for shifted characters
    newline_pause_s: tuple[float, float] = (0.18, 0.42)  # pause before a newline

    def target_wpm(self, length: int) -> float:
        """Overall target speed for a string of ``length`` characters."""
        if length <= 0:
            return self.base_wpm
        frac = min(1.0, length / self.ramp_length)
        return self.base_wpm + (self.max_wpm - self.base_wpm) * frac

    def local_wpm(self, position: int, length: int) -> float:
        """Speed curve over character position for a string of ``length``."""
        target = self.target_wpm(length)
        # Compress the shape for short strings so they still get the full arc.
        scale = min(1.0, length / self.recover_at)
        start_end = max(1, round(self.start_chars * scale))
        dip_at = max(start_end + 1, round(self.dip_at * scale))
        recover_at = max(dip_at + 1, round(self.recover_at * scale))
        if position < start_end:
            return self.start_wpm
        if position < dip_at:
            frac = (position - start_end + 1) / (dip_at - start_end)
            return self.start_wpm + (self.dip_wpm - self.start_wpm) * frac
        if position < recover_at:
            frac = (position - dip_at + 1) / (recover_at - dip_at)
            return self.dip_wpm + (target - self.dip_wpm) * frac
        return target


@dataclass(frozen=True)
class KeyPlan:
    """A plan for typing one character: which keys, and for how long."""

    keys: tuple[str, ...]      # QEMU key names, e.g. ("shift", "a")
    hold_s: float


# Character -> QEMU QMP key names. Shifted characters carry their own mapping
# so we never rely on the guest's keyboard layout for shift level.
_CHAR_KEYS: dict[str, tuple[str, ...]] = {
    **{c: (c,) for c in "abcdefghijklmnopqrstuvwxyz"},
    **{c: ("shift", c.lower()) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
    **{c: (c,) for c in "0123456789"},
    " ": ("spc",), "\t": ("tab",), "\n": ("ret",), "\r": ("ret",),
    "-": ("minus",), "=": ("equal",), "[": ("lbracket",), "]": ("rbracket",),
    "\\": ("backslash",), ";": ("semicolon",), "'": ("apostrophe",),
    "`": ("grave_accent",), ",": ("comma",), ".": ("dot",), "/": ("slash",),
    "!": ("shift", "1"), "@": ("shift", "2"), "#": ("shift", "3"),
    "$": ("shift", "4"), "%": ("shift", "5"), "^": ("shift", "6"),
    "&": ("shift", "7"), "*": ("shift", "8"), "(": ("shift", "9"),
    ")": ("shift", "0"), "_": ("shift", "minus"), "+": ("shift", "equal"),
    "{": ("shift", "lbracket"), "}": ("shift", "rbracket"),
    "|": ("shift", "backslash"), ":": ("shift", "semicolon"),
    '"': ("shift", "apostrophe"), "~": ("shift", "grave_accent"),
    "<": ("shift", "comma"), ">": ("shift", "dot"), "?": ("shift", "slash"),
}


def char_to_keys(ch: str) -> tuple[str, ...] | None:
    """QEMU key names for ``ch``, or None if it cannot be typed key-by-key."""
    return _CHAR_KEYS.get(ch)


def _lognormal(rng: random.Random, sigma: float) -> float:
    """Multiplier with median 1.0 and log-standard-deviation ``sigma``."""
    return math.exp(rng.gauss(0.0, sigma))


def interval_from_wpm(wpm: float, cfg: TypingConfig) -> float:
    """Seconds from one keydown to the next at ``wpm`` (5 chars per word).

    The key's hold time is *inside* this interval, not added to it, so the
    realized typing rate matches the configured WPM.
    """
    wpm = max(cfg.min_wpm, wpm)
    return 12.0 / wpm


class TypingPlanner:
    """Plans keystroke timing for strings. Deterministic per (text, seed)."""

    def __init__(self, config: TypingConfig | None = None, seed: int = 0) -> None:
        self.config = config or TypingConfig()
        self.seed = seed

    def plan(self, text: str, seed: int | None = None) -> Script:
        """Plan typing ``text`` as a Script of KeyDown/KeyUp (or one Paste)."""
        cfg = self.config
        rng = random.Random(self.seed if seed is None else seed)
        n = len(text)
        if n == 0:
            return Script()
        if n >= cfg.paste_chars or any(char_to_keys(c) is None for c in text):
            return Script([Paste(text, 0.0)])

        script = Script()
        word_mult = 1.0             # per-word speed multiplier
        t_down = 0.0                # keydown time of the current keystroke
        prev_down: float | None = None
        i = 0
        while i < n:
            ch = text[i]

            # Interval from the previous keydown to this one. The key's own
            # hold, and any shift lead/lag, live *inside* this interval, so
            # the realized keydown-to-keydown rate matches the WPM model.
            wpm = cfg.local_wpm(i, n)
            gap = interval_from_wpm(wpm, cfg) * word_mult
            gap *= _lognormal(rng, cfg.key_sigma)
            if ch in _SLOW_CHARS:
                gap *= 1.12            # punctuation and spaces take a little longer
            if ch in ("\n", "\r"):
                lo, hi = cfg.newline_pause_s
                gap += rng.uniform(lo, hi)
            if prev_down is None:
                t_down = 0.0
            else:
                t_down = prev_down + gap

            keys = char_to_keys(ch)
            assert keys is not None
            shifted = keys[0] == "shift"
            hold_base = cfg.shifted_hold_s if shifted else cfg.key_hold_s
            hold = max(0.012, hold_base * _lognormal(rng, cfg.key_sigma))

            if shifted:
                # shift leads the key by a few ms; the key follows.
                lead = min(0.012, hold * 0.25)
                script.add(KeyDown("shift", t_down))
                key_down = t_down + lead
            else:
                key_down = t_down
            script.add(KeyDown(keys[-1], key_down))
            key_up = key_down + hold
            script.add(KeyUp(keys[-1], key_up))
            if shifted:
                script.add(KeyUp("shift", key_up + 0.006))

            # A word boundary hands the next word a fresh speed draw.
            if ch in (" ", "\t", "\n", "\r"):
                word_mult = _lognormal(rng, cfg.word_sigma)

            prev_down = t_down
            i += 1
        return script


# Time fields used by profile scaling (see vmctl.humanize.profiles).
TIME_FIELDS = frozenset(['key_hold_s', 'shifted_hold_s', 'newline_pause_s'])
