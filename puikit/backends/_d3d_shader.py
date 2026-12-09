"""GPU renderer for the :class:`~puikit.background.Shader` background kind on
Windows — the twin of macOS's ``_metal.py``, using Direct3D 11 + HLSL.

Like the Metal path it is deliberately minimal: the vertex stage
(:data:`HLSL_PRELUDE`) covers the viewport with one triangle from ``SV_VertexID``,
so a pass is a single three-vertex ``Draw`` and all the work is the app's
fragment (pixel) function. The only per-frame CPU cost is writing the small
constant buffers. A geometry pass (``Pass.vertex``, @preview) brings its own
vertex shader instead and draws instanced with no vertex buffer, under a blend
state, a depth buffer and a topology of its own, which are put back after it
(``points`` as quads: Direct3D 11 has no point size; docs/backgrounds.md 3.7).

Two design points differ from Metal, both forced by the platform:

* **Shader language.** Metal Shading Language is not HLSL, so a scene's ``source``
  (MSL) cannot be compiled here. The app supplies an HLSL translation of the same
  scene as ``Shader.source_hlsl`` and this module compiles *that* — the one place
  a background is genuinely backend-specific (see :data:`HLSL_PRELUDE`).
* **Compositing.** macOS gives the shader its own ``CAMetalLayer`` behind a
  transparent view, so it can advance without repainting the UI. This backend
  instead renders the shader into an offscreen texture that the Direct2D device
  context wraps as a bitmap and draws as the frame's backdrop (see
  ``WindowsBackend._render_shader_backdrop``). The texture is created on the
  backend's own D3D device precisely so D2D can wrap it with no copy. The cost is
  that the shader advances *inside* the UI render pass, like the segment kind —
  the Windows backend repaints per frame either way — rather than on an
  independent layer; the per-pixel GPU cost, the reason the kind exists, is
  unchanged.

Because it can render to an offscreen texture and read it back, the whole path is
testable with no window (see ``tests/test_d3d_shader.py``).

Import is guarded: a machine without ``d3dcompiler_47`` leaves
:data:`HAVE_D3D_SHADER` false and the backend reports the ``background_shader``
capability unsupported, so the app falls back to a segment background or a solid.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

from . import _bg_graph
from . import _win32_native as native
from ._bg_textures import TextureLoad
from ._frame_gate import FrameGate
from ._pass_times import PassTimes
from ._frame_stats import (_GETDATA_DONOTFLUSH, _IDX_CTX_END, _IDX_CTX_GET_DATA,
                           _IDX_DEV_CREATE_QUERY, GpuTimer, _QueryDesc)
from ._win32_native import ComPtr, hresult_ok
from ..background import shader_cache_dir

try:
    _d3dcompiler = ctypes.WinDLL("d3dcompiler_47")
    _d3dcompiler.D3DCompile.restype = ctypes.c_int32
    _d3dcompiler.D3DCompile.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p,  # src, size, name
        ctypes.c_void_p, ctypes.c_void_p,                   # defines, include
        ctypes.c_char_p, ctypes.c_char_p,                   # entry, target
        ctypes.c_uint32, ctypes.c_uint32,                   # flags1, flags2
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),  # code, errors
    ]
    HAVE_D3D_SHADER = True
except (OSError, AttributeError):  # pragma: no cover - depends on the OS install
    _d3dcompiler = None
    HAVE_D3D_SHADER = False

#: Prepended to every :class:`~puikit.background.Shader`'s ``source_hlsl``. The
#: HLSL analogue of ``puikit.background.SHADER_PRELUDE``: it fixes the uniform
#: layout (a ``cbuffer`` at ``b0``) and a vertex stage covering the viewport with a
#: single triangle, so the app writes only the fragment function
#: ``puikit_bg_fragment``. The cbuffer field order matches ``BackgroundUniforms`` in
#: the Metal prelude *and* :data:`UNIFORM_BYTES` here — change one, change all
#: three. Under HLSL packing ``resolution``/``time``/``opacity`` fill the first
#: 16-byte register, then ``ink`` and ``backdrop`` take one register each.
HLSL_PRELUDE = """\
cbuffer BackgroundUniforms : register(b0) {
    float2 resolution;   // drawable size in pixels
    float  time;         // seconds since the background was set, scaled by speed
    float  opacity;      // the descriptor's opacity, 0..1
    float4 ink;          // theme foreground, rgba 0..1
    float4 backdrop;     // theme background, rgba 0..1
    float  seed;         // see puikit.background.SHADER_PRELUDE
    float  seed_prev;
    float  seed_mix;
    float  pixel_scale;  // render pixels per point
};

cbuffer PassUniforms : register(b1) {
    float4 pass_params;      // see puikit.background.Pass
    float4 pass_target;      // the output's width, height, depth, slice written
    float4 pass_inputs[8];   // each input's width, height, depth, 0
};

struct PuikitBgVSOut { float4 pos : SV_Position; };

