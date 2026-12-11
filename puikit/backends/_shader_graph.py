"""A :class:`~puikit.background.Shader` whose one source is ``source_glsl``,
run as a render graph (#305, #308).

A Shader with no source in the backend's own language (MSL on macOS, HLSL on
Windows) used to be run through ``puikit._glsl_dialects``, a textual
GLSL -> MSL / HLSL translator. Where its stages can be had - the shader
compiler is installed, or a loaded bundle holds them - the backend runs it as
``Scene(graph=)`` instead:
:func:`shader_graph` describes the Shader's passes as a graph, and its GLSL
goes through glslang and SPIRV-Cross like every other graph's. The
translator stays as the fallback where neither the compiler (puikit-shaderc,
or the command-line tools) nor a bundle holding the stages is there; the
fallback warns, and goes in PuiKit 1.56.

What the GLSL ES source sees is kept:

- the uniforms of ``GLSL_PASS_PRELUDE`` by the same names, in one block
  (binding 0): the frame's (``time`` already scaled by ``speed``,
  ``opacity`` times the idle fade, ``ink``, ``backdrop``, the seeds,
  ``pixel_scale``) and the pass's (``pass_params``, ``pass_target``,
  ``pass_inputs`` - the bound textures' sizes, the whole of each in use);
- ``pos``, the fragment's position with row 0 at the top, in every pass;
- the samplers it declares as ``puikit_s<N>_<name>``, slot N bound to input
  N of the pass;
- a geometry pass's clip space: GL's (y up, depth -w..w), drawn where GL
  draws it - an offscreen target is turned over, as GL writes its rows
  bottom first, and the screen is not. ``points`` are drawn as quads of six
  vertices on every backend (Direct3D 11 has no point size), with
  ``gl_PointSize`` and ``gl_PointCoord`` kept.

The graph answers its own opacity (``opacity="scene"``), as a Shader does:
the picture goes over the backdrop whole.
"""

from __future__ import annotations

import functools
import logging
import re
from typing import Any

from .. import gpu
from ..background import MAX_PASS_INPUTS, SHADER_ENTRY, Scene, Shader
from ..gpu import graph as g
from .._deprecation import warn_deprecated
from . import _bg_graph

logger = logging.getLogger(__name__)

#: Ahead of the source: GLSL 450 and the uniforms a Shader's source reads.
PRELUDE = """#version 450
#define PUIKIT_LOOP
#define PUIKIT_UNROLL
#define PUIKIT_BRANCH
layout(std140, set = 0, binding = 0) uniform PuikitShader {
    vec2 resolution;
    float time;
    float opacity;
    vec4 ink;
    vec4 backdrop;
    float seed;
    float seed_prev;
    float seed_mix;
    float pixel_scale;
    vec4 pass_params;
    vec3 pkx_target;
    float pkx_slice;
    vec4 pass_inputs[%d];
};
#define pass_target vec4(pkx_target, pkx_slice)
#ifdef PKX_POINTS
#ifdef PUIKIT_VERTEX_STAGE
float pkx_point_size = 1.0;
#define gl_PointSize pkx_point_size
out vec2 pkx_point_coord;
#else
in vec2 pkx_point_coord;
#define gl_PointCoord pkx_point_coord
#endif
#endif
""" % MAX_PASS_INPUTS

#: The fragment stage's ``main``: the pass's entry at the fragment's position.
FRAGMENT_MAIN = """
layout(location = 0) out vec4 pkx_color;
void main() {
#ifdef PKX_SIMPLE
    pkx_color = puikit_bg_fragment(gl_FragCoord.xy);
#else
    pkx_color = PUIKIT_ENTRY(vec4(gl_FragCoord.xy, gl_FragCoord.z, 1.0));
#endif
}
"""

