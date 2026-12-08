"""Scenes for the geometry passes (``Pass.vertex``, @preview), one GLSL source
each, shared by the Metal and Direct3D tests: what they draw is known, so a
backend's projection, winding, depth and blends can be read back pixel by
pixel and held to what the GL ES backends draw.
"""

from puikit import Pass, Shader, Target

#: A cube and a torus drawn as meshes into a G-buffer (distance, split into
#: high and low halves for rgba16f, and which object) with a depth buffer,
#: then traced analytically per pixel and compared: grey where the two agree,
#: red where the distances differ by more than 2 mm on the cube (exact as a
#: mesh) or 3 cm on the torus (96 x 32 flat facets, whose chords part from
#: the true surface by millimetres, more along a grazing ray), green where
#: only the mesh is hit, blue where only the trace is. Checks the projection, the
#: depth test (the nearer object wins where they overlap on screen) and the
#: orientation of an offscreen target read back by position.
GEOMETRY = r"""
uniform sampler2D puikit_s0_gb;
#ifdef PUIKIT_VERTEX_STAGE
out vec4 tv0;
#elif defined(PUIKIT_MESH)
in vec4 tv0;
#endif
const float TF = 1.8, TN = 0.01, TFAR = 20.0;
const vec3 CUBE_C = vec3(-0.8, 0.0, 0.0);
const float CUBE_H = 0.5;
const vec3 TOR_C = vec3(0.9, 0.0, 0.0);
const float TOR_R = 0.6, TOR_r = 0.25;
const int TU = 96, TV = 32;
void tcam(out vec3 ro, out vec3 ww, out vec3 uu, out vec3 vv) {
    float a = 0.7 + time * 0.3;
    ro = vec3(3.0 * cos(a), 0.6 + 0.9 * sin(time * 0.17), 3.0 * sin(a));
    ww = normalize(-ro); uu = normalize(cross(ww, vec3(0.0, 1.0, 0.0))); vv = cross(uu, ww);
}
float thi(float x) {
    float m = abs(x);
    if (m < 6.2e-5) return 0.0;
    float sc = exp2(10.0 - floor(log2(m)));
    return sign(x) * floor(m * sc) / sc;
}
#ifdef PUIKIT_VERTEX_STAGE
// GL's projection: depth -w..w, and Y down the screen, as an offscreen
// target read back by position (pos.y down) wants it.
vec4 tclip(vec3 P) {
    vec3 ro, ww, uu, vv; tcam(ro, ww, uu, vv);
    vec3 d = P - ro; float z = dot(d, ww); vec2 res = pass_target.xy;
    return vec4(2.0 * TF * dot(d, uu) * res.y / res.x, -2.0 * TF * dot(d, vv),
                ((TFAR + TN) * z - 2.0 * TFAR * TN) / (TFAR - TN), z);
}
void tcorner(int vid, out int quad, out int a, out int b) {
    quad = vid / 6; int c = vid - quad * 6;
    a = (c == 1 || c == 4 || c == 5) ? 1 : 0;
    b = (c == 2 || c == 3 || c == 5) ? 1 : 0;
}
vec4 cube_vs(int vid, int iid) {
    int quad, a, b; tcorner(vid, quad, a, b);
    int ax = quad / 2; float sg = (quad - ax * 2) == 0 ? -1.0 : 1.0;
    float u = a == 1 ? 1.0 : -1.0, v = b == 1 ? 1.0 : -1.0;
    vec3 l = ax == 0 ? vec3(sg, u, v) : (ax == 1 ? vec3(u, sg, v) : vec3(u, v, sg));
    vec3 P = CUBE_C + l * CUBE_H;
    tv0 = vec4(P, 1.0);
    return tclip(P);
}
vec4 torus_vs(int vid, int iid) {
    int quad, a, b; tcorner(vid, quad, a, b);
    int qv = quad / TU, qu = quad - qv * TU;
    float th = 6.2831853 * float(qu + a) / float(TU), ph = 6.2831853 * float(qv + b) / float(TV);
    vec3 P = TOR_C + vec3((TOR_R + TOR_r * cos(ph)) * cos(th), TOR_r * sin(ph),
                          (TOR_R + TOR_r * cos(ph)) * sin(th));
    tv0 = vec4(P, 2.0);
    return tclip(P);
}
#endif
#ifdef PUIKIT_MESH
vec4 gbuffer(vec4 pos) {
    vec3 ro, ww, uu, vv; tcam(ro, ww, uu, vv);
    float t = length(tv0.xyz - ro);
    return vec4(thi(t), t - thi(t), tv0.w, 1.0);
}
#endif
float tsd_torus(vec3 p) { p -= TOR_C; vec2 q = vec2(length(p.xz) - TOR_R, p.y); return length(q) - TOR_r; }
vec2 tbox(vec3 ro, vec3 rd) {
    vec3 m = 1.0 / rd, n = m * (ro - CUBE_C), k = abs(m) * CUBE_H;
    vec3 t1 = -n - k, t2 = -n + k;
    float tn = max(max(t1.x, t1.y), t1.z), tf = min(min(t2.x, t2.y), t2.z);
    return (tn > tf || tf < 0.0) ? vec2(-1.0) : vec2(tn, tf);
}
vec4 compare(vec4 pos) {
    vec3 ro, ww, uu, vv; tcam(ro, ww, uu, vv);
    vec2 res = pass_target.xy;
    vec2 uv = vec2(pos.x - 0.5 * res.x, 0.5 * res.y - pos.y) / res.y;
    vec3 rd = normalize(uv.x * uu + uv.y * vv + TF * ww);
    float tref = 1e9; float idr = 0.0;
    vec2 bx = tbox(ro, rd);
    if (bx.x > 0.0) { tref = bx.x; idr = 1.0; }
    float t = 0.5;
    for (int i = 0; i < 128; i++) {
        float d = tsd_torus(ro + rd * t);
        if (d < 1e-5) { if (t < tref) { tref = t; idr = 2.0; } break; }
        t += d; if (t > 10.0) break;
    }
    vec4 g = texelFetch(puikit_s0_gb, ivec2(pos.xy), 0);
    bool gh = g.z > 0.5, rh = idr > 0.0;
    if (gh && rh) {
        if (abs(g.x + g.y - tref) > (idr < 1.5 ? 0.002 : 0.03)) return vec4(1.0, 0.0, 0.0, 1.0);
        return vec4(0.5, 0.5, 0.5, 1.0);
    }
    if (gh) return vec4(0.0, 1.0, 0.0, 1.0);
    if (rh) return vec4(0.0, 0.0, 1.0, 1.0);
    return vec4(0.0, 0.0, 0.0, 1.0);
}
"""


