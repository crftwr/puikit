"""A scroll with no position (a gamepad's stick, puikit.event.aimed_at_focus)
goes to the focused widget, through the Panel and its containers, as a key
does - not to whatever is under a pointer."""

from puikit import Event, EventType, Panel
from puikit.event import aimed_at_focus
from puikit.layout import Item, VSplit
from puikit.widgets import Container, LayoutView, Splitter, Widget


class _Scrollable(Widget):
    focusable = True

    def __init__(self):
        self.got = []

    def draw(self, ctx):
        pass

    def handle_event(self, event):
        if event.type is EventType.MOUSE_SCROLL:
            self.got.append(event.hints.get("scroll_units"))
            return True
        return False


def _stick(units=1.5):
    return Event(EventType.MOUSE_SCROLL, hints={"scroll_units": units})


def _panel():
    from puikit.backends.memory_backend import MemoryBackend
    backend = MemoryBackend(width=40, height=12)
    return Panel(backend)


def test_a_scroll_without_a_position_is_aimed_at_the_focus():
    assert aimed_at_focus(_stick())
    assert not aimed_at_focus(Event(EventType.MOUSE_SCROLL, x=1.0, y=1.0, scroll=1))
    assert not aimed_at_focus(Event(EventType.KEY, key="down"))


def test_it_reaches_the_focused_pane_through_a_splitter_of_layout_views():
    panel = _panel()
    left, right = _Scrollable(), _Scrollable()
    split = Splitter(LayoutView(VSplit(Item(left, weight=1))),
                     LayoutView(VSplit(Item(right, weight=1))))
    panel.add(split, x=0, y=0, w=40, h=12)
    panel.render()
    panel.focus(split)
    split.focus(split.second)
    assert panel.dispatch_event(_stick())
    assert right.got == [1.5] and left.got == []


def test_it_reaches_the_focused_child_of_a_container():
    panel = _panel()
    a, b = _Scrollable(), _Scrollable()
    box = Container()
    box.add(a, x=0, y=0, w=20, h=12)
    box.add(b, x=20, y=0, w=20, h=12)
    panel.add(box, x=0, y=0, w=40, h=12)
    panel.render()
    box.focus(b)
    assert panel.dispatch_event(_stick(-2.0))
    assert b.got == [-2.0] and a.got == []
