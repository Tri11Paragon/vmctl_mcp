"""Server configuration: libvirt URI, VM allowlist, auth, defaults.

Config comes from a TOML file and/or environment variables (env wins).
The VM allowlist is the security boundary: only VMs named here can be
driven, and each one pins the display size the planner must assume.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATHS = (
    "/etc/vmctl/config.toml",
    str(Path.home() / ".config" / "vmctl" / "config.toml"),
)


@dataclass(frozen=True)
class VMSpec:
    """One allowed VM and its fixed guest display size."""

    name: str
    width: int = 1280
    height: int = 800
    # Unix socket of the VM's VNC server. Only used for screenshots when the
    # VM has 3D acceleration (QEMU's screendump has no surface under GL).
    # None = discover it from the live domain XML at capture time.
    vnc_socket: str | None = None

    def __post_init__(self) -> None:
        if self.width <= 1 or self.height <= 1:
            raise ValueError(f"VM {self.name!r}: display size must be > 1px")
        if not self.name:
            raise ValueError("VM name must not be empty")


@dataclass(frozen=True)
class Config:
    libvirt_uri: str = "qemu:///system"
    token: str = ""                       # empty = auth disabled (local dev only)
    default_profile: str = "human"
    allow_profile_override: bool = True   # let a tool call pick a profile
    host: str = "127.0.0.1"
    port: int = 8400
    vms: dict[str, VMSpec] = field(default_factory=dict)
    default_vm: str | None = None         # VM the CLI acts on when none is given
    settle_s: float = 0.0                 # extra pause after every action
    max_text_chars: int = 20_000          # refuse absurd type payloads

    def vm(self, name: str) -> VMSpec:
        try:
            return self.vms[name]
        except KeyError:
            raise KeyError(f"VM {name!r} is not in the allowlist") from None

    def resolve_vm(self, name: str | None) -> str:
        """The VM to act on: ``name``, else the configured default.

        Raises KeyError with a message that says how to fix it, so the CLI
        can surface it without a traceback.
        """
        if name:
            if name not in self.vms:
                raise KeyError(
                    f"VM {name!r} is not in the allowlist "
                    f"(allowed: {sorted(self.vms) or 'none'})"
                )
            return name
        if self.default_vm and self.default_vm in self.vms:
            return self.default_vm
        if len(self.vms) == 1:
            return next(iter(self.vms))
        raise KeyError(
            "no VM given and no default: pass a VM name, set VMCTL_VM, "
            f"or allowlist exactly one VM (allowed: {sorted(self.vms) or 'none'})"
        )

    @property
    def auth_enabled(self) -> bool:
        return bool(self.token)


def load(path: str | os.PathLike | None = None, env: dict | None = None) -> Config:
    """Load config from ``path`` (or the first default that exists), then env.

    Env overrides: VMCTL_LIBVIRT_URI, VMCTL_TOKEN, VMCTL_PROFILE,
    VMCTL_HOST, VMCTL_PORT, VMCTL_VMS (``name:WxH,name2:WxH``),
    VMCTL_VM (the CLI's default VM).
    """
    env = os.environ if env is None else env
    data: dict = {}
    if path is None:
        for candidate in DEFAULT_CONFIG_PATHS:
            if Path(candidate).is_file():
                path = candidate
                break
    if path is not None and Path(path).is_file():
        with open(path, "rb") as fh:
            data = tomllib.load(fh)

    server = data.get("server", {})
    vms: dict[str, VMSpec] = {}
    for entry in data.get("vms", []):
        spec = VMSpec(
            name=entry["name"],
            width=int(entry.get("width", 1280)),
            height=int(entry.get("height", 800)),
            vnc_socket=entry.get("vnc_socket"),
        )
        vms[spec.name] = spec

    uri = env.get("VMCTL_LIBVIRT_URI", server.get("libvirt_uri", "qemu:///system"))
    token = env.get("VMCTL_TOKEN", server.get("token", ""))
    profile = env.get("VMCTL_PROFILE", server.get("default_profile", "human"))
    allow_override = env.get(
        "VMCTL_ALLOW_PROFILE_OVERRIDE",
        str(server.get("allow_profile_override", True)),
    ).lower() in ("1", "true", "yes", "on")
    host = env.get("VMCTL_HOST", server.get("host", "127.0.0.1"))
    port = int(env.get("VMCTL_PORT", server.get("port", 8400)))
    settle = float(env.get("VMCTL_SETTLE_S", server.get("settle_s", 0.0)))
    max_chars = int(env.get("VMCTL_MAX_TEXT_CHARS", server.get("max_text_chars", 20_000)))

    vms_env = env.get("VMCTL_VMS")
    if vms_env:
        for item in vms_env.split(","):
            item = item.strip()
            if not item:
                continue
            name, _, size = item.partition(":")
            w, _, h = size.lower().partition("x")
            spec = VMSpec(name=name.strip(), width=int(w), height=int(h))
            vms[spec.name] = spec

    default_vm = env.get("VMCTL_VM", server.get("default_vm")) or None

    return Config(
        libvirt_uri=uri,
        token=token,
        default_profile=profile,
        allow_profile_override=allow_override,
        host=host,
        port=port,
        vms=vms,
        default_vm=default_vm,
        settle_s=settle,
        max_text_chars=max_chars,
    )
