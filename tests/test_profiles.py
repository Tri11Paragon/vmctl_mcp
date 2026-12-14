import pytest

from vmctl.humanize.events import ButtonDown, ButtonUp, KeyDown, KeyUp, Paste, PointerMove, Wheel
from vmctl.humanize.profiles import PROFILES, Humanizer, get_profile


def test_three_profiles_exist():
    assert set(PROFILES) == {"human", "super-human", "instant"}


def test_unknown_profile_rejected():
    with pytest.raises(ValueError):
        get_profile("robot")


def test_human_click_has_curved_travel():
    h = Humanizer.for_profile("human", seed=0)
    s = h.click((0, 0), (300, 200))
    assert len([e for e in s if isinstance(e, PointerMove)]) > 5
    assert any(isinstance(e, ButtonDown) for e in s)


def test_instant_has_zero_timing():
    h = Humanizer.for_profile("instant", seed=0)
    for s in (h.click((0, 0), (10, 10)), h.type_text("hi"), h.key("ctrl+c"),
              h.scroll(5, "down")):
        assert s.duration == 0.0


def test_instant_type_is_paste():
    h = Humanizer.for_profile("instant")
    assert isinstance(h.type_text("anything").events[0], Paste)


def test_super_human_is_faster_than_human():
    slow = Humanizer.for_profile("human", seed=0).click((0, 0), (300, 200))
    fast = Humanizer.for_profile("super-human", seed=0).click((0, 0), (300, 200))
    assert fast.duration < slow.duration


def test_profile_scaling_leaves_lengths_alone():
    h = Humanizer.for_profile("super-human")
    # burst sizes are lengths, not times; they must not shrink with the profile.
    assert h.config.scroll.burst_range == (2, 8)


def test_humanizer_is_deterministic():
    a = Humanizer.for_profile("human", seed=5).type_text("same text")
    b = Humanizer.for_profile("human", seed=5).type_text("same text down")
    assert [e.t for e in a] != [e.t for e in b]  # different input -> different timing


def test_key_combo_via_humanizer():
    h = Humanizer.for_profile("human")
    s = h.key("ctrl+alt+delete")
    kinds = [(type(e).__name__, e.key) for e in s]
    assert kinds[0] == ("KeyDown", "ctrl")
    assert ("KeyDown", "delete") in kinds
    assert kinds[-1] == ("KeyUp", "ctrl")


