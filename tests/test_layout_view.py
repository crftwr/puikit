"""LayoutView.set_layout: what stays when the hosted layout is replaced."""

from puikit import Event, EventType, Panel, PROFILE_GUI_DESKTOP
from puikit.backends.memory_backend import MemoryBackend
from puikit.layout import HSplit, Item, VSplit
from puikit.widgets import Button, LayoutView, TextArea


def _page():
    backend = MemoryBackend(width=40, height=12, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    first, second = TextArea("first"), TextArea("second")

    def layout():
        # As a page laid out again: the same fields, a new button.
        return VSplit(Item(first), Item(HSplit(Item(second), Item(Button("Go"), size=8))))
    view = LayoutView(layout())
    panel.add(view, x=0, y=0, w=40, h=12)
    panel.render()
    return backend, panel, view, layout, first, second


def test_a_field_in_the_new_layout_too_keeps_the_focus_and_the_text_input():
    backend, panel, view, layout, first, second = _page()
    view.set_focused(second)
    panel.render()
    calls = list(backend.text_input_calls)
    assert calls[-1] == "begin"
    view.set_layout(layout())
    panel.render()
    assert panel.focused_leaf() is second
    assert backend.text_input_calls == calls, "an IME composition goes on"


def test_a_drag_goes_on_in_a_widget_that_stays():
    _backend, panel, view, layout, first, second = _page()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=1, y=1, button="left"))
    view.set_layout(layout())
    panel.render()
    # Dragged out of the first field and over the second.
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=20, y=9, button="left"))
    assert first.selection_text == "first"


def test_focus_is_picked_again_when_its_widget_is_gone():
    _backend, panel, view, _layout, _first, second = _page()
    view.set_focused(second)
    other = TextArea("other")
    view.set_layout(VSplit(Item(other)))
    assert view.get_focused() is None
    panel.render()
    assert panel.focused_leaf() is other
