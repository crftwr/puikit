"""Three of the 3D demos as layer-2 render graphs (#308, docs/render_graph.md).

The same pictures as globe.py, starfield.py and bloom.py, described as data:
nothing of the app's runs per frame. What moved:

- Values the Python demos computed each frame (the camera, a blur's texel
  step, the aspect ratio) are computed in the shaders, from the built-in
  values (``g.TIME``, ``g.RESOLUTION``, ``g.ASPECT``, ``g.TARGET_SIZE``).
- What the app may change is a parameter. The globe's light and distance
  follow the pointer and the scroll wheel (``set_params`` /
  ``set_scene_params``), eased on the drawing side by their ``smooth``.

The demo switcher runs them like the Python demos (``GraphDemo``), in a
SceneView, as the background or as the foreground.
"""

from __future__ import annotations

import math

from puikit import gpu
from puikit.gpu import graph as g

from common import FULLSCREEN_VERTEX, sphere_mesh
from globe import MAP_H, MAP_W, world_map

#: GLSL camera helpers, puikit.gpu.mat's conventions (clip depth 0..1, y up,
#: column vectors, right-handed looking down -z).
CAMERA_GLSL = """
mat4 perspective(float fov_y, float aspect, float near, float far) {
    float f = 1.0 / tan(fov_y * 0.5);
    return mat4(vec4(f / aspect, 0.0, 0.0, 0.0), vec4(0.0, f, 0.0, 0.0),
                vec4(0.0, 0.0, far / (near - far), -1.0),
                vec4(0.0, 0.0, near * far / (near - far), 0.0));
}
mat4 look_at(vec3 eye, vec3 target, vec3 up) {
    vec3 f = normalize(target - eye), s = normalize(cross(f, up)), u = cross(s, f);
    return mat4(vec4(s.x, u.x, -f.x, 0.0), vec4(s.y, u.y, -f.y, 0.0),
                vec4(s.z, u.z, -f.z, 0.0), vec4(-dot(s, eye), -dot(u, eye), dot(f, eye), 1.0));
}
mat4 rotation(vec3 axis, float angle) {
    axis = normalize(axis);
    float c = cos(angle), s = sin(angle), t = 1.0 - c;
    vec3 a = axis;
    return mat4(vec4(t * a.x * a.x + c, t * a.x * a.y + s * a.z, t * a.x * a.z - s * a.y, 0.0),
                vec4(t * a.x * a.y - s * a.z, t * a.y * a.y + c, t * a.y * a.z + s * a.x, 0.0),
                vec4(t * a.x * a.z + s * a.y, t * a.y * a.z - s * a.x, t * a.z * a.z + c, 0.0),
                vec4(0.0, 0.0, 0.0, 1.0));
}
"""

# --- the globe: an image, mips, a mesh, depth, and parameters ----------------------

