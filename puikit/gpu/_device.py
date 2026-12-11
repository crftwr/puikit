"""Layer 1 of PuiKit's GPU system (#308): the device, command encoders and
render passes that record draws in WebGPU's shape - **internal** since PuiKit
1.54. It is the part a render graph runs on (:class:`~puikit.gpu._runner.GraphRunner`)
on Metal and Direct3D 11; the web and Android run graphs without it. The
public API is the graph (:mod:`puikit.gpu.graph`), the descriptors in
:mod:`puikit.gpu`, :class:`puikit.gpu.Offscreen` and :mod:`puikit.shaderc`.
PuiKit's own tests and demos-in-tests use this module directly.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any

from . import (BLEND_FACTORS, BLEND_OPERATIONS, COMPARES, DEPTH_FORMATS, TEXTURE_FORMATS,
               TOPOLOGIES, VERTEX_FORMATS, GpuError)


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
