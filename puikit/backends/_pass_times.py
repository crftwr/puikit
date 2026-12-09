"""Per-pass GPU times of a background scene (``PUIKIT_PASS_TIMES=1``, #295).

A scene is a graph of passes (``Shader.passes``); the frame's GPU time says
what the whole costs, not which pass. With the variable set, the Metal and
Direct3D 11 renderers time each frame pass and log the averages every few
seconds (logger ``puikit.backends._pass_times``, INFO)::

    pass times, ms (starfield, 180 frames): xm_clear -> sf 0.02 |
    sf_star_vs/sf_star_fs -> sf 0.21 | sf_composite -> screen 0.30 | total 0.53

A pass is named as its encoder is in a GPU capture: ``entry -> target`` for a
full-screen pass, ``vertex/entry -> target`` for a geometry pass, ``screen``
for the frame's own output. The once passes are not timed.

How each backend times a pass:

- **Metal**: each pass gets a command buffer of its own, committed in order,
  and its time runs to the buffer's ``GPUEndTime`` from its ``GPUStartTime``
  or from the pass before's end, whichever is later: the GPU takes a buffer
  up before the one ahead of it is done, and waits (:class:`FrameSpans`).
  Nothing waits on the CPU.
- **Direct3D 11**: the GPU is waited for before the frame and after each pass
  (an event query), and a pass's time is the wall time between - an upper
  bound that also counts the submission. It works where timestamp queries do
  not (the VMware SVGA adapter reports every interval disjoint), and it is
  what the GL ES backends do (``glFinish``).

The frames the render scale is being measured with are not timed, and timing
does not move the scale: it is measured as before and then held, so the times
are of the scale it settled on. A development aid: off unless the variable is
set, costing nothing then. A test (or a tool) may set a renderer's
``pass_times`` to a :class:`PassTimes` of its own and read it with
:meth:`PassTimes.take`.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

ENV = "PUIKIT_PASS_TIMES"

#: Seconds between two logged lines.
LOG_EVERY = 3.0

logger = logging.getLogger(__name__)


def wanted(environ: Any = None) -> bool:
    """True when the variable asks for pass times."""
    value = (os.environ if environ is None else environ).get(ENV, "")
    return value not in ("", "0")


class PassTimes:
    """The GPU times of a renderer's passes, summed by pass until taken.

    :meth:`add` may come from any thread (Metal's completion handlers run on
    one of Metal's); the rest from the thread that renders. ``log`` makes
    :meth:`frame_done` log the averages every :data:`LOG_EVERY` seconds."""

    def __init__(self, log: bool = False) -> None:
        self.log = log
        self._lock = threading.Lock()
        self._sums: "dict[str, float]" = {}
        self._counts: "dict[str, int]" = {}
        self._frames = 0
        self._since = time.monotonic()
        #: The GPU end of the last frame :class:`FrameSpans` timed.
        self.last_end: "float | None" = None

    @classmethod
    def from_env(cls, environ: Any = None) -> "PassTimes | None":
        """A logging collector when the variable asks for one, else None."""
        return cls(log=True) if wanted(environ) else None

    def add(self, label: str, ms: float) -> None:
        """One pass of one frame took ``ms`` on the GPU."""
        with self._lock:
            self._sums[label] = self._sums.get(label, 0.0) + ms
            self._counts[label] = self._counts.get(label, 0) + 1

    def frame_done(self, scene: str = "") -> None:
        """A frame's passes are all submitted; log when it is time."""
        self._frames += 1
        if not self.log:
            return
        now = time.monotonic()
        if now - self._since < LOG_EVERY:
            return
        frames, self._frames, self._since = self._frames, 0, now
        times = self.take()
        if times:
            logger.info(format_line(times, scene, frames))

    def spans(self, labels: "list[str]") -> "FrameSpans":
        """One frame's passes, timed from GPU start and end times."""
        return FrameSpans(self, labels)

    def take(self) -> "list[tuple[str, float]]":
        """``(pass, average ms)`` of each pass timed since the last call, in the
        order the passes first came."""
        with self._lock:
            out = [(label, total / self._counts[label]) for label, total in self._sums.items()]
            self._sums.clear()
            self._counts.clear()
        return out


class FrameSpans:
    """One frame's passes as GPU (start, end) spans, in seconds, which may come
    in any order and from any thread. Once all have, each pass's time goes to
    the :class:`PassTimes`: from its start, or from the end of the pass before
    if that is later - a buffer the GPU took up early waits there for the one
    before it, and that wait is not its time. A frame with a failed pass
    gives none."""

    def __init__(self, times: PassTimes, labels: "list[str]") -> None:
        self._times = times
        self._labels = list(labels)
        self._spans: "list[tuple[float, float] | None | bool]" = [None] * len(self._labels)
        self._lock = threading.Lock()

    def done(self, i: int, start: float, end: float) -> None:
        self._set(i, (start, end))

    def failed(self, i: int) -> None:
        self._set(i, False)

    def _set(self, i: int, span: "tuple[float, float] | bool") -> None:
        with self._lock:
            self._spans[i] = span
            if any(s is None for s in self._spans):
                return
            spans, self._spans = self._spans, []
        if not spans or any(s is False for s in spans):
            return
        # The first pass may wait for the frame before's last one too.
        before = self._times.last_end
        for label, (start, end) in zip(self._labels, spans):
            begin = start if before is None else max(start, before)
            self._times.add(label, max(0.0, end - begin) * 1000.0)
            before = end
        self._times.last_end = before


def format_line(times: "list[tuple[str, float]]", scene: str = "", frames: int = 0) -> str:
    """The logged line for ``times`` (see the module docstring)."""
    what = ", ".join(part for part in (scene, f"{frames} frames" if frames else "") if part)
    body = " | ".join(f"{label} {ms:.2f}" for label, ms in times)
    total = sum(ms for _label, ms in times)
    return f"pass times, ms{f' ({what})' if what else ''}: {body} | total {total:.2f}"
