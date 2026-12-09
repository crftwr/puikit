"""GPU renderer for the :class:`~puikit.background.Shader` background kind.

Split out of ``macos_backend`` for two reasons: it is the only place in PuiKit that
touches Metal, and — because it can render to an offscreen texture as readily as to
a layer — it is testable with no window at all (see ``tests/test_metal_background.py``).

The pipeline is deliberately minimal: the vertex stage in
:data:`~puikit.background.SHADER_PRELUDE` covers the viewport with one triangle, so
a pass is a single three-vertex draw and all the work is the app's fragment
functions. A geometry pass (``Pass.vertex``, @preview) brings its own vertex
function, drawn instanced with no vertex buffer, under its own blend and depth
(a pipeline per pass shape: ``_bg_graph.pipeline_key``). A scene with passes (:class:`~puikit.background.Pass`) runs them in
order through its targets; ``_bg_graph`` has already checked the graph and turned
its names into slots, so this module only allocates, binds and draws.

Import is guarded: a machine without PyObjC's Metal bindings leaves ``HAVE_METAL``
false and the backend falls back to reporting the capability as unsupported.
"""

from __future__ import annotations

import collections
import ctypes
import sys
import threading
import time
from typing import Any

from . import _bg_graph
from ._bg_textures import TextureLoad
from ._frame_gate import FrameGate
from ._pass_times import PassTimes

try:
    import Metal
    import objc
    HAVE_METAL = True
except ImportError:  # pragma: no cover - depends on the PyObjC install
    Metal = None
    HAVE_METAL = False

try:
    from Foundation import NSLog
except ImportError:  # pragma: no cover - depends on the PyObjC install
    NSLog = None

#: Uniform buffer size in bytes. Fifteen floats are used (the ``seed`` trio is
#: the last three); the struct is padded to 64 by its 16-byte alignment, matching
#: ``BackgroundUniforms`` in the prelude. Change one, change the other.
UNIFORM_BYTES = 64

#: Layer/texture pixel format. BGRA8 is what CAMetalLayer uses by default and what
#: the offscreen test target uses, so one pipeline serves both paths.
PIXEL_FORMAT = 80  # MTLPixelFormatBGRA8Unorm

#: ``Target.format`` as Metal pixel formats.
TARGET_FORMATS = {"rgba16f": 115, "rgba8": 70}   # RGBA16Float, RGBA8Unorm

#: The depth buffer beside a target with ``Target.depth``.
DEPTH_FORMAT = 252      # MTLPixelFormatDepth32Float

#: ``Pass.primitive`` as ``MTLPrimitiveType``.
PRIMITIVES = {"points": 0, "lines": 1, "line_strip": 2, "triangles": 3, "triangle_strip": 4}

#: ``Pass.blend`` as (rgb op, rgb source, rgb destination, alpha op, alpha
#: source, alpha destination): MTLBlendOperation Add 0 / Max 4, MTLBlendFactor
#: Zero 0 / One 1 / OneMinusSourceAlpha 5. GL's for max ignore the factors;
#: Metal's do too.
BLENDS = {
    "over": (0, 1, 5, 0, 0, 1),
    "add": (0, 1, 1, 0, 0, 1),
    "max": (4, 1, 1, 4, 1, 1),
    "add_max": (0, 1, 1, 4, 1, 1),
}

#: Texture upload formats: the decoder hands over RGBA8; the sRGB variant makes
#: the sampler return linear values for a colour photograph.
_TEX_FORMAT = 70        # MTLPixelFormatRGBA8Unorm
_TEX_FORMAT_SRGB = 71   # MTLPixelFormatRGBA8Unorm_sRGB

_ADDRESS = {"repeat": 2, "clamp": 0}   # MTLSamplerAddressModeRepeat / ClampToEdge

_OUT_ERROR = {"type": b"^@", "type_modifier": b"o"}

#: Every Metal ``new*`` method this module calls, with the arguments of its PyObjC
#: metadata. These return an object the caller owns, but PyObjC's Metal metadata
#: does not say so: it retains the result again and the object can never be freed
#: (xefm#852, a per-frame uniform buffer and every window-sized target on a resize).
#: Registering a selector replaces its metadata rather than merging, which is why
#: the arguments are repeated: without them an ``error:`` stops being returned.
#: A new ``new*`` call goes here too; a test holds the list to the calls.
_NEW_SELECTORS = {
    b"newCommandQueue": {},
    b"newFunctionWithName:": {2: {"type": b"@"}},
    b"newLibraryWithSource:options:error:": {2: {"type": b"@"}, 3: {"type": b"@"},
                                             4: _OUT_ERROR},
    b"newRenderPipelineStateWithDescriptor:error:": {2: {"type": b"@"}, 3: _OUT_ERROR},
    b"newTextureWithDescriptor:": {2: {"type": b"@"}},
    b"newBufferWithBytes:length:options:": {
        2: {"type": b"^v", "type_modifier": b"n", "c_array_length_in_arg": 3},
        3: {"type": b"Q"},
        4: {"type": b"Q"},
    },
    b"newSamplerStateWithDescriptor:": {2: {"type": b"@"}},
    b"newDepthStencilStateWithDescriptor:": {2: {"type": b"@"}},
}

