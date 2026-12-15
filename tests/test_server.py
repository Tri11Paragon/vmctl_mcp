import json

from fastapi.testclient import TestClient

from vmctl.config import Config, VMSpec
from vmctl.server import Server


class FakeTransport:
    name = "fake"
    width = 1280
    height = 800

    def __init__(self):
        self.commands: list[str] = []

    def qmp(self, command: str) -> dict:
        self.commands.append(command)
        return {"return": {}}

    def screenshot(self) -> bytes:
        return b"\x89PNG-fake"


def make_server(token="", profile="instant", **cfg_kwargs):
    transports: dict[str, FakeTransport] = {}

    def factory(spec):
        t = FakeTransport()
        t.name = spec.name
        t.width, t.height = spec.width, spec.height
        transports[spec.name] = t
        return t

    cfg = Config(token=token, default_profile=profile, vms={"work": VMSpec("work")}, **cfg_kwargs)
    checks: dict[str, bool] = {}

    def running_check(name):
        return checks.get(name)

    server = Server(cfg, transport_factory=factory, running_check=running_check)
    server.test_transports = transports
    server.test_running_checks = checks
    return server


def auth_headers(token):
    return {"Authorization": f"Bearer {token}"} if token else {}


# -- health / listing ---------------------------------------------------------

def test_healthz_no_auth():
    s = make_server(token="t")
    with TestClient(s.app) as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["vms"] == ["work"]
    assert body["auth"] is True


def test_vms_reports_running_state():
    s = make_server()
    s.test_running_checks["work"] = True
    with TestClient(s.app) as c:
        body = c.get("/vms").json()
    assert body["vms"][0]["running"] is True
    s.test_running_checks["work"] = False
    with TestClient(s.app) as c:
        body = c.get("/vms").json()
    assert body["vms"][0]["running"] is False


def test_vms_running_null_when_no_check():
    # liveness probing is opt-in (injected); without it the field stays null
    s = make_server()
    s._running_check = None
    with TestClient(s.app) as c:
        body = c.get("/vms").json()
    assert body["vms"][0]["running"] is None


def test_vms_requires_auth_when_token_set():
    s = make_server(token="t")
    with TestClient(s.app) as c:
        assert c.get("/vms").status_code == 401
        assert c.get("/vms", headers=auth_headers("wrong")).status_code == 401
        r = c.get("/vms", headers=auth_headers("t"))
    assert r.status_code == 200
    assert [v["name"] for v in r.json()["vms"]] == ["work"]


def test_actions_require_auth():
    s = make_server(token="t")
    with TestClient(s.app) as c:
        assert c.post("/vm/work/click?x=1&y=1").status_code == 401
        assert c.post("/vm/work/type", json={"text": "hi"}).status_code == 401
        assert c.get("/vm/work/screenshot").status_code == 401


def test_no_auth_when_token_empty():
    s = make_server(token="")
    with TestClient(s.app) as c:
        assert c.post("/vm/work/click?x=1&y=1").status_code == 200


# -- allowlist ----------------------------------------------------------------

def test_unknown_vm_is_404_before_any_libvirt_call():
    s = make_server()
    with TestClient(s.app) as c:
        r = c.post("/vm/evil/click?x=1&y=1")
    assert r.status_code == 404
    assert "not in the allowlist" in r.json()["detail"]
    assert s.test_transports == {}       # no transport was ever created


# -- actions ------------------------------------------------------------------

def test_click_returns_action_summary():
    s = make_server()
    with TestClient(s.app) as c:
        r = c.post("/vm/work/click?x=100&y=50")
    assert r.status_code == 200
    body = r.json()
    assert body["vm"] == "work" and body["action"] == "click"
    assert body["events"] >= 3
    assert body["profile"] == "instant"


def test_click_button_validation():
    s = make_server()
    with TestClient(s.app) as c:
        assert c.post("/vm/work/click?x=1&y=1&button=thumb").status_code == 422
        assert c.post("/vm/work/click?x=1&y=1&button=right").status_code == 200


def test_type_text():
    s = make_server()
    with TestClient(s.app) as c:
        r = c.post("/vm/work/type", json={"text": "hello"})
    assert r.status_code == 200
    assert r.json()["action"] == "type"


def test_type_text_too_long_is_413():
    s = make_server(max_text_chars=10)
    with TestClient(s.app) as c:
        r = c.post("/vm/work/type", json={"text": "x" * 11})
    assert r.status_code == 413


def test_type_text_empty_is_422():
    s = make_server()
    with TestClient(s.app) as c:
        assert c.post("/vm/work/type", json={"text": ""}).status_code == 422


def test_key_combo():
    s = make_server()
    with TestClient(s.app) as c:
        r = c.post("/vm/work/key", json={"key": "ctrl+c"})
    assert r.status_code == 200
    ev = json.loads(s.test_transports["work"].commands[0])["arguments"]["events"]
    assert [e["data"]["key"]["data"] for e in ev][:2] == ["ctrl", "c"]


def test_scroll_validation():
    s = make_server()
    with TestClient(s.app) as c:
        assert c.post("/vm/work/scroll", json={"direction": "sideways"}).status_code == 422
        # QEMU tablets have no horizontal wheel (wheel-left/right unmapped in
        # hw/input/virtio-input-hid.c): refuse at the boundary instead of
        # humanizing + sending something the guest silently drops.
        assert c.post("/vm/work/scroll", json={"direction": "left"}).status_code == 422
        assert c.post("/vm/work/scroll", json={"direction": "right"}).status_code == 422
        assert c.post("/vm/work/scroll", json={"amount": 0}).status_code == 422
        assert c.post("/vm/work/scroll", json={"direction": "down", "amount": 3}).status_code == 200


def test_drag_and_double_click_and_move():
    s = make_server()
    with TestClient(s.app) as c:
        assert c.post("/vm/work/drag?x1=1&y1=1&x2=2&y2=2").status_code == 200
        assert c.post("/vm/work/double_click?x=5&y=5").status_code == 200
        assert c.post("/vm/work/move?x=7&y=7").status_code == 200
        cur = c.get("/vm/work/cursor").json()
    assert (cur["x"], cur["y"]) == (7, 7)


def test_screenshot_returns_png():
    s = make_server()
    with TestClient(s.app) as c:
        r = c.get("/vm/work/screenshot")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content.startswith(b"\x89PNG")


def test_negative_coordinates_rejected():
    s = make_server()
    with TestClient(s.app) as c:
        assert c.post("/vm/work/click?x=-1&y=1").status_code == 422


# -- profiles -----------------------------------------------------------------

def test_profile_override_per_call():
    s = make_server(profile="instant")
    with TestClient(s.app) as c:
        r = c.post("/vm/work/click?x=9&y=9&profile=instant")
    assert r.json()["profile"] == "instant"


def test_profile_override_unknown_is_400():
    s = make_server()
    with TestClient(s.app) as c:
        r = c.post("/vm/work/click?x=1&y=1&profile=turbo")
    assert r.status_code == 400


def test_profile_override_can_be_disabled():
    s = make_server(allow_profile_override=False)
    with TestClient(s.app) as c:
        r = c.post("/vm/work/click?x=1&y=1&profile=instant")
    assert r.status_code == 403
