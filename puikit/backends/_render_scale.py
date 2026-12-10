"""How finely to render a shader background on this machine, decided by
measuring it, and changed without steps (xefm#1034).

A scene names its resolution (``Shader.resolution_scale`` /
``pixel_density``), but what that costs depends on the GPU: Pelagic at its
own scale takes 1-3 ms a frame on a real GPU and 23-30 ms in a VMware guest,
where 30 of them a second leave the UI no time. So the backend renders the
scene at a *fraction* of its scale - into that part of targets built once at
the scene's own scale, so the fraction can change every frame with nothing
rebuilt - and keeps the largest fraction whose frames, at the rate the scene
is drawn, take at most :data:`BUDGET` of the GPU's time.

When a background is set (the app starting, a theme switch) it is hidden
- the bare backdrop shows - while the fraction rises from
:data:`MIN_FRACTION`, a little every frame, each frame timed: the cost is
fitted as ``a + b * fraction**2`` (a fixed part and one that grows with the
pixels) and the rise stops where the next step would pass the budget. Then
the fraction it chose is timed again, still hidden, a few frames at a time
and moved as a check after the decision moves it (below), up to
:data:`SETTLE_ROUNDS` times while it still moves: the rise times the GPU just
woken from idle, at the fractions it passed, and stopped Earth at half of
what the warmed GPU affords - the checks then raised it in view, 5, 10 and
15 seconds after it appeared. Then it fades in from the backdrop over
:data:`FADE_IN`, so the rise - soft and
sharpening, the first frames baking - is never seen. (It used to be shown
at up to 85% as it rose, which read as the scene popping in half-made.) A
scene that is not measured (``adaptive_scale`` off) fades in the same way
from its first frame.
After the window settles at a new size the fraction in use is timed a few
frames and eased to the new fit over :data:`EASE` seconds.

The rise is timed right after the scene appears, when a handheld's GPU is
still at a low clock and the shaders are new, and it fits only the low
fractions it drew: on the Fire tablet it called the hologram 8.8 + 52.9 f^2
ms, twice what it took (9.5 ms at 0.46, where 20 were allowed). So each
decision is checked :data:`SETTLE` seconds later: the fraction in use is
timed a few frames at the scene's own rate, and their median, scaled as if
all of it grew with the pixels (short of the mark going up, so it errs
low), says where to ease to - by :data:`SETTLE_MOVE` at most, and at most
:data:`SETTLE_ROUNDS` times, no more once a check moves it by less than half
a :data:`STEP`. (A fit over the checks was tried: two fractions close
together, each a few noisy frames, gave a negative fixed part and wild
slopes.) After that the fraction stays: nothing shifts while the app is
used."""

from __future__ import annotations

import statistics

#: The share of each second the background may take of the GPU.
BUDGET = 0.25
#: The fraction a new background starts from, and the least ever used.
MIN_FRACTION = 0.3
#: How much the fraction rises a frame while a new background fades in.
STEP = 0.05
#: Timed frames at the start not counted (first use of the targets, shader
#: warm-up, a graph's once-passes baking). Counted in frames that came back
#: timed: a backend whose GPU times arrive later saw its warm frames pass
#: with no time, then took the bake's seconds as the first sample and
#: stopped the rise at :data:`MIN_FRACTION` (Crystal).
WARM_FRAMES = 2
#: Timed frames, at three fractions at least, before the fit decides.
FIT_SAMPLES = 4
#: Until then a frame over the allowance by more than this ends the rise.
NOISE = 1.15
#: Frames timed at the fraction in use after a resize.
RESIZE_FRAMES = 4
#: Seconds a new background takes to appear from its backdrop, once measured.
FADE_IN = 1.5
#: Seconds to ease from one fraction to another after a resize.
EASE = 0.5
#: Frames given up on when the GPU's end cannot be told: keep the fraction.
GIVE_UP_FRAMES = 40
#: Seconds after a decision before the fraction in use is timed again.
SETTLE = 5.0
#: The most one check moves the fraction.
SETTLE_MOVE = 0.15
#: Checks of that kind for one scene at one size, at most.
SETTLE_ROUNDS = 3


