"""The GPU layer on Direct3D 11 (@preview, #308).

Shaders come from :mod:`puikit.shaderc` as HLSL (shader model 5.0) whose
registers are the bindings: a uniform block at binding N is ``b``N, a
texture ``t``N and its sampler ``s``N, and a vertex input at location L is
``TEXCOORD``L. Direct3D's clip space, window origin and texture rows are
Metal's, so a pass draws the same rows on both with nothing flipped.

Commands go straight to the device's immediate context: a
:class:`CommandEncoder` records nothing, a pass draws as it is encoded, and
:meth:`D3D11Device.submit` flushes (and with ``wait`` waits for the GPU on an
event query). Per-draw uniform bytes are written into a dynamic constant
buffer per binding, mapped with discard on each draw.

Not done yet: storage buffers and textures, compute, and point sprites
(Direct3D 11 draws a point one pixel wide, whatever ``gl_PointSize`` says).
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Any, Iterable, Mapping

from .. import shaderc
from . import (DEPTH_FORMATS, TEXTURE_FORMATS, VERTEX_FORMATS, ColorTarget, DepthStencil,
               GpuError, Primitive, VertexBufferLayout)
from ._device import ColorAttachment, DepthAttachment, validate_interface, validate_pipeline

HAVE_D3D11 = False
if sys.platform == "win32":
    try:
        from ..backends import _win32_native as native
        from ..backends._d3d_shader import HAVE_D3D_SHADER, compile_cached
        from ..backends._win32_native import ComPtr, hresult_ok
        HAVE_D3D11 = HAVE_D3D_SHADER
    except (ImportError, OSError):  # pragma: no cover - depends on the OS install
        HAVE_D3D11 = False

# --- vtable indices ----------------------------------------------------------------
# ID3D11Device (IUnknown 0-2, then in d3d11.h order):
_DEV_CREATE_BUFFER = 3
_DEV_CREATE_TEXTURE2D = 5
_DEV_CREATE_TEXTURE3D = 6
_DEV_CREATE_SRV = 7
_DEV_CREATE_RTV = 9
_DEV_CREATE_DSV = 10
_DEV_CREATE_INPUT_LAYOUT = 11
_DEV_CREATE_VERTEX_SHADER = 12
_DEV_CREATE_PIXEL_SHADER = 15
_DEV_CREATE_BLEND_STATE = 20
_DEV_CREATE_DEPTH_STENCIL_STATE = 21
_DEV_CREATE_RASTERIZER_STATE = 22
_DEV_CREATE_SAMPLER_STATE = 23
_DEV_CREATE_QUERY = 24
_DEV_GET_IMMEDIATE_CONTEXT = 40
# ID3D11DeviceContext (ID3D11DeviceChild 0-6, then):
_CTX_VS_SET_CONSTANT_BUFFERS = 7
_CTX_PS_SET_SHADER_RESOURCES = 8
_CTX_PS_SET_SHADER = 9
_CTX_PS_SET_SAMPLERS = 10
_CTX_VS_SET_SHADER = 11
_CTX_DRAW_INDEXED = 12
_CTX_DRAW = 13
_CTX_MAP = 14
_CTX_UNMAP = 15
_CTX_PS_SET_CONSTANT_BUFFERS = 16
_CTX_IA_SET_INPUT_LAYOUT = 17
_CTX_IA_SET_VERTEX_BUFFERS = 18
_CTX_IA_SET_INDEX_BUFFER = 19
_CTX_DRAW_INDEXED_INSTANCED = 20
_CTX_DRAW_INSTANCED = 21
_CTX_IA_SET_PRIMITIVE_TOPOLOGY = 24
_CTX_VS_SET_SHADER_RESOURCES = 25
_CTX_VS_SET_SAMPLERS = 26
_CTX_END = 28
_CTX_GET_DATA = 29
_CTX_OM_SET_RENDER_TARGETS = 33
_CTX_OM_SET_BLEND_STATE = 35
_CTX_OM_SET_DEPTH_STENCIL_STATE = 36
_CTX_RS_SET_STATE = 43
_CTX_RS_SET_VIEWPORTS = 44
_CTX_COPY_SUBRESOURCE_REGION = 46
_CTX_UPDATE_SUBRESOURCE = 48
_CTX_CLEAR_RTV = 50
_CTX_CLEAR_DSV = 53
_CTX_GENERATE_MIPS = 54
_CTX_FLUSH = 111

# --- enums -------------------------------------------------------------------------
_USAGE_DEFAULT, _USAGE_DYNAMIC, _USAGE_STAGING = 0, 2, 3
_BIND_VERTEX, _BIND_INDEX, _BIND_CONSTANT = 0x1, 0x2, 0x4
_BIND_SRV, _BIND_RTV, _BIND_DSV = 0x8, 0x20, 0x40
_CPU_WRITE, _CPU_READ = 0x10000, 0x20000
_MISC_GENERATE_MIPS = 0x1
_MAP_READ, _MAP_WRITE_DISCARD = 1, 4
_CLEAR_DEPTH = 1

#: Texture formats as DXGI: (resource, view). A depth texture is typeless so
#: it may also be sampled (as R32_FLOAT); its depth view is D32_FLOAT.
_FORMATS = {
    "r8unorm": (61, 61), "rg8unorm": (49, 49), "rgba8unorm": (28, 28),
    "rgba8unorm-srgb": (29, 29), "bgra8unorm": (87, 87), "bgra8unorm-srgb": (91, 91),
    "r16float": (54, 54), "rg16float": (34, 34), "rgba16float": (10, 10),
    "r32float": (41, 41), "rg32float": (16, 16), "rgba32float": (2, 2),
    "depth32float": (39, 41),
}
_DSV_FORMAT = 40                         # DXGI_FORMAT_D32_FLOAT
_VERTEX_DXGI = {
    "float32": 41, "float32x2": 16, "float32x3": 6, "float32x4": 2,
    "float16x2": 34, "float16x4": 10,
    "unorm8x2": 49, "unorm8x4": 28, "snorm8x2": 51, "snorm8x4": 31,
    "unorm16x2": 35, "unorm16x4": 11, "snorm16x2": 37, "snorm16x4": 13,
    "uint8x2": 50, "uint8x4": 30, "sint8x2": 52, "sint8x4": 32,
    "uint16x2": 36, "uint16x4": 12, "sint16x2": 38, "sint16x4": 14,
    "uint32": 42, "uint32x2": 17, "uint32x3": 7, "uint32x4": 3,
    "sint32": 43, "sint32x2": 18, "sint32x3": 8, "sint32x4": 4,
}
_BLEND = {"zero": 1, "one": 2, "src": 3, "one-minus-src": 4, "src-alpha": 5,
          "one-minus-src-alpha": 6, "dst-alpha": 7, "one-minus-dst-alpha": 8, "dst": 9,
          "one-minus-dst": 10}
#: The alpha factors may not name colour: Direct3D takes the alpha one.
_BLEND_ALPHA = {**_BLEND, "src": 5, "one-minus-src": 6, "dst": 7, "one-minus-dst": 8}
_BLEND_OP = {"add": 1, "subtract": 2, "reverse-subtract": 3, "min": 4, "max": 5}
_COMPARE = {"never": 1, "less": 2, "equal": 3, "less-equal": 4, "greater": 5,
            "not-equal": 6, "greater-equal": 7, "always": 8}
_TOPOLOGY = {"point-list": 1, "line-list": 2, "line-strip": 3, "triangle-list": 4,
             "triangle-strip": 5}
_CULL = {"none": 1, "front": 2, "back": 3}
_ADDRESS = {"repeat": 1, "mirror-repeat": 2, "clamp-to-edge": 3}
_RTV_TEXTURE2D, _RTV_TEXTURE3D = 4, 8
_SRV_TEXTURE2D, _SRV_TEXTURE3D = 4, 8
_DSV_TEXTURE2D = 3


class _BufferDesc(ctypes.Structure):
    _fields_ = [("ByteWidth", ctypes.c_uint32), ("Usage", ctypes.c_uint32),
                ("BindFlags", ctypes.c_uint32), ("CPUAccessFlags", ctypes.c_uint32),
                ("MiscFlags", ctypes.c_uint32), ("StructureByteStride", ctypes.c_uint32)]


class _SubresourceData(ctypes.Structure):
    _fields_ = [("pSysMem", ctypes.c_void_p), ("SysMemPitch", ctypes.c_uint32),
                ("SysMemSlicePitch", ctypes.c_uint32)]


class _SampleDesc(ctypes.Structure):
    _fields_ = [("Count", ctypes.c_uint32), ("Quality", ctypes.c_uint32)]


class _Texture2DDesc(ctypes.Structure):
    _fields_ = [("Width", ctypes.c_uint32), ("Height", ctypes.c_uint32),
                ("MipLevels", ctypes.c_uint32), ("ArraySize", ctypes.c_uint32),
                ("Format", ctypes.c_uint32), ("SampleDesc", _SampleDesc),
                ("Usage", ctypes.c_uint32), ("BindFlags", ctypes.c_uint32),
                ("CPUAccessFlags", ctypes.c_uint32), ("MiscFlags", ctypes.c_uint32)]


class _Texture3DDesc(ctypes.Structure):
    _fields_ = [("Width", ctypes.c_uint32), ("Height", ctypes.c_uint32),
                ("Depth", ctypes.c_uint32), ("MipLevels", ctypes.c_uint32),
                ("Format", ctypes.c_uint32), ("Usage", ctypes.c_uint32),
                ("BindFlags", ctypes.c_uint32), ("CPUAccessFlags", ctypes.c_uint32),
                ("MiscFlags", ctypes.c_uint32)]


class _ViewDesc(ctypes.Structure):
    """D3D11_RENDER_TARGET_VIEW_DESC / _SHADER_RESOURCE_VIEW_DESC with the
    union as four UINTs (the largest member of either)."""
    _fields_ = [("Format", ctypes.c_uint32), ("ViewDimension", ctypes.c_uint32),
                ("a", ctypes.c_uint32), ("b", ctypes.c_uint32), ("c", ctypes.c_uint32),
                ("d", ctypes.c_uint32)]


class _DepthViewDesc(ctypes.Structure):
    _fields_ = [("Format", ctypes.c_uint32), ("ViewDimension", ctypes.c_uint32),
                ("Flags", ctypes.c_uint32), ("a", ctypes.c_uint32), ("b", ctypes.c_uint32),
                ("c", ctypes.c_uint32)]


class _InputElementDesc(ctypes.Structure):
    _fields_ = [("SemanticName", ctypes.c_char_p), ("SemanticIndex", ctypes.c_uint32),
                ("Format", ctypes.c_uint32), ("InputSlot", ctypes.c_uint32),
                ("AlignedByteOffset", ctypes.c_uint32), ("InputSlotClass", ctypes.c_uint32),
                ("InstanceDataStepRate", ctypes.c_uint32)]


class _RasterizerDesc(ctypes.Structure):
    _fields_ = [("FillMode", ctypes.c_int32), ("CullMode", ctypes.c_int32),
                ("FrontCounterClockwise", wintypes.BOOL), ("DepthBias", ctypes.c_int32),
                ("DepthBiasClamp", ctypes.c_float), ("SlopeScaledDepthBias", ctypes.c_float),
                ("DepthClipEnable", wintypes.BOOL), ("ScissorEnable", wintypes.BOOL),
                ("MultisampleEnable", wintypes.BOOL), ("AntialiasedLineEnable", wintypes.BOOL)]


class _RTBlendDesc(ctypes.Structure):
    _fields_ = [("BlendEnable", wintypes.BOOL), ("SrcBlend", ctypes.c_uint32),
                ("DestBlend", ctypes.c_uint32), ("BlendOp", ctypes.c_uint32),
                ("SrcBlendAlpha", ctypes.c_uint32), ("DestBlendAlpha", ctypes.c_uint32),
                ("BlendOpAlpha", ctypes.c_uint32), ("RenderTargetWriteMask", ctypes.c_uint8)]


class _BlendDesc(ctypes.Structure):
    _fields_ = [("AlphaToCoverageEnable", wintypes.BOOL),
                ("IndependentBlendEnable", wintypes.BOOL), ("RenderTarget", _RTBlendDesc * 8)]


class _StencilOpDesc(ctypes.Structure):
    _fields_ = [("StencilFailOp", ctypes.c_uint32), ("StencilDepthFailOp", ctypes.c_uint32),
                ("StencilPassOp", ctypes.c_uint32), ("StencilFunc", ctypes.c_uint32)]


class _DepthStencilDesc(ctypes.Structure):
    _fields_ = [("DepthEnable", wintypes.BOOL), ("DepthWriteMask", ctypes.c_uint32),
                ("DepthFunc", ctypes.c_uint32), ("StencilEnable", wintypes.BOOL),
                ("StencilReadMask", ctypes.c_uint8), ("StencilWriteMask", ctypes.c_uint8),
                ("FrontFace", _StencilOpDesc), ("BackFace", _StencilOpDesc)]


class _SamplerDesc(ctypes.Structure):
    _fields_ = [("Filter", ctypes.c_uint32), ("AddressU", ctypes.c_uint32),
                ("AddressV", ctypes.c_uint32), ("AddressW", ctypes.c_uint32),
                ("MipLODBias", ctypes.c_float), ("MaxAnisotropy", ctypes.c_uint32),
                ("ComparisonFunc", ctypes.c_uint32), ("BorderColor", ctypes.c_float * 4),
                ("MinLOD", ctypes.c_float), ("MaxLOD", ctypes.c_float)]


class _Viewport(ctypes.Structure):
    _fields_ = [("TopLeftX", ctypes.c_float), ("TopLeftY", ctypes.c_float),
                ("Width", ctypes.c_float), ("Height", ctypes.c_float),
                ("MinDepth", ctypes.c_float), ("MaxDepth", ctypes.c_float)]


class _Mapped(ctypes.Structure):
    _fields_ = [("pData", ctypes.c_void_p), ("RowPitch", ctypes.c_uint32),
                ("DepthPitch", ctypes.c_uint32)]


class _Box(ctypes.Structure):
    _fields_ = [("left", ctypes.c_uint32), ("top", ctypes.c_uint32), ("front", ctypes.c_uint32),
                ("right", ctypes.c_uint32), ("bottom", ctypes.c_uint32), ("back", ctypes.c_uint32)]


class _QueryDesc(ctypes.Structure):
    _fields_ = [("Query", ctypes.c_uint32), ("MiscFlags", ctypes.c_uint32)]


_PP = ctypes.POINTER(ctypes.c_void_p)


def _bytes(data: Any) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if hasattr(data, "tobytes"):
        return data.tobytes()
    return bytes(memoryview(data))


def _check(hr: int, what: str) -> None:
    if not hresult_ok(hr):
        raise GpuError(f"Direct3D 11 refused {what}: 0x{hr & 0xFFFFFFFF:08x}")


def _create(device: "ComPtr", index: int, what: str, argtypes: list, *args: Any) -> "ComPtr":
    out = ctypes.c_void_p()
    hr = device.call(index, ctypes.c_int32, [*argtypes, _PP], *args, ctypes.byref(out))
    _check(hr, what)
    return ComPtr(out.value or 0)


class Buffer:
    """GPU memory the CPU can write: vertices, indices, uniforms."""

    def __init__(self, device: "D3D11Device", size: int, usage: str) -> None:
        self.size, self.usage = size, usage
        self._device = device
        bind = {"vertex": _BIND_VERTEX, "index": _BIND_INDEX, "uniform": _BIND_CONSTANT}[usage]
        width = (max(16, size) + 15) // 16 * 16 if usage == "uniform" else max(16, size)
        desc = _BufferDesc(width, _USAGE_DEFAULT, bind, 0, 0, 0)
        self.d3d = _create(device._dev, _DEV_CREATE_BUFFER, "a buffer",
                           [ctypes.POINTER(_BufferDesc), ctypes.c_void_p], ctypes.byref(desc), None)

    def __del__(self) -> None:  # pragma: no cover - interpreter shutdown order varies
        try:
            self.d3d.release()
        except Exception:      # noqa: BLE001 - nothing to do in a finalizer
            pass

    def write(self, data: Any, offset: int = 0) -> None:
        raw = _bytes(data)
        if offset < 0 or offset + len(raw) > self.size:
            raise GpuError(f"{len(raw)} bytes at {offset} do not fit a buffer of {self.size}")
        box = None
        if self.usage != "uniform":          # a constant buffer is written whole
            box = ctypes.byref(_Box(offset, 0, 0, offset + len(raw), 1, 1))
        elif offset or len(raw) != self.size:
            current = bytearray(self.size)
            current[offset:offset + len(raw)] = raw
            raw = bytes(current)
        self._device._ctx.call(_CTX_UPDATE_SUBRESOURCE, None,
                               [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32],
                               self.d3d.addr, 0, box, raw, 0, 0)


class Texture:
    """A 2D texture, or 3D when ``depth`` > 1, with ``mip_levels`` levels."""

    def __init__(self, device: "D3D11Device", width: int, height: int, format: str,
                 usage: "frozenset[str]", depth: int = 1, mip_levels: int = 1) -> None:
        self.width, self.height, self.format, self.usage = width, height, format, usage
        self.depth, self.mip_levels = depth, mip_levels
        self.dimension = "3d" if depth > 1 else "2d"
        self._device = device
        self._rtvs: "dict[tuple[int, int], ComPtr]" = {}
        self._dsv: "ComPtr | None" = None
        self._srv: "ComPtr | None" = None
        is_depth = format in DEPTH_FORMATS
        bind = 0
        if "sampled" in usage:
            bind |= _BIND_SRV
        if "render" in usage:
            bind |= _BIND_DSV if is_depth else _BIND_RTV
        misc = 0
        if mip_levels > 1 and not is_depth:
            bind |= _BIND_SRV | _BIND_RTV            # GenerateMips draws into the levels
            misc |= _MISC_GENERATE_MIPS
        dxgi = _FORMATS[format][0]
        if depth > 1:
            desc3 = _Texture3DDesc(width, height, depth, mip_levels, dxgi, _USAGE_DEFAULT,
                                   bind, 0, misc)
            self.d3d = _create(device._dev, _DEV_CREATE_TEXTURE3D, f"a {format} 3D texture",
                               [ctypes.POINTER(_Texture3DDesc), ctypes.c_void_p],
                               ctypes.byref(desc3), None)
        else:
            desc2 = _Texture2DDesc(width, height, mip_levels, 1, dxgi, _SampleDesc(1, 0),
                                   _USAGE_DEFAULT, bind, 0, misc)
            self.d3d = _create(device._dev, _DEV_CREATE_TEXTURE2D, f"a {format} texture",
                               [ctypes.POINTER(_Texture2DDesc), ctypes.c_void_p],
                               ctypes.byref(desc2), None)

    @classmethod
    def wrap(cls, device: "D3D11Device", texture: "ComPtr", width: int, height: int,
             format: str, usage: "Iterable[str]" = ("render",)) -> "Texture":
        """A texture made elsewhere (a backend's offscreen target), used as one of ours."""
        self = cls.__new__(cls)
        self.width, self.height, self.format, self.usage = width, height, format, frozenset(usage)
        self.depth, self.mip_levels, self.dimension = 1, 1, "2d"
        self._device, self.d3d = device, texture
        self._rtvs, self._dsv, self._srv = {}, None, None
        return self

    def rtv(self, level: int = 0, slice: int = 0) -> "ComPtr":
        key = (level, slice)
        view = self._rtvs.get(key)
        if view is None:
            fmt = _FORMATS[self.format][1]
            if self.dimension == "3d":
                desc = _ViewDesc(fmt, _RTV_TEXTURE3D, level, slice, 1, 0)
            else:
                desc = _ViewDesc(fmt, _RTV_TEXTURE2D, level, 0, 0, 0)
            view = self._rtvs[key] = _create(
                self._device._dev, _DEV_CREATE_RTV, "a render target view",
                [ctypes.c_void_p, ctypes.POINTER(_ViewDesc)], self.d3d.addr, ctypes.byref(desc))
        return view

    def dsv(self) -> "ComPtr":
        if self._dsv is None:
            desc = _DepthViewDesc(_DSV_FORMAT, _DSV_TEXTURE2D, 0, 0, 0, 0)
            self._dsv = _create(self._device._dev, _DEV_CREATE_DSV, "a depth view",
                                [ctypes.c_void_p, ctypes.POINTER(_DepthViewDesc)],
                                self.d3d.addr, ctypes.byref(desc))
        return self._dsv

    def srv(self) -> "ComPtr":
        if self._srv is None:
            fmt = _FORMATS[self.format][1]
            dim = _SRV_TEXTURE3D if self.dimension == "3d" else _SRV_TEXTURE2D
            desc = _ViewDesc(fmt, dim, 0, self.mip_levels, 0, 0)
            self._srv = _create(self._device._dev, _DEV_CREATE_SRV, "a shader resource view",
                                [ctypes.c_void_p, ctypes.POINTER(_ViewDesc)],
                                self.d3d.addr, ctypes.byref(desc))
        return self._srv

    def release(self) -> None:
        for v in self._rtvs.values():
            v.release()
        self._rtvs = {}
        for attr in ("_dsv", "_srv"):
            v = getattr(self, attr)
            if v is not None:
                v.release()
                setattr(self, attr, None)
        if self.d3d:
            self.d3d.release()

    def __del__(self) -> None:  # pragma: no cover - interpreter shutdown order varies
        try:
            self.release()
        except Exception:      # noqa: BLE001 - nothing to do in a finalizer
            pass


class Sampler:
    def __init__(self, device: "D3D11Device", filter: str, address: Any,
                 mipmap_filter: str = "none") -> None:
        if filter not in ("nearest", "linear"):
            raise GpuError(f"filter {filter!r} is not nearest or linear")
        if mipmap_filter not in ("none", "nearest", "linear"):
            raise GpuError(f"mipmap_filter {mipmap_filter!r} is not none, nearest or linear")
        modes = (address,) * 3 if isinstance(address, str) else tuple(address)
        modes = (modes + (modes[-1],) * 3)[:3]
        for m in modes:
            if m not in _ADDRESS:
                raise GpuError(f"address {m!r} is not one of {', '.join(_ADDRESS)}")
        lin = filter == "linear"
        mip_lin = mipmap_filter == "linear"
        # D3D11_FILTER: min/mag linear 0x14, point 0; mip linear adds 0x1.
        code = (0x14 if lin else 0x0) | (0x1 if mip_lin else 0x0)
        desc = _SamplerDesc(code, *(_ADDRESS[m] for m in modes), 0.0, 1, 1,
                            (ctypes.c_float * 4)(0, 0, 0, 0), 0.0,
                            0.0 if mipmap_filter == "none" else 3.402823466e38)
        self.d3d = _create(device._dev, _DEV_CREATE_SAMPLER_STATE, "a sampler",
                           [ctypes.POINTER(_SamplerDesc)], ctypes.byref(desc))

    def __del__(self) -> None:  # pragma: no cover - interpreter shutdown order varies
        try:
            self.d3d.release()
        except Exception:      # noqa: BLE001 - nothing to do in a finalizer
            pass


class RenderPipeline:
    """Compiled stages, their input layout, the fixed-function states, and
    what each stage binds."""

    def __init__(self, vertex: Any, fragment: Any, vs: "ComPtr", ps: "ComPtr",
                 layout: "ComPtr | None", raster: "ComPtr", blend: "ComPtr",
                 depth: "ComPtr | None", primitive: Primitive,
                 buffers: "list[VertexBufferLayout]", targets: "list[ColorTarget]",
                 depth_stencil: "DepthStencil | None") -> None:
        self.vertex, self.fragment = vertex, fragment
        self.vs, self.ps, self.layout = vs, ps, layout
        self.raster, self.blend, self.depth = raster, blend, depth
        self.primitive, self.buffers = primitive, buffers
        self.targets, self.depth_stencil = targets, depth_stencil

    def resource(self, name_or_binding: "str | int") -> Any:
        for stage in (self.vertex, self.fragment):
            refl = stage.reflection
            found = (refl.resource(0, name_or_binding) if isinstance(name_or_binding, int)
                     else refl.by_name(name_or_binding))
            if found is not None:
                return found
        raise GpuError(f"neither stage declares {name_or_binding!r}")

    def block_size(self, name_or_binding: "str | int") -> int:
        return shaderc.block_size(self.resource(name_or_binding))

    def pack(self, name_or_binding: "str | int", values: "Mapping[str, Any]",
             size: "int | None" = None) -> bytes:
        return shaderc.pack(self.resource(name_or_binding), values, size)


class RenderPass:
    """Draws into one pass's attachments as they are encoded; :meth:`end`
    unbinds them."""

    def __init__(self, device: "D3D11Device", count: int) -> None:
        self._device = device
        self._ctx = device._ctx
        self._count = count
        self._pipeline: "RenderPipeline | None" = None
        self._bindings: "dict[int, Any]" = {}
        self._index: "tuple[Buffer, str] | None" = None
        self._vertex: "dict[int, tuple[Buffer, int]]" = {}
        self._srv_slots: "set[tuple[str, int]]" = set()

    def set_pipeline(self, pipeline: RenderPipeline) -> None:
        self._pipeline = pipeline
        c = self._ctx
        c.call(_CTX_VS_SET_SHADER, None, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32],
               pipeline.vs.addr, None, 0)
        c.call(_CTX_PS_SET_SHADER, None, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32],
               pipeline.ps.addr, None, 0)
        c.call(_CTX_IA_SET_INPUT_LAYOUT, None, [ctypes.c_void_p],
               pipeline.layout.addr if pipeline.layout is not None else None)
        c.call(_CTX_IA_SET_PRIMITIVE_TOPOLOGY, None, [ctypes.c_uint32],
               _TOPOLOGY[pipeline.primitive.topology])
        c.call(_CTX_RS_SET_STATE, None, [ctypes.c_void_p], pipeline.raster.addr)
        c.call(_CTX_OM_SET_BLEND_STATE, None,
               [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_uint32],
               pipeline.blend.addr, (ctypes.c_float * 4)(0, 0, 0, 0), 0xFFFFFFFF)
        c.call(_CTX_OM_SET_DEPTH_STENCIL_STATE, None, [ctypes.c_void_p, ctypes.c_uint32],
               pipeline.depth.addr if pipeline.depth is not None else None, 0)

    def set_vertex_buffer(self, slot: int, buffer: Buffer, offset: int = 0) -> None:
        self._vertex[slot] = (buffer, offset)

    def set_index_buffer(self, buffer: Buffer, format: str = "uint16") -> None:
        if format not in ("uint16", "uint32"):
            raise GpuError(f"index format {format!r} is not uint16 or uint32")
        self._index = (buffer, format)

    def set_bindings(self, bindings: "Mapping[int, Any]") -> None:
        self._bindings.update(bindings)

    def _bind(self) -> None:
        p = self._pipeline
        if p is None:
            raise GpuError("draw before set_pipeline")
        c = self._ctx
        for n, layout in enumerate(p.buffers):
            if n not in self._vertex:
                raise GpuError(f"the pipeline reads vertex buffer {n}, which is not set")
            buf, offset = self._vertex[n]
            c.call(_CTX_IA_SET_VERTEX_BUFFERS, None,
                   [ctypes.c_uint32, ctypes.c_uint32, _PP, ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_uint32)],
                   n, 1, ctypes.byref(ctypes.c_void_p(buf.d3d.addr)),
                   ctypes.byref(ctypes.c_uint32(layout.stride)),
                   ctypes.byref(ctypes.c_uint32(offset)))
        for stage, which in ((p.vertex, "vs"), (p.fragment, "ps")):
            for r in stage.reflection.resources:
                obj = self._bindings.get(r.binding)
                if obj is None:
                    raise GpuError(f"binding {r.binding} ({r.name or r.block}, a {r.kind}) "
                                   f"is not set")
                self._bind_one(which, r, obj)

    def _set(self, which: str, kind: str, slot: int, ptr: int) -> None:
        index = {("vs", "cb"): _CTX_VS_SET_CONSTANT_BUFFERS,
                 ("ps", "cb"): _CTX_PS_SET_CONSTANT_BUFFERS,
                 ("vs", "srv"): _CTX_VS_SET_SHADER_RESOURCES,
                 ("ps", "srv"): _CTX_PS_SET_SHADER_RESOURCES,
                 ("vs", "s"): _CTX_VS_SET_SAMPLERS, ("ps", "s"): _CTX_PS_SET_SAMPLERS}[
                     (which, kind)]
        self._ctx.call(index, None, [ctypes.c_uint32, ctypes.c_uint32, _PP], slot, 1,
                       ctypes.byref(ctypes.c_void_p(ptr)))
        if kind == "srv":
            self._srv_slots.add((which, slot))

    def _bind_one(self, which: str, r: Any, obj: Any) -> None:
        if r.kind == "uniform_buffer":
            if isinstance(obj, (bytes, bytearray)):
                if len(obj) < r.size:
                    raise GpuError(f"binding {r.binding} ({r.block}) needs {r.size} bytes; "
                                   f"{len(obj)} given")
                if len(obj) > 4096:
                    # The same limit as Metal's, so a graph runs on both.
                    raise GpuError(f"binding {r.binding} ({r.block}): {len(obj)} bytes is more "
                                   f"than a draw carries (4096); use a buffer")
                cb = self._device._dynamic_cbuffer(which, r.binding, bytes(obj))
                self._set(which, "cb", r.binding, cb.addr)
            elif isinstance(obj, Buffer) and obj.usage == "uniform":
                if obj.size < r.size:
                    raise GpuError(f"binding {r.binding} ({r.block}) needs {r.size} bytes; "
                                   f"the buffer has {obj.size}")
                self._set(which, "cb", r.binding, obj.d3d.addr)
            else:
                raise GpuError(f"binding {r.binding} ({r.block}) takes bytes or a uniform buffer")
        elif r.kind == "sampled_texture":
            if not (isinstance(obj, tuple) and len(obj) == 2 and isinstance(obj[0], Texture)
                    and isinstance(obj[1], Sampler)):
                raise GpuError(f"binding {r.binding} ({r.name}) takes (texture, sampler)")
            tex, sampler = obj
            want = "3d" if "3D" in r.type else "2d"
            if tex.dimension != want:
                raise GpuError(f"binding {r.binding} ({r.name}) is a {r.type}; "
                               f"the texture is {tex.dimension}")
            self._set(which, "srv", r.binding, tex.srv().addr)
            self._set(which, "s", r.binding, sampler.d3d.addr)
        elif r.kind == "texture":
            self._set(which, "srv", r.binding, obj.srv().addr)
        elif r.kind == "sampler":
            self._set(which, "s", r.binding, obj.d3d.addr)
        else:
            raise GpuError(f"binding {r.binding} ({r.name or r.block}) is a {r.kind}, which "
                           f"the Direct3D 11 layer does not take yet")

    def draw(self, vertex_count: int, instance_count: int = 1, first_vertex: int = 0) -> None:
        self._bind()
        if vertex_count <= 0 or instance_count <= 0:
            return
        self._ctx.call(_CTX_DRAW_INSTANCED, None,
                       [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32],
                       vertex_count, instance_count, first_vertex, 0)

    def draw_indexed(self, index_count: int, instance_count: int = 1,
                     first_index: int = 0) -> None:
        self._bind()
        if self._index is None:
            raise GpuError("draw_indexed without set_index_buffer")
        if index_count <= 0 or instance_count <= 0:
            return
        buffer, fmt = self._index
        self._ctx.call(_CTX_IA_SET_INDEX_BUFFER, None,
                       [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32],
                       buffer.d3d.addr, 57 if fmt == "uint16" else 42, 0)  # R16_UINT / R32_UINT
        self._ctx.call(_CTX_DRAW_INDEXED_INSTANCED, None,
                       [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32,
                        ctypes.c_uint32],
                       index_count, instance_count, first_index, 0, 0)

    def end(self) -> None:
        # Unbound, so the next pass may render into what this one sampled
        # and sample what it rendered.
        for which, slot in self._srv_slots:
            self._set_null_srv(which, slot)
        self._srv_slots = set()
        null = (ctypes.c_void_p * 8)()
        self._ctx.call(_CTX_OM_SET_RENDER_TARGETS, None, [ctypes.c_uint32, _PP, ctypes.c_void_p],
                       8, null, None)

    def _set_null_srv(self, which: str, slot: int) -> None:
        index = _CTX_VS_SET_SHADER_RESOURCES if which == "vs" else _CTX_PS_SET_SHADER_RESOURCES
        self._ctx.call(index, None, [ctypes.c_uint32, ctypes.c_uint32, _PP], slot, 1,
                       ctypes.byref(ctypes.c_void_p(0)))


