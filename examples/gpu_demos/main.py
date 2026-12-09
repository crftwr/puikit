"""The cube demo in a window: a SceneView between two lines of UI (#308).

Run from the repository root (macOS; needs glslang and spirv-cross on PATH):

    python examples/gpu_demos/main.py

Keys: space pause / resume · + / - more or fewer cubes · d a dialog over the
view (the UI stays on top) · q quit. In a terminal the view shows its
fallback text instead.
"""

from __future__ import annotations

import argparse
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from puikit import EventType, Panel, Style, TextAttribute  # noqa: E402
from puikit.backends import create_backend  # noqa: E402
from puikit.layout import Item, VSplit  # noqa: E402
from puikit.widgets import Label, SceneView, show_message_box  # noqa: E402

import cube  # noqa: E402

TINTS = ((1.0, 0.55, 0.25), (0.3, 0.65, 1.0), (0.45, 0.85, 0.4), (0.9, 0.4, 0.75),
         (0.95, 0.85, 0.3), (0.6, 0.5, 1.0))


def instances(n: int) -> list:
    """``n`` cubes on a ring around the origin."""
    if n == 1:
        return [((0.0, 0.0, 0.0, 0.0), (*TINTS[0], 1.0))]
    radius = 0.55 + 0.18 * n
    out = []
    for i in range(n):
        a = 2 * math.pi * i / n
        out.append(((radius * math.sin(a), 0.0, radius * math.cos(a) - 0.6, 0.7 * i),
                    (*TINTS[i % len(TINTS)], 1.0)))
    return out


class Demo:
    def __init__(self) -> None:
        self.scene = None
        self.count = 2
        self.paused_at: "float | None" = None
        self.offset = 0.0
        self.status = Label("", padding_px=4)
        self.view = SceneView(self.draw)

    def draw(self, f) -> None:
        if self.scene is None or self.scene.pipeline.targets[0].format != f.color.format:
            self.scene = cube.CubeScene(f.device, f.color.format, instances(self.count))
        t = self.paused_at if self.paused_at is not None else f.time - self.offset
        self.scene.frame(f.encoder, f.color, f.depth, t)
        self.status.text = (f" {f.width}x{f.height} px · {self.count} cube(s) · "
                            f"{f.device.name}" + (" · paused" if self.paused_at is not None else ""))

    def toggle_pause(self) -> None:
        # Pause holds the scene's time; the view keeps redrawing the same frame.
        if self.paused_at is None:
            self.paused_at = self._now()
        else:
            self.offset += self._now() - self.paused_at
            self.paused_at = None

    def _now(self) -> float:
        import time
        start = self.view._start
        return 0.0 if start is None else time.monotonic() - start - self.offset

    def set_count(self, n: int) -> None:
        self.count = max(1, min(12, n))
        if self.scene is not None:
            self.scene.set_instances(instances(self.count))


def main() -> None:
    parser = argparse.ArgumentParser(description="PuiKit GPU cube demo")
    parser.add_argument("--backend", default="gui", help="backend name (gui, tui, ...)")
    args = parser.parse_args()

    demo = Demo()
    window = ({"width": 100, "height": 34, "title": "PuiKit GPU demo"}
              if args.backend in ("gui", "macos") else {})
    backend = create_backend(args.backend, **window)
    with backend:
        panel = Panel(backend)
        title = Label(" puikit.gpu - cube  ·  space pause  ·  +/- cubes  ·  d dialog  ·  q quit",
                      Style(attr=TextAttribute.BOLD), padding_px=4)
        panel.set_layout(VSplit(Item(title, size="content"), Item(demo.view, weight=1),
                                Item(demo.status, size="content")))
        panel.render()

        def on_event(event) -> None:
            if event.type is EventType.KEY and not panel.has_layers():
                if event.key in ("q", "escape"):
                    backend.quit()
                    return
                if event.key == "space" or event.char == " ":
                    demo.toggle_pause()
                elif event.char in ("+", "="):
                    demo.set_count(demo.count + 1)
                elif event.char == "-":
                    demo.set_count(demo.count - 1)
                elif event.char == "d":
                    show_message_box(panel, "A dialog over the 3D view: the UI stays on top.",
                                     title="SceneView")
                    panel.render()
                    return
            panel.dispatch_event(event)
            panel.render()

        backend.run_event_loop(on_event)


if __name__ == "__main__":
    main()
