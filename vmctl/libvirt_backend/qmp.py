"""Pure encoding of input events as QMP `input-send-event` commands.

QEMU's `input-send-event` takes a list of event objects:

    {"execute": "input-send-event",
     "arguments": {"events": [
         {"type": "abs", "data": {"axis": "x", "value": 12345}},
         {"type": "abs", "data": {"axis": "y", "value": 6789}}]}}

    {"type": "btn", "data": {"down": true,  "button": "left"}}
    {"type": "btn", "data": {"down": false, "button": "left"}}

    {"type": "key", "data": {"down": true,  "key": {"type": "qcode", "data": "ctrl"}}}

    {"type": "wheel", "data": {"axis": "y", "value": -1}}   # one notch

This module knows nothing about libvirt. It turns the humanizer's events into
plain dicts so the encoding can be unit-tested without a hypervisor.
"""
from __future__ import annotations

import json
from typing import Iterable

from ..humanize.events import (
    ButtonDown,
    ButtonUp,
    InputEvent,
    KeyDown,
    KeyUp,
    PointerMove,
    Wheel,
)

# The USB tablet's absolute axes run 0..32767.
TABLET_MAX = 32767

_BUTTONS = {"left": "left", "right": "right", "middle": "middle"}

# QEMU wheel: axis "y" is vertical (negative = down / toward the user),
# axis "x" is horizontal (positive = right). Each event is one notch.
_WHEEL = {
    "down": ("y", -1),
    "up": ("y", 1),
    "right": ("x", 1),
    "left": ("x", -1),
}


def px_to_tablet(value: int, extent: int) -> int:
    """Guest pixel coordinate -> tablet axis value (0..TABLET_MAX)."""
    if extent <= 1:
        return 0
    return int(round(value * TABLET_MAX / (extent - 1)))


def abs_event(axis: str, value: int) -> dict:
    return {"type": "abs", "data": {"axis": axis, "value": int(value)}}


def btn_event(button: str, down: bool) -> dict:
    return {"type": "btn", "data": {"down": bool(down), "button": _BUTTONS[button]}}


def key_event(key: str, down: bool) -> dict:
    return {"type": "key",
            "data": {"down": bool(down), "key": {"type": "qcode", "data": key}}}


def wheel_event(direction: str) -> dict:
    axis, sign = _WHEEL[direction]
    return {"type": "wheel", "data": {"axis": axis, "value": sign}}


def encode_event(event: InputEvent, width: int, height: int) -> list[dict]:
    """Encode one humanizer event as zero or more QMP input-send-event objects."""
    if isinstance(event, PointerMove):
        x = min(TABLET_MAX, max(0, px_to_tablet(event.x, width)))
        y = min(TABLET_MAX, max(0, px_to_tablet(event.y, height)))
        return [abs_event("x", x), abs_event("y", y)]
    if isinstance(event, ButtonDown):
        return [btn_event(event.button, True)]
    if isinstance(event, ButtonUp):
        return [btn_event(event.button, False)]
    if isinstance(event, KeyDown):
        return [key_event(event.key, True)]
    if isinstance(event, KeyUp):
        return [key_event(event.key, False)]
    if isinstance(event, Wheel):
        return [wheel_event(event.direction)]
    return []          # Paste and anything else is handled by the emitter.


def encode_command(events: list[dict]) -> str:
    """A complete QMP command (JSON) for a batch of input-send-event objects."""
    return json.dumps({"execute": "input-send-event", "arguments": {"events": events}})


def encode_batch(events: Iterable[InputEvent], width: int, height: int) -> list[dict]:
    """Flatten a run of humanizer events into one QMP events list."""
    out: list[dict] = []
    for e in events:
        out.extend(encode_event(e, width, height))
    return out
