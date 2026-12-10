"""A Scene on Windows (#308): D3DSceneRenderer runs an app's draw or a render
graph on Direct3D 11 and composites it, as MetalSceneRenderer does on macOS."""
import sys

import pytest

from puikit import Scene
from puikit.background import SceneFrame
from puikit.gpu import _device

pytestmark = [pytest.mark.skipif(sys.platform != "win32", reason="Direct3D 11 is Windows'"),
              pytest.mark.filterwarnings("ignore:.*draw.*is deprecated:DeprecationWarning")]


def _renderer(scene, **attrs):
    from puikit.backends._d3d_scene import D3DSceneRenderer
    r = D3DSceneRenderer()
    if not r.available:
        pytest.skip("no Direct3D 11 device")
    for k, v in attrs.items():
        setattr(r, k, v)
    assert r.set_shader(scene) and r.settled
    return r


def _fill(rgba):
    def draw(frame):
        from puikit import gpu
        frame.encoder.begin_render_pass([_device.ColorAttachment(frame.color, clear=rgba)]).end()
    return draw


def _out(r, w=32, h=16, **kw):
    """One frame; the output texture's pixels (BGRA rows, top first)."""
    assert r.render_to_texture(w, h, 1.0, block=True, force=True, **kw) is not None
    r._gpu.wait()
    return r._gpu.read_texture(r._out)


def _px(data, w, x, y):
    i = (y * w + x) * 4
    b, g, r, a = data[i:i + 4]
    return (r, g, b, a)


def test_a_draw_gets_its_frame_and_lands_in_the_output():
    frames = []

    def draw(frame):
        frames.append(frame)
        _fill((0.0, 0.0, 1.0, 1.0))(frame)

    r = _renderer(Scene(draw=draw, speed=2.0, depth=True))
    data = _out(r, seed=0.25, pixel_scale=2.0)
    (f,) = frames
    assert isinstance(f, SceneFrame) and (f.width, f.height) == (32, 16)
    assert f.depth is not None and (f.time, f.seed, f.scale) == (2.0, 0.25, 2.0)
    assert _px(data, 32, 5, 5) == (0, 0, 255, 255)


def test_a_background_is_mixed_over_its_backdrop_by_opacity():
    r = _renderer(Scene(draw=_fill((1.0, 0.0, 0.0, 1.0)), opacity=0.5, backdrop=(0, 0, 255)))
    red, green, blue, alpha = _px(_out(r), 32, 3, 3)
    assert alpha == 255 and 120 <= red <= 135 and 120 <= blue <= 135 and green == 0


def test_a_foreground_is_premultiplied_and_clears_to_nothing():
    frames = []

    def draw(frame):
        frames.append(frame)
        _fill(frame.clear)(frame)

    r = _renderer(Scene(draw=draw, backdrop=(255, 0, 0)), transparent=True)
    assert _px(_out(r), 32, 3, 3) == (0, 0, 0, 0)
    assert frames[0].clear == (0.0, 0.0, 0.0, 0.0)


def test_a_fraction_draws_a_smaller_frame_in_the_top_left():
    sizes = []

    def draw(frame):
        sizes.append((frame.width, frame.height))
        _fill((0.0, 1.0, 0.0, 1.0))(frame)

    r = _renderer(Scene(draw=draw))
    data = _out(r, w=32, h=16, fraction=0.5)
    assert sizes == [(16, 8)] and r.drawn == (16.0, 8.0)
    assert _px(data, 32, 2, 2)[1] == 255


def test_a_render_graph_runs_and_takes_its_parameters():
    from puikit.gpu import graph as g
    shader = """#version 450
#ifdef VERTEX
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
#else
layout(std140, set = 0, binding = 0) uniform Tint { vec4 tint; };
layout(location = 0) out vec4 color;
void main() { color = tint; }
#endif
"""
    graph = g.RenderGraph(
        params=[g.Param("tint", "color", default=(255, 0, 0))],
        pipelines=[g.Pipeline("fill", shader, vertex_defines={"VERTEX": 1})],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("fill", bindings={
            0: g.Block({"tint": g.param("tint")})})])])
    r = _renderer(Scene(graph=graph))
    assert _px(_out(r), 32, 4, 4) == (255, 0, 0, 255)
    r.params.set({"tint": (0, 255, 0)}, 0.0)
    assert _px(_out(r), 32, 4, 4) == (0, 255, 0, 255)
