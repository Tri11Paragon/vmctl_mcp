#!/usr/bin/env python3
"""One-shot RFB wire dumper: handshake against a live VM's VNC and print
every byte exchanged, so desyncs are obvious. Run on the host:

    cd ~/Documents/code/python/libvirt_agent_tools
    nix develop -c python tools/vnc_probe.py   # or any python with libvirt
"""
import re
import socket
import struct
import sys

import libvirt

VM = sys.argv[1] if len(sys.argv) > 1 else "nixos_ai"

conn = libvirt.open("qemu:///system")
dom = conn.lookupByName(VM)
xml = dom.XMLDesc(0)
idx = None
for i, m in enumerate(re.finditer(r"<graphics\b[^>]*type\s*=\s*['\"]([^'\"]+)['\"]", xml)):
    print(f"graphics[{i}] = {m.group(1)}")
    if m.group(1) == "vnc":
        idx = i
if idx is None:
    sys.exit("VM has no VNC graphics")
fd = dom.openGraphicsFD(idx)
print(f"openGraphicsFD({idx}) -> fd {fd}")
sk = socket.socket(fileno=fd)


def rx(n, label):
    buf = b""
    while len(buf) < n:
        chunk = sk.recv(n - len(buf))
        if not chunk:
            print(f"<< {label}: EOF after {len(buf)}B")
            return buf
        buf += chunk
    print(f"<< {label} ({len(buf)}B): {buf.hex()}  {buf!r}")
    return buf


intro = rx(12, "version")
sk.sendall(b"RFB 003.008\n")
n = rx(1, "n-security-types")[0]
types = rx(n, "security-types")
sk.sendall(bytes([1]))
rx(4, "security-result")
sk.sendall(b"\x01")
si = rx(4, "width+height")
w, h = struct.unpack(">HH", si)
pf = rx(16, "server-pixel-format")
bpp, depth, be, tc, mr, mg, mb, sr, sg, sb = struct.unpack(">BBBBHHHBBB3x", pf)
print(f"   server PF: bpp={bpp} depth={depth} be={be} tc={tc} "
      f"max={mr},{mg},{mb} shift={sr},{sg},{sb}")
nl = struct.unpack(">I", rx(4, "name-len"))[0]
name = rx(nl, "name")
print(f"   framebuffer {w}x{h}, name={name!r}")

# SetPixelFormat: 32bpp, LE, true-colour, shifts r16 g8 b0 (QEMU's x8r8g8b8)
sk.sendall(b"\x00\x00\x00\x00"
           + bytes([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0]))
# SetEncodings: count=1, raw
sk.sendall(b"\x02\x00" + struct.pack(">H", 1) + struct.pack(">i", 0))
# FramebufferUpdateRequest: non-incremental, full screen (10 bytes total)
sk.sendall(b"\x03\x00" + struct.pack(">HHHH", 0, 0, w, h))

for i in range(8):
    t = rx(1, f"byte[{i}]")[0]
    if t == 0:
        hdr = rx(15, "  FBU: pad + nrects + rect0 header")
        nrects = struct.unpack(">H", hdr[1:3])[0]
        x, y, rw, rh, enc = struct.unpack(">HHHHi", hdr[3:15])
        print(f"  FBU nrects={nrects}; rect0 x={x} y={y} w={rw} h={rh} enc={enc}")
        if enc == 0 and rw * rh * 4 <= 1 << 20:
            rx(rw * rh * 4, "  rect0 raw pixels")
        else:
            print("  stopping rect walk (non-raw or huge)")
            break
    elif t == 1:
        hdr = rx(5, "  SetColourMapEntries header")
        ncol = struct.unpack(">H", hdr[3:5])[0]
        rx(ncol * 6, "  colour entries")
    elif t == 2:
        print("  Bell")
    elif t == 3:
        hdr = rx(7, "  ServerCutText header")
        ln = struct.unpack(">I", hdr[3:7])[0]
        rx(ln, "  cut text")
    elif t == 255:
        hdr = rx(3, "  QEMU ext: msg + subtype")
        sub = struct.unpack(">H", hdr[1:3])[0]
        print(f"  QEMU ext message={hdr[0]} subtype={sub}")
        if sub == 2:
            ln = struct.unpack(">I", rx(4, "  audio len"))[0]
            rx(ln, "  audio bytes")
    else:
        print(f"  !! unknown type {t:#04x}; next 32 bytes:")
        rx(32, "  peek")
