"""The shader toolchain (puikit/shaderc, #308)."""

import struct

import pytest

from puikit import shaderc
from puikit.shaderc import _reflect

HAVE_TOOLS = shaderc.missing() is None
needs_tools = pytest.mark.skipif(not HAVE_TOOLS, reason="glslang / spirv-cross not installed")

#: A lit, instanced, textured cube: a vertex buffer, a std140 block with a
#: matrix, a std430 storage buffer and a sampled texture.
CUBE = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    mat4 view_proj;
    vec4 light_dir;
    float time;
};
layout(std430, set = 0, binding = 1) readonly buffer Instances { vec4 offsets[]; };
layout(set = 0, binding = 2) uniform sampler2D albedo;
#ifdef VERTEX
layout(location = 0) in vec3 position;
layout(location = 1) in vec3 normal;
layout(location = 2) in vec2 uv;
layout(location = 0) out vec3 v_normal;
layout(location = 1) out vec2 v_uv;
void main() {
    vec4 o = offsets[gl_InstanceIndex];
    v_normal = normal;
    v_uv = uv;
    gl_Position = view_proj * vec4(position + o.xyz, 1.0);
}
#else
layout(location = 0) in vec3 v_normal;
layout(location = 1) in vec2 v_uv;
layout(location = 0) out vec4 color;
void main() {
    float lit = max(dot(normalize(v_normal), -light_dir.xyz), 0.0);
    color = vec4(texture(albedo, v_uv).rgb * lit, 1.0);
}
#endif
"""

#: The same without the storage buffer: what GL ES 3.0 can run.
PLAIN = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame { mat4 view_proj; vec4 tint; };
#ifdef VERTEX
layout(location = 0) in vec3 position;
void main() { gl_Position = view_proj * vec4(position, 1.0); }
#else
layout(location = 0) out vec4 color;
void main() { color = tint; }
#endif
"""

#: Reflection JSON as spirv-cross prints it, cut down to a uniform block.
REFLECT = {
    "entryPoints": [{"name": "main", "mode": "frag"}],
    "types": {"_9": {"name": "Frame", "members": [
        {"name": "view_proj", "type": "mat4", "offset": 0, "matrix_stride": 16},
        {"name": "light", "type": "vec3", "offset": 64},
        {"name": "time", "type": "float", "offset": 76},
        {"name": "weights", "type": "float", "array": [3], "array_size_is_literal": [True],
         "offset": 80, "array_stride": 16},
        {"name": "count", "type": "int", "offset": 128},
    ]}},
    "ubos": [{"type": "_9", "name": "Frame", "block_size": 132, "set": 0, "binding": 0}],
    "textures": [{"type": "sampler3D", "name": "volume", "set": 0, "binding": 3}],
    "outputs": [{"type": "vec4", "name": "a", "location": 0},
                {"type": "vec4", "name": "b", "location": 1}],
}


def _floats(data, offset, n):
    return struct.unpack_from(f"<{n}f", data, offset)


# --- reflection and packing (no compiler needed) ---------------------------------------

def test_reflection_reads_blocks_members_and_textures():
    refl = _reflect.parse(REFLECT, "fragment")
    frame = refl.by_name("Frame")
    assert (frame.kind, frame.set, frame.binding, frame.size) == ("uniform_buffer", 0, 0, 132)
    assert [m.name for m in frame.members] == ["view_proj", "light", "time", "weights", "count"]
    assert frame.members[3].array == (3,) and frame.members[3].array_stride == 16
    assert refl.resource(0, 3).type == "sampler3D"
    assert [v.name for v in refl.outputs] == ["a", "b"]


def test_values_go_to_the_offsets_reflection_gives():
    frame = _reflect.parse(REFLECT, "fragment").by_name("Frame")
    m = [[1, 2, 3, 4], [5, 6, 7, 8], [9, 10, 11, 12], [13, 14, 15, 16]]   # m[row][col]
    data = shaderc.pack(frame, {"view_proj": m, "light": (0.5, 0.25, 1.0), "time": 2.5,
                                "weights": [1, 2, 3], "count": 7})
    assert len(data) == 144                                   # 132 rounded up to 16
    assert _floats(data, 0, 4) == (1, 5, 9, 13)               # first column
    assert _floats(data, 48, 4) == (4, 8, 12, 16)             # last column
    assert _floats(data, 64, 4) == (0.5, 0.25, 1.0, 2.5)      # vec3, then the float in its pad
    assert [_floats(data, 80 + 16 * i, 1)[0] for i in range(3)] == [1, 2, 3]
    assert struct.unpack_from("<i", data, 128) == (7,)


