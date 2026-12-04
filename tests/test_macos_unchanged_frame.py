"""The macOS backend draws no frame for a display list the view shows already
(MacOSBackend._frame_unchanged, xefm#1034). Pure display-list logic: no window."""

import pytest

pytest.importorskip("AppKit")

from puikit.backend import Style
from puikit.backends import macos_backend as mb

A = Style(fg=(255, 0, 0))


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


def _screen(rows):
    return [("fill", 0, 0, 80, len(rows), A)] + [("text", 0, y, t, A) for y, t in enumerate(rows)]


def _settled(b, old):
    """``b`` having presented ``old`` once, so its paint state is known."""
    b._frame_unchanged([], old)
    return b


def test_an_equal_list_is_not_drawn_again():
    old = _screen(["a", "b"])
    assert _settled(_backend(), old)._frame_unchanged(old, _screen(["a", "b"]))


def test_any_change_draws_the_frame():
    old = _screen(["a", "b"])
    assert not _settled(_backend(), old)._frame_unchanged(old, _screen(["a", "c"]))


def test_a_change_in_what_the_frame_is_painted_with_draws_it():
    old = _screen(["a", "b"])
    b = _settled(_backend(), old)
    b._surface_opacity = 0.5
    assert not b._frame_unchanged(old, list(old))
    assert b._frame_unchanged(old, list(old))       # and only once


@pytest.mark.parametrize("state", ["first", "animation", "effect changed"])
def test_what_is_not_in_the_list_draws_it(state):
    b = _backend()
    old = _screen(["a"])
    _settled(b, old)
    if state == "first":
        old = []
    elif state == "animation":
        b._animations = {1: object()}
    else:
        b._post_effect = object()       # a new effect (its text shadow is painted)
    assert not b._frame_unchanged(old, list(old) or _screen(["a"]))


def test_a_post_effect_on_does_not_redraw_an_unchanged_frame():
    """Its moving parts (roll, scanlines) are in a layer of their own over the UI,
    so an effect that stays the same does not make every frame draw."""
    b = _backend()
    b._post_effect = object()
    old = _screen(["a"])
    _settled(b, old)
    assert b._frame_unchanged(old, list(old))
