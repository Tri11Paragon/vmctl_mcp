"""
title: vmctl computer
author: glm
description: Humanized computer-use control of KVM/libvirt VMs via a vmctl server (Anthropic computer-use tool vocabulary)
version: 0.1.0
license: MIT
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional


class Tools:
    """Computer-use tools backed by a vmctl server.

    Vocabulary mirrors the Anthropic computer-use ``computer`` tool so
    prompts written for that tool work unchanged: screenshot, left_click,
    right_click, double_click, mouse_move, left_click_drag, type, key,
    scroll, cursor_position.

    Every method talks to the vmctl HTTP server configured in the Valves.
    Screenshots come back as a full PNG data URI inside the result dict; Open
    WebUI's middleware extracts data-URI strings from tool results and hands
    them to the model as an image part. That path is post-processing on the
    tool result, so it works in both default and native function-calling
    mode (unlike __event_emitter__ "message" events, which native mode
    overwrites).
    """

    def __init__(self) -> None:
        self.valves = self.Valves()

    class Valves:
        """Configure in Admin > Settings > Tools (or per-model in the tool panel)."""

        # vmctl server, e.g. http://127.0.0.1:8400
        server_url: str = "http://127.0.0.1:8400"
        # Bearer token; must match the server's VMCTL_TOKEN (empty if auth off).
        token: str = ""
        # Which VM to drive. Must be in the server's allowlist.
        vm: str = ""
        # human | super-human | instant. Empty = server default.
        profile: str = ""
        # Per-request timeout in seconds. Humanized actions take real time:
        # a 400-char type at ~150 WPM is ~30s; a drag is ~1-2s.
        timeout_s: float = 120.0

    # -- transport ----------------------------------------------------------

    def _base(self) -> str:
        return self.valves.server_url.rstrip("/")

    def _headers(self) -> dict:
        h = {"Accept": "application/json"}
        if self.valves.token:
            h["Authorization"] = f"Bearer {self.valves.token}"
        return h

    def _vm(self, vm: Optional[str]) -> str:
        name = vm or self.valves.vm
        if not name:
            raise ValueError("no VM: set the 'vm' Valve or pass vm=...")
        return name

    def _call(self, method: str, path: str, body: Optional[dict] = None,
              raw: bool = False) -> Any:
        url = self._base() + path
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.valves.timeout_s) as resp:
                content = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            raise RuntimeError(f"vmctl HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"vmctl unreachable at {self._base()}: {exc.reason}") from exc
        if raw:
            return content
        return json.loads(content) if content else {}

    def _profile(self, profile: Optional[str]) -> Optional[str]:
        return profile or self.valves.profile or None

    @staticmethod
    def _qs(**params) -> str:
        """Build a query string from params, dropping None values."""
        pairs = [(k, v) for k, v in params.items() if v is not None]
        return ("?" + urllib.parse.urlencode(pairs)) if pairs else ""

    def _action(self, path: str, profile: Optional[str]) -> str:
        r = self._call("POST", path)
        return f"{r['action']} done in {r['seconds']}s ({r['events']} events, profile={r['profile']})"

    # -- tools (Anthropic computer-use vocabulary) ---------------------------

    async def screenshot(self, vm: Optional[str] = None) -> dict:
        """Take a screenshot of the VM's display. Returns the image and its size.

        Coordinates in all other tools are pixels in this screenshot: (0,0) is
        the top-left corner, x grows right, y grows down. Take a screenshot
        before acting if the screen may have changed, and after to verify.

        :param vm: VM name (overrides the Valve).
        """
        name = self._vm(vm)
        png = self._call("GET", f"/vm/{urllib.parse.quote(name)}/screenshot", raw=True)
        # Open WebUI scans tool results for strings that are exactly an image
        # data URI, lifts them out of the text, and hands them to the model as
        # an image part. So the image must be the full data URI, as a string.
        data_uri = "data:image/png;base64," + base64.b64encode(png).decode()
        return {
            "image": data_uri,
            "vm": name,
            "note": "Screenshot attached. Use pixel coordinates from this image for clicks.",
        }

    async def cursor_position(self, vm: Optional[str] = None) -> str:
        """Get the current mouse cursor position in pixels.

        :param vm: VM name (overrides the Valve).
        """
        name = self._vm(vm)
        r = self._call("GET", f"/vm/{urllib.parse.quote(name)}/cursor")
        return f"cursor at x={r['x']}, y={r['y']}"

    async def mouse_move(self, coordinate: list[int], vm: Optional[str] = None,
                         profile: Optional[str] = None) -> str:
        """Move the mouse cursor to the given pixel coordinates without clicking.

        :param coordinate: [x, y] pixel coordinates from the last screenshot.
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        x, y = coordinate
        return self._action(f"/vm/{urllib.parse.quote(name)}/move{self._qs(x=x, y=y, profile=self._profile(profile))}", profile)

    async def left_click(self, coordinate: list[int], vm: Optional[str] = None,
                         profile: Optional[str] = None) -> str:
        """Click the left mouse button at the given pixel coordinates.

        :param coordinate: [x, y] pixel coordinates from the last screenshot.
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        x, y = coordinate
        return self._action(f"/vm/{urllib.parse.quote(name)}/click{self._qs(x=x, y=y, profile=self._profile(profile))}", profile)

    async def right_click(self, coordinate: list[int], vm: Optional[str] = None,
                          profile: Optional[str] = None) -> str:
        """Click the right mouse button at the given pixel coordinates.

        :param coordinate: [x, y] pixel coordinates from the last screenshot.
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        x, y = coordinate
        return self._action(
            f"/vm/{urllib.parse.quote(name)}/click{self._qs(x=x, y=y, button='right', profile=self._profile(profile))}", profile)

    async def double_click(self, coordinate: list[int], vm: Optional[str] = None,
                           profile: Optional[str] = None) -> str:
        """Double-click the left mouse button at the given pixel coordinates.

        :param coordinate: [x, y] pixel coordinates from the last screenshot.
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        x, y = coordinate
        return self._action(f"/vm/{urllib.parse.quote(name)}/double_click{self._qs(x=x, y=y, profile=self._profile(profile))}", profile)

    async def left_click_drag(self, start_coordinate: list[int], coordinate: list[int],
                              vm: Optional[str] = None, profile: Optional[str] = None) -> str:
        """Click and drag from start_coordinate to coordinate (left button held).

        :param start_coordinate: [x, y] where the drag begins.
        :param coordinate: [x, y] where the drag ends.
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        x1, y1 = start_coordinate
        x2, y2 = coordinate
        return self._action(
            f"/vm/{urllib.parse.quote(name)}/drag{self._qs(x1=x1, y1=y1, x2=x2, y2=y2, profile=self._profile(profile))}", profile)

    async def type(self, text: str, vm: Optional[str] = None,
                   profile: Optional[str] = None) -> str:
        """Type a string of text at the current cursor position (humanized keystrokes).

        Strings of 500+ characters are delivered instantly instead of typed.
        Newlines are pressed as Return.

        :param text: The text to type.
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        r = self._call("POST", f"/vm/{urllib.parse.quote(name)}/type{self._qs(profile=self._profile(profile))}",
                       {"text": text})
        return f"typed {len(text)} chars in {r['seconds']}s (profile={r['profile']})"

    async def key(self, key: str, vm: Optional[str] = None,
                  profile: Optional[str] = None) -> str:
        """Press a key or key combination. Use xdotool-style "key+key" syntax.

        Examples: "Return", "Escape", "ctrl+s", "alt+Tab", "ctrl+shift+n", "super".

        :param key: The key combination to press.
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        r = self._call("POST", f"/vm/{urllib.parse.quote(name)}/key{self._qs(profile=self._profile(profile))}",
                       {"key": key})
        return f"key {key!r} pressed in {r['seconds']}s (profile={r['profile']})"

    async def scroll(self, coordinate: list[int], scroll_direction: str, scroll_amount: int,
                     vm: Optional[str] = None, profile: Optional[str] = None) -> str:
        """Scroll the mouse wheel at the given pixel coordinates.

        :param coordinate: [x, y] where to scroll (the pointer moves there first).
        :param scroll_direction: "up" or "down". Horizontal scrolling is not
            possible on a QEMU tablet (no horizontal wheel), so "left" and
            "right" are rejected; use a drag or a horizontal scrollbar.
        :param scroll_amount: Number of wheel notches (roughly 3 per "click").
        :param vm: VM name (overrides the Valve).
        :param profile: human | super-human | instant (overrides the Valve).
        """
        name = self._vm(vm)
        if scroll_direction not in ("up", "down"):
            raise ValueError(
                "scroll_direction must be up or down: this VM's pointer device "
                "has no horizontal wheel, so left/right cannot be scrolled"
            )
        x, y = coordinate
        # Move the pointer to the target first so the scroll lands where intended.
        self._action(f"/vm/{urllib.parse.quote(name)}/move{self._qs(x=x, y=y, profile=self._profile(profile))}", profile)
        r = self._call("POST", f"/vm/{urllib.parse.quote(name)}/scroll{self._qs(profile=self._profile(profile))}",
                       {"direction": scroll_direction, "amount": int(scroll_amount)})
        return f"scrolled {scroll_direction} {scroll_amount} notches in {r['seconds']}s (profile={r['profile']})"
