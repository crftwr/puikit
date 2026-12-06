"""A render inside a render ends the app with a message naming it (Panel.render).

The inner frame's clear() dropped what the outer one had drawn - the clips it
had pushed among it - and the outer one's pops landed on the next frame, where
macOS aborted the process with "Attempt to pop an empty graphics context
stack" (SIGTRAP), naming nothing in Python (XeFM's text viewer, rendering from
draw() when a worker's colors were ready)."""

import pytest

from puikit import Panel, PROFILE_GUI_DESKTOP, _fatal
from puikit.backends.memory_backend import MemoryBackend
from puikit.widgets import Widget


class _Ended(Exception):
    pass


@pytest.fixture
def ended(monkeypatch):
    statuses = []

    def stop(status):
        statuses.append(status)
        raise _Ended

    monkeypatch.setattr(_fatal, "exit_process", stop)
    return statuses


class _Renders(Widget):
    """Asks for a frame from its own draw()."""

    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.calls = 0

    def draw(self, ctx):
        self.calls += 1
        self.panel.render()


def test_a_render_from_draw_ends_the_app(ended, capfd):
    panel = Panel(MemoryBackend(width=20, height=5, capabilities=PROFILE_GUI_DESKTOP))
    widget = _Renders(panel)
    panel.add(widget, x=0, y=0, w=10, h=3)
    with pytest.raises(_Ended):
        panel.render()
    assert ended == [_fatal.EXIT_STATUS]
    assert widget.calls == 1                       # the inner frame never drew
    err = capfd.readouterr().err
    assert "Panel.render() was called while the panel was drawing a frame" in err
    assert "in draw" in err                        # the stack names the culprit
    assert err.isascii()


def test_renders_one_after_another_are_fine(ended):
    panel = Panel(MemoryBackend(width=20, height=5, capabilities=PROFILE_GUI_DESKTOP))
    panel.add(Widget(), x=0, y=0, w=10, h=3)
    panel.render()
    panel.render()
    assert ended == []
