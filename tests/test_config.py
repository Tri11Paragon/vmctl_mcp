import pytest

from vmctl.config import Config, VMSpec, load


def _write(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text)
    return p


def test_defaults_with_no_file():
    cfg = load(path="/nonexistent/config.toml", env={})
    assert cfg.libvirt_uri == "qemu:///system"
    assert cfg.token == ""
    assert cfg.default_profile == "human"
    assert cfg.vms == {}
    assert cfg.auth_enabled is False


def test_toml_roundtrip(tmp_path):
    p = _write(tmp_path, """
[server]
libvirt_uri = "qemu:///session"
token = "sekret"
default_profile = "super-human"
host = "0.0.0.0"
port = 9000

[[vms]]
name = "work"
width = 1920
height = 1080

[[vms]]
name = "lab"
""")
    cfg = load(path=p, env={})
    assert cfg.libvirt_uri == "qemu:///session"
    assert cfg.token == "sekret"
    assert cfg.default_profile == "super-human"
    assert cfg.port == 9000
    assert set(cfg.vms) == {"work", "lab"}
    assert cfg.vms["work"].width == 1920
    assert cfg.vms["lab"].height == 800       # default


def test_env_overrides_toml(tmp_path):
    p = _write(tmp_path, '[server]\ntoken = "fromfile"\n')
    cfg = load(path=p, env={"VMCTL_TOKEN": "fromenv", "VMCTL_PORT": "1234"})
    assert cfg.token == "fromenv"
    assert cfg.port == 1234


def test_env_vms(tmp_path):
    cfg = load(path="/nonexistent", env={"VMCTL_VMS": "a:1280x800, b:1920x1080"})
    assert set(cfg.vms) == {"a", "b"}
    assert cfg.vms["b"].width == 1920


def test_unknown_vm_raises():
    cfg = Config(vms={"a": VMSpec("a")})
    with pytest.raises(KeyError):
        cfg.vm("nope")


def test_bad_display_size_rejected():
    with pytest.raises(ValueError):
        VMSpec("x", width=0, height=10)


def test_allow_profile_override_env():
    cfg = load(path="/nonexistent", env={"VMCTL_ALLOW_PROFILE_OVERRIDE": "false"})
    assert cfg.allow_profile_override is False
