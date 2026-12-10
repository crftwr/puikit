"""PuiKit's GPU layer (@preview, #308): draw with your own shaders and data.

The low-level layer of #308: the app records commands - begin a pass, set a
pipeline, bind buffers and textures, draw - modelled on WebGPU, whose names
the descriptors here follow (snake_case). Shaders are GLSL 450, compiled by
:mod:`puikit.shaderc`; what data they take is what they declare, checked
against the pipeline's description when it is built, not at draw time.

::

    device = gpu.Device()                      # Metal on macOS
    pipeline = device.create_render_pipeline(
        source, vertex_defines={"VERTEX": 1},
        buffers=[gpu.VertexBufferLayout(32, [gpu.VertexAttribute(0, "float32x3", 0),
                                             gpu.VertexAttribute(1, "float32x3", 12),
                                             gpu.VertexAttribute(2, "float32x2", 24)])],
        targets=[gpu.ColorTarget("rgba8unorm")],
        depth_stencil=gpu.DepthStencil())
    vertices = device.create_buffer(data, "vertex")
    frame = device.create_buffer(pipeline.pack("Frame", {"view_proj": m}), "uniform")
    color = device.create_texture(256, 256, "rgba8unorm", ("render", "sampled"))
    encoder = device.create_command_encoder()
    rp = encoder.begin_render_pass([gpu.ColorAttachment(color, clear=(0, 0, 0, 1))],
                                   gpu.DepthAttachment(depth))
    rp.set_pipeline(pipeline)
    rp.set_vertex_buffer(0, vertices)
    rp.set_bindings({0: frame})
    rp.draw(36)
    rp.end()
    device.submit(encoder)
    pixels = device.read_texture(color)

Conventions are WebGPU's (and Metal's and Direct3D's): clip space has y up
and depth 0..1, a texture's first row is its top, and a counter-clockwise
triangle faces front. Matrices for these are in :mod:`puikit.gpu.mat`.

Resources are bound by binding number (set 0). Buffers: ``vertex``, ``index``,
``uniform``, ``storage``. A ``sampler2D`` binding takes a ``(texture, sampler)``
pair. The same draw runs offscreen (into a texture, read back), in a
``SceneView`` widget, and as the window's background or foreground (a
:class:`puikit.Scene`); each hands it a :class:`puikit.SceneFrame`.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any

__all__ = ["GpuError", "Device", "VertexAttribute", "VertexBufferLayout", "BlendComponent",
           "Blend", "BLEND_OVER", "BLEND_ADD", "BLEND_MAX", "ColorTarget", "DepthStencil", "Primitive",
           "ColorAttachment", "DepthAttachment", "VERTEX_FORMATS", "TEXTURE_FORMATS",
           "available_backends"]


class GpuError(Exception):
    """A GPU object that cannot be made or a command that cannot run; the
    message says what does not fit."""


#: Vertex formats, WebGPU's names: (component kind, components, bytes).
#: Kind is what the shader input must be: ``float`` (float, vecN - also for
#: normalized formats), ``sint`` (int, ivecN), ``uint`` (uint, uvecN).
VERTEX_FORMATS: "dict[str, tuple[str, int, int]]" = {
    "float32": ("float", 1, 4), "float32x2": ("float", 2, 8),
    "float32x3": ("float", 3, 12), "float32x4": ("float", 4, 16),
    "float16x2": ("float", 2, 4), "float16x4": ("float", 4, 8),
    "unorm8x2": ("float", 2, 2), "unorm8x4": ("float", 4, 4),
    "snorm8x2": ("float", 2, 2), "snorm8x4": ("float", 4, 4),
    "unorm16x2": ("float", 2, 4), "unorm16x4": ("float", 4, 8),
    "snorm16x2": ("float", 2, 4), "snorm16x4": ("float", 4, 8),
    "uint8x2": ("uint", 2, 2), "uint8x4": ("uint", 4, 4),
    "sint8x2": ("sint", 2, 2), "sint8x4": ("sint", 4, 4),
    "uint16x2": ("uint", 2, 4), "uint16x4": ("uint", 4, 8),
    "sint16x2": ("sint", 2, 4), "sint16x4": ("sint", 4, 8),
    "uint32": ("uint", 1, 4), "uint32x2": ("uint", 2, 8),
    "uint32x3": ("uint", 3, 12), "uint32x4": ("uint", 4, 16),
    "sint32": ("sint", 1, 4), "sint32x2": ("sint", 2, 8),
    "sint32x3": ("sint", 3, 12), "sint32x4": ("sint", 4, 16),
}

#: Texture formats, WebGPU's names: bytes per pixel (0: not readable as colour).
TEXTURE_FORMATS: "dict[str, int]" = {
    "r8unorm": 1, "rg8unorm": 2, "rgba8unorm": 4, "rgba8unorm-srgb": 4,
    "bgra8unorm": 4, "bgra8unorm-srgb": 4, "r16float": 2, "rg16float": 4,
    "rgba16float": 8, "r32float": 4, "rg32float": 8, "rgba32float": 16,
    "depth32float": 4,
}

DEPTH_FORMATS = frozenset({"depth32float"})

TOPOLOGIES = ("point-list", "line-list", "line-strip", "triangle-list", "triangle-strip")
COMPARES = ("never", "less", "equal", "less-equal", "greater", "not-equal",
            "greater-equal", "always")
BLEND_FACTORS = ("zero", "one", "src", "one-minus-src", "src-alpha", "one-minus-src-alpha",
                 "dst", "one-minus-dst", "dst-alpha", "one-minus-dst-alpha")
BLEND_OPERATIONS = ("add", "subtract", "reverse-subtract", "min", "max")


@dataclass(frozen=True)
class VertexAttribute:
    """Shader input ``location`` reads ``format`` at ``offset`` in each element."""
    location: int
    format: str
    offset: int = 0


@dataclass(frozen=True)
class VertexBufferLayout:
    """One vertex buffer's elements: ``stride`` bytes apart, one per vertex or
    per instance (``step_mode``), holding ``attributes``."""
    stride: int
    attributes: "tuple[VertexAttribute, ...] | list[VertexAttribute]" = ()
    step_mode: str = "vertex"


@dataclass(frozen=True)
class BlendComponent:
    operation: str = "add"
    src_factor: str = "one"
    dst_factor: str = "zero"


@dataclass(frozen=True)
class Blend:
    color: BlendComponent = BlendComponent()
    alpha: BlendComponent = BlendComponent()


#: Premultiplied "over", plain addition, and the larger of the two.
BLEND_OVER = Blend(BlendComponent("add", "one", "one-minus-src-alpha"),
                   BlendComponent("add", "one", "one-minus-src-alpha"))
BLEND_ADD = Blend(BlendComponent("add", "one", "one"), BlendComponent("add", "one", "one"))
BLEND_MAX = Blend(BlendComponent("max", "one", "one"), BlendComponent("max", "one", "one"))


@dataclass(frozen=True)
class ColorTarget:
    """A colour output's format and how it is blended (``None``: replaced)."""
    format: str
    blend: "Blend | None" = None


