"""Running a render graph on :mod:`puikit.gpu`'s internal device (layer 1):
the parameters' running values (:class:`ParamState`) and the executor
(:class:`GraphRunner`) that Scene renderers, SceneView and
:class:`puikit.gpu.Offscreen` draw a graph with on Metal and Direct3D 11.
Internal since PuiKit 1.54 (they were ``puikit.gpu.graph``'s).
"""

from __future__ import annotations

import math
import os
import threading
from typing import Any, Mapping, Sequence

from . import ColorTarget, GpuError
from ._device import ColorAttachment, DepthAttachment
from .graph import (CLEAR, SCREEN, SCREEN_FORMAT, Block, Draw, GraphError, Image, Param,
                    ParamRef, Pass, RenderGraph, Target, _Builtin, _InputSizes,
                    check_reflection)


class ParamState:
    """The running values of one scene's parameters: targets set at event
    rate, approached on each frame (``step``) by their ``smooth``."""

    def __init__(self, params: "Sequence[Param]", initial: "Mapping[str, Any] | None" = None,
                 ) -> None:
        self.params = {p.name: p for p in params}
        self.current: "dict[str, Any]" = {p.name: p.default for p in params}
        self.target: "dict[str, Any]" = dict(self.current)
        self._tau: "dict[str, float]" = {}
        self._last: "float | None" = None
        #: Bumped on every change of a current value (a "change" bake's cue).
        self.version = 0
        if initial:
            self.set(initial, transition=0.0)

    def set(self, values: "Mapping[str, Any]", transition: "float | None" = None) -> None:
        """New targets. ``transition`` (seconds) overrides each one's
        ``smooth`` for this change; ``0`` jumps. Raises ``ValueError`` for a
        name not declared or a value of the wrong shape, changing nothing."""
        checked = {}
        for name, value in values.items():
            p = self.params.get(name)
            if p is None:
                raise ValueError(f"no parameter {name!r} (declared: "
                                 f"{', '.join(self.params) or 'none'})")
            checked[name] = p.coerce(value)
        for name, value in checked.items():
            p = self.params[name]
            tau = p.smooth if transition is None else max(0.0, float(transition))
            self.target[name] = value
            if tau <= 0.0 or not p.smoothable:
                self._tau.pop(name, None)
                if self.current[name] != value:
                    self.current[name] = value
                    self.version += 1
            else:
                self._tau[name] = tau

    def jump(self) -> None:
        """Every value at its target now (reduced motion)."""
        if self._tau:
            for name in self._tau:
                self.current[name] = self.target[name]
            self._tau.clear()
            self.version += 1

    @property
    def settled(self) -> bool:
        """No value still on its way to its target."""
        return not self._tau

    def step(self, now: float) -> None:
        """Advance the approach to ``now`` (seconds, any monotonic clock)."""
        dt = 0.0 if self._last is None else max(0.0, min(0.25, now - self._last))
        self._last = now
        if not self._tau:
            return
        for name in list(self._tau):
            tau = self._tau[name]
            cur, goal = self.current[name], self.target[name]
            k = 1.0 - math.exp(-dt / tau) if dt > 0.0 else 0.0
            if isinstance(goal, tuple):
                new = tuple(c + (t - c) * k for c, t in zip(cur, goal))
                done = all(abs(t - c) <= 1e-4 * max(1.0, abs(t)) for c, t in zip(new, goal))
            else:
                new = cur + (goal - cur) * k
                done = abs(goal - new) <= 1e-4 * max(1.0, abs(goal))
            self.current[name] = goal if done else new
            if done:
                del self._tau[name]
            if k > 0.0:
                self.version += 1

    def shader_value(self, name: str) -> Any:
        return self.params[name].shader_value(self.current[name])


