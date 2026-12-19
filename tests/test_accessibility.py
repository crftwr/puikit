"""The description of a window made from its display list, on any platform."""

import pytest

from puikit import Panel, Style
from puikit import _accessibility as ax
from puikit.backends.memory_backend import MemoryBackend
from puikit.event import Event, EventType
from puikit.widgets import (
    Button, Checkbox, ComboBox, DropDown, Label, ListView, Tabs, TextArea, TextEdit, Widget,
)


class Recording(MemoryBackend):
    """Keeps the commands the description is read from, as macOS does."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ops, self.widgets = [], {}

    def clear(self):
        super().clear()
        self.ops, self.widgets = [], {}

    def draw_text(self, x, y, text, style=Style()):
        super().draw_text(x, y, text, style)
        self.ops.append(("text", x, y, text, style))

    def begin_group(self, key, rect=None, opaque=False):
        super().begin_group(key, rect, opaque)
        self.ops.append(("group_begin", id(key), rect, opaque))
        self.widgets[id(key)] = key

    def end_group(self, key):
        super().end_group(key)
        self.ops.append(("group_end", id(key)))

    def push_clip(self, x, y, w, h):
        super().push_clip(x, y, w, h)
        self.ops.append(("clip_push", x, y, w, h))

    def pop_clip(self):
        super().pop_clip()
        self.ops.append(("clip_pop",))


@pytest.fixture
def panel():
    return Panel(Recording(60, 24))


def add(panel, widget, x=0, y=0, w=30, h=1):
    panel.add(widget, x=x, y=y, w=w, h=h)
    return widget


def tree(panel):
    panel.render()
    b, modal = panel.backend, panel._top_interactive_slot()
    return ax.build(b.ops, b.widgets, b.measure_text,
                    modal=modal.widget if modal else None, focused=panel.focused_leaf())


def flat(nodes):
    for node in nodes:
        yield node
        yield from flat(node.children)


def by_role(panel, role):
    return [n for n in flat(tree(panel)) if n.role == role]


def test_controls_say_what_they_are(panel):
    add(panel, Button("Save"), w=10)
    add(panel, Checkbox("Wrap", checked=True), y=2)
    add(panel, DropDown(["red", "blue"], selected=1), y=4)
    add(panel, TextEdit("hello", placeholder="Name"), y=6)
    nodes = {n.role: n for n in flat(tree(panel))}
    assert nodes[ax.BUTTON].label == "Save"
    assert (nodes[ax.CHECKBOX].label, nodes[ax.CHECKBOX].value) == ("Wrap", True)
    assert nodes[ax.POPUP].value == "blue"
    field = nodes[ax.TEXT_FIELD]
    assert (field.value, field.placeholder, field.secure) == ("hello", "Name", False)
    # A control is one thing: what it draws is not listed beside it.
    assert ax.TEXT not in nodes and ax.ROW not in nodes


def test_a_masked_field_never_tells_its_text(panel):
    add(panel, TextEdit("hunter2", mask="*"))
    nodes = tree(panel)
    (field,) = [n for n in flat(nodes) if n.role == ax.TEXT_FIELD]
    assert field.secure and field.value == "*" * 7
    assert "hunter2" not in repr(nodes)


def test_a_control_is_pressed_where_it_takes_the_click(panel):
    box = add(panel, Checkbox("On"), w=50)
    (node,) = by_role(panel, ax.CHECKBOX)
    assert node.box[2] < 10
    x, y = node.press
    for kind in (EventType.MOUSE_DOWN, EventType.MOUSE_UP):
        panel.dispatch_event(Event(type=kind, x=x, y=y, button="left"))
    assert box.checked


def test_a_list_row_is_one_thing_to_press(panel):
    view = add(panel, ListView(["alpha", "beta", "gamma"]), h=3)
    rows = by_role(panel, ax.ROW)
    assert [r.label for r in rows] == ["alpha", "beta", "gamma"]
    x, y = rows[2].press
    for kind in (EventType.MOUSE_DOWN, EventType.MOUSE_UP):
        panel.dispatch_event(Event(type=kind, x=x, y=y, button="left"))
    assert view.selected == 2


class _Pane(Widget):
    """An app's own widget, which says nothing about itself."""

    def draw(self, ctx):
        ctx.draw_text(0, 0, "name.txt", Style())
        ctx.draw_text(20, 0, "12 KB", Style())
        ctx.draw_text(0, 1, "────────", Style())
        ctx.draw_text(0, 5, "below the pane", Style())


