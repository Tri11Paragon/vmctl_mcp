# This tool is 100% vibe coded with GLM 5.3 Flash. I have not manually reviewed the code, but have verified the tool works in Open WebUI as I expect. 
# Use at your own risk. 

# Example
I gave Qwen access to the machine with instructions to vandalize the canvas.
![example](example.png)

# vmctl

Humanized computer-use control of KVM/libvirt VMs, driven from Open WebUI.

An LLM in Open WebUI calls a `computer` tool. The tool talks to a small HTTP
server on the VM host (`vmctl serve`). The server plans every action as a
timed script of human-shaped input — curved mouse travel, keystrokes with a
real speed profile, bursty scrolling — and replays it into the guest over
QMP. Nothing is installed in the guest.

```
Open WebUI  ──HTTP──▶  vmctl serve (on the libvirt host)
   Tool                  │ plan: Humanizer (pure, seeded)  ──▶  Script
                         │ replay: Emitter (on schedule)   ──▶  QMP input-send-event
                         │ capture: libvirt screenshot      ──▶  PNG
                         ▼
                    libvirt / QEMU  ──▶  guest (NAT, no agent, no shared path needed)
```

## Why this shape

- **Planner and emitter are separate.** The planner never touches I/O: an
  action in, a `Script` of timestamped events out, deterministic for a given
  seed. That is what makes the humanizer unit-testable with no VM, and it
  keeps the 193-test suite running in `nix flake check`.
- **Host-side I/O only.** Screenshots come from libvirt's screenshot stream,
  or from the VM's VNC server when the VM has 3D acceleration (see below);
  input goes in as QMP `input-send-event` via `qemuMonitorCommand`. No guest
  agent, no shared folder, no in-guest tooling, no extra server between OWUI
  and the hypervisor.
- **The allowlist is the security boundary.** Only VMs named in the config can
  be driven, each with a pinned display size so the screenshot, the planner
  and the guest all agree on coordinates. There is no endpoint that accepts a
  raw monitor command.
- **The Tool is thin.** `owui/vmctl_tool.py` is stdlib-only (`urllib`) and
  exposes the Anthropic computer-use vocabulary, so prompts written for that
  tool work unchanged.

## The humanizer

Every action is planned, never sent as one atomic event.

| Action | Shape |
|---|---|
| mouse move / click | curved path (seeded min-jerk + lateral bow + small overshoot, or ABCurves if installed), then a 1–2 px scatter corrected onto the exact pixel, 50 ms settle, 60–180 ms hold |
| double click | same pixel, second press 85–170 ms after the first release |
| drag | travel to grab point, press, slower travel to release point, release |
| key combo | modifiers pressed first (20–60 ms lead), main key 40–90 ms, modifiers released in reverse |
| type | per-string speed ramp (below), word-level variation, per-key jitter; ≥500 chars → delivered without timing |
| scroll | bursts of 2–8 notches, 30–70 ms apart inside a burst, 80–320 ms between bursts, accel/decel at burst edges; exactly `amount` notches |

**Typing speed model.** The target speed depends only on the *string length*:
80 WPM at 0 chars rising linearly to 200 WPM at 500 chars, flat above. Within
a string, speed follows a fast start → dip → recovery curve: the first ~15
characters (a word or two) run at 200 WPM because people rattle off what they
already know, speed dips to 60 WPM around character 25, then climbs back to
the string's target by character 90. Each word then draws its own lognormal
multiplier (σ 0.22) and each key a smaller one (σ 0.10), so two words at the
same point in the curve never take the same time. The keydown-to-keydown
interval is 12 / WPM (5 chars per word); the key's hold lives *inside* that
interval, so realized WPM tracks the target (a calibration test pins this:
a 435-char string averages ≥80% of its 177 WPM target, the gap being the
intentional dip).