def test_a_member_left_out_is_zero_and_a_wrong_one_is_refused():
    frame = _reflect.parse(REFLECT, "fragment").by_name("Frame")
    assert shaderc.pack(frame, {}) == bytes(144)
    with pytest.raises(shaderc.PackError, match="no member 'tme'"):
        shaderc.pack(frame, {"tme": 1.0})
    with pytest.raises(shaderc.PackError, match="vec3 takes 3 values"):
        shaderc.pack(frame, {"light": (1.0, 2.0)})
    with pytest.raises(shaderc.PackError, match="4 elements for an array of 3"):
        shaderc.pack(frame, {"weights": [1, 2, 3, 4]})


def test_what_a_target_lacks_is_said_before_drawing():
    refl = _reflect.parse({**REFLECT, "ssbos": [{"type": "_9", "name": "Data", "set": 0,
                                                 "binding": 1, "block_size": 0}]}, "fragment")
    assert shaderc.needs(refl) == {"storage_buffer", "texture3d", "multiple_outputs"}
    assert shaderc.unsupported(refl, "msl") == []
    assert shaderc.unsupported(refl, "essl") == [
        "fragment stage needs storage_buffer, which essl lacks"]


def test_the_key_changes_with_anything_that_changes_the_output():
    base = shaderc.cache_key("src", "vertex", {"A": 1}, toolchain="t1")
    assert base == shaderc.cache_key("src", "vertex", [("A", 1)], toolchain="t1")
    for other in (shaderc.cache_key("src2", "vertex", {"A": 1}, toolchain="t1"),
                  shaderc.cache_key("src", "fragment", {"A": 1}, toolchain="t1"),
                  shaderc.cache_key("src", "vertex", {"A": 2}, toolchain="t1"),
                  shaderc.cache_key("src", "vertex", {"A": 1}, ("msl",), toolchain="t1"),
                  shaderc.cache_key("src", "vertex", {"A": 1}, toolchain="t2")):
        assert other != base


# --- compiling ---------------------------------------------------------------------------

@needs_tools
def test_a_stage_compiles_for_every_target_with_its_slots_from_the_bindings():
    vs = shaderc.compile_stage(CUBE, "vertex", {"VERTEX": 1}, name="cube")
    assert vs.spirv[:4] == b"\x03\x02\x23\x07"               # the SPIR-V magic number
    # What the stage uses: the texture is read only by the fragment stage.
    kinds = {(r.binding, r.kind) for r in vs.reflection.resources}
    assert kinds == {(0, "uniform_buffer"), (1, "storage_buffer")}
    fs = shaderc.compile_stage(CUBE, "fragment", name="cube")
    assert (2, "sampled_texture") in {(r.binding, r.kind) for r in fs.reflection.resources}
    assert [v.name for v in vs.reflection.inputs] == ["position", "normal", "uv"]
    assert [m.offset for m in vs.reflection.by_name("Frame").members] == [0, 64, 80]
    msl, hlsl = vs.sources["msl"], vs.sources["hlsl"]
    assert "[[buffer(0)]]" in msl and "[[buffer(1)]]" in msl and "vertex " in msl
    assert "register(b0)" in hlsl and "register(t1)" in hlsl
    assert vs.entry == {"msl": "main0", "hlsl": "main", "essl": "main"}


@needs_tools
def test_gl_es_is_refused_a_storage_buffer_and_takes_the_rest():
    vs = shaderc.compile_stage(CUBE, "vertex", {"VERTEX": 1})
    assert shaderc.unsupported(vs, "essl") == [
        "vertex stage needs storage_buffer, which essl lacks"]
    plain = shaderc.compile_stage(PLAIN, "fragment")
    assert shaderc.unsupported(plain, "essl") == []
    assert plain.sources["essl"].startswith("#version 300 es")


@needs_tools
def test_a_compile_error_names_the_source_and_the_line():
    with pytest.raises(shaderc.ShaderError) as e:
        shaderc.compile_stage("#version 450\nvoid main() { undefined_thing(); }\n",
                              "fragment", name="broken.glsl")
    assert "broken.glsl" in str(e.value) and ":2:" in str(e.value)
    assert "undefined_thing" in str(e.value)