def fit(samples: "list[tuple[float, float]]") -> "tuple[float, float]":
    """``(a, b)`` of ``ms = a + b * f**2`` by least squares over ``(f, ms)``;
    with too little spread in ``f``, all of it the pixels' part (``a = 0``)."""
    xs = [f * f for f, _ in samples]
    ys = [ms for _, ms in samples]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    var = sum((x - mx) ** 2 for x in xs)
    if len(samples) < 3 or var < 1e-4:
        return 0.0, my / max(mx, 1e-6)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var
    if b <= 0.0:
        return 0.0, my / max(mx, 1e-6)
    return my - b * mx, b


def solve(a: float, b: float, allowed: float) -> float:
    """The fraction whose fitted cost is ``allowed`` ms, in [MIN_FRACTION, 1]."""
    if b <= 0.0 or allowed <= a:
        return MIN_FRACTION
    return max(MIN_FRACTION, min(1.0, ((allowed - a) / b) ** 0.5))


class ScaleCalibration:
    def __init__(self, budget: float = BUDGET) -> None:
        #: The share of each second this scene may take of the GPU
        #: (``Backend.set_scene_budget``).
        self.budget = float(budget)
        self.key: object = None
        self.fade_in = False
        #: The fraction chosen (what is rendered once measuring is over).
        self.factor = 1.0
        #: The last fit, ``(a, b)``, and the allowance it was solved for (ms).
        self.model: "tuple[float, float] | None" = None
        self.allowed = 0.0
        self._current = 1.0              # rendered while measuring
        self._measuring = False
        self._frames = 0
        self._timed = 0
        self._samples: list = []
        self._confirming = False
        self._confirm_left = 0
        self._ease: "tuple[float, float, float] | None" = None   # from, to, t0
        self._done_at: "float | None" = None
        self._settle_at: "float | None" = None   # when to time the fraction in use
        self._settle_left = 0
        self._settling = False

    def reset(self) -> None:
        """A new background: measure it before showing it (:attr:`pending`)."""
        self.key = None
        self._measuring = False
        self._confirming = False
        self._ease = None
        self._done_at = None
        self._settle_at = None

    @property
    def pending(self) -> bool:
        return self.key is None

    @property
    def measuring(self) -> bool:
        return self._measuring

    @property
    def busy(self) -> bool:
        """Measuring in a way that needs a frame every tick: the rise or a
        resize. A check after a decision times the scene at its own rate."""
        return self._measuring and not self._settling

    def begin(self, key: object, fade_in: bool, now: float, adaptive: bool = True) -> None:
        """Measure again when ``key`` (the scene, the size) is new. A scene that
        is not ``adaptive`` (``Shader.adaptive_scale``) is not measured: it
        renders whole, shown at once."""
        if key == self.key:
            if self._settle_at is not None and now >= self._settle_at and not self._measuring:
                # The check: the fraction in use timed again, shown as it is
                # (SETTLE is past the decision's ease).
                self._settle_at, self._ease = None, None
                self.fade_in, self._settling = False, True
                self._measuring, self._frames, self._samples = True, 0, []
                self._timed = 0
                self._current = self.factor
            return
        self._settle_at, self._settling, self._confirming = None, False, False
        if not adaptive:
            # Not measured, drawn whole - and a new one still appears from its
            # backdrop, from now; a new size shows it at once.
            self.key, self.fade_in = key, fade_in
            self._measuring, self._ease = False, None
            self._done_at = now if fade_in else None
            self.factor = self._current = 1.0
            self.model = None
            return
        start = self.fraction(now)
        self.key, self.fade_in = key, fade_in
        self._measuring, self._frames, self._samples = True, 0, []
        self._timed = 0
        self._ease, self._done_at = None, None
        self._current = MIN_FRACTION if fade_in else start
        self._settle_left = SETTLE_ROUNDS

    def set_budget(self, budget: float) -> None:
        """A new share of the GPU: the scene is measured again (as a new one is,
        fading in) unless it has not been yet."""
        budget = min(1.0, max(0.01, float(budget)))
        if budget == self.budget:
            return
        self.budget = budget
        if self.key is not None:
            self.key = (None, None)          # no scene's key: the next begin measures

    def restart(self) -> None:
        """Measure the current key over again (the times so far could not be
        trusted - a backend changing how it times frames)."""
        if self._measuring:
            self._frames, self._timed, self._samples = 0, 0, []
            if self.fade_in and not self._settling:
                self._current = MIN_FRACTION
                self._confirming = False

    def fraction(self, now: float) -> float:
        """The fraction to render this frame."""
        if self._measuring:
            return self._current
        if self._ease is not None:
            f0, f1, t0 = self._ease
            t = (now - t0) / EASE
            if t >= 1.0:
                self._ease = None
                return f1
            t = t * t * (3.0 - 2.0 * t)
            return f0 + (f1 - f0) * t
        return self.factor

    def record(self, ms: "float | None", rate: float, now: float,
               fraction: "float | None" = None) -> bool:
        """A render's time at ``fraction`` (default :meth:`fraction`, this
        frame's; a backend whose GPU times come back a frame or two later
        passes the one they were for), or ``None`` for a frame with no time.
        The scene is drawn ``rate`` times a second. True once decided."""
        if not self._measuring:
            return False
        self._frames += 1
        self.allowed = self.budget * 1000.0 / max(1.0, rate)
        if ms is not None:
            self._timed += 1
        if ms is None or self._timed <= WARM_FRAMES:
            if not self._samples and self._frames >= GIVE_UP_FRAMES:
                self._settle_left = 0
                self._confirming = False
                return self._decide(self._current, now)
            return False                  # nothing new to go by
        if fraction is None:
            fraction = self._current
        if self._settling or self._confirming:
            if abs(fraction - self._current) > 1e-3:
                return False              # a frame from before (times come back late)
            self._samples.append((fraction, ms))
            if len(self._samples) < RESIZE_FRAMES:
                return False
            base = self._current
            med = statistics.median(ms for _, ms in self._samples)
            self.model = (0.0, med / max(base ** 2, 1e-6))
            factor = base * (self.allowed / max(med, 0.1)) ** 0.5
            factor = max(base - SETTLE_MOVE, min(base + SETTLE_MOVE, factor))
            factor = max(MIN_FRACTION, min(1.0, factor))
            still = abs(factor - base) < STEP / 2
            if self._confirming:
                self._confirm_left -= 1
                if not still and self._confirm_left > 0:
                    self._current, self._samples, self._frames = factor, [], 0
                    return False
                self._confirming = False
                self._current = factor        # hidden still: nothing to ease from
            elif still:
                self._settle_left = 0
            return self._decide(factor, now)
        self._samples.append((fraction, ms))
        a, b = self.model = fit(self._samples)
        if not self.fade_in:
            if len(self._samples) >= RESIZE_FRAMES:
                return self._decide(solve(a, b, self.allowed), now)
            return False
        nxt = min(1.0, self._current + STEP)
        spread = len({round(f, 3) for f, _ in self._samples})
        if len(self._samples) < FIT_SAMPLES or spread < 3:
            # Too few points to tell the fixed part from the pixels' part (a
            # fit through two would call it all pixels and stop at once): go
            # by what was measured until there are.
            recent = statistics.median(ms for _, ms in self._samples[-2:])
            if recent > self.allowed * NOISE:
                done = [f for f, ms in self._samples if ms <= self.allowed]
                return self._confirm(max(done) if done else MIN_FRACTION, now)
            if self._current >= 1.0:
                return self._confirm(1.0, now)
            self._current = nxt
            return False
        if a + b * nxt * nxt > self.allowed or self._current >= 1.0:
            # The fit's answer, at most a step past what was drawn (eased to).
            return self._confirm(min(nxt, solve(a, b, self.allowed)), now)
        self._current = nxt
        return False

    def _confirm(self, factor: float, now: float) -> bool:
        """The rise's answer, timed again before the scene is shown."""
        self._confirming, self._confirm_left = True, SETTLE_ROUNDS
        self._current, self._samples, self._frames = factor, [], 0
        return False

    def _decide(self, factor: float, now: float) -> bool:
        start = self._current
        self._measuring = False
        self.factor = factor
        self._done_at = now
        if abs(start - factor) > 1e-3:
            self._ease = (start, factor, now)
        self._settling = False
        if self._settle_left > 0:
            self._settle_left -= 1
            self._settle_at = now + SETTLE
        return True

    def opacity(self, now: float) -> float:
        """How much of the scene to show over its backdrop: none while a new
        one is measured, then rising to all of it over :data:`FADE_IN`."""
        if self.pending:
            return 0.0
        if not self.fade_in:
            return 1.0
        if self._measuring:
            return 0.0
        if self._done_at is None:
            return 1.0
        t = min(1.0, (now - self._done_at) / FADE_IN)
        return t * t * (3.0 - 2.0 * t)

    def appearing(self, now: float) -> bool:
        """A new scene still fading in: its frames must keep coming."""
        return (self.fade_in and not self._measuring and self._done_at is not None
                and now - self._done_at < FADE_IN)
