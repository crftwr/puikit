"""puikit.gpu, layer 1 (#308): the cube demo drawn offscreen, and validation."""

import math
import os
import sys

import pytest

from puikit import gpu, shaderc
from puikit.gpu import mat

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "examples", "gpu_demos"))
import cube  # noqa: E402

HAVE_GPU = bool(gpu.available_backends()) and shaderc.missing() is None
needs_gpu = pytest.mark.skipif(not HAVE_GPU, reason="no GPU backend or shader tools here")

W, H = 240, 160
CLEAR = (0.05, 0.06, 0.09, 1.0)


@pytest.fixture(scope="module")
def device():
    return gpu.Device()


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
        gpu.validate_pipeline([gpu.VertexBufferLayout(8, (gpu.VertexAttribute(0, "float32x3", 0),))],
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
        [gpu.ColorAttachment(color)], gpu.DepthAttachment(depth))
    rp.set_pipeline(scene.pipeline)
    rp.set_vertex_buffer(0, scene.vertices)
    rp.set_vertex_buffer(1, scene.instance_buffer)
    rp.set_index_buffer(scene.indices)
    rp.set_bindings({0: scene.frame_buffer})
    with pytest.raises(gpu.GpuError, match="binding 1"):
        rp.draw_indexed(scene.index_count)
    rp.set_bindings({0: device.create_buffer(size=16, usage="uniform"),
                     1: (scene.texture, scene.sampler)})
    with pytest.raises(gpu.GpuError, match="needs .* bytes"):
        rp.draw_indexed(scene.index_count)
    rp.set_bindings({0: scene.frame_buffer, 1: (scene.texture, scene.sampler)})
    rp.draw_indexed(scene.index_count)
    rp.end()


@needs_gpu
def test_uniforms_pack_by_name_and_reject_unknown_members(device):
    scene = cube.CubeScene(device)
    data = scene.pipeline.pack("Frame", scene.uniforms(0.0, 1.5))
    assert len(data) == scene.pipeline.block_size("Frame") == 96   # 84, rounded up to 16
    with pytest.raises(Exception, match="nope"):
        scene.pipeline.pack("Frame", {"nope": 1.0})