@needs_tools
def test_the_metal_source_is_one_metal_compiles():
    from puikit.backends._metal import HAVE_METAL
    if not HAVE_METAL:
        pytest.skip("Metal unavailable")
    import Metal
    device = Metal.MTLCreateSystemDefaultDevice()
    for stage, defines in (("vertex", {"VERTEX": 1}), ("fragment", None)):
        compiled = shaderc.compile_stage(CUBE, stage, defines)
        library, error = device.newLibraryWithSource_options_error_(
            compiled.sources["msl"], None, None)
        assert library is not None, error
        assert library.newFunctionWithName_(compiled.entry["msl"]) is not None


# --- precompiled bundles -----------------------------------------------------------

PLAIN = """#version 450
layout(location = 0) out vec4 color;
void main() { color = vec4(0.25); }
"""


@pytest.fixture
def clean_bundles(monkeypatch):
    """The module's bundle state, put back after the test."""
    monkeypatch.setattr(shaderc, "_bundled", dict(shaderc._bundled))
    monkeypatch.setattr(shaderc, "_recorded", {})
    shaderc._compile.cache_clear()
    yield
    shaderc._compile.cache_clear()


@needs_tools
def test_a_recorded_bundle_runs_where_the_tools_are_not(tmp_path, monkeypatch, clean_bundles):
    path = tmp_path / "shaders.zip"
    monkeypatch.setenv("PUIKIT_SHADER_BUNDLE_RECORD", str(path))
    made = shaderc.compile_stage(PLAIN, "fragment", {"X": 1}, targets=("msl",))
    assert shaderc.write_bundle(path) == 1
    monkeypatch.delenv("PUIKIT_SHADER_BUNDLE_RECORD")
    # Every target recorded, whichever the call asked for.
    monkeypatch.setattr(shaderc, "_bundled", {})
    assert shaderc.add_bundle(path) == 1
    assert shaderc.bundled(PLAIN, "fragment", {"X": 1})
    shaderc._compile.cache_clear()
    from puikit.shaderc import _tools
    monkeypatch.setattr(_tools, "glslang", lambda: None)
    monkeypatch.setattr(_tools, "spirv_cross", lambda: None)
    monkeypatch.setattr(_tools, "_library", lambda: None)
    got = shaderc.compile_stage(PLAIN, "fragment", {"X": 1}, targets=("hlsl", "essl"))
    assert got.sources["essl"].startswith("#version 300 es")
    assert got.reflection.outputs == made.reflection.outputs
    with pytest.raises(shaderc.ShaderError, match="not in the shader bundle"):
        shaderc.compile_stage(PLAIN + "\n", "fragment", targets=("hlsl",))


@needs_tools
def test_a_bundle_keeps_the_targets_it_is_asked_for(tmp_path, monkeypatch, clean_bundles):
    import zipfile
    path = tmp_path / "essl.zip"
    monkeypatch.setenv("PUIKIT_SHADER_BUNDLE_RECORD", str(tmp_path / "unused.zip"))
    shaderc.compile_stage(PLAIN, "fragment", {"Y": 1}, targets=("msl",))
    monkeypatch.delenv("PUIKIT_SHADER_BUNDLE_RECORD")
    assert shaderc.write_bundle(path, merge=False, targets=("essl",)) == 1
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        assert names[0] == "index.json"
        key = shaderc.bundle_key(PLAIN, "fragment", {"Y": 1})
        assert sorted(names[1:]) == [f"{key}/essl"]      # no SPIR-V, no other targets
    monkeypatch.setattr(shaderc, "_bundled", {})
    shaderc.add_bundle(path)
    assert shaderc.bundled(PLAIN, "fragment", {"Y": 1}, targets=("essl",))
    assert not shaderc.bundled(PLAIN, "fragment", {"Y": 1}, targets=("hlsl",))
    from puikit.shaderc import _tools
    monkeypatch.setattr(_tools, "glslang", lambda: None)
    monkeypatch.setattr(_tools, "spirv_cross", lambda: None)
    monkeypatch.setattr(_tools, "_library", lambda: None)
    got = shaderc.compile_stage(PLAIN, "fragment", {"Y": 1}, targets=("essl",))
    assert got.sources["essl"].startswith("#version 300 es") and got.spirv == b""
    with pytest.raises(shaderc.ShaderError, match="not in the shader bundle"):
        shaderc.compile_stage(PLAIN, "fragment", {"Y": 1}, targets=("hlsl",))
    with pytest.raises(shaderc.ShaderError, match="unknown target"):
        shaderc.write_bundle(path, targets=("spirv",))


def test_a_bundle_of_another_format_is_ignored(clean_bundles):
    assert shaderc.add_bundle({"format": -1, "stages": {"x": {}}}) == 0