class CommandEncoder:
    """Passes on the immediate context; submitted with :meth:`D3D11Device.submit`."""

    def __init__(self, device: "D3D11Device") -> None:
        self._device = device

    def begin_render_pass(self, color: "Iterable[ColorAttachment]",
                          depth: "DepthAttachment | None" = None) -> RenderPass:
        dev = self._device
        ctx = dev._ctx
        color = list(color)
        rtvs = (ctypes.c_void_p * 8)()
        width = height = 0
        for i, a in enumerate(color):
            if not isinstance(a.view, Texture) or "render" not in a.view.usage:
                raise GpuError(f"colour attachment {i} is not a texture made for rendering")
            if a.slice and a.view.dimension != "3d":
                raise GpuError(f"colour attachment {i}: slice {a.slice} of a 2D texture")
            if not 0 <= a.slice < a.view.depth:
                raise GpuError(f"colour attachment {i}: slice {a.slice} of {a.view.depth}")
            if not 0 <= a.level < a.view.mip_levels:
                raise GpuError(f"colour attachment {i}: level {a.level} of {a.view.mip_levels}")
            view = a.view.rtv(a.level, a.slice)
            rtvs[i] = view.addr
            if a.load == "clear":
                ctx.call(_CTX_CLEAR_RTV, None, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float)],
                         view.addr, (ctypes.c_float * 4)(*(float(c) for c in a.clear)))
            if i == 0:
                width = max(1, a.view.width >> a.level)
                height = max(1, a.view.height >> a.level)
        dsv = None
        if depth is not None:
            if depth.view.format not in DEPTH_FORMATS:
                raise GpuError("the depth attachment is not a depth texture")
            dsv = depth.view.dsv()
            if depth.load == "clear":
                ctx.call(_CTX_CLEAR_DSV, None,
                         [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_float, ctypes.c_uint8],
                         dsv.addr, _CLEAR_DEPTH, float(depth.clear), 0)
        ctx.call(_CTX_OM_SET_RENDER_TARGETS, None, [ctypes.c_uint32, _PP, ctypes.c_void_p],
                 len(color), rtvs, dsv.addr if dsv is not None else None)
        vp = _Viewport(0.0, 0.0, float(width), float(height), 0.0, 1.0)
        ctx.call(_CTX_RS_SET_VIEWPORTS, None, [ctypes.c_uint32, ctypes.POINTER(_Viewport)],
                 1, ctypes.byref(vp))
        return RenderPass(dev, len(color))


