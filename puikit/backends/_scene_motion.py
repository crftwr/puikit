"""How a shader scene moves over time: its own clock, the rate it runs at, how
present it is, and its seeds - the state a backend's frame tick advances, for a
background or a foreground alike (xefm#1034: background, UI, post effect,
foreground).

A scene runs at full rate while the app is in use and resolves when it is not:
a scene with ``idle="freeze"`` coasts to a stop over the ramp-down span and
holds its last frame; one with ``idle="fade"`` keeps full speed and dissolves
instead (slowing it as well would put a visible deceleration on screen for the
whole fade, the "it has stopped" reading the fade exists to avoid), then drops
its rate outright once nothing of it is left. Reduced motion is not idleness:
it coasts to a stop and never fades. The clock advances only by what was
animated, so a scene parked for an hour resumes where it stopped.

The backend owns when to tick, what "in use" means (its window active, input
recent) and what to draw; this owns only the numbers, so the macOS and Windows
backends - which used to carry the same state machine twice - cannot drift.
"""

from __future__ import annotations

from typing import Any

from ._bg_seed import SceneSeed


def smoothstep(t: float) -> float:
    """Ease ``t`` (0..1) so it leaves 0 and arrives at 1 with zero slope - a
    linear ramp would start and stop the motion with a visible kick."""
    t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
    return t * t * (3.0 - 2.0 * t)


def approach(current: float, target: float, dt: float, up: float, down: float) -> float:
    """Move ``current`` toward ``target`` (both 0..1) by one ``dt`` step, over
    ``up`` seconds when rising and ``down`` when falling (zero snaps)."""
    span = up if target > current else down
    if span <= 0.0:
        return target
    step = dt / span
    if target > current:
        return min(target, current + step)
    return max(target, current - step)


class SceneMotion:
    """One scene's clock, rate, fade and seeds, and whether its tick runs."""

    def __init__(self) -> None:
        self.clock = 0.0
        self.rate = 1.0
        self.fade = 1.0
        self.seeds = SceneSeed()
        self.running = False
        self.last_tick = 0.0
        self.park_retries = 0

    def scene_set(self) -> None:
        """A new scene: from the start of its own clock, at full rate and fully
        present (a theme switch is itself activity), with fresh seeds."""
        self.clock = 0.0
        self.rate = 1.0
        self.fade = 1.0
        self.seeds.background_set()
        self.park_retries = 0
        self.running = False

    def arm(self, now: float) -> None:
        """The tick (re)starts: the first step's dt is from now, not the whole
        stretch it was parked for."""
        self.running = True
        self.last_tick = now

    @staticmethod
    def dissolves(scene: Any, reduced_motion: bool) -> bool:
        """Whether ``scene`` answers an idle park by dissolving rather than
        freezing - never under reduced motion."""
        return bool(getattr(scene, "fades_when_idle", False)) and not reduced_motion

    @staticmethod
    def rate_target(in_use: bool, reduced_motion: bool) -> float:
        """The rate a freezing scene heads toward: full while in use, zero once
        not, and zero under reduced motion whatever the scene says."""
        if reduced_motion:
            return 0.0
        return 1.0 if in_use else 0.0

    @staticmethod
    def fade_target(scene: Any, in_use: bool, reduced_motion: bool) -> float:
        """How present the scene heads toward: full unless it fades when idle
        and the app is idle. Reduced motion never fades (a dissolve is motion)."""
        if not getattr(scene, "fades_when_idle", False) or reduced_motion:
            return 1.0
        return 1.0 if in_use else 0.0

    def step(self, now: float, scene: Any, in_use: bool, reduced_motion: bool,
             up: float, down: float, fade_target: "float | None" = None) -> float:
        """Advance by the time since the last step (at most 0.25 s, so a stalled
        thread resumes the motion instead of lurching): ease the fade and the
        rate toward their targets and the clock by what was animated. Returns
        the fade target, for :meth:`settled`."""
        dt = min(max(0.0, now - self.last_tick), 0.25)
        self.last_tick = now
        if fade_target is None:
            fade_target = self.fade_target(scene, in_use, reduced_motion)
        self.fade = approach(self.fade, fade_target, dt, up, down)
        if self.dissolves(scene, reduced_motion):
            self.rate = 1.0 if self.fade > 0.0 else 0.0
        else:
            self.rate = approach(self.rate, self.rate_target(in_use, reduced_motion), dt, up, down)
        self.clock += dt * smoothstep(self.rate)
        # A reseed owed since parking is paid once the app is really in use again.
        self.seeds.tick(dt, in_use and not reduced_motion)
        return fade_target

    def settled(self, fade_target: float) -> bool:
        """Fully coasted and fully resolved: the tick may park."""
        return self.rate <= 0.0 and self.fade == fade_target

    def park(self) -> None:
        self.running = False
        self.seeds.parked()


def motion_alias(name: str, owner: str = "_bg_motion") -> property:
    """A backend attribute that reads and writes ``name`` of its SceneMotion
    (``owner``): the background's old ``_bg_clock``-style names, kept."""
    return property(lambda self: getattr(getattr(self, owner), name),
                    lambda self, value: setattr(getattr(self, owner), name, value))
