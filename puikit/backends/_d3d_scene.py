"""Draws a :class:`~puikit.background.Scene` on Windows - the Direct3D 11
twin of ``_metal_scene.py``, behind the same contract as
:class:`~puikit.backends._d3d_shader.D3DShaderBackground`, so the backend's
render-scale and compositing code runs either.

The scene (its ``draw``, or its graph through a
:class:`~puikit.gpu._runner.GraphRunner`) draws with :mod:`puikit.gpu` on the
backend's own D3D device into a frame texture of the fraction's size; a
composite pass (``_metal_scene.COMPOSITE``) then writes it into the top-left
of the output texture with the opacity and the idle fade - over the backdrop
as a background, premultiplied as a foreground - and Direct2D wraps that
texture and draws the part :attr:`drawn` stretched over the window, as it
does a Shader's.
"""

from __future__ import annotations

import sys
import time
import traceback
from typing import Any, Callable

from ._frame_gate import FrameGate
from ._scene_composite import COMPOSITE, COMPOSITE_VERTEX


class D3DSceneRenderer:
    """One Scene on the backend's D3D device (``device``: its address)."""

    def __init__(self, device: "int | None" = None) -> None:
        self._gpu: Any = None
        try:
            from ..gpu._d3d11 import HAVE_D3D11, D3D11Device
            if HAVE_D3D11:
                self._gpu = D3D11Device(device)
        except Exception as e:  # noqa: BLE001 - no device: available stays False
            sys.stderr.write(f"[puikit] no Direct3D 11 scene renderer: {e}\n")
            self._gpu = None
        self._scene: Any = None
        self._runner: Any = None
        self._error: "str | None" = None
        self._gate = FrameGate()
        self._frames = 0
        self._frame_tex: Any = None
        self._depth: Any = None
        self._out: Any = None
        self._composite: Any = None
        self._last: Any = None            # the output texture of the last frame
        self.transparent = False
        self.drawn: "tuple[float, float]" = (0.0, 0.0)
        #: GPU timestamps are not read here: the render scale times a frame
        #: to the GPU's end (timed_render).
        self.gpu_times: "bool | None" = False
        self.on_ready: "Callable[[], None] | None" = None
        self.on_stop: "Callable[[], None] | None" = None
        self.stopped: "str | None" = None

    # --- the contract -------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self._gpu is not None

    @property
    def error(self) -> "str | None":
        return self._error

    @property
    def settled(self) -> bool:
        return self._scene is not None and self.available and self.stopped is None

    @property
    def params(self) -> Any:
        return self._runner.params if self._runner is not None else None

    @property
    def params_settled(self) -> bool:
        return self._runner is None or self._runner.params.settled

    def set_shader(self, scene: Any, wait: bool = True) -> bool:
        """Take ``scene`` (the name is the contract's); nothing compiles up
        front - a draw builds what it needs on its first frame, a graph's
        runner builds on its first frame too."""
        if scene is not self._scene:
            self._scene = scene
            self._frames = 0
            self._gate.reset()
            self._last = None
            self.stopped = None
            self._runner = None
            if getattr(scene, "graph", None) is not None:
                from ..gpu._runner import GraphRunner, ParamState
                self._runner = GraphRunner(scene.graph, ParamState(scene.graph.params,
                                                                   scene.params))
        self._error = None
        return self.available

    def close(self) -> None:
        self._scene = self._runner = None
        self._frame_tex = self._depth = self._out = self._composite = self._last = None
        if self._gpu is not None:
            self._gpu.close()
            self._gpu = None

    def take_gpu_times(self) -> list:
        return []

    def gpu_timed_render(self, width: int, height: int, *args: Any, tag: Any = None,
                         **kwargs: Any) -> Any:
        return self.render_to_texture(width, height, *args, **kwargs)

    def timed_render(self, width: int, height: int, *args: Any,
                     **kwargs: Any) -> "tuple[Any, float | None]":
        """A frame from an idle GPU to its end: (texture, milliseconds)."""
        if self._gpu is None:
            return None, None
        self._gpu.wait()
        start = time.perf_counter()
        tex = self.render_to_texture(width, height, *args, force=True, **kwargs)
        self._gpu.wait()
        return tex, (time.perf_counter() - start) * 1000.0

    # --- drawing ------------------------------------------------------------------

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
        backdrop = getattr(self._scene, "backdrop", None)
        if backdrop is None:
            return (0.08, 0.08, 0.08, 1.0)
        return tuple(c / 255.0 for c in backdrop[:3]) + (1.0,)

    def render_to_texture(self, width: int, height: int, elapsed: float,
                          fade: float = 1.0, block: bool = False, seed: float = 0.0,
                          seed_prev: "float | None" = None, seed_mix: float = 1.0,
                          pixel_scale: float = 1.0, force: bool = False,
                          fraction: float = 1.0) -> Any:
        """One frame into the output texture (width x height, the frame in its
        top-left ``fraction``); its ``ComPtr``, or None with nothing to show.
        Within the scene's frame_rate the last frame stands."""
        from .. import gpu
        from ..background import SceneFrame
        from ..gpu._device import ColorAttachment
        scene = self._scene
        if scene is None or self._gpu is None or self.stopped is not None:
            return None
        width, height = max(1, int(width)), max(1, int(height))
        rate = float(getattr(scene, "frame_rate", 0.0) or 0.0)
        out = self._target("_out", width, height, "bgra8unorm", ("render", "sampled"))
        if (not force and self._last is out and fade >= 1.0
                and not self._gate.due(time.monotonic(), rate)):
            return out.d3d
        fraction = min(1.0, max(0.05, float(fraction)))
        fw, fh = max(1, int(width * fraction)), max(1, int(height * fraction))
        color = self._target("_frame_tex", fw, fh, "bgra8unorm", ("render", "sampled"))
        depth = (self._target("_depth", fw, fh, "depth32float", ("render",))
                 if getattr(scene, "depth", False) else None)
        opacity = max(0.0, min(1.0, float(scene.opacity) * float(fade)))
        # A graph that answers its opacity itself is put over the backdrop whole.
        shown = 1.0 if getattr(getattr(scene, "graph", None), "opacity", "") == "scene" else opacity
        clear = self._clear()
        encoder = self._gpu.create_command_encoder()
        frame = SceneFrame(device=self._gpu, encoder=encoder, color=color, depth=depth,
                           width=fw, height=fh, scale=pixel_scale,
                           time=elapsed * float(scene.speed), frame=self._frames, seed=seed,
                           seed_prev=seed if seed_prev is None else seed_prev,
                           seed_mix=seed_mix, clear=clear, opacity=opacity)
        try:
            if self._runner is not None and block:
                self._runner.wait_for_images()
            (self._runner.draw if self._runner is not None else scene.draw)(frame)
            pipeline, sampler = self._composite_pipeline()
            values = pipeline.pack("Composite", {
                "backdrop": list(clear),
                "params": [shown, 1.0 if self.transparent else 0.0, 0.0, 0.0]})
            rp = encoder.begin_render_pass([ColorAttachment(out, clear=(0, 0, 0, 0))])
            rp.set_pipeline(pipeline)
            rp.set_bindings({0: values, 1: (color, sampler)})
            rp.draw(3)
            rp.end()
            self._gpu.submit(encoder)
        except Exception as e:  # an app's draw: stop the scene, keep the app
            self._stop(f"{type(e).__name__}: {e}")
            return None
        self._frames += 1
        self._last = out
        self.drawn = (float(fw), float(fh))
        return out.d3d

    def _stop(self, reason: str) -> None:
        label = getattr(self._scene, "label", "") or "(unnamed)"
        sys.stderr.write(f"[puikit] scene {label} stopped: its draw raised {reason}\n")
        traceback.print_exc()
        self._error = reason
        self.stopped = reason
        if self.on_stop is not None:
            self.on_stop()
