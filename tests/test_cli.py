import json
import threading
import time
import urllib.request

import pytest

import vmctl.cli
from vmctl.cli import _unescape, build_parser, main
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


def test_type_escape_flag_translates_sequences():
    # CLI boundary: shells hand argv literal backslashes, so --escape turns
    # the two characters backslash+n into a newline (typed as Return), etc.
    a = build_parser().parse_args(["type", "a\\nb", "--escape"])
    assert _unescape(a.text) == "a\nb"
    a = build_parser().parse_args(["type", "a\\\\nb", "--escape"])
    assert _unescape(a.text) == "a\\nb"      # escaped backslash stays literal
    a = build_parser().parse_args(["type", "tab\\there"])
    assert _unescape(a.text) == "tab\there"
    assert _unescape("no flags") == "no flags"


def test_scroll_rejects_bad_direction():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["scroll", "work", "sideways", "5"])


def test_doctor_prints_host_checks(capsys):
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


# -- VM resolution: positional > VMCTL_VM > the only allowed VM ----------------



def _cfg(vms=("work", "play"), default=None):
    specs = {n: VMSpec(n) for n in vms}
    return Config(vms=specs, default_vm=default)


def test_resolve_prefers_explicit_name():
    assert _cfg().resolve_vm("play") == "play"


def test_resolve_rejects_unknown_name_with_candidates():
    with pytest.raises(KeyError, match="allowed: \\['play', 'work'\\]"):
        _cfg().resolve_vm("nope")


def test_resolve_uses_default_vm():
    assert _cfg(default="play").resolve_vm(None) == "play"


def test_resolve_single_vm_is_implicit_default():
    assert _cfg(vms=("only",)).resolve_vm(None) == "only"


def test_resolve_ambiguous_without_default_is_actionable():
    with pytest.raises(KeyError, match="VMCTL_VM"):
        _cfg().resolve_vm(None)


def test_resolve_stale_default_falls_back_to_single_vm():
    # A default_vm naming a VM that was removed must not be honoured; with one
    # VM left, that VM is the unambiguous answer.
    assert _cfg(vms=("only",), default="ghost").resolve_vm(None) == "only"
    # ...and with several, it's an error rather than a guess.
    with pytest.raises(KeyError):
        _cfg(vms=("a", "b"), default="ghost").resolve_vm(None)


def test_default_vm_from_env(monkeypatch):
    from vmctl.config import load
    monkeypatch.setenv("VMCTL_VMS", "a:100x100,b:100x100")
    monkeypatch.setenv("VMCTL_VM", "b")
    assert load(env={**__import__("os").environ}).default_vm == "b"


# -- CLI wiring -----------------------------------------------------------------


def _direct(monkeypatch, seen):
    def fake_session(c, vm):
        seen["vm"] = vm
        return _FakeSession(vm)
    monkeypatch.setattr(vmctl.cli, "_direct_session", fake_session)


def test_cli_scroll_rejects_horizontal(capsys):
    with pytest.raises(SystemExit) as ei:
        build_parser().parse_args(["scroll", "left", "3"])
    assert ei.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_vm_positional_is_optional_everywhere():
    for argv in (["click", "1", "2"], ["double-click", "1", "2"], ["move", "1", "2"],
                 ["drag", "1", "2", "3", "4"], ["type", "hi"], ["key", "Return"],
                 ["scroll", "down", "3"], ["screenshot"]):
        assert build_parser().parse_args(argv).vm is None, argv


def test_action_omits_vm_when_single(monkeypatch):
    monkeypatch.setenv("VMCTL_VMS", "only:100x100")
    seen = {}
    _direct(monkeypatch, seen)
    assert main(["click", "5", "6"]) == 0 and seen["vm"] == "only"


