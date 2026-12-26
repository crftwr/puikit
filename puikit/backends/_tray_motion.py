"""The tray icon's badge and busy bar, drawn into pixels and moved by time.

Windows has no animation of its own for a notification-area icon: it shows
whatever icon it was last given. So the icon is drawn again, a few times a
second, with the badge's backing as strong and the busy bar's stroke as far
along as the moment says, following the same curves Core Animation runs on
macOS. Nothing here calls Win32: the pixels are straight-alpha BGRA rows, as
``CreateIconIndirect`` takes them, and the module can be tested anywhere.
"""

from __future__ import annotations

import math

#: The badge's pulse: seconds for one, the share spent going up to the full
#: colour (quick) before fading back (slow), and how faint it gets.
BLINK = 1.6
BLINK_UP = 0.15
BLINK_FAINT = 0.3
#: One sweep of the busy bar's stroke from end to end, its share of the bar,
#: and the bar's share of the icon's width (14 of macOS's 18 pt).
SWEEP = 0.9
STROKE = 0.35
BAR = 0.75
#: How often the icon is drawn again while it moves.
FPS = 15


def _ease_out(x: float) -> float:
    return 1 - (1 - x) ** 2


def _ease_in_out(x: float) -> float:
    return 0.5 - 0.5 * math.cos(math.pi * x)


def pulse_at(now: float) -> float:
    """The badge backing's opacity at ``now``: BLINK_FAINT to 1, quickly up
    and slowly down."""
    at = (now % BLINK) / BLINK
    if at < BLINK_UP:
        level = _ease_out(at / BLINK_UP)
    else:
        level = 1 - _ease_in_out((at - BLINK_UP) / (1 - BLINK_UP))
    return BLINK_FAINT + (1 - BLINK_FAINT) * level


def sweep_at(now: float) -> float:
    """Where the busy bar's stroke is at ``now``: 0 at the left end, 1 at the
    right, there and back again."""
    at = (now % (2 * SWEEP)) / SWEEP
    return _ease_in_out(at if at <= 1 else 2 - at)


def mix(color, ink, k: float = 0.5) -> tuple[int, int, int]:
    """``color`` ``k`` of the way to ``ink``."""
    return tuple(round(c + (i - c) * k) for c, i in zip(color, ink))


def layout(size: int, badge: bool, busy: bool) -> tuple[int, int, int, int]:
    """Where the icon itself goes, ``(x, y, side, bar_height)``: smaller on a
    badge's backing when it is no template (an app's own icon fills its
    square), and never for the busy bar, which goes over its foot on the
    last rows, as on a macOS menu bar too low for room under the image."""
    inset = max(1, round(size * 0.125)) if badge else 0
    bar = max(2, round(size * 0.125)) if busy else 0
    return inset, inset, size - 2 * inset, bar


def _over(pixels, i: int, color, cover: float) -> None:
    """``color`` at ``cover`` over the straight-alpha pixel at ``i``."""
    if cover <= 0:
        return
    under = pixels[i + 3] / 255
    out = cover + under * (1 - cover)
    for c, value in ((0, color[2]), (1, color[1]), (2, color[0])):
        pixels[i + c] = int(round(
            (value * cover + pixels[i + c] * under * (1 - cover)) / out)) if out else 0
    pixels[i + 3] = int(round(out * 255))


def _under(pixels, i: int, color, cover: float) -> None:
    """``color`` at ``cover`` under the straight-alpha pixel at ``i``."""
    if cover <= 0:
        return
    top = pixels[i + 3] / 255
    out = top + cover * (1 - top)
    for c, value in ((0, color[2]), (1, color[1]), (2, color[0])):
        pixels[i + c] = int(round(
            (pixels[i + c] * top + value * cover * (1 - top)) / out)) if out else 0
    pixels[i + 3] = int(round(out * 255))


def rounded_cover(x: float, y: float, size: int, radius: float) -> float:
    """How much of the pixel centred at (x, y) a rounded square filling
    ``size`` covers: a one-pixel ramp at its edge, the anti-aliasing."""
    nx = min(max(x, radius), size - radius)
    ny = min(max(y, radius), size - radius)
    distance = ((x - nx) ** 2 + (y - ny) ** 2) ** 0.5
    return min(1.0, max(0.0, radius + 0.5 - distance))


def back_with(pixels, size: int, color, opacity: float = 1.0) -> None:
    """A rounded square in ``color`` at ``opacity`` under the icon's pixels."""
    radius = size * 0.25
    for y in range(size):
        for x in range(size):
            _under(pixels, (y * size + x) * 4, color,
                   rounded_cover(x + 0.5, y + 0.5, size, radius) * opacity)


def ink_in(pixels, size: int, ink) -> None:
    """Every pixel in ``ink``, its alpha kept: a template icon is a shape."""
    for i in range(0, size * size * 4, 4):
        if pixels[i + 3]:
            pixels[i], pixels[i + 1], pixels[i + 2] = ink[2], ink[1], ink[0]


def _span(pixels, size: int, x0: float, x1: float, y0: int, h: int, color, alpha: float) -> None:
    """A bar from x0 to x1 (fractions of a pixel blended at its ends), rows
    y0 to y0 + h, over the pixels."""
    for x in range(max(0, int(x0)), min(size, math.ceil(x1))):
        cover = max(0.0, min(x + 1, x1) - max(x, x0)) * alpha
        for y in range(y0, min(size, y0 + h)):
            _over(pixels, (y * size + x) * 4, color, cover)


def busy_bar(pixels, size: int, x: int, y: int, width: int, h: int, ink, at: float) -> None:
    """The busy bar on the icon's last rows: a faint track in ``ink``, BAR of
    the icon's ``width`` in its middle, a stroke of it ``at`` (0 to 1) along."""
    track = round(width * BAR)
    x, width = x + (width - track) / 2, track
    _span(pixels, size, x, x + width, y, h, ink, 0.35)
    stroke = width * STROKE
    left = x + (width - stroke) * at
    _span(pixels, size, left, left + stroke, y, h, ink, 1.0)
