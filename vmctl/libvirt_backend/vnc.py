"""Minimal RFB (VNC) client for grabbing a single framebuffer as PNG.

Why this exists: QEMU's ``screendump`` only works when the console scanout
is a 2D surface. With ``accel3d='yes'`` the scanout is a GL texture/dmabuf
and QEMU answers ``no surface`` -- for virsh and QMP alike. QEMU's
``egl-headless`` display does the GL readback *inside QEMU* and publishes
the result as a 2D surface that a paired VNC server serves. So under 3D
acceleration the way to get pixels out is a VNC client, and this is one.

Scope, deliberately narrow:
- RFB 3.8 only (QEMU speaks it; it is what modern servers offer).
- Security type "None" (1). No password, no TLS. The transport is a unix
  socket owned by the hypervisor, so authentication is filesystem perms.
- Raw encoding only. One full, non-incremental update. No cursor, no
  clipboard, no input, no continuous stream.
- Depends only on asyncio and Pillow.

Protocol cross-checked against RFC 6143 and asyncvnc's implementation.
"""
from __future__ import annotations

import asyncio
import io
import socket
import struct

from .connection import VMError

ENCODING_RAW = 0
SECURITY_NONE = 1


class VNCError(VMError):
    """The VNC handshake or framebuffer read failed."""


DEBUG = __import__("os").environ.get("VMCTL_VNC_DEBUG") == "1"


def _dbg(msg: str) -> None:
    if DEBUG:
        import sys

        print(f"vmctl-vnc: {msg}", file=sys.stderr)


async def capture_png(path: str | int, timeout: float = 5.0) -> bytes:
    """Grab one frame from a QEMU VNC server as PNG bytes.

    ``path`` is either a unix socket path, or an already-connected FD (the
    integer) handed over by libvirt's openGraphicsFD -- which is how vmctl
    gets past socket permissions: the libvirt connection already carries
    the user's rights, and the FD is duplicated across the wire.
    """
    if isinstance(path, int):
        reader, writer = await asyncio.open_connection(
            sock=socket.socket(fileno=path))
        sock_label = f"graphicsfd {path}"
    else:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(path), timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            raise VNCError(f"VNC connect {path}: {exc}") from exc
        sock_label = str(path)
    try:
        return await asyncio.wait_for(_handshake_and_read(reader, writer), timeout)
    except asyncio.TimeoutError as exc:
        raise VNCError(f"VNC capture {sock_label}: timed out") from exc
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _exact(reader: asyncio.StreamReader, n: int) -> bytes:
    try:
        return await reader.readexactly(n)
    except (asyncio.IncompleteReadError, ConnectionResetError) as exc:
        raise VNCError(f"VNC server closed the connection early ({exc})") from exc


