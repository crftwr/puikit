"""A Scene (#308): an app's puikit.gpu draw as the window's background or
foreground, run by the backend as a Shader is (MetalSceneRenderer)."""
import pytest

from puikit import Scene, Shader
from puikit.backends.memory_backend import MemoryBackend
from puikit.background import SceneFrame
from puikit.gpu import _device

# The draw path stays until PuiKit 1.56: tested here, its warning in
# test_gpu_deprecations.py.
pytestmark = pytest.mark.filterwarnings("ignore:.*draw.*is deprecated:DeprecationWarning")


def _clear(frame):
    """A draw that only clears its target to ``frame.clear``."""
    from puikit import gpu
    rp = frame.encoder.begin_render_pass([_device.ColorAttachment(frame.color, clear=frame.clear)])
    rp.end()


# --- the description ------------------------------------------------------------

def test_a_scene_clamps_as_a_shader_does():
    s = Scene(draw=_clear, opacity=3.0, resolution_scale=0.0, frame_rate=-5)
    assert (s.opacity, s.frame_rate) == (1.0, 0.0)
    assert 0.0 < s.resolution_scale <= 1.0
    assert Scene(draw=_clear, opacity=0.0).is_noop
    assert Scene(draw=_clear, idle="fade").fades_when_idle
    assert not Scene(draw=_clear).fades_when_idle
    assert Scene(draw=_clear, pixel_density=1.0).render_scale(2.0) == pytest.approx(0.5)


def test_a_backend_without_scenes_takes_one_and_does_nothing():
    b = MemoryBackend()
    b.set_background(Scene(draw=_clear))
    b.set_foreground(Scene(draw=_clear))
    assert not b.capabilities.supports("background_scene")


# --- macOS: the renderer ----------------------------------------------------------

def _macos():
    mb = pytest.importorskip("puikit.backends.macos_backend")
    if not mb._HAS_METAL or mb.CAMetalLayer is None:
        pytest.skip("Metal unavailable")
    return mb


def _layer(renderer, w=32, h=16):
    from Quartz import CAMetalLayer
    from Foundation import NSMakeSize
    from puikit.backends._metal import PIXEL_FORMAT
    layer = CAMetalLayer.layer()
    layer.setDevice_(renderer.device)
    layer.setPixelFormat_(PIXEL_FORMAT)
    layer.setFramebufferOnly_(False)          # the tests read the drawable back
    layer.setDrawableSize_(NSMakeSize(w, h))
    return layer


def _renderer(scene, **attrs):
    _macos()
    from puikit.backends._metal_scene import MetalSceneRenderer
    r = MetalSceneRenderer()
    if not r.available:
        pytest.skip("no Metal device")
    for k, v in attrs.items():
        setattr(r, k, v)
    assert r.set_shader(scene) and r.settled
    return r


def test_the_renderer_hands_draw_the_drawable_the_clock_and_the_backdrop():
    frames = []

    def draw(frame):
        frames.append(frame)
        _clear(frame)

    r = _renderer(Scene(draw=draw, backdrop=(255, 0, 0), speed=2.0, depth=True))
    layer = _layer(r)
    assert r.render_to_layer(layer, 1.5, wait=True, seed=0.25, pixel_scale=2.0)
    (f,) = frames
    assert isinstance(f, SceneFrame)
    assert (f.width, f.height) == (32, 16) and f.color.format == "bgra8unorm"
    assert f.depth is not None and (f.depth.width, f.depth.height) == (32, 16)
    assert (f.time, f.scale, f.seed, f.seed_prev, f.frame) == (3.0, 2.0, 0.25, 0.25, 0)
    assert f.clear == (1.0, 0.0, 0.0, 1.0)
    r.render_to_layer(layer, 2.0, wait=True)
    assert frames[-1].frame == 1


def test_a_foreground_renderer_clears_to_nothing():
    frames = []
    r = _renderer(Scene(draw=lambda f: (frames.append(f), _clear(f)), backdrop=(255, 0, 0),
                        depth=False), transparent=True)
    r.render_to_layer(_layer(r), 0.0, wait=True)
    assert frames[0].clear == (0.0, 0.0, 0.0, 0.0) and frames[0].depth is None


def _drawn(r, layer, monkeypatch, **kw):
    """Render one frame and read back the drawable it went to (BGRA rows)."""
    import puikit.gpu._metal as gm
    seen = []
    wrap = gm.Texture.wrap.__func__
    monkeypatch.setattr(gm.Texture, "wrap",
                        classmethod(lambda cls, *a, **k: seen.append(wrap(cls, *a, **k)) or seen[-1]))
    assert r.render_to_layer(layer, 0.0, wait=True, **kw)
    r._gpu._queue.commandBuffer()
    cmd = r._gpu._queue.commandBuffer()
    cmd.commit()
    cmd.waitUntilCompleted()                  # the frame's buffer was queued before it
    return seen[-1], r._gpu.read_texture(seen[-1])


def _px(tex, data, x, y):
    i = (y * tex.width + x) * 4
    return tuple(data[i:i + 4])


def _red(frame):
    """Opaque red, whatever the clear: what a foreground's opacity scales."""
    from puikit import gpu
    frame.encoder.begin_render_pass([_device.ColorAttachment(frame.color, clear=(1, 0, 0, 1))]).end()


def test_a_full_opaque_frame_is_drawn_straight_into_the_drawable(monkeypatch):
    frames = []
    r = _renderer(Scene(draw=lambda f: (frames.append(f), _clear(f))))
    tex, _ = _drawn(r, _layer(r), monkeypatch)
    assert frames[0].color is tex and r._frame_tex is None


