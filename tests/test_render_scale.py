"""The shader background's scale, measured (_render_scale)."""
from puikit.backends._render_scale import (FADE_TAIL, LEVELS, TIMED_FRAMES, WARM_FRAMES,
                                           ScaleCalibration, choose)

PER_LEVEL = WARM_FRAMES + TIMED_FRAMES
VM_PELAGIC = {0.35: 4.2, 0.5: 7.5, 0.75: 15.0, 1.0: 26.0}   # ms, a VMware guest
REAL_GPU = {0.35: 0.5, 0.5: 0.7, 0.75: 1.2, 1.0: 2.0}


def _run(cal, ms_by_level, rate=30, t=0.0):
    drawn = []
    while cal.measuring:
        level = cal.level
        drawn.append(level)
        t += 0.033
        cal.record(ms_by_level[level] + (40.0 if len(drawn) % PER_LEVEL == 1 else 0.0), rate, t)
    return drawn, t


def test_coarsest_first_and_stops_at_the_first_level_over_budget():
    cal = ScaleCalibration()
    cal.begin(("scene", 800, 600), fade_in=True)
    drawn, _ = _run(cal, VM_PELAGIC)
    # 0.75 is over a quarter of the GPU at 30 a second: 1.0 is never drawn.
    assert drawn == [0.35] * PER_LEVEL + [0.5] * PER_LEVEL + [0.75] * PER_LEVEL
    assert cal.factor == 0.5
    assert set(cal.measured) == {0.35, 0.5, 0.75}


def test_a_fast_gpu_keeps_the_scene_scale():
    cal = ScaleCalibration()
    cal.begin("k", fade_in=True)
    drawn, _ = _run(cal, REAL_GPU)
    assert len(drawn) == len(LEVELS) * PER_LEVEL and cal.factor == 1.0


def test_warm_up_frames_do_not_count():
    cal = ScaleCalibration()
    cal.begin("k", fade_in=False)
    _run(cal, REAL_GPU)                    # the first frame of each level is +40 ms
    assert cal.factor == 1.0


def test_a_new_background_is_hidden_then_fades_in():
    cal = ScaleCalibration()
    cal.reset()
    assert cal.pending and cal.opacity(0.0) == 0.0
    cal.begin(("scene", 800, 600), fade_in=True)
    assert cal.opacity(0.0) == 0.0
    seen = []
    t = 0.0
    while cal.measuring:
        t += 0.033
        cal.record(REAL_GPU[cal.level], 30, t)
        seen.append(cal.opacity(t))
    assert seen == sorted(seen) and seen[-1] < 1.0     # rising, not there yet
    assert cal.opacity(t + FADE_TAIL / 2) < 1.0
    assert cal.opacity(t + FADE_TAIL) == 1.0


def test_a_new_size_keeps_showing_and_the_same_key_is_kept():
    cal = ScaleCalibration()
    cal.begin(("scene", 800, 600), fade_in=True)
    _run(cal, VM_PELAGIC)
    cal.begin(("scene", 800, 600), fade_in=False)
    assert not cal.measuring
    cal.begin(("scene", 1024, 768), fade_in=False)
    assert cal.measuring and cal.opacity(0.0) == 1.0 and cal.factor == 0.5
    _run(cal, REAL_GPU)
    assert cal.factor == 1.0


def test_untimed_frames_give_up_on_the_scene_scale():
    cal = ScaleCalibration()
    cal.begin("k", fade_in=True)
    t = 0.0
    while cal.measuring:
        t += 0.033
        cal.record(None, 30, t)
    assert cal.factor == 1.0


def test_choose():
    assert choose(VM_PELAGIC, 30) == 0.5
    assert choose(REAL_GPU, 30) == 1.0
    assert choose(VM_PELAGIC, 60) == 0.35
    assert choose({1.0: 90.0, 0.35: 30.0}, 30) == 0.35
