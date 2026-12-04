"""Where a keystroke's time goes in TerminalView (``PUIKIT_TERM_TRACE``).

A development aid for xefm#1034, off unless the variable is set and costing
one attribute test per hook then. Set it to a file path to append there, or to
``1`` for ``~/puikit-terminal-trace.log``. One line per keystroke, written when
the next key comes (or the view closes):

    key 'down' 3B | write 0.05 | out 2.31 (3 chunks 1840B sync) | drain 2.90 |
    frame 6.12 (upd 0.80 draw 2.10) | shown 14.80 (raster 7.90) | last 9.40 |
    frames 3 (1 before out) | gap 41

All times are milliseconds from the key event reaching the view:

- ``write``: the bytes handed to the pty.
- ``out``: the first output byte read back (the program's answer), how many
  ``read()`` chunks the answer came in until the next key, their size, and
  ``sync`` if it used synchronized output (mode 2026).
- ``drain``: the first output fed to libghostty on the UI thread.
- ``frame``: the first frame drawn after that, not held by synchronized
  output, whose rows changed - the one that shows the answer - and how long
  its libghostty row update and its draw took.
- ``shown``: where the backend reports its rasterization (macOS: the view's
  ``drawRect_``), when the first one after that frame ended - the answer on
  screen - and how long it took.
- ``last``: the last frame drawn before the next key.
- ``frames``: frames the view drew for this key, and how many of them came
  before the answer did (they show nothing new).
- ``gap``: time to the next key, for telling a held key's repeats apart.
"""

from __future__ import annotations

import os
import threading
import time

ENV = "PUIKIT_TERM_TRACE"

#: The trace of the view that last took a key, for a backend to report its
#: rasterization to (:func:`rasterized`); None while nothing traces.
active: "KeyTrace | None" = None


def rasterized(start: float, end: float) -> None:
    """A backend drew a frame to the screen between ``start`` and ``end``
    (``time.perf_counter``). Cheap when nothing traces."""
    trace = active
    if trace is not None:
        trace.raster(start, end)


def wanted() -> bool:
    return bool(os.environ.get(ENV))


def _path() -> str:
    value = os.environ.get(ENV, "")
    if value in ("", "1", "true", "yes"):
        return os.path.expanduser("~/puikit-terminal-trace.log")
    return os.path.expanduser(value)


class KeyTrace:
    """The timeline of the keystroke in flight. Output arrives on the pty
    reader thread; everything else on the UI thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path = _path()
        self._t0: float | None = None
        self._label = ""

    def _ms(self, t: float) -> float:
        return (t - self._t0) * 1000 if self._t0 is not None else 0.0

    def key(self, label: str, nbytes: int) -> None:
        global active
        active = self
        now = time.perf_counter()
        with self._lock:
            if self._t0 is not None:
                self._flush(gap=self._ms(now))
            self._t0 = now
            self._label = f"{label!r} {nbytes}B"
            self._write = None
            self._out = None
            self._chunks = 0
            self._bytes = 0
            self._sync = False
            self._drain = None
            self._frame = None
            self._frame_cost = (0.0, 0.0)
            self._last = None
            self._shown = None
            self._raster_ms = 0.0
            self._frames = 0
            self._before = 0
            self._held = 0

    def written(self) -> None:
        if self._t0 is not None and self._write is None:
            self._write = time.perf_counter()

    def output(self, data: bytes) -> None:
        now = time.perf_counter()
        with self._lock:
            if self._t0 is None:
                return
            if self._out is None:
                self._out = now
            self._chunks += 1
            self._bytes += len(data)
            if b"\x1b[?2026h" in data:
                self._sync = True

    def drained(self) -> None:
        with self._lock:
            if self._t0 is not None and self._out is not None and self._drain is None:
                self._drain = time.perf_counter()

    def frame(self, update_ms: float, draw_ms: float, held: bool = False,
              rebuilt: int = 1) -> None:
        now = time.perf_counter()
        with self._lock:
            if self._t0 is None:
                return
            self._frames += 1
            self._last = now
            if self._drain is None:
                self._before += 1
            elif held:
                self._held += 1     # mode 2026: the previous screen, on purpose
            elif self._frame is None and rebuilt:
                self._frame = now
                self._frame_cost = (update_ms, draw_ms)

    def raster(self, start: float, end: float) -> None:
        with self._lock:
            if (self._t0 is not None and self._frame is not None
                    and self._shown is None and start >= self._frame):
                self._shown = end
                self._raster_ms = (end - start) * 1000

    def close(self) -> None:
        global active
        if active is self:
            active = None
        with self._lock:
            if self._t0 is not None:
                self._flush(gap=None)
                self._t0 = None

    def _flush(self, gap: float | None) -> None:
        def at(t):
            return f"{self._ms(t):.2f}" if t is not None else "-"
        sync = " sync" if self._sync else ""
        upd, drw = self._frame_cost
        line = (f"key {self._label} | write {at(self._write)} | "
                f"out {at(self._out)} ({self._chunks} chunks {self._bytes}B{sync}) | "
                f"drain {at(self._drain)} | frame {at(self._frame)} "
                f"(upd {upd:.2f} draw {drw:.2f}) | "
                f"shown {at(self._shown)} (raster {self._raster_ms:.2f}) | last {at(self._last)} | "
                f"frames {self._frames} ({self._before} before out, {self._held} held)"
                + (f" | gap {gap:.0f}" if gap is not None else "") + "\n")
        try:
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass
