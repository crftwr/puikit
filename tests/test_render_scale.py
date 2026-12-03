"""The shader background's scale, measured (_render_scale)."""
from puikit.backends._render_scale import LEVELS, TIMED_FRAMES, WARM_FRAMES, ScaleCalibration, choose


def test_choose_the_finest_level_within_the_budget():
    # Pelagic in a VMware guest: 23-30 ms at its own scale, 30 a second.
    measured = {1.0: 26.0, 0.75: 15.0, 0.5: 7.5, 0.35: 4.2}
    assert choose(measured, 30) == 0.5
    # A real GPU: everything fits.
    assert choose({1.0: 2.0, 0.75: 1.2, 0.5: 0.7, 0.35: 0.5}, 30) == 1.0
    # Drawn every refresh, the budget per frame is half as much.
    assert choose(measured, 60) == 0.35


def test_nothing_fits_takes_the_coarsest():
    assert choose({1.0: 90.0, 0.5: 40.0, 0.35: 30.0}, 30) == 0.35


def _run(cal, ms_by_level, rate=30):
    frames = 0
    while cal.measuring:
        for level in reversed(cal.levels):
            cal.record(level, ms_by_level[level] + (50.0 if frames < WARM_FRAMES else 0.0))
        frames += 1
        cal.frame_done(rate)
    return frames


def test_measures_once_per_key_and_ignores_warm_up_frames():
    cal = ScaleCalibration()
    assert not cal.measuring and cal.factor == 1.0
    cal.begin(("scene", 800, 600))
    times = {1.0: 26.0, 0.75: 15.0, 0.5: 7.5, 0.35: 4.2}
    assert _run(cal, times) == WARM_FRAMES + TIMED_FRAMES
    assert cal.factor == 0.5                      # the warm-up's +50 ms never counted
    cal.begin(("scene", 800, 600))
    assert not cal.measuring                      # the same key: kept
    cal.begin(("scene", 1024, 768))
    assert cal.measuring and cal.factor == 0.5    # the old choice stands meanwhile
    _run(cal, {lv: 1.0 for lv in LEVELS})
    assert cal.factor == 1.0
