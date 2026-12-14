import io
import json
import threading
import time
import urllib.request

import pytest

from vmctl.cli import build_parser, main
from vmctl.config import Config, VMSpec
from vmctl.server import Server


class FakeTransport:
    def __init__(self, spec):
        self.name, self.width, self.height = spec.name, spec.width, spec.height
        self.commands = []

    def qmp(self, command):
        self.commands.append(command)
        return {}

    def screenshot(self):
        return b"\x89PNG-cli"


def _parser_ok(argv):
    a = build_parser().parse_args(argv)
    return a.cmd


@pytest.mark.parametrize("argv,cmd", [
    (["list"], "list"),
    (["screenshot", "work", "out.png"], "screenshot"),
    (["click", "work", "10", "20"], "click"),
    (["click", "work", "10", "20", "--button", "right"], "click"),
    (["double-click", "work", "1", "2"], "double-click"),
    (["move", "work", "3", "4"], "move"),
    (["drag", "work", "1", "2", "3", "4"], "drag"),
    (["type", "work", "hello"], "type"),
    (["key", "work", "ctrl+c"], "key"),
    (["scroll", "work", "down", "5"], "scroll"),
    (["serve"], "serve"),
    (["doctor"], "doctor"),
])
def test_parser(argv, cmd):
    assert _parser_ok(argv) == cmd


def test_scroll_rejects_bad_direction():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["scroll", "work", "sideways", "5"])


def test_doctor_prints_host_checks(capsys):
    cfg_path = None
    rc = main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "doctor" in out


@pytest.fixture
def live_server():
    """A real uvicorn server in a thread, with a fake transport."""
    import uvicorn

    transports = {}

    def factory(spec):
        t = FakeTransport(spec)
        transports[spec.name] = t
        return t

    cfg = Config(token="t", default_profile="instant",
                 vms={"work": VMSpec("work")}, host="127.0.0.1", port=8477)
    server = Server(cfg, transport_factory=factory)
    config = uvicorn.Config(server.app, host="127.0.0.1", port=8477, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(50):
        try:
            urllib.request.urlopen("http://127.0.0.1:8477/healthz", timeout=0.2)
            break
        except Exception:
            time.sleep(0.05)
    yield "http://127.0.0.1:8477", transports
    srv.should_exit = True
    thread.join(timeout=3)


def test_cli_over_http(live_server, capsys):
    url, transports = live_server
    rc = main(["--url", url, "--token", "t", "click", "work", "11", "22"])
    assert rc == 0
    body = json.loads(capsys.readouterr().out)
    assert body["vm"] == "work" and body["action"] == "click"

    rc = main(["--url", url, "--token", "t", "type", "work", "hi"])
    assert rc == 0 and json.loads(capsys.readouterr().out)["action"] == "type"

    rc = main(["--url", url, "--token", "t", "scroll", "work", "down", "2"])
    assert rc == 0 and json.loads(capsys.readouterr().out)["action"] == "scroll"

    rc = main(["--url", url, "--token", "t", "key", "work", "ctrl+c"])
    assert rc == 0 and json.loads(capsys.readouterr().out)["action"] == "key"


def test_cli_over_http_bad_token(live_server, capsys):
    url, _ = live_server
    rc = main(["--url", url, "--token", "wrong", "click", "work", "1", "1"])
    assert rc == 1
    assert "HTTP 401" in capsys.readouterr().err


def test_cli_screenshot_over_http(live_server, tmp_path):
    url, _ = live_server
    out = tmp_path / "shot.png"
    rc = main(["--url", url, "--token", "t", "screenshot", "work", str(out)])
    assert rc == 0
    assert out.read_bytes() == b"\x89PNG-cli"
