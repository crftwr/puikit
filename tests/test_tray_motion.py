"""The tray icon's pulse and busy bar as Windows draws them: the curves that
match Core Animation's on macOS, and the pixels."""

import ctypes

import pytest

from puikit.backends import _tray_motion as motion


def test_the_pulse_goes_up_quickly_and_down_slowly():
    m = motion
    assert m.pulse_at(0) == pytest.approx(m.BLINK_FAINT)
    assert m.pulse_at(m.BLINK * m.BLINK_UP) == pytest.approx(1.0)
    assert m.pulse_at(m.BLINK) == pytest.approx(m.BLINK_FAINT), "over and over"
    # Halfway through the way up it is past half; halfway down, at half.
    up = m.pulse_at(m.BLINK * m.BLINK_UP / 2)
    down = m.pulse_at(m.BLINK * (m.BLINK_UP + (1 - m.BLINK_UP) / 2))
    middle = (1 + m.BLINK_FAINT) / 2
    assert up > middle and down == pytest.approx(middle)
    seen = [m.pulse_at(n * m.BLINK / 64) for n in range(64)]
    assert min(seen) >= m.BLINK_FAINT - 1e-9 and max(seen) <= 1 + 1e-9


def test_the_stroke_goes_to_the_end_and_back():
    m = motion
    assert m.sweep_at(0) == pytest.approx(0)
    assert m.sweep_at(m.SWEEP) == pytest.approx(1)
    assert m.sweep_at(2 * m.SWEEP) == pytest.approx(0)
    assert m.sweep_at(m.SWEEP / 2) == pytest.approx(0.5)


def test_the_icon_makes_room_for_the_backing_and_the_bar():
    assert motion.layout(16, False, False) == (0, 0, 16, 0)
    x, y, side, bar = motion.layout(16, True, False)
    assert (x, y) == (2, 2) and side == 12 and bar == 0
    x, y, side, bar = motion.layout(16, True, True)
    assert y + side + 1 + bar <= 16 - 2, "the bar inside the backing"
    assert x == (16 - side) // 2, "the icon stays in the middle"


def _pixels(size):
    return (ctypes.c_ubyte * (size * size * 4))()


def _alpha(pixels, size, x, y):
    return pixels[(y * size + x) * 4 + 3]


def test_the_backing_is_as_strong_as_the_pulse_says():
    size = 16
    full, faint = _pixels(size), _pixels(size)
    motion.back_with(full, size, (255, 149, 0), 1.0)
    motion.back_with(faint, size, (255, 149, 0), 0.3)
    assert _alpha(full, size, 8, 8) == 255 and _alpha(faint, size, 8, 8) == round(0.3 * 255)
    assert _alpha(full, size, 0, 0) < 128, "its corners round"


def test_the_bar_has_its_stroke_where_it_says():
    size = 16
    left, right = _pixels(size), _pixels(size)
    motion.busy_bar(left, size, 2, 13, 12, 2, (255, 255, 255), 0.0)
    motion.busy_bar(right, size, 2, 13, 12, 2, (255, 255, 255), 1.0)
    assert _alpha(left, size, 2, 13) == 255 and _alpha(left, size, 13, 13) < 128
    assert _alpha(right, size, 13, 13) == 255 and _alpha(right, size, 2, 13) < 128
    assert _alpha(left, size, 8, 10) == 0, "nothing above the bar"
