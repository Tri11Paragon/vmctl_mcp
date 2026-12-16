"""MCP wrapper around the vmctl REST server.

Exposes the same nine operations as the Open WebUI tool (owui/vmctl_tool.py)
over the Model Context Protocol, streamable HTTP transport, so any MCP
client (Open WebUI connectors, Claude Desktop, ...) can drive VMs without
the Python tool class.

Architecture: this process is a thin translator. Each tool call becomes one
authenticated HTTP request to the vmctl server (VMCTL_URL + VMCTL_TOKEN).
It owns no VM state; if the vmctl server is down, every call fails loudly.

Run (dev):
    nix run .#vmctl-mcp
Environment:
    VMCTL_URL    base URL of the vmctl server   (default http://127.0.0.1:8400)
    VMCTL_TOKEN  bearer token                    (default: none)
    VMCTL_MCP_HOST  bind host                    (default 127.0.0.1)
    VMCTL_MCP_PORT  bind port                    (default 8401)
    VMCTL_VM     default VM name                 (optional; per-call vm wins)
"""

from __future__ import annotations

import base64
import os
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

# ---------------------------------------------------------------------------
# Config from environment (12-factor; the NixOS module wires these later).
# ---------------------------------------------------------------------------

VMCTL_URL = os.environ.get("VMCTL_URL", "http://127.0.0.1:8400").rstrip("/")
VMCTL_TOKEN = os.environ.get("VMCTL_TOKEN", "")
VMCTL_VM = os.environ.get("VMCTL_VM", "")

# mcp 2.x: MCPServer (FastMCP was renamed); host/port/streamable_http_path
# moved from constructor settings into run_streamable_http_async kwargs.
mcp = MCPServer("vmctl")

MCP_HOST = os.environ.get("VMCTL_MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("VMCTL_MCP_PORT", "8401"))
MCP_PATH = "/mcp"

# One client per process; httpx pools connections. Timeouts cover the
# slowest humanized action (a long type at ~150 WPM) plus settle time.
_client = httpx.Client(
    base_url=VMCTL_URL,
    headers={
        "Accept": "application/json",
        **({"Authorization": f"Bearer {VMCTL_TOKEN}"} if VMCTL_TOKEN else {}),
    },
    timeout=httpx.Timeout(120.0),
)


def _vm(vm: str | None) -> str:
    name = vm or VMCTL_VM
    if not name:
        raise ValueError(
            "no VM specified: pass vm=... or set VMCTL_VM "
            "(server allowlist: GET /vms)"
        )
    return name


def _call(method: str, path: str, *, raw: bool = False, **kwargs: Any) -> Any:
    """One request to vmctl. HTTP errors become RuntimeError with detail."""
    resp = _client.request(method, path, **kwargs)
    if resp.status_code >= 400:
        raise RuntimeError(f"vmctl HTTP {resp.status_code}: {resp.text[:500]}")
    if raw:
        return resp.content
    return resp.json() if resp.content else {}


def _qs(**params: Any) -> str:
    pairs = [(k, v) for k, v in params.items() if v is not None]
    return ("?" + "&".join(f"{k}={v}" for k, v in pairs)) if pairs else ""


def _action_result(r: dict) -> str:
    return (
        f"{r['action']} done in {r['seconds']}s "
        f"({r['events']} events, profile={r['profile']})"
    )


# ---------------------------------------------------------------------------
# Tools. Docstrings are the MCP descriptions clients show the model.
# ---------------------------------------------------------------------------


@mcp.tool()
async def screenshot(vm: str | None = None) -> dict:
    """Take a screenshot of the VM's display. Returns the image and its size.

    Coordinates in all other tools are pixels in this screenshot: (0,0) is
    the top-left corner, x grows right, y grows down. Take a screenshot
    before acting if the screen may have changed, and after to verify.
    """
    name = _vm(vm)
    png = _call("GET", f"/vm/{name}/screenshot", raw=True)
    return {
        # data URI so generic MCP clients that scan for image payloads in
        # text still render it; native image content is sent alongside.
        "image": "data:image/png;base64," + base64.b64encode(png).decode(),
    }


@mcp.tool()
async def cursor_position(vm: str | None = None) -> str:
    """Get the current mouse cursor position in pixels."""
    r = _call("GET", f"/vm/{_vm(vm)}/cursor")
    return f"cursor at x={r['x']}, y={r['y']}"


@mcp.tool()
async def mouse_move(
    coordinate: list[int], vm: str | None = None, profile: str | None = None
) -> str:
    """Move the mouse cursor to the given pixel coordinates without clicking.

    Args:
        coordinate: [x, y] pixel coordinates from the last screenshot.
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    x, y = coordinate
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/move{_qs(x=x, y=y, profile=profile)}",
    )
    return _action_result(r)


@mcp.tool()
async def left_click(
    coordinate: list[int], vm: str | None = None, profile: str | None = None
) -> str:
    """Click the left mouse button at the given pixel coordinates.

    Args:
        coordinate: [x, y] pixel coordinates from the last screenshot.
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    x, y = coordinate
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/click{_qs(x=x, y=y, profile=profile)}",
    )
    return _action_result(r)


