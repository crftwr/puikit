"""puikit._glsl_dialects: a scene's source_glsl respelled as MSL and HLSL, so one
source serves Metal and Direct3D too."""

import shutil
import subprocess

import pytest

from puikit.background import (SHADER_PRELUDE, Pass, Shader, Target, hlsl_from_glsl,
                               msl_from_glsl)
from puikit._glsl_dialects import preprocess
from puikit.backends._metal import HAVE_METAL, MetalBackground

metal_only = pytest.mark.skipif(not HAVE_METAL, reason="Metal unavailable")
needs_glslang = pytest.mark.skipif(shutil.which("glslangValidator") is None,
                                   reason="needs glslangValidator")

#: Two passes: the first writes a 4 x 1 target from the GLSL features the
#: translations have to respell - a struct and its constructor, arrays (a
#: constant one dynamically indexed, a local one, one passed by value), out
#: and inout parameters, a mutable global, mod / atan / lessThan, a loop hint
#: and a macro. The second reads the target back three ways.
GRAPH = r"""
#define HALF(x) ((x) * 0.5)
struct Cell { vec3 c; float w; };
const float TABLE[4] = float[4](0.1, 0.2, 0.3, 0.4);
float g_gain = 1.0;
uniform sampler2D puikit_s0_cells;

void split(in float x, out float lo, inout float hi) { lo = floor(x); hi += x - lo; }
float total(float a[3]) { return a[0] + a[1] + a[2]; }
Cell cell_at(int i) {
    float lo, hi = 0.0;
    split(1.25, lo, hi);
    float parts[3] = float[3](TABLE[i], hi, lo);
    return Cell(vec3(total(parts) * 0.25), HALF(1.0));
}
vec4 bake(vec4 pos) {
    int i = int(pos.x);
    Cell k = cell_at(i);
    g_gain = 2.0;
    float m = mod(-0.25, 1.0);                       // 0.75, not -0.25
    float a = atan(1.0, 1.0) / 3.14159265 * 4.0;     // 1
    bool b = all(lessThan(vec2(0.0), vec2(1.0)));
    float acc = 0.0;
    PUIKIT_LOOP for (int j = 0; j < 2; j++) acc += 0.125;
    return vec4(k.c.x * g_gain * 0.5, m * a, b ? acc : 0.0, k.w);
}
float fetched(sampler2D map, int i) { return texelFetch(map, ivec2(i, 0), 0).r; }
vec4 show(vec4 pos) {
    vec2 uv = (vec2(2.0, 0.0) + 0.5) / pass_inputs[0].xy;
    vec4 s = texture(puikit_s0_cells, uv);
    vec4 l = textureLod(puikit_s0_cells, uv, 0.0);
    ivec2 n = textureSize(puikit_s0_cells, 0);
    return vec4(fetched(puikit_s0_cells, 2), s.g, l.b, float(n.x) / 8.0);
}
"""

GRAPH_PASSES = dict(
    targets=(Target("cells", size=(4, 1), format="rgba16f"),),
    passes=(Pass("bake", "cells"), Pass("show", None, inputs=("cells",))))

SINGLE = """
vec4 puikit_bg_fragment(vec2 pos) {
    return vec4(pos.x < 4.0 ? 1.0 : 0.0, opacity, ink.g, 1.0);
}
"""


def graph_entries():
    return [("bake", False), ("show", True)]


# --- the spellings --------------------------------------------------------------------

def test_msl_puts_the_mutable_state_in_a_struct():
    out = msl_from_glsl(GRAPH, graph_entries(), True)
    assert "constant array<float, 4> TABLE = array<float, 4>{0.1, 0.2, 0.3, 0.4};" in out
    assert "struct Scene {" in out and "float g_gain = 1.0;" in out
    assert "texture2d<float> puikit_s0_cells;" in out
    assert "void split(float x, thread float &lo, thread float &hi)" in out
    assert "float total(array<float, 3> a)" in out
    assert "Cell{float3(total(parts) * 0.25), HALF(1.0)}" in out
    assert "pkx_mod(-0.25, 1.0)" in out and "atan2(1.0, 1.0)" in out
    assert "((float2(0.0)) < (float2(1.0)))" in out
    assert "PUIKIT_LOOP" not in out
    assert "map.read(uint2(int2(i, 0)), uint(0))" in out
    assert "puikit_s0_cells.sample(puikit_s0_cells_smp, uv, level(0.0))" in out
    assert "fetched(puikit_s0_cells, puikit_s0_cells_smp, 2)" in out
    assert "fragment float4 bake(" in out and "fragment float4 show(" in out
    assert "return s.show(pos);" in out


