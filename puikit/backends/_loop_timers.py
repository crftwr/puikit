"""Timers for a backend whose own loop waits for input with a timeout (the
terminal backends, VT and curses): ``call_later`` as the GUI backends give it.

- ``call_later(0)`` runs once the input already waiting is handled, before
  the loop waits again - not at the next idle wake (up to 50 ms, and never
  while keys keep coming). That is when Panel draws a frame it put off behind
  input (xefm#1034).
- ``call_later(d)`` runs at its deadline: the loop's wait is cut short for
  it, as an OS timer would wake the loop.
- The animation ticks run every ``tick_interval`` by the clock, whether or
  not input came in between, as the GUI backends' tick timers do.

The backend asks ``timeout_ms`` how long it may wait for input, runs
``run_due`` after every turn and ``run_soon`` when it has no input left."""

from __future__ import annotations

import heapq
import itertools
import time
from collections.abc import Callable


class LoopTimers:
    def __init__(self, tick_interval: float) -> None:
        self.tick_interval = tick_interval
        self._soon: list = []                # [id, callback]
        self._heap: list = []                # (deadline, id, callback)
        self._cancelled: set = set()
        self._ids = itertools.count()
        self._next_tick: "float | None" = None

    def call_later(self, delay_seconds: float, callback: Callable[[], None]) -> Callable[[], None]:
        timer_id = next(self._ids)
        if delay_seconds <= 0:
            self._soon.append((timer_id, callback))
        else:
            heapq.heappush(self._heap, (time.monotonic() + delay_seconds, timer_id, callback))

        def cancel() -> None:
            self._cancelled.add(timer_id)
        return cancel

    @property
    def has_soon(self) -> bool:
        return any(i not in self._cancelled for i, _c in self._soon)

    def run_soon(self) -> None:
        """Run the zero-delay calls queued so far (not those they queue)."""
        soon, self._soon = self._soon, []
        for timer_id, callback in soon:
            if timer_id in self._cancelled:
                self._cancelled.discard(timer_id)
                continue
            callback()

    def timeout_ms(self, wait_ms: int, ticking: bool) -> int:
        """How long the loop may wait for input: ``wait_ms`` at most, less
        when a timer or the next tick is due sooner."""
        now = time.monotonic()
        until = wait_ms / 1000.0
        if self._heap:
            until = min(until, self._heap[0][0] - now)
        if ticking and self._next_tick is not None:
            until = min(until, self._next_tick - now)
        return max(0, int(until * 1000 + 0.999))

    def run_due(self, run_ticks: Callable[[], None], ticking: bool) -> None:
        """Run the timers whose deadline has passed, then the ticks if one
        is due."""
        now = time.monotonic()
        while self._heap and self._heap[0][0] <= now:
            _deadline, timer_id, callback = heapq.heappop(self._heap)
            if timer_id in self._cancelled:
                self._cancelled.discard(timer_id)
                continue
            callback()
        if not ticking:
            self._next_tick = None
            return
        if self._next_tick is None:
            self._next_tick = now + self.tick_interval
        elif now >= self._next_tick:
            # A turn that ran long skips the ticks it missed, not crowds them.
            self._next_tick += self.tick_interval
            if self._next_tick <= now:
                self._next_tick = now + self.tick_interval
            run_ticks()
