"""libvirt/QMP backend: the only part of vmctl that touches a hypervisor.

Layout:
- qmp.py         pure event -> QMP encoding (no libvirt import)
- connection.py  libvirt connection, screenshot, QMP passthrough (imports libvirt)
- emitter.py     replays a humanizer Script on schedule via a Transport
- session.py     per-VM state: pointer position, lock, humanizer, emitter
"""
from .connection import QMPError, VMError
from .emitter import Emitter

__all__ = ["Emitter", "QMPError", "VMError", "qmp"]
