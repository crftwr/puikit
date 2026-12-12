"""A live-resize step a newer one already waits behind is not drawn
(MacOSBackend._on_window_did_resize): the app stays on the newest size, and
the size of a skipped step is drawn by the end of the drag. No window."""

import pytest

pytest.importorskip("AppKit")

from puikit.backends import macos_backend as mb


def _backend(pending):
    b = mb.MacOSBackend.__new__(mb.MacOSBackend)
    b._in_live_resize = False
    b._resize_deferred = False
    b._metal_layer = None
    b._fg_layer = None
    b.drawn = 0

    def on_resize():
        b.drawn += 1

    b._on_resize = on_resize
    b._drag_pending = lambda: pending[0]
    return b


def test_a_resize_outside_a_drag_is_drawn():
    b = _backend([True])
    b._on_window_did_resize()
    assert b.drawn == 1


def test_a_step_with_a_newer_one_queued_is_skipped():
    pending = [True]
    b = _backend(pending)
    b._on_live_resize(True)
    b._on_window_did_resize()
    assert b.drawn == 0
    pending[0] = False
    b._on_window_did_resize()           # the newest step
    assert b.drawn == 1
    b._on_live_resize(False)
    assert b.drawn == 1                 # nothing left undrawn


def test_a_skipped_last_step_is_drawn_when_the_drag_ends():
    b = _backend([True])
    b._on_live_resize(True)
    b._on_window_did_resize()
    assert b.drawn == 0
    b._on_live_resize(False)
    assert b.drawn == 1
