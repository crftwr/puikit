"""Layer 2 (#308): RenderGraph's checks, parameters, the Python executor
offscreen, and the surfaces that run a graph (Scene, SceneView, macOS)."""

import pytest

from puikit import Scene, gpu, shaderc
from puikit.gpu import graph as g
from puikit.gpu import _device, _runner

HAVE_GPU = bool(_device.available_backends()) and shaderc.available()
needs_gpu = pytest.mark.skipif(not HAVE_GPU, reason="no GPU backend or shader tools here")

FULL = """#version 450
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""
FILL = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 0) uniform Frame { vec4 tint; float time; };
void main() { color = tint * (time > 0.5 ? 1.0 : 0.5); }
"""
BAKE = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 0) uniform Bake { float level; int slice; };
void main() { color = vec4(level, float(slice) / 4.0, 0.0, 1.0); }
"""
USE = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 1) uniform sampler2D baked;
void main() { color = texelFetch(baked, ivec2(0, 0), 0) + vec4(0.0, 0.0, 0.25, 0.0); }
"""
USE3D = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 1) uniform sampler3D vol;
void main() { color = texelFetch(vol, ivec3(0, 0, 3), 0); }
"""
TRI = """#version 450
#ifdef VERTEX
layout(location = 0) in vec2 position;
void main() { gl_Position = vec4(position, 0.0, 1.0); }
#else
layout(location = 0) out vec4 color;
void main() { color = vec4(0.0, 1.0, 0.0, 1.0); }
#endif
"""


def _fill_graph(**kw):
    return g.RenderGraph(
        params=[g.Param("tint", "color", default=(255, 0, 0), smooth=kw.pop("smooth", 0.0))],
        pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL)],
        passes=[g.Pass(color=[g.Color(g.SCREEN, clear=g.CLEAR)], draws=[g.Draw("fill", bindings={
            0: g.Block({"tint": g.param("tint"), "time": g.TIME})})])], **kw)


def _bake_graph(when="change", size=(4, 4), slices=False, use=USE):
    return g.RenderGraph(
        params=[g.Param("level", "float", 0.5)],
        textures=[g.Target("lut", size=size)],
        samplers=[g.Sampler("near", filter="nearest")],
        pipelines=[g.Pipeline("bake", FULL, fragment_source=BAKE,
                              targets=[gpu.ColorTarget("rgba8unorm")]),
                   g.Pipeline("use", FULL, fragment_source=use)],
        passes=[g.Pass(color=[g.Color("lut")], when=when, slices=slices, draws=[g.Draw(
                    "bake", bindings={0: g.Block({"level": g.param("level"), "slice": g.SLICE})})]),
                g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw(
                    "use", bindings={1: ("lut", "near") if not slices else ("lut", "near")})])])


# --- the checks when a graph is made ---------------------------------------------------

def _pass(target=g.SCREEN, **kw):
    return g.Pass(color=[g.Color(target)], draws=[g.Draw("fill", **kw)])


@pytest.mark.parametrize("kw, message", [
    ({"passes": []}, "no frame pass"),
    ({"passes": [_pass(), _pass()]}, "only the last frame pass may write the screen"),
    ({"passes": [g.Pass(color=[g.Color("lut")], draws=[g.Draw("b")])],
      "textures": [g.Target("lut")],
      "pipelines": [g.Pipeline("b", FULL, fragment_source=FILL,
                               targets=[gpu.ColorTarget("rgba8unorm")])]},
     "must write the screen"),
    ({"passes": [g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("nope")])]}, "no pipeline"),
    ({"passes": [_pass(bindings={0: g.Block({"x": g.param("missing")})})]}, "no parameter"),
    ({"passes": [_pass(bindings={1: ("ghost", "s")})], "samplers": [g.Sampler("s")]},
     "not a texture"),
    ({"passes": [_pass(count=g.param("tint"))]}, "not an int parameter"),
    ({"passes": [g.Pass(color=[g.Color(g.SCREEN)], when="once", draws=[g.Draw("fill")]),
                 _pass()]}, "a bake cannot write the screen"),
    ({"passes": [_pass(bindings={1: ("lut", "s")})], "textures": [g.Target("lut")],
      "samplers": [g.Sampler("s")]}, "before anything wrote it"),
    ({"passes": [_pass()], "params": [g.Param("a", "float"), g.Param("a", "int")]},
     "two params are named 'a'"),
])
def test_a_graph_that_does_not_hold_together_says_why(kw, message):
    args = {"pipelines": [g.Pipeline("fill", FULL, fragment_source=FILL)],
            "params": [g.Param("tint", "color")]}
    args.update(kw)
    with pytest.raises(g.GraphError, match=message):
        g.RenderGraph(**args)


def test_a_change_bake_must_read_a_parameter():
    with pytest.raises(g.GraphError, match="change bake reads no parameter"):
        g.RenderGraph(
            textures=[g.Target("lut", size=(2, 2))],
            pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL),
                       g.Pipeline("b", FULL, fragment_source=FILL,
                                  targets=[gpu.ColorTarget("rgba8unorm")])],
            passes=[g.Pass(color=[g.Color("lut")], when="change", draws=[g.Draw("b")]),
                    _pass()])


def test_a_bake_into_a_screen_sized_target_is_refused():
    with pytest.raises(g.GraphError, match="sized with the screen"):
        g.RenderGraph(
            textures=[g.Target("lut")],
            pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL),
                       g.Pipeline("b", FULL, fragment_source=FILL,
                                  targets=[gpu.ColorTarget("rgba8unorm")])],
            passes=[g.Pass(color=[g.Color("lut")], when="once", draws=[g.Draw("b")]),
                    _pass()])


# --- parameters ------------------------------------------------------------------------

def test_params_are_checked_and_put_in_canonical_form():
    assert g.Param("n", "int", 3.0).default == 3
    assert g.Param("c", "color", (10, 20, 30)).default == (10.0, 20.0, 30.0, 255.0)
    assert g.Param("x", "float", 9.0, max=2.0).default == 2.0
    with pytest.raises(ValueError, match="takes 3 numbers"):
        g.Param("v", "vec3", (1, 2))
    with pytest.raises(ValueError, match="whole number"):
        g.Param("n", "int", 1.5)
    with pytest.raises(g.GraphError, match="type"):
        g.Param("q", "quat")
    assert g.Param("c", "color", (255, 255, 255)).shader_value((255, 255, 255, 255)) == \
        (1.0, 1.0, 1.0, 1.0)


def test_param_state_eases_toward_a_new_value_and_settles():
    state = _runner.ParamState([g.Param("x", "float", 0.0, smooth=0.1)])
    state.step(0.0)
    state.set({"x": 1.0})
    assert state.current["x"] == 0.0 and not state.settled
    state.step(0.1)                        # one time constant: 63 %
    assert state.current["x"] == pytest.approx(1 - 2.718281828 ** -1, abs=1e-6)
    for i in range(2, 40):
        state.step(i * 0.1)
    assert state.settled and state.current["x"] == 1.0


def test_param_state_jumps_ints_matrices_and_zero_transitions():
    state = _runner.ParamState([g.Param("n", "int", smooth=1.0), g.Param("x", "float", smooth=1.0)])
    v = state.version
    state.set({"n": 4, "x": 2.0}, transition=0.0)
    assert state.current == {"n": 4, "x": 2.0} and state.settled and state.version > v
    state.set({"x": 3.0})
    state.jump()
    assert state.current["x"] == 3.0 and state.settled


def test_param_state_refuses_unknown_names_and_changes_nothing():
    state = _runner.ParamState([g.Param("x", "float")])
    with pytest.raises(ValueError, match="no parameter 'y'"):
        state.set({"x": 1.0, "y": 2.0})
    assert state.target["x"] == 0.0


def test_scene_takes_a_draw_or_a_graph_and_checks_params():
    graph = _fill_graph()
    assert Scene(graph=graph, params={"tint": (0, 0, 255)}).depth is False
    with pytest.raises(ValueError, match="one of them"):
        Scene()
    with pytest.raises(ValueError, match="one of them"):
        Scene(draw=print, graph=graph)
    with pytest.raises(ValueError, match="no parameter"):
        Scene(graph=graph, params={"nope": 1})
    with pytest.raises(ValueError, match="a draw has none"):
        Scene(draw=print, params={"x": 1})


# --- the Python executor, offscreen -------------------------------------------------------

@pytest.fixture(scope="module")
def device():
    if not HAVE_GPU:
        pytest.skip("no GPU backend or shader tools here")
    return _device.Device()


def _px(device, tex, x=0, y=0):
    data = device.read_texture(tex)
    i = (y * tex.width + x) * 4
    return tuple(data[i:i + 4])


@needs_gpu
def test_a_graph_draws_with_built_ins_and_parameters(device):
    graph = _fill_graph()
    assert _px(device, _runner.render(device, graph, 4, 4, time=1.0)) == (255, 0, 0, 255)
    assert _px(device, _runner.render(device, graph, 4, 4, time=0.0,
                                params={"tint": (0, 255, 0)})) == (0, 128, 0, 128)


OPAQUE = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 0) uniform Frame { float opacity; };
void main() { color = vec4(opacity, 0.0, 0.0, 1.0); }
"""