**Profiles.** `human` (default, the authored timing), `super-human` (same
shapes, ~3× faster, 400 WPM cap), `instant` (no timing: one event per action,
`type` becomes a single paste). The server picks a default; a tool call can
override per request unless `allow_profile_override = false`.

All timings live in frozen `Config` dataclasses; each declares its
`TIME_FIELDS`, and only those are scaled by a profile. Every planner is
seeded, so an action is reproducible.

**Paste, honestly.** There is no agent and no QMP clipboard write, so a
`Paste` event cannot be delivered as a real paste. The emitter re-types it
with zero timing in 256-event chunks. It is the one place "paste" means
"type fast". A real clipboard path would replace `Emitter._deliver_paste`.

## Layout

```
vmctl/
  humanize/     events.py typing.py scroll.py pointer.py keys.py profiles.py
  libvirt_backend/
                qmp.py        pure event -> QMP encoding (no libvirt import)
                connection.py the only module that imports libvirt
                emitter.py    replays a Script on schedule
                session.py    per-VM state: cursor, lock, humanizer, emitter
  config.py     TOML + env
  server.py     FastAPI
  cli.py        vmctl serve|list|screenshot|click|type|key|scroll|doctor
owui/vmctl_tool.py   the Open WebUI Tool
tests/          184 tests, no VM needed (fakes)
flake.nix       package, app, devShell, checks, NixOS module
```

## Quick start (on the host)

```sh
# 1. Build and run the test suite (no VM needed)
nix flake check

# 2. Allow one VM and start the server
export VMCTL_VMS="myvm:1280x800"
export VMCTL_TOKEN="$(openssl rand -hex 32)"
nix run . -- serve

# 3. In another shell, check the loop by hand
nix run . -- screenshot myvm /tmp/shot.png
nix run . -- click myvm 640 400
nix run . -- type myvm "hello"
# \n etc. arrive as literal backslashes in any POSIX shell; --escape turns
# them into real newline/tab (typed as Return/Tab):
nix run . -- type myvm --escape "line one\nline two\ttabbed"
```

### NixOS service (LAN)

```nix
services.vmctl = {
  enable = true;
  host = "0.0.0.0";            # listen on all interfaces (LAN)
  openFirewall = true;         # networking.firewall.allowedTCPPorts += 8400
  tokenFile = "/etc/vmctl/token.env";
  vms = [{ name = "nixos_ai"; width = 1280; height = 800; }];
};
```

Generate the token once. Secrets cannot live in the Nix store, so the
file itself is imperative -- that is the standard NixOS pattern for a
single secret without secret-management tooling (with agenix or
sops-nix, point `tokenFile` at their rendered path instead):

```sh
sudo install -m 700 -o root -g root -d /etc/vmctl
printf 'VMCTL_TOKEN=%s\n' "$(openssl rand -hex 32)"   | sudo tee /etc/vmctl/token.env > /dev/null
sudo chmod 400 /etc/vmctl/token.env
```

`root:root 400` is correct, not a mistake: systemd reads
`EnvironmentFile` as root before dropping to the service user, so the
`vmctl` user never needs read access to the token. Enable the module
and switch first -- the `vmctl` user/group are created by the module
itself (`users.users.vmctl` / `users.groups.vmctl`); they do not exist
before your first `nixos-rebuild` with `services.vmctl.enable = true`.

The service runs as the `vmctl` system user (member of `libvirtd`),
binds the configured host/port, and passes the token to the tool via
`Authorization: Bearer <token>`. Point the Open WebUI tool's
`VMCTL_URL`/`VMCTL_TOKEN` at `http://<host>:8400`.

### MCP wrapper (connectors, Claude Desktop, any MCP client)

The same operations are also exposed over the Model Context Protocol
(streamable HTTP) so MCP-native clients can drive the VMs without the
Open WebUI tool class:

```sh
VMCTL_URL=http://192.168.69.2:8400 VMCTL_TOKEN=... nix run .#vmctl-mcp
# listens on 127.0.0.1:8401; VMCTL_MCP_HOST/VMCTL_MCP_PORT to change
```

