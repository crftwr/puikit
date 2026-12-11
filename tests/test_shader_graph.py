"""A GLSL-only Shader run as a render graph (#305, #308,
``puikit/backends/_shader_graph.py``): which Shaders take the route, what the
Scene keeps of the Shader, and - where there is a GPU and the compiler - that
the graph draws what the platform's Shader renderer draws from the
translated source, pixel for pixel."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import geometry_scenes as scenes  # noqa: E402
from puikit import Pass, Scene, Shader, ShaderTexture, Target, gpu, shaderc  # noqa: E402
from puikit.backends import _shader_graph  # noqa: E402
from puikit.gpu import graph as g  # noqa: E402

from test_glsl_dialects import GRAPH, GRAPH_PASSES, SINGLE  # noqa: E402


# --- the route --------------------------------------------------------------------

@pytest.fixture
def compiler(monkeypatch):
    monkeypatch.setattr(shaderc, "missing", lambda: None)


def test_only_a_shader_without_the_backends_own_source_takes_it(compiler):
    glsl = Shader(source="", source_glsl=SINGLE)
    assert _shader_graph.can_run(glsl, "msl") and _shader_graph.can_run(glsl, "hlsl")
    msl = Shader(source="// msl", source_glsl=SINGLE)
    assert not _shader_graph.can_run(msl, "msl") and _shader_graph.can_run(msl, "hlsl")
    hlsl = Shader(source="", source_hlsl="// hlsl", source_glsl=SINGLE)
    assert _shader_graph.can_run(hlsl, "msl") and not _shader_graph.can_run(hlsl, "hlsl")
    assert not _shader_graph.can_run(Shader(source="// msl"), "msl")
    assert not _shader_graph.can_run(Shader(source="", source_glsl=SINGLE, opacity=0.0), "msl")
    assert not _shader_graph.can_run(None, "msl")


def test_without_the_compiler_the_translation_runs(monkeypatch):
    # Another graph's bundle loaded (an app's own) says nothing about these
    # stages: the Shader stays a Shader and is translated.
    monkeypatch.setattr(shaderc, "missing", lambda: "no glslang")
    monkeypatch.setattr(shaderc, "bundled", lambda *a, **k: False)
    monkeypatch.setattr(_shader_graph, "_warned", set())
    shader = Shader(source="", source_glsl=SINGLE, label="untouched")
    with pytest.warns(DeprecationWarning, match=r"untouched.*removed in PuiKit 1\.56"):
        assert _shader_graph.as_scene(shader, "msl") is shader


def test_the_translation_warns_once_a_shader(monkeypatch, recwarn):
    monkeypatch.setattr(shaderc, "missing", lambda: "no glslang")
    monkeypatch.setattr(shaderc, "bundled", lambda *a, **k: False)
    monkeypatch.setattr(_shader_graph, "_warned", set())
    shader = Shader(source="", source_glsl=SINGLE, label="once")
    for _ in range(3):
        _shader_graph.as_scene(Shader(**shader.__dict__), "hlsl")
    assert len([w for w in recwarn if "translator" in str(w.message)]) == 1


def test_with_the_stages_nothing_warns(compiler, recwarn):
    _shader_graph.as_scene(Shader(source="", source_glsl=SINGLE, label="quiet"), "msl")
    assert not [w for w in recwarn if "translator" in str(w.message)]


def test_a_bundle_holding_its_stages_is_enough(monkeypatch):
    monkeypatch.setattr(shaderc, "missing", lambda: "no glslang")
    monkeypatch.setattr(shaderc, "bundled", lambda *a, **k: True)
    shader = Shader(source="", source_glsl=SINGLE, label="bundled")
    assert isinstance(_shader_graph.as_scene(shader, "hlsl"), Scene)


def test_the_scene_keeps_what_the_shader_says_about_running(compiler):
    shader = Shader(source="", source_glsl=SINGLE, speed=0.5, opacity=0.7, backdrop=(1, 2, 3),
                    resolution_scale=0.5, idle="fade", frame_rate=30.0, pixel_density=1.0,
                    adaptive_scale=False, label="single")
    scene = _shader_graph.as_scene(shader, "msl")
    assert isinstance(scene, Scene) and scene.graph.opacity == "scene"
    assert (scene.speed, scene.opacity, scene.backdrop, scene.resolution_scale, scene.idle,
            scene.frame_rate, scene.pixel_density, scene.adaptive_scale, scene.label) == (
        0.5, 0.7, (1, 2, 3), 0.5, "fade", 30.0, 1.0, False, "single")
    # The same Shader again is the same Scene: setting it again sets the same scene.
    assert _shader_graph.as_scene(Shader(**shader.__dict__), "msl") is scene


def test_a_pass_graph_that_does_not_hold_together_stays_a_shader(compiler):
    shader = Shader(source="", source_glsl=GRAPH, passes=(Pass("show", "nowhere"),))
    assert _shader_graph.as_scene(shader, "msl") is shader


def test_the_graph_names_its_images_samplers_and_targets():
    shader = Shader(source="", source_glsl="uniform sampler2D puikit_s0_map;\n"
                    "vec4 show(vec4 pos) { return texture(puikit_s0_map, pos.xy); }\n",
                    textures=(ShaderTexture("~/map.png", srgb=True, wrap_v="repeat",
                                            mipmaps=False, name="map"),),
                    targets=(Target("half", scale=0.5, format="rgba8", depth=True),),
                    passes=(Pass("show", "half", inputs=("map",)),
                            Pass("show", None, inputs=("half",))))
    graph = _shader_graph.shader_graph(shader)
    textures = {t.name: t for t in graph.textures}
    assert textures["map"].format == "rgba8unorm-srgb" and textures["map"].mip_levels == 1
    assert textures["half"].format == "rgba8unorm" and textures["half"].scale == 0.5
    assert textures["half__depth"].format == "depth32float"
    sampler = {s.name: s for s in graph.samplers}["pkx_sampler0"]
    assert sampler.address == ("repeat", "repeat", "clamp-to-edge")
    assert sampler.mipmap_filter == "none"


def test_varyings_get_one_location_per_name_and_integers_are_flat():
    src = _shader_graph._locate_varyings(
        "out vec4 a;\nflat out vec4 b;\nout ivec2 c;\nin vec4 a;\nvoid f(out vec3 x);\n")
    assert "layout(location = 0) out vec4 a;" in src
    assert "layout(location = 1) flat out vec4 b;" in src
    assert "layout(location = 2) flat out ivec2 c;" in src
    assert "layout(location = 0) in vec4 a;" in src
    assert "void f(out vec3 x);" in src


# --- drawn: the graph against the Shader renderer ---------------------------------

def _shader_renderer():
    if sys.platform == "darwin":
        from puikit.backends._metal import HAVE_METAL, MetalBackground
        if not HAVE_METAL:
            return None

        def draw(shader, w, h, t):
            r = MetalBackground()
            assert r.set_shader(shader), r.error
            d = MetalBackground.texture_pixels(r.render_to_texture(w, h, t))
            return [(d[i + 2], d[i + 1], d[i]) for i in range(0, len(d), 4)]
        return draw
    if sys.platform == "win32":
        from puikit.backends._d3d_shader import HAVE_D3D_SHADER, D3DShaderBackground
        if not HAVE_D3D_SHADER:
            return None

        def draw(shader, w, h, t):
            r = D3DShaderBackground()
            assert r.set_shader(shader), r.error
            d = r.render_pixels(w, h, t)
            return [(d[i + 2], d[i + 1], d[i]) for i in range(0, len(d), 4)]
        return draw
    return None


SHADER_RENDERER = _shader_renderer()
needs_both = pytest.mark.skipif(
    SHADER_RENDERER is None or not gpu.Offscreen.available() or not shaderc.available(),
    reason="needs a GPU Shader renderer, a GPU backend and the shader compiler or a bundle")


def _graph(shader, w, h, t):
    off = gpu.Offscreen(_shader_graph.shader_graph(shader))
    d = off.render(w, h, time=t * shader.speed, opacity=shader.opacity,
                   clear=(0.08, 0.08, 0.08, 1.0))
    return [(d[i], d[i + 1], d[i + 2]) for i in range(0, len(d), 4)]


INPUTS = r"""
uniform sampler2D puikit_s0_a;
uniform sampler2D puikit_s1_b;
vec4 fill(vec4 pos) { return vec4(pos.x / pass_target.x, pos.y / pass_target.y, 0.5, 1.0); }
vec4 show(vec4 pos) {
    // The sizes of what the pass reads, and nothing at slot 2.
    vec2 uv = pos.xy / resolution;
    return vec4(pass_inputs[0].x / 64.0, pass_inputs[1].y / 64.0,
                pass_inputs[2].x + pass_inputs[0].w * 0.5,
                texture(puikit_s1_b, uv).r);
}
"""

CASES = {
    "single": (Shader(source="", source_glsl=SINGLE, opacity=0.5, ink=(0, 255, 0)), 8, 4),
    "passes": (Shader(source="", source_glsl=GRAPH, **GRAPH_PASSES), 4, 4),
    "inputs": (Shader(source="", source_glsl=INPUTS,
                      targets=(Target("a", scale=0.5), Target("b", size=(16, 8))),
                      passes=(Pass("fill", "a"), Pass("fill", "b"),
                              Pass("show", None, inputs=("a", "b")))), 64, 32),
    "geometry": (scenes.geometry_shader(), 160, 100),
    "depth": (scenes.depth_shader(), 64, 64),
    "screen_points": (scenes.screen_points_shader(), 64, 64),
    **{f"points_{b}": (scenes.points_shader(b), 64, 64) for b in sorted(scenes.POINT_BLENDS)},
}


@needs_both
@pytest.mark.parametrize("name", sorted(CASES))
def test_the_graph_draws_what_the_shader_renderer_draws(name):
    shader, w, h = CASES[name]
    if not _shader_graph.stages_available(_shader_graph.shader_graph(shader)):
        pytest.skip("no shader compiler, and no bundle holds these stages")
    for t in (0.0, 3.0):
        want, got = SHADER_RENDERER(shader, w, h, t), _graph(shader, w, h, t)
        worst = max(max(abs(a - b) for a, b in zip(p, q)) for p, q in zip(want, got))
        assert worst <= 1, f"{name} at {t}: off by {worst}"
        if name not in ("single", "passes", "inputs"):        # flat by design
            assert len(set(got)) > 1, "one flat colour"


@needs_both
def test_pass_inputs_are_the_sizes_of_what_the_pass_reads():
    shader, w, h = CASES["inputs"]
    # Input 0 is half the 64 x 32 frame, input 1 is 16 x 8, slot 2 is empty
    # (zeros) and the whole of input 0 is in use (w = 1).
    assert set(_graph(shader, w, h, 0.0)) == {(128, 32, 128)}
