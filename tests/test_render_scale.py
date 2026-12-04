"""The shader background's fraction of its scale, measured (_render_scale)."""
from puikit.backends._render_scale import (EASE, FADE_TAIL, MIN_FRACTION, ScaleCalibration,
                                           fit, solve)


def cost(a, b):
    return lambda f: a + b * f * f


VM_PELAGIC = cost(1.5, 24.0)     # ms; 25.5 at its own scale in a VMware guest
REAL_GPU = cost(0.3, 1.7)


def _fade_in(cal, model, rate=30, t=0.0):
    seen = []
    cal.begin(("scene", 800, 600), fade_in=True, now=t)
    while cal.measuring:
        t += 0.033
        f = cal.fraction(t)
        seen.append((f, cal.opacity(t)))
        cal.record(model(f), rate, t)
    return seen, t


def test_fit_recovers_fixed_and_pixel_parts():
    a, b = fit([(f, VM_PELAGIC(f)) for f in (0.3, 0.4, 0.5, 0.6)])
    assert abs(a - 1.5) < 1e-6 and abs(b - 24.0) < 1e-6
    assert solve(a, b, 8.33) == ((8.33 - 1.5) / 24.0) ** 0.5
    assert solve(a, b, 1.0) == MIN_FRACTION and solve(0.1, 1.0, 100.0) == 1.0


def test_a_new_background_rises_without_steps_and_stops_at_the_budget():
    cal = ScaleCalibration()
    seen, t = _fade_in(cal, VM_PELAGIC)
    fractions = [f for f, _ in seen]
    assert fractions[0] == MIN_FRACTION and fractions == sorted(fractions)
    assert max(b - a for a, b in zip(fractions, fractions[1:])) <= 0.05 + 1e-9
    # A quarter of the GPU at 30 a second: 8.33 ms, so about 0.53 of its scale.
    assert abs(cal.factor - ((8.333 - 1.5) / 24.0) ** 0.5) < 0.01
    assert max(fractions) < 0.6                     # nothing much dearer was drawn
    assert cal.fraction(t + EASE) == cal.factor


def test_a_fast_gpu_reaches_the_scene_scale():
    cal = ScaleCalibration()
    _fade_in(cal, REAL_GPU)
    assert cal.factor == 1.0


def test_it_fades_in_from_hidden():
    cal = ScaleCalibration()
    cal.reset()
    assert cal.pending and cal.opacity(0.0) == 0.0
    seen, t = _fade_in(cal, REAL_GPU)
    ops = [o for _, o in seen]
    assert ops[0] == 0.0 and ops == sorted(ops) and ops[-1] < 1.0
    assert cal.opacity(t + FADE_TAIL / 2) < 1.0 and cal.opacity(t + FADE_TAIL) == 1.0


def test_a_resize_keeps_showing_and_eases_to_the_new_fraction():
    cal = ScaleCalibration()
    _, t = _fade_in(cal, VM_PELAGIC)
    t += EASE                                       # the fade-in's own ease done
    before = cal.factor
    cal.begin(("scene", 800, 600), fade_in=False, now=t)
    assert not cal.measuring                        # the same key
    cal.begin(("scene", 400, 300), fade_in=False, now=t)
    assert cal.measuring and cal.opacity(t) == 1.0 and cal.fraction(t) == before
    small = cost(0.4, 6.0)                          # a quarter of the pixels
    while cal.measuring:
        t += 0.033
        cal.record(small(cal.fraction(t)), 30, t)
    assert cal.factor == 1.0
    mid = cal.fraction(t + EASE / 2)
    assert before < mid < 1.0 and cal.fraction(t + EASE) == 1.0


def test_untimed_frames_give_up_and_keep_the_fraction():
    cal = ScaleCalibration()
    cal.begin("k", fade_in=True, now=0.0)
    t = 0.0
    while cal.measuring:
        t += 0.033
        cal.record(None, 30, t)
    assert cal.factor == MIN_FRACTION


def test_a_big_fixed_part_does_not_stop_the_rise_early():
    # Mostly fixed cost: two points through the origin would predict a steep
    # rise and stop at the first step.
    cal = ScaleCalibration()
    _fade_in(cal, cost(5.5, 6.0))       # 6.0 ms at 0.3, 8.3 at about 0.68
    assert cal.factor > 0.6


def test_restart_measures_again_from_the_start():
    cal = ScaleCalibration()
    cal.begin("k", fade_in=True, now=0.0)
    t = 0.0
    for _ in range(6):
        t += 0.033
        cal.record(VM_PELAGIC(cal.fraction(t)), 30, t)
    assert cal.fraction(t) > MIN_FRACTION
    cal.restart()
    assert cal.measuring and cal.fraction(t) == MIN_FRACTION and cal.opacity(t) == 0.0
    while cal.measuring:
        t += 0.033
        cal.record(VM_PELAGIC(cal.fraction(t)), 30, t)
    assert abs(cal.factor - ((8.333 - 1.5) / 24.0) ** 0.5) < 0.01


# --- Shader.adaptive_scale --------------------------------------------------

def test_a_scene_that_is_not_adaptive_is_not_measured_and_shows_at_once():
    cal = ScaleCalibration()
    cal.reset()
    cal.begin(("scene", 800, 600), fade_in=True, now=0.0, adaptive=False)
    assert not cal.pending and not cal.measuring
    assert cal.fraction(0.0) == 1.0 and cal.opacity(0.0) == 1.0
    assert cal.record(25.0, 30, 0.1) is False          # nothing to decide
    assert cal.fraction(0.1) == 1.0


def test_an_adaptive_scene_after_one_that_is_not_is_measured_again():
    cal = ScaleCalibration()
    cal.begin(("fixed", 800, 600), fade_in=True, now=0.0, adaptive=False)
    cal.begin(("soft", 800, 600), fade_in=True, now=1.0)
    assert cal.measuring and cal.fraction(1.0) == MIN_FRACTION


def test_the_shader_field_is_additive():
    import dataclasses
    from puikit.background import Shader
    old = Shader("src", 0.6, 0.7, (1, 2, 3), (4, 5, 6), 0.5, "hlsl", "glsl")
    assert old.adaptive_scale is True                   # old positional arity binds
    assert Shader(**dataclasses.asdict(old)) == old
    assert dataclasses.replace(old, speed=1.0).adaptive_scale is True
    assert dataclasses.fields(Shader)[-1].name == "adaptive_scale"   # appended last
