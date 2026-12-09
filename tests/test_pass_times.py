"""Per-pass GPU times (puikit/backends/_pass_times.py, PUIKIT_PASS_TIMES, #295)."""

import logging
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import geometry_scenes as scenes  # noqa: E402
from puikit.backends import _bg_graph, _pass_times  # noqa: E402
from puikit.backends._metal import HAVE_METAL  # noqa: E402
from puikit.backends._pass_times import PassTimes  # noqa: E402

#: depth_shader's frame passes, as the times name them: two alike, numbered.
DEPTH_LABELS = ["quad_vs/red_fs -> d", "quad_vs/depth_fs -> d #1",
                "quad_vs/depth_fs -> d #2", "show -> screen"]


# --- the collector -------------------------------------------------------------------

def test_only_a_set_variable_asks():
    assert not _pass_times.wanted({})
    assert not _pass_times.wanted({"PUIKIT_PASS_TIMES": "0"})
    assert _pass_times.wanted({"PUIKIT_PASS_TIMES": "1"})
    assert PassTimes.from_env({}) is None
    assert PassTimes.from_env({"PUIKIT_PASS_TIMES": "1"}).log


def test_take_averages_each_pass_in_order_and_starts_over():
    t = PassTimes()
    for ms in (1.0, 3.0):
        t.add("b -> screen", ms)
        t.add("a -> x", ms * 10)
    assert t.take() == [("b -> screen", 2.0), ("a -> x", 20.0)]
    assert t.take() == []


def test_a_span_waiting_for_the_pass_before_is_timed_from_its_end():
    t = PassTimes()
    spans = t.spans(["a", "b", "c"])
    # Any order; b was taken up at 1.0 but a ran until 3.0; c started after.
    spans.done(2, 6.0, 6.5)
    spans.done(1, 1.0, 5.0)
    assert t.take() == []
    spans.done(0, 1.0, 3.0)
    assert t.take() == [("a", 2000.0), ("b", 2000.0), ("c", 500.0)]
    # The next frame's first pass waits for this one's last.
    t.spans(["a"]).done(0, 6.0, 7.0)
    assert t.take() == [("a", 500.0)]


def test_a_frame_with_a_failed_pass_gives_no_times():
    t = PassTimes()
    spans = t.spans(["a", "b"])
    spans.done(0, 0.0, 1.0)
    spans.failed(1)
    assert t.take() == []


def test_the_line_names_the_scene_the_frames_and_the_total():
    line = _pass_times.format_line([("a -> x", 0.25), ("b -> screen", 1.0)], "wave", 90)
    assert line == "pass times, ms (wave, 90 frames): a -> x 0.25 | b -> screen 1.00 | total 1.25"


def test_a_logging_collector_logs_every_few_seconds(caplog):
    clock = [100.0]
    with mock.patch.object(_pass_times.time, "monotonic", lambda: clock[0]):
        t = PassTimes(log=True)
        with caplog.at_level(logging.INFO, logger=_pass_times.__name__):
            t.add("a -> screen", 2.0)
            t.frame_done("s")
            assert not caplog.records
            clock[0] += _pass_times.LOG_EVERY
            t.add("a -> screen", 4.0)
            t.frame_done("s")
    assert [r.getMessage() for r in caplog.records] == [
        "pass times, ms (s, 2 frames): a -> screen 3.00 | total 3.00"]


def test_passes_called_alike_are_numbered():
    plan = _bg_graph.plan(scenes.depth_shader())
    assert _bg_graph.frame_labels(plan) == DEPTH_LABELS
    assert _bg_graph.frame_labels(_bg_graph.plan(scenes.points_shader("max"))) == [
        "dot_vs/dot_fs -> pt", "show -> screen"]


# --- the renderers -----------------------------------------------------------------------

def _metal(shader, times, timed=False, frames=3):
    from puikit.backends._metal import MetalBackground
    r = MetalBackground()
    r.pass_times, r.timed = times, timed
    assert r.set_shader(shader), r.error
    for i in range(frames):
        tex = r.render_to_texture(64, 64, i / 60)
    if times is not None:
        # Completion handlers run on Metal's threads: wait until they have.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (
                timed or (times._counts and min(times._counts.values()) >= frames)):
            time.sleep(0.01)
        time.sleep(0.05)
    return bytes(MetalBackground.texture_pixels(tex)), r


def _d3d(shader, times, measuring=False, frames=3):
    from puikit.backends._d3d_shader import D3DShaderBackground
    r = D3DShaderBackground()
    r.pass_times, r._measuring = times, measuring
    assert r.set_shader(shader), r.error
    for i in range(frames):
        data = r.render_pixels(64, 64, i / 60)
        assert data is not None, r.error
    return bytes(data), r


class _Renderer:
    """The same checks for each backend; ``draw(shader, times, held)``."""

    draw = None

    def test_each_frame_pass_gets_a_time(self):
        times = PassTimes()
        type(self).draw(scenes.depth_shader(), times)
        got = times.take()
        assert [label for label, _ms in got] == DEPTH_LABELS
        assert all(0.0 <= ms < 1000.0 for _label, ms in got)

    @pytest.mark.parametrize("make", [scenes.depth_shader, scenes.geometry_shader,
                                      lambda: scenes.points_shader("add")])
    def test_timing_passes_draws_the_same_picture(self, make):
        plain, _ = type(self).draw(make(), None)
        timed, _ = type(self).draw(make(), PassTimes())
        assert timed == plain

    def test_frames_measuring_the_render_scale_are_not_timed(self):
        times = PassTimes()
        type(self).draw(scenes.depth_shader(), times, True)
        assert times.take() == []


@pytest.mark.skipif(not HAVE_METAL, reason="Metal unavailable")
class TestMetal(_Renderer):
    draw = staticmethod(lambda shader, times, held=False: _metal(shader, times, held))

    def test_a_frames_time_for_the_scale_is_not_a_pass_time(self):
        # Partial frames carry their fraction for the render scale; a timed
        # frame's per-pass buffers must not pass for whole frames there.
        from puikit.backends._metal import MetalBackground
        r = MetalBackground()
        r.pass_times = PassTimes()
        assert r.set_shader(scenes.depth_shader()), r.error
        r.render_to_texture(64, 64, 0.0, fraction=0.5)
        r.gpu_watch.take_timings()
        r.render_to_texture(64, 64, 0.1, fraction=0.5)
        assert r.gpu_watch.take_timings() == []


@pytest.mark.skipif(sys.platform != "win32", reason="Direct3D 11 is Windows only")
class TestDirect3D(_Renderer):
    draw = staticmethod(lambda shader, times, held=False: _d3d(shader, times, held))