@needs_gpu
def test_a_graph_reads_the_opacity_and_may_answer_it_itself(device):
    def graph(**kw):
        return g.RenderGraph(
            pipelines=[g.Pipeline("o", FULL, fragment_source=OPAQUE)],
            passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("o", bindings={
                0: g.Block({"opacity": g.OPACITY})})])], **kw)
    assert graph().opacity == "composite"
    assert graph(opacity="scene").opacity == "scene"
    assert _px(device, _runner.render(device, graph(), 4, 4, opacity=0.5))[0] == 128
    with pytest.raises(g.GraphError, match="opacity"):
        graph(opacity="backend")


def test_a_draw_may_give_bindings_its_pipeline_does_not_read():
    # Passes of one source share a binding table; each pipeline takes its own.
    g.RenderGraph(textures=[g.Image("t", data=bytes(64), width=4, height=4)],
                  samplers=[g.Sampler("s")],
                  pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL)],
                  passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("fill", bindings={
                      0: g.Block({"tint": (1.0, 0.0, 0.0, 1.0), "time": g.TIME}),
                      5: ("t", "s")})])])


@needs_gpu
def test_a_change_bake_runs_again_when_its_parameter_changes(device):
    graph = _bake_graph()
    runner = _runner.GraphRunner(graph)
    assert _px(device, _runner.render(device, graph, 4, 4, runner=runner)) == (128, 0, 64, 255)
    assert _px(device, _runner.render(device, graph, 4, 4, runner=runner,
                                params={"level": 1.0})) == (255, 0, 64, 255)