if HAVE_METAL:
    for _selector, _arguments in _NEW_SELECTORS.items():
        objc.registerMetaDataForSelector(b"NSObject", _selector, {
            "required": True,
            "retval": {"type": b"@", "already_retained": True},
            "arguments": _arguments,
        })


#: ``MTLCommandEncoderErrorState`` by value, for the failure report.
_ENCODER_STATES = {0: "unknown", 1: "completed", 2: "affected", 3: "pending",
                   4: "FAULTED"}

#: How many GPU frame times the watch keeps, to show what led up to a failure.
GPU_HISTORY = 30

#: Full failure reports written before the watch only counts them: once macOS
#: refuses a process's submissions every later buffer fails too (xefm#892).
GPU_REPORT_LIMIT = 3

#: ``MTLCommandBufferError`` codes after which this process must not submit the
#: scene again: a hang (2, "timeout", which is also what macOS calls a GPU hang),
#: a page fault (3), submissions refused (4), the device removed (11), the shader
#: stack overflowed (12). Drawing on after a hang is what makes macOS refuse the
#: process for good.
_STOP_CODES = frozenset((2, 3, 4, 11, 12))

#: Any other failure stops the scene only when this many come in a row: one "victim
#: of GPU error/recovery" can be another process's hang.
_STOP_AFTER = 3

#: A GPU time longer than this is not one. macOS leaves ``GPUEndTime`` at the
#: largest tick count for a buffer it aborted, which read as 6147620589388 ms.
_MAX_GPU_SECONDS = 3600.0


class GpuWatch:
    """Watches every command buffer this renderer commits (xefm#892).

    A failed buffer used to leave no trace: the layer kept its last frame and
    the background looked frozen. Each buffer now carries a completion handler
    that records its GPU time and, when the buffer failed, writes a report: the
    error, the state of each labelled pass (which one faulted, which were only
    caught up in it), the frame's scene time and size, and the GPU times of the
    frames before it. The report goes to stderr and to the unified log (NSLog),
    which survives a GUI app launched without a terminal.

    It also decides when drawing has to stop: :attr:`stopped` becomes the reason
    once a buffer fails in a way that must not be repeated (``_STOP_CODES``), or
    several fail in a row, and ``on_stop`` is called once. :meth:`reset` clears it
    for a new scene; a buffer of the scene before then no longer counts.

    The handler runs on a Metal thread, so it only appends and formats; nothing
    here touches the renderer's state, and ``on_stop`` must not either (the
    backend's hops to the main thread).
    """

    def __init__(self, sink: Any = None) -> None:
        self._history: "collections.deque[float]" = collections.deque(maxlen=GPU_HISTORY)
        #: (fraction, ms) of frames rendered with a fraction, until taken.
        self.timings: "collections.deque[tuple[float, float]]" = collections.deque(maxlen=64)
        self._lock = threading.Lock()
        self._generation = 0
        self._in_a_row = 0
        self.failures = 0
        self.stopped: str | None = None
        self.on_stop: Any = None
        #: Repeated in every report: the GPU and the scene's label.
        self.gpu = ""
        self.scene = ""
        self._sink = sink if sink is not None else _report

    def reset(self, scene: str = "") -> None:
        """Forget the failures of the scene before: a new one is about to draw."""
        with self._lock:
            self._generation += 1
            self._in_a_row = 0
            self.stopped = None
            self.scene = scene

    def take_timings(self) -> "list[tuple[float, float]]":
        """``(fraction, ms)`` of the frames timed since the last call: the GPU
        time of each frame rendered with a ``fraction`` (_render_scale)."""
        with self._lock:
            out = list(self.timings)
            self.timings.clear()
        return out

    def command_buffer(self, queue: Any, label: str, **context: Any) -> Any:
        """A new command buffer from ``queue`` named ``label``, with per-encoder
        error status on and the completion handler attached. ``context`` (scene
        time, size, ...) is repeated in a failure report."""
        desc = Metal.MTLCommandBufferDescriptor.alloc().init()
        desc.setErrorOptions_(Metal.MTLCommandBufferErrorOptionEncoderExecutionStatus)
        command = queue.commandBufferWithDescriptor_(desc)
        command.setLabel_(label)
        generation = self._generation
        command.addCompletedHandler_(
            lambda done: self.completed(done, context, generation))
        return command

    def completed(self, command: Any, context: "dict[str, Any]",
                  generation: "int | None" = None) -> None:
        """The completion handler: record the GPU time, report a failure, and stop
        the scene over one that must not be repeated. ``generation`` is the one
        the buffer was made in (the current one by default)."""
        seconds = command.GPUEndTime() - command.GPUStartTime()
        timed = 0.0 < seconds < _MAX_GPU_SECONDS
        if command.status() != Metal.MTLCommandBufferStatusError:
            with self._lock:               # list(self._history) below copies it
                self._history.append(seconds * 1000.0 if timed else 0.0)
                if timed and "fraction" in context:
                    self.timings.append((context["fraction"], seconds * 1000.0))
                if generation is None or generation == self._generation:
                    self._in_a_row = 0
            return
        error = command.error()
        code = _error_code(error)
        stop = None
        with self._lock:
            self.failures += 1
            count = self.failures
            history = list(self._history)
            scene = self.scene
            if generation is None or generation == self._generation:
                self._in_a_row += 1
                if self.stopped is None and (code in _STOP_CODES
                                             or self._in_a_row >= _STOP_AFTER):
                    stop = self.stopped = _describe_error(error)
        if count <= GPU_REPORT_LIMIT:
            self._write(command, error, context, count, scene, history,
                        f"{seconds * 1000.0:.1f}" if timed else "n/a (aborted)")
        if stop is not None:
            self._sink([f"background scene {scene or '(unnamed)'} stopped after a GPU "
                        f"failure; the plain backdrop is shown instead ({stop})"])
            if self.on_stop is not None:
                self.on_stop()

    def _write(self, command: Any, error: Any, context: "dict[str, Any]", count: int,
               scene: str, history: "list[float]", gpu_ms: str) -> None:
        lines = [f"GPU command buffer failed #{count} ({command.label()}): "
                 + _describe_error(error)]
        lines.append(f"  scene: {scene or '(unnamed)'}, GPU: {self.gpu or '(unknown)'}")
        if context:
            lines.append("  frame: " + ", ".join(f"{k}={_short(v)}"
                                                 for k, v in context.items()))
        lines.append(f"  GPU ms of this buffer: {gpu_ms}")
        for info in _encoder_infos(error):
            lines.append(f"  pass {info[0]!r}: {info[1]}")
        lines.append("  GPU ms of the frames before: "
                     + (" ".join(f"{ms:.1f}" for ms in history) or "(none)"))
        if count == GPU_REPORT_LIMIT:
            lines.append("  (further failures are not reported)")
        self._sink(lines)


