"""The macOS backend redraws only the rows whose drawing changed
(MacOSBackend._dirty_bands, xefm#1034). Pure display-list logic: no window."""

import pytest

pytest.importorskip("AppKit")

from puikit.backend import Style
from puikit.backends import macos_backend as mb

A, B = Style(fg=(255, 0, 0)), Style(fg=(0, 255, 0))


def _backend():
    b = mb.MacOSBackend.__new__(mb.MacOSBackend)
    b._animations = {}
    b._active_win = None
    b._post_effect = None
    b._clear_colors = {}
    b._background = None
    b._surface_opacity = 1.0
    b._base_w, b._base_h = 8.0, 16.0
    b._grid_kern = 0.0
    b._fonts = {}
    b._metal_layer = None
    b._target_view = lambda: None
    return b


def _settled(b, old):
    """``b`` having presented ``old`` once, so its paint state is known."""
    b._dirty_bands([], old)
    return b


def _screen(rows):
    """A full-window fill, then one text command per row."""
    return [("fill", 0, 0, 80, len(rows), A)] + [
        ("text", 0, y, text, A) for y, text in enumerate(rows)]


def test_only_the_rows_that_changed_are_dirty():
    old = _screen(["a", "b", "c", "d", "e"])
    new = _screen(["a", "B", "c", "d", "E"])
    assert _settled(_backend(), old)._dirty_bands(old, new) == [(1, 2), (4, 5)]


def test_adjacent_rows_merge_and_an_unchanged_list_draws_nothing():
    old = _screen(["a", "b", "c", "d"])
    assert _settled(_backend(), old)._dirty_bands(old, _screen(["a", "x", "y", "d"])) == [(1, 3)]
    assert _settled(_backend(), old)._dirty_bands(old, list(old)) == []


def test_a_fill_marks_every_row_it_covers():
    old = _screen(["a", "b", "c"])
    new = old + [("fill", 0, 0.5, 10, 1.2, B)]
    assert _settled(_backend(), old)._dirty_bands(old, new) == [(0, 2)]


def test_a_change_in_what_the_frame_is_painted_with_draws_it_all():
    old = _screen(["a", "b"])
    b = _settled(_backend(), old)
    b._surface_opacity = 0.5          # the fills dissolve: every row looks different
    assert b._dirty_bands(old, list(old)) is None
    assert b._dirty_bands(old, list(old)) == []


def test_anything_else_that_changed_draws_it_all():
    old = _screen(["a", "b"]) + [("clip_push", 0, 0, 10, 2)]
    new = _screen(["a", "b"]) + [("clip_push", 0, 0, 10, 1)]
    assert _settled(_backend(), old)._dirty_bands(old, new) is None


def test_a_row_that_moved_across_a_clip_is_dirty():
    clip, pop = ("clip_push", 0, 0, 80, 1), ("clip_pop",)
    row = ("text", 0, 1, "same", A)
    old = [clip, row, pop]
    new = [clip, pop, row]
    assert _settled(_backend(), old)._dirty_bands(old, new) == [(1, 2)]


@pytest.mark.parametrize("state", ["first", "animation", "effect"])
def test_what_is_not_in_the_list_draws_it_all(state):
    b = _backend()
    old = _screen(["a"])
    _settled(b, old)
    if state == "first":
        old = []
    elif state == "animation":
        b._animations = {1: object()}
    else:
        b._post_effect = object()
    assert b._dirty_bands(old, _screen(["b"])) is None


# --- partial == full, pixel for pixel -------------------------------------------

def _render(backend, commands, rep, bands=None):
    from AppKit import NSGraphicsContext, NSMakeRect, NSRectClipList, NSUnionRect
    import types
    w, h = rep.pixelsWide(), rep.pixelsHigh()
    backend._target_view = lambda: types.SimpleNamespace(bounds=lambda: NSMakeRect(0, 0, w, h))
    ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(ctx)
    try:
        backend._front = commands
        rows = None
        if bands is not None:
            rects = [NSMakeRect(0.0, y0 * backend._base_h - mb._BAND_MARGIN_PT, w,
                                (y1 - y0) * backend._base_h + 2 * mb._BAND_MARGIN_PT)
                     for y0, y1 in bands]
            NSRectClipList(rects, len(rects))   # what AppKit does around drawRect_
            # A layer-backed view is handed one rectangle around them all.
            union = rects[0]
            for r in rects[1:]:
                union = NSUnionRect(union, r)
            rows = backend._drawn_rows([union])
        backend._render_frame(rows)
    finally:
        NSGraphicsContext.restoreGraphicsState()
        ctx.flushGraphics()
    return bytes(rep.bitmapData()[: w * h * 4])


def test_redrawing_the_dirty_bands_matches_a_full_repaint():
    import random
    from AppKit import NSBitmapImageRep, NSDeviceRGBColorSpace
    random.seed(1034)
    backend = mb.MacOSBackend(width=40, height=12)
    backend._init_fonts()
    w, h = int(40 * backend._base_w), int(12 * backend._base_h)

    def bitmap():
        return NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
            None, w, h, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)

    words = ["alpha", "beta", "gamma", "delta", "ÿ", "日本語", "▶ x", "gjpqy", "═══"]
    styles = [Style(fg=(230, 230, 230)), Style(fg=(255, 200, 0), bg=(20, 40, 90)),
              Style(fg=(0, 0, 0), bg=(200, 200, 200))]

    def screen():
        out = [("fill", 0, 0, 40, 12, Style(bg=(10, 10, 14)))]
        for y in range(12):
            if random.random() < 0.3:
                out.append(("fill", 0, y, 40, 1, random.choice(styles)))
            x = 0
            while x < 34:
                word = random.choice(words)
                out.append(("text", x, y, word, random.choice(styles)))
                x += len(word) + random.randint(1, 3)
        return out

    frames = [screen()]
    for _ in range(8):
        nxt = list(frames[-1])
        for _ in range(random.randint(1, 3)):     # change a row or few
            y = random.randrange(12)
            nxt = [c for c in nxt if not (c[0] == "text" and c[2] == y)]
            nxt.append(("text", random.randint(0, 20), y, random.choice(words),
                        random.choice(styles)))
        frames.append(nxt)
    checked = 0
    for old, new in zip(frames, frames[1:]):
        bands = _settled(_backend(), old)._dirty_bands(old, new)
        assert bands is not None
        partial = bitmap()
        _render(backend, old, partial)
        got = _render(backend, new, partial, bands)
        want = _render(backend, new, bitmap())
        assert got == want
        checked += 1
    assert checked == 8