@dataclass(frozen=True)
class DepthStencil:
    format: str = "depth32float"
    depth_write: bool = True
    depth_compare: str = "less"


@dataclass(frozen=True)
class Primitive:
    topology: str = "triangle-list"
    cull_mode: str = "none"          # none, front, back
    front_face: str = "ccw"          # ccw, cw


@dataclass(frozen=True)
class ColorAttachment:
    """Where a pass's colour output ``location`` goes (by position in the
    pass's list): ``view``, cleared to ``clear`` or loaded, stored or not.
    ``slice`` picks the depth slice of a 3D texture, ``level`` the mip level."""
    view: Any
    load: str = "clear"              # clear, load
    clear: "tuple[float, float, float, float]" = (0.0, 0.0, 0.0, 0.0)
    store: str = "store"             # store, discard
    slice: int = 0
    level: int = 0


@dataclass(frozen=True)
class DepthAttachment:
    view: Any
    load: str = "clear"
    clear: float = 1.0
    store: str = "discard"


def _check(value: str, allowed: Any, what: str) -> None:
    if value not in allowed:
        raise GpuError(f"{what} {value!r} is not one of {', '.join(sorted(allowed))}")


def validate_pipeline(buffers, targets, primitive, depth_stencil) -> None:
    """The descriptors on their own (before the shader is looked at)."""
    for i, layout in enumerate(buffers):
        _check(layout.step_mode, ("vertex", "instance"), f"buffer {i} step_mode")
        for a in layout.attributes:
            _check(a.format, VERTEX_FORMATS, f"buffer {i} attribute {a.location} format")
            if a.offset + VERTEX_FORMATS[a.format][2] > layout.stride:
                raise GpuError(f"buffer {i} attribute {a.location} ends past its stride "
                               f"({a.offset} + {VERTEX_FORMATS[a.format][2]} > {layout.stride})")
    for i, t in enumerate(targets):
        _check(t.format, set(TEXTURE_FORMATS) - DEPTH_FORMATS, f"target {i} format")
        if t.blend is not None:
            for c in (t.blend.color, t.blend.alpha):
                _check(c.operation, BLEND_OPERATIONS, "blend operation")
                _check(c.src_factor, BLEND_FACTORS, "blend factor")
                _check(c.dst_factor, BLEND_FACTORS, "blend factor")
    _check(primitive.topology, TOPOLOGIES, "topology")
    _check(primitive.cull_mode, ("none", "front", "back"), "cull_mode")
    _check(primitive.front_face, ("ccw", "cw"), "front_face")
    if depth_stencil is not None:
        _check(depth_stencil.format, DEPTH_FORMATS, "depth format")
        _check(depth_stencil.depth_compare, COMPARES, "depth_compare")


