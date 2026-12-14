import statistics
import pytest

from vmctl.humanize.events import KeyDown, KeyUp, Paste
from vmctl.humanize.typing import TypingConfig, TypingPlanner, char_to_keys


# -- config curve -------------------------------------------------------------

def test_target_wpm_ramps_with_length_and_caps():
    cfg = TypingConfig()
    assert cfg.target_wpm(0) == pytest.approx(80.0)
    assert cfg.target_wpm(250) == pytest.approx(140.0)      # midpoint
    assert cfg.target_wpm(500) == pytest.approx(200.0)
    assert cfg.target_wpm(2000) == pytest.approx(200.0)     # flat above ramp


def test_local_curve_has_fast_start_dip_and_recovery():
    cfg = TypingConfig()
    n = 500
    assert cfg.local_wpm(0, n) == pytest.approx(cfg.start_wpm)         # fast start
    assert cfg.local_wpm(cfg.start_chars - 1, n) == pytest.approx(cfg.start_wpm)
    # Somewhere between start and recover the curve dips below base.
    dip_value = min(cfg.local_wpm(p, n) for p in range(cfg.start_chars, cfg.recover_at))
    assert dip_value < cfg.base_wpm
    # And it recovers to the target afterwards.
    assert cfg.local_wpm(cfg.recover_at, n) == pytest.approx(cfg.target_wpm(n))
    assert cfg.local_wpm(400, n) == pytest.approx(cfg.target_wpm(n))


def test_short_string_curve_is_compressed_but_keeps_shape():
    cfg = TypingConfig()
    n = 30
    assert cfg.local_wpm(0, n) == pytest.approx(cfg.start_wpm)
    mid = min(cfg.local_wpm(p, n) for p in range(0, n))
    assert mid < cfg.base_wpm
    assert cfg.local_wpm(n - 1, n) > mid


# -- planner ------------------------------------------------------------------

def _durations(script):
    downs = [e for e in script if isinstance(e, KeyDown)]
    return [b.t - a.t for a, b in zip(downs, downs[1:])]


def test_deterministic_per_seed():
    p = TypingPlanner(seed=42)
    a = p.plan("the quick brown fox")
    b = p.plan("the quick brown fox")
    assert [(type(e).__name__, e.t) for e in a] == [(type(e).__name__, e.t) for e in b]


def test_different_seeds_differ():
    a = TypingPlanner(seed=1).plan("deterministic things")
    b = TypingPlanner(seed=2).plan("deterministic things")
    assert [e.t for e in a] != [e.t for e in b]


def test_paste_at_threshold():
    cfg = TypingConfig(paste_chars=10)
    p = TypingPlanner(cfg, seed=0)
    assert isinstance(p.plan("x" * 10).events[0], Paste)
    assert not any(isinstance(e, Paste) for e in p.plan("x" * 9))


def test_paste_for_untypeable_characters():
    p = TypingPlanner(seed=0)
    s = p.plan("héllo")     # é has no key mapping
    assert len(s) == 1 and isinstance(s.events[0], Paste)


def test_every_key_is_released():
    s = TypingPlanner(seed=3).plan("Hello, World! 123")
    held = []
    for e in s:
        if isinstance(e, KeyDown):
            held.append(e.key)
        elif isinstance(e, KeyUp):
            assert held and held[-1] == e.key, "release without matching press"
            held.pop()
    assert held == []


def test_shift_wraps_shifted_characters():
    s = TypingPlanner(seed=0).plan("Ab")
    kinds = [(type(e).__name__, e.key) for e in s]
    assert ("KeyDown", "shift") in kinds
    assert ("KeyUp", "shift") in kinds
    assert ("KeyDown", "a") in kinds and ("KeyDown", "b") in kinds


def test_events_are_time_ordered():
    s = TypingPlanner(seed=5).plan("time ordered events please")
    ts = [e.t for e in s]
    assert ts == sorted(ts)


def test_fast_start_is_faster_than_dip():
    # Average inter-key interval over the first ~10 keys vs. the dip region.
    s = TypingPlanner(seed=7).plan("the quick brown fox jumps over the lazy dog " * 4)
    gaps = _durations(s)
    first = statistics.mean(gaps[:10])
    dip = statistics.mean(gaps[18:30])
    assert first < dip


def test_long_string_types_faster_than_short_on_average():
    short = TypingPlanner(seed=7).plan("hi there")
    long_ = TypingPlanner(seed=7).plan("the quick brown fox jumps over the lazy dog " * 8)
    short_rate = len(short) / short.duration if short.duration else 0
    long_rate = len(long_) / long_.duration if long_.duration else 0
    assert long_rate > short_rate


# -- key mapping --------------------------------------------------------------

@pytest.mark.parametrize("ch,keys", [
    ("a", ("a",)), ("A", ("shift", "a")), ("5", ("5",)), (" ", ("spc",)),
    ("?", ("shift", "slash")), ("_", ("shift", "minus")), ("\n", ("ret",)),
])
def test_char_to_keys(ch, keys):
    assert char_to_keys(ch) == keys


def test_untypeable_char_returns_none():
    assert char_to_keys("é") is None
    assert char_to_keys("🙂") is None


# -- calibration ---------------------------------------------------------------

def _realized_wpm(text, seed):
    s = TypingPlanner(seed=seed).plan(text)
    downs = [e.t for e in s if isinstance(e, KeyDown) and e.key != "shift"]
    secs = downs[-1] - downs[0]
    return ((len(downs) - 1) / 5) / secs * 60 if secs > 0 else 0.0


def test_realized_wpm_tracks_target_within_20_percent():
    """Realized keydown-to-keydown WPM must land near the configured target.

    The hold time used to be added on top of the inter-key interval, which
    made every string type ~35% slower than its target WPM. The hold now
    lives inside the interval. The remaining gap is the within-string dip,
    which is intentional and amortizes on longer strings.
    """
    cfg = TypingConfig()
    text = "lorem ipsum dolor sit amet " * 15          # 435 chars
    target = cfg.target_wpm(len(text))
    vals = [_realized_wpm(text, seed) for seed in range(20)]
    mean = statistics.mean(vals)
    assert 0.80 * target <= mean <= 1.10 * target, (mean, target)


def test_long_string_realized_wpm_exceeds_140():
    text = "lorem ipsum dolor sit amet " * 15
    vals = [_realized_wpm(text, seed) for seed in range(10)]
    assert statistics.mean(vals) > 140
