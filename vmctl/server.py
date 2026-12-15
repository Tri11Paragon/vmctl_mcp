"""FastAPI server exposing the computer-use actions over HTTP.

Every endpoint requires ``Authorization: Bearer <token>`` unless the token is
empty. Every action takes ``vm`` and refuses names outside the allowlist
before touching libvirt. There is deliberately no endpoint that accepts a
raw QMP command.
"""
from __future__ import annotations

import hmac
import logging
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from .config import Config
from .humanize.profiles import Humanizer, get_profile
from .libvirt_backend.connection import LibvirtTransport, QMPError, VMError
from .libvirt_backend.session import Session

log = logging.getLogger("vmctl")


# -- request / response models ------------------------------------------------

class ActionResponse(BaseModel):
    vm: str
    action: str
    events: int
    seconds: float
    profile: str


class VMInfo(BaseModel):
    name: str
    width: int
    height: int
    running: Optional[bool] = None


class VMListResponse(BaseModel):
    vms: list[VMInfo]


class CursorResponse(BaseModel):
    vm: str
    x: int
    y: int


class TypeRequest(BaseModel):
    text: str = Field(..., min_length=1)


class ScrollRequest(BaseModel):
    # QEMU's usb and virtio tablets expose only a vertical wheel
    # (wheel-left/right are unmapped in hw/input/virtio-input-hid.c), so
    # horizontal scroll is rejected here with a 422 rather than planned,
    # humanized, sent, and silently dropped by the guest.
    direction: str = Field("down", pattern="^(up|down)$")
    amount: int = Field(5, ge=1, le=1000)


class KeyRequest(BaseModel):
    key: str = Field(..., min_length=1)


class HealthResponse(BaseModel):
    status: str
    version: str
    vms: list[str]
    profile: str
    auth: bool


# -- server -------------------------------------------------------------------

