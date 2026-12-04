"""Shader.frame_rate against jittery display ticks (_frame_gate)."""
import random

from puikit.backends._frame_gate import FrameGate


def _frames(hz, rate, seconds=10.0, jitter=0.0015, seed=1):
    r = random.Random(seed)
    gate, t, n = FrameGate(), 1.0, 0
    for _ in range(int(seconds * hz)):
        t += 1.0 / hz
        if gate.due(t + r.uniform(-jitter, jitter), rate):
            n += 1
    return n / seconds


def test_every_tick_without_a_rate():
    assert _frames(60, 0) == 60


def test_a_rate_equal_to_the_display_draws_every_tick():
    # The strict rule dropped every early tick: about 40 of 60.
    assert _frames(60, 60) == 60


def test_half_the_display_rate_draws_every_other_tick():
    # The strict rule gave 22-25.
    assert abs(_frames(60, 30) - 30) <= 0.5
    assert abs(_frames(120, 30) - 30) <= 0.5


def test_a_rate_above_the_display_draws_every_tick():
    assert _frames(60, 144) == 60


def test_reset_draws_the_next_tick():
    gate = FrameGate()
    assert gate.due(1.0, 30)
    assert not gate.due(1.0167, 30)
    gate.reset()
    assert gate.due(1.0334, 30)
