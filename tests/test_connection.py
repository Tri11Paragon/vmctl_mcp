import io
import pytest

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
