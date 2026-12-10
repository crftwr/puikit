"""PuiKit's GPU scenes (@preview, #308): your own shaders and data, run on
every GPU backend.

A scene is a render graph (:mod:`puikit.gpu.graph`): passes, targets, images
and parameters given once as data, which PuiKit runs every frame with no
Python per frame - on Metal, Direct3D 11, WebGL2 and Android alike. It is
shown as the window's background or foreground (:class:`puikit.Scene`), in a
layout (:class:`puikit.widgets.SceneView`), or drawn offscreen to pixels
(:class:`Offscreen`). Shaders are GLSL 450, compiled by :mod:`puikit.shaderc`.

This module holds the descriptors a graph's pipelines are built from, in
WebGPU's shape and names (snake_case): vertex layouts, blends, colour and
depth targets, primitives, and the formats they accept.

Conventions are WebGPU's (and Metal's and Direct3D's): clip space has y up
and depth 0..1, a texture's first row is its top, and a counter-clockwise
triangle faces front. Matrices for these are in :mod:`puikit.gpu.mat`.

The device and command encoders that run a graph on Metal and Direct3D
(layer 1) are internal since PuiKit 1.54 (``puikit.gpu._device``): they exist
only on the desktop, and a scene written against them could not run on the
web or Android. ``gpu.Device`` and the attachments still resolve, with a
DeprecationWarning, until PuiKit 1.56.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["GpuError", "Offscreen", "VertexAttribute", "VertexBufferLayout", "BlendComponent",
           "Blend", "BLEND_OVER", "BLEND_ADD", "BLEND_MAX", "ColorTarget", "DepthStencil", "Primitive",
           "VERTEX_FORMATS", "TEXTURE_FORMATS"]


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


# --- What left the public API (layer 1, internal since 1.54) ----------------

def _from_device(name: str):
    def load():
        import importlib
        return getattr(importlib.import_module("puikit.gpu._device"), name)
    return load


_INSTEAD = "a render graph (puikit.gpu.graph), drawn with gpu.Offscreen, Scene(graph=) or SceneView(graph=),"
_MOVED = {name: (_from_device(name), _INSTEAD, "1.56")
          for name in ("Device", "ColorAttachment", "DepthAttachment", "available_backends",
                       "validate_pipeline", "validate_interface")}


def _lazy(name: str):
    if name == "Offscreen":
        from ._offscreen import Offscreen
        return Offscreen
    raise AttributeError(f"module 'puikit.gpu' has no attribute {name!r}")


from .._deprecation import module_getattr as _module_getattr  # noqa: E402

__getattr__ = _module_getattr("puikit.gpu", _MOVED, _lazy)