GLOBE_GLSL = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    float time;
    float aspect;
    float distance;     // parameter: the camera's distance
    vec3 light;         // parameter: towards the light
};
layout(set = 0, binding = 1) uniform sampler2D map;
""" + CAMERA_GLSL + """
#ifdef VERTEX
layout(location = 0) in vec3 position;
layout(location = 1) in vec3 normal;
layout(location = 2) in vec2 uv;
layout(location = 0) out vec3 v_normal;
layout(location = 1) out vec2 v_uv;
void main() {
    mat4 model = rotation(vec3(0.0, 0.0, 1.0), radians(23.4))
               * rotation(vec3(0.0, 1.0, 0.0), time * 0.3);
    mat4 view_proj = perspective(radians(40.0), aspect, 0.1, 50.0)
                   * look_at(vec3(0.0, 0.4, distance), vec3(0.0), vec3(0.0, 1.0, 0.0));
    v_normal = mat3(model) * normal;
    v_uv = uv;
    gl_Position = view_proj * model * vec4(position, 1.0);
}
#else
layout(location = 0) in vec3 v_normal;
layout(location = 1) in vec2 v_uv;
layout(location = 0) out vec4 color;
void main() {
    vec3 albedo = texture(map, v_uv).rgb;
    float lit = max(dot(normalize(v_normal), normalize(light.xyz)), 0.0);
    vec3 c = albedo * (0.06 + 0.94 * lit);
    color = vec4(pow(c, vec3(1.0 / 2.2)), 1.0);
}
#endif
"""


def globe_graph() -> g.RenderGraph:
    vertices, indices, count = sphere_mesh()
    return g.RenderGraph(
        label="globe",
        params=[
            g.Param("light", "vec3", default=(0.8, 0.3, 0.6), smooth=0.35),
            g.Param("distance", "float", default=3.4, smooth=0.6, min=1.6, max=12.0),
        ],
        textures=[
            g.Image("map", data=world_map(), width=MAP_W, height=MAP_H,
                    format="rgba8unorm-srgb", mip_levels="full"),
            g.Target("depth", format="depth32float"),
        ],
        samplers=[g.Sampler("map", "linear", ("repeat", "clamp-to-edge"), "linear")],
        buffers=[g.Buffer("sphere", vertices, "vertex"),
                 g.Buffer("sphere_idx", indices, "index", index_format="uint32")],
        pipelines=[g.Pipeline(
            "globe", GLOBE_GLSL, vertex_defines={"VERTEX": 1},
            buffers=[gpu.VertexBufferLayout(32, (gpu.VertexAttribute(0, "float32x3", 0),
                                                 gpu.VertexAttribute(1, "float32x3", 12),
                                                 gpu.VertexAttribute(2, "float32x2", 24)))],
            primitive=gpu.Primitive(cull_mode="back"), depth_stencil=gpu.DepthStencil())],
        passes=[g.Pass(
            color=[g.Color(g.SCREEN, clear=g.CLEAR)], depth=g.Depth("depth"),
            draws=[g.Draw("globe", count=count, vertex_buffers=["sphere"],
                          index_buffer="sphere_idx",
                          bindings={0: g.Block({"time": g.TIME, "aspect": g.ASPECT,
                                                "distance": g.param("distance"),
                                                "light": g.param("light")}),
                                    1: ("map", "map")})])],
    )


def light_from_pointer(u: float, v: float) -> "tuple[float, float, float]":
    """A light direction from a pointer at (u, v), 0..1 across the view."""
    return ((u * 2.0 - 1.0) * 1.5, (1.0 - v * 2.0) * 1.5, 0.7)


# --- the starfield: no buffers, points, two blends in one pass ----------------------

STAR_GLSL = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame {
    float aspect;
    float time;
    vec2 resolution;
    float puff;         // 1 for the nebula puffs, 0 for the stars
};
#ifdef VERTEX
layout(location = 0) out vec4 v_color;
float hash(float n) { return fract(sin(n) * 43758.5453123); }
void main() {
    float i = float(gl_VertexIndex), scale = resolution.y / 700.0;
    vec2 xy = vec2(hash(i * 1.17 + puff * 7.0), hash(i * 2.31 + 0.5 + puff)) * 2.0 - 1.0;
    float speed = puff > 0.5 ? 0.01 : 0.12;
    float z = fract(hash(i * 3.71 + puff * 3.0) - time * speed);
    float d = mix(0.05, 1.0, z);
    vec2 screen = xy * (puff > 0.5 ? 1.2 : 0.6) / d;
    gl_Position = vec4(screen.x / aspect, screen.y, z, 1.0);
    float fade = smoothstep(1.0, 0.75, z) * smoothstep(0.0, 0.08, z);
    if (puff > 0.5) {
        gl_PointSize = mix(260.0, 90.0, z) * scale;
        vec3 hue = 0.5 + 0.5 * cos(6.2831 * (hash(i * 9.1) + vec3(0.0, 0.33, 0.67)));
        v_color = vec4(hue * 0.22 * fade, 1.0);
    } else {
        gl_PointSize = mix(6.0, 1.0, z) * scale;
        v_color = vec4(vec3(0.85, 0.9, 1.0) * fade, 1.0);
    }
}
#else
layout(location = 0) in vec4 v_color;
layout(location = 0) out vec4 color;
void main() {
    float r = length(gl_PointCoord * 2.0 - 1.0);
    float a = puff > 0.5 ? pow(max(1.0 - r, 0.0), 2.0) : smoothstep(1.0, 0.2, r);
    color = vec4(v_color.rgb * a, a);
}
#endif
"""


def starfield_graph() -> g.RenderGraph:
    def pipeline(name, blend):
        return g.Pipeline(name, STAR_GLSL, vertex_defines={"VERTEX": 1},
                          targets=[gpu.ColorTarget(g.SCREEN_FORMAT, blend)],
                          primitive=gpu.Primitive("point-list"))

    def frame(puff):
        return g.Block({"aspect": g.ASPECT, "time": g.TIME, "resolution": g.RESOLUTION,
                        "puff": puff})

    return g.RenderGraph(
        label="starfield",
        params=[g.Param("stars", "int", default=6000, min=0, max=20000)],
        pipelines=[pipeline("puffs", gpu.BLEND_MAX), pipeline("stars", gpu.BLEND_ADD)],
        passes=[g.Pass(color=[g.Color(g.SCREEN, clear=g.CLEAR)], draws=[
            g.Draw("puffs", count=90, bindings={0: frame(1.0)}),
            g.Draw("stars", count=g.param("stars"), bindings={0: frame(0.0)}),
        ])],
    )


