"""Tests for the MCP wrapper (vmctl/mcp_server.py).

Strategy: monkeypatch the shared httpx client with a mock transport and drive
the tool functions directly, awaiting them via asyncio.run. No network, no MCP
handshake — those belong to the mcp library. mcp 2.x (MCPServer):
@mcp.tool() returns the plain function; Tool objects live via
mcp._tool_manager.get_tool(name).
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest

import vmctl.mcp_server as ms


def _fn(name: str):
    """The undecorated function behind an MCP tool name. mcp 2.x:
    @mcp.tool() returns the plain function (module attr); the Tool object
    (with .fn) comes from mcp._tool_manager.get_tool(name) (sync)."""
    mod_fn = getattr(ms, name, None)
    if mod_fn is not None and not hasattr(mod_fn, "fn"):
        return mod_fn
    return ms.mcp._tool_manager.get_tool(name).fn


def call(name: str, *args: Any, **kwargs: Any) -> Any:
    """Await a tool function to completion (they are async defs)."""
    return asyncio.run(_fn(name)(*args, **kwargs))


@pytest.fixture()
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[httpx.Request]]:
    """Point the wrapper at a fake server and record every request."""
    seen: dict[str, list[httpx.Request]] = {"requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["requests"].append(request)
        path = request.url.path
        if path == "/vms":
            return httpx.Response(200, json={"nixos_ai": {"width": 1280, "height": 800}})
        if path.endswith("/screenshot"):
            return httpx.Response(200, content=b"\x89PNG-fake")
        if path.endswith("/cursor"):
            return httpx.Response(200, json={"x": 640, "y": 400})
        if path.endswith(("/move", "/click", "/double_click", "/drag")):
            return httpx.Response(200, json={"action": "ok", "seconds": 1.5, "events": 7, "profile": "human"})
        if path.endswith("/type"):
            body: Any = json.loads(request.content or b"{}")
            return httpx.Response(200, json={"action": "type", "seconds": 0.5, "events": len(body.get("text", "")), "profile": "human"})
        if path.endswith("/key"):
            return httpx.Response(200, json={"action": "key", "seconds": 0.1, "events": 1, "profile": "human"})
        if path.endswith("/scroll"):
            return httpx.Response(200, json={"action": "scroll", "seconds": 0.4, "events": 3, "profile": "human"})
        return httpx.Response(404, json={"detail": "nope"})

    client = httpx.Client(
        base_url="http://vmctl.test:8400",
        headers={"Authorization": "Bearer testtoken"},
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(120.0),
    )
    monkeypatch.setattr(ms, "_client", client)
    return seen


# -- auth header ------------------------------------------------------------

def test_bearer_token_sent(wired: dict[str, list[httpx.Request]]) -> None:
    call("list_vms")
    req = wired["requests"][0]
    assert req.headers["Authorization"] == "Bearer testtoken"


# -- helpers ----------------------------------------------------------------

def test_vm_default_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "VMCTL_VM", "default_vm")
    assert _fn("_vm")(None) == "default_vm"
    assert _fn("_vm")("other") == "other"


def test_vm_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "VMCTL_VM", "")
    with pytest.raises(ValueError, match="no VM specified"):
        _fn("_vm")(None)


# -- tools ------------------------------------------------------------------

def test_screenshot_data_uri(wired: dict[str, list[httpx.Request]]) -> None:
    out = call("screenshot", vm="nixos_ai")
    assert out["image"].startswith("data:image/png;base64,")
    payload = out["image"].split(",", 1)[1]
    assert base64.b64decode(payload) == b"\x89PNG-fake"


def test_cursor_position(wired: dict[str, list[httpx.Request]]) -> None:
    out = call("cursor_position", vm="nixos_ai")
    assert "x=640" in out
    assert "y=400" in out


def test_left_click_query_params(wired: dict[str, list[httpx.Request]]) -> None:
    out = call("left_click", coordinate=[10, 20], vm="nixos_ai", profile="instant")
    req = wired["requests"][-1]
    assert req.url.params["x"] == "10"
    assert req.url.params["y"] == "20"
    assert req.url.params["profile"] == "instant"
    assert out.startswith("ok done in")


def test_right_click_button_param(wired: dict[str, list[httpx.Request]]) -> None:
    call("right_click", coordinate=[1, 2], vm="nixos_ai")
    req = wired["requests"][-1]
    assert req.url.params["button"] == "right"


def test_double_click_route(wired: dict[str, list[httpx.Request]]) -> None:
    call("double_click", coordinate=[1, 2], vm="nixos_ai")
    assert wired["requests"][-1].url.path.endswith("/double_click")


def test_drag_params(wired: dict[str, list[httpx.Request]]) -> None:
    call("left_click_drag", start_coordinate=[0, 0], coordinate=[9, 9], vm="nixos_ai")
    req = wired["requests"][-1]
    assert (req.url.params["x1"], req.url.params["y1"],
            req.url.params["x2"], req.url.params["y2"]) == ("0", "0", "9", "9")


def test_type_body(wired: dict[str, list[httpx.Request]]) -> None:
    out = call("type", text="hello", vm="nixos_ai")
    req = wired["requests"][-1]
    assert json.loads(req.content) == {"text": "hello"}
    assert out.startswith("typed 5 chars")


def test_key_body(wired: dict[str, list[httpx.Request]]) -> None:
    out = call("key", key_name="ctrl+s", vm="nixos_ai")
    req = wired["requests"][-1]
    assert json.loads(req.content) == {"key": "ctrl+s"}
    assert "ctrl+s" in out


def test_scroll_moves_then_scrolls(wired: dict[str, list[httpx.Request]]) -> None:
    call("scroll", coordinate=[5, 6], scroll_direction="down", scroll_amount=2, vm="nixos_ai")
    move, scrl = wired["requests"][-2:]
    assert move.url.path.endswith("/move")
    assert scrl.url.path.endswith("/scroll")
    assert json.loads(scrl.content) == {"direction": "down", "amount": 2}


def test_scroll_rejects_horizontal(wired: dict[str, list[httpx.Request]]) -> None:
    with pytest.raises(ValueError, match="up or down"):
        call("scroll", coordinate=[5, 6], scroll_direction="left", scroll_amount=1, vm="nixos_ai")


def test_error_propagates_detail(wired: dict[str, list[httpx.Request]]) -> None:
    with pytest.raises(RuntimeError, match="HTTP 404"):
        _fn("_call")("GET", "/nonexistent")


def test_list_vms(wired: dict[str, list[httpx.Request]]) -> None:
    out = call("list_vms")
    assert "nixos_ai" in out


# -- MCP surface ------------------------------------------------------------

def test_mcp_server_lists_tools() -> None:
    tools = asyncio.run(ms.mcp.list_tools())
    names = {t.name for t in tools}
    assert {
        "screenshot", "cursor_position", "mouse_move", "left_click",
        "right_click", "double_click", "left_click_drag", "type", "key",
        "scroll", "list_vms",
    } <= names