PuikitBgVSOut puikit_bg_vertex(uint vid : SV_VertexID) {
    PuikitBgVSOut o;
    float2 p = float2((vid << 1) & 2, vid & 2) * 2.0 - 1.0;
    o.pos = float4(p, 0.0, 1.0);
    return o;
}
"""

#: The pixel-shader entry point a single-pass :class:`Shader`'s ``source_hlsl``
#: must define, mirroring ``puikit.background.SHADER_ENTRY``. Its HLSL signature
#: is::
#:
#:     float4 puikit_bg_fragment(float4 pos : SV_Position) : SV_Target
#:
#: (the uniforms come from the ``BackgroundUniforms`` cbuffer, not a parameter).
#: Every :class:`~puikit.background.Pass` entry has the same signature.
SHADER_ENTRY = "puikit_bg_fragment"

#: Constant-buffer size in bytes: 15 floats (see :data:`HLSL_PRELUDE`; the seed
#: trio takes a register of its own), rounded up to the multiple of 16
#: ``CreateBuffer`` requires.
UNIFORM_BYTES = 64

#: Render-target / texture pixel format. BGRA8 matches what the Direct2D device
#: context uses for its bitmaps, so the offscreen texture can be wrapped as a D2D
#: bitmap with no format conversion (and the readback path returns BGRA bytes).
PIXEL_FORMAT = native.DXGI_FORMAT_B8G8R8A8_UNORM

#: ``Target.format`` as DXGI formats.
TARGET_FORMATS = {"rgba16f": 10, "rgba8": 28}   # R16G16B16A16_FLOAT, R8G8B8A8_UNORM
_TEX_FORMAT = 28             # DXGI_FORMAT_R8G8B8A8_UNORM
_TEX_FORMAT_SRGB = 29        # DXGI_FORMAT_R8G8B8A8_UNORM_SRGB

# --- D3D11 vtable indices (verified live via the offscreen readback test) ------
# ID3D11Device (IUnknown[0-2], then):
_IDX_DEV_CREATE_BUFFER = 3
_IDX_DEV_CREATE_TEXTURE2D = 5
_IDX_DEV_CREATE_TEXTURE3D = 6
_IDX_DEV_CREATE_SHADER_RESOURCE_VIEW = 7
_IDX_DEV_CREATE_RENDER_TARGET_VIEW = 9
_IDX_DEV_CREATE_DEPTH_STENCIL_VIEW = 10
_IDX_DEV_CREATE_VERTEX_SHADER = 12
_IDX_DEV_CREATE_PIXEL_SHADER = 15
_IDX_DEV_CREATE_BLEND_STATE = 20
_IDX_DEV_CREATE_DEPTH_STENCIL_STATE = 21
_IDX_DEV_CREATE_RASTERIZER_STATE = 22
_IDX_DEV_CREATE_SAMPLER_STATE = 23
_IDX_DEV_GET_IMMEDIATE_CONTEXT = 40
# ID3D11DeviceContext (ID3D11DeviceChild[0-6], then):
_IDX_CTX_VS_SET_CONSTANT_BUFFERS = 7
_IDX_CTX_PS_SET_SHADER_RESOURCES = 8
_IDX_CTX_PS_SET_SHADER = 9
_IDX_CTX_PS_SET_SAMPLERS = 10
_IDX_CTX_VS_SET_SHADER = 11
_IDX_CTX_DRAW = 13
_IDX_CTX_MAP = 14
_IDX_CTX_UNMAP = 15
_IDX_CTX_PS_SET_CONSTANT_BUFFERS = 16
_IDX_CTX_IA_SET_INPUT_LAYOUT = 17
_IDX_CTX_DRAW_INSTANCED = 21
_IDX_CTX_IA_SET_PRIMITIVE_TOPOLOGY = 24
_IDX_CTX_VS_SET_SHADER_RESOURCES = 25
_IDX_CTX_VS_SET_SAMPLERS = 26
_IDX_CTX_OM_SET_RENDER_TARGETS = 33
_IDX_CTX_OM_SET_BLEND_STATE = 35
_IDX_CTX_OM_SET_DEPTH_STENCIL_STATE = 36
_IDX_CTX_RS_SET_STATE = 43
_IDX_CTX_RS_SET_VIEWPORTS = 44
_IDX_CTX_COPY_RESOURCE = 47
_IDX_CTX_UPDATE_SUBRESOURCE = 48
_IDX_CTX_CLEAR_RENDER_TARGET_VIEW = 50
_IDX_CTX_CLEAR_DEPTH_STENCIL_VIEW = 53
_IDX_CTX_GENERATE_MIPS = 54
# ID3DBlob (IUnknown[0-2], then):
_IDX_BLOB_GET_BUFFER_POINTER = 3
_IDX_BLOB_GET_BUFFER_SIZE = 4

# D3D11 enums / flags.
_USAGE_DEFAULT = 0
_USAGE_STAGING = 3
_BIND_RENDER_TARGET = 0x20
_BIND_SHADER_RESOURCE = 0x8
_BIND_CONSTANT_BUFFER = 0x4
_CPU_ACCESS_READ = 0x20000
_MAP_READ = 1
_TRIANGLELIST = 4
_FILL_SOLID = 3
_CULL_NONE = 1
_RESOURCE_MISC_GENERATE_MIPS = 0x1
_FILTER_MIN_MAG_MIP_LINEAR = 0x15
_ADDRESS = {"repeat": 1, "clamp": 3}   # D3D11_TEXTURE_ADDRESS_WRAP / _CLAMP
_COMPARISON_NEVER = 1
_FLOAT32_MAX = 3.402823466e38
_RTV_DIMENSION_TEXTURE3D = 8
_BIND_DEPTH_STENCIL = 0x40
_DEPTH_FORMAT = 40           # DXGI_FORMAT_D32_FLOAT, beside a target with Target.depth
_CLEAR_DEPTH = 1
_COMPARISON_LESS = 2
_COMPARISON_ALWAYS = 8
_STENCIL_OP_KEEP = 1

#: ``Pass.primitive`` as D3D11_PRIMITIVE_TOPOLOGY. ``points`` is drawn as a
#: triangle list: Direct3D 11 rasterises a point as one pixel, so the
#: translation's vertex stage makes each a quad of six vertices.
_POINTLIST = 1
_TOPOLOGIES = {"points": _TRIANGLELIST, "lines": 2, "line_strip": 3,
               "triangles": _TRIANGLELIST, "triangle_strip": 5}

#: ``Pass.blend`` as (rgb op, rgb source, rgb destination, alpha op, alpha
#: source, alpha destination): D3D11_BLEND_OP Add 1 / Max 5, D3D11_BLEND Zero 1
#: / One 2 / InvSrcAlpha 6 (see _metal.BLENDS).
_BLENDS = {
    "over": (1, 2, 6, 1, 1, 2),
    "add": (1, 2, 2, 1, 1, 2),
    "max": (5, 2, 2, 5, 2, 2),
    "add_max": (1, 2, 2, 5, 2, 2),
}


class _D3D11_BUFFER_DESC(ctypes.Structure):
    _fields_ = [
        ("ByteWidth", ctypes.c_uint32),
        ("Usage", ctypes.c_uint32),
        ("BindFlags", ctypes.c_uint32),
        ("CPUAccessFlags", ctypes.c_uint32),
        ("MiscFlags", ctypes.c_uint32),
        ("StructureByteStride", ctypes.c_uint32),
    ]


class _D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint32),
        ("Height", ctypes.c_uint32),
        ("MipLevels", ctypes.c_uint32),
        ("ArraySize", ctypes.c_uint32),
        ("Format", ctypes.c_uint32),
        ("SampleDesc", native.DXGI_SAMPLE_DESC),
        ("Usage", ctypes.c_uint32),
        ("BindFlags", ctypes.c_uint32),
        ("CPUAccessFlags", ctypes.c_uint32),
        ("MiscFlags", ctypes.c_uint32),
    ]


class _D3D11_RASTERIZER_DESC(ctypes.Structure):
    _fields_ = [
        ("FillMode", ctypes.c_int32),
        ("CullMode", ctypes.c_int32),
        ("FrontCounterClockwise", wintypes.BOOL),
        ("DepthBias", ctypes.c_int32),
        ("DepthBiasClamp", ctypes.c_float),
        ("SlopeScaledDepthBias", ctypes.c_float),
        ("DepthClipEnable", wintypes.BOOL),
        ("ScissorEnable", wintypes.BOOL),
        ("MultisampleEnable", wintypes.BOOL),
        ("AntialiasedLineEnable", wintypes.BOOL),
    ]


class _D3D11_VIEWPORT(ctypes.Structure):
    _fields_ = [
        ("TopLeftX", ctypes.c_float),
        ("TopLeftY", ctypes.c_float),
        ("Width", ctypes.c_float),
        ("Height", ctypes.c_float),
        ("MinDepth", ctypes.c_float),
        ("MaxDepth", ctypes.c_float),
    ]


class _D3D11_TEXTURE3D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint32),
        ("Height", ctypes.c_uint32),
        ("Depth", ctypes.c_uint32),
        ("MipLevels", ctypes.c_uint32),
        ("Format", ctypes.c_uint32),
        ("Usage", ctypes.c_uint32),
        ("BindFlags", ctypes.c_uint32),
        ("CPUAccessFlags", ctypes.c_uint32),
        ("MiscFlags", ctypes.c_uint32),
    ]


class _D3D11_TEX3D_RTV_DESC(ctypes.Structure):
    """D3D11_RENDER_TARGET_VIEW_DESC with its union as the Texture3D member —
    the largest member is three UINTs, so the layout is exact."""
    _fields_ = [
        ("Format", ctypes.c_uint32),
        ("ViewDimension", ctypes.c_uint32),
        ("MipSlice", ctypes.c_uint32),
        ("FirstWSlice", ctypes.c_uint32),
        ("WSize", ctypes.c_uint32),
    ]


class _D3D11_SAMPLER_DESC(ctypes.Structure):
    _fields_ = [
        ("Filter", ctypes.c_uint32),
        ("AddressU", ctypes.c_uint32),
        ("AddressV", ctypes.c_uint32),
        ("AddressW", ctypes.c_uint32),
        ("MipLODBias", ctypes.c_float),
        ("MaxAnisotropy", ctypes.c_uint32),
        ("ComparisonFunc", ctypes.c_uint32),
        ("BorderColor", ctypes.c_float * 4),
        ("MinLOD", ctypes.c_float),
        ("MaxLOD", ctypes.c_float),
    ]


class _D3D11_RENDER_TARGET_BLEND_DESC(ctypes.Structure):
    _fields_ = [
        ("BlendEnable", wintypes.BOOL),
        ("SrcBlend", ctypes.c_uint32),
        ("DestBlend", ctypes.c_uint32),
        ("BlendOp", ctypes.c_uint32),
        ("SrcBlendAlpha", ctypes.c_uint32),
        ("DestBlendAlpha", ctypes.c_uint32),
        ("BlendOpAlpha", ctypes.c_uint32),
        ("RenderTargetWriteMask", ctypes.c_uint8),
    ]


class _D3D11_BLEND_DESC(ctypes.Structure):
    _fields_ = [
        ("AlphaToCoverageEnable", wintypes.BOOL),
        ("IndependentBlendEnable", wintypes.BOOL),
        ("RenderTarget", _D3D11_RENDER_TARGET_BLEND_DESC * 8),
    ]


class _D3D11_DEPTH_STENCILOP_DESC(ctypes.Structure):
    _fields_ = [
        ("StencilFailOp", ctypes.c_uint32),
        ("StencilDepthFailOp", ctypes.c_uint32),
        ("StencilPassOp", ctypes.c_uint32),
        ("StencilFunc", ctypes.c_uint32),
    ]


class _D3D11_DEPTH_STENCIL_DESC(ctypes.Structure):
    _fields_ = [
        ("DepthEnable", wintypes.BOOL),
        ("DepthWriteMask", ctypes.c_uint32),
        ("DepthFunc", ctypes.c_uint32),
        ("StencilEnable", wintypes.BOOL),
        ("StencilReadMask", ctypes.c_uint8),
        ("StencilWriteMask", ctypes.c_uint8),
        ("FrontFace", _D3D11_DEPTH_STENCILOP_DESC),
        ("BackFace", _D3D11_DEPTH_STENCILOP_DESC),
    ]


class _D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", ctypes.c_uint32),
        ("DepthPitch", ctypes.c_uint32),
    ]


def _rgba(color: "tuple[int, int, int] | None", default: float = 0.0
          ) -> "tuple[float, float, float, float]":
    """A 0..255 RGB triple as 0..1 RGBA, or an opaque ``default`` grey if ``None``."""
    if color is None:
        return (default, default, default, 1.0)
    return (color[0] / 255.0, color[1] / 255.0, color[2] / 255.0, 1.0)


def _compile(source: str, entry: str, target: str) -> "tuple[bytes | None, str]":
    """Compile HLSL ``source`` and return ``(bytecode, error)``; on success the
    error string is empty, on failure the bytecode is ``None``."""
    src = source.encode("utf-8")
    code = ctypes.c_void_p()
    errors = ctypes.c_void_p()
    hr = _d3dcompiler.D3DCompile(
        src, len(src), b"puikit_bg", None, None,
        entry.encode("ascii"), target.encode("ascii"), 0, 0,
        ctypes.byref(code), ctypes.byref(errors),
    )
    if not hresult_ok(hr):
        msg = ""
        if errors.value:
            blob = ComPtr(errors.value)
            ptr = blob.call(_IDX_BLOB_GET_BUFFER_POINTER, ctypes.c_void_p, [])
            size = blob.call(_IDX_BLOB_GET_BUFFER_SIZE, ctypes.c_size_t, [])
            if ptr and size:
                msg = ctypes.string_at(ptr, size).decode("utf-8", "replace").strip()
            blob.release()
        return None, msg or f"D3DCompile failed: 0x{hr & 0xFFFFFFFF:08x}"
    blob = ComPtr(code.value or 0)
    ptr = blob.call(_IDX_BLOB_GET_BUFFER_POINTER, ctypes.c_void_p, [])
    size = blob.call(_IDX_BLOB_GET_BUFFER_SIZE, ctypes.c_size_t, [])
    data = ctypes.string_at(ptr, size)
    blob.release()
    return data, ""


#: Bumped when what a cache entry holds, or how its key is made, changes.
_SHADER_CACHE_VERSION = "1"

#: Entries the on-disk cache keeps before it drops its oldest.
_SHADER_CACHE_MAX = 512

#: Compiled bytecode by cache key, for this process (see compile_cached).
_compiled: "dict[str, bytes]" = {}
_compiled_lock = threading.Lock()


def _cache_key(source: str, entry: str, target: str) -> str:
    h = hashlib.sha256()
    for part in (_SHADER_CACHE_VERSION, "d3dcompiler_47", target, entry):
        h.update(part.encode("utf-8") + b"\0")
    h.update(source.encode("utf-8"))
    return h.hexdigest()


def cached_bytecode(source: str, entry: str, target: str) -> "bytes | None":
    """``source``'s ``entry`` compiled for ``target`` if this process or an
    earlier run already compiled it, else None — never compiles."""
    key = _cache_key(source, entry, target)
    with _compiled_lock:
        code = _compiled.get(key)
    if code is not None:
        return code
    folder = shader_cache_dir()
    if folder is None:
        return None
    try:
        code = (folder / f"{key}.cso").read_bytes()
    except OSError:
        return None
    if not code:
        return None
    with _compiled_lock:
        _compiled[key] = code
    return code


def compile_cached(source: str, entry: str, target: str) -> "tuple[bytes | None, str]":
    """:func:`_compile` behind the cache: the bytecode an earlier compile of the
    same source, entry and target produced, or a fresh compile that is then kept
    in memory and on disk. Safe to call from any thread — D3DCompile is, and the
    process cache is locked.

    fxc inlines every call, so a ray-marched scene takes it seconds — twelve for
    XeFM's Crystal on the VM it was measured in — every time the background is
    set, launch after launch. Kept, it is a file read."""
    code = cached_bytecode(source, entry, target)
    if code is not None:
        return code, ""
    code, err = _compile(source, entry, target)
    if code is None:
        return None, err
    key = _cache_key(source, entry, target)
    with _compiled_lock:
        _compiled[key] = code
    folder = shader_cache_dir()
    if folder is not None:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            tmp = folder / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
            tmp.write_bytes(code)
            os.replace(tmp, folder / f"{key}.cso")
            _prune_cache(folder)
        except OSError:
            pass                         # a cache that cannot be written is only slower
    return code, ""


def _prune_cache(folder: Path) -> None:
    entries = list(folder.glob("*.cso"))
    if len(entries) <= _SHADER_CACHE_MAX:
        return
    entries.sort(key=lambda p: p.stat().st_mtime)
    for old in entries[: len(entries) - _SHADER_CACHE_MAX * 3 // 4]:
        try:
            old.unlink()
        except OSError:
            pass


def _compile_all(jobs: list) -> "list[tuple[bytes | None, str]]":
    """compile_cached over ``jobs`` ((source, entry, target) each), in parallel:
    D3DCompile runs with the GIL released, and a scene's entries are independent."""
    if len(jobs) == 1:
        return [compile_cached(*jobs[0])]
    with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
        return list(pool.map(lambda job: compile_cached(*job), jobs))


