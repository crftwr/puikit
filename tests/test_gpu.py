"""puikit.gpu layer 1, internal since PuiKit 1.54 (#308): a cube drawn
offscreen (gpu_cube.py), and validation."""

import math
import os
import sys

import pytest

from puikit import gpu, shaderc
from puikit.gpu import mat
from puikit.gpu import _device

sys.path.insert(0, os.path.dirname(__file__))
import gpu_cube as cube  # noqa: E402

HAVE_GPU = bool(_device.available_backends()) and shaderc.available()
needs_gpu = pytest.mark.skipif(not HAVE_GPU, reason="no GPU backend or shader tools here")

W, H = 240, 160
CLEAR = (0.05, 0.06, 0.09, 1.0)


@pytest.fixture(scope="module")
def device():
    return _device.Device()


def render(device, scene, time=0.6):
    color = device.create_texture(W, H, "rgba8unorm", ("render", "sampled"))
    depth = device.create_texture(W, H, "depth32float", ("render",))
    enc = device.create_command_encoder()
    scene.frame(enc, color, depth, time, clear=CLEAR)
    device.submit(enc)
    return device.read_texture(color)


def pixel(data, x, y):
    i = (y * W + x) * 4
    return tuple(data[i:i + 4])


# -- matrices (no GPU) -------------------------------------------------------

def test_perspective_maps_near_and_far_to_0_and_1():
    p = mat.perspective(math.radians(60), 1.5, 0.5, 10.0)
    for z, want in ((-0.5, 0.0), (-10.0, 1.0)):
        c = mat.transform(p, (0.0, 0.0, z))
        assert c[2] / c[3] == pytest.approx(want, abs=1e-9)


def test_look_at_puts_the_eye_at_the_origin_looking_down_minus_z():
    v = mat.look_at((1.0, 2.0, 3.0), (1.0, 2.0, 0.0))
    assert mat.transform(v, (1.0, 2.0, 3.0))[:3] == pytest.approx([0.0, 0.0, 0.0])
    assert mat.transform(v, (1.0, 2.0, 0.0))[:3] == pytest.approx([0.0, 0.0, -3.0])


def test_multiply_composes_right_to_left():
    m = mat.multiply(mat.translation(1, 0, 0), mat.scale(2))
    assert mat.transform(m, (1.0, 1.0, 1.0))[:3] == pytest.approx([3.0, 2.0, 2.0])


# -- the cube, offscreen -----------------------------------------------------

