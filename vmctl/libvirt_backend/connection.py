"""libvirt connection: screenshots and QMP passthrough, nothing else.

This is the only module that imports libvirt, so everything downstream can be
tested against a fake. All calls here are blocking; callers run them in a
thread (see emitter.py).
"""
from __future__ import annotations

import io
import json
from typing import Protocol


class QMPError(RuntimeError):
    """QEMU rejected a monitor command, or the monitor was unreachable."""


class VMError(RuntimeError):
    """The VM does not exist, is not running, or refused the operation."""


class Transport(Protocol):
    """What the emitter needs from a VM connection."""

    name: str
    width: int
    height: int

    def qmp(self, command: str) -> dict:
        """Run one QMP command (JSON string) and return the parsed reply."""
        ...

    def screenshot(self) -> bytes:
        """Return the current display as PNG bytes."""
        ...


def ppm_to_png(ppm: bytes) -> bytes:
    """PPM (P6) bytes from libvirt's screenshot stream -> PNG bytes."""
    from PIL import Image

    img = Image.open(io.BytesIO(ppm))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class LibvirtTransport:
    """A live libvirt domain, opened lazily and reused.

    ``width``/``height`` are the guest display size the planner should assume.
    They are fixed at construction (the host pins the display; see README)
    rather than discovered per call, so a screenshot and the input that
    follows it always agree on the coordinate system.
    """

    def __init__(self, uri: str, name: str, width: int, height: int) -> None:
        self.uri = uri
        self.name = name
        self.width = width
        self.height = height
        self._conn = None
        self._dom = None

    # -- lifecycle ----------------------------------------------------------

    def _open(self):
        if self._dom is not None:
            return
        import libvirt  # imported here so the rest of the package tests without it

        try:
            self._conn = libvirt.open(self.uri)
        except libvirt.libvirtError as exc:
            raise VMError(f"cannot connect to {self.uri}: {exc}") from exc
        try:
            self._dom = self._conn.lookupByName(self.name)
        except libvirt.libvirtError as exc:
            self.close()
            raise VMError(f"no such domain {self.name!r}: {exc}") from exc
        if not self._dom.isActive():
            self.close()
            raise VMError(f"domain {self.name!r} is not running")

    def close(self) -> None:
        if self._dom is not None:
            self._dom = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    # -- Transport ----------------------------------------------------------

    def qmp(self, command: str) -> dict:
        self._open()
        import libvirt

        try:
            raw = self._dom.qemuMonitorCommand(
                command, flags=libvirt.VIR_DOMAIN_QEMU_MONITOR_COMMAND_DEFAULT
            )
        except Exception as exc:
            raise QMPError(f"{self.name}: QMP command failed: {exc}") from exc
        try:
            reply = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise QMPError(f"{self.name}: unparseable QMP reply {raw!r}") from exc
        if isinstance(reply, dict) and "error" in reply:
            raise QMPError(f"{self.name}: QMP error: {reply['error']}")
        return reply

    def screenshot(self) -> bytes:
        self._open()
        import libvirt

        stream = self._conn.newStream()
        try:
            # mimetype is an output param: libvirt tells us what it produced.
            mime = self._dom.screenshot(stream, 0, 0)
        except libvirt.libvirtError as exc:
            # Nothing has been transferred yet; abort releases the stream.
            stream.abort()
            raise VMError(f"{self.name}: screenshot failed: {exc}") from exc

        # Drain the stream. recvAll is the idiomatic blocking read: it loops
        # on recv() until the server signals EOF and calls abort() itself if
        # the handler raises. virStream has no close(); the stream is finished
        # with finish(), which must follow a complete transfer.
        chunks: list[bytes] = []

        def _sink(_stream, data: bytes, _opaque) -> None:
            chunks.append(data)

        try:
            stream.recvAll(_sink, None)
            stream.finish()
        except libvirt.libvirtError as exc:
            raise VMError(f"{self.name}: screenshot stream failed: {exc}") from exc
        raw = b"".join(chunks)
        if mime == "image/x-portable-pixmap":
            return ppm_to_png(raw)
        if mime == "image/png":
            return raw
        raise VMError(f"{self.name}: unsupported screenshot mime type {mime!r}")
