"""A lit, textured cube, instanced - the first of PuiKit's 3D demos (#308).

What it shows of :mod:`puikit.gpu`:

- a vertex buffer (position, normal, uv) and a 16-bit index buffer;
- a second vertex buffer stepped per instance (offset, spin, tint);
- a std140 uniform block with matrices, packed by name (``pipeline.pack``) and
  bound as bytes with the draw;
- a sampled texture made on the CPU, with a sampler;
- a depth buffer, back faces culled.

:class:`CubeScene` records one frame into any colour/depth pair, so the same
code draws into the demo's view and into the test's offscreen texture.
"""

from __future__ import annotations

import math
import struct

from puikit import gpu
from puikit.gpu import mat

SHADER = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    mat4 view_proj;
    vec4 light_dir;     // towards the light, world space
    float time;
};
layout(set = 0, binding = 1) uniform sampler2D albedo;

#ifdef VERTEX
layout(location = 0) in vec3 position;
layout(location = 1) in vec3 normal;
layout(location = 2) in vec2 uv;
layout(location = 3) in vec4 placement;   // xyz offset, w spin phase
layout(location = 4) in vec4 tint;
layout(location = 0) out vec3 v_normal;
layout(location = 1) out vec2 v_uv;
layout(location = 2) out vec4 v_tint;

mat3 spin(float a) {
    float c = cos(a), s = sin(a);
    // About (1, 1, 0) / sqrt(2): a tumble that shows three faces.
    vec3 k = vec3(0.70710678, 0.70710678, 0.0);
    return mat3(c) + s * mat3(0.0, k.z, -k.y, -k.z, 0.0, k.x, k.y, -k.x, 0.0)
           + (1.0 - c) * outerProduct(k, k);
}

void main() {
    mat3 r = spin(time + placement.w);
    v_normal = r * normal;
    v_uv = uv;
    v_tint = tint;
    gl_Position = view_proj * vec4(r * position + placement.xyz, 1.0);
}
#else
layout(location = 0) in vec3 v_normal;
layout(location = 1) in vec2 v_uv;
layout(location = 2) in vec4 v_tint;
layout(location = 0) out vec4 color;

void main() {
    float diffuse = max(dot(normalize(v_normal), light_dir.xyz), 0.0);
    vec3 base = texture(albedo, v_uv).rgb * v_tint.rgb;
    color = vec4(base * (0.25 + 0.75 * diffuse), 1.0);
}
#endif
"""

#: The six faces: normal, then the two in-plane axes (u, v).
_FACES = (((1, 0, 0), (0, 0, -1), (0, 1, 0)), ((-1, 0, 0), (0, 0, 1), (0, 1, 0)),
          ((0, 1, 0), (1, 0, 0), (0, 0, -1)), ((0, -1, 0), (1, 0, 0), (0, 0, 1)),
          ((0, 0, 1), (1, 0, 0), (0, 1, 0)), ((0, 0, -1), (-1, 0, 0), (0, 1, 0)))


def cube_mesh(half: float = 0.5) -> "tuple[bytes, bytes, int]":
    """24 vertices (8 floats: position, normal, uv) and 36 counter-clockwise
    indices: ``(vertices, indices, index count)``."""
    verts, idx = [], []
    for n, u, v in _FACES:
        base = len(verts) // 8
        for su, sv in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            p = [half * (n[i] + su * u[i] + sv * v[i]) for i in range(3)]
            verts += p + list(n) + [(su + 1) / 2, (1 - sv) / 2]
        idx += [base, base + 1, base + 2, base, base + 2, base + 3]
    return struct.pack(f"<{len(verts)}f", *verts), struct.pack(f"<{len(idx)}H", *idx), len(idx)


def checker(size: int = 64, cells: int = 8) -> bytes:
    """An RGBA8 checkerboard, light and mid grey with a thin dark border."""
    out = bytearray()
    for y in range(size):
        for x in range(size):
            edge = x in (0, size - 1) or y in (0, size - 1)
            light = ((x * cells // size) + (y * cells // size)) % 2 == 0
            g = 40 if edge else (235 if light else 150)
            out += bytes((g, g, g, 255))
    return bytes(out)


#: Two instances by default: (offset xyz, spin phase), tint rgba.
INSTANCES = (((-0.8, 0.0, 0.0, 0.0), (1.0, 0.55, 0.25, 1.0)),
             ((0.8, 0.0, -0.5, 1.7), (0.3, 0.65, 1.0, 1.0)))


class CubeScene:
    """The cube's GPU objects; :meth:`frame` draws one frame."""

    def __init__(self, device, color_format: str = "rgba8unorm", instances=INSTANCES) -> None:
        self.device = device
        self.pipeline = device.create_render_pipeline(
            SHADER, vertex_defines={"VERTEX": 1}, name="cube.glsl",
            buffers=[gpu.VertexBufferLayout(32, (gpu.VertexAttribute(0, "float32x3", 0),
                                                 gpu.VertexAttribute(1, "float32x3", 12),
                                                 gpu.VertexAttribute(2, "float32x2", 24))),
                     gpu.VertexBufferLayout(32, (gpu.VertexAttribute(3, "float32x4", 0),
                                                 gpu.VertexAttribute(4, "float32x4", 16)),
                                            step_mode="instance")],
            targets=[gpu.ColorTarget(color_format)],
            primitive=gpu.Primitive(cull_mode="back"),
            depth_stencil=gpu.DepthStencil())
        vertices, indices, self.index_count = cube_mesh()
        self.vertices = device.create_buffer(vertices, "vertex")
        self.indices = device.create_buffer(indices, "index")
        self.set_instances(instances)
        self.texture = device.create_texture(64, 64, "rgba8unorm", ("sampled",), checker())
        self.sampler = device.create_sampler("nearest", "repeat")

    def set_instances(self, instances) -> None:
        data = b"".join(struct.pack("<8f", *place, *tint) for place, tint in instances)
        self.instance_count = len(instances)
        self.instance_buffer = self.device.create_buffer(data, "vertex")

    def uniforms(self, time: float, aspect: float) -> dict:
        eye = (0.0, 1.2, 3.2)
        view_proj = mat.multiply(mat.perspective(math.radians(50), aspect, 0.1, 20.0),
                                 mat.look_at(eye, (0.0, 0.0, -0.2)))
        light = (0.4, 0.8, 0.45)
        n = math.sqrt(sum(c * c for c in light))
        return {"view_proj": view_proj, "light_dir": [c / n for c in light] + [0.0],
                "time": time}

    def frame(self, encoder, color, depth, time: float,
              clear=None) -> None:
        """Record one frame into ``color`` (and ``depth``, same size)."""
        # The block goes with the draw (bytes), not through a buffer the GPU
        # may still be reading for the frame before.
        frame = self.pipeline.pack("Frame", self.uniforms(time, color.width / color.height))
        rp = encoder.begin_render_pass([gpu.ColorAttachment(color, clear=clear or (0.05, 0.06, 0.09, 1.0))],
                                       gpu.DepthAttachment(depth))
        rp.set_pipeline(self.pipeline)
        rp.set_vertex_buffer(0, self.vertices)
        rp.set_vertex_buffer(1, self.instance_buffer)
        rp.set_index_buffer(self.indices, "uint16")
        rp.set_bindings({0: frame, 1: (self.texture, self.sampler)})
        rp.draw_indexed(self.index_count, self.instance_count)
        rp.end()


class CubeDemo(CubeScene):
    title = "Lit cubes"
    elements = ("vertex + index buffers, a per-instance buffer, a uniform block, "
                "a sampled texture, depth, back-face culling")
