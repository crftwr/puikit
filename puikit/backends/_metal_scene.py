"""A :class:`~puikit.background.Scene` on a Metal layer (#308, @preview).

The macOS backend runs a background or foreground through a renderer with
:class:`~puikit.backends._metal.MetalBackground`'s shape - ``set_shader``,
``render_to_layer``, ``settled``, ``gpu_watch``, ``timed``, ``transparent`` -
so a Scene gets the same frame rate cap, render scale calibration, idle
parking and live-resize presentation as a Shader without the backend
knowing which it draws. Where a Shader's frame is PuiKit's passes, a Scene's
is the app's ``draw(frame)`` with puikit.gpu.

Two things differ, because the app draws the frame:

- The fade and ``opacity`` are the layer's opacity, not a uniform.
- A frame drawn at a fraction of the drawable (the render scale's
  calibration) goes to a texture that size and is copied into the
  drawable's top-left corner, which the layer then shows (contentsRect);
  the app always draws a whole target. The layer is therefore not
  framebuffer-only (:attr:`framebuffer_only`).
"""

from __future__ import annotations

import sys
import time
import traceback
from typing import Any

from ._frame_gate import FrameGate
from ._metal import HAVE_METAL, GpuWatch, Metal


class MetalSceneRenderer:
    """Draws one :class:`~puikit.background.Scene` into a layer's drawable."""

    #: The layer must allow blits into its drawable (a fractional frame).
    framebuffer_only = False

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
        self._part: Any = None           # the colour texture of a fractional frame
        self._depth: Any = None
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
        """Take ``scene`` (the name is the renderer contract's)."""
        if scene is not self._scene:
            self._scene = scene
            self._frames = 0
            self._gate.reset()
            self.gpu_watch.reset(getattr(scene, "label", "") or "scene")
        self._error = None
        return self.available

    def _too_soon(self, fade: float) -> bool:
        rate = float(getattr(self._scene, "frame_rate", 0.0) or 0.0)
        return not self._gate.due(time.monotonic(), rate if fade >= 1.0 else 0.0)

    def _target(self, name: str, width: int, height: int, format: str, usage: tuple) -> Any:
        tex = getattr(self, name)
        if tex is None or (tex.width, tex.height) != (width, height):
            tex = self._gpu.create_texture(width, height, format, usage)
            setattr(self, name, tex)
        return tex

    def render_to_layer(self, layer: Any, elapsed: float, fade: float = 1.0,
                        wait: bool = False, seed: float = 0.0,
                        seed_prev: "float | None" = None, seed_mix: float = 1.0,
                        pixel_scale: float = 1.0, fraction: float = 1.0,
                        force: bool = False) -> bool:
        """One frame of the scene into ``layer``; as MetalBackground's."""
        from ..background import SceneFrame
        from ..gpu._metal import CommandEncoder, Texture
        scene = self._scene
        if scene is None or not self.available or self.gpu_watch.stopped is not None:
            return False
        opacity = max(0.0, min(1.0, float(scene.opacity) * float(fade)))
        if abs(float(layer.opacity()) - opacity) > 1e-4:
            layer.setOpacity_(opacity)
        if not force and self._too_soon(fade):
            return True
        drawable = layer.nextDrawable()
        if drawable is None:
            return False
        full = Texture.wrap(drawable.texture(), "bgra8unorm")
        width = max(1, int(full.width * fraction))
        height = max(1, int(full.height * fraction))
        partial = (width, height) != (full.width, full.height)
        color = (self._target("_part", width, height, "bgra8unorm", ("render",))
                 if partial else full)
        depth = (self._target("_depth", width, height, "depth32float", ("render",))
                 if scene.depth else None)
        context = {"time": round(elapsed, 3), "size": f"{width}x{height}"}
        if partial or self.timed:
            context["fraction"] = fraction
        command = self.gpu_watch.command_buffer(self._gpu._queue, "scene", **context)
        encoder = CommandEncoder(self._gpu, command)
        if self.transparent:
            clear = (0.0, 0.0, 0.0, 0.0)
        elif scene.backdrop is not None:
            clear = tuple(c / 255.0 for c in scene.backdrop[:3]) + (1.0,)
        else:
            clear = (0.08, 0.08, 0.08, 1.0)
        frame = SceneFrame(device=self._gpu, encoder=encoder, color=color, depth=depth,
                           width=width, height=height, scale=pixel_scale,
                           time=elapsed * float(scene.speed), frame=self._frames,
                           seed=seed, seed_prev=seed if seed_prev is None else seed_prev,
                           seed_mix=seed_mix, clear=clear)
        try:
            scene.draw(frame)
        except Exception as e:  # an app's draw: stop the scene, keep the app
            self._stop(f"{type(e).__name__}: {e}")
            return False
        if partial:
            blit = command.blitCommandEncoder()
            blit.copyFromTexture_sourceSlice_sourceLevel_sourceOrigin_sourceSize_toTexture_destinationSlice_destinationLevel_destinationOrigin_(
                color.mtl, 0, 0, Metal.MTLOriginMake(0, 0, 0), Metal.MTLSizeMake(width, height, 1),
                full.mtl, 0, 0, Metal.MTLOriginMake(0, 0, 0))
            blit.endEncoding()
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