class _ClickedPane(_Pane):
    def handle_event(self, event):
        return True


def test_an_apps_own_widget_is_described_by_what_it_draws(panel):
    add(panel, _ClickedPane(), h=3)
    (group,) = tree(panel)
    assert (group.role, group.kind) == (ax.GROUP, "_ClickedPane")
    (row,) = group.children  # no rule, and nothing that is cut off
    assert (row.role, row.label) == (ax.ROW, "name.txt 12 KB")
    assert row.press[0] < 8  # on the name


def test_what_takes_no_click_is_only_text(panel):
    add(panel, _Pane(), h=3)
    add(panel, Label("Ready"), y=10)
    nodes = [n for n in flat(tree(panel)) if n.role != ax.GROUP]
    assert {(n.role, n.value, n.press) for n in nodes} == {
        (ax.TEXT, "name.txt 12 KB", None), (ax.TEXT, "Ready", None)}


def test_each_tab_is_its_own(panel):
    add(panel, Tabs([("One", Label("first")), ("Two", Label("second"))]), h=5)
    assert [r.label for r in by_role(panel, ax.ROW)] == ["One", "Two"]


def test_under_a_modal_layer_nothing_is_listed(panel):
    add(panel, Button("Under"), w=10)
    dialog = Button("OK")
    panel.push_layer(dialog, hints={"x": 5, "y": 5, "w": 10, "h": 1})
    assert [n.label for n in flat(tree(panel))] == ["OK"]
    panel.pop_layer()
    assert [n.label for n in flat(tree(panel))] == ["Under"]


def test_a_list_over_the_modal_that_takes_no_input_stays(panel):
    add(panel, Button("Under"), w=10)
    panel.push_layer(Button("OK"), hints={"x": 5, "y": 5, "w": 10, "h": 1})
    panel.push_layer(Label("hint"), hints={"x": 5, "y": 8, "w": 10, "h": 1}, interactive=False)
    said = [n.label or n.value for n in flat(tree(panel)) if n.role != ax.GROUP]
    assert said == ["OK", "hint"]


def test_a_key_stays_with_its_thing(panel):
    button = add(panel, Button("Go"), w=10)
    view = add(panel, ListView(["a1", "b2"]), y=3, h=2)
    before = {n.key for n in flat(tree(panel))}
    button.label = "Stop"
    assert {n.key for n in flat(tree(panel))} == before
    view.items[1] = "c3"
    assert len({n.key for n in flat(tree(panel))} & before) == len(before) - 1


def test_the_focus_is_told(panel):
    field = add(panel, TextEdit("x"))
    add(panel, TextEdit("y"), y=2)
    panel.focus(field)
    assert [n.value for n in flat(tree(panel)) if n.focused] == ["x"]


def test_writing_is_heard_as_typing_is(panel):
    heard = []
    add(panel, TextEdit("old", on_change=heard.append))
    add(panel, TextArea("old", on_change=heard.append), y=2, h=3)
    add(panel, ComboBox(["a", "b"], on_change=heard.append), y=8)
    add(panel, ComboBox(["a", "b"], on_change=heard.append, allow_custom=False), y=10)
    for role in (ax.TEXT_FIELD, ax.TEXT_AREA, ax.COMBO_BOX):
        for node in by_role(panel, role):
            node.write()("two\nlines")
    assert heard == ["two lines", "two\nlines", "two lines"]
