"""Key combo humanizer: "ctrl+c", "alt+tab", "Return" -> timed key events.

Modifiers are pressed before the main key and released after it, each as its
own event, with a small human-ish lead/lag. The main key gets a hold time like
typing. Nothing here touches I/O.
"""
from __future__ import annotations

import random
from dataclasses import dataclass

from .events import KeyDown, KeyUp, Script

# Modifier names we recognize in combos, mapped to QEMU QMP key names.
MODIFIERS: dict[str, str] = {
    "ctrl": "ctrl", "control": "ctrl", "ctrl_l": "ctrl", "leftctrl": "ctrl",
    "alt": "alt", "alt_l": "alt", "leftalt": "alt", "option": "alt", "meta": "meta",
    "super": "meta", "cmd": "meta", "win": "meta", "meta_l": "meta", "leftmeta": "meta",
    "shift": "shift", "shift_l": "shift", "leftshift": "shift",
    "altgr": "altgr", "alt_r": "altgr", "rightalt": "altgr",
}
_MODS = ("ctrl", "alt", "shift", "meta", "altgr")

# Non-printing keys, by the names models tend to use.
_NAMED: dict[str, str] = {
    "enter": "ret", "return": "ret", "ret": "ret",
    "escape": "esc", "esc": "esc",
    "tab": "tab", "space": "spc", "spc": "spc", "backspace": "backspace",
    "delete": "delete", "del": "delete", "insert": "insert", "ins": "insert",
    "home": "home", "end": "end", "pageup": "pgup", "pgup": "pgup",
    "pagedown": "pgdn", "pgdn": "pgdn", "page_up": "pgup", "page_down": "pgdn",
    "up": "up", "down": "down", "left": "left", "right": "right",
    "printscreen": "sysrq", "prtsc": "sysrq", "sysrq": "sysrq",
    "capslock": "caps_lock", "caps_lock": "caps_lock",
    "numlock": "num_lock", "num_lock": "num_lock",
    "scrolllock": "scroll_lock", "scroll_lock": "scroll_lock",
    "f1": "f1", "f2": "f2", "f3": "f3", "f4": "f4", "f5": "f5", "f6": "f6",
    "f7": "f7", "f8": "f8", "f9": "f9", "f10": "f10", "f11": "f11", "f12": "f12",
    "f13": "f13", "f14": "f14", "f15": "f15", "f16": "f16",
}


def normalize_key(name: str) -> str:
    """Map a model-friendly key name to a QEMU QMP key name.

    Single characters go through the typing module's table so "a" and "A"
    (-> shift+a) are consistent. Unknown names pass through lowercased, which
    is right for the many QEMU names that are already plain words.
    """
    from .typing import char_to_keys

    n = name.strip() if name.strip() else name
    if len(n) == 1:
        keys = char_to_keys(n)
        if keys is None:
            raise ValueError(f"cannot type character {n!r}")
        return keys[-1]
    low = n.lower()
    if low in MODIFIERS:
        return MODIFIERS[low]
    if low in _NAMED:
        return _NAMED[low]
    return low


@dataclass(frozen=True)
class KeyConfig:
    """Timing for key combos. Times in seconds."""

    mod_lead_s: tuple[float, float] = (0.020, 0.060)   # modifier down -> key down
    key_hold_s: tuple[float, float] = (0.040, 0.090)
    mod_lag_s: tuple[float, float] = (0.015, 0.050)    # key up -> modifier up
    inter_key_s: tuple[float, float] = (0.060, 0.140)  # between sequential keys


def _u(rng: random.Random, lo_hi: tuple[float, float]) -> float:
    return rng.uniform(*lo_hi)


class KeyPlanner:
    """Plans key combos and key sequences. Deterministic per (keys, seed)."""

    def __init__(self, config: KeyConfig | None = None, seed: int = 0) -> None:
        self.config = config or KeyConfig()
        self.seed = seed

    def combo(self, keys: list[str], seed: int | None = None) -> Script:
        """Press ``keys`` together: modifiers first, main key, release in reverse.

        ``keys`` is the already-split token list, e.g. ``["ctrl", "c"]``.
        """
        s = self.seed if seed is None else seed
        cfg = self.config
        rng = random.Random(s)
        if not keys:
            return Script()
        qnames = [normalize_key(k) for k in keys]
        mods = [k for k in qnames if k in _MODS]
        main = [k for k in qnames if k not in _MODS]
        if not main:
            # Only modifiers: press and release them as a sequence.
            return self.sequence(qnames, seed)
        script = Script()
        t = 0.0
        for m in mods:
            script.add(KeyDown(m, t))
            t += _u(rng, cfg.mod_lead_s)
        for k in main:
            script.add(KeyDown(k, t))
            t += _u(rng, cfg.key_hold_s)
            script.add(KeyUp(k, t))
            t += _u(rng, cfg.mod_lag_s)
        for m in reversed(mods):
            script.add(KeyUp(m, t))
            t += _u(rng, cfg.mod_lag_s)
        return script

    def sequence(self, keys: list[str], seed: int | None = None) -> Script:
        """Press ``keys`` one after another (no modifiers held)."""
        s = self.seed if seed is None else seed
        cfg = self.config
        rng = random.Random(s)
        script = Script()
        t = 0.0
        for k in keys:
            script.add(KeyDown(k, t))
            t += _u(rng, cfg.key_hold_s)
            script.add(KeyUp(k, t))
            t += _u(rng, cfg.inter_key_s)
        return script


# Time fields used by profile scaling (see vmctl.humanize.profiles).
TIME_FIELDS = frozenset(['mod_lead_s', 'key_hold_s', 'mod_lag_s', 'inter_key_s'])
