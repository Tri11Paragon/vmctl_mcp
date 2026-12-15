"""vmctl command line.

    vmctl serve                       run the HTTP server
    vmctl list                        list allowed VMs (and whether they run)
    vmctl screenshot [VM] [out.png]   grab a screenshot (default: stdout)
    vmctl click [VM] X Y              click
    vmctl type [VM] "text"            type text
    vmctl key [VM] ctrl+c             press a key combo
    vmctl scroll [VM] down 5          scroll
    vmctl doctor                      print host-side checks to run manually

VM is optional. Resolution: the positional, else VMCTL_VM, else the only
VM in the allowlist. So a single-VM setup (a systemd service, or just one
export in the shell) never has to name it, while a multi-VM host still can.

The CLI talks to the server over HTTP when VMCTL_URL is set, otherwise it
drives libvirt directly (useful for a quick test on the host).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Optional

from . import __version__
from .config import Config, load


# -- HTTP client (when VMCTL_URL is set) --------------------------------------

def _request(url: str, token: str, method: str, path: str, body: dict | None = None,
             raw: bool = False):
    req = urllib.request.Request(url.rstrip("/") + path, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data) as resp:
        content = resp.read()
    return content if raw else (json.loads(content) if content else {})


# -- direct libvirt mode ------------------------------------------------------

def _direct_session(cfg: Config, vm: str):
    from .humanize.profiles import Humanizer
    from .libvirt_backend.connection import LibvirtTransport
    from .libvirt_backend.session import Session

    spec = cfg.vm(vm)
    transport = LibvirtTransport(cfg.libvirt_uri, spec.name, spec.width, spec.height)
    return Session(transport, Humanizer.for_profile(cfg.default_profile), settle_s=cfg.settle_s)


def _run(coro):
    return asyncio.run(coro)


def _looks_like_vm(word: str, known: set[str] | None) -> bool:
    """Is this single positional a VM name rather than an output path?"""
    if known is not None:
        return word in known                 # direct mode: config is the truth
    return "/" not in word and not word.endswith(".png")   # HTTP mode: heuristic


def _resolve_vm(name: str | None, cfg: Config, url: str | None) -> str:
    """Pick the VM. In direct mode the local allowlist is the authority; over
    HTTP the server is, so any explicit name is passed through untouched."""
    if url:
        if name:
            return name
        return cfg.resolve_vm(None)
    return cfg.resolve_vm(name)


# -- commands ----------------------------------------------------------------

def cmd_serve(args, cfg: Config) -> int:
    import uvicorn

    from .server import Server

    from .libvirt_backend.connection import domain_running

    server = Server(cfg, running_check=lambda name: domain_running(cfg.libvirt_uri, name))
    print(f"vmctl {__version__} listening on http://{cfg.host}:{cfg.port}  "
          f"(auth {'on' if cfg.auth_enabled else 'OFF'}, profile={cfg.default_profile}, "
          f"vms={sorted(cfg.vms) or 'none'})")
    uvicorn.run(server.app, host=cfg.host, port=cfg.port, log_level=args.log_level)
    return 0


def cmd_list(args, cfg: Config) -> int:
    if not cfg.vms:
        print("no VMs configured", file=sys.stderr)
        return 1
    if args.url:
        for v in _request(args.url, args.token, "GET", "/vms")["vms"]:
            print(f"{v['name']:<20} {v['width']}x{v['height']}")
        return 0
    import libvirt

    conn = libvirt.open(cfg.libvirt_uri)
    for name, spec in cfg.vms.items():
        try:
            state = "running" if conn.lookupByName(name).isActive() else "stopped"
        except libvirt.libvirtError:
            state = "missing"
        print(f"{name:<20} {spec.width}x{spec.height:<10} {state}")
    return 0


def cmd_screenshot(args, cfg: Config) -> int:
    # `screenshot foo` is "screenshot VM foo to stdout" if foo is a known VM,
    # else "screenshot the default VM to file foo". A path can never be a VM
    # name in the config, so this is unambiguous in practice. Over HTTP the
    # server decides what exists, so any single word is taken as the VM.
    known = set(cfg.vms) if not args.url else None
    if args.vm is not None and args.out == "-" and not _looks_like_vm(args.vm, known):
        args.out, args.vm = args.vm, None
    args.vm = _resolve_vm(args.vm, cfg, args.url)
    if args.url:
        png = _request(args.url, args.token, "GET", f"/vm/{args.vm}/screenshot", raw=True)
    else:
        png = _run(_direct_session(cfg, args.vm).screenshot())
    if args.out == "-":
        sys.stdout.buffer.write(png)
    else:
        with open(args.out, "wb") as fh:
            fh.write(png)
        print(f"wrote {len(png)} bytes to {args.out}")
    return 0


def _unescape(text: str) -> str:
    """CLI boundary: turn typed backslash sequences into control chars.

    Shells differ in what reaches argv ("\n" in quotes is backslash+n in
    bash and zsh alike), so `type --escape 'a\nb'` works the same
    everywhere without depending on $'...' quoting.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n"); i += 2; continue
            if nxt == "t":
                out.append("\t"); i += 2; continue
            if nxt == "r":
                out.append("\r"); i += 2; continue
            if nxt == "\\":
                out.append("\\"); i += 2; continue
            # unknown sequence: keep both characters verbatim
        out.append(text[i]); i += 1
    return "".join(out)


