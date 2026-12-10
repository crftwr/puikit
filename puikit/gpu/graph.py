"""Layer 2 of #308: a render graph described as data (@preview).

A :class:`RenderGraph` names its resources, pipelines and passes, and how
each uniform block is fed: built-in values the side that draws computes each
frame (:data:`TIME`, :data:`RESOLUTION`, ...), parameters the app declares
and changes at event rate (:class:`Param`, ``set_scene_params``), and
constants. Nothing in it runs Python per frame, so the same description can
be run by any executor: PuiKit's own on Metal and Direct3D 11, the web
client's WebGL2 and XeFM Pocket's GL ES (docs/render_graph.md).

It runs on a surface inside a :class:`puikit.Scene` (``Scene(graph=...)``)
or a :class:`~puikit.widgets.SceneView` (``SceneView(graph=...)``), and
offscreen with :class:`puikit.gpu.Offscreen`.

::

    from puikit.gpu import graph as g

    GRAPH = g.RenderGraph(
        params=[g.Param("tint", "color", default=(255, 160, 64))],
        pipelines=[g.Pipeline("fill", FILL_GLSL, targets=[gpu.ColorTarget(g.SCREEN_FORMAT)])],
        passes=[g.Pass(color=[g.Color(g.SCREEN, clear=g.CLEAR)],
                       draws=[g.Draw("fill", count=3, bindings={
                           0: g.Block({"time": g.TIME, "tint": g.param("tint")})})])])
"""

from __future__ import annotations

import math
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from . import DEPTH_FORMATS, TEXTURE_FORMATS, ColorTarget, DepthStencil, GpuError, Primitive

__all__ = ["GraphError", "RenderGraph", "Param", "Target", "Image", "Buffer", "Sampler",
           "Pipeline", "Color", "Depth", "Draw", "Pass", "Block", "param", "ParamRef",
           "compile_stages", "fallback_defines", "SCREEN", "SCREEN_FORMAT", "CLEAR",
           "TIME", "FRAME", "RESOLUTION", "ASPECT", "PIXEL_SCALE", "SEED", "SEED_PREV",
           "SEED_MIX", "SLICE", "TARGET_SIZE", "OPACITY", "BUILTINS"]


class GraphError(GpuError):
    """A graph that does not hold together; the message says what does not fit."""


# --- sentinels and built-in values ---------------------------------------------

class _Name(str):
    """A reserved name (``SCREEN``, ``SCREEN_FORMAT``): a str, so it travels in
    a wire format as itself, and tells itself apart from the app's names."""

    def __repr__(self) -> str:
        return f"g.{self.upper()}"


#: The surface's colour target: the drawable, the view, the offscreen texture.
SCREEN = _Name("screen")
#: The format of :data:`SCREEN`, resolved when the graph is run.
SCREEN_FORMAT = _Name("screen_format")


class _Clear:
    def __repr__(self) -> str:
        return "g.CLEAR"


#: The surface's clear colour: the backdrop as a background, transparent as a
#: foreground or in a view (Layer 1's ``frame.clear``).
CLEAR = _Clear()


@dataclass(frozen=True)
class _Builtin:
    name: str
    type: str

    def __repr__(self) -> str:
        return f"g.{self.name.upper()}"


TIME = _Builtin("time", "float")
FRAME = _Builtin("frame", "int")
RESOLUTION = _Builtin("resolution", "vec2")
ASPECT = _Builtin("aspect", "float")
PIXEL_SCALE = _Builtin("pixel_scale", "float")
SEED = _Builtin("seed", "float")
SEED_PREV = _Builtin("seed_prev", "float")
SEED_MIX = _Builtin("seed_mix", "float")
SLICE = _Builtin("slice", "int")
TARGET_SIZE = _Builtin("target_size", "vec3")
#: The scene's opacity times the idle fade (a Shader's ``opacity`` uniform):
#: what PuiKit's composite applies, unless the graph applies it itself
#: (``RenderGraph.opacity == "scene"``).
OPACITY = _Builtin("opacity", "float")
BUILTINS = (TIME, FRAME, RESOLUTION, ASPECT, PIXEL_SCALE, SEED, SEED_PREV, SEED_MIX,
            SLICE, TARGET_SIZE)


