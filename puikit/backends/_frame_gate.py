"""``Shader.frame_rate`` as a backend's display ticks meet it.

A scene asking for 30 frames a second on a 60 Hz display is drawn at every
other tick - but ticks are never exactly 1/60 s apart, and a strict "at
least 1/30 s since the last frame" turns a tick 33.2 ms after it into a skip,
the next frame coming a tick later (50 ms): 22-25 frames a second, not 30.
Asking 60 of a 60 Hz display the same way dropped every tick that came early,
about 40 a second (xefm#1034, measured on Android). So a frame is due once
the interval *less half a tick* has passed: the tick nearest the interval
draws, whichever side of it it falls. The web client and Android's
BackgroundView apply the same rule."""

from __future__ import annotations


class FrameGate:
    """Whether a frame is due at ``now`` (seconds) for a rate of ``rate``
    frames a second (0: every tick). Each call is a tick; ``due`` records
    the tick, and the frame when it says yes."""

    def __init__(self) -> None:
        self.last_frame = 0.0
        self.last_tick = 0.0

    def due(self, now: float, rate: float) -> bool:
        tick = now - self.last_tick if self.last_tick else 0.0
        self.last_tick = now
        if rate > 0.0 and self.last_frame:
            interval = 1.0 / rate
            if now - self.last_frame < interval - 0.5 * min(tick, interval):
                return False
        self.last_frame = now
        return True

    def reset(self) -> None:
        """The next tick draws (a new scene, a new size, a fade)."""
        self.last_frame = 0.0
