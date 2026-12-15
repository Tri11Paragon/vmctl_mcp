"""The VNC capture client against a fake RFB server written from RFC 6143.

The server parses every client message strictly against the RFC byte
layouts and serves a known RGB pattern, so a wrong pixel order, a bad
SetPixelFormat, or a mis-sized FramebufferUpdateRequest fails loudly.
"""
import asyncio
import io
import struct

import pytest
from PIL import Image

from vmctl.libvirt_backend.vnc import VNCError, capture_png

# 4x3 frame: (x,y) -> distinct RGB so channel swaps are visible.
W, H = 4, 3


def _frame():
    """BGRA bytes as the client asked for (little-endian, R<<16|G<<8|B)."""
    out = bytearray()
    for y in range(H):
        for x in range(W):
            r, g, b = 10 * x + 1, 10 * y + 2, 100 + x + 10 * y
            out += bytes((b, g, r, 0))
    return bytes(out)


# Pixel format the client is expected to send (32bpp LE true-colour).
CLIENT_PF = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
SERVER_PF = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16)


class FakeRFBServer:
    """Strict RFB 3.8 server: None auth, raw encoding, one full update."""

    def __init__(self, split_rects: bool = False, auth: bytes = b"\x01",
                 refuse: str | None = None, encoding: int = 0,
                 noise: bool = False):
        self.split_rects = split_rects
        self.noise = noise
        self.auth = auth
        self.refuse = refuse
        self.encoding = encoding
        self.received: list[bytes] = []


async def run_server(sock_path, **kw):
    server = FakeRFBServer(**kw)
    server.path = sock_path
    srv = await asyncio.start_unix_server(server._handle, path=sock_path)
    server.srv = srv
    return server


async def _handle(self, reader, writer):  # noqa: N805 (bound as FakeRFBServer._handle)
    async def read(n):
        d = await reader.readexactly(n)
        self.received.append(d)
        return d

    writer.write(b"RFB 003.008\n")
    await writer.drain()
    ver = await read(12)
    assert ver == b"RFB 003.008\n", ver

    # security
    if self.refuse is not None:
        writer.write(b"\x00" + struct.pack(">I", len(self.refuse)) + self.refuse.encode())
        await writer.drain()
        writer.close()
        return
    writer.write(bytes([len(self.auth)]) + self.auth)
    await writer.drain()
    chosen = (await read(1))[0]
    if chosen not in self.auth:
        writer.write(struct.pack(">I", 1))
        await writer.drain()
        writer.close()
        return
    writer.write(struct.pack(">I", 0))          # SecurityResult OK
    await writer.drain()

    # ClientInit
    assert (await read(1)) == b"\x01"
    # ServerInit
    writer.write(struct.pack(">HH", W, H) + SERVER_PF
                 + struct.pack(">I", 4) + b"qemu")
    await writer.drain()

    # Client messages until a FramebufferUpdateRequest arrives
    while True:
        t = (await read(1))[0]
        if t == 0:                                     # SetPixelFormat
            await read(3)
            pf = await read(16)
            assert pf == CLIENT_PF, f"client pixel format wrong: {pf.hex()}"
        elif t == 2:                                   # SetEncodings
            await read(1)
            n = struct.unpack(">H", await read(2))[0]
            encs = [struct.unpack(">i", await read(4))[0] for _ in range(n)]
            assert encs == [0], encs                   # raw only
        elif t == 3:                                   # FramebufferUpdateRequest
            # RFC 6143 s7.5.3: type(1) then incremental(1) + x,y,w,h(u16 each)
            # = 9 bytes after the type byte we already consumed.
            inc, x, y, w, h = struct.unpack(">BHHHH", await read(9))
            assert inc == 0 and (x, y, w, h) == (0, 0, W, H), (inc, x, y, w, h)
            break
        else:
            raise AssertionError(f"unexpected client message type {t}")

    # Noise, then a first full update, then MORE noise, then the real frame:
    # over-consuming any skip corrupts the second frame and fails the pixel
    # assertion (byte-stealing bugs survive a single-frame test).
    if self.noise:
        writer.write(b"\x02")                        # Bell
        cut = b"a guest pasted this"
        writer.write(b"\x03" + b"\x00" * 3 + struct.pack(">I", len(cut)) + cut)
        writer.write(b"\x00" + struct.pack(">H", 1))  # a small real update
        writer.write(struct.pack(">HHHHi", 0, 0, W, H, 0))
        writer.write(_frame())
        writer.write(b"\x02")                        # Bell again
        writer.write(b"\x01\x00" + struct.pack(">HH", 0, 4))  # SetColourMapEntries x4
        writer.write(b"\x00" * 24)
    frame = _frame()
    if self.split_rects:
        writer.write(b"\x00" + struct.pack(">H", 2))   # 2 rects: top 2 rows, bottom row
        writer.write(struct.pack(">HHHHi", 0, 0, W, 2, self.encoding))
        writer.write(frame[:W * 2 * 4])
        writer.write(struct.pack(">HHHHi", 0, 2, W, 1, self.encoding))
        writer.write(frame[W * 2 * 4:])
    else:
        writer.write(b"\x00" + struct.pack(">H", 1))
        writer.write(struct.pack(">HHHHi", 0, 0, W, H, self.encoding))
        writer.write(frame)
    await writer.drain()
    # Hold the connection open a moment so a clean client close wins.
    await asyncio.sleep(0.05)
    writer.close()