@mcp.tool()
async def right_click(
    coordinate: list[int], vm: str | None = None, profile: str | None = None
) -> str:
    """Click the right mouse button at the given pixel coordinates.

    Args:
        coordinate: [x, y] pixel coordinates from the last screenshot.
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    x, y = coordinate
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/click{_qs(x=x, y=y, button='right', profile=profile)}",
    )
    return _action_result(r)


@mcp.tool()
async def double_click(
    coordinate: list[int], vm: str | None = None, profile: str | None = None
) -> str:
    """Double-click the left mouse button at the given pixel coordinates.

    Args:
        coordinate: [x, y] pixel coordinates from the last screenshot.
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    x, y = coordinate
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/double_click{_qs(x=x, y=y, profile=profile)}",
    )
    return _action_result(r)


@mcp.tool()
async def left_click_drag(
    start_coordinate: list[int],
    coordinate: list[int],
    vm: str | None = None,
    profile: str | None = None,
) -> str:
    """Click and drag from start_coordinate to coordinate (left button held).

    Args:
        start_coordinate: [x, y] where the drag begins.
        coordinate: [x, y] where the drag ends.
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    x1, y1 = start_coordinate
    x2, y2 = coordinate
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/drag{_qs(x1=x1, y1=y1, x2=x2, y2=y2, profile=profile)}",
    )
    return _action_result(r)


@mcp.tool()
async def type(
    text: str, vm: str | None = None, profile: str | None = None
) -> str:
    """Type a string of text at the current cursor position (humanized keystrokes).

    Strings of 500+ characters are delivered instantly instead of typed.
    Newlines are pressed as Return.

    Args:
        text: The text to type.
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/type{_qs(profile=profile)}",
        json={"text": text},
    )
    return f"typed {len(text)} chars in {r['seconds']}s (profile={r['profile']})"


@mcp.tool()
async def key(
    key_name: str, vm: str | None = None, profile: str | None = None
) -> str:
    """Press a key or key combination. Use xdotool-style "key+key" syntax.

    Examples: "Return", "Escape", "ctrl+s", "alt+Tab", "ctrl+shift+n", "super".

    Args:
        key_name: The key combination to press.
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/key{_qs(profile=profile)}",
        json={"key": key_name},
    )
    return f"key {key_name!r} pressed in {r['seconds']}s (profile={r['profile']})"


@mcp.tool()
async def scroll(
    coordinate: list[int],
    scroll_direction: str,
    scroll_amount: int,
    vm: str | None = None,
    profile: str | None = None,
) -> str:
    """Scroll the mouse wheel at the given pixel coordinates.

    Args:
        coordinate: [x, y] where to scroll (the pointer moves there first).
        scroll_direction: "up" or "down". Horizontal scrolling is not
            possible on a QEMU tablet (no horizontal wheel), so "left" and
            "right" are rejected; use a drag or a horizontal scrollbar.
        scroll_amount: Number of wheel notches (roughly 3 per "click").
        vm: VM name (overrides the configured default).
        profile: human | super-human | instant (overrides the server default).
    """
    if scroll_direction not in ("up", "down"):
        raise ValueError(
            "scroll_direction must be up or down: this VM's pointer device "
            "has no horizontal wheel, so left/right cannot be scrolled"
        )
    x, y = coordinate
    # Move the pointer to the target first so the scroll lands where intended.
    _call("POST", f"/vm/{_vm(vm)}/move{_qs(x=x, y=y, profile=profile)}")
    r = _call(
        "POST",
        f"/vm/{_vm(vm)}/scroll{_qs(profile=profile)}",
        json={"direction": scroll_direction, "amount": int(scroll_amount)},
    )
    return f"scrolled {scroll_direction} {scroll_amount} notches in {r['seconds']}s (profile={r['profile']})"


@mcp.tool()
async def list_vms() -> str:
    """List the VMs this vmctl server is allowed to drive, with their
    pinned display sizes and running state."""
    return str(_call("GET", "/vms"))


def main() -> None:
    """Entry point for the vmctl-mcp script (streamable HTTP transport)."""
    mcp.run(
        "streamable-http",
        host=MCP_HOST,
        port=MCP_PORT,
        streamable_http_path=MCP_PATH,
    )


if __name__ == "__main__":
    main()
