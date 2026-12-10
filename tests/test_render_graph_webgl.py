"""Layer 2 (#308) on the web: the wire message (puikit.gpu._wire), the web
backend's Scene(graph=) and set_scene_params, and the client's WebGL2
executor run in headless Chrome against the Python executor on Metal."""

import struct
import sys
from pathlib import Path

import pytest

from puikit import Scene, gpu, shaderc
from puikit.gpu import graph as g
from puikit.gpu._wire import graph_message
from puikit.gpu import _device, _runner

sys.path.insert(0, str(Path(__file__).resolve().parent))
import webgl_harness  # noqa: E402
from test_render_graph import (FILL, FULL, TRI, USE3D, _bake_graph,  # noqa: E402
                               _fill_graph)

HAVE_TOOLS = shaderc.available()
needs_tools = pytest.mark.skipif(not HAVE_TOOLS, reason="no shader tools here")
HAVE_BOTH = HAVE_TOOLS and bool(_device.available_backends()) and webgl_harness.chrome() is not None
needs_both = pytest.mark.skipif(not HAVE_BOTH, reason="needs Metal, the shader tools and Chrome")

# Writes where it is (gl_FragCoord over the resolution) in its top-left
# quarter, into a target; the screen pass samples that target with the
# v = 1 - y coordinates a fullscreen pass makes. Rows upside down anywhere
# show as a picture that differs from Metal's.
MARK = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 0) uniform Frame { vec2 resolution; };
void main() {
    vec2 p = gl_FragCoord.xy / resolution;
    color = (p.x < 0.5 && p.y < 0.5) ? vec4(p, 0.25, 1.0) : vec4(0.0, 0.0, 0.0, 1.0);
}
"""
SAMPLE_VERTEX = """#version 450
layout(location = 0) out vec2 uv;
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    uv = vec2(p.x, 1.0 - p.y);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""
SAMPLE = """#version 450
layout(location = 0) in vec2 uv;
layout(location = 0) out vec4 color;
layout(set = 0, binding = 1) uniform sampler2D marked;
void main() { color = texture(marked, uv); }
"""


def _orientation_graph():
    return g.RenderGraph(
        textures=[g.Target("marked")],
        samplers=[g.Sampler("near", filter="nearest")],
        pipelines=[g.Pipeline("mark", FULL, fragment_source=MARK,
                              targets=[gpu.ColorTarget("rgba8unorm")]),
                   g.Pipeline("sample", SAMPLE_VERTEX, fragment_source=SAMPLE)],
        passes=[g.Pass(color=[g.Color("marked")], draws=[g.Draw("mark", bindings={
                    0: g.Block({"resolution": g.RESOLUTION})})]),
                g.Pass(color=[g.Color(g.SCREEN, clear=g.CLEAR)], draws=[g.Draw(
                    "sample", bindings={1: ("marked", "near")})])])


def _tri_graph():
    tri = struct.pack("6f", -1, -1, 3, -1, -1, 3)
    return g.RenderGraph(
        params=[g.Param("n", "int", 3)],
        buffers=[g.Buffer("tri", tri, "vertex")],
        pipelines=[g.Pipeline("tri", TRI, vertex_defines={"VERTEX": 1}, buffers=[
            gpu.VertexBufferLayout(8, (gpu.VertexAttribute(0, "float32x2", 0),))])],
        passes=[g.Pass(color=[g.Color(g.SCREEN, clear=g.CLEAR)], draws=[
            g.Draw("tri", count=g.param("n"), vertex_buffers=["tri"])])])


# --- the wire message -----------------------------------------------------------------

