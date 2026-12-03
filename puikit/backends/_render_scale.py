"""How finely to render a shader background on this machine, decided by
measuring it (xefm#1034).

A scene names its resolution (``Shader.resolution_scale`` /
``pixel_density``), but what that costs depends on the GPU: Pelagic at its
own scale takes 1-3 ms a frame on a real GPU and 23-30 ms in a VMware guest,
where 30 of them a second leave the UI no time. So when a background is set,
and when the window settles at a new size, the backend renders the scene at
a few fractions of its scale for a few frames, timing each to the GPU's end,
and keeps the finest whose frames, at the rate the scene is drawn, take at
most :data:`BUDGET` of the GPU's time. Then it keeps that: no level changes
while the app is used, so nothing on screen shifts, and the targets are
built once (rebuilding them costs 5-36 ms in that guest).

The backend calls :meth:`begin` with what the decision depends on, renders
every level of :attr:`levels` while :attr:`measuring` (showing the finest),
feeding :meth:`record`, and :meth:`frame_done` after each such frame;
:attr:`factor` is what to multiply the scene's scale by."""

from __future__ import annotations

import statistics

#: Fractions of the scene's own scale that are tried, finest first.
LEVELS = (1.0, 0.75, 0.5, 0.35)
#: The share of each second the background may take of the GPU.
BUDGET = 0.25
#: Frames rendered before timing (first use of new targets, shader warm-up),
#: then frames timed.
WARM_FRAMES = 2
TIMED_FRAMES = 5


class ScaleCalibration:
    def __init__(self) -> None:
        self.key: object = None
        self.factor = 1.0
        self.levels = LEVELS
        self._samples: "dict[float, list[float]] | None" = None
        self._frames = 0
        #: The last decision's medians (ms per level), for diagnostics.
        self.measured: "dict[float, float]" = {}

    @property
    def measuring(self) -> bool:
        return self._samples is not None

    def begin(self, key: object) -> None:
        """Measure again when ``key`` (the scene, the size) is new."""
        if key == self.key:
            return
        self.key = key
        self._samples = {level: [] for level in LEVELS}
        self._frames = 0

    def record(self, level: float, ms: float) -> None:
        if self._samples is not None and self._frames >= WARM_FRAMES:
            self._samples[level].append(ms)

    def frame_done(self, rate: float) -> bool:
        """After a frame that rendered every level; True when it decided.
        ``rate`` is the scene's frames a second."""
        if self._samples is None:
            return False
        self._frames += 1
        if self._frames < WARM_FRAMES + TIMED_FRAMES:
            return False
        self.measured = {lv: statistics.median(ms) for lv, ms in self._samples.items() if ms}
        self.factor = choose(self.measured, rate)
        self._samples = None
        return True


def choose(measured: "dict[float, float]", rate: float, budget: float = BUDGET) -> float:
    """The finest level whose frames at ``rate`` a second fit ``budget``,
    else the coarsest measured."""
    allowed = budget * 1000.0 / max(1.0, rate)
    for level in sorted(measured, reverse=True):
        if measured[level] <= allowed:
            return level
    return min(measured) if measured else 1.0
