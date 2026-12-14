"""Speed profiles and the Humanizer facade.

A profile is a single number (a time scale) plus the typing speed cap. Every
timing range in every planner is multiplied by the scale, so ``human`` is the
authored behaviour, ``super-human`` is the same shapes about 3x faster, and
``instant`` skips timing entirely (one event per action, zero delay).

Profiles are the *valve*: the server picks one at startup and the OWUI tool
can override it per call if the server allows.
"""
from __future__ import annotations

import dataclasses
import random
from dataclasses import dataclass
from typing import Optional

from . import keys as keys_mod
from . import pointer as pointer_mod
from . import scroll as scroll_mod
from . import typing as typing_mod
from .events import (
    ButtonDown,
    ButtonUp,
    InputEvent,
    KeyDown,
    KeyUp,
    Paste,
    PointerMove,
    Script,
    Wheel,
)


@dataclass(frozen=True)
class Profile:
    """A named timing scale."""

    name: str
    scale: float                 # multiplier applied to every timing range
    max_wpm: float               # typing cap for this profile
    description: str = ""

    def scaled(self, lo_hi: tuple[float, float]) -> tuple[float, float]:
        return (lo_hi[0] * self.scale, lo_hi[1] * self.scale)


PROFILES: dict[str, Profile] = {
    "human": Profile(
        "human", 1.0, 200.0,
        "Authored timing: curved pointer travel, typed keys with word rhythm, bursty scrolling.",
    ),
    "super-human": Profile(
        "super-human", 0.33, 400.0,
        "Same shapes as human, about 3x faster. For impatient debugging.",
    ),
    "instant": Profile(
        "instant", 0.0, 0.0,
        "No timing at all: one event per action. For tests and CI.",
    ),
}


def get_profile(name: str) -> Profile:
    try:
        return PROFILES[name]
    except KeyError:
        raise ValueError(
            f"unknown profile {name!r}; expected one of {sorted(PROFILES)}"
        ) from None


# Which fields of each config are *time* (seconds). Only these are scaled by
# a profile; lengths, WPM, sigmas and shape factors are dimensionless.
_TIME_FIELDS = {
    typing_mod.TypingConfig: typing_mod.TIME_FIELDS,
    scroll_mod.ScrollConfig: scroll_mod.TIME_FIELDS,
    pointer_mod.PointerConfig: pointer_mod.TIME_FIELDS,
    keys_mod.KeyConfig: keys_mod.TIME_FIELDS,
}


def _scaled_config(cfg, scale: float):
    """Multiply every declared time field in a frozen config dataclass."""
    if scale == 1.0:
        return cfg
    names = _TIME_FIELDS.get(type(cfg), frozenset())
    changes = {}
    for name in names:
        v = getattr(cfg, name)
        if isinstance(v, tuple):
            changes[name] = tuple(x * scale for x in v)
        else:
            changes[name] = v * scale
    return dataclasses.replace(cfg, **changes)


@dataclass(frozen=True)
class HumanizerConfig:
    """Everything the Humanizer needs, already resolved for a profile."""

    profile: Profile
    typing: typing_mod.TypingConfig
    scroll: scroll_mod.ScrollConfig
    pointer: pointer_mod.PointerConfig
    key: keys_mod.KeyConfig
    path_source: Optional[pointer_mod.PathSource] = None