def _short(value: Any) -> str:
    return f"{value:.2f}" if isinstance(value, float) else str(value)


def _error_code(error: Any) -> int:
    """The ``MTLCommandBufferError`` code, or 0 when there is none to read."""
    try:
        return int(error.code())
    except Exception:  # noqa: BLE001 - a report must never raise
        return 0


def _describe_error(error: Any) -> str:
    if error is None:
        return "no error object"
    try:
        return (f"{error.domain()} code {int(error.code())}: "
                f"{error.localizedDescription()}")
    except Exception as e:  # noqa: BLE001 - a report must never raise
        return f"(error not readable: {e})"


def _encoder_infos(error: Any) -> "list[tuple[str, str]]":
    """(label, state) of each encoder in a failed buffer, from the error's
    ``MTLCommandBufferEncoderInfoErrorKey``; empty when the OS gave none."""
    if error is None:
        return []
    try:
        infos = error.userInfo().get(Metal.MTLCommandBufferEncoderInfoErrorKey) or []
        out = []
        for info in infos:
            state = _ENCODER_STATES.get(int(info.errorState()), str(info.errorState()))
            signposts = list(info.debugSignposts() or [])
            label = str(info.label())
            out.append((label + (f" {signposts}" if signposts else ""), state))
        return out
    except Exception as e:  # noqa: BLE001 - a report must never raise
        return [("(encoder info not readable)", str(e))]


def _report(lines: "list[str]") -> None:
    """Write a failure report to stderr and to the unified log."""
    for line in lines:
        try:
            sys.stderr.write(f"[puikit] {line}\n")
        except Exception:  # noqa: BLE001 - stderr may be gone at exit
            pass
        if NSLog is not None:
            NSLog("[puikit] %@", line)


def _rgba(color: "tuple[int, int, int] | None", default: float = 0.0
          ) -> "tuple[float, float, float, float]":
    """A 0..255 RGB triple as 0..1 RGBA, or an opaque ``default`` grey if ``None``."""
    if color is None:
        return (default, default, default, 1.0)
    r, g, b = color[0], color[1], color[2]
    return (r / 255.0, g / 255.0, b / 255.0, 1.0)


