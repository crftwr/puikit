"""DrawContext.draw_polyline: one stroked path where shapes are real, the cells
it passes through on a grid."""
import base64
import json
import struct

import pytest

from puikit import Panel, Style
from puikit.backends.memory_backend import MemoryBackend
from puikit.capability import PROFILE_GUI_DESKTOP
from puikit.panel import _polyline_cells
from puikit.widgets import Widget
from array import array

CYAN = (90, 190, 255)


class Line(Widget):
    def __init__(self, points, x=0, y=0, block=False):
        super().__init__()
        self.points, self.x, self.y, self.block, self.builds = points, x, y, block, 0

    def draw(self, ctx):
        def build(b, x=0, y=0):
            self.builds += 1
            b.draw_polyline(x, y, self.points, Style(fg=CYAN), width=1.5)
        if self.block:
            ctx.draw_block("line", self.x, self.y, (8, 4), build)
        else:
            build(ctx, self.x, self.y)


def shown(widget, backend):
    panel = Panel(backend)
    panel.add(widget, x=2, y=1, w=12, h=6)
    panel.render()
    return panel


def vector():
    class Vector(MemoryBackend):
        @property
        def capabilities(self):
            return PROFILE_GUI_DESKTOP
    return Vector(width=20, height=10)


def test_a_vector_backend_gets_one_call_at_the_widgets_place():
    b = vector()
    shown(Line([0, 0.5, 3, 2, 6, 0.25], x=1, y=1), b)
    ((x, y, points, style, width),) = b.polyline_calls
    assert (x, y) == (3, 2)                      # the widget at (2, 1), the line at (1, 1)
    assert list(points) == [0, 0.5, 3, 2, 6, 0.25]
    assert style.fg == CYAN and width == 1.5


def test_a_grid_fills_the_cells_it_passes_through():
    b = MemoryBackend(width=20, height=10)
    shown(Line([0, 0, 4, 4]), b)
    assert not b.polyline_calls
    lit = {(x, y) for y in range(10) for x in range(20) if b.style_at(x, y).bg == CYAN}
    assert {(2, 1), (3, 2), (4, 3), (5, 4)} <= lit
    assert {x for x, _ in lit} == {2, 3, 4, 5}   # it ends on column 6's left edge


def test_cells_of_steep_flat_and_backward_lines():
    cells = lambda *p: _polyline_cells(0, 0, array("d", p))
    assert cells(0.5, 0.5, 0.5, 3.5) == {0: (0, 3)}
    assert cells(0, 1.5, 3, 1.5) == {0: (1, 1), 1: (1, 1), 2: (1, 1)}
    assert cells(3, 1.5, 0, 1.5) == cells(0, 1.5, 3, 1.5)
    assert cells(0, 0.5, 1, 2.5, 2, 0.5) == {0: (0, 2), 1: (0, 2)}


def test_too_few_points_draw_nothing_and_odd_ones_raise():
    for b in (vector(), MemoryBackend(width=20, height=10)):
        shown(Line([]), b)
        shown(Line([1, 1]), b)
        assert not b.polyline_calls
        with pytest.raises(ValueError):
            shown(Line([0, 0, 1]), b)


def test_in_a_block_it_is_kept_and_placed():
    b = vector()
    line = Line([0, 0, 3, 2], x=1, y=1, block=True)
    panel = shown(line, b)
    panel.render()
    assert line.builds == 1
    assert [c[:2] for c in b.polyline_calls] == [(3, 2), (3, 2)]


def test_the_web_sends_it_as_the_frames_own_piece():
    from puikit.backends.web_backend import WebBackend
    b = WebBackend()
    b._base_w, b._base_h = 8.0, 16.0
    page = object()
    before = len(b._ser_memo)
    cmd = ("polyline", 2, 3, array("d", [0, 0, 1.5, 0.25]), Style(fg=CYAN), 1.5)
    for _ in range(3):
        defs, order, tdefs = b._frame_parts([cmd], page)
    assert len(b._ser_memo) == before            # nothing kept: it changes every frame
    ((pid, (op,)),) = json.loads(tdefs)
    assert json.loads(order) == [[pid, 48.0]]     # row 3, moved down by the page
    kind, x, y, color, width, data = op
    assert (kind, x, y, width) == ("polyline", 16.0, 0, 1.5) and color.startswith("rgba(90,190,255")
    assert struct.unpack("<4f", base64.b64decode(data)) == (0, 0, 12.0, 4.0)
    # and it is put together as any other op
    from puikit.backends.web_backend import FramePieces
    out = FramePieces().take({"type": "frame", "list": json.loads(order), "tdefs": json.loads(tdefs)})
    assert out["ops"][0][2] == 48.0


def test_macos_strokes_the_line_where_the_points_are():
    pytest.importorskip("AppKit")
    from AppKit import (NSBitmapImageRep, NSColor, NSDeviceRGBColorSpace, NSGraphicsContext,
                        NSMakeRect, NSRectFill)
    from puikit.backends.macos_backend import MacOSBackend
    b = MacOSBackend()                          # not opened: no window
    b._base_w, b._base_h = 10.0, 20.0
    new = ("initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_"
           "hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_")
    rep = getattr(NSBitmapImageRep.alloc(), new)(
        None, 100, 100, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)
    NSGraphicsContext.saveGraphicsState()
    try:
        NSGraphicsContext.setCurrentContext_(
            NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
        NSColor.blackColor().setFill()
        NSRectFill(NSMakeRect(0, 0, 100, 100))
        # px (10, 20) - (50, 20) - (50, 80); this bitmap's y runs up from the bottom
        b.draw_polyline(1, 1, array("d", [0, 0, 4, 0, 4, 3]), Style(fg=(255, 255, 255)), 4.0)
        b._render_polyline(*b._back[0][1:])
    finally:
        NSGraphicsContext.restoreGraphicsState()

    def lit(x, y):
        return rep.colorAtX_y_(x, 99 - y).redComponent() > 0.5
    assert lit(30, 20) and lit(50, 50) and lit(50, 78)
    assert not lit(30, 30) and not lit(60, 50) and not lit(80, 20)
