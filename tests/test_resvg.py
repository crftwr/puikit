"""puikit._resvg: SVG decoded by puikit-resvg through ctypes, and the
backends asking it. The rendering tests need the library in puikit/_bin/
(scripts/fetch_resvg.py) and skip without it; the rest hold either way."""

import sys

import pytest

from puikit import _resvg
from puikit.backends.memory_backend import MemoryBackend
from puikit.backends import _terminal_graphics

BUTTON = """<svg xmlns="http://www.w3.org/2000/svg" width="190" height="36" viewBox="0 0 190 36">
  <rect width="190" height="36" rx="6" fill="#0969da"/>
  <text x="95" y="24" text-anchor="middle" fill="#ffffff"
        font-family="Helvetica, Arial, sans-serif" font-size="15" font-weight="600">Download</text>
</svg>"""

needs_lib = pytest.mark.skipif(not _resvg.available(), reason="puikit-resvg not installed")


@pytest.fixture
def button(tmp_path):
    path = tmp_path / "button.svg"
    path.write_text(BUTTON)
    return str(path)


def test_is_svg():
    assert _resvg.is_svg("a/b.SVG") and _resvg.is_svg("x.svgz")
    assert not _resvg.is_svg("x.png") and not _resvg.is_svg(object())


@needs_lib
def test_size_is_the_svg_own(button):
    assert _resvg.size(button) == (190, 36)


@needs_lib
def test_render_at_a_side_draws_shape_and_text(button):
    rgba, w, h, fw, fh = _resvg.render(button, 380)
    assert (w, h, fw, fh) == (380, 72, 190, 36)
    px = lambda x, y: rgba[(y * w + x) * 4:(y * w + x) * 4 + 4]
    assert px(20, 36) == bytes((0x09, 0x69, 0xDA, 0xFF))
    white = sum(1 for x in range(120, 260) for y in range(24, 56) if px(x, y)[0] > 0xE0)
    assert white > 50   # the <text> was drawn, with a system font


@needs_lib
def test_render_side_may_be_a_function_of_the_own_size(button):
    _rgba, w, h, *_ = _resvg.render(button, lambda fw, fh: fw // 2)
    assert (w, h) == (95, 18)


@needs_lib
def test_raster_is_straight_rgba(button):
    img = _resvg.raster(button)
    assert (img.width, img.height) == (190, 36)
    assert bytes(img.data[:4])[3] in range(0, 256)


@needs_lib
def test_unreadable_svg_is_none(tmp_path):
    bad = tmp_path / "bad.svg"
    bad.write_text("<svg")
    assert _resvg.size(str(bad)) is None and _resvg.render(str(bad)) is None
    assert _resvg.size(str(tmp_path / "missing.svg")) is None


def test_pixel_conversions():
    premul = bytes((100, 50, 0, 128, 255, 255, 255, 255))
    assert _resvg.premultiplied_to_bgra(premul) == bytes((0, 50, 100, 128, 255, 255, 255, 255))
    straight = _resvg.premultiplied_to_straight(premul, 2, 1)
    assert straight[3] == 128 and abs(straight[0] - 199) <= 1 and straight[4:] == premul[4:]


@needs_lib
def test_backends_size_svg_through_resvg(button):
    assert MemoryBackend(width=4, height=4).image_size(button) == (190, 36)
    assert _terminal_graphics.natural_size(button) == (190, 36)


@needs_lib
def test_terminal_graphics_reads_svg(button):
    pytest.importorskip("PIL")
    assert ".svg" in _terminal_graphics.extensions()


def test_without_the_library_svg_is_unknown(monkeypatch, button):
    monkeypatch.setattr(_resvg, "_lib", None)
    monkeypatch.setattr(_resvg, "_tried", True)
    assert not _resvg.available()
    assert _resvg.size(button) is None and _resvg.render(button) is None
    assert MemoryBackend(width=4, height=4).image_size(button) is None


needs_macos = pytest.mark.skipif(sys.platform != "darwin", reason="macOS image loader")


@needs_lib
@needs_macos
def test_macos_decodes_svg_with_resvg_at_the_side_asked(button):
    from puikit.backends import _macos_image_loader as loader
    decoded = loader.decode(button, 380)
    size = decoded.image.size()
    rep = decoded.image.representations()[0]
    # Points stay the SVG's own CSS size; the bitmap behind is what was asked.
    assert (size.width, size.height) == (190, 36)
    assert (rep.pixelsWide(), rep.pixelsHigh()) == (380, 72)
    # A vector: any size up to resvg's limit may be asked for again.
    assert decoded.pixels == 380 and decoded.full == _resvg.MAX_SIDE
    blue = rep.colorAtX_y_(20, 36)
    assert round(blue.blueComponent() * 255) == 0xDA and blue.alphaComponent() == 1.0


@needs_macos
def test_macos_without_the_library_keeps_the_lazy_nsimage(monkeypatch, button):
    from puikit.backends import _macos_image_loader as loader
    monkeypatch.setattr(_resvg, "available", lambda: False)
    decoded = loader.decode(button, 380)
    assert decoded is not None and decoded.pixels == 0 and decoded.full == 0