def _release_target(entry: tuple) -> None:
    """Release a target's (texture, rtv, srv, extent, depth texture, dsv)."""
    for obj in (*entry[:3], *entry[4:]):
        if obj is not None:
            obj.release()


class D3DShaderBackground:
    """Compiles one HLSL shader and draws it into an offscreen texture.

    Holds the D3D11 device, its immediate context, the compiled vertex/pixel
    shaders and the constant buffer. ``set_shader`` is the only expensive call (it
    invokes the HLSL compiler) and is made once per background change, not per
    frame; ``render`` is then a buffer write and a three-vertex draw.

    ``device`` is the backend's existing ``ID3D11Device`` (an integer COM pointer
    address), so the texture this renders into lives on the same device the
    Direct2D context wraps — no cross-device copy. Passing ``None`` creates and
    owns a private device, which is what the window-free tests use.
    """

    def __init__(self, device: int | None = None) -> None:
        self._owns_device = device is None
        self._device: ComPtr | None = None
        self._ctx: ComPtr | None = None
        self._cbuffer: ComPtr | None = None
        self._raster: ComPtr | None = None
        self._vs: ComPtr | None = None
        self._shader: Any = None
        self._error: str | None = None
        # Offscreen render target, recreated on size change.
        self._tex: ComPtr | None = None
        self._rtv: ComPtr | None = None
        self._tex_size: tuple[int, int] = (0, 0)
        # Scene textures (see _metal.MetalBackground for the life cycle): the
        # decode in flight, what it is for, and the uploaded (texture, view,
        # sampler) triples once on the GPU.
        self._load: TextureLoad | None = None
        self._texture_key: tuple = ()
        self._textures: "list[tuple[ComPtr, ComPtr, ComPtr]] | None" = []
        self._texture_sizes: "list[tuple[int, int, int]]" = []
        self._texture_failed = False
        # The resolved graph, a pixel shader per pass entry, and the pass
        # constant buffer; None when there is nothing to draw.
        self._plan: "_bg_graph.Plan | None" = None
        self._pixel: "dict[str, ComPtr]" = {}
        # Geometry passes (Pass.vertex): a vertex shader per vertex function,
        # and the blend and depth states they draw with, made as first needed.
        self._vertex: "dict[str, ComPtr]" = {}
        self._translated = False            # functions named as _glsl_dialects names them
        self._blend_states: "dict[str, ComPtr]" = {}
        self._depth_states: "dict[bool, ComPtr]" = {}
        self._pass_cb: ComPtr | None = None
        # Targets as (texture, rtv-or-None, srv, extent): absolute ones live as
        # long as the graph, drawable-sized ones are rebuilt on resize. A 3D
        # target has no whole-texture rtv; each slice gets one as it is baked.
        self._fixed: "dict[int, tuple]" = {}
        self._sized: "dict[int, tuple]" = {}
        self._sized_for: tuple[int, int] = (0, 0)
        self._target_sampler: ComPtr | None = None
        # The bake: every (step, slice) of the once passes, and how far it got.
        self._bake_work: list = []
        self._bake_next = 0
        # What the last complete frame was rendered from (see render_to_texture).
        self._last_frame: tuple | None = None
        self._fraction = 1.0                # this frame's (render_to_texture)
        self._gate = FrameGate()            # Shader.frame_rate
        # The part of the texture and the drawable-sized targets the last
        # frame drew, in pixels (render_to_texture's ``fraction``).
        self.drawn: "tuple[float, float]" = (0.0, 0.0)
        self._event: ComPtr | None = None   # a query, to wait for the GPU
        # GPU times read back later (gpu_timed_render): None until known,
        # then whether this device gives them (a VMware guest's never does).
        self._timer: "GpuTimer | None" = None
        self.gpu_times: "bool | None" = None
        self._timer_misses = 0
        #: Each frame pass timed (PUIKIT_PASS_TIMES, _pass_times), or None.
        self.pass_times: "PassTimes | None" = PassTimes.from_env()
        # A frame timed for the render scale is not timed by pass.
        self._measuring = False
        # A compile running in the background (set_shader(wait=False)): which
        # set_shader it belongs to, and what it produced once done.
        self._generation = 0
        self._pending: "tuple | None" = None
        self._compiled_result: "tuple | None" = None
        # Orders a compile's "still current?" check and its store against the
        # next set_shader: a superseded compile must never overwrite the
        # result of the one that replaced it.
        self._result_lock = threading.Lock()
        #: Called from the compiling thread when a background compile finishes,
        #: so the owner can repaint (the next render_to_texture adopts it).
        self.on_ready: "Callable[[], None] | None" = None
        #: Clear to transparent, not to the scene's backdrop: a foreground,
        #: composited over the UI with premultiplied alpha.
        self.transparent = False
        if not HAVE_D3D_SHADER:
            return
        try:
            self._device = ComPtr(device) if device else native.create_d3d11_device()
            out = ctypes.c_void_p()
            self._device.call(_IDX_DEV_GET_IMMEDIATE_CONTEXT, None,
                              [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))
            self._ctx = ComPtr(out.value or 0)
            self._cbuffer = self._create_cbuffer()
            self._raster = self._create_rasterizer()
        except OSError:
            self._device = None
            self._ctx = None

    # --- lifecycle ---------------------------------------------------------

    @property
    def available(self) -> bool:
        """True when the D3D shader path is usable (compiler + device + context)."""
        return (HAVE_D3D_SHADER and self._device is not None
                and self._ctx is not None and self._cbuffer is not None
                and self._raster is not None)

    @property
    def device(self) -> Any:
        """The D3D11 device pointer, so the backend can wrap the texture's surface."""
        return self._device

    @property
    def error(self) -> str | None:
        """Compiler diagnostics from the last failed :meth:`set_shader`, else None."""
        return self._error

    def close(self) -> None:
        """Release every COM object owned here (safe to call more than once)."""
        self._release_graph()
        if self._timer is not None:
            self._timer.release()
            self._timer = None
        if self._event is not None:
            self._event.release()
            self._event = None
        self._release_textures()
        for state in (*self._blend_states.values(), *self._depth_states.values()):
            state.release()
        self._blend_states, self._depth_states = {}, {}
        for attr in ("_target_sampler", "_pass_cb"):
            obj = getattr(self, attr)
            if obj is not None:
                obj.release()
                setattr(self, attr, None)
        for attr in ("_rtv", "_tex", "_vs", "_raster", "_cbuffer"):
            obj = getattr(self, attr)
            if obj is not None:
                obj.release()
                setattr(self, attr, None)
        if self._ctx is not None:
            self._ctx.release()
            self._ctx = None
        if self._device is not None and self._owns_device:
            self._device.release()
        self._device = None

    # --- shader compile ----------------------------------------------------

    def set_shader(self, shader: Any, wait: bool = True) -> bool:
        """Compile ``shader``'s HLSL (:data:`HLSL_PRELUDE` + its ``source_hlsl``)
        into the vertex shader and a pixel shader per pass. Returns success.

        A failure leaves the renderer with nothing to draw, so :meth:`render`
        becomes a no-op and the frame shows the backdrop alone — a shader with a
        typo, a graph that does not hold together, or one that ships no
        ``source_hlsl`` costs a blank background and an error string, not a
        crash. Re-setting the same source and graph is a no-op (baked targets
        included), so a theme switch that keeps the background does not
        recompile.

        Compiled bytecode is kept (see :func:`compile_cached`), so a scene this
        machine has compiled before is ready at once. With ``wait`` False, the
        entries it has not are compiled on worker threads instead of here: the
        call returns True for a graph that holds together, the frame is the bare
        backdrop until they are done, :attr:`on_ready` is called, and the next
        :meth:`render_to_texture` adopts them — or reports the compile error
        then. The window path passes False: a scene can take fxc seconds, and
        the UI thread must not stop for them.
        """
        self._last_frame = None
        with self._result_lock:
            self._generation += 1
            self._pending = self._compiled_result = None
        if not self.available or shader is None:
            self._plan = None
            return False
        # source_hlsl, or source_glsl translated when the scene has no HLSL.
        source = getattr(shader, "source_hlsl", None) or getattr(shader, "source_glsl", None)
        old = self._shader
        if (old is not None and self._plan is not None and source
                and (getattr(old, "source_hlsl", None) or getattr(old, "source_glsl", None)) == source
                and shader.targets == old.targets and shader.passes == old.passes):
            self._shader = shader          # params may differ; shaders are reusable
            self._sync_textures(shader)
            return True
        self._shader = shader
        self._release_graph()
        self._error = None
        if not source:
            self._error = "shader has no source_hlsl or source_glsl for the Windows backend"
            return False
        plan = _bg_graph.plan(shader)
        if plan.error:
            self._error = plan.error
            return False
        sources = shader.hlsl_sources() or {}
        translated = not getattr(shader, "source_hlsl", None)
        fragments, vertices = set(), set()
        for step in plan.once + plan.frame:
            vertex, fragment = _bg_graph.functions(step, translated)
            fragments.add(fragment)
            if vertex:
                vertices.add(vertex)
        jobs = [(HLSL_PRELUDE, "puikit_bg_vertex", "vs_4_0")] + [
            (HLSL_PRELUDE + "\n" + sources.get(name, ""), name, "ps_4_0")
            for name in sorted(fragments)] + [
            (HLSL_PRELUDE + "\n" + sources.get(name, ""), name, "vs_4_0")
            for name in sorted(vertices)]
        codes = [cached_bytecode(*job) for job in jobs]
        if all(c is not None for c in codes):
            return self._adopt(shader, plan, jobs, [(c, "") for c in codes])
        if wait:
            return self._adopt(shader, plan, jobs, _compile_all(jobs))
        generation = self._generation
        self._pending = (generation, shader, plan, jobs)

        def run() -> None:
            results = _compile_all(jobs)
            with self._result_lock:
                if generation != self._generation:
                    return                 # superseded while compiling
                self._compiled_result = (generation, results)
            callback = self.on_ready
            if callback is not None:
                try:
                    callback()
                except Exception:
                    pass
        threading.Thread(target=run, name="puikit-shader-compile", daemon=True).start()
        return True

    @property
    def compiling(self) -> bool:
        """True while a background compile (``set_shader(wait=False)``) runs."""
        return self._pending is not None

    def _adopt_pending(self) -> None:
        """On the drawing thread: take a finished background compile, if any."""
        if self._pending is None or self._compiled_result is None:
            return
        generation, shader, plan, jobs = self._pending
        done_generation, results = self._compiled_result
        self._pending = self._compiled_result = None
        if done_generation != generation:
            return
        if not self._adopt(shader, plan, jobs, results):
            sys.stderr.write(f"[puikit] background shader failed to compile: {self._error}\n")

    def _adopt(self, shader: Any, plan: Any, jobs: list,
               results: "list[tuple[bytes | None, str]]") -> bool:
        """Create the GPU objects for compiled ``results`` (one per job: the
        full-screen vertex shader, then a pixel shader per fragment function and
        a vertex shader per geometry pass's vertex function) and make ``plan``
        current."""
        for (_src, entry, _target), (code, err) in zip(jobs, results):
            if code is None:
                self._error = err or f"could not compile {entry}"
                self._release_graph()
                return False
        vs_code = results[0][0]
        if self._vs is None:
            self._vs = self._create_shader(_IDX_DEV_CREATE_VERTEX_SHADER, vs_code)
            if self._vs is None:
                self._error = "CreateVertexShader failed"
                return False
        for (_src, entry, target), (code, _err) in zip(jobs[1:], results[1:]):
            vertex = target.startswith("vs")
            made = self._create_shader(_IDX_DEV_CREATE_VERTEX_SHADER if vertex
                                       else _IDX_DEV_CREATE_PIXEL_SHADER, code)
            if made is None:
                kind = "Vertex" if vertex else "Pixel"
                self._error = f"Create{kind}Shader failed for {entry}"
                self._release_graph()
                return False
            (self._vertex if vertex else self._pixel)[entry] = made
        self._translated = not getattr(shader, "source_hlsl", None)
        if self._pass_cb is None:
            self._pass_cb = self._create_cbuffer(_bg_graph.PASS_UNIFORM_BYTES)
        if plan.targets and self._target_sampler is None:
            self._target_sampler = self._create_sampler("clamp", "clamp", mipmaps=False)
        if self._pass_cb is None or (plan.targets and self._target_sampler is None):
            self._error = "could not create the passes' GPU objects"
            self._release_graph()
            return False
        for j, target in enumerate(plan.targets):
            if target.size is not None:
                made = self._make_target(target, *target.extent(0, 0))
                if made is None:
                    self._error = f"could not create target {target.name!r}"
                    self._release_graph()
                    return False
                self._fixed[j] = made
        self._plan = plan
        self._sync_textures(shader)
        self._bake_work = _bg_graph.once_work(plan)
        self._bake_next = 0
        return True

    def _release_graph(self) -> None:
        """Drop the pixel shaders and targets of the current graph."""
        for shader in (*self._pixel.values(), *self._vertex.values()):
            shader.release()
        self._pixel, self._vertex = {}, {}
        for targets in (self._fixed, self._sized):
            for entry in targets.values():
                _release_target(entry)
        self._fixed, self._sized, self._sized_for = {}, {}, (0, 0)
        self._plan = None
        self._bake_work, self._bake_next = [], 0

    # --- targets -----------------------------------------------------------

    def _make_target(self, target: Any, width: int, height: int, depth: int) -> "tuple | None":
        """A render target that is also read: (texture, rtv, srv, extent); a 3D
        one has no rtv of its own (see _slice_view)."""
        fmt = TARGET_FORMATS[target.format]
        if target.is_3d:
            desc3 = _D3D11_TEXTURE3D_DESC(
                Width=width, Height=height, Depth=depth, MipLevels=1, Format=fmt,
                Usage=_USAGE_DEFAULT, BindFlags=_BIND_RENDER_TARGET | _BIND_SHADER_RESOURCE,
                CPUAccessFlags=0, MiscFlags=0)
            out = ctypes.c_void_p()
            hr = self._device.call(_IDX_DEV_CREATE_TEXTURE3D, ctypes.c_int32,
                                   [ctypes.POINTER(_D3D11_TEXTURE3D_DESC), ctypes.c_void_p,
                                    ctypes.POINTER(ctypes.c_void_p)],
                                   ctypes.byref(desc3), None, ctypes.byref(out))
            if not hresult_ok(hr):
                return None
            tex, rtv = ComPtr(out.value or 0), None
        else:
            desc = _D3D11_TEXTURE2D_DESC(
                Width=width, Height=height, MipLevels=1, ArraySize=1, Format=fmt,
                SampleDesc=native.DXGI_SAMPLE_DESC(1, 0), Usage=_USAGE_DEFAULT,
                BindFlags=_BIND_RENDER_TARGET | _BIND_SHADER_RESOURCE, CPUAccessFlags=0,
                MiscFlags=0,
            )
            tex = self._create_texture(desc)
            if tex is None:
                return None
            rtv = self._create_view(_IDX_DEV_CREATE_RENDER_TARGET_VIEW, tex)
            if rtv is None:
                tex.release()
                return None
        srv = self._create_view(_IDX_DEV_CREATE_SHADER_RESOURCE_VIEW, tex)
        if srv is None:
            for obj in (rtv, tex):
                if obj is not None:
                    obj.release()
            return None
        dtex = dsv = None
        if getattr(target, "depth", False) and not target.is_3d:
            # The depth buffer of a geometry pass (Target.depth).
            dtex = self._create_texture(_D3D11_TEXTURE2D_DESC(
                Width=width, Height=height, MipLevels=1, ArraySize=1, Format=_DEPTH_FORMAT,
                SampleDesc=native.DXGI_SAMPLE_DESC(1, 0), Usage=_USAGE_DEFAULT,
                BindFlags=_BIND_DEPTH_STENCIL, CPUAccessFlags=0, MiscFlags=0))
            dsv = None if dtex is None else self._create_view(_IDX_DEV_CREATE_DEPTH_STENCIL_VIEW,
                                                              dtex)
            if dsv is None:
                for obj in (dtex, srv, rtv, tex):
                    if obj is not None:
                        obj.release()
                return None
        return (tex, rtv, srv, (width, height, depth), dtex, dsv)

    def _slice_view(self, tex: ComPtr, fmt: str, z: int) -> "ComPtr | None":
        """A render-target view of slice ``z`` of a 3D target."""
        desc = _D3D11_TEX3D_RTV_DESC(Format=TARGET_FORMATS[fmt],
                                     ViewDimension=_RTV_DIMENSION_TEXTURE3D,
                                     MipSlice=0, FirstWSlice=z, WSize=1)
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_RENDER_TARGET_VIEW, ctypes.c_int32,
                               [ctypes.c_void_p, ctypes.POINTER(_D3D11_TEX3D_RTV_DESC),
                                ctypes.POINTER(ctypes.c_void_p)],
                               tex.addr, ctypes.byref(desc), ctypes.byref(out))
        return ComPtr(out.value or 0) if hresult_ok(hr) else None

    def _ensure_targets(self, width: int, height: int) -> bool:
        """The targets sized from the drawable, rebuilt only when it changes."""
        if self._sized_for == (width, height):
            return True
        for entry in self._sized.values():
            _release_target(entry)
        self._sized = {}
        for j, target in enumerate(self._plan.targets):
            if target.size is None:
                made = self._make_target(target, *target.extent(width, height))
                if made is None:
                    self._error = f"could not create target {target.name!r}"
                    return False
                self._sized[j] = made
        self._sized_for = (width, height)
        return True

    def _target_entry(self, j: int) -> tuple:
        return self._fixed[j] if j in self._fixed else self._sized[j]

    # --- passes ------------------------------------------------------------

    def _bake(self, block: bool) -> bool:
        """Run the next slices of the once passes; True once all are done (see
        _metal.MetalBackground._bake)."""
        budget = len(self._bake_work) if block else _bg_graph.BAKE_SLICES_PER_FRAME
        if self._bake_next < len(self._bake_work):
            # settled bakes outside render_to_texture, where the context holds
            # whatever was drawn last (Direct2D's state, or none on a fresh
            # device): with no topology a draw draws nothing, and the volume
            # stayed empty (xefm's Crystal).
            self._bind_pipeline()
        while budget > 0 and self._bake_next < len(self._bake_work):
            step, z = self._bake_work[self._bake_next]
            target = self._fixed[step.output]
            fmt = self._plan.targets[step.output].format
            rtv = self._slice_view(target[0], fmt, z) if target[1] is None else target[1]
            if rtv is None:
                self._error = "a target slice's render-target view failed"
                self._bake_work = []
                return False
            self._run(step, rtv, target[3], z)
            if target[1] is None:
                rtv.release()
            self._bake_next += 1
            budget -= 1
        return self._bake_next >= len(self._bake_work)

    def _run(self, step: Any, rtv: ComPtr, size: "tuple[int, int, int]", slice_: int) -> None:
        """One pass: ``step``'s pixel shader over ``rtv``, its inputs bound from
        slot 0 and released after (D3D11 refuses to bind a texture for writing
        while it is still bound for reading)."""
        views, samplers, extents = [], [], []
        for kind, i in step.inputs:
            if kind == "texture":
                _tex, view, sampler = self._textures[i]
                views.append(view)
                samplers.append(sampler)
                extents.append(self._texture_sizes[i])
            else:
                entry = self._target_entry(i)
                views.append(entry[2])
                samplers.append(self._target_sampler)
                used = self._in_use(i, entry[3])
                extents.append((*used, used[0] / entry[3][0] if entry[3][0] else 1.0))
        self._write(self._pass_cb, _bg_graph.pass_uniforms(step, size, slice_, extents))
        dsv = None
        if step.output is not None and size[2] <= 1:
            dsv = self._target_entry(step.output)[5]
        self._target(rtv, size[0], size[1], dsv)
        if step.clear:
            zero = (ctypes.c_float * 4)()
            self._ctx.call(_IDX_CTX_CLEAR_RENDER_TARGET_VIEW, None,
                           [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float)], rtv.addr, zero)
            if dsv is not None:
                self._ctx.call(_IDX_CTX_CLEAR_DEPTH_STENCIL_VIEW, None,
                               [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_float, ctypes.c_uint8],
                               dsv.addr, _CLEAR_DEPTH, 1.0, 0)
        if dsv is not None:
            state = self._depth_state(step.depth)
            self._ctx.call(_IDX_CTX_OM_SET_DEPTH_STENCIL_STATE, None,
                           [ctypes.c_void_p, ctypes.c_uint32], state.addr if state else None, 0)
        self._bind_textures(views, samplers, vertex=bool(step.vertex))
        if step.vertex:
            self._draw_mesh(step)
        else:
            self._draw(self._vs, self._pixel[step.entry], self._cbuffer, 0, self._pass_cb)
        self._unbind_textures(len(views), vertex=bool(step.vertex))
        if dsv is not None:
            self._ctx.call(_IDX_CTX_OM_SET_DEPTH_STENCIL_STATE, None,
                           [ctypes.c_void_p, ctypes.c_uint32], None, 0)
        self._ctx.call(_IDX_CTX_OM_SET_RENDER_TARGETS, None,
                       [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p],
                       0, None, None)

    def _draw_mesh(self, step: Any) -> None:
        """A geometry pass's draw: its vertex shader over ``vertices`` x
        ``instances`` with no vertex buffer, its primitive and blend; the
        state every pass shares is put back after."""
        ctx = self._ctx
        vertex, fragment = _bg_graph.functions(step, self._translated)
        quads = step.primitive == "points" and self._translated
        count = step.vertices * (6 if quads else 1)
        # Native HLSL draws its points as Direct3D does: one pixel each.
        topology = _POINTLIST if step.primitive == "points" and not quads else (
            _TOPOLOGIES[step.primitive])
        ctx.call(_IDX_CTX_IA_SET_PRIMITIVE_TOPOLOGY, None, [ctypes.c_uint32], topology)
        blend = self._blend_state(step.blend)
        if blend is not None:
            ctx.call(_IDX_CTX_OM_SET_BLEND_STATE, None,
                     [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32],
                     blend.addr, None, 0xFFFFFFFF)
        ctx.call(_IDX_CTX_VS_SET_SHADER, None,
                 [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32],
                 self._vertex[vertex].addr, None, 0)
        ctx.call(_IDX_CTX_PS_SET_SHADER, None,
                 [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32],
                 self._pixel[fragment].addr, None, 0)
        cbs = (ctypes.c_void_p * 2)(self._cbuffer.addr, self._pass_cb.addr)
        for index in (_IDX_CTX_VS_SET_CONSTANT_BUFFERS, _IDX_CTX_PS_SET_CONSTANT_BUFFERS):
            ctx.call(index, None,
                     [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
                     0, 2, cbs)
        if count > 0 and step.instances > 0:
            ctx.call(_IDX_CTX_DRAW_INSTANCED, None,
                     [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32],
                     count, step.instances, 0, 0)
        ctx.call(_IDX_CTX_IA_SET_PRIMITIVE_TOPOLOGY, None, [ctypes.c_uint32], _TRIANGLELIST)
        if blend is not None:
            ctx.call(_IDX_CTX_OM_SET_BLEND_STATE, None,
                     [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32], None, None, 0xFFFFFFFF)

    # --- rendering ---------------------------------------------------------

    def render_to_texture(self, width: int, height: int, elapsed: float,
                          fade: float = 1.0, block: bool = False,
                          seed: float = 0.0, seed_prev: float | None = None,
                          seed_mix: float = 1.0, pixel_scale: float = 1.0,
                          force: bool = False, fraction: float = 1.0) -> Any:
        """Draw one frame into the (recreated-on-resize) offscreen texture and
        return its ``ComPtr``, or ``None`` when there is nothing to draw. The
        texture is owned by this object and reused across frames — the caller must
        not release it.

        ``fade`` scales the descriptor's opacity (see ``_write_uniforms``), which
        is how a scene declaring ``idle="fade"`` dissolves away when the app parks
        it.

        Until the scene's textures are on the GPU (and for good if they failed to
        load) the frame is the bare backdrop; ``block`` waits for the decode
        instead, for the window-free path.

        ``fraction`` (0..1] renders the scene into only that part of the texture
        and of its drawable-sized targets, from their top-left corner - as if
        the drawable were that much smaller - so the render scale can change
        from frame to frame, steplessly, with nothing rebuilt (_render_scale).
        ``resolution`` and each pass's ``target`` are that part's size; a pass
        reading a drawable-sized target finds the fraction in its
        ``inputs[i].w`` (1 for a texture or an absolute target) and scales its
        coordinates by it. :attr:`drawn` is the part drawn, for the caller to
        show stretched over the window. ``force`` renders even when the
        frame-rate gate or the unchanged-frame reuse would not."""
        self._adopt_pending()
        if self._plan is None or not self.available:
            return None
        width, height = max(1, int(width)), max(1, int(height))
        if not self._ensure_texture(width, height):
            return None
        # This backend renders the background inside the UI's own frame, so every
        # repaint -- a key press, a scroll -- would pay for a whole scene. When
        # nothing the shader sees has changed since the last complete frame, that
        # frame is still right: reuse it.
        fraction = min(1.0, max(0.05, float(fraction)))
        lw, lh = width * fraction, height * fraction
        key = (id(self._shader), width, height, float(elapsed), float(fade), float(seed),
               None if seed_prev is None else float(seed_prev), float(seed_mix),
               float(pixel_scale), fraction)
        if key == self._last_frame and not force:
            return self._tex
        # Shader.frame_rate: within the interval, the last frame stands.
        rate = float(getattr(self._shader, "frame_rate", 0.0) or 0.0)
        if (self._last_frame is None or self._last_frame[1:3] != (width, height) or fade < 1.0
                or force):
            rate = 0.0
        if not self._gate.due(time.monotonic(), rate):
            return self._tex
        self._last_frame = None
        ctx = self._ctx
        clear = ((0.0, 0.0, 0.0, 0.0) if self.transparent
                 else _rgba(getattr(self._shader, "backdrop", None), 0.08))
        clear_arr = (ctypes.c_float * 4)(*clear)
        ctx.call(_IDX_CTX_CLEAR_RENDER_TARGET_VIEW, None,
                 [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float)], self._rtv.addr, clear_arr)
        self._write_uniforms(lw, lh, elapsed, fade, seed, seed_prev, seed_mix,
                             pixel_scale)
        self._bind_pipeline()
        if (not self._textures_ready(block) or not self._bake(block)
                or not self._ensure_targets(width, height)):
            return self._tex
        self._fraction = fraction
        # Pass times: the GPU waited for before the frame and after each pass.
        times = self.pass_times if not self._measuring else None
        if times is not None and not self.wait_gpu(spin=True):
            times = None
        labels = _bg_graph.frame_labels(self._plan) if times is not None else ()
        for i, step in enumerate(self._plan.frame):
            start = time.perf_counter()
            if step.output is None:
                self._run(step, self._rtv, (lw, lh, 1), 0)
            else:
                entry = self._target_entry(step.output)
                self._run(step, entry[1], self._in_use(step.output, entry[3]), 0)
            if times is not None:
                if not self.wait_gpu(spin=True):
                    times = None
                    continue
                times.add(labels[i], (time.perf_counter() - start) * 1000.0)
        if times is not None:
            times.frame_done(self._scene_label())
        self.drawn = (lw, lh)
        self._last_frame = key
        return self._tex

    def _bind_pipeline(self) -> None:
        """The state every pass draws with: our rasterizer, no vertex buffers,
        a triangle list (the vertex shader makes its triangle from the ID)."""
        ctx = self._ctx
        ctx.call(_IDX_CTX_RS_SET_STATE, None, [ctypes.c_void_p], self._raster.addr)
        ctx.call(_IDX_CTX_IA_SET_INPUT_LAYOUT, None, [ctypes.c_void_p], None)
        ctx.call(_IDX_CTX_IA_SET_PRIMITIVE_TOPOLOGY, None, [ctypes.c_uint32], _TRIANGLELIST)

    def _in_use(self, j: int, extent: tuple) -> tuple:
        """The part of target ``j`` this frame draws: all of an absolute one,
        ``fraction`` of a drawable-sized one."""
        if j in self._fixed or self._fraction >= 1.0:
            return extent
        return (extent[0] * self._fraction, extent[1] * self._fraction, extent[2])

    def render_pixels(self, width: int, height: int, elapsed: float,
                      fade: float = 1.0, seed: float = 0.0, seed_prev: float | None = None,
                      seed_mix: float = 1.0, pixel_scale: float = 1.0,
                      fraction: float = 1.0) -> "bytearray | None":
        """Render one frame and read it back as BGRA bytes (top row first). The
        window-free path used by the tests; copies the render texture into a
        staging texture, maps it, and returns a tightly-packed ``width*height*4``
        buffer. ``fraction`` as for :meth:`render_to_texture`."""
        tex = self.render_to_texture(width, height, elapsed, fade, block=True, seed=seed,
                                     seed_prev=seed_prev, seed_mix=seed_mix,
                                     pixel_scale=pixel_scale, fraction=fraction)
        if tex is None:
            return None
        width, height = max(1, int(width)), max(1, int(height))
        desc = _D3D11_TEXTURE2D_DESC(
            Width=width, Height=height, MipLevels=1, ArraySize=1, Format=PIXEL_FORMAT,
            SampleDesc=native.DXGI_SAMPLE_DESC(1, 0), Usage=_USAGE_STAGING, BindFlags=0,
            CPUAccessFlags=_CPU_ACCESS_READ, MiscFlags=0,
        )
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_TEXTURE2D, ctypes.c_int32,
                               [ctypes.POINTER(_D3D11_TEXTURE2D_DESC), ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_void_p)],
                               ctypes.byref(desc), None, ctypes.byref(out))
        if not hresult_ok(hr):
            return None
        staging = ComPtr(out.value or 0)
        try:
            self._ctx.call(_IDX_CTX_COPY_RESOURCE, None,
                           [ctypes.c_void_p, ctypes.c_void_p], staging.addr, tex.addr)
            mapped = _D3D11_MAPPED_SUBRESOURCE()
            hr = self._ctx.call(_IDX_CTX_MAP, ctypes.c_int32,
                                [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.POINTER(_D3D11_MAPPED_SUBRESOURCE)],
                                staging.addr, 0, _MAP_READ, 0, ctypes.byref(mapped))
            if not hresult_ok(hr):
                return None
            out_bytes = bytearray(width * height * 4)
            row = width * 4
            for y in range(height):
                src = mapped.pData + y * mapped.RowPitch
                ctypes.memmove((ctypes.c_char * row).from_buffer(out_bytes, y * row),
                               src, row)
            self._ctx.call(_IDX_CTX_UNMAP, None, [ctypes.c_void_p, ctypes.c_uint32],
                           staging.addr, 0)
            return out_bytes
        finally:
            staging.release()

    # --- passes ------------------------------------------------------------

    def _target(self, rtv: ComPtr, width: int, height: int, dsv: "ComPtr | None" = None) -> None:
        rtvs = (ctypes.c_void_p * 1)(rtv.addr)
        self._ctx.call(_IDX_CTX_OM_SET_RENDER_TARGETS, None,
                       [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p],
                       1, rtvs, dsv.addr if dsv is not None else None)
        vp = _D3D11_VIEWPORT(0.0, 0.0, float(width), float(height), 0.0, 1.0)
        self._ctx.call(_IDX_CTX_RS_SET_VIEWPORTS, None,
                       [ctypes.c_uint32, ctypes.POINTER(_D3D11_VIEWPORT)], 1, ctypes.byref(vp))

    def _bind_textures(self, views: "list[ComPtr]", samplers: "list[ComPtr]",
                       vertex: bool = False) -> None:
        """Bind a pass's inputs from slot 0, for its vertex stage too when it
        has one of its own (a geometry pass may read them there)."""
        args = [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        if views:
            arr = (ctypes.c_void_p * len(views))(*[v.addr for v in views])
            self._ctx.call(_IDX_CTX_PS_SET_SHADER_RESOURCES, None, args, 0, len(views), arr)
            if vertex:
                self._ctx.call(_IDX_CTX_VS_SET_SHADER_RESOURCES, None, args, 0, len(views), arr)
        if samplers:
            arr = (ctypes.c_void_p * len(samplers))(*[s.addr for s in samplers])
            self._ctx.call(_IDX_CTX_PS_SET_SAMPLERS, None, args, 0, len(samplers), arr)
            if vertex:
                self._ctx.call(_IDX_CTX_VS_SET_SAMPLERS, None, args, 0, len(samplers), arr)

    def _unbind_textures(self, count: int, vertex: bool = False) -> None:
        """Clear the shader-resource slots a pass used. D3D11 refuses to bind a
        texture as a render target while it is still bound for reading, so a
        target read by one pass must be released before the next writes it."""
        if count:
            arr = (ctypes.c_void_p * count)()
            args = [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
            self._ctx.call(_IDX_CTX_PS_SET_SHADER_RESOURCES, None, args, 0, count, arr)
            if vertex:
                self._ctx.call(_IDX_CTX_VS_SET_SHADER_RESOURCES, None, args, 0, count, arr)

    def _draw(self, vs: ComPtr, ps: ComPtr, cbuffer: ComPtr, slot: int,
              extra: "ComPtr | None" = None) -> None:
        ctx = self._ctx
        ctx.call(_IDX_CTX_VS_SET_SHADER, None,
                 [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32], vs.addr, None, 0)
        ctx.call(_IDX_CTX_PS_SET_SHADER, None,
                 [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32], ps.addr, None, 0)
        bufs = [cbuffer.addr] + ([extra.addr] if extra is not None else [])
        cbs = (ctypes.c_void_p * len(bufs))(*bufs)
        ctx.call(_IDX_CTX_VS_SET_CONSTANT_BUFFERS, None,
                 [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
                 slot, 1, cbs)
        ctx.call(_IDX_CTX_PS_SET_CONSTANT_BUFFERS, None,
                 [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
                 slot, len(bufs), cbs)
        ctx.call(_IDX_CTX_DRAW, None, [ctypes.c_uint32, ctypes.c_uint32], 3, 0)

    def _write(self, cbuffer: ComPtr, data: bytes) -> None:
        buf = ctypes.create_string_buffer(data, len(data))
        self._ctx.call(_IDX_CTX_UPDATE_SUBRESOURCE, None,
                       [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32],
                       cbuffer.addr, 0, None, buf, 0, 0)

    # --- textures ----------------------------------------------------------

    def _sync_textures(self, shader: Any) -> None:
        """Start decoding ``shader``'s textures unless they are the ones already
        loaded (or loading)."""
        key = tuple(getattr(shader, "textures", ()) or ())
        if key == self._texture_key:
            return
        self._release_textures()
        self._texture_key = key
        self._texture_failed = False
        self._bake_next = 0                # a bake may read the textures
        if key:
            self._load = TextureLoad(key)
            self._textures = None
        else:
            self._load = None
            self._textures = []

    def _textures_ready(self, block: bool = False) -> bool:
        """True once every texture is on the GPU; uploads a finished decode here,
        on the thread that owns the device context. A failed load stays failed
        (the frame shows the backdrop) until a different texture set is set."""
        if self._textures is not None:
            return True
        if self._texture_failed or self._load is None:
            return False
        if block:
            self._load.wait()
        if not self._load.done:
            return False
        if self._load.failed:
            self._texture_failed = True
            self._error = self._load.error
            sys.stderr.write(f"[puikit] background texture failed: {self._load.error}\n")
            self._load = None
            return False
        uploaded = []
        for desc, raster in zip(self._load.textures, self._load.rasters):
            entry = self._upload(desc, raster)
            if entry is None:
                for tex, view, sampler in uploaded:
                    for obj in (sampler, view, tex):
                        obj.release()
                self._texture_failed = True
                self._error = f"texture upload failed: {desc.path}"
                sys.stderr.write(f"[puikit] background texture failed: {self._error}\n")
                self._load = None
                return False
            uploaded.append(entry)
        self._textures = uploaded
        self._texture_sizes = [(r.width, r.height, 1) for r in self._load.rasters]
        self._load = None
        return True

    def _upload(self, desc: Any, raster: Any) -> "tuple | None":
        """One decoded image as (texture, view, sampler). A mipmapped texture is
        created with the full chain and filled by ``GenerateMips`` on the GPU,
        which needs it bindable as a render target too."""
        width, height = raster.width, raster.height
        mips = bool(desc.mipmaps)
        tdesc = _D3D11_TEXTURE2D_DESC(
            Width=width, Height=height, MipLevels=0 if mips else 1, ArraySize=1,
            Format=_TEX_FORMAT_SRGB if desc.srgb else _TEX_FORMAT,
            SampleDesc=native.DXGI_SAMPLE_DESC(1, 0), Usage=_USAGE_DEFAULT,
            BindFlags=_BIND_SHADER_RESOURCE | (_BIND_RENDER_TARGET if mips else 0),
            CPUAccessFlags=0, MiscFlags=_RESOURCE_MISC_GENERATE_MIPS if mips else 0,
        )
        tex = self._create_texture(tdesc)
        if tex is None:
            return None
        data = bytes(raster.data)
        self._ctx.call(_IDX_CTX_UPDATE_SUBRESOURCE, None,
                       [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32],
                       tex.addr, 0, None, data, width * 4, 0)
        view = self._create_view(_IDX_DEV_CREATE_SHADER_RESOURCE_VIEW, tex)
        sampler = self._create_sampler(desc.wrap_u, desc.wrap_v, mips)
        if view is None or sampler is None:
            for obj in (sampler, view, tex):
                if obj is not None:
                    obj.release()
            return None
        if mips:
            self._ctx.call(_IDX_CTX_GENERATE_MIPS, None, [ctypes.c_void_p], view.addr)
        return (tex, view, sampler)

    def _release_textures(self) -> None:
        for tex, view, sampler in self._textures or ():
            for obj in (sampler, view, tex):
                obj.release()
        self._textures = []
        self._texture_sizes = []
        self._texture_key = ()
        self._load = None

    def _create_sampler(self, wrap_u: str, wrap_v: str, mipmaps: bool) -> "ComPtr | None":
        desc = _D3D11_SAMPLER_DESC(
            Filter=_FILTER_MIN_MAG_MIP_LINEAR, AddressU=_ADDRESS[wrap_u],
            AddressV=_ADDRESS[wrap_v], AddressW=_ADDRESS["clamp"], MipLODBias=0.0,
            MaxAnisotropy=1, ComparisonFunc=_COMPARISON_NEVER,
            BorderColor=(ctypes.c_float * 4)(0.0, 0.0, 0.0, 0.0), MinLOD=0.0,
            MaxLOD=_FLOAT32_MAX if mipmaps else 0.0,
        )
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_SAMPLER_STATE, ctypes.c_int32,
                               [ctypes.POINTER(_D3D11_SAMPLER_DESC), ctypes.POINTER(ctypes.c_void_p)],
                               ctypes.byref(desc), ctypes.byref(out))
        return ComPtr(out.value or 0) if hresult_ok(hr) else None

    def _create_texture(self, desc: _D3D11_TEXTURE2D_DESC) -> "ComPtr | None":
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_TEXTURE2D, ctypes.c_int32,
                               [ctypes.POINTER(_D3D11_TEXTURE2D_DESC), ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_void_p)],
                               ctypes.byref(desc), None, ctypes.byref(out))
        return ComPtr(out.value or 0) if hresult_ok(hr) else None

    def _create_view(self, index: int, tex: ComPtr) -> "ComPtr | None":
        """A render-target or shader-resource view of ``tex`` covering all of it
        (a null description takes the whole resource, every mip included)."""
        out = ctypes.c_void_p()
        hr = self._device.call(index, ctypes.c_int32,
                               [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                               tex.addr, None, ctypes.byref(out))
        return ComPtr(out.value or 0) if hresult_ok(hr) else None

    # --- internals ---------------------------------------------------------

    def _create_cbuffer(self, size: int = UNIFORM_BYTES) -> "ComPtr | None":
        desc = _D3D11_BUFFER_DESC(size, _USAGE_DEFAULT, _BIND_CONSTANT_BUFFER, 0, 0, 0)
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_BUFFER, ctypes.c_int32,
                               [ctypes.POINTER(_D3D11_BUFFER_DESC), ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_void_p)],
                               ctypes.byref(desc), None, ctypes.byref(out))
        return ComPtr(out.value or 0) if hresult_ok(hr) else None

    def _create_rasterizer(self) -> "ComPtr | None":
        # Cull NONE: the fullscreen triangle from SV_VertexID winds
        # counter-clockwise, which the default rasterizer (front = clockwise) would
        # cull, leaving only the backdrop clear. Disabling culling covers the frame
        # regardless of winding, matching Metal's no-cull default.
        desc = _D3D11_RASTERIZER_DESC(
            FillMode=_FILL_SOLID, CullMode=_CULL_NONE, FrontCounterClockwise=False,
            DepthBias=0, DepthBiasClamp=0.0, SlopeScaledDepthBias=0.0,
            DepthClipEnable=True, ScissorEnable=False, MultisampleEnable=False,
            AntialiasedLineEnable=False,
        )
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_RASTERIZER_STATE, ctypes.c_int32,
                               [ctypes.POINTER(_D3D11_RASTERIZER_DESC), ctypes.POINTER(ctypes.c_void_p)],
                               ctypes.byref(desc), ctypes.byref(out))
        return ComPtr(out.value or 0) if hresult_ok(hr) else None

    def _blend_state(self, blend: str) -> "ComPtr | None":
        """The blend state of a geometry pass's ``blend`` (None: replace, the
        default state)."""
        if blend not in _BLENDS:
            return None
        if blend not in self._blend_states:
            rgb_op, rgb_src, rgb_dst, a_op, a_src, a_dst = _BLENDS[blend]
            desc = _D3D11_BLEND_DESC(AlphaToCoverageEnable=False, IndependentBlendEnable=False)
            desc.RenderTarget[0] = _D3D11_RENDER_TARGET_BLEND_DESC(
                True, rgb_src, rgb_dst, rgb_op, a_src, a_dst, a_op, 0xF)
            out = ctypes.c_void_p()
            hr = self._device.call(_IDX_DEV_CREATE_BLEND_STATE, ctypes.c_int32,
                                   [ctypes.POINTER(_D3D11_BLEND_DESC),
                                    ctypes.POINTER(ctypes.c_void_p)],
                                   ctypes.byref(desc), ctypes.byref(out))
            if not hresult_ok(hr):
                return None
            self._blend_states[blend] = ComPtr(out.value or 0)
        return self._blend_states[blend]

    def _depth_state(self, test: bool) -> "ComPtr | None":
        """Less-than with writes (``Pass.depth``), or neither."""
        if test not in self._depth_states:
            keep = _D3D11_DEPTH_STENCILOP_DESC(_STENCIL_OP_KEEP, _STENCIL_OP_KEEP,
                                               _STENCIL_OP_KEEP, _COMPARISON_ALWAYS)
            desc = _D3D11_DEPTH_STENCIL_DESC(
                DepthEnable=test, DepthWriteMask=1 if test else 0,
                DepthFunc=_COMPARISON_LESS if test else _COMPARISON_ALWAYS,
                StencilEnable=False, StencilReadMask=0xFF, StencilWriteMask=0xFF,
                FrontFace=keep, BackFace=keep)
            out = ctypes.c_void_p()
            hr = self._device.call(_IDX_DEV_CREATE_DEPTH_STENCIL_STATE, ctypes.c_int32,
                                   [ctypes.POINTER(_D3D11_DEPTH_STENCIL_DESC),
                                    ctypes.POINTER(ctypes.c_void_p)],
                                   ctypes.byref(desc), ctypes.byref(out))
            if not hresult_ok(hr):
                return None
            self._depth_states[test] = ComPtr(out.value or 0)
        return self._depth_states[test]

    def _create_shader(self, index: int, bytecode: bytes) -> "ComPtr | None":
        out = ctypes.c_void_p()
        hr = self._device.call(index, ctypes.c_int32,
                               [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_void_p)],
                               bytecode, len(bytecode), None, ctypes.byref(out))
        return ComPtr(out.value or 0) if hresult_ok(hr) else None

    # --- measuring the scale (_render_scale) ------------------------------

    @property
    def settled(self) -> bool:
        """Compiled, textures on the GPU, once passes baked: a frame now is a
        frame of the scene, worth timing. Asking moves that along as
        render_to_texture would (a finished compile adopted, a decoded texture
        uploaded, a few bake slices), drawing nothing: a caller that waits for
        it before drawing would otherwise wait for good."""
        self._adopt_pending()
        if self._plan is None or not self.available:
            return False
        return self._textures_ready(False) and self._bake(False)

    def _scene_label(self) -> str:
        return str(getattr(self._shader, "label", "") or "")

    def wait_gpu(self, spin: bool = False) -> bool:
        """Block until the GPU has done everything submitted so far (an
        event query, flushed). False when the query cannot be made. ``spin``
        asks again at once rather than after a short sleep, for a time to the
        GPU's end within a sleep's slack (the pass times)."""
        if self._event is None:
            desc = _QueryDesc(0, 0)          # D3D11_QUERY_EVENT
            out = ctypes.c_void_p()
            hr = self._device.call(_IDX_DEV_CREATE_QUERY, ctypes.c_int32,
                                   [ctypes.POINTER(_QueryDesc), ctypes.POINTER(ctypes.c_void_p)],
                                   ctypes.byref(desc), ctypes.byref(out))
            if not hresult_ok(hr) or not out.value:
                return False
            self._event = ComPtr(out.value)
        self._ctx.call(_IDX_CTX_END, None, [ctypes.c_void_p], self._event.addr)
        done = ctypes.c_int32(0)
        deadline = time.perf_counter() + 1.0
        flags = 0                            # the first ask flushes the work to the GPU
        while time.perf_counter() < deadline:
            hr = self._ctx.call(_IDX_CTX_GET_DATA, ctypes.c_int32,
                                [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32],
                                self._event.addr, ctypes.addressof(done), ctypes.sizeof(done), flags)
            if hr == 0:
                return True
            if hr != 1:                      # neither S_OK nor S_FALSE
                return False
            flags = _GETDATA_DONOTFLUSH
            # Asked again after a short sleep, not in a spin: the core and the
            # GIL are the other threads' meanwhile.
            if not spin:
                time.sleep(0.0005)
        return False

    #: Frames given no GPU time before the device is taken not to give any.
    TIMER_TRIES = 6

    def gpu_timed_render(self, width: int, height: int, *args, tag: Any = None,
                         **kwargs) -> Any:
        """:meth:`render_to_texture` between two timestamp queries, read back
        frames later (:meth:`take_gpu_times`): nothing waits for the GPU.
        Use while :attr:`gpu_times` is not False."""
        if self._timer is None:
            try:
                self._timer = GpuTimer(native, self._device)
            except OSError:
                self.gpu_times = False
                return self.render_to_texture(width, height, *args, force=True, **kwargs)
        opened = self._timer.begin(tag)
        self._measuring = True
        try:
            tex = self.render_to_texture(width, height, *args, force=True, **kwargs)
        finally:
            self._measuring = False
        if opened:
            self._timer.end()
        return tex

    def take_gpu_times(self) -> "list[tuple[Any, float | None]]":
        """``(tag, ms)`` of the timed frames the GPU has finished; ms None for
        one it gave no time for. Settles :attr:`gpu_times`: True at the first
        time, False after TIMER_TRIES frames with none."""
        if self._timer is None:
            return []
        out = self._timer.collect_tagged()
        for _tag, ms in out:
            if ms is not None:
                self.gpu_times = True
            elif self.gpu_times is None:
                self._timer_misses += 1
                if self._timer_misses >= self.TIMER_TRIES:
                    self.gpu_times = False
        return out

    def timed_render(self, width: int, height: int, *args, **kwargs) -> "tuple[Any, float | None]":
        """:meth:`render_to_texture` from an idle GPU to the GPU's end:
        ``(texture, milliseconds)``, the time ``None`` when it could not be
        told."""
        if not self.wait_gpu():
            return self.render_to_texture(width, height, *args, **kwargs), None
        start = time.perf_counter()
        self._measuring = True
        try:
            tex = self.render_to_texture(width, height, *args, force=True, **kwargs)
        finally:
            self._measuring = False
        ok = self.wait_gpu()
        return tex, ((time.perf_counter() - start) * 1000.0 if ok else None)

    def _ensure_texture(self, width: int, height: int) -> bool:
        """(Re)create the offscreen render texture + view when the size changes."""
        if self._tex is not None and self._tex_size == (width, height):
            return True
        if self._rtv is not None:
            self._rtv.release()
            self._rtv = None
        if self._tex is not None:
            self._tex.release()
            self._tex = None
        desc = _D3D11_TEXTURE2D_DESC(
            Width=width, Height=height, MipLevels=1, ArraySize=1, Format=PIXEL_FORMAT,
            SampleDesc=native.DXGI_SAMPLE_DESC(1, 0), Usage=_USAGE_DEFAULT,
            BindFlags=_BIND_RENDER_TARGET | _BIND_SHADER_RESOURCE, CPUAccessFlags=0, MiscFlags=0,
        )
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_TEXTURE2D, ctypes.c_int32,
                               [ctypes.POINTER(_D3D11_TEXTURE2D_DESC), ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_void_p)],
                               ctypes.byref(desc), None, ctypes.byref(out))
        if not hresult_ok(hr):
            return False
        self._tex = ComPtr(out.value or 0)
        out = ctypes.c_void_p()
        hr = self._device.call(_IDX_DEV_CREATE_RENDER_TARGET_VIEW, ctypes.c_int32,
                               [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                               self._tex.addr, None, ctypes.byref(out))
        if not hresult_ok(hr):
            self._tex.release()
            self._tex = None
            return False
        self._rtv = ComPtr(out.value or 0)
        self._tex_size = (width, height)
        return True

    def _write_uniforms(self, width: float, height: float, elapsed: float,
                        fade: float = 1.0, seed: float = 0.0, seed_prev: float | None = None,
                        seed_mix: float = 1.0, pixel_scale: float = 1.0) -> None:
        shader = self._shader
        buf = (ctypes.c_float * (UNIFORM_BYTES // 4))()
        buf[0], buf[1] = float(width), float(height)
        buf[2] = float(elapsed) * float(getattr(shader, "speed", 1.0))
        # Every scene mixes its colour over the backdrop by the opacity uniform, so
        # scaling it here is all an idle fade-out needs from the shader side.
        buf[3] = float(getattr(shader, "opacity", 1.0)) * float(fade)
        buf[4:8] = _rgba(getattr(shader, "ink", None), 0.85)
        buf[8:12] = _rgba(getattr(shader, "backdrop", None), 0.08)
        buf[12] = float(seed)
        buf[13] = float(seed if seed_prev is None else seed_prev)
        buf[14] = float(seed_mix)
        buf[15] = float(pixel_scale)
        # UpdateSubresource writes the whole buffer (no box), the simplest of the
        # constant-buffer update paths and fine at 48 bytes once per frame.
        self._ctx.call(_IDX_CTX_UPDATE_SUBRESOURCE, None,
                       [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32],
                       self._cbuffer.addr, 0, None, buf, 0, 0)