def cmd_action(args, cfg: Config, action: str) -> int:
    if getattr(args, "escape", False) and action == "type":
        args.text = _unescape(args.text)
    if args.url:
        if action in ("click", "double_click", "move"):
            path = f"/vm/{args.vm}/{action}?x={args.x}&y={args.y}"
            if action == "click" and args.button != "left":
                path += f"&button={args.button}"
            body = None
        elif action == "drag":
            path = f"/vm/{args.vm}/drag?x1={args.x1}&y1={args.y1}&x2={args.x2}&y2={args.y2}"
            body = None
        elif action == "type":
            path = f"/vm/{args.vm}/type"
            body = {"text": args.text}
        elif action == "key":
            path = f"/vm/{args.vm}/key"
            body = {"key": args.key}
        elif action == "scroll":
            path = f"/vm/{args.vm}/scroll"
            body = {"direction": args.direction, "amount": args.amount}
        r = _request(args.url, args.token, "POST", path, body)
        print(json.dumps(r))
        return 0
    sess = _direct_session(cfg, args.vm)
    if action == "click":
        r = _run(sess.click(args.x, args.y, args.button))
    elif action == "double_click":
        r = _run(sess.double_click(args.x, args.y))
    elif action == "move":
        r = _run(sess.mouse_move(args.x, args.y))
    elif action == "drag":
        r = _run(sess.left_click_drag(args.x1, args.y1, args.x2, args.y2))
    elif action == "type":
        r = _run(sess.type_text(args.text))
    elif action == "key":
        r = _run(sess.key(args.key))
    elif action == "scroll":
        r = _run(sess.scroll(args.amount, args.direction))
    print(json.dumps(r))
    return 0


def cmd_doctor(args, cfg: Config) -> int:
    """Print the host-side checks that need a real hypervisor."""
    print(f"vmctl {__version__} doctor")
    print(f"  config      : {len(cfg.vms)} VM(s): {sorted(cfg.vms) or 'none'}")
    print(f"  libvirt uri : {cfg.libvirt_uri}")
    print(f"  auth        : {'on' if cfg.auth_enabled else 'OFF (set VMCTL_TOKEN)'}")
    print()
    print("Run these on the host to verify the pieces vmctl depends on:")
    print()
    for name, spec in cfg.vms.items():
        print(f"  # {name} ({spec.width}x{spec.height})")
        print(f"  virsh -c {cfg.libvirt_uri} domstate {name}")
        print(f"  virsh -c {cfg.libvirt_uri} qemu-monitor-command {name} --hmp 'info mice'")
        print("  # display config. screendump needs a 2D surface, so accel3d='yes'")
        print("  # breaks it (QEMU: 'no surface'). vmctl then captures via VNC, which")
        print("  # needs egl-headless as the GL display + a VNC server on a unix socket:")
        print("  #   spice: keep it but REMOVE <gl enable='yes' .../> (libvirt forbids")
        print("  #          two OpenGL displays)")
        print("  #   <graphics type='egl-headless'><gl rendernode='/dev/dri/by-path/...'/></graphics>")
        print("  #   <graphics type='vnc'><listen type='socket'/></graphics>")
        print(f"  virsh -c {cfg.libvirt_uri} dumpxml {name} | grep -E '<video>|accel3d|<graphics'")
        print(f"  virsh -c {cfg.libvirt_uri} screenshot {name} /tmp/{name}.ppm")
        print(f"  vmctl screenshot {name} /tmp/{name}.png")
        print()
    print("  # full unit test suite (no VM needed)")
    print("  nix flake check")
    return 0


