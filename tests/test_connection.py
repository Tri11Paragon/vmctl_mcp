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
                except Exception:
                    pass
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

    def isActive(self) -> bool:
        return True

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


def test_screenshot_aborts_when_screendump_fails(monkeypatch):
    # The exact host failure: 'screendump: no surface'. The stream must be
    # released (abort) and surfaced as VMError, not masked by a second error.
    stream = FakeStream(b"")
    t = _transport(monkeypatch, FakeDomain(stream, fail=True))
    with pytest.raises(VMError, match="no surface"):
        t.screenshot()
    assert stream.aborted and not stream.finished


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