@needs_tools
def test_the_message_carries_essl_bindings_and_block_layouts():
    m = graph_message(_fill_graph(), {"tint": (0, 255, 0)})
    assert m["version"] == 1
    (pl,) = m["pipelines"]
    assert pl["vertex"].startswith("#version 300 es")
    assert "gl_Position.y = -gl_Position.y" in pl["vertex"]      # rows as on Metal
    assert pl["blocks"] == {"0": "Frame"}
    assert m["params"][0]["name"] == "tint" and m["values"] == {"tint": [0.0, 255.0, 0.0, 255.0]}
    (draw,) = m["passes"][0]["draws"]
    assert draw["bindings"]["0"]["fields"] == [[0, "f", 4, 0, ["param", "tint"]],
                                               [16, "f", 1, 0, ["builtin", "time"]]]
    assert m["passes"][0]["color"][0]["clear"] == "clear"


@needs_tools
def test_constants_are_packed_and_counts_may_be_params():
    graph = g.RenderGraph(
        params=[g.Param("n", "int", 3)],
        pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL)],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("fill", count=g.param("n"),
                bindings={0: g.Block({"tint": (0.5, 0.25, 0.0, 1.0), "time": g.TIME})})])])
    import base64
    (draw,) = graph_message(graph)["passes"][0]["draws"]
    block = base64.b64decode(draw["bindings"]["0"]["block"])
    assert struct.unpack_from("4f", block, 0) == (0.5, 0.25, 0.0, 1.0)
    assert draw["count"] == ["param", "n"]


@needs_tools
def test_buffers_and_raw_images_go_by_blob_source_when_given():
    graph = g.RenderGraph(
        textures=[g.Image("img", data=bytes(16), width=2, height=2)],
        buffers=[g.Buffer("tri", bytes(24), "vertex")],
        samplers=[g.Sampler("s")],
        pipelines=[g.Pipeline("tri", TRI, vertex_defines={"VERTEX": 1}, buffers=[
            gpu.VertexBufferLayout(8, (gpu.VertexAttribute(0, "float32x2", 0),))])],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("tri", vertex_buffers=["tri"])])])
    seen = []
    m = graph_message(graph, blob_source=lambda b: seen.append(b) or {"url": f"/b/{len(seen)}"})
    assert m["buffers"][0]["url"] == "/b/2" and "data" not in m["buffers"][0]
    assert m["textures"][0]["url"] == "/b/1" and m["textures"][0]["width"] == 2
    inline = graph_message(graph)
    assert "data" in inline["buffers"][0]


@needs_tools
def test_a_fallback_target_ships_the_fallback_pipelines():
    graph = g.RenderGraph(
        textures=[g.Target("hdr", "rgba16float", fallback="rgba8unorm")],
        samplers=[g.Sampler("s")],
        pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL,
                              targets=[gpu.ColorTarget("rgba16float")]),
                   g.Pipeline("use", FULL, fragment_source=SAMPLE.replace("marked", "hdr")
                              .replace("layout(location = 0) in vec2 uv;", "vec2 uv = vec2(0.0);"))],
        passes=[g.Pass(color=[g.Color("hdr")], draws=[g.Draw("fill", bindings={
                    0: g.Block({"tint": (1.0, 1.0, 1.0, 1.0), "time": g.TIME})})]),
                g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("use", bindings={1: ("hdr", "s")})])])
    m = graph_message(graph)
    assert all("fallback" in p for p in m["pipelines"])
    assert m["textures"][0]["fallback"] == "rgba8unorm"


@needs_tools
def test_what_gl_es_cannot_run_is_refused_when_the_message_is_made():
    storage = """#version 450
layout(location = 0) out vec4 color;
layout(std430, set = 0, binding = 0) readonly buffer B { vec4 v[]; };
void main() { color = v[0]; }
"""
    graph = g.RenderGraph(
        pipelines=[g.Pipeline("s", FULL, fragment_source=storage)],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("s", bindings={0: "buf"})])],
        buffers=[g.Buffer("buf", bytes(16), "uniform")])
    with pytest.raises(g.GraphError, match="storage_buffer"):
        graph_message(graph)