class _Images:
    """The graph's images decoded off the UI thread (as _bg_textures)."""

    def __init__(self, images: "list[Image]") -> None:
        self.decoded: "dict[str, tuple[int, int, bytes]]" = {}
        self.error: "str | None" = None
        self._done = threading.Event()
        files = [i for i in images if i.path is not None]
        for i in images:
            if i.data is not None:
                self.decoded[i.name] = (i.width, i.height, i.data)
        if not files:
            self._done.set()
            return
        threading.Thread(target=self._run, args=(files,), name="puikit-graph-images",
                         daemon=True).start()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: "float | None" = None) -> bool:
        return self._done.wait(timeout)

    def _run(self, files: "list[Image]") -> None:
        from .. import _platform_image
        try:
            for img in files:
                path = os.path.expanduser(img.path)
                raster = _platform_image.decode(path)
                if raster is None:
                    self.error = f"image {img.name!r} could not be decoded: {path}"
                    return
                self.decoded[img.name] = (raster.width, raster.height, bytes(raster.data))
        except Exception as e:  # noqa: BLE001 - reported, not raised on a worker
            self.error = f"image load failed: {e}"
        finally:
            self._done.set()


class GraphRunner:
    """Runs a :class:`RenderGraph` with :mod:`puikit.gpu`: a ``draw(frame)``
    for a :class:`~puikit.background.SceneFrame`, so a Scene's renderer and a
    SceneView run it as they run an app's draw.

    Built on the first frame for the frame's device and colour format; the
    images decode on a worker meanwhile, and until they are in the frame is
    the bare clear."""

    def __init__(self, graph: RenderGraph, params: "ParamState | None" = None) -> None:
        self.graph = graph
        self.params = params if params is not None else ParamState(graph.params)
        self._images = _Images([t for t in graph.textures if isinstance(t, Image)])
        self._built: "tuple[Any, str] | None" = None
        self._pipelines: "dict[str, Any]" = {}
        self._samplers: "dict[str, Any]" = {}
        self._buffers: "dict[str, Any]" = {}
        self._textures: "dict[str, Any]" = {}
        self._baked: "dict[int, int]" = {}       # id(pass) -> param version it ran at
        self._screen: "tuple[int, int]" = (0, 0)
        self._now: "float | None" = None

    @property
    def error(self) -> "str | None":
        return self._images.error

    def wait_for_images(self, timeout: "float | None" = None) -> bool:
        return self._images.wait(timeout)

    # building -------------------------------------------------------------------
    def _build(self, device: Any, screen_format: str) -> None:
        g = self.graph
        self._pipelines = {}
        for p in g.pipelines:
            targets = [ColorTarget(screen_format if t.format == SCREEN_FORMAT else t.format,
                                   t.blend) for t in p.targets]
            try:
                self._pipelines[p.name] = device.create_render_pipeline(
                    p.source, fragment_source=p.fragment_source,
                    vertex_defines=p.vertex_defines, fragment_defines=p.fragment_defines,
                    buffers=p.buffers, targets=targets, primitive=p.primitive,
                    depth_stencil=p.depth_stencil, name=f"{g.label or 'graph'}:{p.name}")
            except GpuError as e:
                raise GraphError(f"pipeline {p.name!r}: {e}") from e
        self._samplers = {s.name: device.create_sampler(s.filter, s.address, s.mipmap_filter)
                          for s in g.samplers}
        self._buffers = {b.name: device.create_buffer(b.data, b.usage) for b in g.buffers}
        self._textures = {}
        for t in g.textures:
            if isinstance(t, Target) and not t.screen_sized:
                w, h = int(t.size[0]), int(t.size[1])
                self._textures[t.name] = device.create_texture(
                    w, h, t.format, ("render", "sampled"), depth=t.depth,
                    mip_levels=t.mip_levels)
        self._check_bindings()
        self._baked = {}
        self._screen = (0, 0)
        self._built = (device, screen_format)

    def _check_bindings(self) -> None:
        check_reflection(self.graph, {name: (p.vertex.reflection if p.vertex else None,
                                             p.fragment.reflection if p.fragment else None)
                                      for name, p in self._pipelines.items()})

    def _upload_images(self, device: Any) -> None:
        for t in self.graph.textures:
            if isinstance(t, Image) and t.name not in self._textures:
                w, h, data = self._images.decoded[t.name]
                tex = device.create_texture(w, h, t.format, ("sampled",), data,
                                            mip_levels=t.mip_levels)
                if tex.mip_levels > 1:
                    device.generate_mipmaps(tex)
                self._textures[t.name] = tex

    def _fit_screen(self, device: Any, width: int, height: int) -> None:
        if self._screen == (width, height):
            return
        for t in self.graph.textures:
            if isinstance(t, Target) and t.screen_sized:
                w = max(1, int(width * t.scale))
                h = max(1, int(height * t.scale))
                usage = ("render",) if t.is_depth else ("render", "sampled")
                self._textures[t.name] = device.create_texture(w, h, t.format, usage,
                                                               mip_levels=t.mip_levels)
        self._screen = (width, height)

    # drawing --------------------------------------------------------------------
    def draw(self, frame: Any) -> None:
        """One frame into ``frame.color`` (a SceneFrame's fields are used:
        device, encoder, color, width, height, scale, time, frame, seeds, clear)."""
        import time as _time
        device = frame.device
        key = (device, frame.color.format)
        if self._built is None or self._built[0] is not device or self._built[1] != key[1]:
            self._build(device, frame.color.format)
        self.params.step(_time.monotonic())
        clear = frame.clear if frame.clear is not None else (0.0, 0.0, 0.0, 0.0)
        if self._images.error is not None:
            raise GraphError(self._images.error)
        if not self._images.done:
            frame.encoder.begin_render_pass([ColorAttachment(frame.color, clear=clear)]).end()
            return
        self._upload_images(device)
        self._fit_screen(device, frame.width, frame.height)
        version = self.params.version
        for ps in self.graph.bakes:
            ran = self._baked.get(id(ps))
            if ran is None or (ps.when == "change" and ran != version):
                self._run_pass(ps, frame, clear)
                self._baked[id(ps)] = version
        for ps in self.graph.frame_passes:
            self._run_pass(ps, frame, clear)

    def _texture(self, name: str, frame: Any) -> Any:
        return frame.color if name == SCREEN else self._textures[name]

    def _run_pass(self, ps: Pass, frame: Any, clear: Any) -> None:
        first = self._texture(ps.color[0].target, frame)
        slices = range(first.depth) if ps.slices else (None,)
        for z in slices:
            colors = []
            for c in ps.color:
                cv = clear if c.clear is CLEAR else c.clear
                colors.append(ColorAttachment(self._texture(c.target, frame), c.load, cv,
                                              slice=c.slice if z is None or c is not ps.color[0]
                                              else z, level=c.level))
            depth = None
            if ps.depth is not None:
                # Stored: a later pass may load it (a depth target is the graph's).
                depth = DepthAttachment(self._textures[ps.depth.target], ps.depth.load,
                                        ps.depth.clear, store="store")
            rp = frame.encoder.begin_render_pass(colors, depth)
            size = (first.width, first.height, first.depth)
            for d in ps.draws:
                self._draw(rp, d, frame, size, 0 if z is None else z)
            rp.end()

    def _value(self, src: Any, frame: Any, size: tuple, z: int) -> Any:
        if isinstance(src, ParamRef):
            return self.params.shader_value(src.name)
        if isinstance(src, _Builtin):
            n = src.name
            if n == "time":
                return float(frame.time)
            if n == "frame":
                return int(frame.frame)
            if n == "resolution":
                return [float(frame.width), float(frame.height)]
            if n == "aspect":
                return float(frame.width) / max(1.0, float(frame.height))
            if n == "pixel_scale":
                return float(frame.scale)
            if n == "seed":
                return float(frame.seed)
            if n == "seed_prev":
                return float(frame.seed_prev)
            if n == "seed_mix":
                return float(frame.seed_mix)
            if n == "slice":
                return int(z)
            if n == "target_size":
                return [float(size[0]), float(size[1]), float(size[2])]
            if n == "opacity":
                return float(getattr(frame, "opacity", 1.0))
        return list(src) if isinstance(src, tuple) else src

    def _input_sizes(self, src: _InputSizes, d: Draw, frame: Any) -> list:
        out = []
        for binding in src.bindings:
            v = d.bindings.get(binding)
            if isinstance(v, tuple):
                t = self._texture(v[0], frame)
                out.append([float(t.width), float(t.height), float(t.depth), 1.0])
            else:
                out.append([0.0, 0.0, 0.0, 0.0])
        return out

    def _count(self, v: Any) -> int:
        return int(self.params.current[v.name]) if isinstance(v, ParamRef) else int(v)

    def _draw(self, rp: Any, d: Draw, frame: Any, size: tuple, z: int) -> None:
        pipe = self._pipelines[d.pipeline]
        rp.set_pipeline(pipe)
        for slot, name in enumerate(d.vertex_buffers):
            rp.set_vertex_buffer(slot, self._buffers[name])
        bindings = {}
        for binding, v in d.bindings.items():
            if not any(st is not None and st.reflection.resource(0, binding) is not None
                       for st in (pipe.vertex, pipe.fragment)):
                continue                         # read by neither stage: not bound
            if isinstance(v, Block):
                values = {m: (self._input_sizes(src, d, frame) if isinstance(src, _InputSizes)
                              else self._value(src, frame, size, z))
                          for m, src in v.values.items()}
                bindings[binding] = pipe.pack(binding, values)
            elif isinstance(v, tuple):
                bindings[binding] = (self._texture(v[0], frame), self._samplers[v[1]])
            else:
                bindings[binding] = self._buffers[v]
        rp.set_bindings(bindings)
        count, instances = self._count(d.count), self._count(d.instances)
        if d.index_buffer is not None:
            buf = self.graph._by_name("buffers")[d.index_buffer]
            rp.set_index_buffer(self._buffers[d.index_buffer], buf.index_format)
            rp.draw_indexed(count, instances, d.first)
        else:
            rp.draw(count, instances, d.first)