class Humanizer:
    """One object with a method per action. Pure: returns Scripts, does no I/O.

    Seeded and deterministic: the same action and seed produce the same
    script, so tests are reproducible and a session can be replayed.
    """

    def __init__(self, config: HumanizerConfig, seed: int = 0) -> None:
        self.config = config
        self.seed = seed
        scale = config.profile.scale
        self._typing = typing_mod.TypingPlanner(
            dataclasses.replace(config.typing, max_wpm=config.profile.max_wpm), seed
        )
        self._scroll = scroll_mod.ScrollPlanner(config.scroll, seed)
        self._keys = keys_mod.KeyPlanner(config.key, seed)
        source = config.path_source or pointer_mod.FallbackPath()
        self._pointer = pointer_mod.PointerPlanner(source, config.pointer, seed)
        self._scale = scale

    # -- factory ------------------------------------------------------------

    @classmethod
    def for_profile(cls, name: str, seed: int = 0,
                    path_source: Optional[pointer_mod.PathSource] = None,
                    path_fallback: Optional[pointer_mod.FallbackConfig] = None,
                    ) -> "Humanizer":
        profile = get_profile(name)
        scale = profile.scale
        # The instant profile bypasses the planners (see the action methods),
        # so give it the unscaled configs rather than zero-length time ranges.
        if profile.name == "instant":
            scale = 1.0
        typing_cfg = dataclasses.replace(
            typing_mod.TypingConfig(), max_wpm=profile.max_wpm
        )
        if scale != 1.0:
            typing_cfg = _scaled_config(typing_cfg, scale)
        scroll_cfg = _scaled_config(scroll_mod.ScrollConfig(), scale) if scale != 1.0 else scroll_mod.ScrollConfig()
        pointer_cfg = _scaled_config(pointer_mod.PointerConfig(), scale) if scale != 1.0 else pointer_mod.PointerConfig()
        key_cfg = _scaled_config(keys_mod.KeyConfig(), scale) if scale != 1.0 else keys_mod.KeyConfig()
        return cls(
            HumanizerConfig(
                profile=profile,
                typing=typing_cfg,
                scroll=scroll_cfg,
                pointer=pointer_cfg,
                key=key_cfg,
                path_source=path_source,
            ),
            seed,
        )

    # -- actions -----------------------------------------------------------

    def mouse_move(self, start, target, seed: int | None = None) -> Script:
        if self.config.profile.name == "instant":
            x, y = int(round(target[0])), int(round(target[1]))
            return Script([PointerMove(x, y, 0.0)])
        return self._pointer.move(start, target, self._s(seed))

    def click(self, start, target, button: str = "left", seed: int | None = None) -> Script:
        if self.config.profile.name == "instant":
            return _instant_click(target, button)
        return self._pointer.click(start, target, button, self._s(seed))

    def double_click(self, start, target, seed: int | None = None) -> Script:
        if self.config.profile.name == "instant":
            return _instant_click(target, "left", times=2)
        return self._pointer.double_click(start, target, self._s(seed))

    def click_drag(self, origin, grab, release, button: str = "left",
                   seed: int | None = None) -> Script:
        if self.config.profile.name == "instant":
            s = Script([
                PointerMove(int(grab[0]), int(grab[1]), 0.0),
                ButtonDown(button, 0.0),
                PointerMove(int(release[0]), int(release[1]), 0.0),
                ButtonUp(button, 0.0),
            ])
            return s
        return self._pointer.drag_from(origin, grab, release, button, self._s(seed))

    def type_text(self, text: str, seed: int | None = None) -> Script:
        if self.config.profile.name == "instant":
            return Script([Paste(text, 0.0)])
        return self._typing.plan(text, self._s(seed))

    def key(self, combo: str | list[str], seed: int | None = None) -> Script:
        parts = _split_combo(combo)
        if self.config.profile.name == "instant":
            return _instant_key(parts)
        return self._keys.combo(parts, self._s(seed))

    def scroll(self, amount: int, direction: str, seed: int | None = None) -> Script:
        if self.config.profile.name == "instant":
            return Script([Wheel(direction, 0.0) for _ in range(abs(int(amount)))])
        return self._scroll.plan(abs(int(amount)), direction, self._s(seed))

    # -- helpers -----------------------------------------------------------

    def _s(self, seed: int | None) -> int:
        return self.seed if seed is None else seed


# ---------------------------------------------------------------------------
# Instant profile helpers
# ---------------------------------------------------------------------------

def _instant_click(target, button: str, times: int = 1) -> Script:
    x, y = int(round(target[0])), int(round(target[1]))
    s = Script([PointerMove(x, y, 0.0)])
    for _ in range(times):
        s.add(ButtonDown(button, 0.0))
        s.add(ButtonUp(button, 0.0))
    return s


def _instant_key(parts: list[str]) -> Script:
    s = Script()
    qnames = [keys_mod.normalize_key(k) for k in parts]
    mods = [k for k in qnames if k in keys_mod._MODS]
    main = [k for k in qnames if k not in keys_mod._MODS]
    for m in mods:
        s.add(KeyDown(m, 0.0))
    for k in main:
        s.add(KeyDown(k, 0.0))
        s.add(KeyUp(k, 0.0))
    for m in reversed(mods):
        s.add(KeyUp(m, 0.0))
    return s


def _split_combo(combo: str | list[str]) -> list[str]:
    """Split "ctrl+alt+delete" or ["ctrl", "c"] into tokens."""
    if isinstance(combo, (list, tuple)):
        return [str(k).strip() for k in combo if str(k).strip()]
    out: list[str] = []
    for token in str(combo).split("+"):
        token = token.strip()
        if token:
            out.append(token)
    return out