class Server:
    """Owns the FastAPI app, config and one Session per VM."""

    def __init__(self, config: Config, transport_factory=None,
                 running_check=None) -> None:
        self.config = config
        self.sessions: dict[str, Session] = {}
        self._transport_factory = transport_factory
        # liveness probe for the VM list; None = don't report running state
        self._running_check = running_check
        self.app = FastAPI(
            title="vmctl",
            version=__version__,
            docs_url=None, redoc_url=None,
            openapi_url=None,
        )
        self._wire()

    # -- session management --------------------------------------------------

    def _session(self, vm: str) -> Session:
        spec = self.config.vm(vm)
        sess = self.sessions.get(vm)
        if sess is None:
            if self._transport_factory is not None:
                transport = self._transport_factory(spec)
            else:
                transport = LibvirtTransport(
                    self.config.libvirt_uri, spec.name, spec.width, spec.height
                )
            sess = Session(transport, Humanizer.for_profile(self.config.default_profile), settle_s=self.config.settle_s)
            self.sessions[vm] = sess
        return sess

    def close(self) -> None:
        for sess in list(self.sessions.values()):
            t = sess.transport
            if hasattr(t, "close"):
                try:
                    t.close()
                except Exception:
                    pass
        self.sessions.clear()

    # -- wiring ---------------------------------------------------------------

    def _wire(self) -> None:
        app = self.app
        cfg = self.config

        @app.exception_handler(VMError)
        async def _vm_error(request: Request, exc: VMError):
            return JSONResponse(status_code=404, content={"detail": str(exc)})

        @app.exception_handler(QMPError)
        async def _qmp_error(request: Request, exc: QMPError):
            return JSONResponse(status_code=502, content={"detail": str(exc)})

        def auth(request: Request) -> None:
            if not cfg.auth_enabled:
                return
            header = request.headers.get("authorization", "")
            if not header.startswith("Bearer "):
                raise HTTPException(401, "missing bearer token")
            supplied = header[7:].strip()
            if not hmac.compare_digest(supplied, cfg.token):
                raise HTTPException(401, "invalid token")

        def profile_for(request: Request) -> str:
            name = request.query_params.get("profile")
            if name is None:
                return cfg.default_profile
            if not cfg.allow_profile_override:
                raise HTTPException(403, "profile override is disabled")
            try:
                get_profile(name)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            return name

        def session_for(vm: str) -> Session:
            try:
                return self._session(vm)
            except KeyError as exc:
                raise HTTPException(404, str(exc.args[0] if exc.args else exc)) from exc

        def _ok(vm: str, action: str, r: dict, request: Request) -> ActionResponse:
            return ActionResponse(
                vm=vm, action=action, events=r["events"], seconds=r["seconds"],
                profile=request.query_params.get("profile", cfg.default_profile),
            )

        # -- routes ------------------------------------------------------------

        @app.get("/healthz", response_model=HealthResponse)
        async def health():
            return HealthResponse(
                status="ok", version=__version__, vms=sorted(cfg.vms),
                profile=cfg.default_profile, auth=cfg.auth_enabled,
            )

        @app.get("/vms", response_model=VMListResponse)
        async def list_vms(request: Request):
            auth(request)

            def info(s):
                running = (self._running_check(s.name)
                           if self._running_check is not None else None)
                return VMInfo(name=s.name, width=s.width, height=s.height,
                              running=running)

            return VMListResponse(vms=[info(s) for s in cfg.vms.values()])

        @app.get("/vm/{vm}/screenshot", response_class=Response)
        async def screenshot(vm: str, request: Request):
            auth(request)
            s = session_for(vm)
            try:
                png = await s.screenshot()
            except VMError as exc:
                raise HTTPException(404, str(exc)) from exc
            return Response(content=png, media_type="image/png")

        @app.get("/vm/{vm}/cursor", response_model=CursorResponse)
        async def cursor(vm: str, request: Request):
            auth(request)
            s = session_for(vm)
            pos = await s.cursor_position()
            return CursorResponse(vm=vm, x=pos["x"], y=pos["y"])

        async def _action(vm: str, request: Request, action: str, coro_factory):
            auth(request)
            s = session_for(vm)
            # Profile override is per-call: rebuild the humanizer if needed.
            pname = profile_for(request)
            if s.humanizer.config.profile.name != pname:
                s.humanizer = Humanizer.for_profile(pname)
            return await coro_factory(s)

        @app.post("/vm/{vm}/move", response_model=ActionResponse)
        async def move(vm: str, request: Request, x: int = Query(..., ge=0), y: int = Query(..., ge=0)):
            r = await _action(vm, request, "mouse_move", lambda s: s.mouse_move(x, y))
            return _ok(vm, "mouse_move", r, request)

        @app.post("/vm/{vm}/click")
        async def click(vm: str, request: Request, x: int = Query(..., ge=0), y: int = Query(..., ge=0),
                        button: str = Query("left", pattern="^(left|right|middle)$")):
            r = await _action(vm, request, "click", lambda s: s.click(x, y, button))
            return _ok(vm, "click", r, request)

        @app.post("/vm/{vm}/double_click")
        async def double_click(vm: str, request: Request, x: int = Query(..., ge=0), y: int = Query(..., ge=0)):
            r = await _action(vm, request, "double_click", lambda s: s.double_click(x, y))
            return _ok(vm, "double_click", r, request)

        @app.post("/vm/{vm}/drag")
        async def drag(vm: str, request: Request, x1: int = Query(..., ge=0), y1: int = Query(..., ge=0),
                       x2: int = Query(..., ge=0), y2: int = Query(..., ge=0)):
            r = await _action(vm, request, "left_click_drag", lambda s: s.left_click_drag(x1, y1, x2, y2))
            return _ok(vm, "left_click_drag", r, request)

        @app.post("/vm/{vm}/type")
        async def type_text(vm: str, request: Request, body: TypeRequest):
            if len(body.text) > cfg.max_text_chars:
                raise HTTPException(413, f"text exceeds {cfg.max_text_chars} characters")
            r = await _action(vm, request, "type", lambda s: s.type_text(body.text))
            return _ok(vm, "type", r, request)

        @app.post("/vm/{vm}/key")
        async def key(vm: str, request: Request, body: KeyRequest):
            r = await _action(vm, request, "key", lambda s: s.key(body.key))
            return _ok(vm, "key", r, request)

        @app.post("/vm/{vm}/scroll")
        async def scroll(vm: str, request: Request, body: ScrollRequest):
            r = await _action(vm, request, "scroll", lambda s: s.scroll(body.amount, body.direction))
            return _ok(vm, "scroll", r, request)

        @app.get("/", include_in_schema=False)
        async def index():
            return HTMLResponse(_INDEX_HTML)


_INDEX_HTML = """<!doctype html>
<html><head><title>vmctl</title></head>
<body style="font-family: system-ui; max-width: 40em; margin: 3em auto;">
<h1>vmctl</h1>
<p>Humanized computer-use control for KVM/libvirt VMs. Version __VERSION__.</p>
<h2>Endpoints</h2>
<ul>
<li>GET /healthz</li>
<li>GET /vms</li>
<li>GET /vm/{vm}/screenshot &rarr; image/png</li>
<li>GET /vm/{vm}/cursor</li>
<li>POST /vm/{vm}/move?x=&amp;y=</li>
<li>POST /vm/{vm}/click?x=&amp;y=&amp;button=left|right|middle</li>
<li>POST /vm/{vm}/double_click?x=&amp;y=</li>
<li>POST /vm/{vm}/drag?x1=&amp;y1=&amp;x2=&amp;y2=</li>
<li>POST /vm/{vm}/type {json body}</li>
<li>POST /vm/{vm}/key {json body}</li>
<li>POST /vm/{vm}/scroll {json body}</li>
</ul>
<p>Every endpoint except /healthz requires <code>Authorization: Bearer &lt;token&gt;</code>.</p>
</body></html>""".replace("__VERSION__", __version__)