def test_a_fractional_frame_is_drawn_smaller_and_put_in_the_corner(monkeypatch):
    frames = []
    r = _renderer(Scene(draw=lambda f: (frames.append(f), _clear(f)), backdrop=(0, 255, 0)))
    tex, px = _drawn(r, _layer(r), monkeypatch, fraction=0.5)
    f = frames[0]
    assert (f.width, f.height) == (16, 8) and f.color is r._frame_tex
    assert _px(tex, px, 2, 2) == (0, 255, 0, 255)           # bgra: the green backdrop
    assert _px(tex, px, 30, 14) == (0, 0, 0, 0)             # outside the frame
    assert r.drawn == (16.0, 8.0)


def test_a_foreground_is_scaled_by_opacity_and_fade_not_the_layer(monkeypatch):
    r = _renderer(Scene(draw=_red, opacity=0.5), transparent=True)
    layer = _layer(r)
    tex, px = _drawn(r, layer, monkeypatch, fade=0.5)
    b, g, red, a = _px(tex, px, 4, 4)
    assert (b, g) == (0, 0) and red == pytest.approx(64, abs=2) and a == pytest.approx(64, abs=2)
    assert layer.opacity() == 1.0


def test_a_background_is_mixed_over_its_backdrop_by_opacity(monkeypatch):
    r = _renderer(Scene(draw=_red, opacity=0.5, backdrop=(0, 255, 0)))
    tex, px = _drawn(r, _layer(r), monkeypatch)
    b, g, red, a = _px(tex, px, 4, 4)
    assert b == 0 and a == 255
    assert red == pytest.approx(128, abs=2) and g == pytest.approx(128, abs=2)


def test_the_frame_rate_skips_frames_unless_forced():
    frames = []
    r = _renderer(Scene(draw=lambda f: (frames.append(f), _clear(f)), frame_rate=1.0))
    layer = _layer(r)
    assert r.render_to_layer(layer, 0.0, wait=True)
    assert r.render_to_layer(layer, 0.1, wait=True)          # too soon: kept, not drawn
    assert len(frames) == 1
    r.render_to_layer(layer, 0.2, wait=True, force=True)
    assert len(frames) == 2


def test_a_draw_that_raises_stops_the_scene_once(capsys):
    calls = []

    def draw(frame):
        calls.append(frame)
        raise ValueError("boom")

    stops = []
    r = _renderer(Scene(draw=draw, label="bad"))
    r.gpu_watch.on_stop = lambda: stops.append(1)
    layer = _layer(r)
    assert not r.render_to_layer(layer, 0.0, wait=True)
    assert not r.render_to_layer(layer, 0.1, wait=True)
    assert len(calls) == 1 and stops == [1]
    assert "ValueError: boom" in r.error and r.gpu_watch.stopped
    assert "scene bad stopped" in capsys.readouterr().err
    r.set_shader(Scene(draw=_clear))                         # a new scene draws again
    assert r.gpu_watch.stopped is None and r.render_to_layer(layer, 0.0, wait=True)


# --- macOS: the backend -----------------------------------------------------------

def _with_container(mb):
    from AppKit import NSView
    from Foundation import NSMakeRect
    be = mb.MacOSBackend()
    be._container = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._view = mb._PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._container.addSubview_(be._view)
    return be


def test_macos_declares_scenes_with_shaders():
    caps = _macos().MacOSBackend().capabilities
    assert caps.supports("background_scene") == caps.supports("background_shader")
    assert caps.supports("foreground_scene") == caps.supports("foreground_shader")


def test_macos_runs_a_background_scene_and_swaps_renderers_with_the_kind():
    mb = _macos()
    from puikit.backends._metal import MetalBackground
    from puikit.backends._metal_scene import MetalSceneRenderer
    frames = []
    be = _with_container(mb)
    be.set_background(Scene(draw=lambda f: (frames.append(f), _clear(f))))
    assert isinstance(be._metal, MetalSceneRenderer)
    layer = be._metal_layer
    assert layer is not None and layer.framebufferOnly()
    assert be._bg_running                                    # its tick is armed
    be._render_shader(be._background, 1.0)
    be.set_background(Shader(source="fragment float4 puikit_bg_fragment() { return 1; }"))
    assert type(be._metal) is MetalBackground
    assert be._metal_layer is layer
    be.set_background(None)
    assert be._metal_layer is None


def test_macos_a_failing_background_scene_drops_its_layer(capsys):
    mb = _macos()
    be = _with_container(mb)

    def draw(frame):
        raise RuntimeError("nope")

    be.set_background(Scene(draw=draw))
    be._metal.render_to_layer(be._metal_layer, 0.0, force=True) if be._metal_layer else None
    if be._metal.gpu_watch.stopped is None:
        pytest.skip("no drawable without a window")
    be._shader_stopped_drawing()
    assert be._metal_layer is None


def test_macos_runs_a_foreground_scene_over_the_ui():
    mb = _macos()
    from puikit.backends._metal_scene import MetalSceneRenderer
    be = _with_container(mb)
    be.set_foreground(Scene(draw=_clear))
    assert isinstance(be._fg_metal, MetalSceneRenderer) and be._fg_metal.transparent
    layer = be._fg_layer
    assert layer is not None and not layer.isOpaque()
    assert layer.zPosition() > 0              # over the UI view's layer
    be.set_foreground(Scene(draw=_clear, opacity=0.0))       # a no-op: none
    assert be._fg_layer is None
