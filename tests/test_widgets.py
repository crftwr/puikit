"""Widget tests run identically against the TUI and GUI capability profiles."""

import pytest

from puikit import (
    Event,
    EventType,
    Font,
    Panel,
    PROFILE_GUI_DESKTOP,
    PROFILE_TUI,
    Style,
    TextAttribute,
)
from puikit.backends.memory_backend import MemoryBackend
from puikit.text import display_width
from puikit.widgets import Label, ListView, ScrollBar


@pytest.fixture(params=[PROFILE_TUI, PROFILE_GUI_DESKTOP], ids=["tui", "gui"])
def backend(request):
    return MemoryBackend(width=30, height=10, capabilities=request.param)


def test_label_renders_text(backend):
    panel = Panel(backend)
    panel.add(Label("hello"), x=0, y=0, w=10, h=1)
    panel.render()
    assert backend.snapshot()[0].startswith("hello")


def test_listview_renders_visible_slice_and_selection(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    lines = backend.snapshot()
    assert lines[0].startswith("item0")
    assert lines[4].startswith("item4")
    # Selected row is drawn with the theme's active selection fill — the same
    # colored highlight on TUI and GUI, not a reverse-video swap.
    active = panel.theme.selection_active_bg
    assert backend.style_at(0, 0).bg == active
    assert backend.style_at(0, 1).bg != active
    # Long list shows a scrollbar in the last column, painted via base unit
    # background color (the theme's thumb or track) rather than a glyph.
    assert backend.style_at(9, 0).bg in {
        panel.theme.scrollbar_thumb,
        panel.theme.scrollbar_track,
    }


def test_listview_pads_rows_by_display_width(backend):
    # An item with a wide glyph (emoji) is fewer characters than display
    # columns; the row must be padded to the pane's column width, not its
    # character count, or the selection background overflows the pane edge.
    from puikit.text import display_width

    captured: list[str] = []
    orig = backend.draw_text

    def spy(x, y, text, style=None):
        captured.append(text)
        return orig(x, y, text, style) if style is not None else orig(x, y, text)

    backend.draw_text = spy
    panel = Panel(backend)
    panel.add(ListView(["🏷️ Label", "🫧 Alpha", "plain"]), x=0, y=0, w=8, h=3)
    panel.render()
    rows = [t for t in captured if t.strip()]
    assert rows, "expected the list rows to be drawn"
    for row in rows:
        assert display_width(row) == 8


class _ProportionalBackend(MemoryBackend):
    """A fonts-capable GUI backend whose per-Style font measures at half a base
    unit per glyph, so a proportional row packs twice as many characters as its
    base-unit width. Records the text handed to each draw_text."""

    def __init__(self, **kw):
        super().__init__(capabilities=PROFILE_GUI_DESKTOP, **kw)
        self.rows: list[str] = []

    def measure_text(self, text, style=None):
        if style is not None and style.font is not None:
            return 0.5 * len(text)
        return float(display_width(text))

    def draw_text(self, x, y, text, style=None):
        if text.strip():
            self.rows.append(text.rstrip())
        super().draw_text(x, y, text) if style is None else super().draw_text(x, y, text, style)


def test_listview_clips_by_measured_width_not_column_count():
    # With a proportional font (0.5 base units/glyph), a width-6 pane fits 12
    # glyphs, not 6. The 12-char item must reach the backend whole (a column
    # count would have sliced it to 6), and the 30-char item must be clipped to
    # the 12 glyphs that actually fit — by measured width, not character count.
    backend = _ProportionalBackend(width=20, height=4)
    panel = Panel(backend)
    listview = ListView(["abcdefghijkl", "z" * 30], style=Style(font=Font()))
    panel.add(listview, x=0, y=0, w=6, h=3)
    panel.render()
    assert "abcdefghijkl" in backend.rows          # 12 glyphs, fits exactly
    assert "z" * 12 in backend.rows                 # clipped to what fits at 0.5/glyph
    assert "z" * 13 not in backend.rows             # not one glyph past the edge


def test_listview_middle_elides_long_rows(backend):
    # A path-like row too wide for the pane is middle-elided when the ellipsis
    # option is set, keeping both the head and the meaningful tail; the default
    # (empty ellipsis) still end-clips, dropping the tail.
    panel = Panel(backend)
    item = "/aaa/bbb/ccc/ddd.txt"
    elided = ListView([item], ellipsis="…", elide_where="middle")
    panel.add(elided, x=0, y=0, w=12, h=2)
    panel.render()
    row = panel.backend.snapshot()[0].rstrip()
    assert "…" in row
    assert row.startswith("/aaa")      # head kept
    assert row.endswith(".txt")        # tail (the destination) kept

    plain = ListView([item])           # default: end clip, no ellipsis
    panel2 = Panel(backend)
    panel2.add(plain, x=0, y=0, w=12, h=2)
    panel2.render()
    row2 = backend.snapshot()[0].rstrip()
    assert "…" not in row2
    assert not row2.endswith(".txt")   # tail dropped by the end clip


def test_listview_keyboard_navigation_scrolls(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    for _ in range(7):
        panel.dispatch_event(Event(type=EventType.KEY, key="down"))
    assert listview.selected == 7
    panel.render()
    assert backend.snapshot()[4].startswith("item7")  # scrolled so selection is visible
    panel.dispatch_event(Event(type=EventType.KEY, key="end"))
    assert listview.selected == 19
    panel.dispatch_event(Event(type=EventType.KEY, key="home"))
    assert listview.selected == 0


def test_listview_mouse_click_selects(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=2, y=1, w=10, h=5)
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=3, y=3, button="left"))
    assert listview.selected == 2  # row 2 inside the widget


