"""A :class:`~puikit.background.Scene` on a Metal layer (#308, @preview).

The macOS backend runs a background or foreground through a renderer with
:class:`~puikit.backends._metal.MetalBackground`'s shape - ``set_shader``,
``render_to_layer``, ``settled``, ``gpu_watch``, ``timed``, ``transparent`` -
so a Scene gets the same frame rate cap, render scale calibration, idle
parking and live-resize presentation as a Shader without the backend
knowing which it draws. Where a Shader's frame is PuiKit's passes, a Scene's
is the app's ``draw(frame)`` with puikit.gpu.

The app always draws a whole target, so two things a Shader does in its own
passes happen in a composite pass here (:data:`COMPOSITE`), from a texture
the frame was drawn into to the drawable:

- ``opacity`` and the idle fade. A foreground's premultiplied colour is
  scaled by them; a background is mixed over its backdrop. The layer's own
  opacity is not touched: the backend sets it every frame (the render
  scale's fade-in, ScaleCalibration.opacity), and a scene's opacity set
  there too alternated with it - the UI under a 0.7 foreground flickered.
- A frame drawn at a fraction of the drawable (the render scale's
  calibration) lands in the drawable's top-left corner, which the layer then
  shows (contentsRect).

A full-size frame at full opacity needs neither and is drawn straight into
the drawable.
"""

from __future__ import annotations

import sys
import time
import traceback
from typing import Any

from ._frame_gate import FrameGate
from ._metal import HAVE_METAL, GpuWatch

COMPOSITE_VERTEX = """#version 450
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""

#: The frame (``scene``, top-left of the drawable, pixel for pixel) times
#: ``params.x`` (opacity x fade): premultiplied for a foreground
#: (``params.y`` 1), over ``backdrop`` for a background. Outside the frame
#: nothing (the layer's contentsRect does not show it).
COMPOSITE = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 0) uniform Composite { vec4 backdrop; vec4 params; };
layout(set = 0, binding = 1) uniform sampler2D scene;
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    ivec2 size = textureSize(scene, 0);
    if (p.x >= size.x || p.y >= size.y) { color = vec4(0.0); return; }
    vec4 c = texelFetch(scene, p, 0) * params.x;
    color = params.y > 0.5 ? c : vec4(backdrop.rgb * (1.0 - c.a) + c.rgb, 1.0);
}
"""


