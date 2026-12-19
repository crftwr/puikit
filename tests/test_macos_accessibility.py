"""The macOS elements of a window that is never shown."""

import gc
import sys
import weakref

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS-only backend")
pytest.importorskip("AppKit", reason="pyobjc not installed")

from AppKit import NSBackingStoreBuffered, NSWindow  # noqa: E402
from Foundation import NSMakeRect  # noqa: E402

from puikit import Panel  # noqa: E402
from puikit.backends import _macos_accessibility as mac  # noqa: E402
from puikit.backends.macos_backend import MacOSBackend, _PuiKitView  # noqa: E402
from puikit.widgets import Button, Checkbox, ListView, TextEdit  # noqa: E402


@pytest.fixture
def panel(monkeypatch):
    # The click comes with the next turn of the loop, which a test has none of.
    monkeypatch.setattr(mac.AppHelper, "callAfter", lambda f, *a: f(*a))
    backend = MacOSBackend()
    backend._init_fonts()
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(100, 100, 600, 400), 0, NSBackingStoreBuffered, True)
    window.setReleasedWhenClosed_(False)
    backend._view = _PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, 600, 400))
    backend._view.backend = backend
    window.setContentView_(backend._view)
    panel = Panel(backend)
    backend._handler = lambda e: (panel.dispatch_event(e), panel.render())
    yield panel
    backend._view.backend = None
    backend._view = None


def controls(panel):
    """Every element that is a control or a text, by its role."""
    def walk(elements):
        for e in elements:
            yield e
            yield from walk(e.accessibilityChildren())
    panel.render()
    return {e.accessibilityRole(): e for e in walk(panel.backend._view.accessibilityChildren())}


def allows(element, name):
    return bool(element.isAccessibilitySelectorAllowed_(name))


def test_a_button_is_pressed_through_the_events_of_a_click(panel):
    pressed = []
    panel.add(Button("Go", on_click=lambda: pressed.append(1)), x=1, y=1, w=10, h=1)
    button = controls(panel)["AXButton"]
    assert button.accessibilityLabel() == "Go"
    assert allows(button, b"accessibilityPerformPress")
    assert not allows(button, b"setAccessibilityValue:")
    assert button.accessibilityPerformPress()
    assert pressed == [1]
    assert panel._pointer == (-1.0, -1.0)  # nothing is left hovered


def test_an_element_reads_the_present_not_what_it_was_made_from(panel):
    panel.add(Checkbox("Wrap"), x=0, y=0, w=20, h=1)
    box = controls(panel)["AXCheckBox"]
    assert box.accessibilityValue() == 0
    box.accessibilityPerformPress()
    assert box.accessibilityValue() == 1
    assert controls(panel)["AXCheckBox"] is box


def test_what_is_gone_or_covered_is_not_pressed(panel):
    pressed = []
    panel.add(Button("Go", on_click=lambda: pressed.append(1)), x=1, y=1, w=10, h=1)
    button = controls(panel)["AXButton"]
    panel.push_layer(ListView(["a"]), hints={"x": 20, "y": 5, "w": 10, "h": 2})
    panel.render()
    assert not button.accessibilityPerformPress()
    assert not allows(button, b"accessibilityPerformPress")
    assert pressed == []


def test_a_text_field_is_written_and_focused(panel):
    heard = []
    first = TextEdit("a")
    panel.add(first, x=0, y=0, w=20, h=1)
    second = TextEdit("old", on_change=heard.append)
    panel.add(second, x=0, y=3, w=20, h=1)
    panel.focus(first)
    fields = controls(panel)
    field = fields["AXTextField"]  # the last of them
    assert field.accessibilityValue() == "old"
    field.setAccessibilityValue_("new")
    assert (second.text, heard, field.accessibilityValue()) == ("new", ["new"], "new")
    assert not field.isAccessibilityFocused()
    field.setAccessibilityFocused_(True)
    assert field.isAccessibilityFocused() and panel.focused_leaf() is second
    assert panel.backend._view.accessibilityFocusedUIElement() is field


def test_a_masked_field_is_a_secure_one(panel):
    panel.add(TextEdit("hunter2", mask="•"), x=0, y=0, w=20, h=1)
    field = controls(panel)["AXTextField"]
    assert field.accessibilitySubrole() == "AXSecureTextField"
    assert field.accessibilityValue() == "•" * 7


def test_an_element_is_found_at_its_place(panel):
    panel.add(Button("Go"), x=1, y=1, w=10, h=1)
    button = controls(panel)["AXButton"]
    view, f = panel.backend._view, button.accessibilityFrame()
    assert view.accessibilityHitTest_((f.origin.x + 2, f.origin.y + 2)) is button
    assert view.accessibilityHitTest_((f.origin.x + 300, f.origin.y + 2)) is view


def test_nothing_is_built_until_asked_and_once_a_frame(panel, monkeypatch):
    built = []
    build = mac.ax.build
    monkeypatch.setattr(mac.ax, "build", lambda *a, **k: built.append(1) or build(*a, **k))
    panel.add(Button("Go"), x=1, y=1, w=10, h=1)
    panel.render()
    assert built == []
    button = controls(panel)["AXButton"]
    button.accessibilityLabel(), button.accessibilityFrame()
    assert len(built) == 1


def test_a_widget_taken_away_is_let_go(panel):
    button = Button("Go")
    panel.push_layer(button, hints={"x": 1, "y": 1, "w": 10, "h": 1})
    controls(panel)
    gone = weakref.ref(button)
    panel.pop_layer()
    panel.render()
    del button
    gc.collect()
    assert gone() is None


def test_another_thread_of_the_app_does_not_read_a_frame(panel, monkeypatch):
    import threading

    built = []
    monkeypatch.setattr(mac.ax, "build", lambda *a, **k: built.append(1) or [])
    panel.add(Button("Go"), x=1, y=1, w=10, h=1)
    panel.render()
    thread = threading.Thread(target=panel.backend._view.accessibilityChildren)
    thread.start()
    thread.join()
    assert built == []


def test_a_list_tells_its_selection_and_where_the_keyboard_is(panel):
    view = ListView(["a", "b"])
    panel.add(view, x=0, y=0, w=20, h=4)
    view.selected = 1
    panel.render()
    (listed,) = panel.backend._view.accessibilityChildren()
    a, b = listed.accessibilityChildren()
    assert listed.accessibilityRole() == "AXList" and b.accessibilityRole() == "AXRow"
    assert [bool(r.isAccessibilitySelected()) for r in (a, b)] == [False, True]
    assert list(listed.accessibilitySelectedChildren()) == [b]
    assert b.isAccessibilityFocused() and not listed.isAccessibilityFocused()
    assert panel.backend._view.accessibilityFocusedUIElement() is b


def test_a_row_replaced_before_a_frame_shows_it_is_not_pressed(panel, monkeypatch):
    later = []
    monkeypatch.setattr(mac.AppHelper, "callAfter", lambda f, *a: later.append((f, a)))
    view = ListView(["a", "b", "c"])
    panel.add(view, x=0, y=0, w=20, h=4)
    panel.render()
    (listed,) = panel.backend._view.accessibilityChildren()
    row = listed.accessibilityChildren()[2]
    assert row.accessibilityPerformPress()
    view.items[2] = "other"  # no frame yet
    for f, args in later:
        f(*args)
    assert view.selected == 0
