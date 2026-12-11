"""PuiKit's 3D demos in a window: a SceneView between two lines of UI, or
the same render graph as the window's background or foreground (#308).

Run from the repository root:

    python examples/gpu_demos/main.py

Each demo is a render graph (graphs.py): the pointer and the wheel set its
parameters, wherever it runs.

Keys: left / right (or n / p) switch demos · 1-9 jump to one · b where it
runs (a SceneView, the background, the foreground) · d a dialog over the
view (the UI stays on top) · q quit. In a terminal the view shows its
fallback text instead.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from puikit import EventType, Panel, Scene, Style, TextAttribute  # noqa: E402
from puikit.backends import create_backend  # noqa: E402
from puikit.layout import Item, VSplit  # noqa: E402
from puikit.widgets import Label, LayoutView, SceneView, show_message_box  # noqa: E402

import demos  # noqa: E402


class Demo:
    def __init__(self) -> None:
        self.switcher = demos.DemoSwitcher()
        self.title = Label("", Style(attr=TextAttribute.BOLD), padding_px=4)
        self.status = Label("", padding_px=4)
        self.view: "SceneView | None" = None
        self.values: dict = {}
        self.note = demos.PointerPad("", Style(), on_pointer=self.on_pointer,
                                     on_scroll=self.on_scroll, padding_px=4)
        self.surface = LayoutView(VSplit())
        self.backend = None
        self.where = 0                       # WHERE: a SceneView, background, foreground
        self.wheres = (0, 1, 2)              # the places this backend runs a scene
        self.select(0)

    def adapt(self, caps) -> None:
        """Keep to the places the backend runs a scene (the web has no
        SceneView: the background and the foreground only)."""
        if not caps.supports("scene_view"):
            self.wheres = tuple(w for w in (1, 2) if caps.supports(
                "background_scene" if w == 1 else "foreground_scene"))
        if self.wheres and self.where not in self.wheres:
            self.where = self.wheres[0]
        self.select(0)

    def select(self, index: int) -> None:
        self.switcher.select(index)
        n, demo = self.switcher.index, self.switcher.current
        self.title.text = (f" {n + 1}/{len(self.switcher.demos)}  {demo.title}  -  "
                           f"{demo.elements}")
        self.status.text = ""
        self.values.clear()
        self.apply()

    def send(self, params: dict) -> None:
        if not params:
            return
        self.values.update(params)
        if self.where == 0:
            if self.view is not None:
                self.view.set_params(**params)
        elif self.backend is not None:
            self.backend.set_scene_params("background" if self.where == 1 else "foreground",
                                          **params)
        self.status.text = " parameters: " + ", ".join(
            f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}"
            for k, v in sorted(self.values.items()))

    def on_pointer(self, u: float, v: float) -> None:
        self.send(self.switcher.current.pointer_params(u, v))

    def on_scroll(self, steps: int) -> None:
        self.send(self.switcher.current.scroll_params(steps, self.values))

    WHERE = ("in a SceneView", "as the background", "as the foreground")

    def apply(self) -> None:
        """Run the current demo where ``where`` says: the same graph in each."""
        demo = self.switcher.current
        graph = demo.graph()
        self.view = SceneView(graph=graph, on_pointer=self.on_pointer, on_scroll=self.on_scroll)
        if self.backend is None:
            return
        self.backend.set_background(Scene(graph=graph, label=demo.title)
                                    if self.where == 1 else None)
        self.backend.set_foreground(Scene(graph=graph, opacity=self.switcher.foreground_opacity,
                                          label=demo.title)
                                    if self.where == 2 else None)
        self.backend.set_surface_opacity(0.35 if self.where == 1 else 1.0)
        if self.where == 0:
            self.surface.set_layout(VSplit(Item(self.view, weight=1)))
        else:
            self.note.text = f" Running {self.WHERE[self.where]} (b: next)"
            self.surface.set_layout(VSplit(Item(self.note, weight=1)))

    def next_where(self) -> None:
        if self.where in self.wheres:
            self.where = self.wheres[(self.wheres.index(self.where) + 1) % len(self.wheres)]
        self.apply()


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
        demo.adapt(backend.capabilities)
        keys = Label(" left/right switch · 1-9 jump · b where · d dialog · q quit",
                     padding_px=4)
        panel.set_layout(VSplit(Item(demo.title, size="content"), Item(demo.surface, weight=1),
                                Item(demo.status, size="content"), Item(keys, size="content")))
        panel.render()

        def on_event(event) -> None:
            if event.type is EventType.KEY and not panel.has_layers:
                count = len(demo.switcher.demos)
                if event.key in ("q", "escape"):
                    backend.quit()
                    return
                if event.key in ("right", "n"):
                    demo.select(demo.switcher.index + 1)
                elif event.key in ("left", "p"):
                    demo.select(demo.switcher.index - 1)
                elif event.char and event.char.isdigit() and 1 <= int(event.char) <= min(9, count):
                    demo.select(int(event.char) - 1)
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
