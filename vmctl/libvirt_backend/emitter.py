"""Replay a humanizer Script against a VM at the scheduled times.

The planner decided *what* and *when*; the emitter only makes it happen on
time. It walks the script, sleeping until each event's timestamp, and sends
each event (or a batch of same-timestamp events) as one QMP command.

Timing discipline: sleeps are computed against the script's start time, not
chained from "now", so per-call jitter does not accumulate.

Blocking QMP calls run in a thread so the asyncio loop stays responsive.

Paste delivery: there is no agent and no QMP clipboard write, so a Paste
event cannot be delivered as a true paste. The emitter re-types it with
zero timing (every key in as few commands as possible). This is the one
place where "paste" is a synonym for "type fast"; a real clipboard path
would replace ``_deliver_paste``.
"""
from __future__ import annotations

import asyncio
import time
from typing import Iterable

from ..humanize.events import (
    InputEvent,
    Paste,
    PointerMove,
    Script,
)
from ..humanize.typing import char_to_keys
from . import qmp
from .connection import Transport


class Emitter:
    """Sends one VM's input. One instance per VM; the caller serializes access."""

    def __init__(self, transport: Transport, settle_s: float = 0.0) -> None:
        self.transport = transport
        self.settle_s = settle_s
        self.cursor: tuple[int, int] = (0, 0)   # last position we sent

    # -- public ---------------------------------------------------------------

    async def play(self, script: Script) -> float:
        """Replay ``script``. Returns the wall-clock seconds it took."""
        if not script.events:
            return 0.0
        t0 = time.monotonic()
        for t, events in _group_by_time(script.events):
            await self._sleep_until(t0, t)
            pastes = [e for e in events if isinstance(e, Paste)]
            plain = [e for e in events if not isinstance(e, Paste)]
            if plain:
                await self._send(plain)
            for p in pastes:
                await self._deliver_paste(p.text)
        if self.settle_s:
            await asyncio.sleep(self.settle_s)
        return time.monotonic() - t0

    async def screenshot(self) -> bytes:
        return await asyncio.to_thread(self.transport.screenshot)

    # -- internals ------------------------------------------------------------

    async def _sleep_until(self, t0: float, t: float) -> None:
        delay = t0 + t - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    async def _send(self, events: list[InputEvent]) -> None:
        w, h = self.transport.width, self.transport.height
        encoded: list[dict] = []
        for e in events:
            encoded.extend(qmp.encode_event(e, w, h))
            if isinstance(e, PointerMove):
                self.cursor = (e.x, e.y)
        if not encoded:
            return
        await asyncio.to_thread(self.transport.qmp, qmp.encode_command(encoded))

    async def _deliver_paste(self, text: str) -> None:
        """Deliver ``text`` without human timing. v1: re-type at zero delay."""
        keys: list[dict] = []
        for ch in text:
            names = char_to_keys(ch)
            if names is None:
                continue          # unmappable characters are dropped, as documented
            for name in names:
                keys.append(qmp.key_event(name, True))
                keys.append(qmp.key_event(name, False))
        # Send in chunks so one command stays a reasonable size.
        for i in range(0, len(keys), 256):
            await asyncio.to_thread(self.transport.qmp, qmp.encode_command(keys[i:i + 256]))


def _group_by_time(events: Iterable[InputEvent], tol: float = 1e-6) -> list[tuple[float, list[InputEvent]]]:
    """Group consecutive events with (nearly) equal timestamps."""
    groups: list[tuple[float, list[InputEvent]]] = []
    for e in events:
        if groups and abs(groups[-1][0] - e.t) <= tol:
            groups[-1][1].append(e)
        else:
            groups.append((e.t, [e]))
    return groups