Point the Open WebUI connector at `http://<host>:8401/mcp`. The wrapper
is a thin translator: every tool call is one authenticated REST call to
the vmctl server, and it holds no VM state. Tool vocabulary is identical
to the OWUI tool (screenshot, click, type, key, scroll, ...).

Or as a NixOS service:

```nix
services.vmctl = {
  enable = true;
  vms = [ { name = "myvm"; width = 1280; height = 800; } ];
  tokenFile = /run/secrets/vmctl-token;   # contains VMCTL_TOKEN=...
  profile = "human";
};
```

### Config

TOML at `/etc/vmctl/config.toml` or `~/.config/vmctl/config.toml`; every
field can be overridden by env (`VMCTL_*`, env wins).

```toml
[server]
libvirt_uri = "qemu:///system"
token = "..."              # prefer tokenFile/env; empty = auth off (local only)
default_profile = "human"  # human | super-human | instant
host = "127.0.0.1"
port = 8400
allow_profile_override = true
settle_s = 0.0

[[vms]]
name = "myvm"
width = 1280
height = 800
```

| Env | Meaning |
|---|---|
| `VMCTL_VMS` | `name:WxH,name2:WxH` — the allowlist, no file needed |
| `VMCTL_TOKEN` | bearer token; empty disables auth |
| `VMCTL_PROFILE` | default profile |
| `VMCTL_HOST` / `VMCTL_PORT` | listen address |
| `VMCTL_URL` | (CLI) talk to a running server instead of libvirt directly |