@needs_tools
def test_reflection_is_checked_as_on_metal():
    graph = g.RenderGraph(
        pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL)],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("fill", bindings={
            0: g.Block({"tint": (1, 1, 1, 1)})})])])
    with pytest.raises(g.GraphError, match="nothing feeds time"):
        graph_message(graph)


# --- the web backend ------------------------------------------------------------------

class _Server:
    def __init__(self):
        self.msgs = []

    def send(self, text):
        import json
        self.msgs.append(json.loads(text))
        return True


def _web():
    from puikit.backends.web_backend import WebBackend
    b = WebBackend(open_browser=False)
    b._server = _Server()
    return b


def test_web_declares_graph_scenes_but_not_draw_scenes():
    from puikit.backends.web_backend import WebBackend
    caps = WebBackend(open_browser=False).capabilities
    assert caps.supports("background_scene") and caps.supports("foreground_scene")
    assert caps.supports("scene_graph") and not caps.supports("scene_draw")


@needs_tools
def test_web_sends_a_graph_scene_and_its_params():
    b = _web()
    scene = Scene(graph=_fill_graph(smooth=0.5), params={"tint": (0, 0, 255)}, opacity=0.5)
    b.set_background(scene)
    msg = b._server.msgs[-1]
    assert msg["type"] == "background" and msg["kind"] == "rgraph"
    assert msg["graph"]["values"] == {"tint": [0.0, 0.0, 255.0, 255.0]}
    assert msg["opacity"] == 0.5 and msg["backdrop"] == [20 / 255, 20 / 255, 20 / 255, 1.0]
    assert b.has_wallpaper
    b.set_scene_params("background", tint=(255, 0, 0), transition=0.2)
    assert b._server.msgs[-1] == {"type": "scene_params", "layer": "background",
                                  "values": {"tint": [255.0, 0.0, 0.0, 255.0]},
                                  "transition": 0.2}
    with pytest.raises(ValueError, match="no parameter"):
        b.set_scene_params("background", nope=1)
    with pytest.raises(ValueError, match="layer"):
        b.set_scene_params("middle", tint=(0, 0, 0))
    # A reloaded page gets the scene with its current values.
    b._server.msgs.clear()
    b._on_connect()
    sent = [m for m in b._server.msgs if m.get("type") == "background"][-1]
    assert sent["graph"]["values"]["tint"] == [255.0, 0.0, 0.0, 255.0]
    b.set_background(None)
    assert b._server.msgs[-1] == {"type": "background", "kind": "none"}
    assert not b.has_wallpaper


@needs_tools
def test_web_foreground_graph_scene():
    b = _web()
    b.set_foreground(Scene(graph=_fill_graph()))
    assert b._server.msgs[-1]["type"] == "foreground"
    assert b._server.msgs[-1]["kind"] == "rgraph"
    b.set_scene_params("foreground", tint=(1, 2, 3))
    assert b._server.msgs[-1]["layer"] == "foreground"


def test_web_a_draw_scene_is_not_run_and_has_no_params():
    b = _web()
    b.set_background(Scene(draw=print))
    assert b._server.msgs[-1]["kind"] == "none"
    with pytest.raises(ValueError, match="a draw"):
        b.set_scene_params("background", x=1)


@needs_tools
def test_web_serves_a_graphs_buffers_by_url():
    b = _web()
    b.set_background(Scene(graph=_tri_graph()))
    buf = b._server.msgs[-1]["graph"]["buffers"][0]
    token = buf["url"].rsplit("/", 1)[1]
    body, ctype = b._image_response(token)
    assert body == struct.pack("6f", -1, -1, 3, -1, -1, 3)
    assert ctype == "application/octet-stream"


# --- the client's executor against Metal's -----------------------------------------------

@pytest.fixture(scope="module")
def device():
    if not HAVE_BOTH:
        pytest.skip("needs Metal, the shader tools and Chrome")
    return _device.Device()


