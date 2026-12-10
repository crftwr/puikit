"""The 3D demos, in the order the demo page lists them (#308).

Each is a render graph (graphs.py) with what the pointer and the wheel set.
``python examples/gpu_demos/main.py`` and the demo catalog's 3D page both
switch between them, as a SceneView, the window's background or its
foreground (``SceneView(graph=)``, ``Scene(graph=)``).
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from graphs import GRAPH_DEMOS  # noqa: E402

from puikit.widgets import Label  # noqa: E402

DEMOS = list(GRAPH_DEMOS)


class PointerPad(Label):
    """A label that passes pointer motion ((u, v) 0..1 over it) and scroll
    steps on: where the pointer drives a background or foreground graph's
    parameters, as a SceneView's ``on_pointer`` / ``on_scroll`` do its own."""

    def __init__(self, text: str, style, on_pointer=None, on_scroll=None, **kw) -> None:
        super().__init__(text, style, **kw)
        self.on_pointer, self.on_scroll = on_pointer, on_scroll
        self._size = (1.0, 1.0)

    def draw(self, ctx) -> None:
        super().draw(ctx)
        self._size = (max(1e-6, float(ctx.width)), max(1e-6, float(ctx.height)))
        if self.on_pointer is not None:
            ctx.request_pointer_motion(self._pointer)

    def _pointer(self, event) -> bool:
        if event.x is not None and event.y is not None:
            self.on_pointer(min(1.0, max(0.0, event.x / self._size[0])),
                            min(1.0, max(0.0, event.y / self._size[1])))
        return False

    def handle_event(self, event) -> bool:
        from puikit import EventType
        if event.type is EventType.MOUSE_SCROLL and self.on_scroll is not None and event.scroll:
            self.on_scroll(int(event.scroll))
            return True
        return super().handle_event(event)

    def measure(self, ctx, axis, available):
        from puikit.layout import SizeRequest
        return SizeRequest(min=1.0, preferred=max(1.0, available))


class DemoSwitcher:
    """One demo at a time: the current one, and how opaque it runs as a
    foreground."""

    def __init__(self, demos=DEMOS) -> None:
        self.demos = list(demos)
        self.index = 0

    @property
    def current(self):
        return self.demos[self.index]

    @property
    def foreground_opacity(self) -> float:
        """The opacity to run the current demo at as a foreground: opaque for
        one that clears around what it draws (the UI shows there), 0.7 for one
        that paints every pixel, so the UI stays readable under it."""
        return 0.7 if getattr(self.current, "paints_all", False) else 1.0

    def select(self, index: int) -> None:
        self.index = index % len(self.demos)
