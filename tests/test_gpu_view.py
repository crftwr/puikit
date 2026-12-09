"""GpuView (#308): the widget's side, on the memory backend - the fallback where
there is no ``gpu_view``, the op a capable backend gets, and a failing draw."""

from puikit import PROFILE_GUI_DESKTOP, CapabilityProfile, Item, Panel, VSplit
from puikit.backends.memory_backend import MemoryBackend
from puikit.widgets import GpuFrame, GpuView, Label


class GpuMemoryBackend(MemoryBackend):
    """The memory backend claiming ``gpu_view``: records the views it is given."""

    def __init__(self, **kw):
        super().__init__(capabilities=CapabilityProfile({**PROFILE_GUI_DESKTOP, "gpu_view": True}),
                         **kw)
        self.gpu_views = []
        self.ticks = []

    def draw_gpu_view(self, x, y, w, h, view):
        self.gpu_views.append((x, y, w, h, view))

    def request_animation_ticks(self, callback):
        self.ticks.append(callback)


def _text(backend):
    return "\n".join("".join(row) for row in backend.snapshot())


def _panel(backend, view):
    panel = Panel(backend)
    panel.set_layout(VSplit(Item(Label("title"), size=1), Item(view, weight=1)))
    panel.render()
    return panel


def test_without_the_capability_the_fallback_shows_and_draw_is_never_called():
    calls = []
    backend = MemoryBackend(width=60, height=10)
    view = GpuView(calls.append, fallback="no GPU here")
    _panel(backend, view)
    assert "no GPU here" in _text(backend)
    assert calls == []


def test_a_capable_backend_gets_the_view_its_rect_and_a_tick():
    backend = GpuMemoryBackend(width=60, height=10)
    view = GpuView(lambda f: None)
    _panel(backend, view)
    (x, y, w, h, got), = backend.gpu_views
    assert got is view and (x, y) == (0, 1) and (w, h) == (60, 9)
    assert len(backend.ticks) == 1


def test_a_still_view_asks_for_no_tick():
    backend = GpuMemoryBackend(width=60, height=10)
    _panel(backend, GpuView(lambda f: None, animate=False))
    assert backend.ticks == []


def test_render_frame_hands_draw_a_frame_with_time_and_count():
    frames = []
    view = GpuView(frames.append)
    args = dict(device="dev", encoder="enc", color="c", depth=None, width=8, height=4, scale=2.0)
    assert view.render_frame(args) and view.render_frame(args)
    assert all(isinstance(f, GpuFrame) for f in frames)
    assert [f.frame for f in frames] == [0, 1]
    assert 0.0 <= frames[0].time <= frames[1].time
    assert (frames[1].width, frames[1].height, frames[1].scale) == (8, 4, 2.0)


def test_a_draw_that_raises_stops_the_view_and_shows_the_error(capsys):
    def draw(frame):
        raise ValueError("bad pipeline")

    backend = GpuMemoryBackend(width=60, height=10)
    view = GpuView(draw)
    panel = _panel(backend, view)
    args = dict(device=None, encoder=None, color=None, depth=None, width=1, height=1, scale=1.0)
    assert view.render_frame(args) is False
    assert view.error == "ValueError: bad pipeline"
    assert view.render_frame(args) is False          # stays stopped
    assert "GpuView draw failed" in capsys.readouterr().err
    backend.gpu_views.clear()
    panel.render()
    assert backend.gpu_views == []                   # no surface any more
    assert "bad pipeline" in _text(backend)
    assert backend.ticks[0]() is False               # its tick unregisters


# --- macOS: a layer per view, under the UI ------------------------------------

def _macos():
    import pytest
    mb = pytest.importorskip("puikit.backends.macos_backend")
    if not mb._HAS_METAL or mb.CAMetalLayer is None:
        pytest.skip("Metal unavailable")
    from AppKit import NSView
    from Foundation import NSMakeRect
    be = mb.MacOSBackend()
    be._container = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._view = mb._PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._container.addSubview_(be._view)
    be._base_w, be._base_h = 10, 20
    return mb, be


def test_macos_declares_gpu_view():
    import pytest
    mb = pytest.importorskip("puikit.backends.macos_backend")
    assert mb.MacOSBackend().capabilities.supports("gpu_view") == bool(mb._HAS_METAL)


def test_macos_gives_each_view_a_layer_under_the_ui_and_draws_into_it():
    mb, be = _macos()
    frames = []
    view = GpuView(frames.append)
    be._front = [("gpu_view", 2, 1, 6, 2, view)]     # 60x40 points, 20 down from the top
    be._gpu_views_with_ui()
    layer = be._gpu_views[id(view)]["layer"]
    root = be._container.layer()
    assert layer.superlayer() is root
    assert -2 < layer.zPosition() < 0       # under the UI view's layer, over a background's
    f = layer.frame()
    # The container is not flipped: 20 points down in the view is 40 up from its bottom.
    assert (f.origin.x, f.origin.y, f.size.width, f.size.height) == (20, 40, 60, 40)
    if frames:                                        # a drawable came (no window needed)
        (frame,) = frames
        assert frame.color.format == "bgra8unorm" and frame.depth.format == "depth32float"
        assert (frame.width, frame.height) == (frame.color.width, frame.color.height)
    be._front = []
    be._gpu_views_with_ui()
    assert be._gpu_views == {} and layer.superlayer() is None


def test_macos_an_animating_view_runs_the_frame_timer_at_60fps():
    mb, be = _macos()
    view = GpuView(lambda f: None)
    be.request_animation_ticks(view._tick)              # what GpuView.draw asks for
    assert be._anim_timer_interval == be._IDLE_TICK_INTERVAL
    be._front = [("gpu_view", 0, 0, 4, 2, view)]
    be._gpu_views_with_ui()
    assert be._anim_timer_interval == be._ANIM_INTERVAL
    be._front = []
    be._gpu_views_with_ui()
    assert be._anim_timer_interval == be._IDLE_TICK_INTERVAL
    be._anim_timer.invalidate()


def test_macos_a_still_view_leaves_the_idle_rate():
    mb, be = _macos()
    view = GpuView(lambda f: None, animate=False)
    be.request_animation_ticks(lambda: True)            # an app's idle pump
    be._front = [("gpu_view", 0, 0, 4, 2, view)]
    be._gpu_views_with_ui()
    assert be._anim_timer_interval == be._IDLE_TICK_INTERVAL
    be._anim_timer.invalidate()


def test_macos_draws_the_cube_through_a_view():
    import os
    import sys
    import pytest
    from puikit import shaderc
    if shaderc.missing() is not None:
        pytest.skip("glslang / spirv-cross not installed")
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "examples", "gpu_demos"))
    import cube
    mb, be = _macos()
    scenes = []

    def draw(f):
        if not scenes:
            scenes.append(cube.CubeScene(f.device, f.color.format))
        scenes[0].frame(f.encoder, f.color, f.depth, f.time)

    view = GpuView(draw)
    be._front = [("gpu_view", 0, 0, 20, 5, view)]
    for _ in range(3):
        be._gpu_views_with_ui()
    assert view.error is None


def test_macos_a_failing_view_loses_its_layer():
    mb, be = _macos()

    def draw(f):
        raise RuntimeError("boom")

    view = GpuView(draw)
    be._front = [("gpu_view", 0, 0, 4, 2, view)]
    be._gpu_views_with_ui()
    if view.error is None:
        import pytest
        pytest.skip("no drawable without a window here")
    assert id(view) not in be._gpu_views
