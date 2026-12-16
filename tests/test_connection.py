import io

from PIL import Image

from vmctl.libvirt_backend.connection import ppm_to_png


def _ppm(width, height, color=(255, 0, 0)):
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color)
    img.save(buf, format="PPM")
    return buf.getvalue()


def test_ppm_to_png_roundtrip():
    png = ppm_to_png(_ppm(4, 3))
    img = Image.open(io.BytesIO(png))
    assert img.format == "PNG"
    assert img.size == (4, 3)
    assert img.getpixel((0, 0)) == (255, 0, 0)


# -- LibvirtTransport.screenshot against a fake libvirt ------------------------
#
# The fake mirrors the REAL libvirt-python virStream API as read from
# libvirt-override-virStream.py: recv(n) -> bytes (b'' on EOF), recvAll(),
# finish(), abort(). There is deliberately NO close() and NO read(): the
# original implementation called stream.close(), which raised
# AttributeError on the host and masked the real error.

import sys
import types

import pytest

from vmctl.libvirt_backend.connection import LibvirtTransport, VMError


class FakeStream:
    """Stands in for libvirt.virStream. Same surface, same semantics."""

    def __init__(self, payload: bytes, fail_recv: bool = False):
        self._payload = payload
        self._fail_recv = fail_recv
        self.finished = False
        self.aborted = False
        self.received = 0

    def recv(self, nbytes: int) -> bytes:
        if self._fail_recv:
            # Real virStream.recv raises libvirtError on a transport failure.
            raise FakeLibvirtError("end of file while reading")
        chunk, self._payload = self._payload[:nbytes], self._payload[nbytes:]
        self.received += len(chunk)
        return chunk

    def recvAll(self, handler, opaque) -> None:
        # Mirrors libvirt-override-virStream.py: loop on recv, abort on error.
        while True:
            got = self.recv(1024 * 1024)
            if len(got) == 0:
                break
            try:
                handler(self, got, opaque)
            except BaseException:
                try:
                    self.abort()
                except OSError:
                    pass  # abort failure must not mask the handler's error
                raise

    def finish(self) -> int:
        self.finished = True
        return 0

    def abort(self) -> int:
        self.aborted = True
        return 0


class FakeLibvirtError(Exception):
    pass


class FakeDomain:
    def __init__(self, stream: FakeStream, mime: str = "image/x-portable-pixmap",
                 fail: bool = False):
        self._stream = stream
        self._mime = mime
        self._fail = fail
        self.monitor_calls: list[str] = []
        self.monitor_reply: object = "{}"

    def isActive(self) -> bool:
        return True

    xml = "<domain><devices><graphics type='spice'/></devices></domain>"

    def XMLDesc(self, flags):
        return self.xml

    open_graphics_fd: object = None

    def openGraphicsFD(self, idx):
        if self.open_graphics_fd is None:
            raise RuntimeError("openGraphicsFD not supported by this daemon")
        return self.open_graphics_fd(idx)

    def screenshot(self, stream, screen_id, flags):
        assert stream is self._stream
        if self._fail:
            raise FakeLibvirtError("internal error: unable to execute QEMU command "
                                   "'screendump': no surface")
        return self._mime


class FakeConn:
    def __init__(self, dom):
        self._dom = dom
        self.streams = []

    def newStream(self):
        self.streams.append(self._dom._stream)
        return self._dom._stream

    def lookupByName(self, name):
        return self._dom

    def close(self):
        pass


def _install_fake_libvirt(dom, monkeypatch):
    mod = types.ModuleType("libvirt")
    mod.libvirtError = FakeLibvirtError
    mod.open = lambda uri: FakeConn(dom)
    monkeypatch.setitem(sys.modules, "libvirt", mod)

    qemu = types.ModuleType("libvirt_qemu")

    def qemuMonitorCommand(domain, cmd, flags):
        captured = getattr(domain, "monitor_calls", [])
        captured.append(cmd)
        domain.monitor_calls = captured
        return domain.monitor_reply
    qemu.qemuMonitorCommand = qemuMonitorCommand
    monkeypatch.setitem(sys.modules, "libvirt_qemu", qemu)


def _transport(monkeypatch, dom, width=4, height=3):
    _install_fake_libvirt(dom, monkeypatch)
    return LibvirtTransport("qemu:///system", "fake", width, height)


def test_screenshot_drains_stream_and_finishes(monkeypatch):
    payload = _ppm(4, 3)
    stream = FakeStream(payload)
    t = _transport(monkeypatch, FakeDomain(stream))
    png = t.screenshot()
    assert png.startswith(b"\x89PNG")
    assert stream.finished and not stream.aborted
    assert stream.received == len(payload)


def test_screenshot_no_surface_without_vnc_is_actionable(monkeypatch):
    # The exact host failure: 'screendump: no surface' (accel3d on). The
    # stream must be released (abort) and, with no VNC server to fall back
    # to, the error must say how to fix it -- not masked by a second error.
    stream = FakeStream(b"")
    t = _transport(monkeypatch, FakeDomain(stream, fail=True))
    with pytest.raises(VMError, match="egl-headless"):
        t.screenshot()
    assert stream.aborted and not stream.finished


