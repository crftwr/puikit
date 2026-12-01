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
    return b


def _screen(rows):
    """A full-window fill, then one text command per row."""
    return [("fill", 0, 0, 80, len(rows), A)] + [
        ("text", 0, y, text, A) for y, text in enumerate(rows)]


def test_only_the_rows_that_changed_are_dirty():
    old = _screen(["a", "b", "c", "d", "e"])
    new = _screen(["a", "B", "c", "d", "E"])
    assert _backend()._dirty_bands(old, new) == [(1, 2), (4, 5)]


def test_adjacent_rows_merge_and_an_unchanged_list_draws_nothing():
    old = _screen(["a", "b", "c", "d"])
    assert _backend()._dirty_bands(old, _screen(["a", "x", "y", "d"])) == [(1, 3)]
    assert _backend()._dirty_bands(old, list(old)) == []


def test_a_fill_marks_every_row_it_covers():
    old = _screen(["a", "b", "c"])
    new = old + [("fill", 0, 0.5, 10, 1.2, B)]
    assert _backend()._dirty_bands(old, new) == [(0, 2)]


def test_anything_else_that_changed_draws_it_all():
    old = _screen(["a", "b"]) + [("clip_push", 0, 0, 10, 2)]
    new = _screen(["a", "b"]) + [("clip_push", 0, 0, 10, 1)]
    assert _backend()._dirty_bands(old, new) is None


def test_a_row_that_moved_across_a_clip_is_dirty():
    clip, pop = ("clip_push", 0, 0, 80, 1), ("clip_pop",)
    row = ("text", 0, 1, "same", A)
    old = [clip, row, pop]
    new = [clip, pop, row]
    assert _backend()._dirty_bands(old, new) == [(1, 2)]


@pytest.mark.parametrize("state", ["first", "animation", "effect"])
def test_what_is_not_in_the_list_draws_it_all(state):
    b = _backend()
    old = _screen(["a"])
    if state == "first":
        old = []
    elif state == "animation":
        b._animations = {1: object()}
    else:
        b._post_effect = object()
    assert b._dirty_bands(old, _screen(["b"])) is None
