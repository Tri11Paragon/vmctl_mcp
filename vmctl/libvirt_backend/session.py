"""Per-VM session: cursor tracking, serialization, and the action vocabulary.

A Session owns everything that is specific to one VM: its transport, emitter,
humanizer and the last known pointer position. Actions are serialized with an
asyncio lock so two tool calls can never interleave keystrokes on one guest.

The cursor: pointer paths start from where the previous action left the
pointer, which we track ourselves (QMP has no "where is the cursor" query
that works for absolute devices). A fresh session assumes the center of the
screen; the first move corrects that in one curve.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from ..humanize.events import Script
from ..humanize.profiles import Humanizer
from ..humanize import pointer as pointer_mod
from .connection import Transport, VMError
from .emitter import Emitter


class Session:
    """One VM's state and actions. Use one ``action`` call at a time."""

    def __init__(self, transport: Transport, humanizer: Humanizer,
                 settle_s: float = 0.0) -> None:
        self.transport = transport
        self.humanizer = humanizer
        self.emitter = Emitter(transport, settle_s=settle_s)
        self.lock = asyncio.Lock()
        self.cursor = (transport.width // 2, transport.height // 2)
        self._counter = 0

    # -- actions -------------------------------------------------------------

    async def screenshot(self) -> bytes:
        async with self.lock:
            return await self.emitter.screenshot()

    async def mouse_move(self, x: int, y: int) -> dict:
        script = self.humanizer.mouse_move(self.cursor, (x, y), seed=self._seed())
        return await self._run(script, cursor=(x, y))

    async def click(self, x: int, y: int, button: str = "left") -> dict:
        script = self.humanizer.click(self.cursor, (x, y), button=button, seed=self._seed())
        return await self._run(script, cursor=(x, y))

    async def double_click(self, x: int, y: int) -> dict:
        script = self.humanizer.double_click(self.cursor, (x, y), seed=self._seed())
        return await self._run(script, cursor=(x, y))

    async def left_click_drag(self, x1: int, y1: int, x2: int, y2: int) -> dict:
        script = self.humanizer.click_drag(self.cursor, (x1, y1), (x2, y2), seed=self._seed())
        return await self._run(script, cursor=(x2, y2))

    async def type_text(self, text: str) -> dict:
        script = self.humanizer.type_text(text, seed=self._seed())
        return await self._run(script)

    async def key(self, combo: str) -> dict:
        script = self.humanizer.key(combo, seed=self._seed())
        return await self._run(script)

    async def scroll(self, amount: int, direction: str) -> dict:
        script = self.humanizer.scroll(amount, direction, seed=self._seed())
        return await self._run(script)

    async def cursor_position(self) -> dict:
        return {"x": self.cursor[0], "y": self.cursor[1]}

    # -- internals -----------------------------------------------------------

    def _seed(self) -> int:
        self._counter += 1
        return (id(self) & 0xFFFF) * 1_000_003 + self._counter

    async def _run(self, script: Script, cursor: Optional[tuple[int, int]] = None) -> dict:
        async with self.lock:
            took = await self.emitter.play(script)
            if cursor is not None:
                self.cursor = cursor
            return {"events": len(script), "seconds": round(took, 3)}
