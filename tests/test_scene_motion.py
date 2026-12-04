"""A shader scene's motion over time (_scene_motion): the state machine the
macOS and Windows backends share for a background and a foreground."""
from types import SimpleNamespace

import pytest

from puikit.backends._scene_motion import SceneMotion, approach, smoothstep

FREEZE = SimpleNamespace(fades_when_idle=False)
FADE = SimpleNamespace(fades_when_idle=True)
UP, DOWN = 15.0, 40.0


def run(motion, scene, in_use, seconds, reduced=False, t0=0.0, dt=0.05):
    t = t0
    target = None
    while t < t0 + seconds:
        t += dt
        target = motion.step(t, scene, in_use, reduced, UP, DOWN)
    return t, target


def test_a_new_scene_starts_at_full_rate_from_its_own_clock():
    m = SceneMotion()
    m.clock, m.rate, m.fade = 9.0, 0.2, 0.3
    m.scene_set()
    assert (m.clock, m.rate, m.fade, m.running) == (0.0, 1.0, 1.0, False)


def test_in_use_the_clock_runs_at_real_time():
    m = SceneMotion()
    m.arm(0.0)
    t, _ = run(m, FREEZE, True, 2.0)
    assert m.clock == pytest.approx(t, abs=0.06)


def test_a_freezing_scene_coasts_to_a_stop_and_settles():
    m = SceneMotion()
    m.arm(0.0)
    t, target = run(m, FREEZE, False, DOWN + 1)
    assert m.rate == 0.0 and m.fade == 1.0 and m.settled(target)
    stopped = m.clock
    run(m, FREEZE, False, 5.0, t0=t)
    assert m.clock == stopped                     # parked: the clock holds


def test_a_fading_scene_keeps_its_speed_while_it_dissolves():
    m = SceneMotion()
    m.arm(0.0)
    t, target = run(m, FADE, False, DOWN / 2)
    assert 0.0 < m.fade < 1.0 and m.rate == 1.0   # no deceleration on screen
    t, target = run(m, FADE, False, DOWN, t0=t)
    assert m.fade == 0.0 and m.rate == 0.0 and m.settled(target)


def test_reduced_motion_coasts_to_a_still_frame_and_never_fades():
    m = SceneMotion()
    m.arm(0.0)
    _, target = run(m, FADE, True, DOWN + 1, reduced=True)
    assert m.rate == 0.0 and m.fade == 1.0 and target == 1.0


def test_a_stall_does_not_lurch_the_clock():
    m = SceneMotion()
    m.arm(0.0)
    m.step(30.0, FREEZE, True, False, UP, DOWN)   # the thread was held 30 s
    assert m.clock == pytest.approx(0.25)


def test_arm_measures_the_next_step_from_now():
    m = SceneMotion()
    m.arm(100.0)
    m.step(100.1, FREEZE, True, False, UP, DOWN)
    assert m.running and m.clock == pytest.approx(0.1)
    m.park()
    assert not m.running


def test_the_ramps():
    assert approach(0.0, 1.0, 1.0, up=2.0, down=4.0) == pytest.approx(0.5)
    assert approach(1.0, 0.0, 1.0, up=2.0, down=4.0) == pytest.approx(0.75)
    assert approach(0.0, 1.0, 0.1, up=0.0, down=4.0) == 1.0
    assert smoothstep(0.0) == 0.0 and smoothstep(1.0) == 1.0 and smoothstep(0.5) == 0.5
