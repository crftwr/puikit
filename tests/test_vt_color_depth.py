"""PUIKIT_COLOR_DEPTH: palette indices for terminals without 24-bit color (#169).

Nothing is detected: the depth changes only when the variable is set, and with
it unset the VT output must be exactly what it always was.
"""

import io
import random
import re

import pytest

from puikit.backend import Style
from puikit.backends._vt import VTGrid, _color_code
from puikit.backends._vt_color import (
    _LIGHTNESS,
    color_depth_from_env,
    is_block_element,
    reduce_pen,
)
from puikit.backends.vt_backend import VTBackend, _StreamConsole


# --- the variable -------------------------------------------------------------

@pytest.mark.parametrize("value, depth", [
    (None, 24), ("", 24), ("24", 24), ("truecolor", 24), ("24bit", 24),
    ("256", 256), (" 256 ", 256), ("8bit", 256),
    ("16", 16), ("4bit", 16),
])
def test_depth_from_env(value, depth):
    env = {} if value is None else {"PUIKIT_COLOR_DEPTH": value}
    assert color_depth_from_env(env) == depth


def test_an_unknown_value_keeps_truecolor(caplog):
    assert color_depth_from_env({"PUIKIT_COLOR_DEPTH": "lots"}) == 24
    assert "PUIKIT_COLOR_DEPTH" in caplog.text


def test_nothing_else_in_the_environment_lowers_it():
    # No guessing from TERM / COLORTERM / TERM_PROGRAM, even for the terminals
    # known not to show truecolor.
    for env in ({"TERM": "linux"}, {"TERM": "xterm-256color"},
                {"TERM_PROGRAM": "Apple_Terminal", "TERM": "xterm-256color"}):
        assert color_depth_from_env(env) == 24


# --- what the grid sends ------------------------------------------------------

def _frame(depth=None):
    grid = VTGrid(20, 3)
    if depth is not None:
        grid.color_depth = depth
    grid.draw_text(0, 0, "readme.md", fg=(224, 224, 224), bg=(30, 36, 48))
    grid.draw_text(0, 1, "src/", fg=(255, 255, 255), bg=(58, 110, 165))
    grid.draw_text(0, 2, "plain")
    return grid.render()


def _sgr_params(vt):
    return [p for seq in re.findall(r"\x1b\[([0-9;:]*)m", vt) for p in [seq]]


def test_truecolor_output_is_unchanged_by_default():
    assert _frame() == _frame(24)
    vt = _frame()
    assert "38;2;224;224;224" in vt and "48;2;30;36;48" in vt
    assert ";5;" not in vt


def test_256_sends_indices_from_the_fixed_part_of_the_palette():
    vt = _frame(256)
    assert ";2;" not in vt
    indices = [int(n) for n in re.findall(r"[34]8;5;(\d+)", vt)]
    assert indices and all(16 <= n <= 255 for n in indices)


def test_16_sends_ansi_codes():
    vt = _frame(16)
    assert ";2;" not in vt and ";5;" not in vt
    codes = {int(c) for seq in _sgr_params(vt) for c in seq.split(";") if c}
    colors = codes - {0, 1, 2, 3, 4, 5, 7, 9, 39, 49}
    assert colors and colors <= set(range(30, 38)) | set(range(40, 48)) \
        | set(range(90, 98)) | set(range(100, 108))


def test_default_colors_stay_the_terminals_own():
    assert reduce_pen(None, None, 256) == (None, None)
    assert reduce_pen((10, 20, 30), None, 16)[1] is None


def test_no_underline_color_at_a_reduced_depth():
    grid = VTGrid(10, 1)
    grid.color_depth = 256
    grid.draw_text(0, 0, "link", fg=(200, 200, 255), attr=2, ul=(255, 0, 0))
    assert "58:" not in grid.render()


# --- the mapping --------------------------------------------------------------

@pytest.mark.parametrize("rgb, index", [
    ((0, 0, 0), 16), ((255, 255, 255), 231), ((95, 135, 175), 67),
    ((128, 128, 128), 244), ((8, 8, 8), 232),
])
def test_palette_colors_map_to_themselves(rgb, index):
    assert reduce_pen(rgb, None, 256)[0] == index


