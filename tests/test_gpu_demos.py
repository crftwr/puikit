"""Every 3D demo (examples/gpu_demos) drawn offscreen: it builds, it draws
something other than one flat colour, and it moves (#308)."""

import os
import sys

import pytest

from puikit import gpu, shaderc

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "examples", "gpu_demos"))
import demos  # noqa: E402

HAVE_GPU = bool(gpu.available_backends()) and shaderc.missing() is None
pytestmark = pytest.mark.skipif(not HAVE_GPU, reason="no GPU backend or shader tools here")

W, H = 120, 80


@pytest.fixture(scope="module")
def device():
    return gpu.Device()


def _render(device, demo, time):
    color = device.create_texture(W, H, "rgba8unorm", ("render", "sampled"))
    depth = device.create_texture(W, H, "depth32float", ("render",))
    enc = device.create_command_encoder()
    demo.frame(enc, color, depth, time)
    device.submit(enc)
    return device.read_texture(color)


@pytest.mark.parametrize("cls", demos.DEMOS, ids=lambda c: c.__name__)
def test_each_demo_draws_and_moves(device, cls):
    assert cls.title and cls.elements
    demo = cls(device, "rgba8unorm")
    a, b = _render(device, demo, 1.0), _render(device, demo, 6.0)
    pixels = {a[i:i + 3] for i in range(0, len(a), 4)}
    assert len(pixels) > 8, "one flat colour"
    assert a != b, "does not move"


def test_a_demo_follows_a_new_size(device):
    demo = demos.BloomDemo(device, "rgba8unorm")      # keeps sized targets of its own
    _render(device, demo, 1.0)
    color = device.create_texture(64, 48, "rgba8unorm", ("render",))
    depth = device.create_texture(64, 48, "depth32float", ("render",))
    enc = device.create_command_encoder()
    demo.frame(enc, color, depth, 2.0)
    device.submit(enc, wait=True)


def test_the_switcher_builds_each_demo_once_per_format(device):
    switcher = demos.DemoSwitcher(demos.DEMOS[:2])

    class Frame:
        def __init__(self, color, depth):
            self.device, self.color, self.depth, self.time = device, color, depth, 0.5
            self.encoder = device.create_command_encoder()

    color = device.create_texture(W, H, "rgba8unorm", ("render",))
    depth = device.create_texture(W, H, "depth32float", ("render",))
    for index in (0, 1, 0, 3):                     # 3 wraps round to 1
        switcher.select(index)
        f = Frame(color, depth)
        switcher.draw(f)
        device.submit(f.encoder)
    assert len(switcher._built) == 2 and switcher.index == 1


@pytest.mark.parametrize("cls", [demos.CubeDemo, demos.StarfieldDemo, demos.WaveDemo,
                                 demos.ImpostorDemo, demos.GlobeDemo],
                         ids=lambda c: c.__name__)
def test_as_a_foreground_a_demo_with_a_clear_colour_clears_to_nothing(device, cls):
    # The foreground's clear (transparent): the UI shows where nothing is drawn.
    color = device.create_texture(W, H, "rgba8unorm", ("render",))
    depth = device.create_texture(W, H, "depth32float", ("render",))
    enc = device.create_command_encoder()
    cls(device, "rgba8unorm").frame(enc, color, depth, 1.0, clear=(0.0, 0.0, 0.0, 0.0))
    device.submit(enc)
    px = device.read_texture(color)
    alphas = {px[i + 3] for i in range(0, len(px), 4)}
    assert 0 in alphas and len(alphas) > 1          # transparent around what it draws


def test_a_foreground_is_opaque_unless_the_demo_paints_every_pixel():
    switcher = demos.DemoSwitcher()
    for i, cls in enumerate(switcher.demos):
        switcher.select(i)
        painted = cls.__name__ in ("PlanetDemo", "VolumeDemo", "BloomDemo", "BloomGraphDemo")
        assert switcher.foreground_opacity == (0.7 if painted else 1.0), cls.__name__
