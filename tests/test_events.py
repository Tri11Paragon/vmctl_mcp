import pytest

from vmctl.humanize.events import (
    ButtonDown, ButtonUp, KeyDown, KeyUp, Paste, PointerMove, Script, Wheel,
)


def test_script_duration_and_end():
    s = Script([PointerMove(1, 2, 0.1), ButtonDown("left", 0.5), ButtonUp("left", 0.6)])
    assert s.duration == pytest.approx(0.5)
    assert s.end == pytest.approx(0.6)


def test_shifted_moves_every_event():
    s = Script([KeyDown("a", 0.0), KeyUp("a", 0.05)])
    sh = s.shifted(1.0)
    assert [e.t for e in sh] == [1.0, 1.05]
    assert [e.t for e in s] == [0.0, 0.05]      # original untouched


def test_counts_tallies_kinds():
    s = Script([KeyDown("a", 0), KeyUp("a", 1), KeyDown("b", 2), Wheel("up", 3)])
    assert s.counts() == {"KeyDown": 2, "KeyUp": 1, "Wheel": 1}


def test_sort_is_stable_for_equal_times():
    s = Script([KeyDown("a", 0.0), KeyUp("a", 0.0), KeyDown("b", 0.0)])
    s.sort()
    assert [type(e).__name__ for e in s] == ["KeyDown", "KeyUp", "KeyDown"]


def test_paste_is_an_event():
    assert Paste("hi", 0.0).text == "hi"