@needs_gpu
def test_cube_draws_lit_textured_cubes_over_the_clear_colour(device):
    data = render(device, cube.CubeScene(device))
    clear = tuple(round(c * 255) for c in CLEAR)
    for x, y in ((0, 0), (W - 1, 0), (0, H - 1), (W - 1, H - 1)):
        assert pixel(data, x, y) == pytest.approx(clear, abs=1)
    # The orange cube sits left of centre, the blue one right.
    left = [pixel(data, x, H // 2) for x in range(W // 6, W // 3)]
    right = [pixel(data, x, H // 2) for x in range(2 * W // 3, 5 * W // 6)]
    assert any(p[0] > p[2] + 40 for p in left)
    assert any(p[2] > p[0] + 40 for p in right)
    # The checker texture shows: the left cube's face is not one flat colour.
    assert len({p[:3] for p in left}) > 3


@needs_gpu
def test_depth_keeps_the_nearer_cube_whatever_the_draw_order(device):
    near = ((0.0, 0.0, 0.6, 0.0), (1.0, 0.0, 0.0, 1.0))
    far = ((0.0, 0.0, -1.2, 0.0), (0.0, 0.0, 1.0, 1.0))
    for order in ((near, far), (far, near)):
        data = render(device, cube.CubeScene(device, instances=order))
        r, g, b, _ = pixel(data, W // 2, H // 2)
        assert r > 30 and b < 10, order


@needs_gpu
def test_frames_differ_over_time(device):
    scene = cube.CubeScene(device)
    assert render(device, scene, 0.0) != render(device, scene, 1.5)


# -- validation --------------------------------------------------------------

def _layouts(position_format="float32x3", with_instance=True):
    out = [gpu.VertexBufferLayout(32, (gpu.VertexAttribute(0, position_format, 0),
                                       gpu.VertexAttribute(1, "float32x3", 12),
                                       gpu.VertexAttribute(2, "float32x2", 24)))]
    if with_instance:
        out.append(gpu.VertexBufferLayout(32, (gpu.VertexAttribute(3, "float32x4", 0),
                                               gpu.VertexAttribute(4, "float32x4", 16)),
                                          step_mode="instance"))
    return out


def _pipeline(device, **kw):
    args = dict(vertex_defines={"VERTEX": 1}, buffers=_layouts(),
                targets=[gpu.ColorTarget("rgba8unorm")], depth_stencil=gpu.DepthStencil())
    args.update(kw)
    return device.create_render_pipeline(cube.SHADER, **args)


@needs_gpu
def test_a_shader_input_with_no_attribute_is_refused(device):
    with pytest.raises(gpu.GpuError, match="location 3"):
        _pipeline(device, buffers=_layouts(with_instance=False))


@needs_gpu
def test_an_attribute_of_the_wrong_width_is_refused(device):
    with pytest.raises(gpu.GpuError, match="float32x2"):
        _pipeline(device, buffers=_layouts("float32x2"))


def test_an_attribute_past_its_stride_is_refused():
    with pytest.raises(gpu.GpuError, match="stride"):
        _device.validate_pipeline([gpu.VertexBufferLayout(8, (gpu.VertexAttribute(0, "float32x3", 0),))],
                              [gpu.ColorTarget("rgba8unorm")], gpu.Primitive(), None)


@needs_gpu
def test_a_glsl_error_names_the_shader(device):
    with pytest.raises(gpu.GpuError, match="broken.glsl"):
        device.create_render_pipeline("#version 450\nvoid main() { nope; }\n", name="broken.glsl",
                                      targets=[gpu.ColorTarget("rgba8unorm")])


@needs_gpu
def test_drawing_with_a_binding_unset_is_refused(device):
    scene = cube.CubeScene(device)
    color = device.create_texture(8, 8, "rgba8unorm", ("render",))
    depth = device.create_texture(8, 8, "depth32float", ("render",))
    rp = device.create_command_encoder().begin_render_pass(
        [_device.ColorAttachment(color)], _device.DepthAttachment(depth))
    rp.set_pipeline(scene.pipeline)
    rp.set_vertex_buffer(0, scene.vertices)
    rp.set_vertex_buffer(1, scene.instance_buffer)
    rp.set_index_buffer(scene.indices)
    rp.set_bindings({0: scene.pipeline.pack("Frame", scene.uniforms(0.0, 1.0))})
    with pytest.raises(gpu.GpuError, match="binding 1"):
        rp.draw_indexed(scene.index_count)
    rp.set_bindings({0: device.create_buffer(size=16, usage="uniform"),
                     1: (scene.texture, scene.sampler)})
    with pytest.raises(gpu.GpuError, match="needs .* bytes"):
        rp.draw_indexed(scene.index_count)
    rp.set_bindings({0: scene.pipeline.pack("Frame", {}), 1: (scene.texture, scene.sampler)})
    rp.draw_indexed(scene.index_count)
    rp.end()


FILL = """#version 450
layout(std140, set = 0, binding = 0) uniform Fill { vec4 value; };
layout(location = 0) out vec4 color;
void main() { color = value; }
"""

FULLSCREEN = """#version 450
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""


def _fill(device, pipeline, attachment, value):
    enc = device.create_command_encoder()
    rp = enc.begin_render_pass([attachment])
    rp.set_pipeline(pipeline)
    rp.set_bindings({0: pipeline.pack("Fill", {"value": value})})
    rp.draw(3)
    rp.end()
    device.submit(enc)


@needs_gpu
def test_bytes_bind_a_uniform_block_per_draw(device):
    # Two draws, two values, one submit: bytes go with each draw.
    pipeline = device.create_render_pipeline(FULLSCREEN, fragment_source=FILL,
                                             targets=[gpu.ColorTarget("rgba8unorm")])
    a = device.create_texture(4, 4, "rgba8unorm", ("render",))
    b = device.create_texture(4, 4, "rgba8unorm", ("render",))
    enc = device.create_command_encoder()
    for tex, v in ((a, [1, 0, 0, 1]), (b, [0, 0, 1, 1])):
        rp = enc.begin_render_pass([_device.ColorAttachment(tex)])
        rp.set_pipeline(pipeline)
        rp.set_bindings({0: pipeline.pack("Fill", {"value": v})})
        rp.draw(3)
        rp.end()
    device.submit(enc)
    assert device.read_texture(a)[:4] == bytes((255, 0, 0, 255))
    assert device.read_texture(b)[:4] == bytes((0, 0, 255, 255))
    rp = device.create_command_encoder().begin_render_pass([_device.ColorAttachment(a)])
    rp.set_pipeline(pipeline)
    rp.set_bindings({0: b"\0" * 8})
    with pytest.raises(gpu.GpuError, match="needs 16 bytes"):
        rp.draw(3)
    rp.set_bindings({0: b"\0" * 5000})
    with pytest.raises(gpu.GpuError, match="use a buffer"):
        rp.draw(3)
    rp.set_bindings({0: b"\0" * 16})
    rp.draw(3)
    rp.end()


@needs_gpu
def test_a_3d_texture_renders_and_reads_back_slice_by_slice(device):
    pipeline = device.create_render_pipeline(FULLSCREEN, fragment_source=FILL,
                                             targets=[gpu.ColorTarget("rgba8unorm")])
    vol = device.create_texture(4, 4, "rgba8unorm", ("render", "sampled"), depth=3)
    assert vol.dimension == "3d"
    for z in range(3):
        _fill(device, pipeline, _device.ColorAttachment(vol, slice=z), [z / 2, 0, 0, 1])
    assert [device.read_texture(vol, slice=z)[0] for z in range(3)] == [0, 128, 255]
    with pytest.raises(gpu.GpuError, match="slice 3 of 3"):
        device.create_command_encoder().begin_render_pass([_device.ColorAttachment(vol, slice=3)])
    flat = device.create_texture(4, 4, "rgba8unorm", ("render",))
    with pytest.raises(gpu.GpuError, match="2D texture"):
        device.create_command_encoder().begin_render_pass([_device.ColorAttachment(flat, slice=1)])


@needs_gpu
def test_a_sampler3d_takes_only_a_3d_texture(device):
    source = """#version 450
layout(set = 0, binding = 0) uniform sampler3D vol;
layout(location = 0) out vec4 color;
void main() { color = texture(vol, vec3(0.5)); }
"""
    pipeline = device.create_render_pipeline(FULLSCREEN, fragment_source=source,
                                             targets=[gpu.ColorTarget("rgba8unorm")])
    out = device.create_texture(2, 2, "rgba8unorm", ("render",))
    rp = device.create_command_encoder().begin_render_pass([_device.ColorAttachment(out)])
    rp.set_pipeline(pipeline)
    rp.set_bindings({0: (device.create_texture(2, 2), device.create_sampler())})
    with pytest.raises(gpu.GpuError, match="sampler3D"):
        rp.draw(3)
    rp.set_bindings({0: (device.create_texture(2, 2, depth=2), device.create_sampler())})
    rp.draw(3)
    rp.end()


@needs_gpu
def test_mipmaps_are_generated_from_level_0(device):
    data = bytes((255, 255, 255, 255, 0, 0, 0, 255) * 4 + (0, 0, 0, 255, 255, 255, 255, 255) * 4)
    tex = device.create_texture(8, 2, "rgba8unorm", ("sampled",), data, mip_levels="full")
    assert tex.mip_levels == 4                     # 8x2, 4x1, 2x1, 1x1
    device.generate_mipmaps(tex)
    one = device.read_texture(tex, level=1)
    assert len(one) == 4 * 1 * 4
    assert all(120 <= v <= 135 for i, v in enumerate(one) if i % 4 != 3)   # averaged grey
    with pytest.raises(gpu.GpuError, match="mip levels"):
        device.create_texture(8, 2, mip_levels=5)
    with pytest.raises(gpu.GpuError, match="level 4"):
        device.read_texture(tex, level=4)


@needs_gpu
def test_samplers_take_a_mode_per_axis_and_a_mip_filter(device):
    device.create_sampler("linear", ("repeat", "clamp-to-edge"), mipmap_filter="linear")
    with pytest.raises(gpu.GpuError, match="mipmap_filter"):
        device.create_sampler(mipmap_filter="cubic")
    with pytest.raises(gpu.GpuError, match="address"):
        device.create_sampler("linear", ("repeat", "wrap"))


@needs_gpu
def test_points_take_their_size_from_the_shader(device):
    source = """#version 450
#ifdef VERTEX
void main() { gl_PointSize = 6.0; gl_Position = vec4(0.0, 0.0, 0.0, 1.0); }
#else
layout(location = 0) out vec4 color;
void main() { color = vec4(1.0); }
#endif
"""
    pipeline = device.create_render_pipeline(source, vertex_defines={"VERTEX": 1},
                                             targets=[gpu.ColorTarget("rgba8unorm")],
                                             primitive=gpu.Primitive("point-list"))
    out = device.create_texture(16, 16, "rgba8unorm", ("render",))
    enc = device.create_command_encoder()
    rp = enc.begin_render_pass([_device.ColorAttachment(out, clear=(0, 0, 0, 1))])
    rp.set_pipeline(pipeline)
    rp.draw(1)
    rp.end()
    device.submit(enc)
    px = device.read_texture(out)
    lit = sum(1 for i in range(0, len(px), 4) if px[i] == 255)
    if "point_size" in device.capabilities:
        assert lit == 36                           # a 6x6 square in the middle
    else:
        assert lit == 1                            # Direct3D 11: a point is a pixel


@needs_gpu
def test_uniforms_pack_by_name_and_reject_unknown_members(device):
    scene = cube.CubeScene(device)
    data = scene.pipeline.pack("Frame", scene.uniforms(0.0, 1.5))
    assert len(data) == scene.pipeline.block_size("Frame") == 96   # 84, rounded up to 16
    with pytest.raises(Exception, match="nope"):
        scene.pipeline.pack("Frame", {"nope": 1.0})
