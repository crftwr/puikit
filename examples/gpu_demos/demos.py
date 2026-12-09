"""The 3D demos, in the order the demo page lists them (#308).

Each covers part of the GPU layer; together they cover what XeFM's
backgrounds are built from (see each module's docstring for which).
``python examples/gpu_demos/main.py`` and the demo catalog's 3D page both
switch between them, as a SceneView, the window's background or its
foreground (a puikit Scene with ``DemoSwitcher.draw`` as its draw).

A demo is a class with ``title`` and ``elements`` and
``frame(encoder, color, depth, time, clear=None)``; ``clear`` overrides its
own clear colour (the foreground's transparent one) where it has one.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bloom import BloomDemo  # noqa: E402
from cube import CubeDemo  # noqa: E402
from globe import GlobeDemo  # noqa: E402
from impostor import ImpostorDemo  # noqa: E402
from planet import PlanetDemo  # noqa: E402
from starfield import StarfieldDemo  # noqa: E402
from volume import VolumeDemo  # noqa: E402
from wave import WaveDemo  # noqa: E402
from graphs import GRAPH_DEMOS  # noqa: E402

from puikit.widgets import Label  # noqa: E402

DEMOS = [CubeDemo, PlanetDemo, StarfieldDemo, WaveDemo, BloomDemo, VolumeDemo,
         ImpostorDemo, GlobeDemo] + GRAPH_DEMOS


def is_graph(demo) -> bool:
    """A layer-2 demo (graphs.py): it runs as ``Scene(graph=)`` /
    ``SceneView(graph=)``, its parameters set by pointer and scroll."""
    return getattr(demo, "graph_factory", None) is not None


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
    """One demo at a time for a SceneView's or a Scene's ``draw``: built on
    first use for the frame's colour format, kept while switching back and
    forth. As a foreground (``frame.clear`` transparent) a demo clears to
    nothing, so the UI shows around what it draws."""

    def __init__(self, demos=DEMOS) -> None:
        self.demos = list(demos)
        self.index = 0
        self._built: dict = {}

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

    def draw(self, frame) -> None:
        key = (self.index, frame.color.format)
        demo = self._built.get(key)
        if demo is None:
            demo = self._built[key] = self.current(frame.device, frame.color.format)
        clear = getattr(frame, "clear", None)
        clear = clear if clear is not None and clear[3] == 0.0 else None
        demo.frame(frame.encoder, frame.color, frame.depth, frame.time, clear=clear)