@needs_gpu
def test_a_once_bake_does_not(device):
    graph = _bake_graph(when="once")
    runner = _runner.GraphRunner(graph)
    _runner.render(device, graph, 4, 4, runner=runner)
    assert _px(device, _runner.render(device, graph, 4, 4, runner=runner,
                                params={"level": 1.0})) == (128, 0, 64, 255)


@needs_gpu
def test_a_slices_bake_writes_every_slice_of_a_3d_target(device):
    graph = _bake_graph(when="once", size=(2, 2, 4), slices=True, use=USE3D)
    assert _px(device, _runner.render(device, graph, 4, 4)) == (128, 191, 0, 255)


@needs_gpu
def test_vertex_buffers_and_an_int_count_parameter(device):
    import struct
    tri = struct.pack("6f", -1, -1, 3, -1, -1, 3)
    graph = g.RenderGraph(
        params=[g.Param("n", "int", 3)],
        buffers=[g.Buffer("tri", tri, "vertex")],
        pipelines=[g.Pipeline("tri", TRI, vertex_defines={"VERTEX": 1}, buffers=[
            gpu.VertexBufferLayout(8, (gpu.VertexAttribute(0, "float32x2", 0),))])],
        passes=[g.Pass(color=[g.Color(g.SCREEN, clear=g.CLEAR)], draws=[
            g.Draw("tri", count=g.param("n"), vertex_buffers=["tri"])])])
    assert _px(device, _runner.render(device, graph, 4, 4)) == (0, 255, 0, 255)
    assert _px(device, _runner.render(device, graph, 4, 4, params={"n": 0},
                                clear=(0, 0, 1, 1))) == (0, 0, 255, 255)


@needs_gpu
def test_an_image_from_data_is_sampled(device):
    graph = g.RenderGraph(
        textures=[g.Image("img", data=bytes((10, 20, 30, 255)) * 4, width=2, height=2)],
        samplers=[g.Sampler("near", filter="nearest")],
        pipelines=[g.Pipeline("use", FULL, fragment_source=USE.replace("baked", "img"))],
        passes=[g.Pass(color=[g.Color(g.SCREEN)],
                       draws=[g.Draw("use", bindings={1: ("img", "near")})])])
    assert _px(device, _runner.render(device, graph, 2, 2)) == (10, 20, 94, 255)


