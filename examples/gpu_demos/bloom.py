"""Glowing orbs through an HDR bloom chain (#308 demo).

The shape of XeFM's multi-pass scenes (Crystal, the lens passes): the scene
is drawn into a full-size ``rgba16float`` target with values well above 1,
a bright pass halves it, a separable blur runs across and then down at half
size - the same pipeline twice, its direction given per draw - and a last
pass adds the glow back, tone maps and writes the screen.
"""

from __future__ import annotations

from puikit import gpu

from common import FULLSCREEN_VERTEX, SizedTargets

ORBS = 28

SCENE = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    vec4 view;      // aspect, time, 0, 0
};
#ifdef VERTEX
layout(location = 0) out vec2 v_local;
layout(location = 1) out vec3 v_color;
const vec2 CORNER[6] = vec2[6](vec2(-1, -1), vec2(1, -1), vec2(1, 1),
                               vec2(-1, -1), vec2(1, 1), vec2(-1, 1));
void main() {
    float i = float(gl_InstanceIndex), t = view.y;
    float a = i * 2.39996 + t * (0.2 + 0.03 * mod(i, 5.0));
    float r = 0.25 + 0.6 * fract(i * 0.618);
    vec2 center = vec2(cos(a) * r * 1.4, sin(a * 1.3) * r * 0.75);
    float size = 0.03 + 0.05 * fract(i * 0.37);
    v_local = CORNER[gl_VertexIndex];
    v_color = (0.5 + 0.5 * cos(6.2831 * (fract(i * 0.13) + vec3(0.0, 0.33, 0.67)))) * 6.0;
    vec2 p = center + v_local * size * 3.0;
    gl_Position = vec4(p.x / view.x, p.y, 0.0, 1.0);
}
#else
layout(location = 0) in vec2 v_local;
layout(location = 1) in vec3 v_color;
layout(location = 0) out vec4 color;
void main() {
    float d = length(v_local) * 3.0;            // 1 at the orb's edge
    float core = smoothstep(1.0, 0.85, d);
    float halo = exp(-d * d * 0.6) * 0.15;
    color = vec4(v_color * (core + halo), 1.0);
}
#endif
"""

POST = """#version 450
layout(std140, set = 0, binding = 0) uniform Post {
    vec4 params;    // bright: texel; blur: texel step; composite: strength
};
layout(set = 0, binding = 1) uniform sampler2D src;
#if defined(COMPOSITE)
layout(set = 0, binding = 2) uniform sampler2D glow;
#endif
layout(location = 0) in vec2 uv;
layout(location = 0) out vec4 color;
void main() {
#if defined(BRIGHT)
    vec2 o = params.xy * 0.5;
    vec3 c = (texture(src, uv + vec2(-o.x, -o.y)).rgb + texture(src, uv + vec2(o.x, -o.y)).rgb
            + texture(src, uv + vec2(-o.x, o.y)).rgb + texture(src, uv + vec2(o.x, o.y)).rgb) * 0.25;
    color = vec4(max(c - 1.0, 0.0), 1.0);
#elif defined(BLUR)
    const float W[5] = float[5](0.227, 0.194, 0.122, 0.054, 0.016);
    vec3 c = texture(src, uv).rgb * W[0];
    for (int i = 1; i < 5; ++i) {
        vec2 o = params.xy * float(i) * 1.5;
        c += (texture(src, uv + o).rgb + texture(src, uv - o).rgb) * W[i];
    }
    color = vec4(c, 1.0);
#else
    vec3 c = texture(src, uv).rgb + texture(glow, uv).rgb * params.x;
    c = c * (2.51 * c + 0.03) / (c * (2.43 * c + 0.59) + 0.14);     // ACES fit
    color = vec4(pow(clamp(c, 0.0, 1.0), vec3(1.0 / 2.2)), 1.0);
#endif
}
"""


class BloomDemo:
    title = "HDR bloom"
    #: Paints every pixel: as a foreground it is drawn translucent (DemoSwitcher).
    paints_all = True
    elements = ("rgba16float targets, a half-size target, five passes, one pipeline "
                "drawn twice with values per draw, render targets sampled")

    def __init__(self, device, color_format: str) -> None:
        self.device = device
        hdr = [gpu.ColorTarget("rgba16float")]
        self.scene = device.create_render_pipeline(
            SCENE, vertex_defines={"VERTEX": 1}, name="bloom_scene.glsl",
            targets=[gpu.ColorTarget("rgba16float", gpu.BLEND_ADD)])

        def post(define, targets):
            return device.create_render_pipeline(
                FULLSCREEN_VERTEX, fragment_source=POST, fragment_defines={define: 1},
                name=f"bloom_{define.lower()}.glsl", targets=targets)
        self.bright = post("BRIGHT", hdr)
        self.blur = post("BLUR", hdr)
        self.composite = post("COMPOSITE", [gpu.ColorTarget(color_format)])
        self.sampler = device.create_sampler("linear", "clamp-to-edge")
        usage = ("render", "sampled")
        self.targets = SizedTargets(lambda d, w, h: {
            "hdr": d.create_texture(w, h, "rgba16float", usage),
            "half": d.create_texture(max(1, w // 2), max(1, h // 2), "rgba16float", usage),
            "blur": d.create_texture(max(1, w // 2), max(1, h // 2), "rgba16float", usage),
        })

    def _fullscreen(self, encoder, pipeline, out, params, src, glow=None) -> None:
        rp = encoder.begin_render_pass([gpu.ColorAttachment(out)])
        rp.set_pipeline(pipeline)
        bindings = {0: pipeline.pack("Post", {"params": params}), 1: (src, self.sampler)}
        if glow is not None:
            bindings[2] = (glow, self.sampler)
        rp.set_bindings(bindings)
        rp.draw(3)
        rp.end()

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        # clear: unused - every pixel is painted.
        t = self.targets.get(self.device, color.width, color.height)
        rp = encoder.begin_render_pass([gpu.ColorAttachment(t["hdr"], clear=(0.01, 0.01, 0.03, 1))])
        rp.set_pipeline(self.scene)
        rp.set_bindings({0: self.scene.pack("Frame", {"view": [color.width / color.height,
                                                                time, 0.0, 0.0]})})
        rp.draw(6, ORBS)
        rp.end()
        hw, hh = t["half"].width, t["half"].height
        self._fullscreen(encoder, self.bright, t["half"],
                         [1.0 / color.width, 1.0 / color.height, 0, 0], t["hdr"])
        self._fullscreen(encoder, self.blur, t["blur"], [1.0 / hw, 0, 0, 0], t["half"])
        self._fullscreen(encoder, self.blur, t["half"], [0, 1.0 / hh, 0, 0], t["blur"])
        self._fullscreen(encoder, self.composite, color, [1.2, 0, 0, 0], t["hdr"], t["half"])