# --- bloom: HDR targets, a half-size target, a ping-pong blur -----------------------

ORB_GLSL = """#version 450
layout(std140, set = 0, binding = 0) uniform Frame { float aspect; float time; };
#ifdef VERTEX
layout(location = 0) out vec2 v_local;
layout(location = 1) out vec3 v_color;
const vec2 CORNER[6] = vec2[6](vec2(-1, -1), vec2(1, -1), vec2(1, 1),
                               vec2(-1, -1), vec2(1, 1), vec2(-1, 1));
void main() {
    float i = float(gl_InstanceIndex), t = time;
    float a = i * 2.39996 + t * (0.2 + 0.03 * mod(i, 5.0));
    float r = 0.25 + 0.6 * fract(i * 0.618);
    vec2 center = vec2(cos(a) * r * 1.4, sin(a * 1.3) * r * 0.75);
    float size = 0.03 + 0.05 * fract(i * 0.37);
    v_local = CORNER[gl_VertexIndex];
    v_color = (0.5 + 0.5 * cos(6.2831 * (fract(i * 0.13) + vec3(0.0, 0.33, 0.67)))) * 6.0;
    vec2 p = center + v_local * size * 3.0;
    gl_Position = vec4(p.x / aspect, p.y, 0.0, 1.0);
}
#else
layout(location = 0) in vec2 v_local;
layout(location = 1) in vec3 v_color;
layout(location = 0) out vec4 color;
void main() {
    float d = length(v_local) * 3.0;
    color = vec4(v_color * (smoothstep(1.0, 0.85, d) + exp(-d * d * 0.6) * 0.15), 1.0);
}
#endif
"""

# The texel steps come from the textures themselves, not from Python.
POST_GLSL = """#version 450
layout(std140, set = 0, binding = 0) uniform Post {
    vec2 direction;     // blur: (1, 0) across or (0, 1) down
    float strength;     // composite: how much glow
};
layout(set = 0, binding = 1) uniform sampler2D src;
#if defined(COMPOSITE)
layout(set = 0, binding = 2) uniform sampler2D glow;
#endif
layout(location = 0) in vec2 uv;
layout(location = 0) out vec4 color;
void main() {
    vec2 texel = 1.0 / vec2(textureSize(src, 0));
#if defined(BRIGHT)
    vec2 o = texel * 0.5;
    vec3 c = (texture(src, uv + vec2(-o.x, -o.y)).rgb + texture(src, uv + vec2(o.x, -o.y)).rgb
            + texture(src, uv + vec2(-o.x, o.y)).rgb + texture(src, uv + vec2(o.x, o.y)).rgb) * 0.25;
    color = vec4(max(c - 1.0, 0.0), 1.0);
#elif defined(BLUR)
    const float W[5] = float[5](0.227, 0.194, 0.122, 0.054, 0.016);
    vec3 c = texture(src, uv).rgb * W[0];
    for (int i = 1; i < 5; ++i) {
        vec2 o = direction * texel * float(i) * 1.5;
        c += (texture(src, uv + o).rgb + texture(src, uv - o).rgb) * W[i];
    }
    color = vec4(c, 1.0);
#else
    vec3 c = texture(src, uv).rgb + texture(glow, uv).rgb * strength;
    c = c * (2.51 * c + 0.03) / (c * (2.43 * c + 0.59) + 0.14);
    color = vec4(pow(clamp(c, 0.0, 1.0), vec3(1.0 / 2.2)), 1.0);
#endif
}
"""


