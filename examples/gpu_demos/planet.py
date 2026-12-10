"""A planet ray traced per pixel in one fullscreen pass (#308 demo).

The shape of XeFM's Earth and Pelagic backgrounds: no geometry at all - a
triangle covering the target, made from ``gl_VertexIndex`` with no vertex
buffer, and a fragment stage that traces a sphere, shades fbm continents,
clouds and an atmosphere rim, over a hashed star field.
"""

from __future__ import annotations

from puikit import gpu

from common import FULLSCREEN_VERTEX, NOISE_GLSL

FRAGMENT = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    vec4 view;      // aspect, time, 0, 0
};
layout(location = 0) in vec2 uv;
layout(location = 0) out vec4 color;
""" + NOISE_GLSL + """
mat3 spin_y(float a) { float c = cos(a), s = sin(a); return mat3(c, 0, -s, 0, 1, 0, s, 0, c); }

void main() {
    float aspect = view.x, t = view.y;
    vec2 p = (uv * 2.0 - 1.0) * vec2(aspect, -1.0);
    vec3 ro = vec3(0.0, 0.0, 3.2), rd = normalize(vec3(p, -2.2));
    vec3 sun = normalize(vec3(-0.6, 0.35, 0.7));
    // Stars: a hashed grid, twinkling.
    vec2 cell = floor(uv * vec2(aspect, 1.0) * 180.0);
    float star = step(0.996, hash31(vec3(cell, 1.0)));
    vec3 col = vec3(star * (0.6 + 0.4 * sin(t * 3.0 + hash31(vec3(cell, 2.0)) * 40.0)));
    float b = dot(ro, rd), c = dot(ro, ro) - 1.0, h = b * b - c;
    if (h > 0.0) {
        vec3 n = normalize(ro + rd * (-b - sqrt(h)));
        vec3 q = spin_y(t * 0.12) * n;
        float land = fbm3(q * 2.2);
        float clouds = smoothstep(0.55, 0.8, fbm3(q * 3.5 + vec3(t * 0.03, 0.0, 0.0)));
        vec3 sea = mix(vec3(0.02, 0.08, 0.22), vec3(0.04, 0.2, 0.4), land);
        vec3 ground = mix(vec3(0.15, 0.32, 0.1), vec3(0.45, 0.38, 0.22), smoothstep(0.55, 0.7, land));
        vec3 surf = land > 0.52 ? ground : sea;
        surf = mix(surf, vec3(0.95), clouds);
        float lit = max(dot(n, sun), 0.0);
        float rim = pow(1.0 - max(dot(n, -rd), 0.0), 3.0);
        col = surf * (0.04 + lit) + vec3(0.3, 0.55, 1.0) * rim * (0.2 + lit);
    }
    // A glow just outside the limb: the atmosphere seen edge on.
    float miss = length(cross(ro, rd));
    col += vec3(0.2, 0.45, 1.0) * smoothstep(1.25, 1.0, miss) * step(1.0, miss) * 0.6;
    color = vec4(col, 1.0);
}
"""


class PlanetDemo:
    title = "Ray-traced planet"
    #: Paints every pixel: as a foreground it is drawn translucent (DemoSwitcher).
    paints_all = True
    elements = "a fullscreen pass with no vertex buffer (gl_VertexIndex), all shading per pixel"

    def __init__(self, device, color_format: str) -> None:
        self.pipeline = device.create_render_pipeline(
            FULLSCREEN_VERTEX, fragment_source=FRAGMENT, name="planet.glsl",
            targets=[gpu.ColorTarget(color_format)])

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        # clear: unused - every pixel is painted.
        rp = encoder.begin_render_pass([gpu.ColorAttachment(color)])
        rp.set_pipeline(self.pipeline)
        rp.set_bindings({0: self.pipeline.pack(
            "Frame", {"view": [color.width / color.height, time, 0.0, 0.0]})})
        rp.draw(3)
        rp.end()
