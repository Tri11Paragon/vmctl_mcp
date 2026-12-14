import pytest

from vmctl.humanize.events import Wheel
from vmctl.humanize.scroll import ScrollConfig, ScrollPlanner


def test_total_notches_is_exact():
    for n in (1, 2, 5, 10, 23, 50):
        s = ScrollPlanner(seed=n).plan(n, "down")
        assert len([e for e in s if isinstance(e, Wheel)]) == n


def test_deterministic_per_seed():
    a = ScrollPlanner(seed=9).plan(12, "up")
    b = ScrollPlanner(seed=9).plan(12, "up")
    assert [e.t for e in a] == [e.t for e in b]


def test_different_seeds_differ():
    a = ScrollPlanner(seed=1).plan(12, "down")
    b = ScrollPlanner(seed=2).plan(12, "down")
    assert [e.t for e in a] != [e.t for e in b]


def test_direction_is_kept():
    s = ScrollPlanner(seed=0).plan(3, "left")
    assert {e.direction for e in s} == {"left"}


def test_invalid_direction_rejected():
    with pytest.raises(ValueError):
        ScrollPlanner().plan(3, "sideways")


def test_zero_amount_is_empty():
    assert len(ScrollPlanner().plan(0, "down")) == 0
    assert len(ScrollPlanner().plan(-3, "down")) == 0


def test_events_are_time_ordered_and_positive():
    s = ScrollPlanner(seed=4).plan(20, "down")
    ts = [e.t for e in s]
    assert ts == sorted(ts)
    assert all(b > a for a, b in zip(ts, ts[1:]))


def test_bursts_have_pauses_between_them():
    # A 20-notch scroll must contain at least one gap noticeably longer than
    # the fastest in-burst interval.
    s = ScrollPlanner(seed=11).plan(20, "down")
    ts = [e.t for e in s]
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    assert max(gaps) > 3 * min(gaps)


def test_invalid_config_rejected():
    with pytest.raises(ValueError):
        ScrollConfig(burst_range=(5, 2))
    with pytest.raises(ValueError):
        ScrollConfig(intra_range=(0.0, 0.1))
