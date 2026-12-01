"""puikit.background.glsl_from_hlsl: HLSL respelled as GLSL ES 3.00."""

import shutil
import subprocess

import pytest

from puikit.background import Shader, glsl_from_hlsl

HLSL = r"""
Texture2D map : register(t0);
Texture3D vol : register(t1);
SamplerState s : register(s0);
static const float4 TABLE[2] = { float4(1, 2, 3, 4), float4(5, 6, 7, 8), };
float3 tint(float3 c) { return saturate(lerp(c, frac(c), 0.5f)); }
float width_of(Texture2D t) { uint w, h; t.GetDimensions(w, h); return float(w); }
float4 puikit_bg_fragment(float4 pos : SV_Position) : SV_Target {
    float3x3 m = float3x3(1, 0, 0, 0, 1, 0, 0, 0, 1);
    float3 c = mul(m, map.SampleLevel(s, pos.xy, 0).rgb);
    [unroll] for (int i = 0; i < 2; i++) c += TABLE[i].xyz;
    c += vol.SampleLevel(s, float3(0.5, 0.5, 0.5), 0).rgb * width_of(map);
    return float4(pow(tint(c), 2.2), (float)1);
}
"""


def test_the_spellings_change():
    out = glsl_from_hlsl(HLSL)
    assert "uniform sampler2D puikit_s0_map;" in out
    assert "uniform sampler3D puikit_s1_vol;" in out
    assert "SamplerState" not in out and "[unroll]" not in out
    assert "const vec4 TABLE[2] = vec4[2](vec4(1, 2, 3, 4), vec4(5, 6, 7, 8));" in out
    assert "textureLod(puikit_s0_map, pos.xy, float(0))" in out
    assert "mix(c, fract(c), 0.5)" in out and "saturate(" in out
    assert "vec4 puikit_bg_fragment(vec4 pos)" in out
    assert "((textureLod(puikit_s0_map, pos.xy, float(0)).rgb) * (m))" in out   # mul(m, v)
    assert "puikit_pow(" in out and "float(1)" in out
    assert "uint(textureSize(t, 0).x)" in out


@pytest.mark.skipif(shutil.which("glslangValidator") is None, reason="needs glslangValidator")
def test_the_result_compiles(tmp_path):
    program = Shader(source="msl", source_glsl=glsl_from_hlsl(HLSL)).pass_program_glsl(
        "puikit_bg_fragment", True)
    path = tmp_path / "pass.frag"
    path.write_text(program)
    result = subprocess.run(["glslangValidator", "-S", "frag", str(path)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout
