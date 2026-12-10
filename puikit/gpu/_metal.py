"""The GPU layer on Metal (@preview, #308).

Shaders come from :mod:`puikit.shaderc` as MSL whose slots are the bindings:
a uniform or storage buffer at binding N is ``[[buffer(N)]]``, a texture
``[[texture(N)]]``, a sampler ``[[sampler(N)]]``. Vertex buffers share Metal's
buffer slots, so vertex buffer K is slot :data:`VERTEX_BUFFER_BASE` + K and a
buffer binding must stay below it.

Textures are private to the GPU: data goes up through a staging buffer and
comes back through a blit into a shared buffer, so the same path works on
every Mac.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from .. import shaderc
from . import (DEPTH_FORMATS, TEXTURE_FORMATS, VERTEX_FORMATS, ColorTarget, DepthStencil,
               GpuError, Primitive, VertexBufferLayout)
from ._device import ColorAttachment, DepthAttachment, validate_interface, validate_pipeline

try:
    import Metal
    HAVE_METAL = Metal.MTLCreateSystemDefaultDevice() is not None
except ImportError:  # pragma: no cover - depends on the PyObjC install
    Metal = None
    HAVE_METAL = False

#: Metal buffer slot of vertex buffer 0; uniform and storage buffers use the
#: slots below it, by binding.
VERTEX_BUFFER_BASE = 16

_TEXTURE_FORMATS = {
    "r8unorm": "R8Unorm", "rg8unorm": "RG8Unorm", "rgba8unorm": "RGBA8Unorm",
    "rgba8unorm-srgb": "RGBA8Unorm_sRGB", "bgra8unorm": "BGRA8Unorm",
    "bgra8unorm-srgb": "BGRA8Unorm_sRGB", "r16float": "R16Float", "rg16float": "RG16Float",
    "rgba16float": "RGBA16Float", "r32float": "R32Float", "rg32float": "RG32Float",
    "rgba32float": "RGBA32Float", "depth32float": "Depth32Float",
}
_VERTEX_FORMATS = {
    "float32": "Float", "float32x2": "Float2", "float32x3": "Float3", "float32x4": "Float4",
    "float16x2": "Half2", "float16x4": "Half4",
    "unorm8x2": "UChar2Normalized", "unorm8x4": "UChar4Normalized",
    "snorm8x2": "Char2Normalized", "snorm8x4": "Char4Normalized",
    "unorm16x2": "UShort2Normalized", "unorm16x4": "UShort4Normalized",
    "snorm16x2": "Short2Normalized", "snorm16x4": "Short4Normalized",
    "uint8x2": "UChar2", "uint8x4": "UChar4", "sint8x2": "Char2", "sint8x4": "Char4",
    "uint16x2": "UShort2", "uint16x4": "UShort4", "sint16x2": "Short2", "sint16x4": "Short4",
    "uint32": "UInt", "uint32x2": "UInt2", "uint32x3": "UInt3", "uint32x4": "UInt4",
    "sint32": "Int", "sint32x2": "Int2", "sint32x3": "Int3", "sint32x4": "Int4",
}
_BLEND_FACTORS = {
    "zero": "Zero", "one": "One", "src": "SourceColor", "one-minus-src": "OneMinusSourceColor",
    "src-alpha": "SourceAlpha", "one-minus-src-alpha": "OneMinusSourceAlpha",
    "dst": "DestinationColor", "one-minus-dst": "OneMinusDestinationColor",
    "dst-alpha": "DestinationAlpha", "one-minus-dst-alpha": "OneMinusDestinationAlpha",
}
_BLEND_OPS = {"add": "Add", "subtract": "Subtract", "reverse-subtract": "ReverseSubtract",
              "min": "Min", "max": "Max"}
_COMPARES = {"never": "Never", "less": "Less", "equal": "Equal", "less-equal": "LessEqual",
             "greater": "Greater", "not-equal": "NotEqual", "greater-equal": "GreaterEqual",
             "always": "Always"}
_TOPOLOGIES = {"point-list": "Point", "line-list": "Line", "line-strip": "LineStrip",
               "triangle-list": "Triangle", "triangle-strip": "TriangleStrip"}
_ADDRESS = {"clamp-to-edge": "ClampToEdge", "repeat": "Repeat", "mirror-repeat": "MirrorRepeat"}


def _mtl(prefix: str, name: str) -> int:
    return getattr(Metal, prefix + name)


def _bytes(data: Any) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if hasattr(data, "tobytes"):              # numpy, array.array
        return data.tobytes()
    return bytes(memoryview(data))


class Buffer:
    """GPU memory the CPU can write: vertices, indices, uniforms, storage."""

    def __init__(self, device: "MetalDevice", size: int, usage: str) -> None:
        self.size, self.usage = size, usage
        self.mtl = device._device.newBufferWithLength_options_(
            max(16, size), Metal.MTLResourceStorageModeShared)

    def write(self, data: Any, offset: int = 0) -> None:
        raw = _bytes(data)
        if offset < 0 or offset + len(raw) > self.size:
            raise GpuError(f"{len(raw)} bytes at {offset} do not fit a buffer of {self.size}")
        view = self.mtl.contents().as_buffer(self.mtl.length())
        view[offset:offset + len(raw)] = raw


class Texture:
    """A 2D texture, or 3D when ``depth`` > 1: sampled, rendered into, or both
    (``usage``), with ``mip_levels`` levels."""

    def __init__(self, device: "MetalDevice", width: int, height: int, format: str,
                 usage: "frozenset[str]", depth: int = 1, mip_levels: int = 1) -> None:
        self.width, self.height, self.format, self.usage = width, height, format, usage
        self.depth, self.mip_levels = depth, mip_levels
        self.dimension = "3d" if depth > 1 else "2d"
        desc = Metal.MTLTextureDescriptor.alloc().init()
        desc.setTextureType_(Metal.MTLTextureType3D if depth > 1 else Metal.MTLTextureType2D)
        desc.setPixelFormat_(_mtl("MTLPixelFormat", _TEXTURE_FORMATS[format]))
        desc.setWidth_(width)
        desc.setHeight_(height)
        desc.setDepth_(depth)
        desc.setMipmapLevelCount_(mip_levels)
        flags = 0
        if "sampled" in usage:
            flags |= Metal.MTLTextureUsageShaderRead
        if "render" in usage:
            flags |= Metal.MTLTextureUsageRenderTarget
        if "storage" in usage:
            flags |= Metal.MTLTextureUsageShaderWrite | Metal.MTLTextureUsageShaderRead
        desc.setUsage_(flags)
        desc.setStorageMode_(Metal.MTLStorageModePrivate)
        self.mtl = device._device.newTextureWithDescriptor_(desc)
        if self.mtl is None:
            raise GpuError(f"Metal made no {width}x{height} {format} texture")

    @classmethod
    def wrap(cls, mtl: Any, format: str, usage: "Iterable[str]" = ("render",)) -> "Texture":
        """A texture made elsewhere (a CAMetalLayer drawable's), used as one of ours."""
        self = cls.__new__(cls)
        self.width, self.height = int(mtl.width()), int(mtl.height())
        self.format, self.usage, self.mtl = format, frozenset(usage), mtl
        self.depth, self.mip_levels, self.dimension = 1, 1, "2d"
        return self


_MIP_FILTERS = {"none": "NotMipmapped", "nearest": "Nearest", "linear": "Linear"}


class Sampler:
    def __init__(self, device: "MetalDevice", filter: str, address: Any,
                 mipmap_filter: str = "none") -> None:
        if filter not in ("nearest", "linear"):
            raise GpuError(f"filter {filter!r} is not nearest or linear")
        if mipmap_filter not in _MIP_FILTERS:
            raise GpuError(f"mipmap_filter {mipmap_filter!r} is not none, nearest or linear")
        # One mode for every axis, or (u, v) or (u, v, w).
        modes = (address,) * 3 if isinstance(address, str) else tuple(address)
        modes = (modes + (modes[-1],) * 3)[:3]
        for m in modes:
            if m not in _ADDRESS:
                raise GpuError(f"address {m!r} is not one of {', '.join(_ADDRESS)}")
        desc = Metal.MTLSamplerDescriptor.alloc().init()
        f = _mtl("MTLSamplerMinMagFilter", filter.capitalize())
        desc.setMinFilter_(f)
        desc.setMagFilter_(f)
        desc.setMipFilter_(_mtl("MTLSamplerMipFilter", _MIP_FILTERS[mipmap_filter]))
        u, v, w = (_mtl("MTLSamplerAddressMode", _ADDRESS[m]) for m in modes)
        desc.setSAddressMode_(u)
        desc.setTAddressMode_(v)
        desc.setRAddressMode_(w)
        self.mtl = device._device.newSamplerStateWithDescriptor_(desc)


class RenderPipeline:
    """Compiled stages, the fixed-function state, and what each stage binds."""

    def __init__(self, vertex: Any, fragment: Any, state: Any, depth: Any,
                 primitive: Primitive, buffers: "list[VertexBufferLayout]",
                 targets: "list[ColorTarget]", depth_stencil: "DepthStencil | None") -> None:
        self.vertex, self.fragment = vertex, fragment
        self.state, self.depth = state, depth
        self.primitive, self.buffers = primitive, buffers
        self.targets, self.depth_stencil = targets, depth_stencil

    def resource(self, name_or_binding: "str | int") -> Any:
        """A resource either stage declares, by block or variable name or binding."""
        for stage in (self.vertex, self.fragment):
            if stage is None:
                continue
            refl = stage.reflection
            found = (refl.resource(0, name_or_binding) if isinstance(name_or_binding, int)
                     else refl.by_name(name_or_binding))
            if found is not None:
                return found
        raise GpuError(f"neither stage declares {name_or_binding!r}")

    def block_size(self, name_or_binding: "str | int") -> int:
        """Bytes a buffer for that block needs (its size rounded up to 16)."""
        return shaderc.block_size(self.resource(name_or_binding))

    def pack(self, name_or_binding: "str | int", values: "Mapping[str, Any]",
             size: "int | None" = None) -> bytes:
        """``values`` laid out for the uniform or storage block named so."""
        return shaderc.pack(self.resource(name_or_binding), values, size)


class RenderPass:
    """Commands into one pass's attachments; :meth:`end` closes it."""

    def __init__(self, encoder: Any, height: int) -> None:
        self._enc = encoder
        self._pipeline: "RenderPipeline | None" = None
        self._bindings: "dict[int, Any]" = {}
        self._index: "tuple[Buffer, str] | None" = None
        self._vertex: "dict[int, Buffer]" = {}

    def set_pipeline(self, pipeline: RenderPipeline) -> None:
        self._pipeline = pipeline
        enc = self._enc
        enc.setRenderPipelineState_(pipeline.state)
        if pipeline.depth is not None:
            enc.setDepthStencilState_(pipeline.depth)
        enc.setCullMode_(_mtl("MTLCullMode", pipeline.primitive.cull_mode.capitalize()))
        enc.setFrontFacingWinding_(Metal.MTLWindingCounterClockwise
                                   if pipeline.primitive.front_face == "ccw"
                                   else Metal.MTLWindingClockwise)

    def set_vertex_buffer(self, slot: int, buffer: Buffer, offset: int = 0) -> None:
        self._vertex[slot] = buffer
        self._enc.setVertexBuffer_offset_atIndex_(buffer.mtl, offset, VERTEX_BUFFER_BASE + slot)

    def set_index_buffer(self, buffer: Buffer, format: str = "uint16") -> None:
        if format not in ("uint16", "uint32"):
            raise GpuError(f"index format {format!r} is not uint16 or uint32")
        self._index = (buffer, format)

    def set_bindings(self, bindings: "Mapping[int, Any]") -> None:
        """Resources by binding number; merged into those set before."""
        self._bindings.update(bindings)

    def _bind(self) -> None:
        p = self._pipeline
        if p is None:
            raise GpuError("draw before set_pipeline")
        for n in range(len(p.buffers)):
            if n not in self._vertex:
                raise GpuError(f"the pipeline reads vertex buffer {n}, which is not set")
        for stage, prefix in ((p.vertex, "Vertex"), (p.fragment, "Fragment")):
            if stage is None:
                continue
            for r in stage.reflection.resources:
                obj = self._bindings.get(r.binding)
                if obj is None:
                    raise GpuError(f"binding {r.binding} ({r.name or r.block}, a {r.kind}) "
                                   f"is not set")
                self._bind_one(prefix, r, obj)

    def _bind_one(self, prefix: str, r: Any, obj: Any) -> None:
        enc = self._enc
        if r.kind == "uniform_buffer" and isinstance(obj, (bytes, bytearray)):
            # Small per-draw values (pipeline.pack's output) go with the
            # command, not through a buffer: each draw keeps its own, where
            # one buffer written twice before a submit would give both draws
            # the last write.
            if len(obj) < r.size:
                raise GpuError(f"binding {r.binding} ({r.block}) needs {r.size} bytes; "
                               f"{len(obj)} given")
            if len(obj) > 4096:
                raise GpuError(f"binding {r.binding} ({r.block}): {len(obj)} bytes is more "
                               f"than a draw carries (4096); use a buffer")
            getattr(enc, f"set{prefix}Bytes_length_atIndex_")(bytes(obj), len(obj), r.binding)
        elif r.kind in ("uniform_buffer", "storage_buffer"):
            if not isinstance(obj, Buffer):
                raise GpuError(f"binding {r.binding} ({r.block}) takes a buffer")
            if obj.size < r.size:
                raise GpuError(f"binding {r.binding} ({r.block}) needs {r.size} bytes; "
                               f"the buffer has {obj.size}")
            getattr(enc, f"set{prefix}Buffer_offset_atIndex_")(obj.mtl, 0, r.binding)
        elif r.kind == "sampled_texture":
            if not (isinstance(obj, tuple) and len(obj) == 2 and isinstance(obj[0], Texture)
                    and isinstance(obj[1], Sampler)):
                raise GpuError(f"binding {r.binding} ({r.name}) takes (texture, sampler)")
            want = "3d" if "3D" in r.type else "2d"
            if obj[0].dimension != want:
                raise GpuError(f"binding {r.binding} ({r.name}) is a {r.type}; "
                               f"the texture is {obj[0].dimension}")
            getattr(enc, f"set{prefix}Texture_atIndex_")(obj[0].mtl, r.binding)
            getattr(enc, f"set{prefix}SamplerState_atIndex_")(obj[1].mtl, r.binding)
        elif r.kind in ("texture", "storage_texture"):
            if not isinstance(obj, Texture):
                raise GpuError(f"binding {r.binding} ({r.name}) takes a texture")
            getattr(enc, f"set{prefix}Texture_atIndex_")(obj.mtl, r.binding)
        elif r.kind == "sampler":
            if not isinstance(obj, Sampler):
                raise GpuError(f"binding {r.binding} ({r.name}) takes a sampler")
            getattr(enc, f"set{prefix}SamplerState_atIndex_")(obj.mtl, r.binding)

    def draw(self, vertex_count: int, instance_count: int = 1, first_vertex: int = 0) -> None:
        self._bind()
        if vertex_count <= 0 or instance_count <= 0:
            return
        self._enc.drawPrimitives_vertexStart_vertexCount_instanceCount_(
            _mtl("MTLPrimitiveType", _TOPOLOGIES[self._pipeline.primitive.topology]),
            first_vertex, vertex_count, instance_count)

    def draw_indexed(self, index_count: int, instance_count: int = 1,
                     first_index: int = 0) -> None:
        self._bind()
        if self._index is None:
            raise GpuError("draw_indexed without set_index_buffer")
        if index_count <= 0 or instance_count <= 0:
            return
        buffer, fmt = self._index
        size = 2 if fmt == "uint16" else 4
        self._enc.drawIndexedPrimitives_indexCount_indexType_indexBuffer_indexBufferOffset_instanceCount_(
            _mtl("MTLPrimitiveType", _TOPOLOGIES[self._pipeline.primitive.topology]),
            index_count, Metal.MTLIndexTypeUInt16 if size == 2 else Metal.MTLIndexTypeUInt32,
            buffer.mtl, first_index * size, instance_count)

    def end(self) -> None:
        self._enc.endEncoding()


class CommandEncoder:
    """One command buffer's worth of passes, submitted with :meth:`MetalDevice.submit`."""

    def __init__(self, device: "MetalDevice", command: Any = None) -> None:
        self._device = device
        # A command buffer made elsewhere (a backend's, watched for GPU
        # failures and timed) may be handed in; else a plain one.
        self.mtl = command if command is not None else device._queue.commandBuffer()

    def begin_render_pass(self, color: "Iterable[ColorAttachment]",
                          depth: "DepthAttachment | None" = None) -> RenderPass:
        desc = Metal.MTLRenderPassDescriptor.renderPassDescriptor()
        height = 0
        for i, a in enumerate(color):
            if not isinstance(a.view, Texture) or "render" not in a.view.usage:
                raise GpuError(f"colour attachment {i} is not a texture made for rendering")
            att = desc.colorAttachments().objectAtIndexedSubscript_(i)
            att.setTexture_(a.view.mtl)
            if a.slice and a.view.dimension != "3d":
                raise GpuError(f"colour attachment {i}: slice {a.slice} of a 2D texture")
            if not 0 <= a.slice < a.view.depth:
                raise GpuError(f"colour attachment {i}: slice {a.slice} of {a.view.depth}")
            if not 0 <= a.level < a.view.mip_levels:
                raise GpuError(f"colour attachment {i}: level {a.level} of {a.view.mip_levels}")
            att.setDepthPlane_(a.slice)
            att.setLevel_(a.level)
            att.setLoadAction_(Metal.MTLLoadActionClear if a.load == "clear"
                               else Metal.MTLLoadActionLoad)
            att.setClearColor_(Metal.MTLClearColorMake(*(float(c) for c in a.clear)))
            att.setStoreAction_(Metal.MTLStoreActionStore if a.store == "store"
                                else Metal.MTLStoreActionDontCare)
            height = a.view.height
        if depth is not None:
            if depth.view.format not in DEPTH_FORMATS:
                raise GpuError("the depth attachment is not a depth texture")
            d = desc.depthAttachment()
            d.setTexture_(depth.view.mtl)
            d.setLoadAction_(Metal.MTLLoadActionClear if depth.load == "clear"
                             else Metal.MTLLoadActionLoad)
            d.setClearDepth_(float(depth.clear))
            d.setStoreAction_(Metal.MTLStoreActionStore if depth.store == "store"
                              else Metal.MTLStoreActionDontCare)
        return RenderPass(self.mtl.renderCommandEncoderWithDescriptor_(desc), height)


class MetalDevice:
    """The GPU device on Metal. Its methods make the objects; see :mod:`puikit.gpu`."""

    backend = "metal"
    target = "msl"

    def __init__(self) -> None:
        if not HAVE_METAL:
            raise GpuError("Metal is not available")
        self._device = Metal.MTLCreateSystemDefaultDevice()
        self._queue = self._device.newCommandQueue()
        self.name = str(self._device.name())

    @property
    def capabilities(self) -> "frozenset[str]":
        return shaderc.CAPABILITIES[self.target]

    # --- objects ---------------------------------------------------------------

    def create_buffer(self, data: Any = None, usage: str = "vertex",
                      size: "int | None" = None) -> Buffer:
        """A buffer holding ``data`` (bytes, array, numpy), or ``size`` zero bytes."""
        if usage not in ("vertex", "index", "uniform", "storage"):
            raise GpuError(f"buffer usage {usage!r} is not vertex, index, uniform or storage")
        if usage == "storage" and "storage_buffer" not in self.capabilities:
            raise GpuError("this device has no storage buffers")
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
        """A texture; ``usage`` of ``sampled``, ``render``, ``storage``.
        ``depth`` > 1 makes it 3D (``sampler3D``; a pass renders one slice).
        ``mip_levels``: a count, or ``"full"`` for the whole chain down to 1x1.
        ``data``: level 0's pixels, rows top first, tightly packed, slice
        after slice; :meth:`generate_mipmaps` fills the levels below."""
        if format not in _TEXTURE_FORMATS:
            raise GpuError(f"texture format {format!r} is not one of "
                           f"{', '.join(_TEXTURE_FORMATS)}")
        usage = frozenset(usage)
        unknown = usage - {"sampled", "render", "storage"}
        if unknown:
            raise GpuError(f"texture usage {', '.join(sorted(unknown))} unknown")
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
        """``address``: one mode, or one per axis ``(u, v)`` / ``(u, v, w)``.
        ``mipmap_filter``: ``none`` (level 0 only), ``nearest``, ``linear``."""
        return Sampler(self, filter, address, mipmap_filter)

    def create_render_pipeline(self, source: str, *, vertex_defines: Any = None,
                               fragment_defines: Any = None,
                               fragment_source: "str | None" = None,
                               buffers: "Iterable[VertexBufferLayout]" = (),
                               targets: "Iterable[ColorTarget]" = (ColorTarget("rgba8unorm"),),
                               primitive: Primitive = Primitive(),
                               depth_stencil: "DepthStencil | None" = None,
                               name: str = "shader") -> RenderPipeline:
        """A render pipeline from GLSL 450: the vertex stage from ``source``
        with ``vertex_defines``, the fragment stage from ``fragment_source``
        (default ``source``) with ``fragment_defines``. Raises
        :class:`GpuError` when the descriptors and the shader disagree."""
        buffers, targets = list(buffers), list(targets)
        validate_pipeline(buffers, targets, primitive, depth_stencil)
        try:
            vs = shaderc.compile_stage(source, "vertex", vertex_defines, (self.target,), name)
            fs = shaderc.compile_stage(fragment_source if fragment_source is not None else source,
                                       "fragment", fragment_defines, (self.target,), name)
        except shaderc.ShaderError as e:
            raise GpuError(str(e)) from e
        for stage in (vs, fs):
            problems = shaderc.unsupported(stage, self.target)
            if problems:
                raise GpuError(f"{name}: " + "; ".join(problems))
            for r in stage.reflection.resources:
                if r.kind in ("uniform_buffer", "storage_buffer") and r.binding >= VERTEX_BUFFER_BASE:
                    raise GpuError(f"{name}: buffer binding {r.binding} ({r.block}) must be "
                                   f"below {VERTEX_BUFFER_BASE} on Metal")
        validate_interface(vs.reflection, fs.reflection, buffers, targets)

        desc = Metal.MTLRenderPipelineDescriptor.alloc().init()
        desc.setLabel_(name)
        desc.setVertexFunction_(self._function(vs, name))
        desc.setFragmentFunction_(self._function(fs, name))
        if buffers:
            vd = Metal.MTLVertexDescriptor.vertexDescriptor()
            for k, layout in enumerate(buffers):
                lay = vd.layouts().objectAtIndexedSubscript_(VERTEX_BUFFER_BASE + k)
                lay.setStride_(layout.stride)
                lay.setStepFunction_(Metal.MTLVertexStepFunctionPerInstance
                                     if layout.step_mode == "instance"
                                     else Metal.MTLVertexStepFunctionPerVertex)
                lay.setStepRate_(1)
                for a in layout.attributes:
                    att = vd.attributes().objectAtIndexedSubscript_(a.location)
                    att.setFormat_(_mtl("MTLVertexFormat", _VERTEX_FORMATS[a.format]))
                    att.setOffset_(a.offset)
                    att.setBufferIndex_(VERTEX_BUFFER_BASE + k)
            desc.setVertexDescriptor_(vd)
        for i, t in enumerate(targets):
            att = desc.colorAttachments().objectAtIndexedSubscript_(i)
            att.setPixelFormat_(_mtl("MTLPixelFormat", _TEXTURE_FORMATS[t.format]))
            if t.blend is not None:
                att.setBlendingEnabled_(True)
                att.setRgbBlendOperation_(_mtl("MTLBlendOperation", _BLEND_OPS[t.blend.color.operation]))
                att.setSourceRGBBlendFactor_(_mtl("MTLBlendFactor", _BLEND_FACTORS[t.blend.color.src_factor]))
                att.setDestinationRGBBlendFactor_(_mtl("MTLBlendFactor", _BLEND_FACTORS[t.blend.color.dst_factor]))
                att.setAlphaBlendOperation_(_mtl("MTLBlendOperation", _BLEND_OPS[t.blend.alpha.operation]))
                att.setSourceAlphaBlendFactor_(_mtl("MTLBlendFactor", _BLEND_FACTORS[t.blend.alpha.src_factor]))
                att.setDestinationAlphaBlendFactor_(_mtl("MTLBlendFactor", _BLEND_FACTORS[t.blend.alpha.dst_factor]))
        depth = None
        if depth_stencil is not None:
            desc.setDepthAttachmentPixelFormat_(
                _mtl("MTLPixelFormat", _TEXTURE_FORMATS[depth_stencil.format]))
            dd = Metal.MTLDepthStencilDescriptor.alloc().init()
            dd.setDepthCompareFunction_(_mtl("MTLCompareFunction",
                                             _COMPARES[depth_stencil.depth_compare]))
            dd.setDepthWriteEnabled_(bool(depth_stencil.depth_write))
            depth = self._device.newDepthStencilStateWithDescriptor_(dd)
        state, error = self._device.newRenderPipelineStateWithDescriptor_error_(desc, None)
        if state is None:
            raise GpuError(f"{name}: Metal refused the pipeline: {error}")
        return RenderPipeline(vs, fs, state, depth, primitive, buffers, targets, depth_stencil)

    def _function(self, compiled: Any, name: str) -> Any:
        library, error = self._device.newLibraryWithSource_options_error_(
            compiled.sources[self.target], None, None)
        if library is None:
            raise GpuError(f"{name} ({compiled.stage}): Metal did not compile the "
                           f"translated source: {error}")
        return library.newFunctionWithName_(compiled.entry[self.target])

    # --- commands --------------------------------------------------------------

    def create_command_encoder(self) -> CommandEncoder:
        return CommandEncoder(self)

    def submit(self, encoder: CommandEncoder, wait: bool = False) -> None:
        encoder.mtl.commit()
        if wait:
            encoder.mtl.waitUntilCompleted()

    @staticmethod
    def _level_size(texture: Texture, level: int) -> "tuple[int, int, int]":
        if not 0 <= level < texture.mip_levels:
            raise GpuError(f"level {level} of a texture with {texture.mip_levels}")
        return (max(1, texture.width >> level), max(1, texture.height >> level),
                max(1, texture.depth >> level))

    def write_texture(self, texture: Texture, data: Any, level: int = 0) -> None:
        """Replace one level's pixels: rows top first, tightly packed, slice
        after slice for a 3D texture."""
        bpp = TEXTURE_FORMATS[texture.format]
        w, h, d = self._level_size(texture, level)
        raw = _bytes(data)
        want = w * h * d * bpp
        if len(raw) != want:
            raise GpuError(f"{len(raw)} bytes for level {level} ({w}x{h}x{d}) of a "
                           f"{texture.format} texture, which takes {want}")
        staging = self._device.newBufferWithBytes_length_options_(
            raw, len(raw), Metal.MTLResourceStorageModeShared)
        cmd = self._queue.commandBuffer()
        blit = cmd.blitCommandEncoder()
        blit.copyFromBuffer_sourceOffset_sourceBytesPerRow_sourceBytesPerImage_sourceSize_toTexture_destinationSlice_destinationLevel_destinationOrigin_(
            staging, 0, w * bpp, w * h * bpp, Metal.MTLSizeMake(w, h, d), texture.mtl, 0,
            level, Metal.MTLOriginMake(0, 0, 0))
        blit.endEncoding()
        cmd.commit()

    def generate_mipmaps(self, texture: Texture) -> None:
        """Fill levels 1.. from level 0 (on the GPU, after what was submitted)."""
        if texture.mip_levels < 2:
            return
        cmd = self._queue.commandBuffer()
        blit = cmd.blitCommandEncoder()
        blit.generateMipmapsForTexture_(texture.mtl)
        blit.endEncoding()
        cmd.commit()

    def read_texture(self, texture: Texture, level: int = 0, slice: int = 0) -> bytes:
        """One level's pixels (one slice of a 3D texture) once the GPU has
        finished what was submitted before: rows top first, tightly packed,
        in its own format."""
        bpp = TEXTURE_FORMATS[texture.format]
        w, h, d = self._level_size(texture, level)
        if not 0 <= slice < d:
            raise GpuError(f"slice {slice} of {d}")
        size = w * h * bpp
        out = self._device.newBufferWithLength_options_(size, Metal.MTLResourceStorageModeShared)
        cmd = self._queue.commandBuffer()
        blit = cmd.blitCommandEncoder()
        blit.copyFromTexture_sourceSlice_sourceLevel_sourceOrigin_sourceSize_toBuffer_destinationOffset_destinationBytesPerRow_destinationBytesPerImage_(
            texture.mtl, 0, level, Metal.MTLOriginMake(0, 0, slice),
            Metal.MTLSizeMake(w, h, 1), out, 0, w * bpp, size)
        blit.endEncoding()
        cmd.commit()
        cmd.waitUntilCompleted()
        return bytes(out.contents().as_buffer(size))