def _metal(device, graph, w, h, frames):
    runner = _runner.GraphRunner(graph)
    out = []
    for f in frames:
        tex = _runner.render(device, graph, w, h, time=f["time"], params=f.get("values"),
                       runner=runner)
        out.append(device.read_texture(tex))
    return out


def _same(device, graph, frames, w=16, h=12, tolerance=1, edges=0.0):
    """Each frame within ``tolerance`` per channel, but for ``edges`` (a
    share of the channels: rasterization at silhouettes differs by GPU)."""
    want = _metal(device, graph, w, h, frames)
    # The client is sent values in canonical form (the backend's ParamState).
    decl = {p.name: p for p in graph.params}
    sent = [{**f, "values": {k: decl[k].coerce(v) for k, v in f["values"].items()}}
            if f.get("values") else f for f in frames]
    got = webgl_harness.run(graph_message(graph), w, h, sent)
    for i, (a, b) in enumerate(zip(want, got)):
        off = sum(abs(x - y) > tolerance for x, y in zip(a, b))
        assert off <= edges * len(a), f"frame {i}: {off} of {len(a)} channels differ"


@needs_both
def test_webgl_rows_land_as_on_metal(device):
    _same(device, _orientation_graph(), [{"time": 0.0}])


@needs_both
def test_webgl_built_ins_params_and_colours(device):
    _same(device, _fill_graph(), [{"time": 1.0}, {"time": 0.0, "values": {"tint": (0, 200, 90)}}])


@needs_both
def test_webgl_change_bakes_run_again_and_once_bakes_do_not(device):
    frames = [{"time": 0.0}, {"time": 0.0, "values": {"level": 1.0}}]
    _same(device, _bake_graph("change"), frames)
    _same(device, _bake_graph("once"), frames)


@needs_both
def test_webgl_slices_of_a_3d_target(device):
    _same(device, _bake_graph(when="once", size=(2, 2, 4), slices=True, use=USE3D),
          [{"time": 0.0}])


@needs_both
def test_webgl_vertex_buffers_and_a_count_param(device):
    _same(device, _tri_graph(), [{"time": 0.0}, {"time": 0.0, "values": {"n": 0}}])


@needs_both
def test_webgl_the_gpu_demos_graphs(device):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples" / "gpu_demos"))
    import graphs
    # HDR targets, a half-size one, a ping-pong blur; buffers, an index
    # buffer, an image, depth. (The starfield's hash and sub-pixel points
    # differ by GPU, so it is not compared.)
    _same(device, graphs.bloom_graph(), [{"time": 1.5}], 96, 64, tolerance=16, edges=0.002)
    _same(device, graphs.globe_graph(), [{"time": 1.5}], 96, 64, tolerance=16, edges=0.01)


# --- Android: the same message, when the app's View runs it --------------------------

def test_android_takes_graph_scenes_only_when_its_view_says_it_runs_them(tmp_path):
    from puikit.backends.android_backend import AndroidBackend

    class Bridge:
        def onMessage(self, text):
            pass

    b = AndroidBackend(Bridge())
    b._server = _Server()
    assert not b.capabilities.supports("scene_graph")
    b.set_background(Scene(graph=_fill_graph()))
    assert b._server.msgs[-1]["kind"] != "rgraph"
    b._handle_resize({"w": 100, "h": 50, "features": ["rgraph"]})
    caps = b.capabilities
    assert caps.supports("scene_graph") and caps.supports("foreground_scene")
    assert not caps.supports("scene_draw")
    if HAVE_TOOLS:
        b.set_background(Scene(graph=_tri_graph()))
        msg = b._server.msgs[-1]
        assert msg["kind"] == "rgraph"
        path = msg["graph"]["buffers"][0]["path"]       # a file the app reads
        with open(path, "rb") as f:
            assert f.read() == struct.pack("6f", -1, -1, 3, -1, -1, 3)