def test_puikit_ships_its_own_shaders_precompiled():
    """scripts/make_shader_bundle.py made builtin.zip from these sources."""
    from puikit.backends import _scene_composite
    for source, stage, defines in _scene_composite.STAGES:
        key = shaderc.bundle_key(source, stage, defines)
        entry = shaderc._bundled.get(key)
        assert entry is not None, "run scripts/make_shader_bundle.py"
        assert entry.targets == set(shaderc.TARGETS)


@needs_tools
def test_reflection_lists_what_the_stage_uses_not_what_it_declares():
    # One source for several passes declares every input; each pass binds
    # only what it reads (OpenGL's active uniforms, Direct3D's reflection).
    src = """#version 450
layout(std140, set = 0, binding = 0) uniform F { vec4 x; };
layout(set = 0, binding = 1) uniform sampler2D a;
layout(set = 0, binding = 2) uniform sampler2D b;
layout(set = 0, binding = 3) uniform sampler2D c;
float never_called() { return texture(b, vec2(0.0)).r; }
layout(location = 0) out vec4 o;
void main() { o = texture(a, vec2(0.5)) * x; }
"""
    st = shaderc.compile_stage(src, "fragment", name="used.glsl")
    assert [r.binding for r in st.reflection.resources] == [0, 1]
    # And the sources declare no more: GL ES counts a std140 block active
    # whether read or not, and one left unbound fails the draw.
    unused = src.replace("o = texture(a, vec2(0.5)) * x;", "o = texture(a, vec2(0.5));")
    st = shaderc.compile_stage(unused, "fragment", name="unused.glsl")
    assert [r.binding for r in st.reflection.resources] == [1]
    declared = {"essl": "uniform F", "hlsl": "cbuffer", "msl": "constant F&"}
    for target, text in st.sources.items():
        assert declared[target] not in text, target
    assert all(declared[t] in text for t, text in
               shaderc.compile_stage(src, "fragment", name="used.glsl").sources.items())


VERT = """#version 450
void main() { gl_Position = vec4(vec2(gl_VertexIndex & 1, gl_VertexIndex >> 1) * 4.0 - 1.0, 0.0, 1.0); }
"""


@needs_tools
def test_a_graph_compiles_into_a_bundle(tmp_path, monkeypatch, clean_bundles):
    from puikit.gpu import ColorTarget, graph as g
    graph = g.RenderGraph(
        pipelines=[g.Pipeline("p", source=VERT, fragment_source=PLAIN,
                              fragment_defines={"X": 2},
                              targets=[ColorTarget(g.SCREEN_FORMAT)])],
        passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("p")])])
    path = tmp_path / "shaders.zip"
    monkeypatch.setenv("PUIKIT_SHADER_BUNDLE_RECORD", str(path))
    assert g.compile_stages(graph) == 2
    assert shaderc.write_bundle(path) == 2
    monkeypatch.setattr(shaderc, "_bundled", {})
    shaderc.add_bundle(path)
    assert shaderc.bundled(VERT, "vertex")
    # As the backends ask: the defines as given, in any spelling.
    assert shaderc.bundled(PLAIN, "fragment", {"X": "2"})
    # A GL ES client's fallback pipelines too (a target it cannot render to).
    fb = g.RenderGraph(
        textures=[g.Target("hdr", format="rgba16float", size=(4, 4), fallback="rgba8unorm")],
        pipelines=[g.Pipeline("p", source=VERT, fragment_source=PLAIN,
                              targets=[ColorTarget("rgba16float")]),
                   g.Pipeline("s", source=VERT, fragment_source=PLAIN,
                              targets=[ColorTarget(g.SCREEN_FORMAT)])],
        passes=[g.Pass(color=[g.Color("hdr")], draws=[g.Draw("p")], when="once"),
                g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("s")])])
    assert g.fallback_defines(fb) == {"PUIKIT_FALLBACK_hdr": "1"}
    assert g.compile_stages(fb) == 8
    assert shaderc.bundled(PLAIN, "fragment", {"PUIKIT_FALLBACK_hdr": 1}) is False
    shaderc.write_bundle(path, merge=False)
    monkeypatch.setattr(shaderc, "_bundled", {})
    shaderc.add_bundle(path)
    assert shaderc.bundled(PLAIN, "fragment", {"PUIKIT_FALLBACK_hdr": 1})
    assert shaderc.bundled(VERT, "vertex", {"PUIKIT_FALLBACK_hdr": "1"})