@dataclass(frozen=True)
class _InputSizes(_Builtin):
    """Internal: a ``vec4[N]`` of the textures a draw binds at ``bindings``,
    each (width, height, depth, 1), zeros where nothing is bound - a
    ``Shader``'s ``pass_inputs`` for the graph a GLSL-only one becomes
    (``puikit/backends/_shader_graph.py``). Python executor only."""

    bindings: tuple = ()


@dataclass(frozen=True)
class ParamRef:
    name: str


def param(name: str) -> ParamRef:
    """A value source: the current value of the parameter ``name``."""
    return ParamRef(name)


# --- parameters ------------------------------------------------------------------

#: Parameter types: components each.
PARAM_TYPES = {"float": 1, "vec2": 2, "vec3": 3, "vec4": 4, "int": 1, "color": 4, "mat4": 16}


def _srgb_to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


@dataclass(frozen=True)
class Param:
    """A value the app may change while the scene runs (``set_scene_params``).

    ``type``: ``float``, ``vec2``-``vec4``, ``int``, ``color`` (sRGB 0-255,
    ``(r, g, b)`` or with alpha; a shader gets linear 0..1 ``vec4``) or
    ``mat4`` (16 floats, column-major as :mod:`puikit.gpu.mat` makes them).
    ``smooth``: seconds of the exponential approach to a new value on the side
    that draws (``int`` and ``mat4`` jump). ``min`` / ``max`` clamp."""

    name: str
    type: str
    default: Any = None
    smooth: float = 0.0
    min: "float | None" = None
    max: "float | None" = None

    def __post_init__(self) -> None:
        if self.type not in PARAM_TYPES:
            raise GraphError(f"parameter {self.name!r}: type {self.type!r} is not one of "
                             f"{', '.join(PARAM_TYPES)}")
        object.__setattr__(self, "smooth", max(0.0, float(self.smooth)))
        default = self.default
        if default is None:
            default = (0 if self.type == "int" else (255, 255, 255, 255) if self.type == "color"
                       else 0.0 if self.type == "float" else (0.0,) * PARAM_TYPES[self.type])
        object.__setattr__(self, "default", self.coerce(default))

    @property
    def smoothable(self) -> bool:
        return self.type not in ("int", "mat4")

    def coerce(self, value: Any) -> Any:
        """``value`` checked and in canonical form (a float, an int, or a tuple
        of floats; a colour as given, 0-255 with alpha). Raises ``ValueError``."""
        n = PARAM_TYPES[self.type]
        where = f"parameter {self.name!r} ({self.type})"
        if self.type == "int":
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or int(value) != value:
                raise ValueError(f"{where} takes a whole number, not {value!r}")
            out: Any = int(value)
            return self._clamp(out)
        if self.type == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{where} takes a number, not {value!r}")
            return self._clamp(float(value))
        try:
            items = [float(v) for v in value]
        except TypeError:
            raise ValueError(f"{where} takes {n} numbers, not {value!r}") from None
        if self.type == "color":
            if len(items) == 3:
                items.append(255.0)
            if len(items) != 4:
                raise ValueError(f"{where} takes (r, g, b) or (r, g, b, a), not {value!r}")
            return tuple(min(255.0, max(0.0, v)) for v in items)
        if len(items) != n:
            raise ValueError(f"{where} takes {n} numbers, not {len(items)}")
        if self.type != "mat4":
            items = [self._clamp(v) for v in items]
        return tuple(items)

    def _clamp(self, v: Any) -> Any:
        if self.min is not None and v < self.min:
            v = type(v)(self.min)
        if self.max is not None and v > self.max:
            v = type(v)(self.max)
        return v

    def shader_value(self, value: Any) -> Any:
        """What a uniform block gets for ``value``: a colour linear 0..1."""
        if self.type == "color":
            r, g, b, a = value
            return (_srgb_to_linear(r / 255.0), _srgb_to_linear(g / 255.0),
                    _srgb_to_linear(b / 255.0), a / 255.0)
        return list(value) if isinstance(value, tuple) else value