#: A full-screen pass's vertex stage: one triangle over the target.
FULLSCREEN = """#version 450
void main() {
    vec2 p = vec2(float((gl_VertexIndex << 1) & 2), float(gl_VertexIndex & 2));
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""

#: A geometry pass's vertex stage ``main``: GL's clip space to the graph's
#: (depth 0..w; y turned over for an offscreen target, which GL fills bottom
#: row first), and a point as a quad of six vertices.
VERTEX_MAIN = """
void main() {
#ifdef PKX_POINTS
    int corner = gl_VertexIndex % 6;
    vec4 p = PUIKIT_VERTEX(gl_VertexIndex / 6, gl_InstanceIndex);
    vec2 q = vec2((corner == 1 || corner == 4 || corner == 5) ? 1.0 : -1.0,
                  (corner == 2 || corner == 3 || corner == 5) ? 1.0 : -1.0);
    pkx_point_coord = vec2(q.x, -q.y) * 0.5 + 0.5;
    p.xy += q * pkx_point_size / pkx_target.xy * p.w;
#else
    vec4 p = PUIKIT_VERTEX(gl_VertexIndex, gl_InstanceIndex);
#endif
#ifdef PKX_SCREEN
    gl_Position = vec4(p.x, p.y, 0.5 * (p.z + p.w), p.w);
#else
    gl_Position = vec4(p.x, -p.y, 0.5 * (p.z + p.w), p.w);
#endif
}
"""

#: Input slot N's binding; the pass block is at 0.
_SLOT_BINDING = tuple(range(1, MAX_PASS_INPUTS + 1))

_SAMPLER_DECL = re.compile(
    r"^(\s*)uniform\s+(?:(?:highp|mediump|lowp)\s+)?(sampler2D|sampler3D)\s+(puikit_s(\d+)_\w+)\s*;",
    re.M)
_VARYING_DECL = re.compile(
    r"(?<![\w)(,])((?:flat|smooth|noperspective)\s+)?\b(in|out)\s+"
    r"((?:highp|mediump|lowp)\s+)?(u?int|float|[iu]?vec[234]|mat[234])\s+(\w+)\s*;")
_PRECISION = re.compile(r"^\s*precision\s+\w+\s+\w+\s*;", re.M)

_TOPOLOGY = {"triangles": "triangle-list", "triangle_strip": "triangle-strip",
             "lines": "line-list", "line_strip": "line-strip", "points": "triangle-list"}
_BLENDS = {
    "replace": None,
    "over": gpu.Blend(gpu.BlendComponent("add", "one", "one-minus-src-alpha"),
                      gpu.BlendComponent("add", "zero", "one")),
    "add": gpu.Blend(gpu.BlendComponent("add", "one", "one"),
                     gpu.BlendComponent("add", "zero", "one")),
    "max": gpu.BLEND_MAX,
    "add_max": gpu.Blend(gpu.BlendComponent("add", "one", "one"),
                         gpu.BlendComponent("max", "one", "one")),
}
_WRAP = {"repeat": "repeat", "clamp": "clamp-to-edge"}
_TARGET_SAMPLER = g.Sampler("pkx_target", "linear", "clamp-to-edge")


def _rgba(color: Any, grey: float) -> "tuple[float, float, float, float]":
    """As the Shader renderers fill ``ink`` and ``backdrop`` (``_metal._rgba``)."""
    if color is None:
        return (grey, grey, grey, 1.0)
    return (color[0] / 255.0, color[1] / 255.0, color[2] / 255.0, 1.0)


def _bind_samplers(source: str) -> str:
    """Each ``puikit_s<N>_`` sampler at slot N's binding (all of a slot's
    share it: a pass reads one of them)."""
    def bind(m: "re.Match") -> str:
        slot = int(m.group(4))
        if slot >= MAX_PASS_INPUTS:
            raise ValueError(f"sampler slot {slot} out of range ({m.group(3)})")
        return (f"{m.group(1)}layout(set = 0, binding = {_SLOT_BINDING[slot]}) "
                f"uniform {m.group(2)} {m.group(3)};")
    return _SAMPLER_DECL.sub(bind, source)


def _locate_varyings(source: str) -> str:
    """A location on each ``in`` / ``out`` declaration, the same for the same
    name in both stages (they are compiled from one text); integers flat."""
    where: "dict[str, int]" = {}

    def locate(m: "re.Match") -> str:
        interp, io, _prec, typ, name = m.groups()
        loc = where.setdefault(name, len(where))
        if interp is None and (typ in ("int", "uint") or typ.startswith(("ivec", "uvec"))):
            interp = "flat "
        return f"layout(location = {loc}) {interp or ''}{io} {typ} {name};"
    return _VARYING_DECL.sub(locate, source)


def can_run(shader: Any, native: str) -> bool:
    """Whether ``shader`` is one a backend speaking ``native`` (``"msl"``,
    ``"hlsl"``) may run as a graph: a Shader with ``source_glsl`` and
    nothing in ``native``. Whether its stages can be had here is
    :func:`stages_available`'s question."""
    if not isinstance(shader, Shader) or shader.is_noop or not shader.source_glsl:
        return False
    return not (shader.source if native == "msl" else shader.source_hlsl)


