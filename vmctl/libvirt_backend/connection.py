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


def domain_running(uri: str, name: str) -> bool:
    """Cheap liveness probe for the VM list (does not build a Session)."""
    import libvirt

    try:
        conn = libvirt.open(uri)
    except libvirt.libvirtError:
        return False
    try:
        return conn.lookupByName(name).isActive()
    except libvirt.libvirtError:
        return False
    finally:
        conn.close()


class LibvirtTransport:
    """A live libvirt domain, opened lazily and reused.

    ``width``/``height`` are the guest display size the planner should assume.
    They are fixed at construction (the host pins the display; see README)
    rather than discovered per call, so a screenshot and the input that
    follows it always agree on the coordinate system.
    """

    def __init__(self, uri: str, name: str, width: int, height: int,
                 vnc_socket: str | None = None) -> None:
        self.uri = uri
        self.name = name
        self.width = width
        self.height = height
        # Explicit VNC unix socket for capture under accel3d. None = discover
        # it from the live domain XML when (and only when) screendump fails.
        self.vnc_socket = vnc_socket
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
        import libvirt_qemu

        try:
            # The qemu-passthrough calls are NOT virDomain methods; they live
            # in the separate libvirt_qemu module as plain functions. Flags:
            # 0 = DEFAULT (QMP passthrough); the constant lives on the C
            # module, not on libvirt, so use the literal.
            raw = libvirt_qemu.qemuMonitorCommand(self._dom, command, 0)
        except Exception as exc:
            raise QMPError(f"{self.name}: QMP command failed: {exc}") from exc
        if raw is None:
            # The C wrapper returns None on failure instead of raising.
            raise QMPError(f"{self.name}: QMP command failed (no reply)")
        try:
            reply = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise QMPError(f"{self.name}: unparseable QMP reply {raw!r}") from exc
        if isinstance(reply, dict) and "error" in reply:
            raise QMPError(f"{self.name}: QMP error: {reply['error']}")
        return reply

    def screenshot(self) -> bytes:
        try:
            return self._screendump()
        except VMError as exc:
            if "no surface" not in str(exc):
                raise
            # GL scanout (accel3d): QEMU has no 2D surface to dump. QEMU's
            # egl-headless display reads the GL frame back inside QEMU and a
            # paired VNC server serves it, so grab the frame that way.
            return self._vnc_capture()

    def _screendump(self) -> bytes:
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

    # -- capture under GL (accel3d) -------------------------------------------

    def _vnc_capture(self) -> bytes:
        import asyncio

        from .vnc import capture_png

        target: str | int
        if self.vnc_socket:
            target = self.vnc_socket          # explicit TOML override: direct connect
        else:
            # Preferred: get the connection FD from libvirt itself. The socket
            # is root-owned under /var/lib/libvirt/qemu/domain-<id>/, but the
            # libvirt connection already carries the user's rights, and
            # openGraphicsFD dups the connected socket across it. No perms to
            # manage. Index: graphics order is [spice, egl-headless, vnc]; use
            # the live XML so we know where VNC actually is.
            self._open()
            idx = self._vnc_graphics_index()
            if idx is None:
                raise VMError(
                    f"{self.name}: screendump has no surface (3D acceleration on) "
                    "and the VM has no VNC graphics. Add to the domain (and remove "
                    "<gl/> from spice -- libvirt forbids two OpenGL displays): "
                    "<graphics type='egl-headless'><gl rendernode='/dev/dri/by-path/...'/></graphics> "
                    "and <graphics type='vnc'><listen type='socket'/></graphics>"
                )
            try:
                target = self._dom.openGraphicsFD(idx)
            except Exception as exc:
                # Binding lacks the method, or the daemon refused (e.g. pre-1.2.8).
                # Fall back to a direct socket connect, which needs file perms.
                sock = vnc_socket_from_xml(self._dom.XMLDesc(0))
                if not sock:
                    raise VMError(
                        f"{self.name}: openGraphicsFD unavailable ({exc}) and no "
                        "VNC unix socket found in the live XML"
                    ) from exc
                target = sock
        try:
            return asyncio.run(capture_png(target))
        except RuntimeError as exc:
            if "running event loop" in str(exc):
                raise VMError(f"{self.name}: VNC capture needs no running loop") from exc
            raise

    def _vnc_graphics_index(self) -> int | None:
        self._open()
        import re

        xml = self._dom.XMLDesc(0)
        for i, m in enumerate(re.finditer(r"<graphics\b[^>]*type\s*=\s*['\"]([^'\"]+)['\"]", xml)):
            if m.group(1) == "vnc":
                return i
        return None


def vnc_socket_from_xml(xml: str) -> str | None:
    """Unix socket path of a VNC graphics element in a libvirt domain XML.

    Handles both spellings libvirt emits: ``<graphics type='vnc' socket='...'/>``
    and ``<graphics type='vnc'><listen type='socket' socket='...'/></graphics>``.
    Returns None if there is no VNC server or it is not on a unix socket.
    """
    import re

    for m in re.finditer(r"<graphics\b([^>]*)>(.*?)</graphics>|<graphics\b([^>]*)/>",
                         xml, re.S):
        attrs = m.group(1) or m.group(3) or ""
        body = m.group(2) or ""
        if re.search(r"type\s*=\s*['\"]vnc['\"]", attrs) is None:
            continue
        sm = re.search(r"\bsocket\s*=\s*['\"]([^'\"]+)['\"]", attrs)
        if sm:
            return sm.group(1)
        lm = re.search(r"<listen\b[^>]*type\s*=\s*['\"]socket['\"][^>]*"
                       r"\bsocket\s*=\s*['\"]([^'\"]+)['\"]", body, re.S)
        if lm is None:
            # attribute order may be reversed
            lm = re.search(r"<listen\b[^>]*\bsocket\s*=\s*['\"]([^'\"]+)['\"]"
                           r"[^>]*type\s*=\s*['\"]socket['\"]", body, re.S)
        if lm:
            return lm.group(1)
    return None
