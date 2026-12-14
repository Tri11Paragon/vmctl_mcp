import math
import pytest

from vmctl.humanize.events import ButtonDown, ButtonUp, PointerMove
from vmctl.humanize.pointer import FallbackPath, PointerPlanner, px_to_tablet


def test_px_to_tablet_maps_extremes():
    assert px_to_tablet(0, 1280) == 0
    assert px_to_tablet(1279, 1280) == 32767
    assert px_to_tablet(640, 1280) == 16396      # 640/1279 of the range


def test_fallback_path_ends_on_target():
    pts = FallbackPath().path((0, 0), (300, 200), seed=1)
    assert pts[-1][1:] == (300, 200)


def test_fallback_path_is_curved_not_straight():
    pts = FallbackPath().path((0, 0), (400, 0), seed=2)
    # A straight path would have y == 0 everywhere; the bow lifts it.
    assert any(y != 0 for _, _, y in pts)


def test_fallback_path_is_deterministic():
    a = FallbackPath().path((0, 0), (100, 100), seed=3)
    b = FallbackPath().path((0, 0), (100, 100), seed=3)
    assert a == b


def test_fallback_path_varies_with_seed():
    a = FallbackPath().path((0, 0), (100, 100), seed=3)
    b = FallbackPath().path((0, 0), (100, 100), seed=4)
    assert a != b


def test_move_ends_on_exact_target():
    s = PointerPlanner(FallbackPath(), seed=0).move((10, 10), (250, 130))
    last = s.events[-1]
    assert isinstance(last, PointerMove)
    assert (last.x, last.y) == (250, 130)


def test_click_presses_releases_and_lands_exactly():
    s = PointerPlanner(FallbackPath(), seed=0).click((10, 10), (250, 130))
    downs = [e for e in s if isinstance(e, ButtonDown)]
    ups = [e for e in s if isinstance(e, ButtonUp)]
    assert len(downs) == 1 and len(ups) == 1
    move_before_press = [e for e in s if isinstance(e, PointerMove) and e.t <= downs[0].t]
    assert (move_before_press[-1].x, move_before_press[-1].y) == (250, 130)


def test_click_hold_is_in_range():
    s = PointerPlanner(FallbackPath(), seed=0).click((0, 0), (100, 50))
    down = next(e for e in s if isinstance(e, ButtonDown))
    up = next(e for e in s if isinstance(e, ButtonUp))
    assert 0.06 <= up.t - down.t <= 0.18


def test_double_click_has_two_presses_at_same_pixel():
    s = PointerPlanner(FallbackPath(), seed=0).double_click((0, 0), (100, 50))
    downs = [e for e in s if isinstance(e, ButtonDown)]
    assert len(downs) == 2
    # Second press happens after the first release, with a gap under ~170 ms.
    first_up = [e for e in s if isinstance(e, ButtonUp)][0]
    assert 0.085 <= downs[1].t - first_up.t <= 0.170


def test_double_click_lands_on_target():
    s = PointerPlanner(FallbackPath(), seed=0).double_click((0, 0), (100, 50))
    press_moves = [e for e in s if isinstance(e, PointerMove)]
    assert all((m.x, m.y) == (100, 50) for m in press_moves[-2:])


def test_drag_holds_button_through_travel():
    s = PointerPlanner(FallbackPath(), seed=0).drag_from((0, 0), (100, 100), (300, 200))
    down = next(e for e in s if isinstance(e, ButtonDown))
    up = next(e for e in s if isinstance(e, ButtonUp))
    moves = [e for e in s if isinstance(e, PointerMove)]
    assert down.t < up.t
    assert any(down.t < m.t < up.t for m in moves), "no pointer movement while held"
    assert (moves[-1].x, moves[-1].y) == (300, 200)


def test_events_are_time_ordered():
    s = PointerPlanner(FallbackPath(), seed=2).click((0, 0), (200, 100))
    ts = [e.t for e in s]
    assert ts == sorted(ts)
