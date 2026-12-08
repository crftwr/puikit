"""A message box with one button (a message to read) closes on a click
outside it, as a picker does; a question stays until it is answered."""

from puikit import Panel, PROFILE_GUI_DESKTOP
from puikit.backends.memory_backend import MemoryBackend
from puikit.event import Event, EventType
from puikit.widgets.message_box import show_message_box


def _shown(buttons, **kw):
    panel = Panel(MemoryBackend(width=80, height=30, capabilities=PROFILE_GUI_DESKTOP))
    results = []
    box = show_message_box(panel, "Hello", buttons=buttons, on_result=results.append, **kw)
    panel.render()
    return panel, box, results


def _click_outside(panel):
    panel.dispatch_event(Event(EventType.MOUSE_DOWN, x=0.5, y=0.5, button="left"))
    panel.dispatch_event(Event(EventType.MOUSE_UP, x=0.5, y=0.5, button="left"))


def test_a_message_goes_away_on_a_click_outside():
    panel, box, results = _shown(("OK",))
    _click_outside(panel)
    assert not panel.has_layers and results == ["OK"]


def test_a_question_stays_until_it_is_answered():
    panel, box, results = _shown(("Delete", "Cancel"))
    _click_outside(panel)
    assert panel.has_layers and results == []


def test_a_message_that_must_be_acknowledged_stays():
    panel, box, results = _shown(("OK",), dismissable=False)
    _click_outside(panel)
    assert panel.has_layers and results == []
