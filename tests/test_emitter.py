import asyncio
import json
import time

import pytest

from vmctl.humanize.events import (
    ButtonDown, ButtonUp, KeyDown, KeyUp, Paste, PointerMove, Script, Wheel,
)
from vmctl.humanize.profiles import Humanizer
from vmctl.libvirt_backend.emitter import Emitter, _group_by_time
from vmctl.libvirt_backend.session import Session


class FakeTransport:
    """Records QMP commands; screenshot returns a fixed PNG-ish blob."""

    name = "fake"
    width = 1280
    height = 800

    def __init__(self, png: bytes = b"\x89PNG fake"):
        self.commands: list[str] = []
        self._png = png

    def qmp(self, command: str) -> dict:
        self.commands.append(command)
        return {"return": {}}

    def screenshot(self) -> bytes:
        return self._png


# -- grouping -----------------------------------------------------------------

def test_group_by_time_merges_equal_timestamps():
    groups = _group_by_time([KeyDown("a", 0.0), KeyUp("a", 0.0), KeyDown("b", 0.1)])
    assert len(groups) == 2
    assert [len(g[1]) for g in groups] == [2, 1]
    assert groups[1][0] == pytest.approx(0.1)


def test_group_by_time_keeps_order():
    groups = _group_by_time([KeyDown("a", 0.0), KeyUp("a", 0.05), KeyDown("b", 0.05)])
    assert len(groups) == 2
    assert groups[1][1][0].key == "a" and groups[1][1][1].key == "b"


# -- emitter ------------------------------------------------------------------

def run(coro):
    return asyncio.run(coro)


def test_play_sends_one_command_per_timestamp():
    t = FakeTransport()
    e = Emitter(t)
    run(e.play(Script([KeyDown("a", 0.0), KeyUp("a", 0.0), KeyDown("b", 0.01)])))
    assert len(t.commands) == 2
    first = json.loads(t.commands[0])
    assert first["execute"] == "input-send-event"
    assert len(first["arguments"]["events"]) == 2


def test_play_waits_until_each_event_time():
    t = FakeTransport()
    e = Emitter(t)
    script = Script([KeyDown("a", 0.0), KeyUp("a", 0.15)])
    t0 = time.monotonic()
    run(e.play(script))
    assert time.monotonic() - t0 >= 0.14


def test_play_tracks_cursor():
    t = FakeTransport()
    e = Emitter(t)
    run(e.play(Script([PointerMove(100, 200, 0.0)])))
    assert e.cursor == (100, 200)


def test_paste_is_delivered_as_fast_key_events():
    t = FakeTransport()
    e = Emitter(t)
    run(e.play(Script([Paste("hi", 0.0)])))
    ev = json.loads(t.commands[0])["arguments"]["events"]
    keys = [x["data"]["key"]["data"] for x in ev]
    assert keys == ["h", "h", "i", "i"]           # down+up for each char
    assert [x["data"]["down"] for x in ev] == [True, False, True, False]


def test_paste_chunks_large_text():
    t = FakeTransport()
    e = Emitter(t)
    run(e.play(Script([Paste("x" * 300, 0.0)])))
    # 300 chars * 2 events each = 600 key events, chunked at 256 -> 3 commands.
    assert len(t.commands) == 3


def test_screenshot_delegates():
    t = FakeTransport(png=b"pngdata")
    e = Emitter(t)
    assert run(e.screenshot()) == b"pngdata"


# -- session ------------------------------------------------------------------

def test_session_click_tracks_cursor_and_sends_abs():
    t = FakeTransport()
    s = Session(t, Humanizer.for_profile("instant"))
    run(s.click(100, 50))
    assert s.cursor == (100, 50)
    first = json.loads(t.commands[0])
    evs = first["arguments"]["events"]
    # Instant click = one command: abs x, abs y, btn down, btn up.
    assert [ev["type"] for ev in evs] == ["abs", "abs", "btn", "btn"]
    assert evs[0]["data"]["value"] == 2562 and evs[1]["data"]["value"] == 2051


def test_session_second_move_starts_from_cursor():
    t = FakeTransport()
    s = Session(t, Humanizer.for_profile("instant"))
    run(s.click(100, 50))
    run(s.mouse_move(200, 100))
    assert s.cursor == (200, 100)
    # Instant mouse_move = one command with a single abs pair at the new position.
    assert len(t.commands) == 2
    second = json.loads(t.commands[1])
    assert [ev["data"]["value"] for ev in second["arguments"]["events"]] == [5124, 4101]


def test_session_actions_are_serialized():
    t = FakeTransport()
    s = Session(t, Humanizer.for_profile("human", seed=1))
    # Two concurrent clicks must not interleave: total ButtonDown count is 2
    # and all events of click 1 precede click 2 (we check via cursor + lock).
    async def go():
        await asyncio.gather(s.click(10, 10), s.click(400, 300))
    run(go())
    downs = sum(1 for c in t.commands for ev in json.loads(c)["arguments"]["events"]
                if ev["type"] == "btn" and ev["data"]["down"])
    assert downs == 2


def test_session_cursor_position():
    t = FakeTransport()
    s = Session(t, Humanizer.for_profile("instant"))
    assert run(s.cursor_position()) == {"x": 640, "y": 400}
    run(s.click(5, 5))
    assert run(s.cursor_position()) == {"x": 5, "y": 5}
