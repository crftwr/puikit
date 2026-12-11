"""A line break inside one draw_text / measure_text call is a space (#217).

draw_text lays out one line. The native text engines start a second line at
a break anyway (DirectWrite even in a NO_WRAP layout, Core Text in
drawAtPoint), so the run drew below itself and measured as its longest line.
The pixel backends now treat each break character as one space, matching the
VT backend's blank cell, so measuring and drawing agree everywhere.
"""

import sys

import pytest

from puikit import Font, Style
from puikit.text import _one_line

BREAKS = ["\n", "\r", "\v", "\f", "\x85", " ", " "]


@pytest.mark.parametrize("brk", BREAKS)
def test_one_line_turns_each_break_into_a_space(brk):
    assert _one_line(f"a{brk}b") == "a b"


def test_one_line_keeps_one_space_per_character():
    # As the VT backend does: each control character takes one cell.
    assert _one_line("a\r\nb") == "a  b"


def test_one_line_returns_printable_text_as_is():
    text = "readme.md  日本語"
    assert _one_line(text) is text


def test_one_line_leaves_tabs_alone():
    assert _one_line("a\tb") == "a\tb"


def _web():
    from puikit.backends.web_backend import WebBackend
    return WebBackend(open_browser=False)


def _mac():
    if sys.platform != "darwin":
        pytest.skip("macOS-only backend")
    pytest.importorskip("AppKit", reason="pyobjc not installed")
    from puikit.backends.macos_backend import MacOSBackend
    return MacOSBackend()


@pytest.mark.parametrize("make", [_web, _mac], ids=["web", "macos"])
@pytest.mark.parametrize("brk", BREAKS)
@pytest.mark.parametrize("style", [Style(), Style(font=Font(size=13))],
                         ids=["grid", "flow"])
def test_backend_measures_and_draws_a_break_as_a_space(make, brk, style):
    be = make()
    assert be.measure_text(f"first{brk}second", style) == \
        be.measure_text("first second", style)
    be.draw_text(1, 1, f"first{brk}second", style)
    assert be._back[-1][3] == "first second"