def test_screenshot_no_surface_falls_back_to_vnc(monkeypatch, tmp_path):
    # accel3d on + egl-headless + VNC on a unix socket: screendump fails with
    # 'no surface', the socket is discovered from the LIVE domain XML, and
    # the frame comes back through the VNC client (exercised for real here
    # against the RFC-shaped fake server from test_vnc).
    import asyncio
    import sys
    import threading
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    import test_vnc as T

    sock = str(tmp_path / "vnc.sock")

    # The transport runs the VNC client in its own asyncio.run() loop, so the
    # fake server must live in a separate thread with its own loop.
    # (openGraphicsFD stays unsupported on the fake domain -> exercises the
    # direct-socket fallback.)
    ready = threading.Event()
    holder = {}

    def serve():
        async def go():
            holder["srv"] = await T.run_server(sock)
            ready.set()
            async with holder["srv"].srv:
                await holder["srv"].srv.serve_forever()

        try:
            asyncio.run(go())
        except asyncio.CancelledError:
            # srv.close() from the test thread cancels serve_forever: that is
            # the shutdown path, not an error. Swallow it so the thread exits
            # cleanly and pytest's unhandled-thread-exception hook stays quiet.
            pass

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    assert ready.wait(5.0), "fake VNC server did not start"
    try:
        dom = FakeDomain(FakeStream(b""), fail=True)
        dom.xml = f"""<domain><devices>
            <graphics type='spice'><gl enable='yes'/></graphics>
            <graphics type='egl-headless'/>
            <graphics type='vnc' socket='{sock}'/>
            </devices></domain>"""
        t = _transport(monkeypatch, dom)
        png = t.screenshot()
    finally:
        holder["srv"].srv.close()
    assert png.startswith(b"\x89PNG")


def test_screenshot_uses_openGraphics_fd_when_available(monkeypatch, tmp_path):
    # Preferred path on real libvirt: no socket perms needed at all. The fake
    # domain hands out a real connected socketpair FD; the client must use it
    # instead of connecting to the path.
    import asyncio
    import socket
    import sys
    import threading
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    import test_vnc as T

    sock = str(tmp_path / "vnc-fd.sock")
    ready = threading.Event()
    holder = {}

    def serve():
        async def go():
            holder["srv"] = await T.run_server(sock)
            ready.set()
            async with holder["srv"].srv:
                await holder["srv"].srv.serve_forever()

        try:
            asyncio.run(go())
        except asyncio.CancelledError:
            # srv.close() from the test thread cancels serve_forever: that is
            # the shutdown path, not an error. Swallow it so the thread exits
            # cleanly and pytest's unhandled-thread-exception hook stays quiet.
            pass

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    assert ready.wait(5.0)

    # A client socket already connected to the server stands in for the FD
    # libvirt would pass: same type (unix stream), same semantics.
    client_side = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client_side.connect(sock)
    fd = client_side.fileno()

    try:
        dom = FakeDomain(FakeStream(b""), fail=True)
        dom.xml = """<domain><devices>
            <graphics type='spice'/>
            <graphics type='egl-headless'/>
            <graphics type='vnc'><listen type='socket' socket='/unused'/></graphics>
            </devices></domain>"""
        dom.open_graphics_fd = lambda idx: fd
        t = _transport(monkeypatch, dom)
        png = t.screenshot()
    finally:
        holder["srv"].srv.close()
        # client_side's fd is closed by the VNC client itself (it owns the FD
        # once handed over, same as with a real openGraphicsFD).
    assert png.startswith(b"\x89PNG")


def test_qmp_uses_libvirt_qemu_module(monkeypatch):
    # Regression: the qemu-passthrough calls are module functions in
    # libvirt_qemu, NOT virDomain methods -- calling
    # dom.qemuMonitorCommand raises AttributeError on real libvirt.
    import json as _json
    dom = FakeDomain(FakeStream(b""))
    dom.monitor_reply = _json.dumps({"return": {"x": 1}})
    t = _transport(monkeypatch, dom)
    reply = t.qmp('{"execute":"query-status"}')
    assert reply == {"return": {"x": 1}}
    assert dom.monitor_calls == ['{"execute":"query-status"}']


def test_qmp_module_returning_none_is_clean_error(monkeypatch):
    dom = FakeDomain(FakeStream(b""))
    dom.monitor_reply = None          # the C wrapper signals failure this way
    t = _transport(monkeypatch, dom)
    with pytest.raises(Exception, match="no reply"):
        t.qmp('{"execute":"whatever"}')


def test_vnc_socket_discovery_both_spellings():
    from vmctl.libvirt_backend.connection import vnc_socket_from_xml
    assert vnc_socket_from_xml(
        "<graphics type='vnc' socket='/run/a.sock'/>") == "/run/a.sock"
    assert vnc_socket_from_xml(
        "<graphics type='vnc'><listen type='socket' socket='/run/b.sock'/>"
        "</graphics>") == "/run/b.sock"
    assert vnc_socket_from_xml(
        "<graphics type='vnc'><listen socket='/run/c.sock' type='socket'/>"
        "</graphics>") == "/run/c.sock"
    # not VNC, or VNC on TCP: no socket to return
    assert vnc_socket_from_xml("<graphics type='spice' socket='/run/x'/>") is None
    assert vnc_socket_from_xml("<graphics type='vnc' port='5900'/>") is None
    assert vnc_socket_from_xml("") is None


def test_screenshot_midstream_failure_is_vmerror(monkeypatch):
    stream = FakeStream(b"partial", fail_recv=True)
    t = _transport(monkeypatch, FakeDomain(stream))
    with pytest.raises(VMError, match="stream failed"):
        t.screenshot()


def test_screenshot_passthrough_png_mime(monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), (1, 2, 3)).save(buf, format="PNG")
    stream = FakeStream(buf.getvalue())
    t = _transport(monkeypatch, FakeDomain(stream, mime="image/png"), width=2, height=2)
    assert t.screenshot() == buf.getvalue()


def test_fake_stream_has_no_close():
    # Guards the fake itself: if close() ever appears here, the test above
    # stops proving anything about the real API.
    assert not hasattr(FakeStream(b""), "close")
