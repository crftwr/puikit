"""A textured globe that comes and goes (#308 demo).

The shape of XeFM's Earth (an equirectangular photograph): an image -
here a map made on the CPU, so the demo needs no asset - uploaded as
``rgba8unorm-srgb`` so sampling returns linear values, with its whole mip
chain generated on the GPU and a sampler that repeats around and clamps at
the poles. The camera pulls back far enough that the minified map leans on
the small mips; without them it would shimmer.
"""

from __future__ import annotations

import math

from puikit import gpu
from puikit.gpu import mat

from common import sphere_mesh

MAP_W, MAP_H = 512, 256

SHADER = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    mat4 view_proj;
    mat4 model;
    vec4 light;     // xyz towards the light
};
layout(set = 0, binding = 1) uniform sampler2D map;
#ifdef VERTEX
layout(location = 0) in vec3 position;
layout(location = 1) in vec3 normal;
layout(location = 2) in vec2 uv;
layout(location = 0) out vec3 v_normal;
layout(location = 1) out vec2 v_uv;
void main() {
    v_normal = mat3(model) * normal;
    v_uv = uv;
    gl_Position = view_proj * model * vec4(position, 1.0);
}
#else
layout(location = 0) in vec3 v_normal;
layout(location = 1) in vec2 v_uv;
layout(location = 0) out vec4 color;
void main() {
    vec3 albedo = texture(map, v_uv).rgb;              // linear: the map is sRGB
    float lit = max(dot(normalize(v_normal), light.xyz), 0.0);
    vec3 c = albedo * (0.06 + 0.94 * lit);
    color = vec4(pow(c, vec3(1.0 / 2.2)), 1.0);         // the target is not sRGB
}
#endif
"""


def world_map(width: int = MAP_W, height: int = MAP_H) -> bytes:
    """An equirectangular map: sine-sum continents, ice caps and a graticule
    every 30 degrees, as sRGB-encoded RGBA8 rows top (north) first."""
    out = bytearray(width * height * 4)
    for y in range(height):
        lat = math.pi * (0.5 - (y + 0.5) / height)
        cl = math.cos(lat)
        for x in range(width):
            lon = 2 * math.pi * (x + 0.5) / width
            h = (math.sin(lon * 2 + 1.3) * cl + math.sin(lon * 3 - lat * 4) * 0.6
                 + math.sin(lon * 7 + lat * 5) * 0.25 + math.sin(lat * 3 + 0.5) * 0.5)
            if abs(lat) > 1.2:
                r, g, b = 235, 240, 245
            elif h > 0.45:
                r, g, b = (70, 130, 60) if h < 1.1 else (150, 125, 80)
            else:
                r, g, b = 20, 60 + int(30 * max(h + 1, 0)), 130
            if (x * 12) % width < 12 or (y * 6) % height < 6:   # graticule
                r, g, b = 230, 200, 90
            i = (y * width + x) * 4
            out[i:i + 4] = bytes((r, g, b, 255))
    return bytes(out)


_MAP: "bytes | None" = None


class GlobeDemo:
    title = "Textured globe"
    elements = ("an image texture in rgba8unorm-srgb, its mip chain generated on the GPU, "
                "repeat/clamp per axis, a 32-bit index buffer")

    def __init__(self, device, color_format: str) -> None:
        global _MAP
        if _MAP is None:
            _MAP = world_map()
        self.pipeline = device.create_render_pipeline(
            SHADER, vertex_defines={"VERTEX": 1}, name="globe.glsl",
            buffers=[gpu.VertexBufferLayout(32, (gpu.VertexAttribute(0, "float32x3", 0),
                                                 gpu.VertexAttribute(1, "float32x3", 12),
                                                 gpu.VertexAttribute(2, "float32x2", 24)))],
            targets=[gpu.ColorTarget(color_format)],
            primitive=gpu.Primitive(cull_mode="back"), depth_stencil=gpu.DepthStencil())
        vertices, indices, self.index_count = sphere_mesh()
        self.vertices = device.create_buffer(vertices, "vertex")
        self.indices = device.create_buffer(indices, "index")
        self.map = device.create_texture(MAP_W, MAP_H, "rgba8unorm-srgb", ("sampled",), _MAP,
                                         mip_levels="full")
        device.generate_mipmaps(self.map)
        self.sampler = device.create_sampler("linear", ("repeat", "clamp-to-edge"),
                                             mipmap_filter="linear")

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        distance = 2.4 + 9.0 * (0.5 - 0.5 * math.cos(time * 0.35))
        view_proj = mat.multiply(
            mat.perspective(math.radians(40), color.width / color.height, 0.1, 50.0),
            mat.look_at((0.0, 0.4, distance), (0.0, 0.0, 0.0)))
        model = mat.multiply(mat.rotation((0.0, 0.0, 1.0), math.radians(23.4)),
                             mat.rotation((0.0, 1.0, 0.0), time * 0.3))
        light = (0.8, 0.3, 0.6)
        n = math.sqrt(sum(c * c for c in light))
        rp = encoder.begin_render_pass([gpu.ColorAttachment(color, clear=clear or (0.0, 0.0, 0.0, 1.0))],
                                       gpu.DepthAttachment(depth))
        rp.set_pipeline(self.pipeline)
        rp.set_vertex_buffer(0, self.vertices)
        rp.set_index_buffer(self.indices, "uint32")
        rp.set_bindings({0: self.pipeline.pack("Frame", {
            "view_proj": view_proj, "model": model, "light": [c / n for c in light] + [0.0]}),
            1: (self.map, self.sampler)})
        rp.draw_indexed(self.index_count)
        rp.end()