_SHADER_KIND = {"float": "float", "vec": "float", "int": "sint", "ivec": "sint",
                "uint": "uint", "uvec": "uint"}


def validate_interface(vertex, fragment, buffers, targets) -> None:
    """The descriptors against the compiled stages' reflection."""
    supplied = {}
    for i, layout in enumerate(buffers):
        for a in layout.attributes:
            if a.location in supplied:
                raise GpuError(f"location {a.location} is given by two attributes")
            supplied[a.location] = (i, a)
    for v in vertex.inputs:
        if v.location not in supplied:
            raise GpuError(f"the vertex stage reads {v.name} (location {v.location}), "
                           f"which no vertex buffer attribute gives")
        _i, a = supplied[v.location]
        kind, count, _size = VERTEX_FORMATS[a.format]
        base = v.type.rstrip("234")
        want = _SHADER_KIND.get(base)
        n = int(v.type[-1]) if v.type[-1].isdigit() else 1
        if want is not None and (want != kind or n != count):
            raise GpuError(f"{v.name} (location {v.location}) is a {v.type}; "
                           f"{a.format} gives {count} {kind} value(s)")
    outs = {v.location for v in fragment.outputs} if fragment is not None else set()
    for loc in outs:
        if loc >= len(targets):
            raise GpuError(f"the fragment stage writes location {loc}, but the pipeline "
                           f"has {len(targets)} target(s)")
    stages = [s for s in (vertex, fragment) if s is not None]
    kinds = {}
    for s in stages:
        for r in s.resources:
            prev = kinds.setdefault(r.binding, r.kind)
            if prev != r.kind and {prev, r.kind} != {"texture", "sampler"}:
                raise GpuError(f"binding {r.binding} is a {prev} in one stage and a "
                               f"{r.kind} in another")


def available_backends() -> "list[str]":
    """The GPU backends this machine can use, best first."""
    out = []
    if sys.platform == "darwin":
        from ._metal import HAVE_METAL
        if HAVE_METAL:
            out.append("metal")
    elif sys.platform == "win32":
        from ._d3d11 import HAVE_D3D11
        if HAVE_D3D11:
            out.append("d3d11")
    return out


def Device(backend: "str | None" = None) -> Any:
    """A GPU device: ``backend`` (``metal``), or this machine's best."""
    names = available_backends()
    name = backend or (names[0] if names else None)
    if name is None:
        raise GpuError("no GPU backend here (Metal on macOS and Direct3D 11 on Windows "
                       "so far; GL ES is planned)")
    if name not in names:
        raise GpuError(f"GPU backend {name!r} is not available here "
                       f"(available: {', '.join(names) or 'none'})")
    if name == "metal":
        from ._metal import MetalDevice
        return MetalDevice()
    if name == "d3d11":
        from ._d3d11 import D3D11Device
        return D3D11Device()
    raise GpuError(f"unknown GPU backend {name!r}")
