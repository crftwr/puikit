"""Spheres traced per pixel that write their own depth (#308 demo).

The shape of XeFM's traced meshes (Crystal's panels, the geometry tests'
fragment depth): each sphere is a quad made from ``gl_InstanceIndex`` and
``gl_VertexIndex``, and the fragment stage intersects the real sphere and
writes ``gl_FragDepth``, so the spheres cut into the floor - a plain mesh -
and into each other exactly where the true surfaces cross.
"""

from __future__ import annotations

import math

from puikit import gpu
from puikit.gpu import mat

SPHERES = 9

SHADER = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    mat4 view;
    mat4 proj;
    vec4 params;    // time, 1 for spheres / 0 for the floor
};
#ifdef VERTEX
layout(location = 0) out vec3 v_view;        // the vertex in view space
layout(location = 1) flat out vec4 v_sphere; // centre in view space, radius
layout(location = 2) flat out vec3 v_color;
layout(location = 3) out vec3 v_world;       // the floor's point, interpolated
const vec2 CORNER[6] = vec2[6](vec2(-1, -1), vec2(1, -1), vec2(1, 1),
                               vec2(-1, -1), vec2(1, 1), vec2(-1, 1));
void main() {
    vec2 c = CORNER[gl_VertexIndex];
    if (params.y < 0.5) {                      // the floor: one big quad at y = -0.5
        vec4 w = vec4(c.x * 6.0, -0.5, c.y * 6.0, 1.0);
        v_view = (view * w).xyz;
        v_sphere = vec4(0.0);
        v_color = vec3(0.0);
        v_world = w.xyz;
        gl_Position = proj * view * w;
        return;
    }
    float i = float(gl_InstanceIndex), t = params.x;
    float a = i / 9.0 * 6.2831 + t * 0.4;
    float r = 0.28 + 0.12 * sin(i * 1.7);
    vec3 centre = vec3(cos(a) * 1.0, -0.5 + r * 0.6 + 0.25 * sin(t * 1.3 + i), sin(a) * 1.0);
    vec3 cv = (view * vec4(centre, 1.0)).xyz;
    v_view = cv + vec3(c * r * 1.6, 0.0);
    v_sphere = vec4(cv, r);
    v_color = 0.5 + 0.5 * cos(6.2831 * (i * 0.11 + vec3(0.0, 0.33, 0.67)));
    v_world = centre;
    gl_Position = proj * vec4(v_view, 1.0);
}
#else
layout(location = 0) in vec3 v_view;
layout(location = 1) flat in vec4 v_sphere;
layout(location = 2) flat in vec3 v_color;
layout(location = 3) in vec3 v_world;
layout(location = 0) out vec4 color;
void main() {
    vec3 light = normalize((view * vec4(0.4, 1.0, 0.3, 0.0)).xyz);
    if (params.y < 0.5) {
        vec2 g = floor(v_world.xz * 2.0);
        float check = mod(g.x + g.y, 2.0);
        float fade = smoothstep(6.0, 2.0, length(v_world.xz));
        color = vec4(mix(vec3(0.16), vec3(0.3), check) * fade, 1.0);
        gl_FragDepth = gl_FragCoord.z;
        return;
    }
    vec3 rd = normalize(v_view), oc = -v_sphere.xyz;
    float b = dot(oc, rd), h = b * b - (dot(oc, oc) - v_sphere.w * v_sphere.w);
    if (h < 0.0) discard;
    vec3 hit = rd * (-b - sqrt(h));
    vec3 n = normalize(hit - v_sphere.xyz);
    float diff = max(dot(n, light), 0.0);
    float spec = pow(max(dot(reflect(-light, n), -rd), 0.0), 40.0);
    color = vec4(v_color * (0.15 + 0.85 * diff) + spec * 0.6, 1.0);
    vec4 clip = proj * vec4(hit, 1.0);
    gl_FragDepth = clip.z / clip.w;
}
#endif
"""


class ImpostorDemo:
    title = "Fragment depth"
    elements = ("quads from gl_InstanceIndex, a sphere traced per pixel writing "
                "gl_FragDepth, intersecting a mesh and each other")

    def __init__(self, device, color_format: str) -> None:
        self.pipeline = device.create_render_pipeline(
            SHADER, vertex_defines={"VERTEX": 1}, name="impostor.glsl",
            targets=[gpu.ColorTarget(color_format)], depth_stencil=gpu.DepthStencil())

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        a = time * 0.15
        eye = (3.2 * math.sin(a), 1.4, 3.2 * math.cos(a))
        view = mat.look_at(eye, (0.0, -0.3, 0.0))
        proj = mat.perspective(math.radians(45), color.width / color.height, 0.1, 30.0)
        rp = encoder.begin_render_pass([gpu.ColorAttachment(color, clear=clear or (0.03, 0.03, 0.05, 1.0))],
                                       gpu.DepthAttachment(depth))
        rp.set_pipeline(self.pipeline)
        for spheres, count in ((0.0, 1), (1.0, SPHERES)):
            rp.set_bindings({0: self.pipeline.pack("Frame", {
                "view": view, "proj": proj, "params": [time, spheres, 0.0, 0.0]})})
            rp.draw(6, count)
        rp.end()
