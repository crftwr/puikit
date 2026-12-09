"""An ocean of sine waves: a mesh made in the vertex stage (#308 demo).

The shape of XeFM's wave background (mesh variant): no vertex buffer - the
grid's quads come from ``gl_VertexIndex`` and the heights from the time -
drawn as a lit ``triangle-list`` with depth, then its grid again as a
``line-list`` blended premultiplied "over" with ``less-equal`` depth and no
depth writes, so the lines sit on the surface without fighting it.
"""

from __future__ import annotations

from puikit import gpu

from common import orbit_camera

N = 96          # quads along each side
EXTENT = 2.4    # half the grid's width

SHADER = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    mat4 view_proj;
    vec4 eye;
    vec4 params;    // time, quads per side, half extent, 1 for lines
};
#ifdef VERTEX
layout(location = 0) out vec3 v_normal;
layout(location = 1) out vec3 v_world;
const ivec2 TRI[6] = ivec2[6](ivec2(0, 0), ivec2(0, 1), ivec2(1, 1),
                              ivec2(0, 0), ivec2(1, 1), ivec2(1, 0));
const ivec2 LINE[4] = ivec2[4](ivec2(0, 0), ivec2(1, 0), ivec2(0, 0), ivec2(0, 1));
float height(vec2 p, float t, out vec2 slope) {
    vec2 d1 = normalize(vec2(1.0, 0.3)), d2 = normalize(vec2(-0.4, 1.0));
    float a = dot(p, d1) * 2.2 + t * 1.3, b = dot(p, d2) * 3.1 + t * 1.7;
    float c = length(p) * 4.0 - t * 2.0;
    slope = d1 * 2.2 * 0.12 * cos(a) + d2 * 3.1 * 0.07 * cos(b)
            + normalize(p + 1e-4) * 4.0 * 0.03 * cos(c);
    return 0.12 * sin(a) + 0.07 * sin(b) + 0.03 * sin(c);
}
void main() {
    int n = int(params.y), lines = int(params.w);
    int per = lines == 1 ? 4 : 6;
    int quad = gl_VertexIndex / per, k = gl_VertexIndex % per;
    ivec2 corner = ivec2(quad % n, quad / n) + (lines == 1 ? LINE[k] : TRI[k]);
    vec2 p = (vec2(corner) / float(n) * 2.0 - 1.0) * params.z;
    vec2 slope;
    float y = height(p, params.x, slope) + (lines == 1 ? 0.002 : 0.0);
    v_normal = normalize(vec3(-slope.x, 1.0, -slope.y));
    v_world = vec3(p.x, y, p.y);
    gl_Position = view_proj * vec4(v_world, 1.0);
}
#else
layout(location = 0) in vec3 v_normal;
layout(location = 1) in vec3 v_world;
layout(location = 0) out vec4 color;
void main() {
    float fade = smoothstep(params.z, params.z * 0.6, length(v_world.xz));
    if (params.w > 0.5) {
        float a = 0.35 * fade;
        color = vec4(vec3(0.6, 0.95, 1.0) * a, a);          // premultiplied
        return;
    }
    vec3 n = normalize(v_normal), v = normalize(eye.xyz - v_world);
    vec3 sun = normalize(vec3(0.3, 0.8, -0.5));
    float diff = max(dot(n, sun), 0.0);
    float spec = pow(max(dot(reflect(-sun, n), v), 0.0), 60.0);
    float fres = pow(1.0 - max(dot(n, v), 0.0), 4.0);
    vec3 deep = vec3(0.0, 0.07, 0.15), sky = vec3(0.35, 0.55, 0.8);
    vec3 c = deep * (0.3 + diff) + sky * fres * 0.6 + vec3(1.0) * spec;
    color = vec4(c * fade, 1.0);
}
#endif
"""


class WaveDemo:
    title = "Wave mesh"
    elements = ("a grid made in the vertex stage, triangle-list + line-list, depth, "
                "premultiplied over with less-equal depth and no writes")

    def __init__(self, device, color_format: str) -> None:
        common = dict(vertex_defines={"VERTEX": 1}, name="wave.glsl")
        self.surface = device.create_render_pipeline(
            SHADER, targets=[gpu.ColorTarget(color_format)],
            depth_stencil=gpu.DepthStencil(), **common)
        self.lines = device.create_render_pipeline(
            SHADER, targets=[gpu.ColorTarget(color_format, gpu.BLEND_OVER)],
            primitive=gpu.Primitive("line-list"),
            depth_stencil=gpu.DepthStencil(depth_write=False, depth_compare="less-equal"),
            **common)

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        view_proj, eye = orbit_camera(time, color.width / color.height, distance=3.6,
                                      height=1.6, speed=0.1)
        rp = encoder.begin_render_pass([gpu.ColorAttachment(color, clear=clear or (0.0, 0.02, 0.05, 1.0))],
                                       gpu.DepthAttachment(depth))
        for pipeline, per, lines in ((self.surface, 6, 0.0), (self.lines, 4, 1.0)):
            rp.set_pipeline(pipeline)
            rp.set_bindings({0: pipeline.pack("Frame", {
                "view_proj": view_proj, "eye": list(eye) + [1.0],
                "params": [time, float(N), EXTENT, lines]})})
            rp.draw(N * N * per)
        rp.end()