class MetalSceneRenderer:
    """Draws one :class:`~puikit.background.Scene` into a layer's drawable."""

    #: Only rendered into (the composite pass writes the drawable).
    framebuffer_only = True

    def __init__(self) -> None:
        self._gpu = None
        if HAVE_METAL:
            from ..gpu._metal import MetalDevice
            try:
                self._gpu = MetalDevice()
            except Exception:  # noqa: BLE001 - no device: available stays False
                self._gpu = None
        self.gpu_watch = GpuWatch()
        if self._gpu is not None:
            self.gpu_watch.gpu = self._gpu.name
        self._scene: Any = None
        self._error: "str | None" = None
        self._gate = FrameGate()
        self._frames = 0
        self._frame_tex: Any = None      # what the frame is drawn into, before the composite
        self._depth: Any = None
        self._composite: Any = None      # (pipeline, sampler), built on first use
        self._runner: Any = None         # a graph scene's GraphRunner
        self.timed = False
        self.transparent = False
        self.drawn: "tuple[float, float]" = (0.0, 0.0)

    @property
    def available(self) -> bool:
        return self._gpu is not None

    @property
    def device(self) -> Any:
        return self._gpu._device if self._gpu is not None else None

    @property
    def error(self) -> "str | None":
        return self._error

    @property
    def settled(self) -> bool:
        """A Scene compiles nothing up front (its draw builds what it needs on
        the first frame), so it is ready as soon as it is set."""
        return self._scene is not None and self.available

    def set_shader(self, scene: Any) -> bool:
        """Take ``scene`` (the name is the renderer contract's). A scene with a
        graph is drawn by a :class:`~puikit.gpu.graph.GraphRunner` of its own,
        which holds its parameters."""
        if scene is not self._scene:
            self._scene = scene
            self._frames = 0
            self._gate.reset()
            self.gpu_watch.reset(getattr(scene, "label", "") or "scene")
            self._runner = None
            if getattr(scene, "graph", None) is not None:
                from ..gpu.graph import GraphRunner, ParamState
                self._runner = GraphRunner(scene.graph, ParamState(scene.graph.params,
                                                                   scene.params))
        self._error = None
        return self.available

    @property
    def params(self) -> Any:
        """The running scene's :class:`~puikit.gpu.graph.ParamState`, or None
        (a draw scene has no parameters)."""
        return self._runner.params if self._runner is not None else None

    @property
    def params_settled(self) -> bool:
        """No parameter still easing toward a value just set."""
        return self._runner is None or self._runner.params.settled

    def _too_soon(self, fade: float) -> bool:
        rate = float(getattr(self._scene, "frame_rate", 0.0) or 0.0)
        return not self._gate.due(time.monotonic(), rate if fade >= 1.0 else 0.0)

    def _target(self, name: str, width: int, height: int, format: str, usage: tuple) -> Any:
        tex = getattr(self, name)
        if tex is None or (tex.width, tex.height) != (width, height):
            tex = self._gpu.create_texture(width, height, format, usage)
            setattr(self, name, tex)
        return tex

    def _composite_pipeline(self) -> Any:
        if self._composite is None:
            from .. import gpu
            pipeline = self._gpu.create_render_pipeline(
                COMPOSITE_VERTEX, fragment_source=COMPOSITE, name="scene-composite",
                targets=[gpu.ColorTarget("bgra8unorm")])
            self._composite = (pipeline, self._gpu.create_sampler("nearest"))
        return self._composite

    def _clear(self) -> "tuple[float, float, float, float]":
        if self.transparent:
            return (0.0, 0.0, 0.0, 0.0)
        backdrop = self._scene.backdrop
        if backdrop is None:
            return (0.08, 0.08, 0.08, 1.0)   # the renderer's default (_metal._rgba)
        return tuple(c / 255.0 for c in backdrop[:3]) + (1.0,)

    def render_to_layer(self, layer: Any, elapsed: float, fade: float = 1.0,
                        wait: bool = False, seed: float = 0.0,
                        seed_prev: "float | None" = None, seed_mix: float = 1.0,
                        pixel_scale: float = 1.0, fraction: float = 1.0,
                        force: bool = False) -> bool:
        """One frame of the scene into ``layer``; as MetalBackground's."""
        from .. import gpu
        from ..background import SceneFrame
        from ..gpu._metal import CommandEncoder, Texture
        scene = self._scene
        if scene is None or not self.available or self.gpu_watch.stopped is not None:
            return False
        if not force and self._too_soon(fade):
            return True
        drawable = layer.nextDrawable()
        if drawable is None:
            return False
        full = Texture.wrap(drawable.texture(), "bgra8unorm")
        width = max(1, int(full.width * fraction))
        height = max(1, int(full.height * fraction))
        opacity = max(0.0, min(1.0, float(scene.opacity) * float(fade)))
        direct = (width, height) == (full.width, full.height) and opacity >= 1.0
        color = full if direct else self._target("_frame_tex", width, height, "bgra8unorm",
                                                 ("render", "sampled"))
        depth = (self._target("_depth", width, height, "depth32float", ("render",))
                 if scene.depth else None)
        context = {"time": round(elapsed, 3), "size": f"{width}x{height}"}
        if fraction < 1.0 or self.timed:
            context["fraction"] = fraction
        command = self.gpu_watch.command_buffer(self._gpu._queue, "scene", **context)
        encoder = CommandEncoder(self._gpu, command)
        clear = self._clear()
        frame = SceneFrame(device=self._gpu, encoder=encoder, color=color, depth=depth,
                           width=width, height=height, scale=pixel_scale,
                           time=elapsed * float(scene.speed), frame=self._frames,
                           seed=seed, seed_prev=seed if seed_prev is None else seed_prev,
                           seed_mix=seed_mix, clear=clear)
        try:
            (self._runner.draw if self._runner is not None else scene.draw)(frame)
            if not direct:
                pipeline, sampler = self._composite_pipeline()
                values = pipeline.pack("Composite", {
                    "backdrop": list(clear),
                    "params": [opacity, 1.0 if self.transparent else 0.0, 0.0, 0.0]})
                rp = encoder.begin_render_pass([gpu.ColorAttachment(full, clear=(0, 0, 0, 0))])
                rp.set_pipeline(pipeline)
                rp.set_bindings({0: values, 1: (color, sampler)})
                rp.draw(3)
                rp.end()
        except Exception as e:  # an app's draw: stop the scene, keep the app
            self._stop(f"{type(e).__name__}: {e}")
            return False
        self._frames += 1
        self.drawn = (float(width), float(height))
        if wait:
            command.commit()
            command.waitUntilScheduled()
            drawable.present()
        else:
            command.presentDrawable_(drawable)
            command.commit()
        return True

    def _stop(self, reason: str) -> None:
        """A draw that raised: the scene stops as one that failed on the GPU
        does (the backend drops its layer and shows the backdrop)."""
        sys.stderr.write(f"[puikit] scene {self._scene.label or '(unnamed)'} stopped: "
                         f"its draw raised {reason}\n")
        traceback.print_exc()
        self._error = reason
        self.gpu_watch.stopped = reason
        if self.gpu_watch.on_stop is not None:
            self.gpu_watch.on_stop()