def stages_available(graph: "g.RenderGraph") -> bool:
    """Whether every stage of ``graph`` can be had here: the shader compiler
    is installed, or a loaded bundle holds each one. (A bundle of other
    graphs - an app's own - says nothing about these.)"""
    from .. import shaderc
    if shaderc.missing() is None:
        return True
    for p in graph.pipelines:
        fragment = p.fragment_source if p.fragment_source is not None else p.source
        if not (shaderc.bundled(p.source, "vertex", p.vertex_defines)
                and shaderc.bundled(fragment, "fragment", p.fragment_defines)):
            return False
    return True


def shader_graph(shader: Shader) -> "g.RenderGraph":
    """``shader`` (with ``source_glsl``) as a render graph. Raises
    ``ValueError`` (``GraphError``) for a pass graph that does not hold
    together, with the reason the Shader renderer would give."""
    plan = _bg_graph.plan(shader)
    if plan.error:
        raise ValueError(plan.error)
    simple = not shader.passes and not shader.textures
    body = _locate_varyings(PRELUDE + _bind_samplers(_PRECISION.sub("", shader.source_glsl)))
    fragment = body + FRAGMENT_MAIN
    vertex = body + VERTEX_MAIN

    images, samplers = [], [_TARGET_SAMPLER]
    texture_names = []
    for i, tex in enumerate(shader.textures):
        name = tex.name or f"pkx_texture{i}"
        texture_names.append(name)
        images.append(g.Image(name, path=tex.path,
                              format="rgba8unorm-srgb" if tex.srgb else "rgba8unorm",
                              mip_levels="full" if tex.mipmaps else 1))
        samplers.append(g.Sampler(f"pkx_sampler{i}", "linear",
                                  (_WRAP[tex.wrap_u], _WRAP[tex.wrap_v], "clamp-to-edge"),
                                  "linear" if tex.mipmaps else "none"))
    targets, depths = [], []
    for t in plan.targets:
        size = t.size if t.size is not None else g.SCREEN
        if t.format == "rgba8":
            targets.append(g.Target(t.name, "rgba8unorm", size, t.scale))
        else:
            targets.append(g.Target(t.name, "rgba16float", size, t.scale,
                                    fallback="rgba8unorm"))
        if t.depth and not t.is_3d:
            depths.append(g.Target(f"{t.name}__depth", "depth32float", size, t.scale))

    def input_binding(ref: "tuple[str, int]") -> "tuple[str, str]":
        kind, i = ref
        if kind == "texture":
            return (texture_names[i], f"pkx_sampler{i}")
        return (plan.targets[i].name, _TARGET_SAMPLER.name)

    pipelines: "dict[tuple, g.Pipeline]" = {}
    passes = []
    for step in plan.once + plan.frame:
        screen = step.output is None
        target = None if screen else plan.targets[step.output]
        fmt = g.SCREEN_FORMAT if screen else targets[step.output].format
        has_depth = bool(target is not None and target.depth and not target.is_3d)
        points = bool(step.vertex) and step.primitive == "points"
        key = (step.entry, step.vertex, fmt, step.blend if step.vertex else "replace",
               step.primitive if step.vertex else "", has_depth,
               bool(step.depth and step.vertex), screen)
        if key not in pipelines:
            name = f"p{len(pipelines)}:{step.vertex + '/' if step.vertex else ''}{step.entry}"
            frag = {"PUIKIT_ENTRY": step.entry, f"PUIKIT_PASS_{step.entry}": 1}
            if screen:
                frag["PUIKIT_SCREEN"] = 1
            if simple:
                frag["PKX_SIMPLE"] = 1
            if has_depth:
                # Writes and tests depth only in a depth pass; any pass into a
                # target with a depth buffer is drawn with it attached.
                depth = (gpu.DepthStencil() if step.depth and step.vertex
                         else gpu.DepthStencil(depth_write=False, depth_compare="always"))
            else:
                depth = None
            if step.vertex:
                frag["PUIKIT_MESH"] = 1
                vdef = {"PUIKIT_VERTEX_STAGE": 1, "PUIKIT_VERTEX": step.vertex}
                if screen:
                    vdef["PKX_SCREEN"] = 1
                if points:
                    vdef["PKX_POINTS"] = 1
                    frag["PKX_POINTS"] = 1
                pipelines[key] = g.Pipeline(
                    name, vertex, fragment_source=fragment, vertex_defines=vdef,
                    fragment_defines=frag,
                    targets=(gpu.ColorTarget(fmt, _BLENDS[step.blend]),),
                    primitive=gpu.Primitive(_TOPOLOGY[step.primitive]), depth_stencil=depth)
            else:
                pipelines[key] = g.Pipeline(name, FULLSCREEN, fragment_source=fragment,
                                            fragment_defines=frag,
                                            targets=(gpu.ColorTarget(fmt),),
                                            depth_stencil=depth)
        params = tuple(float(v) for v in step.params)[:4]
        bindings: "dict[int, Any]" = {0: g.Block({
            "resolution": g.RESOLUTION, "time": g.TIME, "opacity": g.OPACITY,
            "ink": _rgba(shader.ink, 0.85), "backdrop": _rgba(shader.backdrop, 0.08),
            "seed": g.SEED, "seed_prev": g.SEED_PREV, "seed_mix": g.SEED_MIX,
            "pixel_scale": g.PIXEL_SCALE,
            "pass_params": params + (0.0,) * (4 - len(params)),
            "pkx_target": g.TARGET_SIZE, "pkx_slice": g.SLICE,
            "pass_inputs": g._InputSizes("input_sizes", "vec4[]", _SLOT_BINDING),
        })}
        for slot, ref in enumerate(step.inputs):
            bindings[_SLOT_BINDING[slot]] = input_binding(ref)
        # The screen starts as the frame's clear (the backdrop, or transparent
        # for a foreground), as a Shader's does; only the last pass draws it.
        load = "load" if step.vertex and not step.clear and not screen else "clear"
        clear = g.CLEAR if screen else (0.0, 0.0, 0.0, 0.0)
        passes.append(g.Pass(
            color=[g.Color(g.SCREEN if screen else target.name, load=load, clear=clear)],
            depth=(g.Depth(f"{target.name}__depth",
                           load="clear" if (step.clear and step.vertex) else "load")
                   if has_depth else None),
            when="once" if step.once else "frame", slices=bool(target is not None and target.is_3d),
            label=step.entry,
            draws=[g.Draw(pipelines[key].name,
                          count=step.vertices * (6 if points else 1) if step.vertex else 3,
                          instances=step.instances if step.vertex else 1,
                          bindings=bindings)]))
    return g.RenderGraph(passes=passes, pipelines=list(pipelines.values()),
                         textures=[*images, *targets, *depths], samplers=samplers,
                         label=shader.label or "shader", opacity="scene")


