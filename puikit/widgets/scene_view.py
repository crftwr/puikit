"""A widget the app draws into with :mod:`puikit.gpu` (@preview, #308).

``SceneView(draw)`` takes the rect layout gives it; once per frame the backend
hands ``draw`` a :class:`SceneFrame` (device, command encoder, colour and depth
textures the size of the view in pixels, the time) and shows what it drew.
The UI stays on top: a popup or menu over the view covers it as it covers any
widget.

Without the ``scene_view`` capability (a terminal, a backend not done yet) the
view shows its ``fallback`` text instead, and ``draw`` is never called.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..backend import DEFAULT_STYLE, Style
from ..layout import LayoutContext, SizeRequest
from ..panel import DrawContext
from .base import Widget


@dataclass
class SceneFrame:
    """What :class:`SceneView`'s ``draw`` gets each frame."""

    device: Any          #: the puikit.gpu device the view's surface belongs to
    encoder: Any         #: a command encoder; the backend submits it and presents
    color: Any           #: the colour target (``color.format`` for pipelines)
    depth: Any           #: a depth32float texture of the same size, or None
    width: int           #: pixels
    height: int
    scale: float         #: pixels per point
    time: float          #: seconds since the view first drew
    frame: int           #: frames drawn so far


class SceneView(Widget):
    """A rect the app draws into on the GPU. ``draw(frame)`` records the frame;
    ``animate`` redraws every display frame, else only when the UI renders."""

    def __init__(self, draw: "Callable[[SceneFrame], None]", *, animate: bool = True,
                 depth: bool = True, fallback: str = "(3D view needs a GPU backend)",
                 style: Style = DEFAULT_STYLE) -> None:
        self.draw_callback = draw
        self.animate = animate
        self.depth = depth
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
            self.draw_callback = draw
        self.error = None
        self._start = None
        self._frames = 0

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
        if (shown and self.animate and not self._ticking
                and ctx.panel is not None):
            self._ticking = ctx.panel.request_animation_ticks(self._tick)

    def _tick(self) -> bool:
        # As BusyIndicator: stop when stopped, failed or no longer drawn.
        if not self.animate or self.error is not None or self._panel is None or not self._drawn:
            self._ticking = False
            return False
        self._drawn = False
        self._panel.render()
        return True

    def measure(self, ctx: LayoutContext, axis: str, available: float) -> SizeRequest:
        return SizeRequest(min=4.0, preferred=max(4.0, available))