def test_listview_enter_triggers_on_select(backend):
    selections = []
    panel = Panel(backend)
    listview = ListView(["a", "b", "c"], on_select=lambda i, t: selections.append((i, t)))
    panel.add(listview, x=0, y=0, w=10, h=3)
    panel.dispatch_event(Event(type=EventType.KEY, key="down"))
    panel.dispatch_event(Event(type=EventType.KEY, key="enter"))
    assert selections == [(1, "b")]


def test_listview_mouse_scroll_moves_viewport_not_selection(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-3))
    assert listview.offset == 3
    assert listview.selected == 0  # selection stays put
    # The scrolled view survives a render even though the selection is off-screen.
    panel.render()
    assert listview.offset == 3
    assert backend.snapshot()[0].startswith("item3")


def test_listview_mouse_scroll_clamps_at_bounds(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=5))
    assert listview.offset == 0  # already at the top
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-100))
    assert listview.offset == 15  # bottom: len(items) - viewport_h


def test_listview_smooth_scroll_accumulates_fractional_offset(backend):
    # A backend whose scroll event carries a precise sub-unit delta (in hints)
    # scrolls the viewport by that fraction of a row, not a whole row.
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    panel.dispatch_event(
        Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-1, hints={"scroll_units": -0.5})
    )
    assert listview.offset == pytest.approx(0.5)
    panel.dispatch_event(
        Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-1, hints={"scroll_units": -1.25})
    )
    assert listview.offset == pytest.approx(1.75)


def test_listview_smooth_scroll_clamps_to_content(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    # Overscroll past the bottom: clamped to content_h - viewport_h, even
    # though the requested fractional delta runs well past it.
    panel.dispatch_event(
        Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-1, hints={"scroll_units": -99.5})
    )
    assert listview.offset == pytest.approx(15.0)
    # And back up past the top.
    panel.dispatch_event(
        Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=1, hints={"scroll_units": 99.5})
    )
    assert listview.offset == pytest.approx(0.0)


def test_listview_keyboard_pulls_selection_back_into_view(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-10))
    assert listview.offset == 10
    panel.dispatch_event(Event(type=EventType.KEY, key="down"))
    assert listview.selected == 1
    assert listview.offset == 1  # viewport follows the selection again


