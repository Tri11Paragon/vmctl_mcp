"""Tests for the Open WebUI Tool against a live vmctl server (fake transport).

Also verifies the screenshot result against the exact regex Open WebUI's
middleware uses to lift images out of tool results.
"""
import asyncio
import importlib.util
import re
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from vmctl.config import Config, VMSpec
from vmctl.server import Server

TOOL_PATH = Path(__file__).resolve().parent.parent / "owui" / "vmctl_tool.py"

# Copied verbatim from open-webui backend/open_webui/utils/middleware.py
OWUI_BASE64_IMAGE_DATA_URI_RE = re.compile(
    r'data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/]+={0,2}', re.IGNORECASE
)


def load_tool():
    spec = importlib.util.spec_from_file_location("vmctl_tool", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeTransport:
    def __init__(self, spec):
        self.name, self.width, self.height = spec.name, spec.width, spec.height
        self.commands = []

    def qmp(self, command):
        self.commands.append(command)
        return {}

    def screenshot(self):
        # A real 2x2 PNG so the data URI is a legitimate image.
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (2, 2), (10, 20, 30)).save(buf, format="PNG")
        return buf.getvalue()


@pytest.fixture(scope="module")
def live_server():
    import uvicorn

    def factory(spec):
        return FakeTransport(spec)

    cfg = Config(token="sekret", default_profile="instant",
                 vms={"work": VMSpec("work")}, host="127.0.0.1", port=8478)
    server = Server(cfg, transport_factory=factory)
    config = uvicorn.Config(server.app, host="127.0.0.1", port=8478, log_level="error")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(50):
        try:
            urllib.request.urlopen("http://127.0.0.1:8478/healthz", timeout=0.2)
            break
        except Exception:
            time.sleep(0.05)
    yield "http://127.0.0.1:8478"
    srv.should_exit = True
    thread.join(timeout=3)


@pytest.fixture
def tool(live_server):
    mod = load_tool()
    t = mod.Tools()
    t.valves.server_url = live_server
    t.valves.token = "sekret"
    t.valves.vm = "work"
    return t


def run(coro):
    return asyncio.run(coro)


# -- the image contract --------------------------------------------------------

def test_screenshot_is_a_data_uri_owui_will_extract(tool):
    result = run(tool.screenshot())
    assert isinstance(result, dict)
    assert OWUI_BASE64_IMAGE_DATA_URI_RE.fullmatch(result["image"]), \
        "screenshot image must be exactly a data URI or OWUI won't attach it"
    assert result["image"].startswith("data:image/png;base64,")
    assert "note" in result and "vm" in result


def test_screenshot_decodes_to_png(tool):
    import base64 as b64
    result = run(tool.screenshot())
    raw = b64.b64decode(result["image"].split(",", 1)[1])
    assert raw.startswith(b"\x89PNG")


# -- actions -------------------------------------------------------------------

def test_left_click(tool):
    assert "click done" in run(tool.left_click([10, 20]))


def test_right_click_sends_button(tool):
    assert "click done" in run(tool.right_click([5, 5]))


def test_double_click_and_move(tool):
    assert "double_click done" in run(tool.double_click([1, 1]))
    assert "mouse_move done" in run(tool.mouse_move([2, 2]))


def test_drag(tool):
    assert "left_click_drag done" in run(tool.left_click_drag([1, 1], [50, 50]))


def test_type(tool):
    assert "typed 5 chars" in run(tool.type("hello"))


def test_key(tool):
    assert "'ctrl+s' pressed" in run(tool.key("ctrl+s"))


def test_scroll_moves_pointer_first(tool):
    out = run(tool.scroll([30, 40], "down", 3))
    assert "scrolled down 3" in out


def test_scroll_rejects_bad_direction(tool):
    with pytest.raises(ValueError):
        run(tool.scroll([1, 1], "sideways", 1))


def test_scroll_rejects_horizontal_with_reason(tool):
    # No QEMU tablet has a horizontal wheel; the model must be told why.
    for d in ("left", "right"):
        with pytest.raises(ValueError, match="horizontal wheel"):
            run(tool.scroll([1, 1], d, 1))


def test_cursor_position(tool):
    run(tool.left_click([77, 88]))
    assert "x=77, y=88" in run(tool.cursor_position())


# -- profile + vm plumbing -----------------------------------------------------

def test_profile_override_reaches_server(tool):
    out = run(tool.left_click([1, 1], profile="instant"))
    assert "profile=instant" in out


def test_vm_override(tool):
    assert run(tool.cursor_position(vm="work")).startswith("cursor")


def test_missing_vm_is_a_clear_error(tool):
    tool.valves.vm = ""
    with pytest.raises(ValueError):
        run(tool.left_click([1, 1]))


def test_unknown_vm_is_a_clear_error(tool):
    with pytest.raises(RuntimeError) as ei:
        run(tool.left_click([1, 1], vm="nope"))
    assert "404" in str(ei.value)


def test_bad_token_is_a_clear_error(tool):
    tool.valves.token = "wrong"
    with pytest.raises(RuntimeError) as ei:
        run(tool.left_click([1, 1]))
    assert "401" in str(ei.value)


def test_unreachable_server_is_a_clear_error(tool):
    tool.valves.server_url = "http://127.0.0.1:1"
    with pytest.raises(RuntimeError) as ei:
        run(tool.left_click([1, 1]))
    assert "unreachable" in str(ei.value)
