"""Shader is deprecated (1.54, removed in 2.0): building one warns at the
app's call, naming the render graph to use; PuiKit's own copies do not."""

import warnings

import pytest

from puikit import Shader
from puikit.background import _copy_shader, glsl_from_hlsl

pytestmark = pytest.mark.filterwarnings("default::DeprecationWarning")


def test_a_shader_warns_at_the_apps_call():
    with pytest.warns(DeprecationWarning, match=r"puikit\.Shader .*PuiKit 2\.0.*RenderGraph") as rec:
        Shader(source="", source_glsl="vec4 x;")
    assert rec[0].filename == __file__


def test_glsl_from_hlsl_warns():
    with pytest.warns(DeprecationWarning, match=r"glsl_from_hlsl .*PuiKit 2\.0"):
        glsl_from_hlsl("float4 puikit_bg_fragment(float4 pos : SV_Position) : SV_Target "
                       "{ return float4(0, 0, 0, 1); }")


def test_puikits_own_copy_does_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        shader = Shader(source="", source_glsl="vec4 x;")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        copy = _copy_shader(shader, source_glsl="vec4 y;")
    assert copy.source_glsl == "vec4 y;" and shader.source_glsl == "vec4 x;"
    assert copy.label == shader.label
