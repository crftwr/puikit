"""A LayoutView's margin places what scrolls, it does not clip it: rows that
scroll past a list's top or bottom go on into the margin, and the scroll bar
stands at the margin's outer edge (DrawContext.bleed)."""

from puikit import Event, EventType, HSplit, Item, Panel, VSplit
from puikit.backends.memory_backend import MemoryBackend
from puikit.widgets import Label, LayoutView, ListView, MarkdownView, ScrollView, Splitter


class _Bars(MemoryBackend):
    """Notes where each scroll bar is drawn: (x, y, h)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bars = []

    def draw_scrollbar(self, x, y, h, *args, **kwargs):
        self.bars.append((x, y, h))
        super().draw_scrollbar(x, y, h, *args, **kwargs)


def _screen(backend):
    return [row.rstrip() for row in backend.snapshot()]


def _items(n):
    return [f"item {i}" for i in range(n)]


def test_rows_scroll_on_into_the_margin_above_and_below():
    backend = _Bars(width=20, height=10)
    panel = Panel(backend)
    lst = ListView(_items(12))
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(lst)), margin_units=2))))
    panel.render()
    rows = _screen(backend)
    assert rows[:2] == ["", ""]                 # at the top, the margin is empty
    assert rows[2] == "  item 0"                # the first row rests inside it
    assert rows[8] == "  item 6" and rows[9] == "  item 7"   # and below goes on
    lst.scroll_by(3)
    panel.render()
    rows = _screen(backend)
    assert rows[0] == "  item 1" and rows[1] == "  item 2"
    assert rows[2].startswith("  item 3")


def test_the_scroll_bar_stands_at_the_margins_outer_edge():
    backend = _Bars(width=20, height=10)
    panel = Panel(backend)
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(ListView(_items(30)))),
                                            margin_units=2))))
    panel.render()
    assert backend.bars[-1] == (19, 0, 10)      # the whole height, at the right edge


def test_a_heading_above_the_list_keeps_its_place():
    # The list does not lie against the top of the hosted area: nothing of it
    # goes above it, over the heading or into the margin there.
    backend = _Bars(width=20, height=10)
    panel = Panel(backend)
    lst = ListView(_items(30))
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(Label("Head"), size=1), Item(lst)),
                                            margin_units=2))))
    lst.scroll_by(5)
    panel.render()
    rows = _screen(backend)
    assert rows[:3] == ["", "", "  Head"]
    assert rows[3] == "  item 5"
    assert backend.bars[-1] == (19, 3, 7)       # from under the heading to the bottom


def test_a_click_on_a_row_in_the_margin_picks_it():
    backend = _Bars(width=20, height=10)
    panel = Panel(backend)
    lst = ListView(_items(12))
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(lst)), margin_units=2))))
    lst.scroll_by(3)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=4, y=0, button="left"))
    assert lst.selected == 1


def test_a_label_is_still_clipped_to_its_rect():
    backend = _Bars(width=20, height=6)
    panel = Panel(backend)
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(Label("x" * 30), size=1)),
                                            margin_units=2))))
    panel.render()
    assert _screen(backend)[2] == "  " + "x" * 16


def test_a_splitters_panes_reach_the_margin_on_the_splitters_edges():
    backend = _Bars(width=30, height=10)
    panel = Panel(backend)
    left, right = ListView(_items(30)), ListView(_items(30))
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(Splitter(left, right))),
                                            margin_units=2))))
    left.scroll_by(4)
    panel.render()
    rows = _screen(backend)
    assert rows[0].startswith("  item 2")       # the left pane goes into the top margin
    left_bar, right_bar = backend.bars[-2:]
    assert left_bar[1:] == (0, 10) and left_bar[0] < 15   # by the handle, full height
    assert right_bar == (29, 0, 10)             # the right one at the window's edge


class _Fills(MemoryBackend):
    """Notes every filled rect: (x, y, w, h)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fills = []

    def fill_rect(self, x, y, w, h, *args, **kwargs):
        self.fills.append((x, y, w, h))
        super().fill_rect(x, y, w, h, *args, **kwargs)


def test_a_splitters_divider_runs_on_into_the_margin():
    backend = _Fills(width=30, height=10)
    panel = Panel(backend)
    split = Splitter(ListView(_items(30)), ListView(_items(30)))
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(split)), margin_units=2))))
    panel.render()
    handle = split._handle_rect
    x = 2 + handle.x
    assert any(f[0] == x and f[1] == 0 and f[3] == 10 for f in backend.fills)
    # And it can be grabbed there: a press in the margin above it starts a drag.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=x, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=x + 3, y=0, button="left"))
    panel.render()
    assert split._handle_rect.x > handle.x


def test_markdown_and_scroll_views_reach_the_margin_too():
    backend = _Bars(width=20, height=10)
    panel = Panel(backend)
    text = MarkdownView("\n\n".join(f"para {i}" for i in range(20)))
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(text)), margin_units=2))))
    panel.render()
    assert backend.bars[-1] == (19, 0, 10)
    text.offset = 4
    panel.render()
    assert _screen(backend)[0].strip().startswith("para")

    backend = _Bars(width=20, height=10)
    panel = Panel(backend)
    view = ScrollView([(Label(f"row {i}"), 1) for i in range(20)], gap=0)
    panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(view)), margin_units=2))))
    view.offset = 3
    panel.render()
    rows = _screen(backend)
    assert rows[0].split()[:2] == ["row", "1"] and rows[9].split()[:2] == ["row", "10"]
    assert backend.bars[-1] == (19, 0, 10)


def test_without_a_margin_nothing_changes():
    backend = _Bars(width=20, height=10)
    panel = Panel(backend)
    lst = ListView(_items(30))
    panel.set_layout(VSplit(Item(HSplit(Item(lst)))))
    lst.scroll_by(3)
    panel.render()
    assert _screen(backend)[0] == "item 3"
    assert backend.bars[-1] == (19, 0, 10)


def test_a_rows_fill_can_run_on_into_the_margin_on_its_sides():
    def picked(fill_bleed):
        backend = _Bars(width=20, height=10)
        panel = Panel(backend)
        lst = ListView(_items(3), fill_bleed=fill_bleed)
        panel.set_layout(VSplit(Item(LayoutView(VSplit(Item(lst)), margin_units=2))))
        panel.focus(lst)
        panel.render()
        return backend, lst

    backend, lst = picked(True)
    fill = backend.style_at(5, 2).bg
    assert fill is not None
    assert backend.style_at(0, 2).bg == fill and backend.style_at(19, 2).bg == fill
    assert _screen(backend)[2].startswith("  item 0")   # the text keeps its place
    assert backend.style_at(0, 3).bg != fill             # only the picked row

    backend, _ = picked(False)
    assert backend.style_at(0, 2).bg != backend.style_at(5, 2).bg