@functools.lru_cache(maxsize=8)
def _scene(shader: Shader) -> "Scene | Shader":
    try:
        graph = shader_graph(shader)
    except ValueError:
        return shader                     # the Shader renderer reports why
    return Scene(graph=graph, backdrop=shader.backdrop, opacity=shader.opacity,
                 speed=shader.speed, resolution_scale=shader.resolution_scale,
                 pixel_density=shader.pixel_density, frame_rate=shader.frame_rate,
                 idle=shader.idle, depth=False, adaptive_scale=shader.adaptive_scale,
                 label=shader.label)


def as_scene(background: Any, native: str) -> Any:
    """What a backend speaking ``native`` runs for ``background``: a
    GLSL-only Shader as ``Scene(graph=)`` where :func:`can_run` says so and
    its stages can be had (the same Scene for the same Shader, so setting it
    again is setting the same scene); anything else as it is, the Shader to
    be translated."""
    if not can_run(background, native):
        return background
    scene = _scene(background)
    if not isinstance(scene, Scene):
        return background                 # the Shader renderer reports why
    if stages_available(scene.graph):
        return scene
    _warn_translated(background)
    return background


#: The Shaders already warned about (by label and source), so setting one
#: again does not warn again.
_warned: "set[tuple[str, str]]" = set()


def _warn_translated(shader: Shader) -> None:
    key = (shader.label or "", shader.source_glsl)
    if key in _warned:
        return
    _warned.add(key)
    what = (f"Running a GLSL-only Shader ({shader.label or 'unlabelled'}) through "
            f"PuiKit's GLSL translator, without its compiled stages,")
    use = ("the shader compiler (puikit-shaderc in puikit/_bin, or glslang and "
           "spirv-cross on PATH) or a shader bundle holding its stages")
    logger.warning("%s is deprecated and will be removed in PuiKit 1.56; use %s instead.",
                   what, use)
    warn_deprecated(what, use=use, removed_in="1.56", stacklevel=2)