# --- resources -------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """A texture the passes write. ``size``: :data:`SCREEN` (the surface's
    size times ``scale``, reallocated on resize), ``(w, h)`` or ``(w, h, d)``
    (3D). ``fallback``: a format a client that cannot render to ``format``
    uses instead (docs/render_graph.md §9; the Metal executor never needs it)."""

    name: str
    format: str = "rgba8unorm"
    size: Any = SCREEN
    scale: float = 1.0
    mip_levels: int = 1
    fallback: "str | None" = None

    @property
    def screen_sized(self) -> bool:
        return isinstance(self.size, str) and self.size == SCREEN

    @property
    def is_depth(self) -> bool:
        return self.format in DEPTH_FORMATS

    @property
    def depth(self) -> int:
        return 1 if self.screen_sized or len(self.size) < 3 else int(self.size[2])


@dataclass(frozen=True)
class Image:
    """An image the passes sample: a file decoded off the UI thread by the OS
    decoder (8-bit RGBA), or ``data`` (rows top first, tightly packed) of
    ``width`` x ``height``. ``mip_levels``: a count or ``"full"``."""

    name: str
    path: "str | None" = None
    data: "bytes | None" = field(default=None, repr=False)
    width: int = 0
    height: int = 0
    format: str = "rgba8unorm"
    mip_levels: Any = 1


@dataclass(frozen=True)
class Buffer:
    """Data the app's Python made once: ``vertex``, ``index`` (with
    ``index_format``) or ``uniform``."""

    name: str
    data: bytes = field(repr=False)
    usage: str = "vertex"
    index_format: str = "uint16"


@dataclass(frozen=True)
class Sampler:
    """As ``device.create_sampler``."""

    name: str
    filter: str = "linear"
    address: Any = "clamp-to-edge"
    mipmap_filter: str = "none"


@dataclass(frozen=True)
class Pipeline:
    """As ``device.create_render_pipeline``; a target may name
    :data:`SCREEN_FORMAT`."""

    name: str
    source: str
    fragment_source: "str | None" = None
    vertex_defines: Any = None
    fragment_defines: Any = None
    buffers: tuple = ()
    targets: tuple = (ColorTarget(SCREEN_FORMAT),)
    primitive: Primitive = Primitive()
    depth_stencil: "DepthStencil | None" = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "buffers", tuple(self.buffers))
        object.__setattr__(self, "targets", tuple(self.targets))


# --- passes ----------------------------------------------------------------------

@dataclass(frozen=True)
class Color:
    """A colour attachment by target name; ``clear`` a colour or :data:`CLEAR`."""

    target: str
    load: str = "clear"
    clear: Any = (0.0, 0.0, 0.0, 0.0)
    slice: int = 0
    level: int = 0


@dataclass(frozen=True)
class Depth:
    target: str
    load: str = "clear"
    clear: float = 1.0


@dataclass(frozen=True)
class Block:
    """A uniform block packed per draw: each member fed by a built-in, a
    :func:`param` or a constant."""

    values: "Mapping[str, Any]"

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", dict(self.values))

    def __hash__(self) -> int:
        return id(self)


@dataclass(frozen=True)
class Draw:
    """One draw: ``count`` vertices (indices, with an ``index_buffer``) x
    ``instances``; either may be a :func:`param` of type ``int``."""

    pipeline: str
    count: Any = 3
    instances: Any = 1
    first: int = 0
    vertex_buffers: tuple = ()
    index_buffer: "str | None" = None
    bindings: "Mapping[int, Any]" = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "vertex_buffers", tuple(self.vertex_buffers))
        object.__setattr__(self, "bindings", dict(self.bindings))

    def __hash__(self) -> int:
        return id(self)


WHEN = ("frame", "once", "change")


@dataclass(frozen=True)
class Pass:
    """Draws into ``color`` (and ``depth``). ``when``: ``frame`` (every
    frame), ``once`` (a bake when the scene is set), ``change`` (a bake run
    again when a parameter it reads changes). ``slices``: run once per slice
    of the first colour target, a 3D one (:data:`SLICE` says which)."""

    color: tuple
    draws: tuple
    depth: "Depth | None" = None
    when: str = "frame"
    slices: bool = False
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "color", tuple(self.color))
        object.__setattr__(self, "draws", tuple(self.draws))

    def __hash__(self) -> int:
        return id(self)

    def reads(self) -> "set[str]":
        """Texture names its draws sample."""
        out = set()
        for d in self.draws:
            for v in d.bindings.values():
                if isinstance(v, tuple):
                    out.add(v[0])
        return out

    def writes(self) -> "list[str]":
        return [c.target for c in self.color] + ([self.depth.target] if self.depth else [])

    def params_read(self) -> "set[str]":
        out = set()
        for d in self.draws:
            for v in (d.count, d.instances):
                if isinstance(v, ParamRef):
                    out.add(v.name)
            for b in d.bindings.values():
                if isinstance(b, Block):
                    out.update(v.name for v in b.values.values() if isinstance(v, ParamRef))
        return out


# --- the graph -------------------------------------------------------------------

@dataclass(frozen=True, eq=False)
class RenderGraph:
    """Resources, pipelines and passes; checked when made (:class:`GraphError`).

    The frame passes run in order every frame, and the last of them, only,
    writes :data:`SCREEN`. ``once`` and ``change`` passes (bakes) write
    absolutely sized targets and read only images and earlier bakes."""

    passes: tuple
    pipelines: tuple = ()
    params: tuple = ()
    textures: tuple = ()
    buffers: tuple = ()
    samplers: tuple = ()
    label: str = ""
    #: Who applies the scene's opacity and idle fade: ``"composite"`` (PuiKit
    #: puts the screen output over the backdrop times them) or ``"scene"``
    #: (the graph reads :data:`OPACITY` and answers them inside its picture,
    #: which the composite puts over the backdrop whole).
    opacity: str = "composite"

    def __post_init__(self) -> None:
        for name in ("passes", "pipelines", "params", "textures", "buffers", "samplers"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if self.opacity not in ("composite", "scene"):
            raise GraphError(f"opacity {self.opacity!r} is not 'composite' or 'scene'")
        self._check()

    # lookups
    def texture(self, name: str) -> Any:
        return self._by_name("textures").get(name)

    def _by_name(self, kind: str) -> "dict[str, Any]":
        return {x.name: x for x in getattr(self, kind)}

    @property
    def frame_passes(self) -> "list[Pass]":
        return [p for p in self.passes if p.when == "frame"]

    @property
    def bakes(self) -> "list[Pass]":
        return [p for p in self.passes if p.when != "frame"]

    def _check(self) -> None:
        def err(msg: str) -> None:
            raise GraphError(f"{self.label or 'render graph'}: {msg}")

        # Names are per kind: where a name is used says which kind it is.
        for kind in ("params", "textures", "buffers", "samplers", "pipelines"):
            seen: "set[str]" = set()
            for x in getattr(self, kind):
                if x.name in (SCREEN, SCREEN_FORMAT):
                    err(f"{x.name!r} is reserved")
                if x.name in seen:
                    err(f"two {kind} are named {x.name!r}")
                seen.add(x.name)
        params = self._by_name("params")
        textures = self._by_name("textures")
        buffers = self._by_name("buffers")
        samplers = self._by_name("samplers")
        pipelines = self._by_name("pipelines")
        for t in self.textures:
            if isinstance(t, Target):
                if t.format not in TEXTURE_FORMATS:
                    err(f"target {t.name!r}: format {t.format!r} is unknown")
                if not t.screen_sized and len(t.size) not in (2, 3):
                    err(f"target {t.name!r}: size is SCREEN, (w, h) or (w, h, d)")
                if t.fallback is not None and t.fallback not in TEXTURE_FORMATS:
                    err(f"target {t.name!r}: fallback {t.fallback!r} is unknown")
            elif isinstance(t, Image):
                if (t.path is None) == (t.data is None):
                    err(f"image {t.name!r}: give a path or data, one of them")
                if t.format not in ("rgba8unorm", "rgba8unorm-srgb") and t.path is not None:
                    err(f"image {t.name!r}: a decoded file is rgba8unorm or rgba8unorm-srgb")
            else:
                err(f"textures: {t!r} is not a Target or an Image")
        for b in self.buffers:
            if b.usage not in ("vertex", "index", "uniform"):
                err(f"buffer {b.name!r}: usage {b.usage!r} is not vertex, index or uniform")
            if b.index_format not in ("uint16", "uint32"):
                err(f"buffer {b.name!r}: index_format {b.index_format!r}")
        for p in self.pipelines:
            for i, t in enumerate(p.targets):
                if t.format != SCREEN_FORMAT and t.format not in TEXTURE_FORMATS:
                    err(f"pipeline {p.name!r}: target {i} format {t.format!r} is unknown")

        def value_source(v: Any, where: str) -> None:
            if isinstance(v, ParamRef):
                if v.name not in params:
                    err(f"{where}: no parameter {v.name!r}")
            elif not isinstance(v, (_Builtin, int, float, tuple, list)):
                err(f"{where}: {v!r} is not a built-in, a param() or a constant")

        if not self.frame_passes:
            err("no frame pass: nothing draws the screen")
        baked: "set[str]" = set()
        written: "set[str]" = set()
        frame_seen = 0
        frame_total = len(self.frame_passes)
        for i, ps in enumerate(self.passes):
            where = f"pass {i}" + (f" ({ps.label})" if ps.label else "")
            if ps.when not in WHEN:
                err(f"{where}: when {ps.when!r} is not one of {', '.join(WHEN)}")
            if not ps.color:
                err(f"{where}: no colour attachment")
            if not ps.draws:
                err(f"{where}: no draws")
            for c in ps.color:
                if c.target == SCREEN:
                    continue
                t = textures.get(c.target)
                if not isinstance(t, Target):
                    err(f"{where}: writes {c.target!r}, which is not a target")
                if t.is_depth:
                    err(f"{where}: colour attachment {c.target!r} is a depth target")
                if c.level >= t.mip_levels:
                    err(f"{where}: level {c.level} of {c.target!r} ({t.mip_levels} levels)")
            if ps.depth is not None:
                t = textures.get(ps.depth.target)
                if not isinstance(t, Target) or not t.is_depth:
                    err(f"{where}: depth {ps.depth.target!r} is not a depth target")
            if ps.slices:
                first = textures.get(ps.color[0].target)
                if not isinstance(first, Target) or first.depth < 2:
                    err(f"{where}: slices needs a 3D first colour target")
            reads = ps.reads()
            for name in reads:
                t = textures.get(name)
                if t is None:
                    err(f"{where}: reads {name!r}, which is not a texture")
                if name in ps.writes():
                    err(f"{where}: reads its own output {name!r}")
            for d in ps.draws:
                dw = f"{where}, draw of {d.pipeline!r}"
                pipe = pipelines.get(d.pipeline)
                if pipe is None:
                    err(f"{dw}: no pipeline {d.pipeline!r}")
                if len(pipe.targets) != len(ps.color):
                    err(f"{dw}: the pipeline has {len(pipe.targets)} target(s), the pass "
                        f"{len(ps.color)}")
                for k, (ct, c) in enumerate(zip(pipe.targets, ps.color)):
                    want = SCREEN_FORMAT if c.target == SCREEN else textures[c.target].format
                    if ct.format != want:
                        err(f"{dw}: target {k} is {ct.format}, the pass writes {want}")
                if (pipe.depth_stencil is not None) != (ps.depth is not None):
                    err(f"{dw}: the pipeline and the pass disagree on depth")
                if len(d.vertex_buffers) != len(pipe.buffers):
                    err(f"{dw}: the pipeline reads {len(pipe.buffers)} vertex buffer(s), "
                        f"{len(d.vertex_buffers)} given")
                for name in d.vertex_buffers:
                    b = buffers.get(name)
                    if b is None or b.usage != "vertex":
                        err(f"{dw}: {name!r} is not a vertex buffer")
                if d.index_buffer is not None:
                    b = buffers.get(d.index_buffer)
                    if b is None or b.usage != "index":
                        err(f"{dw}: {d.index_buffer!r} is not an index buffer")
                for v in (d.count, d.instances):
                    if isinstance(v, ParamRef):
                        if v.name not in params or params[v.name].type != "int":
                            err(f"{dw}: count {v.name!r} is not an int parameter")
                    elif not isinstance(v, int) or v < 0:
                        err(f"{dw}: count {v!r} is not a whole number")
                for binding, v in d.bindings.items():
                    bw = f"{dw}, binding {binding}"
                    if isinstance(v, Block):
                        for member, src in v.values.items():
                            value_source(src, f"{bw}.{member}")
                    elif isinstance(v, tuple):
                        if len(v) != 2 or v[1] not in samplers:
                            err(f"{bw}: (texture, sampler) names, not {v!r}")
                    elif isinstance(v, str):
                        b = buffers.get(v)
                        if b is None or b.usage != "uniform":
                            err(f"{bw}: {v!r} is not a uniform buffer")
                    else:
                        err(f"{bw}: {v!r} is not a Block, a buffer or (texture, sampler)")
            if ps.when == "frame":
                frame_seen += 1
                if SCREEN in ps.writes() and frame_seen != frame_total:
                    err(f"{where}: only the last frame pass may write the screen")
                if frame_seen == frame_total and SCREEN not in ps.writes():
                    err(f"{where}: the last frame pass must write the screen")
                for name in reads:
                    t = textures[name]
                    if isinstance(t, Target) and name not in written and name not in baked:
                        err(f"{where}: reads {name!r} before anything wrote it")
                for name in ps.writes():
                    if name in baked:
                        err(f"{where}: overwrites the bake {name!r}")
                written.update(ps.writes())
            else:
                if ps.when == "change" and not ps.params_read():
                    err(f"{where}: a change bake reads no parameter (make it once)")
                for name in ps.writes():
                    if name == SCREEN:
                        err(f"{where}: a bake cannot write the screen")
                    t = textures[name]
                    if t.screen_sized:
                        err(f"{where}: a bake writes {name!r}, which is sized with the screen")
                for name in reads:
                    t = textures[name]
                    if isinstance(t, Target) and name not in baked:
                        err(f"{where}: a bake reads {name!r}, which no earlier bake wrote")
                baked.update(ps.writes())


def compile_stages(graph: "RenderGraph") -> int:
    """Compile every stage of ``graph``'s pipelines, as the backends will ask
    for them, for every target - so that a precompiled bundle
    (:func:`puikit.shaderc.write_bundle`, or ``PUIKIT_SHADER_BUNDLE_RECORD``)
    holds the graph for machines with no shader tools (Android, a packaged
    Windows app). Returns how many stages. Raises
    :class:`puikit.shaderc.ShaderError` as a compile would (@preview)."""
    from .. import shaderc
    n = 0
    variants = [{}] + ([fallback_defines(graph)] if fallback_defines(graph) else [])
    for extra in variants:
        for p in graph.pipelines:
            shaderc.compile_stage(p.source, "vertex", _with(p.vertex_defines, extra),
                                  name=p.name)
            shaderc.compile_stage(p.fragment_source if p.fragment_source is not None
                                  else p.source, "fragment",
                                  _with(p.fragment_defines, extra), name=p.name)
            n += 2
    return n


def fallback_defines(graph: "RenderGraph") -> "dict[str, str]":
    """What a GL ES client defines to build the pipelines for its fallback
    targets (a format it cannot render to, ``Target.fallback``):
    ``PUIKIT_FALLBACK_<name>`` for each target that has one."""
    return {f"PUIKIT_FALLBACK_{t.name}": "1" for t in graph.textures
            if isinstance(t, Target) and t.fallback is not None}


def _with(base: Any, extra: "Mapping[str, str]") -> "dict[str, str]":
    """``base`` defines (a mapping, or names) with ``extra`` over them."""
    out: "dict[str, str]" = {}
    if base:
        items = base.items() if isinstance(base, Mapping) else (
            (d, "") if isinstance(d, str) else tuple(d) for d in base)
        out.update({str(k): "" if v is None else str(v) for k, v in items})
    out.update(extra)
    return out


def check_reflection(graph: "RenderGraph", reflections: "Mapping[str, Sequence[Any]]") -> None:
    """Every binding a pipeline's stages declare is given, and every block
    member fed: what reflection knows and the graph's own check could not.
    ``reflections`` maps each pipeline's name to its stages' reflections
    (``None`` for a stage it lacks); every executor checks with it."""
    for i, ps in enumerate(graph.passes):
        for d in ps.draws:
            stages = reflections[d.pipeline]
            where = f"pass {i}, draw of {d.pipeline!r}"
            for refl in stages:
                if refl is None:
                    continue
                for r in refl.resources:
                    given = d.bindings.get(r.binding)
                    name = r.block or r.name
                    if given is None:
                        raise GraphError(f"{where}: binding {r.binding} ({name}) is not given")
                    if r.kind == "uniform_buffer" and isinstance(given, Block):
                        have = {m.name for m in r.members}
                        extra = set(given.values) - have
                        if extra:
                            raise GraphError(f"{where}: block {name} has no member "
                                             f"{', '.join(sorted(extra))}")
                        missing = have - set(given.values)
                        if missing:
                            raise GraphError(f"{where}: block {name}: nothing feeds "
                                             f"{', '.join(sorted(missing))}")
                        for m in r.members:
                            _check_member(graph, m, given.values[m.name],
                                          f"{where}: {name}.{m.name}")
                    elif r.kind == "sampled_texture":
                        if not isinstance(given, tuple):
                            raise GraphError(f"{where}: binding {r.binding} ({name}) "
                                             f"takes (texture, sampler)")
                        t = graph.texture(given[0])
                        want3d = "3D" in r.type
                        is3d = isinstance(t, Target) and t.depth > 1
                        if want3d != is3d:
                            raise GraphError(f"{where}: binding {r.binding} ({name}) is a "
                                             f"{r.type}; {given[0]!r} is "
                                             f"{'3D' if is3d else '2D'}")
                    elif r.kind == "uniform_buffer" and not isinstance(given, str):
                        raise GraphError(f"{where}: binding {r.binding} ({name}) takes a "
                                         f"Block or a uniform buffer")


_SOURCE_SIZE = {"float": 1, "int": 1, "vec2": 2, "vec3": 3, "vec4": 4}


def _check_member(graph: "RenderGraph", member: Any, src: Any, where: str) -> None:
    """A value source's size against the member it feeds (scalars, vectors
    and mat4; arrays and structs are the app's to get right)."""
    if member.array or member.members:
        return
    t = member.type
    base = t.lstrip("iub")
    want = (16 if base == "mat4" else int(base[-1]) if base.startswith("vec")
            else 1 if base in ("float", "int", "uint", "bool") else None)
    if want is None:
        return
    if isinstance(src, ParamRef):
        p = graph._by_name("params")[src.name]
        have, what = PARAM_TYPES[p.type], f"parameter {src.name!r} ({p.type})"
    elif isinstance(src, _Builtin):
        have, what = _SOURCE_SIZE[src.type], f"{src!r} ({src.type})"
    elif isinstance(src, (int, float)):
        have, what = 1, f"the constant {src!r}"
    else:
        try:
            have = len(src)
        except TypeError:
            return
        if have == 4 and all(isinstance(r, (list, tuple)) for r in src):
            have = 16                    # a matrix as rows
        what = f"the constant {src!r}"
    if have != want:
        raise GraphError(f"{where} is a {t}; {what} gives {have} value(s)")


# --- the Python executor -----------------------------------------------------------


# --- What left the public API (internal since 1.54) -------------------------

def _from_runner(name: str):
    def load():
        import importlib
        return getattr(importlib.import_module("puikit.gpu._runner"), name)
    return load


from .._deprecation import module_getattr as _module_getattr  # noqa: E402

__getattr__ = _module_getattr("puikit.gpu.graph", {
    "GraphRunner": (_from_runner("GraphRunner"), "gpu.Offscreen, Scene(graph=) or SceneView(graph=)", "1.56"),
    "ParamState": (_from_runner("ParamState"), "gpu.Offscreen.set_params, Backend.set_scene_params or SceneView.params", "1.56"),
    "render": (_from_runner("render"), "gpu.Offscreen(graph).render(width, height, ...)", "1.56"),
})
