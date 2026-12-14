import json
import pytest

from vmctl.humanize.events import (
    ButtonDown, ButtonUp, KeyDown, KeyUp, Paste, PointerMove, Wheel,
)
from vmctl.libvirt_backend import qmp


def test_px_to_tablet_extremes():
    assert qmp.px_to_tablet(0, 1280) == 0
    assert qmp.px_to_tablet(1279, 1280) == qmp.TABLET_MAX
    assert qmp.px_to_tablet(640, 1280) == 16396


def test_px_to_tablet_degenerate_extent():
    assert qmp.px_to_tablet(100, 1) == 0
    assert qmp.px_to_tablet(100, 0) == 0


def test_pointer_move_becomes_two_abs_events():
    ev = qmp.encode_event(PointerMove(640, 400, 0.0), 1280, 800)
    assert ev == [
        {"type": "abs", "data": {"axis": "x", "value": 16396}},
        {"type": "abs", "data": {"axis": "y", "value": 16404}},
    ]


def test_pointer_move_is_clamped_to_tablet_range():
    ev = qmp.encode_event(PointerMove(-50, 5000, 0.0), 1280, 800)
    assert ev[0]["data"]["value"] == 0
    assert ev[1]["data"]["value"] == qmp.TABLET_MAX


def test_buttons():
    assert qmp.encode_event(ButtonDown("right", 0.0), 1, 1) == [
        {"type": "btn", "data": {"down": True, "button": "right"}}]
    assert qmp.encode_event(ButtonUp("left", 0.0), 1, 1) == [
        {"type": "btn", "data": {"down": False, "button": "left"}}]


def test_keys_use_qcode():
    assert qmp.encode_event(KeyDown("ctrl", 0.0), 1, 1) == [
        {"type": "key", "data": {"down": True, "key": {"type": "qcode", "data": "ctrl"}}}]
    assert qmp.encode_event(KeyUp("a", 0.0), 1, 1) == [
        {"type": "key", "data": {"down": False, "key": {"type": "qcode", "data": "a"}}}]


@pytest.mark.parametrize("direction,axis,value", [
    ("down", "y", -1), ("up", "y", 1), ("left", "x", -1), ("right", "x", 1),
])
def test_wheel(direction, axis, value):
    assert qmp.encode_event(Wheel(direction, 0.0), 1, 1) == [
        {"type": "wheel", "data": {"axis": axis, "value": value}}]


def test_paste_is_not_encoded_here():
    assert qmp.encode_event(Paste("hi", 0.0), 1, 1) == []


def test_encode_command_wraps_in_input_send_event():
    cmd = json.loads(qmp.encode_command([{"type": "btn", "data": {}}]))
    assert cmd["execute"] == "input-send-event"
    assert cmd["arguments"]["events"] == [{"type": "btn", "data": {}}]


def test_encode_batch_flattens():
    out = qmp.encode_batch([PointerMove(0, 0, 0), ButtonDown("left", 0)], 1280, 800)
    assert len(out) == 3        # x, y, btn
