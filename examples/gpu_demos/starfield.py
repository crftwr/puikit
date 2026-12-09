"""Stars flying past, drawn as points (#308 demo).

The shape of XeFM's starfield (mesh variant): no vertex buffer - each point's
place comes from hashing ``gl_VertexIndex`` - drawn as ``point-list`` with
``gl_PointSize``, soft discs from ``gl_PointCoord``. Faint nebula puffs go
first with a ``max`` blend (they never brighten each other), then the stars
add on top.
"""

from __future__ import annotations

from puikit import gpu

STARS = 6000
PUFFS = 90

SHADER = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    vec4 view;      // aspect, time, pixel scale, 1 for puffs / 0 for stars
};
#ifdef VERTEX
layout(location = 0) out vec4 v_color;
float hash(float n) { return fract(sin(n) * 43758.5453123); }
void main() {
    float i = float(gl_VertexIndex), puff = view.w;
    vec2 xy = vec2(hash(i * 1.17 + puff * 7.0), hash(i * 2.31 + 0.5 + puff)) * 2.0 - 1.0;
    float speed = puff > 0.5 ? 0.01 : 0.12;
    float z = fract(hash(i * 3.71 + puff * 3.0) - view.y * speed);   // 1 far .. 0 near
    float d = mix(0.05, 1.0, z);
    vec2 screen = xy * (puff > 0.5 ? 1.2 : 0.6) / d;
    gl_Position = vec4(screen.x / view.x, screen.y, z, 1.0);
    float fade = smoothstep(1.0, 0.75, z) * smoothstep(0.0, 0.08, z);
    if (puff > 0.5) {
        gl_PointSize = mix(260.0, 90.0, z) * view.z;
        vec3 hue = 0.5 + 0.5 * cos(6.2831 * (hash(i * 9.1) + vec3(0.0, 0.33, 0.67)));
        v_color = vec4(hue * 0.22 * fade, 1.0);
    } else {
        gl_PointSize = mix(6.0, 1.0, z) * view.z;
        v_color = vec4(vec3(0.85, 0.9, 1.0) * fade, 1.0);
    }
}
#else
layout(location = 0) in vec4 v_color;
layout(location = 0) out vec4 color;
void main() {
    float r = length(gl_PointCoord * 2.0 - 1.0);
    float a = view.w > 0.5 ? pow(max(1.0 - r, 0.0), 2.0) : smoothstep(1.0, 0.2, r);
    color = vec4(v_color.rgb * a, a);
}
#endif
"""


class StarfieldDemo:
    title = "Starfield"
    elements = ("points from gl_VertexIndex alone (gl_PointSize, gl_PointCoord), "
                "max and additive blending")

    def __init__(self, device, color_format: str) -> None:
        def pipeline(blend):
            return device.create_render_pipeline(
                SHADER, vertex_defines={"VERTEX": 1}, name="starfield.glsl",
                targets=[gpu.ColorTarget(color_format, blend)],
                primitive=gpu.Primitive("point-list"))
        self.puffs = pipeline(gpu.BLEND_MAX)
        self.stars = pipeline(gpu.BLEND_ADD)

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        aspect, scale = color.width / color.height, color.height / 700.0
        rp = encoder.begin_render_pass([gpu.ColorAttachment(color, clear=clear or (0.0, 0.0, 0.02, 1.0))])
        for pipeline, count, puff in ((self.puffs, PUFFS, 1.0), (self.stars, STARS, 0.0)):
            rp.set_pipeline(pipeline)
            rp.set_bindings({0: pipeline.pack("Frame", {"view": [aspect, time, scale, puff]})})
            rp.draw(count)
        rp.end()
