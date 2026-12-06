"""A display list whose clips do not pair ends the app with a message, on
macOS: drawn on, a clip_pop with no clip_push of its own popped AppKit's
saved state, and AppKit's restore after drawRect then aborted the process
with "Attempt to pop an empty graphics context stack" (SIGTRAP), naming
nothing in Python. A command that raises leaves the stack as AppKit handed it
over. Offscreen: a bitmap context stands in for the view's."""

import pytest

pytest.importorskip("AppKit")

from AppKit import (
    NSBitmapImageRep,
    NSDeviceRGBColorSpace,
    NSGraphicsContext,
    NSMakeRect,
)

from puikit import _fatal
from puikit.backends import macos_backend as mb


class _Ended(Exception):
    pass


@pytest.fixture
def ended(monkeypatch):
    """The exit statuses _fatal asked for; the process is not ended."""
    statuses = []

    def stop(status):
        statuses.append(status)
        raise _Ended

    monkeypatch.setattr(_fatal, "exit_process", stop)
    return statuses


class _View:
    def bounds(self):
        return NSMakeRect(0, 0, 64, 32)


def _backend(commands):
    b = mb.MacOSBackend.__new__(mb.MacOSBackend)
    b._animations = {}
    b._active_win = None
    b._clear_colors = {}
    b._background = None
    b._base_w, b._base_h = 8.0, 16.0
    b._metal_layer = None
    b._target_view = lambda: _View()
    b._front = commands
    return b


def _bitmap_context():
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, 64, 32, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)
    return NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)


def _draw(backend):
    """Run the frame as drawRect would: inside one saved state (AppKit's) with
    the bitmap current. Returns whether the frame left that state alone."""
    outer = NSGraphicsContext.currentContext()
    ctx = _bitmap_context()
    NSGraphicsContext.saveGraphicsState()          # AppKit's, around drawRect
    NSGraphicsContext.setCurrentContext_(ctx)
    try:
        backend._render_frame()
    except (RuntimeError, _Ended):
        pass                                       # a command that raised; _fatal
    finally:
        # Ours is still current, and one restore (AppKit's) brings back what
        # was current before.
        still_ours = NSGraphicsContext.currentContext() == ctx
        NSGraphicsContext.restoreGraphicsState()
        back_to_outer = NSGraphicsContext.currentContext() == outer
    return still_ours and back_to_outer


def test_a_balanced_list_is_drawn(ended):
    assert _draw(_backend([("clip_push", 0, 0, 4, 1), ("clip_pop",)]))
    assert ended == []


def test_a_clip_pop_without_a_push_ends_the_app(ended, capfd):
    assert _draw(_backend([("clip_push", 0, 0, 4, 1), ("clip_pop",), ("clip_pop",)]))
    assert ended == [_fatal.EXIT_STATUS]
    err = capfd.readouterr().err
    assert "popped a clip it never pushed" in err
    assert "PuiKit bug" in err


def test_a_clip_left_pushed_ends_the_app(ended, capfd):
    assert _draw(_backend([("clip_push", 0, 0, 4, 1), ("clip_push", 0, 0, 2, 1), ("clip_pop",)]))
    assert ended == [_fatal.EXIT_STATUS]
    assert "left 1 clip(s) pushed" in capfd.readouterr().err


def test_a_command_that_raises_still_pops_the_frames_clips(ended):
    b = _backend([("clip_push", 0, 0, 4, 1), ("fill", 0, 0, 1, 1, None)])

    def boom(*args):
        raise RuntimeError("draw failed")

    b._render_fill = boom
    assert _draw(b)
    assert ended == []
