"""Geometry passes (``Pass.vertex``, @preview) on Metal and Direct3D: the
translation of a GLSL vertex stage and its varyings, and what the scenes of
``geometry_scenes`` draw, read back pixel by pixel. The translation tests run
everywhere; the drawing ones skip where their GPU API is unavailable.
"""

import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import geometry_scenes as scenes  # noqa: E402
from puikit import Pass, Shader, Target  # noqa: E402
from puikit._glsl_dialects import hlsl_from_glsl, msl_from_glsl, stage_function  # noqa: E402
from puikit.backends import _bg_graph  # noqa: E402
from puikit.backends._metal import HAVE_METAL  # noqa: E402


# --- translation ------------------------------------------------------------------

def test_a_geometry_pass_names_its_stages():
    shader = scenes.depth_shader()
    entries, graph = shader._glsl_form()
    assert graph
    assert ("red_fs", False, "mesh") in entries
    assert ("quad_vs", False, "vertex") in entries
    assert ("show", True) in entries
    step = _bg_graph.plan(shader).frame[0]
    assert _bg_graph.functions(step, True) == ("pkx_vs_quad_vs", "pkx_mesh_red_fs")
    assert _bg_graph.functions(step, False) == ("quad_vs", "red_fs")


def test_stage_function_names():
    assert stage_function("show", True) == "show"
    assert stage_function("f", False, "mesh") == "pkx_mesh_f"
    assert stage_function("v", False, "vertex") == "pkx_vs_v"
    assert stage_function("v", True, "vertex") == "pkx_vs_v_screen"
    assert stage_function("v", False, "points") == "pkx_vs_v_points"


def test_a_points_pass_has_its_own_vertex_stage():
    entries, _ = scenes.points_shader("add")._glsl_form()
    assert ("dot_vs", False, "points") in entries


def _form(shader):
    entries, graph = shader._glsl_form()
    return shader.source_glsl, list(entries), graph


def test_msl_carries_the_varyings_between_the_stages():
    msl = msl_from_glsl(*_form(scenes.geometry_shader()))
    assert "vertex pkx_g" in msl and "pkx_vs_cube_vs(uint pkx_vid [[vertex_id]]" in msl
    assert "float4 tv0 [[user(tv0)]];" in msl
    assert "o.tv0 = s.tv0;" in msl
    assert "fragment float4 pkx_mesh_gbuffer(" in msl and "pkx_in.tv0" in msl
    # GL's depth range halved, and Y turned over for the offscreen target.
    assert "pkx_p.z = (pkx_p.z + pkx_p.w) * 0.5;" in msl
    assert "pkx_p.y = -pkx_p.y;" in msl


def test_a_vertex_stage_drawing_to_the_screen_keeps_y():
    msl = msl_from_glsl(*_form(scenes.screen_points_shader()))
    assert "pkx_vs_dot_vs_points_screen(" in msl
    assert "pkx_p.y = -pkx_p.y;" not in msl
    assert "o.psize = s.pkx_point_size;" in msl


def test_flat_varyings_stay_flat():
    source, entries, graph = _form(scenes.points_shader("add"))
    assert "[[user(dv0), flat]]" in msl_from_glsl(source, entries, graph)
    assert "nointerpolation float4 dv0 : TEXCOORD0;" in hlsl_from_glsl(
        source, entries, graph)["pkx_vs_dot_vs_points"]


def test_fragment_depth_is_returned_only_where_written():
    source, entries, graph = _form(scenes.depth_shader())
    msl = msl_from_glsl(source, entries, graph)
    assert "fragment pkx_fout pkx_mesh_depth_fs(" in msl
    assert "fragment float4 pkx_mesh_red_fs(" in msl
    hlsl = hlsl_from_glsl(source, entries, graph)
    assert "out float pkx_depth : SV_Depth" in hlsl["pkx_mesh_depth_fs"]
    assert "SV_Depth" not in hlsl["pkx_mesh_red_fs"].split("pkx_mesh_red_fs(")[1].split(")")[0]


def test_hlsl_draws_points_as_quads():
    source, entries, graph = _form(scenes.points_shader("add"))
    hlsl = hlsl_from_glsl(source, entries, graph)
    vs = hlsl["pkx_vs_dot_vs_points"]
    assert "pkx_vs_dot_vs_points(uint pkx_vid : SV_VertexID, uint pkx_iid : SV_InstanceID)" in vs
    assert "pkx_vid / 6u" in vs
    assert "pkx_point_size / max(pass_target.xy" in vs


def test_the_stages_list_varyings_in_the_same_order():
    source = """
#ifdef PUIKIT_VERTEX_STAGE
out vec4 zz; out vec2 aa;
vec4 v(int i, int j) { zz = vec4(1.0); aa = vec2(0.0); return vec4(0.0); }
#elif defined(PUIKIT_MESH)
in vec2 aa; in vec4 zz;
vec4 f(vec4 pos) { return zz + aa.xyxy; }
#endif
"""
    entries = [("f", True, "mesh"), ("v", True, "vertex")]
    hlsl = hlsl_from_glsl(source, entries, True)
    for fn in ("pkx_mesh_f", "pkx_vs_v_screen"):
        assert "float2 aa : TEXCOORD0; float4 zz : TEXCOORD1;" in hlsl[fn]