# -- parser ------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vmctl", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"vmctl {__version__}")
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--url", default=os.environ.get("VMCTL_URL"), help="vmctl server URL")
    p.add_argument("--token", default=os.environ.get("VMCTL_TOKEN", ""), help="bearer token")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the HTTP server")
    s.add_argument("--log-level", default="info")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("list", help="list VMs")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("screenshot", help="grab a screenshot")
    s.add_argument("vm", nargs="?", help="VM (default: VMCTL_VM or the only allowed VM)")
    s.add_argument("out", nargs="?", default="-")
    s.set_defaults(func=cmd_screenshot)

    s = sub.add_parser("click", help="click at X,Y")
    s.add_argument("vm", nargs="?", default=None); s.add_argument("x", type=int); s.add_argument("y", type=int)
    s.add_argument("--button", default="left", choices=["left", "right", "middle"])
    s.set_defaults(func=lambda a, c: cmd_action(a, c, "click"))

    s = sub.add_parser("double-click", help="double click at X,Y")
    s.add_argument("vm", nargs="?", default=None); s.add_argument("x", type=int); s.add_argument("y", type=int)
    s.set_defaults(func=lambda a, c: cmd_action(a, c, "double_click"))

    s = sub.add_parser("move", help="move the pointer to X,Y")
    s.add_argument("vm", nargs="?", default=None); s.add_argument("x", type=int); s.add_argument("y", type=int)
    s.set_defaults(func=lambda a, c: cmd_action(a, c, "move"))

    s = sub.add_parser("drag", help="drag from X1,Y1 to X2,Y2")
    s.add_argument("vm", nargs="?", default=None)
    for a in ("x1", "y1", "x2", "y2"):
        s.add_argument(a, type=int)
    s.set_defaults(func=lambda a, c: cmd_action(a, c, "drag"))

    s = sub.add_parser("type", help="type text (--escape for backslash sequences)")
    s.add_argument("vm", nargs="?", default=None); s.add_argument("text")
    s.add_argument("--escape", action="store_true",
                   help="interpret backslash sequences in TEXT: \\n newline, "
                        "\\t tab, \\r carriage return, \\\\ backslash")
    s.set_defaults(func=lambda a, c: cmd_action(a, c, "type"))

    s = sub.add_parser("key", help="press a key combo, e.g. ctrl+c or Return")
    s.add_argument("vm", nargs="?", default=None); s.add_argument("key")
    s.set_defaults(func=lambda a, c: cmd_action(a, c, "key"))

    s = sub.add_parser("scroll", help="scroll DIRECTION AMOUNT")
    s.add_argument("vm", nargs="?", default=None)
    s.add_argument("direction", choices=["up", "down"],
                   help="horizontal scroll is not possible on QEMU tablets")
    s.add_argument("amount", type=int)
    s.set_defaults(func=lambda a, c: cmd_action(a, c, "scroll"))

    s = sub.add_parser("doctor", help="print host-side checks to run manually")
    s.set_defaults(func=cmd_doctor)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load(args.config)
    try:
        # Commands that take a VM get it resolved here so each cmd_* can
        # assume args.vm is a real, allowlisted name. screenshot does its
        # own resolution first because its single positional is ambiguous.
        # Commands that take a VM get it resolved here so each cmd_* can assume
        # args.vm is a real name. An explicit positional is validated too, so an
        # unknown name gets the helpful error instead of a terse KeyError.
        # screenshot resolves itself first (its single positional is ambiguous).
        if hasattr(args, "vm") and args.cmd != "screenshot":
            args.vm = _resolve_vm(args.vm, cfg, args.url)
        return args.func(args, cfg)
    except urllib.error.HTTPError as exc:
        print(f"error: HTTP {exc.code}: {exc.read().decode(errors='replace')}", file=sys.stderr)
        return 1
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
