"""A widget the app draws into with :mod:`puikit.gpu` (@preview, #308).

``SceneView(draw)`` takes the rect layout gives it; once per frame the backend
hands ``draw`` a :class:`SceneFrame` (device, command encoder, colour and depth
textures the size of the view in pixels, the time) and shows what it drew.
The UI stays on top: a popup or menu over the view covers it as it covers any
widget.

``SceneView(graph=...)`` runs a :class:`puikit.gpu.graph.RenderGraph`
instead (layer 2): no per-frame Python of the app's, and parameters changed
with :meth:`SceneView.set_params`.

Without the ``scene_view`` capability (a terminal, a backend not done yet) the
view shows its ``fallback`` text instead, and ``draw`` is never called.
"""

from __future__ import annotations

import sys
import time
from typing import Any, Callable

from ..backend import DEFAULT_STYLE, Style
from ..background import SceneFrame
from ..layout import LayoutContext, SizeRequest
from ..panel import DrawContext
from .base import Widget

__all__ = ["SceneView"]


class SceneView(Widget):
    """A rect the app draws into on the GPU. ``draw(frame)`` records the frame,
    or ``graph`` (a RenderGraph, with ``params`` its first values) is run;
    ``animate`` redraws every display frame, else only when the UI renders."""

    def __init__(self, draw: "Callable[[SceneFrame], None] | None" = None, *,
                 graph: Any = None, params: "dict[str, Any] | None" = None,
                 animate: bool = True, depth: bool = True,
                 fallback: str = "(3D view needs a GPU backend)",
                 on_pointer: "Callable[[float, float], None] | None" = None,
                 on_scroll: "Callable[[int], None] | None" = None,
                 style: Style = DEFAULT_STYLE) -> None:
        if (draw is None) == (graph is None):
            raise ValueError("a SceneView takes a draw or a graph, one of them")
        if draw is not None:
            from .._deprecation import warn_deprecated
            warn_deprecated("SceneView(draw)", use="SceneView(graph=...), a puikit.gpu.graph.RenderGraph",
                            removed_in="1.56")
        self.graph = graph
        self._runner: Any = None
        if graph is not None:
            from ..gpu._runner import GraphRunner, ParamState
            self._runner = GraphRunner(graph, ParamState(graph.params, params))
            draw = self._runner.draw
            depth = False                   # a graph has its own targets
        elif params:
            raise ValueError("params are a graph's; a draw has none")
        self.draw_callback = draw
        #: Called with the pointer's place over the view, (u, v) 0..1 from the
        #: top left, as it moves with no button held; and with each scroll's
        #: steps. What a graph's parameters usually follow.
        self.on_pointer = on_pointer
        self.on_scroll = on_scroll
        self.animate = animate
        self.depth = depth
        self._size = (1.0, 1.0)
        self.fallback = fallback
        self.style = style
        self.error: "str | None" = None
        self._start: "float | None" = None
        self._frames = 0
        self._panel = None
        self._ticking = False
        self._drawn = False

    def restart(self, draw: "Callable[[SceneFrame], None] | None" = None) -> None:
        """Start again - with a new ``draw`` if given - after a failure or to
        show something else: the error is cleared, the clock and frame count
        go back to zero, and the next render draws again."""
        if draw is not None:
            from .._deprecation import warn_deprecated
            warn_deprecated("SceneView.restart(draw)", use="SceneView(graph=...)", removed_in="1.56")
            self.draw_callback = draw
        elif self._runner is not None:
            # A graph starts again from its resources, keeping its parameters.
            from ..gpu._runner import GraphRunner
            self._runner = GraphRunner(self.graph, self._runner.params)
            self.draw_callback = self._runner.draw
        self.error = None
        self._start = None
        self._frames = 0

    @property
    def params(self) -> Any:
        """A graph's :class:`~puikit.gpu._runner.ParamState` (None for a draw)."""
        return self._runner.params if self._runner is not None else None

    def set_params(self, transition: "float | None" = None, **values: Any) -> None:
        """Change a graph's parameters, as ``backend.set_scene_params`` does a
        background's: eased over each one's ``smooth`` (or ``transition``)
        seconds, drawn until they settle even if the view does not animate.
        ``ValueError`` for a name not declared or a value of the wrong shape."""
        if self._runner is None:
            raise ValueError("this SceneView runs a draw, which has no parameters")
        self._runner.params.set(values, transition)
        if self._panel is not None:
            if not self._ticking:
                self._ticking = self._panel.request_animation_ticks(self._tick)
            self._panel.render()

    @property
    def moving(self) -> bool:
        """Whether the view redraws every display frame: it animates, or a
        parameter is still easing."""
        return self.animate or (self._runner is not None and not self._runner.params.settled)

    # --- the backend's side -------------------------------------------------

    def render_frame(self, frame_args: "dict[str, Any]") -> bool:
        """Called by the backend once per frame with the target; returns False
        when ``draw`` raised (the error is kept in :attr:`error` and the view
        stops drawing)."""
        if self.error is not None:
            return False
        if self._start is None:
            self._start = time.monotonic()
        frame = SceneFrame(time=time.monotonic() - self._start, frame=self._frames, **frame_args)
        try:
            self.draw_callback(frame)
        except Exception as e:  # an app's draw: keep the UI alive, say why once
            self.error = f"{type(e).__name__}: {e}"
            sys.stderr.write(f"[puikit] SceneView draw failed, view stopped: {self.error}\n")
            import traceback
            traceback.print_exc()
            return False
        self._frames += 1
        return True

    # --- widget -------------------------------------------------------------

    def draw(self, ctx: DrawContext) -> None:
        self._panel = ctx.panel
        self._drawn = True
        if self.error is not None:
            # The draw failed: say so where the picture was.
            ctx.fill_rect(0, 0, ctx.width, ctx.height, self.style)
            ctx.draw_text(1, ctx.height // 2, self.error[:max(0, ctx.width - 2)], self.style)
            return
        shown = ctx.draw_scene_view(self, self.fallback, self.style)
        self._size = (max(1e-6, float(ctx.width)), max(1e-6, float(ctx.height)))
        if self.on_pointer is not None:
            ctx.request_pointer_motion(self._pointer)
        if (shown and self.moving and not self._ticking
                and ctx.panel is not None):
            self._ticking = ctx.panel.request_animation_ticks(self._tick)

    def _pointer(self, event: Any) -> bool:
        if self.on_pointer is not None and event.x is not None and event.y is not None:
            self.on_pointer(min(1.0, max(0.0, event.x / self._size[0])),
                            min(1.0, max(0.0, event.y / self._size[1])))
        return False

    def handle_event(self, event: Any) -> bool:
        from ..event import EventType
        if event.type is EventType.MOUSE_SCROLL and self.on_scroll is not None and event.scroll:
            self.on_scroll(int(event.scroll))
            return True
        return False

    def _tick(self) -> bool:
        # As BusyIndicator: stop when stopped, failed or no longer drawn.
        if not self.moving or self.error is not None or self._panel is None or not self._drawn:
            self._ticking = False
            return False
        self._drawn = False
        self._panel.render()
        return True

    def measure(self, ctx: LayoutContext, axis: str, available: float) -> SizeRequest:
        return SizeRequest(min=4.0, preferred=max(4.0, available))