**Pin the guest display.** `width`/`height` must match what the guest actually
renders (e.g. set a fixed mode in the guest's display config). If they drift,
clicks land in the wrong place.

## Wiring it into Open WebUI

1. **Install the Tool.** Admin → Settings → Tools → import
   `owui/vmctl_tool.py` (or paste it as a new Tool). It needs no packages.
2. **Set the Valves** on the Tool: `server_url` (where `vmctl serve`
   listens), `token`, `vm`, optional `profile`.
3. **Enable the Tool for the model** you want to drive the VM.
4. **Use a vision model** for the screenshot to mean anything. The Tool
   returns the screenshot as a PNG data URI; Open WebUI's middleware lifts
   data-URI images out of tool results and hands them to the model as an
   image part. This works in both *default* and *native* function-calling
   mode because it is post-processing on the tool result. (Do not switch to
   `__event_emitter__` "message" events for images: native mode overwrites
   them — OWUI discussion #17758.)
5. **Timeouts.** Humanized actions take real time: a 400-char type is ~30 s
   at `human`. Open WebUI's tool-server timeout (`AIOHTTP_CLIENT_TIMEOUT_TOOL_SERVER`)
   defaults to no limit, so this is fine by default; if you set it, keep it
   ≥ 120 s. The Tool's own `timeout_s` Valve defaults to 120 s.

Then prompt it like the Anthropic computer-use tool: "take a screenshot",
"click (640, 400)", "type 'hello'", "press ctrl+s", "scroll down 5".

## HTTP API

All endpoints except `/healthz` require `Authorization: Bearer <token>`.

| Method | Path | Body / query |
|---|---|---|
| GET | `/healthz` | — |
| GET | `/vms` | — |
| GET | `/vm/{vm}/screenshot` | → `image/png` |
| GET | `/vm/{vm}/cursor` | — |
| POST | `/vm/{vm}/move` | `?x=&y=` |
| POST | `/vm/{vm}/click` | `?x=&y=&button=left\|right\|middle` |
| POST | `/vm/{vm}/double_click` | `?x=&y=` |
| POST | `/vm/{vm}/drag` | `?x1=&y1=&x2=&y2=` |
| POST | `/vm/{vm}/type` | `{"text": "..."}` |
| POST | `/vm/{vm}/key` | `{"key": "ctrl+s"}` |
| POST | `/vm/{vm}/scroll` | `{"direction": "down", "amount": 5}` |

Any action accepts `?profile=human|super-human|instant`. Unknown VM → 404
before libvirt is touched; VM down → 404; QMP rejected → 502.

## Status: what is and isn't verified

**Verified here (no hypervisor available):** 184 unit tests covering the
planners' timing models and determinism, QMP encoding, emitter scheduling and
paste delivery, cursor tracking and per-VM serialization, every HTTP endpoint,
auth, the allowlist, config precedence, the CLI over real HTTP, and the Tool
against a live server — including that its screenshot output matches Open
WebUI's extraction regex exactly.

**Host verification (NixOS, QEMU 10.2, libvirt).** `vmctl doctor` prints
these for each configured VM.

| Check | Status |
|---|---|
| `nix flake check` | ✅ passes (package builds, 193 tests run in the check phase) |
| Pointer routing (`info mice`) | ✅ the absolute tablet is the active device (`<input type='tablet' bus='virtio'>` in the test VM; USB works the same) |
| Tablet coordinate range | ✅ 0–32767 on both tablets (`INPUT_EVENT_ABS_MAX` / HID `Logical Maximum 0x7fff`), which is what `px_to_tablet` assumes |
| Vertical scroll | encodes as QMP `btn` `wheel-up`/`wheel-down` (the only form QEMU accepts) — needs a live run |
| Horizontal scroll | ❌ **not possible** on a QEMU tablet. Both `usb-tablet` and `virtio-tablet` expose a single wheel; `wheel-left/right` are unmapped in `hw/input/virtio-input-hid.c`. `left`/`right` are rejected with a 422 / a clear error instead of being sent and dropped. Use a drag or the scrollbar. |
| Screenshots under 3D acceleration | ✅ **solved without giving up `accel3d`.** `screendump` (and so `virsh screenshot`) *cannot* work under GL — the scanout is a texture, never a 2D surface; this is by design in QEMU. Instead, QEMU's `egl-headless` display reads the GL frame back *inside QEMU* (`egl_scanout_flush` → `egl_fb_read`) and publishes it as a 2D surface; a VNC server paired with it serves real GL-rendered pixels over a unix socket. vmctl tries `screendump` first and falls back to its own ~130-line RFB client (`libvirt_backend/vnc.py`, asyncio + Pillow, no new dependencies) — it discovers the socket from the live domain XML. Add to the VM (one shutdown/boot cycle): `<graphics type='egl-headless'/>` + `<graphics type='vnc'><listen type='socket'/></graphics>` (VNC socket auto-generated; or give `<listen type='socket' socket='/path'/>` a path and set `vnc_socket` in TOML). SPICE-GL keeps working alongside for your viewer (QEMU broadcasts the scanout to every listener). Set `vnc_socket` in TOML to override discovery. **Note:** libvirt forbids `spice gl='yes'` together with egl-headless ("multiple OpenGL displays") — move the rendernode onto the egl-headless `<gl>` element and remove `<gl/>` from spice. The guest's 3D is untouched either way: `virgl` comes from `accel3d` on the video device, not from any graphics element. |
| Guest keymap | key events are QEMU qcodes; the guest must be on a US layout for shifted characters to land as typed — needs a live run |
| Vision loop end to end | needs Open WebUI + a vision model |

## Known limits / next

- No typo simulation (deliberate; opt-in later).
- No clipboard: see "Paste, honestly" above.
- ABCurves is optional (`pip install .[curves]`); without it the seeded
  analytic fallback path is used. ABCurves is not a precision lander, which is
  why exact-pixel landings are enforced in `PointerPlanner` regardless.
- One server per host; multi-host means one vmctl per machine and Tools
  pointed at each. VM reset/snapshot per episode is phase 2.

## License

AGPL3.0.
