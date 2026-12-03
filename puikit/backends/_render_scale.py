"""How finely to render a shader background on this machine, decided by
measuring it (xefm#1034).

A scene names its resolution (``Shader.resolution_scale`` /
``pixel_density``), but what that costs depends on the GPU: Pelagic at its
own scale takes 1-3 ms a frame on a real GPU and 23-30 ms in a VMware guest,
where 30 of them a second leave the UI no time. So the backend measures the
scene at a few fractions of its scale and keeps the finest whose frames, at
the rate the scene is drawn, take at most :data:`BUDGET` of the GPU's time.
Then it keeps that: no level changes while the app is used, so nothing on
screen shifts, and the targets are built once (rebuilding them costs 5-36 ms
in that guest).

It measures when a background is set (the app starting, a theme switch) and
when the window settles at a new size. One level a frame, coarsest first, a
frame timed from an idle GPU to its end; a level over the budget ends it, so
the finer, dearer ones are never drawn. While a new background is measured
it fades in from the bare backdrop as the levels get finer
(:meth:`ScaleCalibration.opacity`), so the coarse frames pass for the start
of a dissolve; after a resize the level in use stays on screen and the one
being measured is drawn beside it."""

from __future__ import annotations

import statistics

#: Fractions of the scene's own scale that are tried, coarsest first.
LEVELS = (0.35, 0.5, 0.75, 1.0)
#: The share of each second the background may take of the GPU.
BUDGET = 0.25
#: Per level: a frame not timed (first use of its targets), then frames timed.
WARM_FRAMES = 1
TIMED_FRAMES = 3
#: Opacity reached by the end of measuring a new background; the rest of the
#: way to full takes FADE_TAIL seconds after the decision.
MEASURE_OPACITY = 0.85
FADE_TAIL = 0.3
#: Frames given up on when the GPU's end cannot be told: keep the scene's scale.
GIVE_UP_FRAMES = 30


class ScaleCalibration:
    def __init__(self) -> None:
        self.key: object = None
        self.factor = 1.0
        self.fade_in = False
        #: The last decision's medians (ms per level), for diagnostics.
        self.measured: "dict[float, float]" = {}
        self._index = -1                  # into LEVELS while measuring, else -1
        self._frames = 0                  # at the current level
        self._samples: list = []
        self._total = 0                   # frames since begin
        self._done_at: "float | None" = None
        self._done_opacity = 1.0

    def reset(self) -> None:
        """A new background: measure it before showing it (:attr:`pending`)."""
        self.key = None
        self._index = -1
        self._done_at = None

    @property
    def pending(self) -> bool:
        """Reset and not begun: a new background not yet measurable."""
        return self.key is None

    @property
    def measuring(self) -> bool:
        return self._index >= 0

    @property
    def level(self) -> float:
        """The level to render and time this frame."""
        return LEVELS[self._index]

    def begin(self, key: object, fade_in: bool) -> None:
        """Measure again when ``key`` (the scene, the size) is new; with
        ``fade_in`` the scene is shown only as :meth:`opacity` says."""
        if key == self.key:
            return
        self.key, self.fade_in = key, fade_in
        self.measured = {}
        self._index, self._frames, self._samples, self._total = 0, 0, [], 0
        self._done_at = None

    def record(self, ms: "float | None", rate: float, now: float) -> bool:
        """The time of this frame's render at :attr:`level` (``None``: not
        known); ``rate`` is the scene's frames a second. True once decided."""
        if not self.measuring:
            return False
        self._frames += 1
        self._total += 1
        if ms is not None and self._frames > WARM_FRAMES:
            self._samples.append(ms)
        if len(self._samples) < TIMED_FRAMES:
            if self._total >= GIVE_UP_FRAMES and not self.measured and not self._samples:
                return self._decide(1.0, now)
            return False
        level = self.level
        cost = statistics.median(self._samples)
        self.measured[level] = cost
        if cost > BUDGET * 1000.0 / max(1.0, rate):
            finer_ok = [lv for lv in self.measured if lv < level]
            return self._decide(max(finer_ok) if finer_ok else level, now)
        if self._index == len(LEVELS) - 1:
            return self._decide(level, now)
        self._index += 1
        self._frames, self._samples = 0, []
        return False

    def _decide(self, factor: float, now: float) -> bool:
        self._done_opacity = self.opacity(now)
        self.factor = factor
        self._index = -1
        self._done_at = now
        return True

    def opacity(self, now: float) -> float:
        """How much of the scene to show over its backdrop."""
        if self.pending:
            return 0.0
        if not self.fade_in:
            return 1.0
        if self.measuring:
            planned = len(LEVELS) * (WARM_FRAMES + TIMED_FRAMES)
            return MEASURE_OPACITY * min(1.0, self._total / planned)
        if self._done_at is None:
            return 1.0
        t = min(1.0, (now - self._done_at) / FADE_TAIL)
        return self._done_opacity + (1.0 - self._done_opacity) * t


def choose(measured: "dict[float, float]", rate: float, budget: float = BUDGET) -> float:
    """The finest level whose frames at ``rate`` a second fit ``budget``,
    else the coarsest measured."""
    allowed = budget * 1000.0 / max(1.0, rate)
    for level in sorted(measured, reverse=True):
        if measured[level] <= allowed:
            return level
    return min(measured) if measured else 1.0