class MetalBackground:
    """Compiles one shader and draws it, to a layer's drawable or to a texture.

    Holds the device, command queue and compiled pipelines. ``set_shader`` is the
    only expensive call (it invokes the Metal compiler) and is made once per
    background change, not per frame; ``render`` is then a buffer write and a
    draw per pass.
    """

    def __init__(self) -> None:
        self._device = Metal.MTLCreateSystemDefaultDevice() if HAVE_METAL else None
        self._queue = self._device.newCommandQueue() if self._device is not None else None
        self.gpu_watch = GpuWatch()
        if self._device is not None:
            self.gpu_watch.gpu = str(self._device.name())
        self._shader = None
        self._error: str | None = None
        # The resolved graph and a pipeline per (entry, output format); None
        # when there is nothing to draw.
        self._plan: "_bg_graph.Plan | None" = None
        self._pipes: "dict[tuple, Any]" = {}
        self._translated = False            # functions named as _glsl_dialects names them
        self._depth_states: "dict[bool, Any]" = {}
        # The depth buffers of targets with Target.depth, by target index.
        self._depths: "dict[int, Any]" = {}
        # Textures: the decode in flight (or done), what it was for, and the GPU
        # objects once uploaded. Kept across set_shader calls that name the same
        # textures, so re-applying a theme neither re-decodes nor re-uploads.
        self._load: TextureLoad | None = None
        self._texture_key: tuple = ()
        self._textures: "list[Any] | None" = []
        self._samplers: "list[Any]" = []
        self._texture_failed = False
        # Targets: those of an absolute size live as long as the graph, those
        # sized from the drawable are rebuilt when it changes size.
        self._fixed: "dict[int, Any]" = {}
        self._sized: "dict[int, Any]" = {}
        self._sized_for: tuple[int, int] = (0, 0)
        self._target_sampler = None
        # The bake: every (step, slice) of the once passes, and how far it got.
        self._bake_work: list = []
        self._bake_next = 0
        self._gate = FrameGate()            # see _too_soon
        self._fraction = 1.0                # this frame's (render_to_layer)
        #: The part of the drawable the last frame drew, in pixels.
        self.drawn: "tuple[float, float]" = (0.0, 0.0)
        #: Tag every frame's GPU time with its fraction, not only partial ones.
        self.timed = False
        #: Clear to transparent, not to the scene's backdrop: a foreground,
        #: drawn over the UI, where alpha 0 shows what is under it.
        self.transparent = False
        #: Each frame pass timed (PUIKIT_PASS_TIMES, _pass_times), or None.
        self.pass_times: "PassTimes | None" = PassTimes.from_env()

    @property
    def available(self) -> bool:
        """True when Metal is usable — bindings present and a device exists."""
        return self._device is not None and self._queue is not None

    @property
    def device(self) -> Any:
        """The Metal device, so the backend can hand it to a CAMetalLayer."""
        return self._device

    @property
    def error(self) -> str | None:
        """Compiler diagnostics from the last failed :meth:`set_shader`, else None."""
        return self._error

    def set_shader(self, shader: Any) -> bool:
        """Compile ``shader`` and build a pipeline per pass. Returns success.

        A failure leaves the renderer with nothing to draw, so :meth:`render`
        becomes a no-op and the frame shows the backdrop alone — a shader with a
        typo, or a graph that does not hold together, costs a blank background
        and an error string, not a crash. Re-setting the same source and graph
        is a no-op (baked targets included), so a theme switch that keeps the
        background does not recompile -- and does not bring back a scene the GPU
        failed on (``gpu_watch.stopped``); a different one gets a new chance.
        """
        if not self.available or shader is None:
            self._plan = None
            return False
        old = self._shader
        if (old is not None and self._plan is not None and shader.source == old.source
                and (shader.source or shader.source_glsl == old.source_glsl)
                and shader.targets == old.targets and shader.passes == old.passes):
            self._shader = shader          # params may differ; pipelines are reusable
            self._sync_textures(shader)
            return True
        self._shader = shader
        self.gpu_watch.reset(getattr(shader, "label", ""))
        self._plan = None
        self._pipes = {}
        self._fixed, self._sized, self._sized_for, self._depths = {}, {}, (0, 0), {}
        self._error = None

        plan = _bg_graph.plan(shader)
        if plan.error:
            self._error = plan.error
            return False
        library, err = self._device.newLibraryWithSource_options_error_(
            shader.program, None, None)
        if library is None:
            self._error = str(err)
            return False
        self._translated = not shader.source
        for step in plan.once + plan.frame:
            key = _bg_graph.pipeline_key(plan, step, self._translated)
            if key in self._pipes:
                continue
            pipe = self._build_pipeline(library, key)
            if pipe is None:
                return False
            self._pipes[key] = pipe
        if plan.targets and self._target_sampler is None:
            from ..background import ShaderTexture
            self._target_sampler = self._sampler(ShaderTexture("", wrap_u="clamp",
                                                               wrap_v="clamp", mipmaps=False))
        self._plan = plan
        self._sync_textures(shader)
        for j, target in enumerate(plan.targets):
            if target.size is not None:
                self._fixed[j] = self._make_target(target, *target.extent(0, 0), j)
        self._bake_work = _bg_graph.once_work(plan)
        self._bake_next = 0
        return True

    def _build_pipeline(self, library: Any, key: tuple) -> Any:
        """One pipeline state for a ``_bg_graph.pipeline_key``, or record the
        error and return ``None``."""
        vertex_name, fragment_name, fmt, depth, blend = key
        functions = []
        for name in (vertex_name or "puikit_bg_vertex", fragment_name):
            function = library.newFunctionWithName_(name)
            if function is None:
                self._error = f"shader does not define {name}()"
                return None
            functions.append(function)
        desc = Metal.MTLRenderPipelineDescriptor.alloc().init()
        desc.setVertexFunction_(functions[0])
        desc.setFragmentFunction_(functions[1])
        color = desc.colorAttachments().objectAtIndexedSubscript_(0)
        color.setPixelFormat_(PIXEL_FORMAT if fmt is None else TARGET_FORMATS[fmt])
        if blend in BLENDS:
            rgb_op, rgb_src, rgb_dst, a_op, a_src, a_dst = BLENDS[blend]
            color.setBlendingEnabled_(True)
            color.setRgbBlendOperation_(rgb_op)
            color.setSourceRGBBlendFactor_(rgb_src)
            color.setDestinationRGBBlendFactor_(rgb_dst)
            color.setAlphaBlendOperation_(a_op)
            color.setSourceAlphaBlendFactor_(a_src)
            color.setDestinationAlphaBlendFactor_(a_dst)
        if depth:
            desc.setDepthAttachmentPixelFormat_(DEPTH_FORMAT)
        pipeline, err = self._device.newRenderPipelineStateWithDescriptor_error_(desc, None)
        if pipeline is None:
            self._error = str(err)
        return pipeline

    def _depth_state(self, test: bool) -> Any:
        """Less-than with writes (``Pass.depth``), or neither."""
        if test not in self._depth_states:
            desc = Metal.MTLDepthStencilDescriptor.alloc().init()
            desc.setDepthCompareFunction_(Metal.MTLCompareFunctionLess if test
                                          else Metal.MTLCompareFunctionAlways)
            desc.setDepthWriteEnabled_(test)
            self._depth_states[test] = self._device.newDepthStencilStateWithDescriptor_(desc)
        return self._depth_states[test]

    # --- targets ---------------------------------------------------------------

    def _make_target(self, target: Any, width: int, height: int, depth: int, j: int) -> Any:
        """Target ``j``'s texture, and its depth buffer (``Target.depth``, 2D)
        into ``_depths``."""
        if getattr(target, "depth", False) and not target.is_3d:
            desc = Metal.MTLTextureDescriptor.texture2DDescriptorWithPixelFormat_width_height_mipmapped_(
                DEPTH_FORMAT, width, height, False)
            desc.setUsage_(Metal.MTLTextureUsageRenderTarget)
            desc.setStorageMode_(Metal.MTLStorageModePrivate)
            self._depths[j] = self._device.newTextureWithDescriptor_(desc)
        desc = Metal.MTLTextureDescriptor.alloc().init()
        desc.setTextureType_(Metal.MTLTextureType3D if target.is_3d else Metal.MTLTextureType2D)
        desc.setPixelFormat_(TARGET_FORMATS[target.format])
        desc.setWidth_(width)
        desc.setHeight_(height)
        desc.setDepth_(depth)
        desc.setUsage_(Metal.MTLTextureUsageRenderTarget | Metal.MTLTextureUsageShaderRead)
        desc.setStorageMode_(Metal.MTLStorageModePrivate)
        return self._device.newTextureWithDescriptor_(desc)

    def _ensure_targets(self, width: int, height: int) -> None:
        """The targets sized from the drawable, rebuilt only when it changes."""
        if self._sized_for == (width, height):
            return
        self._sized = {j: self._make_target(t, *t.extent(width, height), j)
                       for j, t in enumerate(self._plan.targets) if t.size is None}
        self._sized_for = (width, height)

    def _target_texture(self, j: int) -> Any:
        return self._fixed[j] if j in self._fixed else self._sized[j]

    def _in_use(self, j: int, extent: tuple) -> tuple:
        """The part of target ``j`` this frame draws: all of an absolute one,
        ``fraction`` of a drawable-sized one."""
        if j in self._fixed or self._fraction >= 1.0:
            return extent
        return (extent[0] * self._fraction, extent[1] * self._fraction, extent[2])

    @property
    def settled(self) -> bool:
        """Compiled, textures on the GPU, once passes baked: a frame now is a
        frame of the scene, worth timing. Asking moves that along as a frame
        would (a decoded texture uploaded, a few bake slices), drawing nothing,
        as the Direct3D twin's does: the backend waits for this before it
        measures the scene, and draws no frame of it until it has, so a scene
        with once passes (xefm's Crystal) otherwise never baked and never
        appeared."""
        if self._plan is None or not self.available or not self._textures_ready(False):
            return False
        if self._bake_next >= len(self._bake_work):
            return True
        command = self.gpu_watch.command_buffer(self._queue, "bake")
        done = self._bake(command, self._uniforms(1.0, 1.0, 0.0), False)
        command.commit()
        return done

    # --- passes ----------------------------------------------------------------

    def _bake(self, command: Any, uniforms: bytes, block: bool) -> bool:
        """Run the next slices of the once passes into ``command``; True once all
        are done. A few a frame, so setting the background never stalls the frame
        it lands in — or all of them, on the window-free path."""
        budget = len(self._bake_work) if block else _bg_graph.BAKE_SLICES_PER_FRAME
        while budget > 0 and self._bake_next < len(self._bake_work):
            step, z = self._bake_work[self._bake_next]
            self._run(command, step, self._fixed[step.output], z, uniforms, None)
            self._bake_next += 1
            budget -= 1
        return self._bake_next >= len(self._bake_work)

    def _run(self, command: Any, step: Any, output: Any, slice_: int, uniforms: bytes,
             clear: "tuple | None") -> None:
        """One pass: ``step``'s pipeline over ``output`` (slice ``slice_`` of a 3D
        one), its inputs bound from slot 0. ``clear`` clears the output first —
        the screen, to the backdrop — where a target is not loaded at all, since
        a fullscreen pass writes every texel."""
        textures, samplers, extents = [], [], []
        for kind, i in step.inputs:
            if kind == "texture":
                tex = self._textures[i]
                textures.append(tex)
                samplers.append(self._samplers[i])
                extents.append((int(tex.width()), int(tex.height()), 1))
            else:
                tex = self._target_texture(i)
                textures.append(tex)
                samplers.append(self._target_sampler)
                full = (int(tex.width()), int(tex.height()), int(tex.depth()))
                part = self._in_use(i, full)
                extents.append((*part, part[0] / full[0] if full[0] else 1.0))
        full = (int(output.width()), int(output.height()), int(output.depth()))
        size = full if step.output is not None and step.output in self._fixed else (
            full[0] * self._fraction, full[1] * self._fraction, full[2])
        mesh = bool(step.vertex)
        descriptor = Metal.MTLRenderPassDescriptor.renderPassDescriptor()
        attachment = descriptor.colorAttachments().objectAtIndexedSubscript_(0)
        attachment.setTexture_(output)
        if size[2] > 1:
            attachment.setDepthPlane_(slice_)
        if step.clear:
            attachment.setLoadAction_(Metal.MTLLoadActionClear)
            attachment.setClearColor_(Metal.MTLClearColorMake(0.0, 0.0, 0.0, 0.0))
        elif clear is not None:
            attachment.setLoadAction_(Metal.MTLLoadActionClear)
            attachment.setClearColor_(Metal.MTLClearColorMake(*clear))
        elif mesh:
            # Geometry covers only part of the target: keep what it holds.
            attachment.setLoadAction_(Metal.MTLLoadActionLoad)
        else:
            attachment.setLoadAction_(Metal.MTLLoadActionDontCare)
        attachment.setStoreAction_(Metal.MTLStoreActionStore)
        depth = None if step.output is None or size[2] > 1 else self._depths.get(step.output)
        if depth is not None:
            d = descriptor.depthAttachment()
            d.setTexture_(depth)
            d.setLoadAction_(Metal.MTLLoadActionClear if step.clear else Metal.MTLLoadActionLoad)
            d.setClearDepth_(1.0)
            d.setStoreAction_(Metal.MTLStoreActionStore)
        encoder = command.renderCommandEncoderWithDescriptor_(descriptor)
        encoder.setLabel_(_bg_graph.step_label(self._plan, step)
                          + (f"[{slice_}]" if size[2] > 1 else ""))
        encoder.setRenderPipelineState_(
            self._pipes[_bg_graph.pipeline_key(self._plan, step, self._translated)])
        if depth is not None:
            encoder.setDepthStencilState_(self._depth_state(step.depth))
        if size != full:
            # Only the top-left part (render_to_layer's fraction).
            encoder.setViewport_(Metal.MTLViewport(0.0, 0.0, float(size[0]), float(size[1]), 0.0, 1.0))
        pass_uniforms = _bg_graph.pass_uniforms(step, size, slice_, extents)
        for index, data in ((0, uniforms), (1, pass_uniforms)):
            buffer = self._device.newBufferWithBytes_length_options_(data, len(data), 0)
            encoder.setFragmentBuffer_offset_atIndex_(buffer, 0, index)
            if mesh:
                encoder.setVertexBuffer_offset_atIndex_(buffer, 0, index)
        for i, texture in enumerate(textures):
            encoder.setFragmentTexture_atIndex_(texture, i)
            if mesh:
                encoder.setVertexTexture_atIndex_(texture, i)
        for i, sampler in enumerate(samplers):
            encoder.setFragmentSamplerState_atIndex_(sampler, i)
            if mesh:
                encoder.setVertexSamplerState_atIndex_(sampler, i)
        if not mesh:
            encoder.drawPrimitives_vertexStart_vertexCount_(Metal.MTLPrimitiveTypeTriangle, 0, 3)
        elif step.vertices > 0 and step.instances > 0:
            encoder.drawPrimitives_vertexStart_vertexCount_instanceCount_(
                PRIMITIVES[step.primitive], 0, step.vertices, step.instances)
        encoder.endEncoding()

    # --- textures --------------------------------------------------------------

    def _sync_textures(self, shader: Any) -> None:
        """Start decoding ``shader``'s textures unless they are the ones already
        loaded (or loading)."""
        key = tuple(getattr(shader, "textures", ()) or ())
        if key == self._texture_key:
            return
        self._texture_key = key
        self._texture_failed = False
        self._samplers = []
        self._bake_next = 0                # a bake may read the textures
        if key:
            self._load = TextureLoad(key)
            self._textures = None
        else:
            self._load = None
            self._textures = []

    def _textures_ready(self, block: bool = False) -> bool:
        """True once every texture is on the GPU. Uploads a finished decode here,
        on the thread that draws; ``block`` waits for the decode first (the
        window-free path). A failed load stays failed — the frame shows the
        backdrop — until a different texture set is applied."""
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
        textures, samplers = [], []
        for desc, raster in zip(self._load.textures, self._load.rasters):
            textures.append(self._upload(desc, raster))
            samplers.append(self._sampler(desc))
        self._textures, self._samplers = textures, samplers
        self._load = None          # drop the decoded copies; the GPU has them now
        return True

    def _upload(self, desc: Any, raster: Any) -> Any:
        """One decoded image as a GPU texture, with its mip chain built on the GPU."""
        width, height = raster.width, raster.height
        tdesc = (Metal.MTLTextureDescriptor
                 .texture2DDescriptorWithPixelFormat_width_height_mipmapped_(
                     _TEX_FORMAT_SRGB if desc.srgb else _TEX_FORMAT, width, height,
                     bool(desc.mipmaps)))
        tdesc.setUsage_(Metal.MTLTextureUsageShaderRead)
        texture = self._device.newTextureWithDescriptor_(tdesc)
        texture.replaceRegion_mipmapLevel_withBytes_bytesPerRow_(
            Metal.MTLRegionMake2D(0, 0, width, height), 0, bytes(raster.data), width * 4)
        if desc.mipmaps:
            command = self.gpu_watch.command_buffer(self._queue, "mipmaps")
            blit = command.blitCommandEncoder()
            blit.generateMipmapsForTexture_(texture)
            blit.endEncoding()
            command.commit()
        return texture

    def _sampler(self, desc: Any) -> Any:
        sdesc = Metal.MTLSamplerDescriptor.alloc().init()
        sdesc.setMinFilter_(Metal.MTLSamplerMinMagFilterLinear)
        sdesc.setMagFilter_(Metal.MTLSamplerMinMagFilterLinear)
        sdesc.setMipFilter_(Metal.MTLSamplerMipFilterLinear if desc.mipmaps
                            else Metal.MTLSamplerMipFilterNotMipmapped)
        sdesc.setSAddressMode_(_ADDRESS[desc.wrap_u])
        sdesc.setTAddressMode_(_ADDRESS[desc.wrap_v])
        return self._device.newSamplerStateWithDescriptor_(sdesc)

    def _uniforms(self, width: float, height: float, elapsed: float,
                  fade: float = 1.0, seed: float = 0.0, seed_prev: float | None = None,
                  seed_mix: float = 1.0, pixel_scale: float = 1.0) -> bytes:
        """Pack ``BackgroundUniforms`` for this frame — see UNIFORM_BYTES.

        ``fade`` scales the descriptor's own opacity, which is how an idle scene
        that declares ``idle="fade"`` dissolves away: every scene mixes its colour
        over the ``backdrop`` by this uniform, so 0 renders the bare backdrop.
        """
        shader = self._shader
        buf = ctypes.create_string_buffer(UNIFORM_BYTES)
        f = (ctypes.c_float * (UNIFORM_BYTES // 4)).from_buffer(buf)
        f[0], f[1] = float(width), float(height)
        f[2] = float(elapsed) * float(getattr(shader, "speed", 1.0))
        f[3] = float(getattr(shader, "opacity", 1.0)) * float(fade)
        f[4:8] = _rgba(getattr(shader, "ink", None), 0.85)
        f[8:12] = _rgba(getattr(shader, "backdrop", None), 0.08)
        f[12] = float(seed)
        f[13] = float(seed if seed_prev is None else seed_prev)
        f[14] = float(seed_mix)
        f[15] = float(pixel_scale)
        return bytes(buf)

    def _encode(self, texture: Any, width: float, height: float,
                elapsed: float, fade: float = 1.0, block: bool = False,
                seed: float = 0.0, seed_prev: float | None = None,
                seed_mix: float = 1.0, pixel_scale: float = 1.0,
                fraction: float = 1.0) -> Any:
        """Encode one frame into a command buffer (not committed): every frame
        pass in order, the last into ``texture``. Until the scene's textures are
        on the GPU and its once passes have run — or for good if a texture
        failed — the frame is the bare backdrop."""
        clear = ((0.0, 0.0, 0.0, 0.0) if self.transparent
                 else _rgba(getattr(self._shader, "backdrop", None), 0.08))
        fraction = min(1.0, max(0.05, float(fraction)))
        self._fraction = fraction
        context = dict(time=float(elapsed), size=f"{int(width)}x{int(height)}",
                       fade=float(fade), seed=float(seed))
        # Pass times: a command buffer per pass, in order; not while frame times
        # measure the render scale, and none of them taken for a frame's time.
        times = self.pass_times if not self.timed else None
        if (fraction < 1.0 or self.timed) and times is None:
            context["fraction"] = fraction
        command = self.gpu_watch.command_buffer(self._queue, "frame", **context)
        # The scene is told the part it draws (see _run).
        uniforms = self._uniforms(width * fraction, height * fraction, elapsed, fade, seed,
                                  seed_prev, seed_mix, pixel_scale)
        if not self._textures_ready(block) or not self._bake(command, uniforms, block):
            self._fraction = 1.0
            descriptor = Metal.MTLRenderPassDescriptor.renderPassDescriptor()
            attachment = descriptor.colorAttachments().objectAtIndexedSubscript_(0)
            attachment.setTexture_(texture)
            attachment.setLoadAction_(Metal.MTLLoadActionClear)
            attachment.setClearColor_(Metal.MTLClearColorMake(*clear))
            attachment.setStoreAction_(Metal.MTLStoreActionStore)
            encoder = command.renderCommandEncoderWithDescriptor_(descriptor)
            encoder.setLabel_("backdrop")
            encoder.endEncoding()
            return command
        self._ensure_targets(int(width), int(height))
        self.drawn = (width * fraction, height * fraction)
        spans = times.spans(_bg_graph.frame_labels(self._plan)) if times is not None else None
        for i, step in enumerate(self._plan.frame):
            if spans is not None:
                command.commit()           # the bake, or the pass before
                command = self.gpu_watch.command_buffer(self._queue, "frame", **context)
                self._time_pass(command, spans, i)
            if step.output is None:
                self._run(command, step, texture, 0, uniforms, clear)
            else:
                self._run(command, step, self._target_texture(step.output), 0, uniforms, None)
        if times is not None:
            times.frame_done(str(getattr(self._shader, "label", "") or ""))
        return command

    @staticmethod
    def _time_pass(command: Any, spans: Any, i: int) -> None:
        """Give pass ``i`` of ``spans`` (_pass_times.FrameSpans) ``command``'s
        GPU start and end when it completes."""
        def done(buffer: Any) -> None:
            start, end = buffer.GPUStartTime(), buffer.GPUEndTime()
            if (buffer.status() != Metal.MTLCommandBufferStatusError
                    and 0.0 <= end - start < _MAX_GPU_SECONDS):
                spans.done(i, start, end)
            else:
                spans.failed(i)
        command.addCompletedHandler_(done)

    def render_to_layer(self, layer: Any, elapsed: float, fade: float = 1.0,
                        wait: bool = False, seed: float = 0.0,
                        seed_prev: float | None = None, seed_mix: float = 1.0,
                        pixel_scale: float = 1.0, fraction: float = 1.0,
                        force: bool = False) -> bool:
        """Draw one frame into ``layer``'s next drawable and present it.

        Returns False when there is nothing to draw or the layer has no drawable
        available (the compositor can withhold one while occluded or mid-resize),
        which the caller treats as "skip this frame" rather than an error.

        ``wait`` selects the presentation pattern for a layer whose
        ``presentsWithTransaction`` is on (the backend turns it on for the span of
        a live window resize): commit, block until the GPU has scheduled the work,
        then present the drawable directly, so the new frame joins the Core
        Animation transaction that is resizing the window instead of arriving a
        beat after it. The default is the ordinary asynchronous present.

        ``fraction`` draws only that top-left part of the drawable (and of the
        drawable-sized targets), as a smaller drawable would be drawn: the
        caller shows that part (the layer's ``contentsRect``), so the render
        scale changes with nothing rebuilt (_render_scale). Its GPU time comes
        back through ``gpu_watch.take_timings``. ``force`` draws even within
        the frame-rate gate.
        """
        if self._plan is None or not self.available or self.gpu_watch.stopped is not None:
            return False
        if not force and self._too_soon(fade):
            return True                    # the layer still shows the last frame
        drawable = layer.nextDrawable()
        if drawable is None:
            return False
        size = layer.drawableSize()
        command = self._encode(drawable.texture(), size.width, size.height,
                               elapsed, fade, seed=seed, seed_prev=seed_prev,
                               seed_mix=seed_mix, pixel_scale=pixel_scale, fraction=fraction)
        if wait:
            command.commit()
            command.waitUntilScheduled()
            drawable.present()
        else:
            command.presentDrawable_(drawable)
            command.commit()
        return True

    def _too_soon(self, fade: float) -> bool:
        """True when ``Shader.frame_rate`` says this frame can be skipped: the
        last one is recent enough, and the scene is not fading (_frame_gate:
        the tick nearest the interval draws)."""
        rate = float(getattr(self._shader, "frame_rate", 0.0) or 0.0)
        return not self._gate.due(time.monotonic(), rate if fade >= 1.0 else 0.0)

    def render_to_texture(self, width: int, height: int, elapsed: float,
                          fade: float = 1.0, seed: float = 0.0,
                          seed_prev: float | None = None, seed_mix: float = 1.0,
                          pixel_scale: float = 1.0, fraction: float = 1.0) -> Any:
        """Draw one frame into a fresh offscreen texture and return it, or ``None``.

        The window-free path: same pipeline, same uniforms, a texture instead of a
        drawable. Exists so the shader path can be tested (and a shader's output
        inspected) without opening a window. ``fraction`` draws only that
        top-left part, as :meth:`render_to_layer`'s does.
        """
        if self._plan is None or not self.available:
            return None
        descriptor = (Metal.MTLTextureDescriptor
                      .texture2DDescriptorWithPixelFormat_width_height_mipmapped_(
                          PIXEL_FORMAT, width, height, False))
        descriptor.setUsage_(Metal.MTLTextureUsageRenderTarget
                             | Metal.MTLTextureUsageShaderRead)
        texture = self._device.newTextureWithDescriptor_(descriptor)
        # Window-free means synchronous: wait for the textures rather than hand
        # back a backdrop-only frame the caller cannot tell from a real one.
        command = self._encode(texture, width, height, elapsed, fade, block=True,
                               seed=seed, seed_prev=seed_prev, seed_mix=seed_mix,
                               pixel_scale=pixel_scale, fraction=fraction)
        command.commit()
        command.waitUntilCompleted()
        return texture

    @staticmethod
    def texture_pixels(texture: Any) -> bytearray:
        """Read a texture back to BGRA bytes — for tests and shader inspection."""
        width, height = int(texture.width()), int(texture.height())
        out = bytearray(width * height * 4)
        texture.getBytes_bytesPerRow_fromRegion_mipmapLevel_(
            out, width * 4, Metal.MTLRegionMake2D(0, 0, width, height), 0)
        return out