def geometry_shader() -> Shader:
    return Shader(source="", source_glsl=GEOMETRY, targets=(Target("gb", depth=True),),
                  passes=(Pass("gbuffer", "gb", vertex="cube_vs", vertices=36,
                               depth=True, clear=True),
                          Pass("gbuffer", "gb", vertex="torus_vs", vertices=96 * 32 * 6,
                               depth=True),
                          Pass("compare", None, inputs=("gb",))))


#: Two instanced points, 9 pixels across, at one place: clip (-0.5, 0.5),
#: which GL puts a quarter across and three quarters down an offscreen target
#: read back by position (its rows go up), and a quarter down the screen.
#: Their colours are flat varyings; ``show`` puts the target's red, green and
#: alpha on the screen's red, green and blue.
POINTS = r"""
uniform sampler2D puikit_s0_pt;
#ifdef PUIKIT_VERTEX_STAGE
flat out vec4 dv0;
vec4 dot_vs(int vid, int iid) {
    gl_PointSize = 9.0;
    dv0 = iid == 0 ? vec4(0.25, 0.5, 0.0, 0.5) : vec4(0.5, 0.125, 0.0, 0.25);
    return vec4(-0.5, 0.5, 0.0, 1.0);
}
#elif defined(PUIKIT_MESH)
flat in vec4 dv0;
vec4 dot_fs(vec4 pos) { return dv0; }
vec4 dot_screen_fs(vec4 pos) { return vec4(1.0, 0.5, 0.25, 1.0); }
#endif
vec4 show(vec4 pos) {
    vec4 c = texelFetch(puikit_s0_pt, ivec2(pos.xy), 0);
    return vec4(c.r, c.g, c.a, 1.0);
}
"""

#: What ``POINTS`` leaves under the points, by blend: (r, g, a).
POINT_BLENDS = {
    "replace": (0.5, 0.125, 0.25),
    "add": (0.75, 0.625, 0.0),
    "max": (0.5, 0.5, 0.5),
    "over": (0.6875, 0.5, 0.0),
    "add_max": (0.75, 0.625, 0.5),
}


def points_shader(blend: str) -> Shader:
    return Shader(source="", source_glsl=POINTS, targets=(Target("pt"),),
                  passes=(Pass("dot_fs", "pt", vertex="dot_vs", vertices=1, instances=2,
                               primitive="points", blend=blend, clear=True),
                          Pass("show", None, inputs=("pt",))))


def screen_points_shader() -> Shader:
    """One point drawn straight to the screen, over the backdrop."""
    return Shader(source="", source_glsl=POINTS,
                  passes=(Pass("dot_screen_fs", None, vertex="dot_vs", vertices=1,
                               primitive="points"),))


#: Quads at clip depth 0 (window depth 0.5) and fragments that move their
#: depth: a red quad over the target, then a green one on the left at 0.25
#: (in front, so drawn) and a blue one on the right at 0.75 (behind, so not).
DEPTH = r"""
uniform sampler2D puikit_s0_d;
#ifdef PUIKIT_VERTEX_STAGE
// A quad over x in [pass_params.x, pass_params.y] (clip units).
vec4 quad_vs(int vid, int iid) {
    float x = (vid == 1 || vid == 4 || vid == 5) ? pass_params.y : pass_params.x;
    float y = (vid == 2 || vid == 3 || vid == 5) ? 1.0 : -1.0;
    return vec4(x, y, 0.0, 1.0);
}
#endif
#ifdef PUIKIT_MESH
vec4 red_fs(vec4 pos) { return vec4(1.0, 0.0, 0.0, 1.0); }
vec4 depth_fs(vec4 pos) {
    gl_FragDepth = pass_params.z;
    return vec4(0.0, pass_params.w, 1.0 - pass_params.w, 1.0);
}
#endif
vec4 show(vec4 pos) { return texelFetch(puikit_s0_d, ivec2(pos.xy), 0); }
"""


def depth_shader() -> Shader:
    return Shader(source="", source_glsl=DEPTH, targets=(Target("d", depth=True),),
                  passes=(Pass("red_fs", "d", vertex="quad_vs", vertices=6,
                               params=(-1.0, 1.0), depth=True, clear=True),
                          Pass("depth_fs", "d", vertex="quad_vs", vertices=6,
                               params=(-1.0, 0.0, 0.25, 1.0), depth=True),
                          Pass("depth_fs", "d", vertex="quad_vs", vertices=6,
                               params=(0.0, 1.0, 0.75, 0.0), depth=True),
                          Pass("show", None, inputs=("d",))))
