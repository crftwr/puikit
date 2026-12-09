"""The 3D demos, in the order the demo page lists them (#308).

Each covers part of the GPU layer; together they cover what XeFM's
backgrounds are built from (see each module's docstring for which).
``python examples/gpu_demos/main.py`` and the demo catalog's 3D page both
switch between them.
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

DEMOS = [CubeDemo, PlanetDemo, StarfieldDemo, WaveDemo, BloomDemo, VolumeDemo,
         ImpostorDemo, GlobeDemo]


class DemoSwitcher:
    """One demo at a time for a SceneView's ``draw``: built on first use for
    the frame's colour format, kept while switching back and forth."""

    def __init__(self, demos=DEMOS) -> None:
        self.demos = list(demos)
        self.index = 0
        self._built: dict = {}

    @property
    def current(self):
        return self.demos[self.index]

    def select(self, index: int) -> None:
        self.index = index % len(self.demos)

    def draw(self, frame) -> None:
        key = (self.index, frame.color.format)
        demo = self._built.get(key)
        if demo is None:
            demo = self._built[key] = self.current(frame.device, frame.color.format)
        demo.frame(frame.encoder, frame.color, frame.depth, frame.time)