async def _handshake_and_read(reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter) -> bytes:
    # -- version ------------------------------------------------------------
    intro = await _exact(reader, 12)
    if intro[:4] != b"RFB ":
        raise VNCError(f"not a VNC server: {intro!r}")
    server_version = intro[4:11]
    if server_version not in (b"003.008", b"003.007", b"004.001", b"004.000"):
        # 3.3 is the only older one QEMU will not offer; 3.889 is a
        # QEMU-specific marker that means "I speak 3.8 if you do".
        if server_version != b"003.889":
            raise VNCError(f"unsupported RFB version {server_version!r}")
    writer.write(b"RFB 003.008\n")

    # -- security (3.8: server lists types, client picks one) ---------------
    n_types = (await _exact(reader, 1))[0]
    if n_types == 0:
        reason_len = struct.unpack(">I", await _exact(reader, 4))[0]
        raise VNCError("VNC server refused: "
                       + (await _exact(reader, reason_len)).decode(errors="replace"))
    types = await _exact(reader, n_types)
    if SECURITY_NONE not in types:
        raise VNCError("VNC server requires authentication; vmctl only does "
                       f"security 'None' (offered: {sorted(types)})")
    writer.write(bytes([SECURITY_NONE]))
    result = struct.unpack(">I", await _exact(reader, 4))[0]
    if result != 0:
        raise VNCError("VNC security handshake failed (server result "
                       f"{result}); use a VNC server with no password")

    # -- server init: framebuffer geometry + pixel format -------------------
    writer.write(b"\x01")                        # ClientInit: shared
    width, height = struct.unpack(">HH", await _exact(reader, 4))
    pf = await _exact(reader, 16)                # server pixel format
    (bpp, _depth, _be, _tc, _mr, _mg, _mb,
     _sr, _sg, _sb) = struct.unpack(">BBBBHHHBBB3x", pf)
    if bpp not in (8, 16, 32):
        raise VNCError(f"server pixel format has invalid bpp {bpp}; "
                       "not speaking RFB to a framebuffer")
    name_len = struct.unpack(">I", await _exact(reader, 4))[0]
    await _exact(reader, name_len)

    # Ask for 32bpp BGRA little-endian -- QEMU's native 2D surface layout
    # (PIXMAN_x8r8g8b8), so the raw bytes map straight onto Pillow's "RGBX".
    client_pf = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
    # SetPixelFormat: u8 type=0, 3 pad, PIXEL_FORMAT (RFC 6143 s7.5.1)
    writer.write(b"\x00\x00\x00\x00" + client_pf)
    # SetEncodings: u8 type=2, 1 pad, u16 count, s32 ids... (RFC 6143 s7.5.2)
    writer.write(b"\x02\x00" + struct.pack(">H", 1)
                 + struct.pack(">i", ENCODING_RAW))
    # FramebufferUpdateRequest: non-incremental, full screen
    writer.write(b"\x03\x00" + struct.pack(">HHHH", 0, 0, width, height))
    await writer.drain()

    # -- read one FramebufferUpdate, skipping unrelated server messages -----
    # QEMU pushes unsolicited messages any time: SetColourMapEntries, Bell
    # (guest console beep), ServerCutText (guest clipboard). RFC 6143 s7.6.
    img = bytearray(width * height * 4)
    covered = 0
    while covered < width * height:
        msg_type = (await _exact(reader, 1))[0]
        _dbg(f"msg type {msg_type} (covered {covered}/{width * height})")
        if msg_type == 0:                                    # FramebufferUpdate
            await _exact(reader, 1)                          # padding byte
            n_rects = struct.unpack(">H", await _exact(reader, 2))[0]
            if n_rects == 0:
                continue
            for _ in range(n_rects):
                x, y, w, h, enc = struct.unpack(">HHHHi", await _exact(reader, 12))
                if enc == -223:                              # DesktopSize resize
                    raise VNCError(
                        f"VNC framebuffer resized to {w}x{h} mid-capture; retry")
                if enc != ENCODING_RAW:
                    raise VNCError(f"server sent encoding {enc}; only raw is supported")
                data = await _exact(reader, w * h * 4)
                for row in range(h):
                    off = ((y + row) * width + x) * 4
                    img[off:off + w * 4] = data[row * w * 4:(row + 1) * w * 4]
                covered += w * h
        elif msg_type == 1:                                  # SetColourMapEntries
            # RFC 6143 s7.6.2: pad(1) + first(U16) + count(U16) = 5 bytes,
            # count included, then count*6 bytes of RGB triples.
            hdr = await _exact(reader, 5)
            n = struct.unpack(">H", hdr[3:5])[0]
            await _exact(reader, n * 6)
        elif msg_type == 2:                                  # Bell: no payload
            pass
        elif msg_type == 3:                                  # ServerCutText
            # RFC 6143 s7.6.4: pad(3) + length(U32) = 7 bytes, length included,
            # then that many text bytes.
            hdr = await _exact(reader, 7)
            n = struct.unpack(">I", hdr[3:7])[0]
            await _exact(reader, n)
        elif msg_type == 255:                                # QEMU extension
            # QEMU-private (not in the RFC): FF, subtype u8, then
            #  - AUDIO_END(0)/AUDIO_BEGIN(1): nothing more
            #  - AUDIO_DATA(2): u32 length + that many PCM bytes
            # Never requested by vmctl, but skip rather than die: QEMU may
            # push it if anything else on this connection enabled audio.
            # Layout (ui/vnc.c, vnc_write_u8/u16): FF, u8 message=1 (audio),
            # u16 subtype: 0 END, 1 BEGIN, 2 DATA. DATA adds u32 len + bytes.
            await _exact(reader, 1)                       # the u8 'audio' marker
            sub = struct.unpack(">H", await _exact(reader, 2))[0]
            _dbg(f"qemu audio subtype {sub}")
            if sub == 2:                                  # AUDIO_DATA
                n = struct.unpack(">I", await _exact(reader, 4))[0]
                await _exact(reader, n)
            # AUDIO_END(0) / AUDIO_BEGIN(1): nothing more
        else:
            # Dump the next bytes so a desync is diagnosable from the log.
            peek = await reader.read(32)
            _dbg(f"unexpected type {msg_type:#04x}; following bytes: {peek.hex()}")
            raise VNCError(
                f"unexpected VNC message type {msg_type} during capture "
                f"(next bytes: {peek.hex()})"
            )

    # -- to PNG ---------------------------------------------------------------
    # Requested format: 32bpp, little-endian, red-shift 16 / green 8 / blue 0.
    # A pixel value is R<<16|G<<8|B, so on the wire each pixel is [B, G, R, X].
    # Pillow's "BGRX" raw mode reads exactly that and swaps to RGB in C.
    from PIL import Image
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), bytes(img), "raw", "BGRX").save(
        buf, format="PNG")
    return buf.getvalue()
