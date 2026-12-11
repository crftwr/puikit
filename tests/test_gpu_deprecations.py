"""Layer 1 internal (#308): the names that left the public API still resolve
until PuiKit 1.56, each with a DeprecationWarning naming what to use."""

import warnings

import pytest

import puikit
import puikit.widgets
from puikit import Scene, gpu
from puikit.gpu import _device, _runner
from puikit.gpu import graph as g
from puikit.widgets import SceneView


def _draw(frame):
    pass


@pytest.mark.parametrize("name", ["Device", "ColorAttachment", "DepthAttachment",
                                  "available_backends", "validate_pipeline",
                                  "validate_interface"])
def test_layer_1_names_warn_and_still_resolve(name):
    with pytest.warns(DeprecationWarning, match=rf"puikit\.gpu\.{name} .*1\.56.*render graph"):
        obj = getattr(gpu, name)
    assert obj is getattr(_device, name)
    assert name not in gpu.__all__


@pytest.mark.parametrize("name", ["GraphRunner", "ParamState", "render"])
def test_graph_runner_names_warn_and_still_resolve(name):
    with pytest.warns(DeprecationWarning, match=rf"puikit\.gpu\.graph\.{name} .*1\.56"):
        obj = getattr(g, name)
    assert obj is getattr(_runner, name)
    assert name not in g.__all__


@pytest.mark.parametrize("module", [puikit, puikit.widgets], ids=["puikit", "puikit.widgets"])
def test_scene_frame_warns(module):
    from puikit.background import SceneFrame
    with pytest.warns(DeprecationWarning, match=r"SceneFrame .*1\.56"):
        assert module.SceneFrame is SceneFrame
    assert "SceneFrame" not in module.__all__


def test_an_unknown_name_is_still_an_attribute_error():
    with pytest.raises(AttributeError):
        gpu.NoSuchThing  # noqa: B018
    with pytest.raises(AttributeError):
        g.NoSuchThing  # noqa: B018


def test_the_public_names_do_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        for name in gpu.__all__:
            getattr(gpu, name)
        for name in g.__all__:
            getattr(g, name)


def test_a_draw_scene_warns_a_graph_scene_does_not():
    with pytest.warns(DeprecationWarning, match=r"Scene\(draw=\.\.\.\) .*1\.56"):
        Scene(draw=_draw)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        Scene(graph=g.RenderGraph(
            pipelines=[g.Pipeline("p", "#version 450\nvoid main() {}\n")],
            passes=[g.Pass(color=[g.Color(g.SCREEN)], draws=[g.Draw("p")])]))


def test_a_draw_scene_view_warns():
    with pytest.warns(DeprecationWarning, match=r"SceneView\(draw\) .*1\.56"):
        view = SceneView(_draw)
    with pytest.warns(DeprecationWarning, match=r"SceneView\.restart\(draw\) .*1\.56"):
        view.restart(_draw)
