"""The event script: what a humanized action becomes before it reaches a VM.

The planner turns an action (click, type, scroll...) into a :class:`Script`: a
time-ordered list of :class:`InputEvent` objects, each with an offset in
seconds from the start of the action. The emitter replays that script against
a VM at the scheduled times. Nothing in this module touches I/O, so scripts
can be inspected and unit-tested without a VM.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Union

# Pointer coordinates are in guest screen pixels (the coordinate system of the
# screenshot the model saw). Conversion to the 0-32767 absolute axis range that
# QEMU's USB tablet uses happens in the emitter, which knows the display size.

InputButton = Literal["left", "right", "middle"]
WheelDirection = Literal["up", "down", "left", "right"]


@dataclass(frozen=True)
class PointerMove:
    """Absolute pointer move to a guest pixel at a given time."""

    x: int
    y: int
    t: float


@dataclass(frozen=True)
class ButtonDown:
    button: InputButton
    t: float


@dataclass(frozen=True)
class ButtonUp:
    button: InputButton
    t: float


@dataclass(frozen=True)
class KeyDown:
    key: str
    t: float


@dataclass(frozen=True)
class KeyUp:
    key: str
    t: float


@dataclass(frozen=True)
class Wheel:
    """One wheel notch (one click of the scroll wheel) in a direction."""

    direction: WheelDirection
    t: float


@dataclass(frozen=True)
class Paste:
    """Text delivered as one unit, with no keystroke timing.

    Used for strings at or above the typing planner's paste threshold, or for
    characters that have no key mapping. How it actually reaches the guest is
    the emitter's business (see vmctl.libvirt_backend.paste).
    """

    text: str
    t: float


InputEvent = Union[PointerMove, ButtonDown, ButtonUp, KeyDown, KeyUp, Wheel, Paste]


@dataclass
class Script:
    """A timed sequence of input events for one action.

    ``events`` is kept in generation order, which is already time-ordered by
    construction (each planner walks forward in time). ``sort()`` is available
    for combining scripts; it is stable, so events with equal times keep
    their generation order and "press then release at the same timestamp"
    never reorders.
    """

    events: list[InputEvent] = field(default_factory=list)

    def add(self, event: InputEvent) -> None:
        self.events.append(event)

    def extend(self, events) -> None:
        self.events.extend(events)

    def sort(self) -> "Script":
        self.events.sort(key=lambda e: e.t)
        return self

    @property
    def duration(self) -> float:
        """Time from the first event to the last, in seconds."""
        if not self.events:
            return 0.0
        ts = [e.t for e in self.events]
        return max(ts) - min(ts)

    @property
    def end(self) -> float:
        """Timestamp of the last event (scripts start at or near 0)."""
        if not self.events:
            return 0.0
        return max(e.t for e in self.events)

    def shifted(self, offset: float) -> "Script":
        """A copy with every event moved ``offset`` seconds later."""
        out = Script()
        for e in self.events:
            out.add(_with_t(e, e.t + offset))
        return out

    def __iadd__(self, other: "Script") -> "Script":
        self.events.extend(other.events)
        return self

    def __add__(self, other: "Script") -> "Script":
        out = Script()
        out += self
        out += other
        return out

    def __iter__(self):
        return iter(self.events)

    def __len__(self) -> int:
        return len(self.events)

    def counts(self) -> dict[str, int]:
        """Tally by event kind; handy in tests and debug output."""
        out: dict[str, int] = {}
        for e in self.events:
            out[type(e).__name__] = out.get(type(e).__name__, 0) + 1
        return out


def _with_t(event: InputEvent, t: float) -> InputEvent:
    data = dict(event.__dict__)
    data["t"] = t
    return type(event)(**data)
