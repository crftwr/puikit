"""gpu.Offscreen (#308): the public way to draw a render graph to pixels."""

import pytest

from puikit import gpu, shaderc
from puikit.gpu import graph as g

pytestmark = pytest.mark.skipif(not (gpu.Offscreen.available() and shaderc.available()),
                                reason="no GPU backend or shader tools here")

FULL = """#version 450
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""
FILL = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 0) uniform Frame { vec4 tint; };
void main() { color = tint; }
"""


def _graph(clear=(0.0, 0.0, 0.0, 0.0)):
    return g.RenderGraph(
        params=[g.Param("tint", "color", (255, 0, 0))],
        pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL)],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("fill", bindings={
            0: g.Block({"tint": g.param("tint")})})])])


def test_it_renders_rows_of_rgba():
    off = gpu.Offscreen(_graph())
    assert off.backend
    px = off.render(4, 3)
    assert len(px) == 4 * 3 * 4 and px[:4] == bytes((255, 0, 0, 255))


def test_params_at_construction_and_later():
    off = gpu.Offscreen(_graph(), params={"tint": (0, 255, 0)})
    assert off.render(2, 2)[:4] == bytes((0, 255, 0, 255))
    off.set_params(tint=(0, 0, 255))
    assert off.render(2, 2)[:4] == bytes((0, 0, 255, 255))


def test_an_unknown_format_is_refused():
    with pytest.raises(gpu.GpuError, match="format"):
        gpu.Offscreen(_graph()).render(2, 2, format="nope")


def test_a_graph_that_errors_raises():
    off = gpu.Offscreen(g.RenderGraph(
        pipelines=[g.Pipeline("bad", FULL, fragment_source="#version 450\nnot glsl")],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("bad")])]))
    with pytest.raises(gpu.GpuError):
        off.render(2, 2)
