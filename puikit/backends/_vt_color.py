"""Fewer colors for terminals that cannot show 24-bit color (#169).

The VT backend sends every color as truecolor SGR (``38;2;r;g;b``) by default.
A terminal that does not implement it does not ignore it either: macOS
Terminal.app before macOS 26 reads ``r``, ``g`` and ``b`` as SGR codes of their
own, so a theme comes out as stray colors and attributes with its backgrounds
gone. Setting ``PUIKIT_COLOR_DEPTH=256`` (or ``16``) makes the backend send
palette indices instead.

Nothing is detected. Guessing the depth from ``TERM`` / ``COLORTERM`` is wrong
in both directions often enough (SSH forwards neither ``COLORTERM`` nor
``TERM_PROGRAM``, and many truecolor terminals set no ``COLORTERM``) that a
wrong guess would degrade terminals that render fine today, for the sake of a
few that do not. So the depth changes only when the user asks for it, and with
the variable unset the output is byte-for-byte what it always was.

Mapping:

- **256** picks the nearest of indices 16-255 (the 6x6x6 cube and the 24-step
  gray ramp, whose RGB values are fixed by convention) in OKLab, with hue and
  chroma weighted above lightness so a muted color keeps its hue
  (_CHROMA_WEIGHT).
  Indices 0-15 are left out because a terminal profile redefines them, so
  aiming at one gives whatever color the user's profile holds.
- **16** picks the nearest of the 16 ANSI colors, judged by xterm's default
  palette. The real colors are the profile's, so this is a best effort; it is
  what a Linux console offers.
- At either depth, a cell whose foreground and background differ never gets
  one index for both: the foreground moves to the nearest index that differs
  and keeps the side of the background it was on (lighter or darker), or, when
  the background took the end of the range, to the nearest index that
  differs at all, so text does not vanish into its own background. Block
  elements (half blocks, shades) are exempt: both of their colors are areas,
  and two areas the palette cannot tell apart simply merge, as a drop shadow
  on a very dark page does at 16 colors.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache

from ..color import rgb_to_oklab

logger = logging.getLogger(__name__)

#: The depths the backend can send: truecolor, the xterm 256 palette, ANSI 16.
COLOR_DEPTHS = (24, 256, 16)

_DEPTH_NAMES = {
    "24": 24, "24bit": 24, "truecolor": 24, "16m": 24,
    "256": 256, "8bit": 256,
    "16": 16, "4bit": 16,
}


def color_depth_from_env(env: "dict[str, str] | None" = None) -> int:
    """The depth ``PUIKIT_COLOR_DEPTH`` asks for, 24 when it is unset.

    An unrecognized value keeps truecolor (and logs a warning) rather than
    raising: a typo should cost the feature, not the app."""
    env = os.environ if env is None else env
    raw = (env.get("PUIKIT_COLOR_DEPTH") or "").strip().lower()
    if not raw:
        return 24
    depth = _DEPTH_NAMES.get(raw)
    if depth is None:
        logger.warning("PUIKIT_COLOR_DEPTH=%r is not one of 24, 256 or 16; "
                       "using 24-bit color", raw)
        return 24
    return depth


def _cube(n: int) -> tuple[int, int, int]:
    levels = (0, 95, 135, 175, 215, 255)
    n -= 16
    return (levels[n // 36], levels[(n // 6) % 6], levels[n % 6])


#: xterm's default ANSI palette: what indices 0-15 are judged by at depth 16.
_ANSI16 = (
    (0, 0, 0), (205, 0, 0), (0, 205, 0), (205, 205, 0),
    (0, 0, 238), (205, 0, 205), (0, 205, 205), (229, 229, 229),
    (127, 127, 127), (255, 0, 0), (0, 255, 0), (255, 255, 0),
    (92, 92, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
)

_PALETTES: dict[int, tuple[tuple[int, tuple[float, float, float]], ...]] = {
    256: tuple((n, rgb_to_oklab(_cube(n) if n < 232 else (8 + 10 * (n - 232),) * 3))
               for n in range(16, 256)),
    16: tuple((n, rgb_to_oklab(rgb)) for n, rgb in enumerate(_ANSI16)),
}
_LIGHTNESS = {depth: dict((n, lab[0]) for n, lab in pal) for depth, pal in _PALETTES.items()}


#: How much more a difference in hue/chroma counts than one in lightness when
#: picking the nearest index. At 1 (plain OKLab distance) the dark, muted
#: blues themes use for a selection land on the gray ramp beside the gray
#: surfaces around them, because the cube's first steps above 0 (95) are far
#: from them; at 4 they keep a hue while a gray still maps to a gray.
_CHROMA_WEIGHT = 4.0


@lru_cache(maxsize=4096)
def _ranked(rgb: tuple[int, int, int], depth: int) -> tuple[int, ...]:
    """The palette indices for ``depth``, nearest to ``rgb`` first."""
    L, A, B = rgb_to_oklab(rgb)
    return tuple(n for _d, n in sorted(
        ((L - l) ** 2 + _CHROMA_WEIGHT * ((A - a) ** 2 + (B - b) ** 2), n)
        for n, (l, a, b) in _PALETTES[depth]))


def is_block_element(glyph: str) -> bool:
    """A Block Elements glyph (U+2580-U+259F: half blocks, eighths, shades).
    Both its colors are areas of paint - a drop-shadow band, a scrollbar cap -
    not text on paper, so reduce_pen must not keep them apart: pushing the
    "text" side to another index repaints the page half in a color the page
    around it does not have."""
    return len(glyph) == 1 and "\u2580" <= glyph <= "\u259f"


@lru_cache(maxsize=8192)
def reduce_pen(fg, bg, depth: int, keep_apart: bool = True) -> tuple:
    """``(fg, bg)`` as palette indices for ``depth``; None (the terminal's own
    default) stays None. See the module docstring for the rules;
    ``keep_apart=False`` skips the text-never-on-its-own-background one (for
    block elements, see is_block_element)."""
    f = None if fg is None else tuple(fg[:3])
    b = None if bg is None else tuple(bg[:3])
    fi = None if f is None else _ranked(f, depth)[0]
    bi = None if b is None else _ranked(b, depth)[0]
    if keep_apart and fi is not None and fi == bi and f != b:
        lightness = _LIGHTNESS[depth]
        lighter = rgb_to_oklab(f)[0] >= rgb_to_oklab(b)[0]
        ranked = _ranked(f, depth)
        # Nothing on that side when the background took the darkest (or
        # lightest) entry: then the nearest other index, which is lighter (or
        # darker) — visible either way, which is the point.
        fi = next((n for n in ranked
                   if n != bi and (lightness[n] >= lightness[bi]) == lighter),
                  next(n for n in ranked if n != bi))
    return fi, bi