def render(device: Any, graph: RenderGraph, width: int, height: int, *, time: float = 0.0,
           params: "Mapping[str, Any] | None" = None, format: str = "rgba8unorm",
           clear: "tuple[float, float, float, float]" = (0.0, 0.0, 0.0, 0.0),
           runner: "GraphRunner | None" = None, seed: float = 0.0,
           seed_prev: "float | None" = None, seed_mix: float = 1.0,
           scale: float = 1.0, opacity: float = 1.0) -> Any:
    """One frame of ``graph`` offscreen, into a new ``format`` texture (for
    tests and thumbnails); waits for its images and for the GPU. Pass a
    ``runner`` to keep its state (bakes, parameters) across calls. ``seed``,
    ``seed_prev``, ``seed_mix``, ``scale`` and ``opacity`` are the frame's
    built-ins (as a backend hands a Scene them)."""
    from ..background import SceneFrame
    if runner is None:
        runner = GraphRunner(graph, ParamState(graph.params, params))
    elif params:
        runner.params.set(params, transition=0.0)
    runner.wait_for_images()
    color = device.create_texture(width, height, format, ("render", "sampled"))
    encoder = device.create_command_encoder()
    runner.draw(SceneFrame(device=device, encoder=encoder, color=color, depth=None,
                           width=width, height=height, scale=scale, time=time, clear=clear,
                           seed=seed, seed_prev=seed if seed_prev is None else seed_prev,
                           seed_mix=seed_mix, opacity=opacity))
    device.submit(encoder, wait=True)
    return color
