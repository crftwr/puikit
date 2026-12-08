"""A touch screen's long press is EventType.CONTEXT_MENU: only a widget that
offers a context menu acts on it, the press held on anything else does
nothing (it used to arrive as a right click, which a button took as a
click), and the backend acknowledges one that was taken."""

from puikit import Panel, PROFILE_GUI_DESKTOP
from puikit.backends.memory_backend import MemoryBackend
from puikit.event import Event, EventType
from puikit.widgets import Button, Container
from puikit.widgets.base import Widget


class _Backend(MemoryBackend):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.feedback = 0

    def touch_feedback(self) -> None:
        self.feedback += 1


class _WithMenu(Widget):
    focusable = True

    def __init__(self):
        self.asked = []

    def handle_event(self, event):
        if event.type is EventType.CONTEXT_MENU:
            self.asked.append((event.x, event.y))
            return True
        return False


def _press(x, y):
    return Event(EventType.CONTEXT_MENU, x=x, y=y)


def _panel():
    return Panel(_Backend(width=40, height=10, capabilities=PROFILE_GUI_DESKTOP))


def test_a_widget_with_a_menu_gets_it_and_the_finger_feels_it():
    panel = _panel()
    menu = _WithMenu()
    panel.add(menu, x=0, y=0, w=40, h=10)
    panel.render()
    assert panel.dispatch_event(_press(3.0, 2.0))
    assert menu.asked == [(3.0, 2.0)]
    assert panel.backend.feedback == 1
    assert panel.get_focused() is menu


def test_a_long_press_on_a_button_does_not_click_it():
    panel = _panel()
    clicked = []
    button = Button("OK", on_click=lambda: clicked.append(1))
    panel.add(button, x=0, y=0, w=10, h=2)
    panel.render()
    assert not panel.dispatch_event(_press(2.0, 1.0))
    assert clicked == [] and panel.backend.feedback == 0


def test_containers_pass_it_to_the_widget_under_it():
    panel = _panel()
    menu = _WithMenu()
    box = Container()
    box.add(Button("top"), x=0, y=0, w=40, h=2)
    box.add(menu, x=0, y=2, w=40, h=8)
    panel.add(box, x=0, y=0, w=40, h=10)
    panel.render()
    assert panel.dispatch_event(_press(1.0, 5.0))
    assert menu.asked == [(1.0, 3.0)]                 # in the widget's own units
    assert not panel.dispatch_event(_press(1.0, 1.0)) # the button: nothing


def test_the_web_backend_reads_androids_long_press():
    from puikit.backends.web_backend import WebBackend
    backend = WebBackend.__new__(WebBackend)
    backend._base_w, backend._base_h = 8.0, 16.0
    event = backend._mouse_event({"type": "mouse", "kind": "context_menu",
                                  "x": 16.0, "y": 32.0, "mods": {}})
    assert event.type is EventType.CONTEXT_MENU and (event.x, event.y) == (2.0, 2.0)
