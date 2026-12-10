"""The shader background's fraction of its scale, measured (_render_scale)."""
from puikit.backends._render_scale import (EASE, FADE_IN, MIN_FRACTION, SETTLE,
                                           SETTLE_ROUNDS, ScaleCalibration, fit, solve)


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


def test_it_stays_hidden_while_measured_then_fades_in():
    cal = ScaleCalibration()
    cal.reset()
    assert cal.pending and cal.opacity(0.0) == 0.0
    seen, t = _fade_in(cal, REAL_GPU)
    # The rise - soft and sharpening - is never shown.
    assert all(o == 0.0 for _, o in seen)
    ops = [cal.opacity(t + FADE_IN * k / 10) for k in range(11)]
    assert ops[0] == 0.0 and ops == sorted(ops) and ops[-1] == 1.0
    assert 0.0 < ops[5] < 1.0
    assert cal.appearing(t + FADE_IN / 2) and not cal.appearing(t + FADE_IN)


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


# --- the checks after a decision (SETTLE) ------------------------------------

COLD = cost(8.8, 52.9)      # the Fire tablet's hologram while its GPU clock was low
WARM = cost(4.5, 23.5)      # and once it was up: 9.5 ms at 0.46, 28 at its scale


def _run(cal, model, t, until, rate=30, key=("scene", 800, 600)):
    """Frames from ``t`` to ``until`` with the scene costing ``model``."""
    while t < until:
        t += 1.0 / rate
        cal.begin(key, fade_in=False, now=t)
        if cal.measuring:
            cal.record(model(cal.fraction(t)), rate, t)
    return t


def test_a_cold_measurement_is_checked_and_eased_to_what_the_scene_costs():
    cal = ScaleCalibration(budget=0.6)                  # 20 ms at 30 a second
    _, t = _fade_in(cal, COLD)
    first = cal.factor
    assert abs(first - solve(8.8, 52.9, 20.0)) < 0.06    # about 0.46
    t = _run(cal, WARM, t, t + SETTLE * (SETTLE_ROUNDS + 2))
    assert cal.factor > first + 0.2
    assert abs(cal.factor - solve(4.5, 23.5, 20.0)) < 0.05   # about 0.81
    assert cal.factor <= solve(4.5, 23.5, 20.0)              # from below
    assert cal.fraction(t) == cal.factor and not cal.measuring


def test_the_checks_show_the_scene_whole_and_stop():
    cal = ScaleCalibration()
    _, t = _fade_in(cal, VM_PELAGIC)
    decided = cal.factor
    t += FADE_IN
    seen = []
    while t < 60.0:
        t += 1.0 / 30
        cal.begin(("scene", 800, 600), fade_in=False, now=t)
        seen.append(cal.measuring)
        assert cal.opacity(t) == 1.0
        if cal.measuring:
            assert cal.fraction(t) == cal.factor        # timed as it is
            assert not cal.busy                         # at the scene's own rate
            cal.record(VM_PELAGIC(cal.fraction(t)), 30, t)
    rounds = sum(1 for a, b in zip(seen, seen[1:]) if b and not a)
    assert 1 <= rounds <= SETTLE_ROUNDS
    assert abs(cal.factor - decided) < 0.05             # the right answer stays
    assert not any(seen[-int(30 * SETTLE * 2):])        # and nothing after


def test_a_new_size_starts_the_checks_over():
    cal = ScaleCalibration(budget=0.6)
    _, t = _fade_in(cal, COLD)
    t = _run(cal, WARM, t, t + 30.0)
    cal.begin(("scene", 400, 300), fade_in=False, now=t)
    assert cal.measuring
    t = _run(cal, cost(1.2, 6.0), t, t + 30.0, key=("scene", 400, 300))
    assert cal.factor == 1.0


# --- Shader.adaptive_scale --------------------------------------------------

def test_a_scene_that_is_not_adaptive_is_not_measured_and_fades_in_at_once():
    cal = ScaleCalibration()
    cal.reset()
    cal.begin(("scene", 800, 600), fade_in=True, now=0.0, adaptive=False)
    assert not cal.pending and not cal.measuring
    assert cal.fraction(0.0) == 1.0 and cal.opacity(0.0) == 0.0
    assert 0.0 < cal.opacity(FADE_IN / 2) < 1.0 and cal.opacity(FADE_IN) == 1.0
    # A new size of the same scene shows it at once.
    cal.begin(("scene", 400, 300), fade_in=False, now=5.0, adaptive=False)
    assert cal.opacity(5.0) == 1.0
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


def test_a_gpu_that_warms_while_hidden_is_shown_at_the_warm_fraction():
    # The rise times the GPU cold; the check after it, still hidden, times it
    # warm - so the scene appears at what it affords, not raised in view.
    cal = ScaleCalibration(budget=0.6)
    calls = []

    def warming(f):
        calls.append(f)
        return (COLD if len(calls) <= 8 else WARM)(f)

    seen, t = _fade_in(cal, warming)
    assert all(o == 0.0 for _, o in seen)
    assert cal.factor > solve(8.8, 52.9, 20.0) + 0.2
    assert abs(cal.factor - solve(4.5, 23.5, 20.0)) < 0.1
    assert cal.fraction(t) == cal.factor                # nothing to ease in view


def test_gpu_times_that_come_back_late_skip_the_bake():
    # Metal hands a frame's time back a frame or more later: the warm frames
    # pass untimed, then the first frame - a graph baking for seconds - comes.
    cal = ScaleCalibration()
    cal.begin(("scene", 800, 600), fade_in=True, now=0.0)
    t, queue, first = 0.0, [], True
    while cal.measuring and t < 10.0:
        t += 1 / 30
        f = cal.fraction(t)
        queue.append((f, 4000.0 if first else REAL_GPU(f)))
        first = False
        if len(queue) > 3:                              # three frames late
            g, ms = queue.pop(0)
            cal.record(ms, 30, t, fraction=g)
        else:
            cal.record(None, 30, t)
    assert cal.factor == 1.0