def bloom_graph() -> g.RenderGraph:
    hdr = gpu.ColorTarget("rgba16float")

    def post(name, define, target):
        return g.Pipeline(name, FULLSCREEN_VERTEX, fragment_source=POST_GLSL,
                          fragment_defines={define: 1}, targets=[target])

    def fullscreen(pipeline, out, src, glow=None, **values):
        bindings = {0: g.Block({"direction": values.get("direction", (0.0, 0.0)),
                                "strength": values.get("strength", 0.0)}),
                    1: (src, "linear")}
        if glow is not None:
            bindings[2] = (glow, "linear")
        return g.Pass(color=[g.Color(out)], draws=[g.Draw(pipeline, bindings=bindings)],
                      label=pipeline)

    return g.RenderGraph(
        label="bloom",
        params=[g.Param("glow", "float", default=1.2, smooth=0.5, min=0.0, max=4.0)],
        textures=[g.Target("hdr", "rgba16float", fallback="rgba8unorm"),
                  g.Target("half", "rgba16float", scale=0.5, fallback="rgba8unorm"),
                  g.Target("blur", "rgba16float", scale=0.5, fallback="rgba8unorm")],
        samplers=[g.Sampler("linear")],
        pipelines=[g.Pipeline("orbs", ORB_GLSL, vertex_defines={"VERTEX": 1},
                              targets=[gpu.ColorTarget("rgba16float", gpu.BLEND_ADD)]),
                   post("bright", "BRIGHT", hdr), post("blur", "BLUR", hdr),
                   post("composite", "COMPOSITE", gpu.ColorTarget(g.SCREEN_FORMAT))],
        passes=[
            g.Pass(color=[g.Color("hdr", clear=(0.01, 0.01, 0.03, 1.0))], label="orbs",
                   draws=[g.Draw("orbs", count=6, instances=28,
                                 bindings={0: g.Block({"aspect": g.ASPECT, "time": g.TIME})})]),
            fullscreen("bright", "half", "hdr"),
            fullscreen("blur", "blur", "half", direction=(1.0, 0.0)),
            fullscreen("blur", "half", "blur", direction=(0.0, 1.0)),
            g.Pass(color=[g.Color(g.SCREEN)], label="composite", draws=[g.Draw(
                "composite", bindings={0: g.Block({"direction": (0.0, 0.0),
                                                   "strength": g.param("glow")}),
                                       1: ("hdr", "linear"), 2: ("half", "linear")})]),
        ],
    )


# --- as demos ---------------------------------------------------------------------------

class GraphDemo:
    """A graph as a demo the switcher runs: ``graph`` for the surfaces that
    take one (``Scene(graph=)``, ``SceneView(graph=)``), and the Python demo
    shape (``frame``) for the offscreen tests, through a GraphRunner.

    ``pointer_params(u, v)`` and ``scroll_params(steps, values)`` say what
    the pointer and the wheel set (``values``: what the page set so far)."""

    graph_factory = None
    paints_all = False

    @staticmethod
    def pointer_params(u: float, v: float) -> dict:
        return {}

    @staticmethod
    def scroll_params(steps: int, values: dict) -> dict:
        return {}

    def __init__(self, device, color_format: str) -> None:
        from puikit.background import SceneFrame
        self._frame_type = SceneFrame
        self.runner = g.GraphRunner(self.graph())
        self.runner.wait_for_images()

    @classmethod
    def graph(cls) -> g.RenderGraph:
        """The graph, made once per class (a graph is immutable data)."""
        if "_graph" not in cls.__dict__:
            cls._graph = cls.graph_factory()
        return cls._graph

    def frame(self, encoder, color, depth, time: float, clear=None) -> None:
        self.runner.draw(self._frame_type(
            device=encoder._device, encoder=encoder, color=color, depth=depth,
            width=color.width, height=color.height, scale=1.0, time=time,
            clear=clear if clear is not None else (0.0, 0.0, 0.0, 1.0)))


class GlobeGraphDemo(GraphDemo):
    title = "Globe (graph)"
    elements = ("layer 2: the globe as a RenderGraph - camera in the shader; the pointer "
                "moves the light, the wheel the distance (parameters)")
    graph_factory = staticmethod(globe_graph)

    @staticmethod
    def pointer_params(u: float, v: float) -> dict:
        return {"light": light_from_pointer(u, v)}

    @staticmethod
    def scroll_params(steps: int, values: dict) -> dict:
        d = values.get("distance", 3.4) * 1.15 ** -steps
        return {"distance": min(12.0, max(1.6, d))}


class StarfieldGraphDemo(GraphDemo):
    title = "Starfield (graph)"
    elements = ("layer 2: points and two blends as a RenderGraph; the wheel sets the "
                "star count (an int parameter)")
    graph_factory = staticmethod(starfield_graph)

    @staticmethod
    def scroll_params(steps: int, values: dict) -> dict:
        return {"stars": min(20000, max(0, values.get("stars", 6000) + 1000 * steps))}


class BloomGraphDemo(GraphDemo):
    title = "HDR bloom (graph)"
    elements = ("layer 2: five passes over screen-sized HDR targets, texel steps from "
                "textureSize; the pointer's height sets the glow")
    paints_all = True
    graph_factory = staticmethod(bloom_graph)

    @staticmethod
    def pointer_params(u: float, v: float) -> dict:
        return {"glow": 3.0 * (1.0 - v)}


GRAPH_DEMOS = [GlobeGraphDemo, StarfieldGraphDemo, BloomGraphDemo]
