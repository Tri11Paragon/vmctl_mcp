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


@pytest.mark.parametrize("direction, button", [
    ("down", "wheel-down"),
    ("up", "wheel-up"),
])
def test_wheel_is_a_btn_event(direction, button):
    # QMP's InputEvent union is key|btn|rel|abs|mtt -- there is NO "wheel"
    # type. Scrolling is a btn event; hw/input/virtio-input-hid.c turns
    # wheel-up/down into REL_WHEEL +/-1 on the down edge.
    assert qmp.encode_event(Wheel(direction, 0.0), 1, 1) == [
        {"type": "btn", "data": {"down": True, "button": button}}]


@pytest.mark.parametrize("direction", ["left", "right"])
def test_horizontal_scroll_is_refused(direction):
    # Neither QEMU tablet exposes a horizontal wheel: virtio-input-hid.c
    # logs wheel-left/right as "unmapped button". Refuse loudly here
    # instead of sending something the guest silently drops.
    with pytest.raises(ValueError, match="horizontal scroll"):
        qmp.encode_event(Wheel(direction, 0.0), 1, 1)


def test_every_emitted_event_type_is_in_qmp_input_event_union():
    # Guard against inventing event types again: every dict the encoder
    # produces must carry a discriminator QEMU's schema knows.
    allowed = {"key", "btn", "rel", "abs", "mtt"}
    events = [PointerMove(1, 1, 0.0), ButtonDown("left", 0.0), ButtonUp("left", 0.1),
              Wheel("down", 0.2), KeyDown("a", 0.3), KeyUp("a", 0.4)]
    for ev in events:
        for obj in qmp.encode_event(ev, 100, 100):
            assert obj["type"] in allowed, obj


def test_paste_is_not_encoded_here():
    assert qmp.encode_event(Paste("hi", 0.0), 1, 1) == []


def test_encode_command_wraps_in_input_send_event():
    cmd = json.loads(qmp.encode_command([{"type": "btn", "data": {}}]))
    assert cmd["execute"] == "input-send-event"
    assert cmd["arguments"]["events"] == [{"type": "btn", "data": {}}]


def test_encode_batch_flattens():
    out = qmp.encode_batch([PointerMove(0, 0, 0), ButtonDown("left", 0)], 1280, 800)
    assert len(out) == 3        # x, y, btn
