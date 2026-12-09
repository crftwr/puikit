"""PuiKit's 3D demos in a window: a SceneView between two lines of UI, or
the same draw as the window's background or foreground (#308).

Run from the repository root (macOS; needs glslang and spirv-cross on PATH):

    python examples/gpu_demos/main.py

Keys: left / right (or n / p) switch demos · 1-8 jump to one · space pause ·
b where it runs (a SceneView, the background, the foreground) · d a dialog
over the view (the UI stays on top) · q quit. In a terminal the view shows
its fallback text instead.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from puikit import EventType, Panel, Scene, Style, TextAttribute  # noqa: E402
from puikit.backends import create_backend  # noqa: E402
from puikit.layout import Item, VSplit  # noqa: E402
from puikit.widgets import Label, LayoutView, SceneView, show_message_box  # noqa: E402

import demos  # noqa: E402


class Demo:
    def __init__(self) -> None:
        self.switcher = demos.DemoSwitcher()
        self.paused_at: "float | None" = None
        self.title = Label("", Style(attr=TextAttribute.BOLD), padding_px=4)
        self.status = Label("", padding_px=4)
        self.view = SceneView(self.draw)
        self.note = Label("", padding_px=4)
        self.surface = LayoutView(VSplit(Item(self.view, weight=1)))
        self.backend = None
        self.where = 0                       # WHERE: a SceneView, background, foreground
        self.select(0)

    def draw(self, f) -> None:
        if self.paused_at is not None:
            f.time = self.paused_at
        self.switcher.draw(f)
        self.status.text = (f" {f.width}x{f.height} px · {f.device.name}"
                            + (" · paused" if self.paused_at is not None else ""))

    def select(self, index: int) -> None:
        self.switcher.select(index)
        n, demo = self.switcher.index, self.switcher.current
        self.title.text = (f" {n + 1}/{len(self.switcher.demos)}  {demo.title}  -  "
                           f"{demo.elements}")
        self.paused_at = None
        self.apply()

    WHERE = ("in a SceneView", "as the background", "as the foreground")

    def apply(self) -> None:
        """Run the current demo where ``where`` says: the same draw in each."""
        self.view.restart()
        if self.backend is None:
            return
        title = self.switcher.current.title
        # A new Scene each time: one whose draw raised starts again.
        self.backend.set_background(Scene(draw=self.draw, label=title)
                                    if self.where == 1 else None)
        self.backend.set_foreground(Scene(draw=self.draw, opacity=self.switcher.foreground_opacity,
                                          label=title)
                                    if self.where == 2 else None)
        self.backend.set_surface_opacity(0.35 if self.where == 1 else 1.0)
        if self.where == 0:
            self.surface.set_layout(VSplit(Item(self.view, weight=1)))
        else:
            self.note.text = f" Running {self.WHERE[self.where]} (b: next)"
            self.surface.set_layout(VSplit(Item(self.note, size="content")))

    def next_where(self) -> None:
        self.where = (self.where + 1) % len(self.WHERE)
        self.apply()

    def toggle_pause(self) -> None:
        # Pause holds the scene's time; the view keeps redrawing that frame.
        if self.paused_at is None:
            start = self.view._start
            self.paused_at = 0.0 if start is None else time.monotonic() - start
        else:
            # Resume from the held time: restart the clock that far back.
            held, self.paused_at = self.paused_at, None
            self.view._start = time.monotonic() - held


def main() -> None:
    parser = argparse.ArgumentParser(description="PuiKit 3D demos")
    parser.add_argument("--backend", default="gui", help="backend name (gui, tui, ...)")
    args = parser.parse_args()

    demo = Demo()
    window = ({"width": 110, "height": 36, "title": "PuiKit 3D demos"}
              if args.backend in ("gui", "macos") else {})
    backend = create_backend(args.backend, **window)
    with backend:
        panel = Panel(backend)
        demo.backend = backend
        demo.apply()
        keys = Label(" left/right switch · 1-8 jump · space pause · b where · d dialog · q quit",
                     padding_px=4)
        panel.set_layout(VSplit(Item(demo.title, size="content"), Item(demo.surface, weight=1),
                                Item(demo.status, size="content"), Item(keys, size="content")))
        panel.render()

        def on_event(event) -> None:
            if event.type is EventType.KEY and not panel.has_layers():
                count = len(demo.switcher.demos)
                if event.key in ("q", "escape"):
                    backend.quit()
                    return
                if event.key in ("right", "n"):
                    demo.select(demo.switcher.index + 1)
                elif event.key in ("left", "p"):
                    demo.select(demo.switcher.index - 1)
                elif event.char and event.char.isdigit() and 1 <= int(event.char) <= count:
                    demo.select(int(event.char) - 1)
                elif event.key == "space" or event.char == " ":
                    demo.toggle_pause()
                elif event.char == "b":
                    demo.next_where()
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