def test_listview_assigned_selection_scrolls_into_view(backend):
    # A host that routes keys itself and assigns `selected` (keyhac's chooser:
    # its text field owns the keyboard) must get the same scroll the widget's
    # own key handling does - keyhac#27 was the highlight walking off-screen.
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    listview.selected = 7
    panel.render()
    assert backend.snapshot()[4].startswith("item7")
    listview.selected = 0
    assert listview.offset == 0


def test_listview_assigned_selection_clamps(backend):
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    listview.selected = 99
    assert listview.selected == 19
    listview.selected = -5
    assert listview.selected == 0


def test_listview_reassigning_the_same_selection_keeps_the_viewport(backend):
    # Re-asserting the current selection (a redraw path, a host state sync)
    # must not yank back a viewport the user deliberately wheel-scrolled away.
    panel = Panel(backend)
    listview = ListView([f"item{i}" for i in range(20)])
    panel.add(listview, x=0, y=0, w=10, h=5)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-10))
    assert listview.offset == 10
    listview.selected = 0  # the value it already has
    assert listview.offset == 10


def test_listview_on_change_fires_only_when_selection_moves(backend):
    changes = []
    panel = Panel(backend)
    listview = ListView(["a", "b", "c"], on_change=lambda i, t: changes.append((i, t)))
    panel.add(listview, x=0, y=0, w=10, h=3)
    panel.render()  # establish the viewport
    panel.dispatch_event(Event(type=EventType.KEY, key="down"))
    assert changes == [(1, "b")]
    panel.dispatch_event(Event(type=EventType.KEY, key="enter"))  # no move
    assert changes == [(1, "b")]
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=0, button="left"))
    assert changes == [(1, "b"), (0, "a")]
    panel.dispatch_event(Event(type=EventType.KEY, key="up"))  # clamped at top
    assert changes == [(1, "b"), (0, "a")]


def test_listview_row_factory_draws_a_widget_per_item(backend):
    # With a row_factory each item becomes a widget; the rows draw their own
    # content (here a Checkbox's label) instead of the item string.
    from puikit.widgets import Checkbox

    panel = Panel(backend)
    listview = ListView(
        [f"opt{i}" for i in range(8)],
        row_factory=lambda item: Checkbox(item),
    )
    panel.add(listview, x=0, y=0, w=12, h=4)
    panel.render()
    line = backend.snapshot()[0]
    assert "opt0" in line  # the row widget rendered its label


def test_listview_row_factory_routes_click_to_inner_widget(backend):
    from puikit.widgets import Checkbox

    toggled: list[bool] = []
    panel = Panel(backend)
    listview = ListView(
        ["a", "b", "c"],
        row_factory=lambda item: Checkbox(item, on_change=toggled.append),
    )
    panel.add(listview, x=0, y=0, w=12, h=3)
    panel.render()
    # A click on row 1 selects it and toggles that row's checkbox. Rows are
    # content-sized (a Checkbox is taller than one base unit on a pixel
    # backend), so aim inside row 1 by the measured row pitch, not a fixed y=1.
    click_y = listview._row_h + 0.4
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=click_y, button="left"))
    assert listview.selected == 1
    assert listview.row_widget(1).checked is True
    assert toggled == [True]


def test_listview_row_factory_space_activates_selected_row(backend):
    from puikit.widgets import Checkbox

    panel = Panel(backend)
    listview = ListView(
        ["a", "b", "c"],
        row_factory=lambda item: Checkbox(item),
    )
    panel.add(listview, x=0, y=0, w=12, h=3)
    panel.render()
    panel.dispatch_event(Event(type=EventType.KEY, key="down"))
    panel.dispatch_event(Event(type=EventType.KEY, key="space"))
    assert listview.selected == 1
    assert listview.row_widget(1).checked is True
    assert listview.row_widget(0).checked is False


def test_listview_row_factory_caches_row_widgets(backend):
    calls: list[str] = []

    def factory(item):
        calls.append(item)
        return Label(item)

    panel = Panel(backend)
    listview = ListView(["a", "b"], row_factory=factory)
    panel.add(listview, x=0, y=0, w=12, h=3)
    panel.render()
    panel.render()
    # Two visible rows, built once each and reused across renders.
    assert calls == ["a", "b"]
    # set_items discards the cache so the factory rebuilds.
    listview.set_items(["x", "y"])
    panel.render()
    assert calls == ["a", "b", "x", "y"]


