"""Every 3D demo (examples/gpu_demos) drawn offscreen with gpu.Offscreen: it
builds, it draws something other than one flat colour, and it moves (#308)."""

import os
import sys

import pytest

from puikit import gpu, shaderc

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "examples", "gpu_demos"))
import demos  # noqa: E402

HAVE_GPU = gpu.Offscreen.available() and shaderc.available()
pytestmark = pytest.mark.skipif(not HAVE_GPU, reason="no GPU backend or shader tools here")

W, H = 120, 80


@pytest.mark.parametrize("cls", demos.DEMOS, ids=lambda c: c.__name__)
def test_each_demo_draws_and_moves(cls):
    assert cls.title and cls.elements
    off = gpu.Offscreen(cls.graph())
    a, b = off.render(W, H, time=1.0), off.render(W, H, time=6.0)
    pixels = {a[i:i + 3] for i in range(0, len(a), 4)}
    assert len(pixels) > 8, "one flat colour"
    assert a != b, "does not move"


@pytest.mark.parametrize("cls", demos.DEMOS, ids=lambda c: c.__name__)
def test_a_demo_follows_a_new_size(cls):
    off = gpu.Offscreen(cls.graph())
    assert len(off.render(W, H, time=1.0)) == W * H * 4
    assert len(off.render(64, 48, time=2.0)) == 64 * 48 * 4


def test_the_pointer_and_the_wheel_change_the_picture():
    globe = demos.DEMOS[0]
    off = gpu.Offscreen(globe.graph())
    before = off.render(W, H, time=1.0)
    off.set_params(**globe.pointer_params(0.0, 0.5), **globe.scroll_params(3, {}))
    assert off.render(W, H, time=1.0) != before


def test_the_switcher_wraps_round():
    switcher = demos.DemoSwitcher()
    switcher.select(len(switcher.demos) + 1)
    assert switcher.index == 1


def test_a_foreground_is_opaque_unless_the_demo_paints_every_pixel():
    switcher = demos.DemoSwitcher()
    for i, cls in enumerate(switcher.demos):
        switcher.select(i)
        painted = cls.__name__ == "BloomGraphDemo"
        assert switcher.foreground_opacity == (0.7 if painted else 1.0), cls.__name__