class D3D11Device:
    """The GPU device on Direct3D 11. ``device``: an ``ID3D11Device`` to use
    (a backend's, so its textures can be shared with Direct2D) as an integer
    COM pointer; otherwise one of its own."""

    backend = "d3d11"
    target = "hlsl"

    def __init__(self, device: "int | None" = None) -> None:
        if not HAVE_D3D11:
            raise GpuError("Direct3D 11 is not available")
        self._owns = device is None
        self._dev = ComPtr(device) if device else native.create_d3d11_device()
        out = ctypes.c_void_p()
        self._dev.call(_DEV_GET_IMMEDIATE_CONTEXT, None, [_PP], ctypes.byref(out))
        self._ctx = ComPtr(out.value or 0)
        self._cbuffers: "dict[tuple[str, int, int], ComPtr]" = {}
        self._states: "dict[Any, ComPtr]" = {}
        self.name = "Direct3D 11"

    @property
    def capabilities(self) -> "frozenset[str]":
        return frozenset({"texture3d", "multiple_outputs"})

    def close(self) -> None:
        for c in (*self._cbuffers.values(), *self._states.values()):
            c.release()
        self._cbuffers, self._states = {}, {}
        if self._ctx:
            self._ctx.release()
        if self._owns and self._dev:
            self._dev.release()

    # --- objects ---------------------------------------------------------------

    def create_buffer(self, data: Any = None, usage: str = "vertex",
                      size: "int | None" = None) -> Buffer:
        if usage not in ("vertex", "index", "uniform", "storage"):
            raise GpuError(f"buffer usage {usage!r} is not vertex, index, uniform or storage")
        if usage == "storage":
            raise GpuError("this device has no storage buffers (not done on Direct3D 11 yet)")
        raw = None if data is None else _bytes(data)
        length = size if size is not None else (len(raw) if raw is not None else 0)
        if length <= 0:
            raise GpuError("a buffer needs data or a size")
        buf = Buffer(self, length, usage)
        if raw:
            buf.write(raw)
        return buf

    def create_texture(self, width: int, height: int, format: str = "rgba8unorm",
                       usage: "Iterable[str]" = ("sampled",), data: Any = None, *,
                       depth: int = 1, mip_levels: "int | str" = 1) -> Texture:
        if format not in _FORMATS:
            raise GpuError(f"texture format {format!r} is not one of {', '.join(_FORMATS)}")
        usage = frozenset(usage)
        unknown = usage - {"sampled", "render", "storage"}
        if unknown:
            raise GpuError(f"texture usage {', '.join(sorted(unknown))} unknown")
        if "storage" in usage:
            raise GpuError("storage textures are not done on Direct3D 11 yet")
        if width <= 0 or height <= 0 or depth <= 0:
            raise GpuError(f"a texture of {width}x{height}x{depth}")
        if depth > 1 and format in DEPTH_FORMATS:
            raise GpuError("a depth texture cannot be 3D")
        full = max(int(width), int(height), int(depth)).bit_length()
        levels = full if mip_levels == "full" else int(mip_levels)
        if not 1 <= levels <= full:
            raise GpuError(f"{mip_levels!r} mip levels for {width}x{height}x{depth} "
                           f"(1..{full})")
        tex = Texture(self, int(width), int(height), format, usage, int(depth), levels)
        if data is not None:
            self.write_texture(tex, data)
        return tex

    def create_sampler(self, filter: str = "linear", address: Any = "clamp-to-edge",
                       mipmap_filter: str = "none") -> Sampler:
        return Sampler(self, filter, address, mipmap_filter)

    def create_render_pipeline(self, source: str, *, vertex_defines: Any = None,
                               fragment_defines: Any = None,
                               fragment_source: "str | None" = None,
                               buffers: "Iterable[VertexBufferLayout]" = (),
                               targets: "Iterable[ColorTarget]" = (ColorTarget("rgba8unorm"),),
                               primitive: Primitive = Primitive(),
                               depth_stencil: "DepthStencil | None" = None,
                               name: str = "shader") -> RenderPipeline:
        buffers, targets = list(buffers), list(targets)
        validate_pipeline(buffers, targets, primitive, depth_stencil)
        try:
            vs = shaderc.compile_stage(source, "vertex", vertex_defines, (self.target,), name)
            fs = shaderc.compile_stage(fragment_source if fragment_source is not None else source,
                                       "fragment", fragment_defines, (self.target,), name)
        except shaderc.ShaderError as e:
            raise GpuError(str(e)) from e
        for stage in (vs, fs):
            lacking = shaderc.needs(stage.reflection) - self.capabilities
            if lacking:
                raise GpuError(f"{name}: {stage.stage} stage needs {', '.join(sorted(lacking))}, "
                               f"which the Direct3D 11 layer does not take yet")
            problems = [p for p in shaderc.unsupported(stage, self.target)]
            if problems:
                raise GpuError(f"{name}: " + "; ".join(problems))
        validate_interface(vs.reflection, fs.reflection, buffers, targets)
        vcode = self._bytecode(vs, "vs_5_0", name)
        pcode = self._bytecode(fs, "ps_5_0", name)
        vsh = _create(self._dev, _DEV_CREATE_VERTEX_SHADER, f"{name}'s vertex shader",
                      [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p], vcode, len(vcode), None)
        psh = _create(self._dev, _DEV_CREATE_PIXEL_SHADER, f"{name}'s pixel shader",
                      [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p], pcode, len(pcode), None)
        layout = None
        elements = [(slot, b, a) for slot, b in enumerate(buffers) for a in b.attributes]
        if elements:
            arr = (_InputElementDesc * len(elements))()
            for i, (slot, b, a) in enumerate(elements):
                inst = b.step_mode == "instance"
                arr[i] = _InputElementDesc(b"TEXCOORD", a.location, _VERTEX_DXGI[a.format], slot,
                                           a.offset, 1 if inst else 0, 1 if inst else 0)
            layout = _create(self._dev, _DEV_CREATE_INPUT_LAYOUT, f"{name}'s input layout",
                             [ctypes.POINTER(_InputElementDesc), ctypes.c_uint32, ctypes.c_char_p,
                              ctypes.c_size_t], arr, len(elements), vcode, len(vcode))
        raster = self._state(("raster", primitive.cull_mode, primitive.front_face))
        blend = self._state(("blend", tuple(t.blend for t in targets)))
        depth = (self._state(("depth", depth_stencil.depth_compare, depth_stencil.depth_write))
                 if depth_stencil is not None else None)
        return RenderPipeline(vs, fs, vsh, psh, layout, raster, blend, depth, primitive,
                              buffers, targets, depth_stencil)

    def _bytecode(self, compiled: Any, profile: str, name: str) -> bytes:
        code, err = compile_cached(compiled.sources[self.target], compiled.entry[self.target],
                                   profile)
        if code is None:
            raise GpuError(f"{name} ({compiled.stage}): the HLSL compiler refused the "
                           f"translated source: {err}")
        return code

    def _state(self, key: Any) -> "ComPtr":
        """Rasterizer, blend and depth states, made once per description."""
        state = self._states.get(key)
        if state is not None:
            return state
        kind = key[0]
        if kind == "raster":
            _, cull, front = key
            desc = _RasterizerDesc(3, _CULL[cull], front == "ccw", 0, 0.0, 0.0, True, False,
                                   False, False)
            state = _create(self._dev, _DEV_CREATE_RASTERIZER_STATE, "a rasterizer state",
                            [ctypes.POINTER(_RasterizerDesc)], ctypes.byref(desc))
        elif kind == "blend":
            desc = _BlendDesc(False, True)
            for i, b in enumerate(key[1][:8]):
                rt = desc.RenderTarget[i]
                rt.RenderTargetWriteMask = 0xF
                if b is not None:
                    rt.BlendEnable = True
                    rt.BlendOp, rt.SrcBlend, rt.DestBlend = (
                        _BLEND_OP[b.color.operation], _BLEND[b.color.src_factor],
                        _BLEND[b.color.dst_factor])
                    rt.BlendOpAlpha, rt.SrcBlendAlpha, rt.DestBlendAlpha = (
                        _BLEND_OP[b.alpha.operation], _BLEND_ALPHA[b.alpha.src_factor],
                        _BLEND_ALPHA[b.alpha.dst_factor])
            state = _create(self._dev, _DEV_CREATE_BLEND_STATE, "a blend state",
                            [ctypes.POINTER(_BlendDesc)], ctypes.byref(desc))
        else:
            _, compare, write = key
            keep = _StencilOpDesc(1, 1, 1, 8)
            desc = _DepthStencilDesc(True, 1 if write else 0, _COMPARE[compare], False, 0xFF,
                                     0xFF, keep, keep)
            state = _create(self._dev, _DEV_CREATE_DEPTH_STENCIL_STATE, "a depth state",
                            [ctypes.POINTER(_DepthStencilDesc)], ctypes.byref(desc))
        self._states[key] = state
        return state

    def _dynamic_cbuffer(self, which: str, binding: int, data: bytes) -> "ComPtr":
        """The constant buffer for one stage's binding, written with ``data``
        (mapped with discard: each draw gets its own bytes)."""
        size = (max(16, len(data)) + 15) // 16 * 16
        key = (which, binding, size)
        cb = self._cbuffers.get(key)
        if cb is None:
            desc = _BufferDesc(size, _USAGE_DYNAMIC, _BIND_CONSTANT, _CPU_WRITE, 0, 0)
            cb = self._cbuffers[key] = _create(
                self._dev, _DEV_CREATE_BUFFER, "a constant buffer",
                [ctypes.POINTER(_BufferDesc), ctypes.c_void_p], ctypes.byref(desc), None)
        mapped = _Mapped()
        hr = self._ctx.call(_CTX_MAP, ctypes.c_int32,
                            [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                             ctypes.POINTER(_Mapped)],
                            cb.addr, 0, _MAP_WRITE_DISCARD, 0, ctypes.byref(mapped))
        _check(hr, "a constant buffer's map")
        ctypes.memmove(mapped.pData, data, len(data))
        self._ctx.call(_CTX_UNMAP, None, [ctypes.c_void_p, ctypes.c_uint32], cb.addr, 0)
        return cb

    # --- commands --------------------------------------------------------------

    def create_command_encoder(self) -> CommandEncoder:
        return CommandEncoder(self)

    def submit(self, encoder: CommandEncoder, wait: bool = False) -> None:
        self._ctx.call(_CTX_FLUSH, None, [])
        if wait:
            self.wait()

    def wait(self) -> None:
        """Block until the GPU has done everything sent so far."""
        query = _create(self._dev, _DEV_CREATE_QUERY, "an event query",
                        [ctypes.POINTER(_QueryDesc)], ctypes.byref(_QueryDesc(0, 0)))
        try:
            self._ctx.call(_CTX_END, None, [ctypes.c_void_p], query.addr)
            done = wintypes.BOOL(0)
            while True:
                hr = self._ctx.call(_CTX_GET_DATA, ctypes.c_int32,
                                    [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                     ctypes.c_uint32],
                                    query.addr, ctypes.byref(done), ctypes.sizeof(done), 0)
                if hr == 0 and done.value:
                    return
                if hr < 0:
                    return
        finally:
            query.release()

    @staticmethod
    def _level_size(texture: Texture, level: int) -> "tuple[int, int, int]":
        if not 0 <= level < texture.mip_levels:
            raise GpuError(f"level {level} of a texture with {texture.mip_levels}")
        return (max(1, texture.width >> level), max(1, texture.height >> level),
                max(1, texture.depth >> level))

    def write_texture(self, texture: Texture, data: Any, level: int = 0) -> None:
        bpp = TEXTURE_FORMATS[texture.format]
        w, h, d = self._level_size(texture, level)
        raw = _bytes(data)
        want = w * h * d * bpp
        if len(raw) != want:
            raise GpuError(f"{len(raw)} bytes for level {level} ({w}x{h}x{d}) of a "
                           f"{texture.format} texture, which takes {want}")
        self._ctx.call(_CTX_UPDATE_SUBRESOURCE, None,
                       [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_char_p,
                        ctypes.c_uint32, ctypes.c_uint32],
                       texture.d3d.addr, level, None, raw, w * bpp, w * h * bpp)

    def generate_mipmaps(self, texture: Texture) -> None:
        if texture.mip_levels < 2:
            return
        self._ctx.call(_CTX_GENERATE_MIPS, None, [ctypes.c_void_p], texture.srv().addr)

    def read_texture(self, texture: Texture, level: int = 0, slice: int = 0) -> bytes:
        bpp = TEXTURE_FORMATS[texture.format]
        w, h, d = self._level_size(texture, level)
        if not 0 <= slice < d:
            raise GpuError(f"slice {slice} of {d}")
        dxgi = _FORMATS[texture.format][0]
        # A copy keeps the resource's kind: a 3D texture's slice goes to a 3D
        # staging texture one slice deep (into a 2D one nothing is copied).
        if texture.dimension == "3d":
            desc3 = _Texture3DDesc(w, h, 1, 1, dxgi, _USAGE_STAGING, 0, _CPU_READ, 0)
            staging = _create(self._dev, _DEV_CREATE_TEXTURE3D, "a staging texture",
                              [ctypes.POINTER(_Texture3DDesc), ctypes.c_void_p],
                              ctypes.byref(desc3), None)
        else:
            desc = _Texture2DDesc(w, h, 1, 1, dxgi, _SampleDesc(1, 0), _USAGE_STAGING, 0,
                                  _CPU_READ, 0)
            staging = _create(self._dev, _DEV_CREATE_TEXTURE2D, "a staging texture",
                              [ctypes.POINTER(_Texture2DDesc), ctypes.c_void_p],
                              ctypes.byref(desc), None)
        try:
            box = _Box(0, 0, slice, w, h, slice + 1)
            self._ctx.call(_CTX_COPY_SUBRESOURCE_REGION, None,
                           [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                            ctypes.POINTER(_Box)],
                           staging.addr, 0, 0, 0, 0, texture.d3d.addr, level, ctypes.byref(box))
            mapped = _Mapped()
            hr = self._ctx.call(_CTX_MAP, ctypes.c_int32,
                                [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.POINTER(_Mapped)],
                                staging.addr, 0, _MAP_READ, 0, ctypes.byref(mapped))
            _check(hr, "a staging texture's map")
            row = w * bpp
            out = b"".join(ctypes.string_at(mapped.pData + y * mapped.RowPitch, row)
                           for y in range(h))
            self._ctx.call(_CTX_UNMAP, None, [ctypes.c_void_p, ctypes.c_uint32], staging.addr, 0)
            return out
        finally:
            staging.release()