def test_an_unreadable_varying_is_refused():
    source = "#ifdef PUIKIT_VERTEX_STAGE\nout vec4 a[2];\nvec4 v(int i, int j) { return vec4(0.0); }\n#endif\n"
    with pytest.raises(ValueError):
        msl_from_glsl(source, [("v", False, "vertex")], True)


def test_a_full_screen_pass_into_a_depth_target_shares_its_attachment():
    shader = Shader(source="", source_glsl=scenes.DEPTH,
                    targets=(Target("d", depth=True),),
                    passes=(Pass("red_fs", "d"), Pass("show", None, inputs=("d",))))
    plan = _bg_graph.plan(shader)
    assert _bg_graph.pipeline_key(plan, plan.frame[0], True) == (None, "red_fs", "rgba16f", True,
                                                                 "replace")


# --- drawing: Metal ---------------------------------------------------------------

def _metal_frame(shader, width=64, height=64, elapsed=0.0, **kw):
    from puikit.backends._metal import MetalBackground
    r = MetalBackground()
    assert r.set_shader(shader), r.error
    tex = r.render_to_texture(width, height, elapsed, **kw)
    data = MetalBackground.texture_pixels(tex)

    def pixel(x, y):
        i = (y * width + x) * 4
        return (data[i + 2], data[i + 1], data[i])
    return pixel


def _close(a, b, slack=2):
    return all(abs(x - y) <= slack for x, y in zip(a, b))


# --- drawing: Direct3D 11 ---------------------------------------------------------

def _have_d3d():
    if sys.platform != "win32":
        return False
    from puikit.backends._d3d_shader import HAVE_D3D_SHADER
    return HAVE_D3D_SHADER


def _d3d_frame(shader, width=64, height=64, elapsed=0.0, **kw):
    from puikit.backends._d3d_shader import D3DShaderBackground
    r = D3DShaderBackground()
    assert r.set_shader(shader), r.error
    data = r.render_pixels(width, height, elapsed, **kw)
    assert data is not None, r.error

    def pixel(x, y):
        i = (y * width + x) * 4
        return (data[i + 2], data[i + 1], data[i])
    return pixel


class _Drawing:
    """The same checks for each backend; ``frame`` draws a scene."""

    frame = None

    @pytest.mark.parametrize("blend", sorted(scenes.POINT_BLENDS))
    def test_points_blend_as_gl_does(self, blend):
        pixel = type(self).frame(scenes.points_shader(blend))
        want = tuple(round(v * 255) for v in scenes.POINT_BLENDS[blend])
        assert _close(pixel(16, 48), want)

    def test_a_point_lands_where_gl_puts_it_and_is_its_size_across(self):
        pixel = type(self).frame(scenes.points_shader("replace"))
        lit = pixel(16, 48)
        assert lit != (0, 0, 0)
        assert pixel(19, 51) == lit and pixel(12, 44) == lit     # 9 px across
        assert pixel(22, 48) == (0, 0, 0) and pixel(16, 54) == (0, 0, 0)
        assert pixel(16, 16) == (0, 0, 0)                         # not turned over

    def test_a_point_drawn_to_the_screen_keeps_y(self):
        pixel = type(self).frame(scenes.screen_points_shader())
        assert _close(pixel(16, 16), (255, 128, 64))
        assert not _close(pixel(16, 48), (255, 128, 64))

    def test_fragment_depth_decides_the_depth_test(self):
        pixel = type(self).frame(scenes.depth_shader())
        assert pixel(10, 32) == (0, 255, 0)       # moved in front: drawn
        assert pixel(50, 32) == (255, 0, 0)       # moved behind: hidden

    @pytest.mark.parametrize("elapsed", [0.0, 3.0, 7.5])
    def test_meshes_match_the_trace(self, elapsed):
        pixel = type(self).frame(scenes.geometry_shader(), 320, 200, elapsed)
        counts = Counter(pixel(x, y) for x in range(320) for y in range(200))
        hits = counts[(128, 128, 128)]
        wrong = counts[(255, 0, 0)] + counts[(0, 255, 0)] + counts[(0, 0, 255)]
        assert hits > 10000
        assert wrong < hits * 0.01                 # silhouette pixels only

    def test_a_partial_frame_draws_geometry_into_its_part(self):
        # fraction 0.5: the pass draws the top-left 32 x 32 of each target,
        # as a 32 x 32 frame would, and the point keeps its size in pixels.
        pixel = type(self).frame(scenes.points_shader("replace"), fraction=0.5)
        lit = pixel(8, 24)
        assert _close(lit, (128, 32, 64))
        assert pixel(11, 27) == lit and pixel(14, 24) == (0, 0, 0)


@pytest.mark.skipif(not _have_d3d(), reason="D3D shader support unavailable")
class TestDirect3D(_Drawing):
    frame = staticmethod(_d3d_frame)


@pytest.mark.skipif(not HAVE_METAL, reason="Metal unavailable")
class TestMetal(_Drawing):
    frame = staticmethod(_metal_frame)