def test_a_muted_blue_keeps_its_hue():
    # A dark selection blue beside a gray surface (XeFM's Earth theme): plain
    # nearest-in-OKLab put both on gray 237.
    selection = reduce_pen(None, (0x1E, 0x3E, 0x68), 256)[1]
    control = reduce_pen(None, (0x33, 0x36, 0x3E), 256)[1]
    assert selection != control
    assert selection < 232            # in the color cube, not the gray ramp


def test_mapping_is_stable():
    rng = random.Random(169)
    for _ in range(200):
        fg = tuple(rng.randrange(256) for _ in range(3))
        bg = tuple(rng.randrange(256) for _ in range(3))
        for depth in (256, 16):
            assert reduce_pen(fg, bg, depth) == reduce_pen(fg, bg, depth)
            reduce_pen.cache_clear()
            assert reduce_pen(fg, bg, depth) == reduce_pen(fg, bg, depth)


@pytest.mark.parametrize("depth", [256, 16])
def test_text_never_takes_its_backgrounds_index(depth):
    rng = random.Random(depth)
    for _ in range(2000):
        bg = tuple(rng.randrange(256) for _ in range(3))
        # Close to the background, where collisions actually happen.
        fg = tuple(max(0, min(255, c + rng.randrange(-12, 13))) for c in bg)
        if fg == bg:
            continue
        fi, bi = reduce_pen(fg, bg, depth)
        assert fi != bi, (fg, bg)


@pytest.mark.parametrize("depth", [256, 16])
def test_a_moved_foreground_keeps_its_side_of_the_background(depth):
    light = _LIGHTNESS[depth]
    fg, bg = (60, 60, 64), (58, 58, 58)          # both gray 237/59 at 256
    fi, bi = reduce_pen(fg, bg, depth)
    assert fi != bi and light[fi] >= light[bi]
    fi, bi = reduce_pen(bg, fg, depth)           # now the text is the darker
    assert fi != bi and light[fi] <= light[bi]


def test_identical_colors_stay_identical():
    # Text drawn in its own background color (a hidden placeholder) stays hidden.
    assert len(set(reduce_pen((40, 40, 40), (40, 40, 40), 256))) == 1


@pytest.mark.parametrize("depth", [256, 16])
def test_a_shadow_band_keeps_the_pages_color(depth):
    # The drop-shadow band is "▄" with the page's color as fg and the shade as
    # bg. On a dark page both can land on one index; the page half must still
    # be the page's own index, not pushed to a lighter one (a gray stripe
    # beside every popup at 16 colors).
    page, shade = (30, 30, 30), (24, 24, 24)
    grid = VTGrid(3, 1)
    grid.color_depth = depth
    grid.draw_text(0, 0, " ", bg=page)
    grid.draw_text(1, 0, "\u2584", fg=page, bg=shade)
    vt = grid.render()
    page_index = reduce_pen(None, page, depth)[1]
    sgr_before_band = re.findall(r"\x1b\[([0-9;]*)m\u2584", vt)[0].split(";")
    assert _color_code(page_index, 38) in ";".join(sgr_before_band)


def test_block_elements():
    assert is_block_element("\u2584") and is_block_element("\u2588")
    assert is_block_element("\u2591")                     # light shade
    assert not is_block_element("a") and not is_block_element("\u2500")


# --- the backend --------------------------------------------------------------

class _Console(_StreamConsole):
    def __init__(self):
        super().__init__(stream=io.StringIO(), size=(20, 2))

    def size(self):
        return (20, 2)

    def read_input(self, timeout_ms):
        return []


@pytest.mark.parametrize("value, depth, needle", [
    (None, 24, "48;2;30;36;48"), ("256", 256, "48;5;"), ("16", 16, "\x1b[0;"),
])
def test_backend_takes_the_depth_from_the_variable(monkeypatch, value, depth, needle):
    if value is None:
        monkeypatch.delenv("PUIKIT_COLOR_DEPTH", raising=False)
    else:
        monkeypatch.setenv("PUIKIT_COLOR_DEPTH", value)
    con = _Console()
    be = VTBackend(console=con)
    be.open()
    try:
        assert be.color_depth == depth
        be.draw_text(0, 0, "x", Style(fg=(224, 224, 224), bg=(30, 36, 48)))
        be.present()
        out = con._stream.getvalue() if hasattr(con, "_stream") else ""
        assert needle in out
        if depth != 24:
            assert "8;2;" not in out
    finally:
        be.close()
