"""A cloud baked into a 3D texture, then ray marched (#308 demo).

The shape of XeFM's baked scenes (a ``once`` pass writing a 3D target): on
the first frame a fullscreen pass renders each slice of a 64^3 3D texture -
fbm density shaped into a lumpy ball - and from then on a fullscreen pass
marches rays through a ``sampler3D``, lit by a second march toward the sun.
"""

from __future__ import annotations

import math

from puikit import gpu

from common import FULLSCREEN_VERTEX, NOISE_GLSL

SIZE = 64

BAKE = """#version 450
layout(std140, set = 0, binding = 0) uniform Bake { vec4 slice; };   // z 0..1
layout(location = 0) in vec2 uv;
layout(location = 0) out vec4 color;
""" + NOISE_GLSL + """
void main() {
    vec3 p = vec3(uv, slice.x) * 2.0 - 1.0;
    float ball = 1.0 - smoothstep(0.35, 0.95, length(p * vec3(1.0, 1.3, 1.0)));
    float d = clamp(fbm3(p * 3.0 + 4.0) * 2.4 - 1.05 + ball * 0.6, 0.0, 1.0) * ball;
    color = vec4(d, 0.0, 0.0, 1.0);
}
"""

MARCH = """#version 450
layout(std140, set = 0, binding = 0) uniform Camera {
    vec4 eye;       // xyz, aspect
    vec4 forward;   // xyz, time
    vec4 right;
    vec4 up;
};
layout(set = 0, binding = 1) uniform sampler3D volume;
layout(location = 0) in vec2 uv;
layout(location = 0) out vec4 color;

vec2 box(vec3 ro, vec3 rd) {
    vec3 inv = 1.0 / rd, t0 = (-1.0 - ro) * inv, t1 = (1.0 - ro) * inv;
    vec3 lo = min(t0, t1), hi = max(t0, t1);
    return vec2(max(max(lo.x, lo.y), lo.z), min(min(hi.x, hi.y), hi.z));
}
// textureLod, not texture: sampled in a loop of varying length, where an
// implicit-gradient sample has no derivatives to take (Direct3D's compiler
// refuses it; the volume has one level anyway).
float density(vec3 p) { return textureLod(volume, p * 0.5 + 0.5, 0.0).r; }

void main() {
    vec2 p = (uv * 2.0 - 1.0) * vec2(eye.w, -1.0);
    vec3 ro = eye.xyz, rd = normalize(forward.xyz * 1.8 + right.xyz * p.x + up.xyz * p.y);
    vec3 sky = mix(vec3(0.55, 0.7, 0.9), vec3(0.12, 0.25, 0.5), rd.y * 0.5 + 0.5);
    vec3 sun = normalize(vec3(0.5, 0.8, 0.3));
    vec2 t = box(ro, rd);
    vec3 acc = vec3(0.0);
    float trans = 1.0;
    if (t.x < t.y && t.y > 0.0) {
        float step = 2.0 * 1.7320508 / 96.0, s = max(t.x, 0.0);
        for (int i = 0; i < 96 && s < t.y && trans > 0.02; ++i) {
            vec3 q = ro + rd * s;
            float d = density(q);
            if (d > 0.01) {
                float shade = 0.0;
                for (int j = 1; j <= 4; ++j) shade += density(q + sun * 0.12 * float(j));
                vec3 light = vec3(1.0, 0.95, 0.85) * exp(-shade * 1.6) + vec3(0.25, 0.35, 0.5);
                float a = 1.0 - exp(-d * step * 9.0);
                acc += trans * a * light;
                trans *= 1.0 - a;
            }
            s += step;
        }
    }
    color = vec4(acc + sky * trans, 1.0);
}
"""


class VolumeDemo:
    title = "Baked volume"
    #: Paints every pixel: as a foreground it is drawn translucent (DemoSwitcher).
    paints_all = True
    elements = ("a 3D texture written slice by slice once (render to slice), "
                "then sampled as sampler3D in a ray march")

    def __init__(self, device, color_format: str) -> None:
        self.device = device
        self.bake = device.create_render_pipeline(
            FULLSCREEN_VERTEX, fragment_source=BAKE, name="volume_bake.glsl",
            targets=[gpu.ColorTarget("rgba8unorm")])
        self.march = device.create_render_pipeline(
            FULLSCREEN_VERTEX, fragment_source=MARCH, name="volume_march.glsl",
            targets=[gpu.ColorTarget(color_format)])
        self.volume = device.create_texture(SIZE, SIZE, "rgba8unorm", ("render", "sampled"),
                                            depth=SIZE)
        self.sampler = device.create_sampler("linear", "clamp-to-edge")
        self.baked = False

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        # clear: unused - every pixel is painted.
        if not self.baked:
            # The bake: one pass per slice, recorded ahead of this frame's march.
            for z in range(SIZE):
                rp = encoder.begin_render_pass([gpu.ColorAttachment(self.volume, slice=z)])
                rp.set_pipeline(self.bake)
                rp.set_bindings({0: self.bake.pack("Bake", {"slice": [(z + 0.5) / SIZE, 0, 0, 0]})})
                rp.draw(3)
                rp.end()
            self.baked = True
        a = time * 0.2
        eye = (3.0 * math.sin(a), 0.9, 3.0 * math.cos(a))
        f = [-c for c in eye]
        n = math.sqrt(sum(c * c for c in f))
        f = [c / n for c in f]
        r = [f[1] * 0 - f[2] * 1, f[2] * 0 - f[0] * 0, f[0] * 1 - f[1] * 0]   # f x up
        n = math.sqrt(sum(c * c for c in r))
        r = [c / n for c in r]
        u = [r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0]]
        rp = encoder.begin_render_pass([gpu.ColorAttachment(color)])
        rp.set_pipeline(self.march)
        rp.set_bindings({0: self.march.pack("Camera", {
            "eye": list(eye) + [color.width / color.height], "forward": f + [time],
            "right": r + [0.0], "up": u + [0.0]}), 1: (self.volume, self.sampler)})
        rp.draw(3)
        rp.end()
