"""Panel.render puts a frame off while input waits in the queue (xefm held-key overrun).

Run with: python -m pytest tests/test_render_defer.py -v
"""

import time
import unittest

from puikit import Panel
from puikit.backends.memory_backend import MemoryBackend


class _Backend(MemoryBackend):
    def __init__(self, capabilities=None):
        super().__init__(width=40, height=10, capabilities=capabilities)
        self.pending = False
        self.timers = []

    def input_pending(self):
        return self.pending

    def call_later(self, delay_seconds, callback):
        self.timers.append(callback)
        return lambda: None


class RenderDefer(unittest.TestCase):

    def setUp(self):
        self.b = _Backend()
        self.b.open()
        self.panel = Panel(self.b)
        self.frames = 0
        impl = self.panel._render_impl

        def counted():
            self.frames += 1
            impl()
        self.panel._render_impl = counted

    def tearDown(self):
        self.b.close()

    def test_renders_when_nothing_waits(self):
        self.panel.render()
        self.panel.render()
        self.assertEqual(self.frames, 2)
        self.assertEqual(self.b.timers, [])

    def test_first_frame_after_a_pause_is_never_put_off(self):
        self.b.pending = True
        self.panel.render()
        self.assertEqual(self.frames, 1)

    def test_burst_renders_once_when_the_queue_drains(self):
        self.panel.render()
        self.b.pending = True
        for _ in range(5):
            self.panel.render()
        self.assertEqual(self.frames, 1)
        self.assertEqual(len(self.b.timers), 1, "one timer for the whole burst")
        self.b.pending = False
        self.b.timers.pop()()
        self.assertEqual(self.frames, 2)

    def test_owed_timer_does_nothing_once_a_frame_was_drawn(self):
        self.panel.render()
        self.b.pending = True
        self.panel.render()
        self.b.pending = False
        self.panel.render()           # drawn directly, pays the debt
        self.b.timers.pop()()
        self.assertEqual(self.frames, 2)

    def test_long_burst_still_shows_progress(self):
        self.panel.render()
        self.b.pending = True
        self.panel.render()
        self.assertEqual(self.frames, 1)
        self.panel._last_frame_time = time.monotonic() - Panel.DEFER_MAX_SECONDS
        self.panel.render()
        self.assertEqual(self.frames, 2)


    def test_the_owed_frame_is_drawn_even_with_input_still_waiting(self):
        # The timer runs after the waiting input; input still there is input
        # the backend has not handed over yet. Deferring again would re-arm
        # the timer in a busy loop (seen on macOS, xefm#1034).
        self.panel.render()
        self.b.pending = True
        self.panel.render()
        self.b.timers.pop()()
        self.assertEqual(self.frames, 2)
        self.assertEqual(self.b.timers, [], "no timer re-armed")

    def test_the_owed_frame_goes_through_a_wrapped_render(self):
        drawn = []
        real = self.panel.render

        def wrapped():
            drawn.append(1)
            real()
        self.panel.render = wrapped
        real()
        self.b.pending = True
        real()
        self.b.timers.pop()()
        self.assertEqual(drawn, [1])
        self.assertEqual(self.frames, 2)



class TransitionEndNotDeferred(unittest.TestCase):
    """The frame a finished fade draws is never put off: the backend repaints
    right after the hook, and a deferred frame left it painting the last
    frame's layer at rest - a viewer that had faded out flashed back when the
    key-up of the Esc that closed it was waiting (xefm viewer flicker)."""

    def test_fade_out_end_renders_even_with_input_waiting(self):
        from puikit.capability import PROFILE_GUI_DESKTOP
        from puikit.widgets.label import Label
        b = _Backend(PROFILE_GUI_DESKTOP)
        b.open()
        try:
            panel = Panel(b)
            view = Label("viewer")
            panel.push_layer(view, hints={"cover": True})
            panel.render()
            frames = []
            impl = panel._render_impl
            panel._render_impl = lambda: (frames.append(1), impl())[1]
            closed = []
            panel.animate(view, hints={
                "transition": "fade", "out": True, "duration_ms": 70,
                "on_complete": lambda: (panel.remove_layer(view), closed.append(1))})
            hook = b.animate_calls[-1][1]["on_complete"]
            b.pending = True            # the Esc key-up is in the queue
            hook()
            self.assertEqual(closed, [1])
            self.assertEqual(frames, [1], "drawn at once, not owed")
            self.assertFalse(panel._frame_owed)
            self.assertFalse(panel._paying_owed)
        finally:
            b.close()

if __name__ == "__main__":
    unittest.main()