def test_msl_keeps_each_pass_to_what_it_reaches():
    out = msl_from_glsl(GRAPH, graph_entries(), True)
    # bake reads no texture: its Scene has none, and its fragment takes none.
    bake_ns, show_ns = out.split("fragment float4 bake(")[0], out.split("fragment float4 bake(")[1]
    assert "texture2d<float> puikit_s0_cells;" not in bake_ns.split("namespace pkx_g0")[1]
    assert "float fetched(" not in bake_ns.split("namespace pkx_g0")[1]
    assert "[[texture(0)]]" in show_ns


def test_hlsl_keeps_the_globals_and_wraps_the_entries():
    out = hlsl_from_glsl(GRAPH, graph_entries(), True)
    assert set(out) == {"bake", "show"} and out["bake"] is out["show"]
    text = out["show"]
    assert "static const float TABLE[4] = {0.1, 0.2, 0.3, 0.4};" in text
    assert "static float g_gain = 1.0;" in text
    assert "Texture2D<float4> puikit_s0_cells : register(t0);" in text
    assert "SamplerState puikit_s0_cells_smp : register(s0);" in text
    assert "pkx_make_Cell(((float3)(total(parts) * 0.25)), HALF(1.0))" in text
    assert "[loop] for" in text and "lerp(" not in text
    assert "map.Load(int3(int2(i, 0), 0))" in text
    assert "puikit_s0_cells.SampleLevel(puikit_s0_cells_smp, uv, 0.0)" in text
    assert "float fetched(Texture2D<float4> map, SamplerState map_smp, int i)" in text
    assert ("float4 show(float4 pos : SV_Position) : SV_Target "
            "{ return pkx_entry_show(pos); }") in text


def test_the_single_pass_form_takes_the_position_as_a_vec2():
    msl = msl_from_glsl(SINGLE, [("puikit_bg_fragment", True)], False)
    assert "return s.puikit_bg_fragment(pos.xy);" in msl
    assert "PassUniforms" not in msl.split("fragment float4 puikit_bg_fragment(")[1]
    hlsl = hlsl_from_glsl(SINGLE, [("puikit_bg_fragment", True)], False)
    assert "return pkx_entry_puikit_bg_fragment(pos.xy);" in hlsl["puikit_bg_fragment"]


def test_a_pass_specific_branch_gets_its_own_translation():
    src = """
#ifdef PUIKIT_SCREEN
vec4 tone(vec4 c) { return c * 0.5; }
#else
vec4 tone(vec4 c) { return c; }
#endif
vec4 a(vec4 pos) { return tone(vec4(1.0)); }
vec4 b(vec4 pos) { return tone(vec4(1.0)); }
"""
    hlsl = hlsl_from_glsl(src, [("a", False), ("b", True)], True)
    assert "c * 0.5" in hlsl["b"] and "c * 0.5" not in hlsl["a"]
    msl = msl_from_glsl(src, [("a", False), ("b", True)], True)
    assert msl.count("struct Scene {") == 2


def test_preprocess_resolves_the_conditionals_it_is_given():
    text = """
#define LAYERS 3
#if LAYERS > 2 && defined(PUIKIT_MESH)
mesh
#elif !defined(PUIKIT_MESH)
flat
#else
other
#endif
"""
    assert "mesh" in preprocess(text, {"PUIKIT_MESH": "1"})
    assert "flat" in preprocess(text, {}) and "mesh" not in preprocess(text, {})
    assert "#define LAYERS 3" in preprocess(text, {})


def test_names_the_targets_reserve_are_renamed():
    src = "vec4 puikit_bg_fragment(vec2 pos) { float line = 1.0; float half = 2.0; " \
          "return vec4(line, half, 0.0, 1.0); }"
    assert "line_" in hlsl_from_glsl(src, [("puikit_bg_fragment", True)], False)["puikit_bg_fragment"]
    assert "half_" in msl_from_glsl(src, [("puikit_bg_fragment", True)], False)


@pytest.mark.parametrize("src, message", [
    ("uniform float extra;\nvec4 puikit_bg_fragment(vec2 pos) { return vec4(extra); }",
     "only samplers"),
    ("vec4 puikit_bg_fragment(vec2 pos) { float pkx_a = 1.0; return vec4(pkx_a); }",
     "reserved"),
    ("vec4 puikit_bg_fragment(vec2 pos) { return gl_FragCoord; }", "gl_FragCoord"),
])
def test_what_does_not_translate_says_why(src, message):
    with pytest.raises(ValueError, match=message):
        msl_from_glsl(src, [("puikit_bg_fragment", True)], False)


def test_matrices_are_refused_for_hlsl_only():
    src = "vec4 puikit_bg_fragment(vec2 pos) { mat2 m = mat2(1.0); return vec4(m * pos, 0.0, 1.0); }"
    assert "float2x2 m = float2x2(1.0);" in msl_from_glsl(src, [("puikit_bg_fragment", True)], False)
    with pytest.raises(ValueError, match="matrices"):
        hlsl_from_glsl(src, [("puikit_bg_fragment", True)], False)


# --- Shader ---------------------------------------------------------------------------

def test_a_shader_with_only_glsl_has_a_program_for_every_backend():
    shader = Shader(source="", source_glsl=GRAPH, **GRAPH_PASSES)
    assert shader.program.startswith(SHADER_PRELUDE)
    assert "fragment float4 show(" in shader.program
    assert set(shader.hlsl_sources()) == {"bake", "show"}


def test_source_and_source_hlsl_still_win():
    shader = Shader(source="// msl", source_hlsl="// hlsl", source_glsl=GRAPH, **GRAPH_PASSES)
    assert shader.program.endswith("// msl")
    assert shader.hlsl_sources() == {"bake": "// hlsl", "show": "// hlsl"}


def test_a_translation_error_reaches_the_compiler_as_one():
    shader = Shader(source="", source_glsl="uniform float x;\n")
    assert "#error source_glsl does not translate: only samplers" in shader.program
    assert "#error" in shader.hlsl_sources()["puikit_bg_fragment"]


# --- compiled and run -----------------------------------------------------------------

@metal_only
def test_the_msl_runs_and_computes_what_the_glsl_says():
    r = MetalBackground()
    assert r.set_shader(Shader(source="", source_glsl=GRAPH, **GRAPH_PASSES)), r.error
    px = MetalBackground.texture_pixels(r.render_to_texture(2, 2, 0.0))
    b, g, red, a = px[0], px[1], px[2], px[3]
    # show(): bake()'s red at texel 2 (TABLE[2] + 0.25 + 1, a quarter of it,
    # doubled and halved: 0.3875), its green (0.75), its blue (0.25), width / 8.
    assert abs(red / 255 - 0.3875) < 0.01
    assert abs(g / 255 - 0.75) < 0.01
    assert abs(b / 255 - 0.25) < 0.01


@metal_only
def test_the_single_pass_form_runs():
    r = MetalBackground()
    shader = Shader(source="", source_glsl=SINGLE, opacity=0.5, ink=(0, 255, 0))
    assert r.set_shader(shader), r.error
    px = MetalBackground.texture_pixels(r.render_to_texture(8, 1, 0.0))
    assert px[2] == 255 and px[4 * 6 + 2] == 0       # red only left of x = 4


@needs_glslang
@pytest.mark.parametrize("entry", ["bake", "show"])
def test_the_hlsl_compiles(tmp_path, entry):
    import puikit
    import os
    import re
    src = open(os.path.join(os.path.dirname(puikit.__file__), "backends", "_d3d_shader.py")).read()
    prelude = re.search(r'HLSL_PRELUDE = """\\\n(.*?)"""', src, re.S).group(1)
    path = tmp_path / f"{entry}.hlsl"
    path.write_text(prelude + "\n" + hlsl_from_glsl(GRAPH, graph_entries(), True)[entry])
    result = subprocess.run(["glslangValidator", "-D", "-V", "-o", os.devnull, "-S", "frag",
                             "-e", entry, str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout
