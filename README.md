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
  keeps the 159-test suite running in `nix flake check`.
- **Host-side I/O only.** Screenshots come from libvirt's screenshot stream;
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
tests/          159 tests, no VM needed (fakes)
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
```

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

**Verified here (no hypervisor available):** 159 unit tests covering the
planners' timing models and determinism, QMP encoding, emitter scheduling and
paste delivery, cursor tracking and per-VM serialization, every HTTP endpoint,
auth, the allowlist, config precedence, the CLI over real HTTP, and the Tool
against a live server — including that its screenshot output matches Open
WebUI's extraction regex exactly.

**Not verifiable from this container — needs the host.** `vmctl doctor` prints
these commands for each configured VM:

1. `nix flake check` — the flake has never been evaluated (no nix here).
2. **libvirt screenshot under virtio-gpu + accel3d.** `virsh screenshot` and
   `vmctl screenshot` must both return a valid image at the pinned size.
3. **Pointer device routing.** `info mice` must show the USB tablet as the
   *active* absolute device, otherwise abs events go nowhere.
4. **Horizontal scroll.** `wheel` with axis `x` on a USB tablet is unverified
   in QEMU; vertical (`y`) is standard. If `x` is dropped, `left`/`right`
   scroll need a different mechanism.
5. **Guest keymap.** Key events use QEMU qcodes (`spc`, `ret`, `shift+a`).
   The guest must be on a US layout for shifted characters to land as typed.
6. **The vision loop end to end**: a screenshot reaching the model as an
   image and the model's next click landing on the right pixel.

## Known limits / next

- No typo simulation (deliberate; opt-in later).
- No clipboard: see "Paste, honestly" above.
- ABCurves is optional (`pip install .[curves]`); without it the seeded
  analytic fallback path is used. ABCurves is not a precision lander, which is
  why exact-pixel landings are enforced in `PointerPlanner` regardless.
- One server per host; multi-host means one vmctl per machine and Tools
  pointed at each. VM reset/snapshot per episode is phase 2.

## License

MIT.
