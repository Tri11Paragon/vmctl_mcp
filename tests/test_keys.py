import pytest

from vmctl.humanize.events import KeyDown, KeyUp
from vmctl.humanize.keys import KeyPlanner, normalize_key


@pytest.mark.parametrize("name,qemu", [
    ("ctrl", "ctrl"), ("Control", "ctrl"), ("alt", "alt"), ("super", "meta"),
    ("Return", "ret"), ("enter", "ret"), ("Escape", "esc"), ("PageUp", "pgup"),
    ("a", "a"), ("A", "a"), ("?", "slash"), (" ", "spc"), ("f5", "f5"),
])
def test_normalize_key(name, qemu):
    assert normalize_key(name) == qemu


def test_combo_presses_modifiers_first_and_releases_last():
    s = KeyPlanner(seed=0).combo(["ctrl", "shift", "a"])
    kinds = [(type(e).__name__, e.key) for e in s]
    assert kinds[0] == ("KeyDown", "ctrl")
    assert kinds[1] == ("KeyDown", "shift")
    assert kinds[2] == ("KeyDown", "a")
    assert kinds[3] == ("KeyUp", "a")
    assert kinds[4] == ("KeyUp", "shift")
    assert kinds[5] == ("KeyUp", "ctrl")


def test_combo_is_time_ordered():
    s = KeyPlanner(seed=1).combo(["ctrl", "c"])
    ts = [e.t for e in s]
    assert ts == sorted(ts)


def test_single_modifier_presses_and_releases():
    s = KeyPlanner().combo(["shift"])
    keys = [e.key for e in s]
    assert keys == ["shift", "shift"]
    assert isinstance(s.events[0], KeyDown) and isinstance(s.events[1], KeyUp)


def test_unknown_key_passes_through_lowercase():
    assert normalize_key("SomeKey") == "somekey"