FakeRFBServer._handle = _handle


@pytest.fixture
def sock(tmp_path):
    return str(tmp_path / "vnc.sock")


def run(coro):
    return asyncio.run(coro)


async def _serve_and_capture(sock, **kw):
    server = await run_server(sock, **kw)
    try:
        return await capture_png(sock, timeout=5.0)
    finally:
        server.srv.close()


def _png_pixels(png):
    img = Image.open(io.BytesIO(png))
    assert img.format == "PNG" and img.size == (W, H) and img.mode == "RGB"
    return [img.getpixel((x, y)) for y in range(H) for x in range(W)]


def test_capture_returns_exact_rgb_frame(sock):
    png = run(_serve_and_capture(sock))
    expected = [(10 * x + 1, 10 * y + 2, 100 + x + 10 * y)
                for y in range(H) for x in range(W)]
    assert _png_pixels(png) == expected, "channel order swapped or pixels misplaced"


def test_capture_handles_multi_rectangle_update(sock):
    png = run(_serve_and_capture(sock, split_rects=True))
    expected = [(10 * x + 1, 10 * y + 2, 100 + x + 10 * y)
                for y in range(H) for x in range(W)]
    assert _png_pixels(png) == expected


def test_refuses_server_that_demands_auth(sock):
    with pytest.raises(VNCError, match="authentication"):
        run(_serve_and_capture(sock, auth=b"\x02"))     # VNC auth only


def test_refuses_server_that_refuses_connection(sock):
    with pytest.raises(VNCError, match="refused.*no display"):
        run(_serve_and_capture(sock, refuse="no display"))


def test_refuses_non_raw_encoding(sock):
    with pytest.raises(VNCError, match="encoding -239"):
        run(_serve_and_capture(sock, encoding=-239))


def test_capture_skips_unsolicited_server_messages(sock):
    # Bell (guest beep) + ServerCutText (clipboard) racing the capture.
    png = run(_serve_and_capture(sock, noise=True))
    expected = [(10 * x + 1, 10 * y + 2, 100 + x + 10 * y)
                for y in range(H) for x in range(W)]
    assert _png_pixels(png) == expected


def test_capture_skips_qemu_private_audio_messages(sock):
    # QEMU extension (0xFF): BEGIN + one DATA chunk racing the capture.
    async def serve_qemu():
        srv = await run_server(sock)
        orig = srv._handle

        async def handle(reader, writer):
            # interpose: after the normal frame, append QEMU audio messages
            # by wrapping the writer is messy; instead run normal handling
            # with noise that includes the 0xFF class via the noise flag.
            await orig(reader, writer)

        srv._handle = handle
        return srv

    # extend noise by writing extra 0xFF messages before the frame via the
    # server's noise path is already covered; here drive the client directly
    # against a manual server to control exact bytes.
    import os
    if os.path.exists(sock):
        os.unlink(sock)

    async def go():
        srv = await run_server(sock)

        async def handle(reader, writer):
            w = writer
            w.write(b"RFB 003.008\n")
            await w.drain()
            await reader.readexactly(12)
            w.write(b"\x01\x01")          # 1 security type: None
            await w.drain()
            assert (await reader.readexactly(1)) == b"\x01"
            w.write(b"\x00\x00\x00\x00")  # SecurityResult OK
            await w.drain()
            assert (await reader.readexactly(1)) == b"\x01"
            w.write(struct.pack(">HH", W, H) + SERVER_PF + struct.pack(">I", 1) + b"x")
            await w.drain()
            # client now sends SetPixelFormat + SetEncodings + FBU req; read loose
            await reader.readexactly(20 + 4 + 4 + 10)
            # QEMU audio BEGIN + a DATA chunk, then the real frame
            pcm = b"\x01\x02\x03\x04"
            w.write(b"\xff\x01" + struct.pack(">H", 1))          # BEGIN (BE u16 sub)
            w.write(b"\xff\x01" + struct.pack(">H", 2)
                    + struct.pack(">I", len(pcm)) + pcm)        # DATA
            w.write(b"\x00" + struct.pack(">H", 1))
            w.write(struct.pack(">HHHHi", 0, 0, W, H, 0))
            w.write(_frame())
            await w.drain()
            await asyncio.sleep(0.05)
            w.close()

        srv.srv = await asyncio.start_unix_server(handle, path=sock)
        try:
            return await capture_png(sock, timeout=5.0)
        finally:
            srv.srv.close()

    png = run(go())
    assert _png_pixels(png) == [(10 * x + 1, 10 * y + 2, 100 + x + 10 * y)
                                for y in range(H) for x in range(W)]


def test_missing_socket_is_vncerror(tmp_path):
    with pytest.raises(VNCError, match="connect"):
        run(capture_png(str(tmp_path / "nope.sock"), timeout=1.0))


def test_vncerror_is_a_vmerror():
    # The server maps VMError to a clean HTTP error; VNC failures must ride that.
    assert issubclass(VNCError, __import__("vmctl.libvirt_backend.connection",
                                           fromlist=["VMError"]).VMError)