def test_action_omits_vm_via_env_default(monkeypatch):
    monkeypatch.setenv("VMCTL_VMS", "a:100x100,b:100x100")
    monkeypatch.setenv("VMCTL_VM", "b")
    seen = {}
    _direct(monkeypatch, seen)
    assert main(["type", "hi"]) == 0 and seen["vm"] == "b"


def test_positional_overrides_env_default(monkeypatch):
    monkeypatch.setenv("VMCTL_VMS", "a:100x100,b:100x100")
    monkeypatch.setenv("VMCTL_VM", "b")
    seen = {}
    _direct(monkeypatch, seen)
    assert main(["click", "a", "5", "6"]) == 0 and seen["vm"] == "a"


def test_screenshot_one_arg_that_is_a_vm_name(monkeypatch, capsys):
    # `screenshot work` == screenshot VM work to stdout, not a file named work
    monkeypatch.setenv("VMCTL_VMS", "work:100x100,play:100x100")
    seen = {}
    _direct(monkeypatch, seen)
    assert main(["screenshot", "work"]) == 0 and seen["vm"] == "work"
    assert capsys.readouterr().out.startswith("PNGDATA")


def test_screenshot_one_arg_that_is_a_path_uses_default(monkeypatch, tmp_path):
    monkeypatch.setenv("VMCTL_VMS", "work:100x100,play:100x100")
    monkeypatch.setenv("VMCTL_VM", "play")
    seen = {}
    _direct(monkeypatch, seen)
    out = tmp_path / "shot.png"
    assert main(["screenshot", str(out)]) == 0
    assert seen["vm"] == "play" and out.read_bytes().startswith(b"PNGDATA")


def test_screenshot_no_args_uses_default_to_stdout(monkeypatch, capsys):
    monkeypatch.setenv("VMCTL_VMS", "only:100x100")
    seen = {}
    _direct(monkeypatch, seen)
    assert main(["screenshot"]) == 0 and seen["vm"] == "only"


def test_ambiguous_without_vm_is_clean_error(monkeypatch, capsys):
    monkeypatch.setenv("VMCTL_VMS", "a:100x100,b:100x100")
    monkeypatch.delenv("VMCTL_VM", raising=False)
    assert main(["click", "1", "2"]) == 1
    assert "VMCTL_VM" in capsys.readouterr().err


def test_unknown_vm_lists_candidates(monkeypatch, capsys):
    monkeypatch.setenv("VMCTL_VMS", "a:100x100,b:100x100")
    assert main(["click", "zzz", "1", "2"]) == 1
    assert "['a', 'b']" in capsys.readouterr().err


def test_http_mode_passes_vm_through_without_local_allowlist(monkeypatch, live_server):
    url, _ = live_server
    monkeypatch.delenv("VMCTL_VMS", raising=False)
    monkeypatch.delenv("VMCTL_VM", raising=False)
    out = tmp_path_file(monkeypatch)
    assert main(["--url", url, "--token", "t", "screenshot", "work", str(out)]) == 0


def tmp_path_file(monkeypatch):
    import tempfile, pathlib
    d = pathlib.Path(tempfile.mkdtemp())
    return d / "shot.png"


class _FakeSession:
    def __init__(self, vm):
        self.vm = vm

    def screenshot(self):
        # Pure ASCII so pytest's text stdout capture can decode it when a
        # test sends the screenshot to stdout. File tests only check the
        # prefix, so they use the same bytes.
        async def go():
            return b"PNGDATA-fake-screenshot"
        return go()

    async def click(self, x, y, button="left"):
        return {"ok": self.vm, "x": x, "y": y}

    async def double_click(self, x, y):
        return {"ok": self.vm}

    async def mouse_move(self, x, y):
        return {"ok": self.vm}

    async def left_click_drag(self, x1, y1, x2, y2):
        return {"ok": self.vm}

    async def type_text(self, text):
        return {"ok": self.vm}

    async def key(self, key):
        return {"ok": self.vm}

    async def scroll(self, amount, direction):
        return {"ok": self.vm}