def test_listview_set_items_default_resets_to_top(backend):
    from puikit import Panel
    panel = Panel(backend)
    lst = ListView([f"i{n}" for n in range(30)])
    panel.add(lst, x=0, y=0, w=12, h=5)
    panel.render()
    lst.selected = 20
    assert lst.offset > 0
    lst.set_items([f"i{n}" for n in range(30)])
    assert lst.offset == 0
    assert lst.selected == 20


def test_listview_set_items_key_follows_identity_and_keeps_offset(backend):
    # #128: the same list fetched again in another order.
    from puikit import Panel
    panel = Panel(backend)
    items = [f"res{n}" for n in range(30)]
    lst = ListView(items)
    panel.add(lst, x=0, y=0, w=12, h=5)
    panel.render()
    lst.selected = 20
    offset = lst.offset
    assert offset > 0
    refetched = list(reversed(items))
    lst.set_items(refetched, key=lambda it: it)
    assert lst.items[lst.selected] == "res20"
    assert lst.offset == offset


def test_listview_set_items_key_clamps_when_the_item_is_gone(backend):
    from puikit import Panel
    panel = Panel(backend)
    lst = ListView([str(n) for n in range(30)])
    panel.add(lst, x=0, y=0, w=12, h=5)
    panel.render()
    lst.selected = 25
    lst.set_items([str(n) for n in range(10)], key=lambda it: it)
    assert lst.selected == 9
    panel.render()             # draw clamps the kept offset to the new length
    assert lst.offset <= 10


def test_listview_set_items_key_none_identity_is_an_identity(backend):
    lst = ListView(["a", "b", "c"])
    lst.selected = 1
    ident = {"a": 1, "b": None, "c": 3}
    lst.set_items(["c", "a", "b"], key=lambda it: ident[it])
    assert lst.items[lst.selected] == "b"


def test_listview_row_height_scales_scroll_geometry(backend):
    # Rows two units tall: ten items make a 20-unit content height, so a
    # 6-unit pane scrolls and the offset clamps in base units, not item counts.
    panel = Panel(backend)
    listview = ListView(
        [f"r{i}" for i in range(10)],
        row_factory=lambda item: Label(item),
        row_height=2,
    )
    panel.add(listview, x=0, y=0, w=12, h=6)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-100))
    assert listview.offset == 14  # 10*2 - 6


def test_scrollbar_thumb_position(backend):
    panel = Panel(backend)
    panel.add(ScrollBar(pos=1.0, ratio=0.3), x=0, y=0, w=1, h=10)
    panel.render()
    # The bar is painted with base unit background colors from the theme: the
    # thumb on the opposite-brightness side, the track close to the background.
    thumb, track = panel.theme.scrollbar_thumb, panel.theme.scrollbar_track
    column = [backend.style_at(0, row).bg for row in range(10)]
    assert column[0] == track
    assert column[9] == thumb  # thumb at the bottom for pos=1.0
    assert column.count(thumb) == 3  # 30% of 10 rows


def test_scrollbar_horizontal_orientation(backend):
    # A horizontal bar lays the thumb out along a row, drawn with a lower-half
    # block glyph (a thin bar, not a full cell), the color on the glyph fg.
    from puikit.backends.memory_backend import (
        _HBAR_GLYPH, _SCROLLBAR_THUMB, _SCROLLBAR_TRACK,
    )
    surface = (20, 20, 20)
    backend.draw_scrollbar(0, 0, 10, 1.0, 0.3, orientation="horizontal", surface=surface)
    assert backend.snapshot()[0][:10] == _HBAR_GLYPH * 10  # half-block, not spaces
    row = [backend.style_at(col, 0).fg for col in range(10)]
    assert row[0] == _SCROLLBAR_TRACK
    assert row[9] == _SCROLLBAR_THUMB        # thumb at the right for pos=1.0
    assert row.count(_SCROLLBAR_THUMB) == 3  # 30% of 10 columns
    # The glyph's upper half shows the client surface, not the terminal default.
    assert all(backend.style_at(col, 0).bg == surface for col in range(10))