@needs_gpu
def test_reflection_finds_what_the_graph_could_not(device):
    def graph(block):
        return g.RenderGraph(params=[g.Param("tint", "vec3")],
                             pipelines=[g.Pipeline("fill", FULL, fragment_source=FILL)],
                             passes=[g.Pass(color=[g.Color(g.SCREEN)],
                                            draws=[g.Draw("fill", bindings=block)])])
    with pytest.raises(g.GraphError, match="nothing feeds time"):
        _runner.render(device, graph({0: g.Block({"tint": (1, 0, 0, 1)})}), 2, 2)
    with pytest.raises(g.GraphError, match="no member nope"):
        _runner.render(device, graph({0: g.Block({"tint": (1, 0, 0, 1), "time": 0.0,
                                            "nope": 1.0})}), 2, 2)
    with pytest.raises(g.GraphError, match="is a vec4; parameter 'tint' .vec3. gives 3"):
        _runner.render(device, graph({0: g.Block({"tint": g.param("tint"), "time": g.TIME})}), 2, 2)
    with pytest.raises(g.GraphError, match="binding 0 .Frame. is not given"):
        _runner.render(device, graph({}), 2, 2)


# --- the surfaces --------------------------------------------------------------------------

def test_a_scene_view_runs_a_graph_and_takes_params():
    from puikit.widgets import SceneView
    view = SceneView(graph=_fill_graph(smooth=0.5), animate=False)
    assert view.params is not None and view.depth is False
    view.set_params(tint=(0, 0, 255))
    assert view.moving                         # easing: drawn until it settles
    with pytest.raises(ValueError, match="no parameter"):
        view.set_params(bogus=1)
    with pytest.raises(ValueError, match="has no parameters"):
        SceneView(print).set_params(x=1)
    view.restart()
    assert view.params.target["tint"] == (0.0, 0.0, 255.0, 255.0)   # kept across a restart


def test_a_backend_without_scenes_takes_set_scene_params():
    from puikit.backends.memory_backend import MemoryBackend
    MemoryBackend().set_scene_params("background", anything=1)


def _macos():
    mb = pytest.importorskip("puikit.backends.macos_backend")
    if not mb._HAS_METAL or mb.CAMetalLayer is None or not HAVE_GPU:
        pytest.skip("Metal or the shader tools unavailable")
    from AppKit import NSView
    from Foundation import NSMakeRect
    be = mb.MacOSBackend()
    be._container = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._view = mb._PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._container.addSubview_(be._view)
    return mb, be


def test_macos_declares_both_kinds_of_content():
    mb = pytest.importorskip("puikit.backends.macos_backend")
    caps = mb.MacOSBackend().capabilities
    assert caps.supports("scene_graph") == caps.supports("scene_draw") == \
        caps.supports("background_scene")


def test_macos_runs_a_graph_background_and_its_params_wake_it():
    mb, be = _macos()
    be.set_background(Scene(graph=_fill_graph(smooth=0.3), params={"tint": (0, 255, 0)}))
    state = be._metal.params
    assert state is not None and state.current["tint"] == (0.0, 255.0, 0.0, 255.0)
    be._bg_running = False                      # as if parked
    be.set_scene_params("background", tint=(0, 0, 255))
    assert state.target["tint"] == (0.0, 0.0, 255.0, 255.0) and not state.settled
    assert be._bg_running                       # woken
    assert not mb._params_settled(be._metal)    # and kept awake until settled
    with pytest.raises(ValueError, match="no parameter"):
        be.set_scene_params("background", nope=1)
    with pytest.raises(ValueError, match="background or foreground"):
        be.set_scene_params("middle", tint=(0, 0, 0))
    be._render_shader(be._background, 1.0)      # draws (or skips without a window)


def test_macos_reduced_motion_jumps_params():
    mb, be = _macos()
    be.set_foreground(Scene(graph=_fill_graph(smooth=5.0)))
    be._reduced_motion = True
    type(be).reduced_motion = property(lambda self: True)
    try:
        be.set_scene_params("foreground", tint=(1, 2, 3))
        assert be._fg_metal.params.settled
    finally:
        del type(be).reduced_motion


def test_macos_a_draw_scene_has_no_params():
    mb, be = _macos()
    be.set_background(Scene(draw=lambda f: None))
    with pytest.raises(ValueError, match="has no parameters"):
        be.set_scene_params("background", x=1)