class TestListViewNoSelection:
    """`allow_no_selection` lets a list show *no* highlight at all, not the
    muted unfocused one — what a two-pane picker wants while its text field
    owns the focus and the list is only a preview of what matches."""

    def _list(self, backend, **kwargs):
        from puikit.widgets.list import ListView
        return ListView(["alpha", "beta", "gamma"], **kwargs)

    def test_off_by_default(self, backend):
        assert self._list(backend).selected == 0

    def test_starts_with_nothing_selected(self, backend):
        assert self._list(backend, allow_no_selection=True).selected == -1

    def test_negative_clamps_to_zero_without_the_flag(self, backend):
        lst = self._list(backend)
        lst.selected = -1
        assert lst.selected == 0

    def test_can_be_cleared_and_set_again(self, backend):
        lst = self._list(backend, allow_no_selection=True)
        lst.selected = 2
        assert lst.selected == 2
        lst.selected = -1
        assert lst.selected == -1

    def test_down_from_nothing_lands_on_the_first_row(self, backend):
        from puikit.event import Event, EventType
        lst = self._list(backend, allow_no_selection=True)
        assert lst.handle_event(Event(type=EventType.KEY, key="down"))
        assert lst.selected == 0

    def test_up_from_nothing_lands_on_the_last_row(self, backend):
        from puikit.event import Event, EventType
        lst = self._list(backend, allow_no_selection=True)
        assert lst.handle_event(Event(type=EventType.KEY, key="up"))
        assert lst.selected == 2

    def test_activating_nothing_selects_nothing(self, backend):
        from puikit.event import Event, EventType
        chosen = []
        lst = self._list(backend, allow_no_selection=True,
                         on_select=lambda i, v: chosen.append(v))
        lst.handle_event(Event(type=EventType.KEY, key="enter"))
        assert chosen == []

    def test_replacing_the_items_keeps_nothing_selected(self, backend):
        lst = self._list(backend, allow_no_selection=True)
        lst.set_items(["one", "two"])
        assert lst.selected == -1

    def test_replacing_the_items_keeps_a_real_selection_in_range(self, backend):
        lst = self._list(backend, allow_no_selection=True)
        lst.selected = 2
        lst.set_items(["one", "two"])
        assert lst.selected == 1

    def test_emptying_the_list_selects_nothing(self, backend):
        lst = self._list(backend, allow_no_selection=True)
        lst.selected = 1
        lst.set_items([])
        assert lst.selected == -1

    def test_no_row_is_drawn_selected(self, backend):
        from puikit import Panel
        lst = self._list(backend, allow_no_selection=True)
        panel = Panel(backend)
        panel.add(lst, 0, 0, 20, 5)
        panel.render()
        plain = [backend.style_at(0, row) for row in range(3)]
        lst.selected = 0
        panel.render()
        assert backend.style_at(0, 0) != plain[0], "row 0 should now be selected"
        lst.selected = -1
        panel.render()
        assert [backend.style_at(0, row) for row in range(3)] == plain


def test_listview_widget_rows_reach_a_fractional_pane_edge():
    # On a pixel layout a pane is a fraction of a base unit wide: a row widget
    # (and the selection fill it inherits) spans it all, as a text row's
    # highlight does, not the last whole unit before it.
    from puikit.capability import PROFILE_GUI_DESKTOP

    widths = []

    class Row(Label):
        def draw(self, ctx):
            widths.append(ctx.size_units[0])
            super().draw(ctx)

    panel = Panel(MemoryBackend(width=40, height=10, capabilities=PROFILE_GUI_DESKTOP))
    lst = ListView(["a", "b"], row_factory=lambda item: Row(item))
    panel.add(lst, x=0, y=0, w=20.5, h=10)
    panel.render()
    assert widths and all(w == pytest.approx(20.5) for w in widths)
