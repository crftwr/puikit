"""A list tints the row under the pointer, a splitter can keep one pane's
length when it is resized, a text field can be grayed out, and a drop-down is
as wide as its longest option."""

import pytest

from puikit import Event, EventType, Item, Panel, PROFILE_GUI_DESKTOP, PROFILE_TUI, VSplit
from puikit.backends.memory_backend import MemoryBackend
from puikit.widgets import DropDown, ListView, Splitter, TextEdit


@pytest.fixture(params=[PROFILE_TUI, PROFILE_GUI_DESKTOP], ids=["tui", "gui"])
def backend(request):
    return MemoryBackend(width=40, height=10, capabilities=request.param)


def _move(panel, x, y):
    panel.dispatch_event(Event(type=EventType.MOUSE_MOVE, x=x, y=y))


def test_the_row_under_the_pointer_is_tinted(backend):
    panel = Panel(backend)
    lst = ListView([f"item {i}" for i in range(5)])
    panel.add(lst, x=0, y=0, w=20, h=5)
    panel.render()
    plain = backend.style_at(3, 0 * lst._row_h + 3 * lst._row_h).bg
    _move(panel, 3, 3 * lst._row_h + 0.2)
    panel.render()
    hovered = backend.style_at(3, 3 * lst._row_h + 0.2).bg
    assert hovered is not None and hovered != plain
    # The selected row keeps its selection fill, not the hover tint.
    _move(panel, 3, 0.2)
    panel.render()
    assert backend.style_at(3, 0.2).bg != hovered


def test_hover_can_be_turned_off(backend):
    panel = Panel(backend)
    lst = ListView([f"item {i}" for i in range(5)], hover=False)
    panel.add(lst, x=0, y=0, w=20, h=5)
    panel.render()
    before = backend.style_at(3, 3 * lst._row_h + 0.2).bg
    _move(panel, 3, 3 * lst._row_h + 0.2)
    panel.render()
    assert backend.style_at(3, 3 * lst._row_h + 0.2).bg == before


def _drawn_at(split, width):
    """Draw the splitter in a window ``width`` columns wide, as a resize does."""
    panel = Panel(MemoryBackend(width=width, height=5))
    panel.set_layout(VSplit(Item(split)))
    panel.render()
    return split


def test_a_splitter_can_keep_its_first_panes_width():
    split = Splitter(ListView(["a"]), ListView(["b"]), fraction=0.25, keep="first")
    width = _drawn_at(split, 40)._first_rect.w
    assert _drawn_at(split, 80)._first_rect.w == width
    assert _drawn_at(split, 30)._first_rect.w == width


def test_a_splitter_without_keep_grows_both_panes():
    split = Splitter(ListView(["a"]), ListView(["b"]), fraction=0.25)
    width = _drawn_at(split, 40)._first_rect.w
    assert _drawn_at(split, 80)._first_rect.w > width


def test_a_drag_sets_the_width_kept():
    split = Splitter(ListView(["a"]), ListView(["b"]), fraction=0.25, keep="first")
    _drawn_at(split, 40)
    split.fraction = 0.5          # as a drag, or the caller, sets it
    width = _drawn_at(split, 40)._first_rect.w
    assert _drawn_at(split, 80)._first_rect.w == width


def test_a_disabled_text_field_is_grayed_and_takes_nothing(backend):
    panel = Panel(backend)
    field = TextEdit("", placeholder="not set", width=20, enabled=False)
    panel.add(field, x=0, y=0, w=20, h=1)
    panel.render()
    assert not field.focusable
    assert not field.handle_event(Event(type=EventType.KEY, key="a", char="a"))
    assert field.text == ""
    assert "not set" in "".join(backend.snapshot()[0])
    field.enabled = True
    assert field.focusable


def test_a_dropdown_is_as_wide_as_its_longest_option():
    backend = MemoryBackend(width=60, height=5)
    panel = Panel(backend)
    short = DropDown(["on", "off"])
    long = DropDown(["Application not watched", "on"])
    panel.set_layout(VSplit(Item(short, size="content"), Item(long, size="content")))
    panel.render()
    assert short._field_w == len("off") + 4
    assert long._field_w == len("Application not watched") + 4
    assert "Application not watched" in backend.snapshot()[1]


def test_a_label_that_does_not_fit_ends_in_an_ellipsis():
    backend = MemoryBackend(width=60, height=5)
    panel = Panel(backend)
    dd = DropDown(["Application not watched"], width=14)
    panel.add(dd, x=0, y=0, w=14, h=1)
    panel.render()
    assert "…" in backend.snapshot()[0]


def test_a_dropdown_measures_its_options_in_their_face():
    dd = DropDown(["iiiiiiiiii", "x"])
    narrow = lambda text, style=None: len(text) * 0.4   # a proportional face
    assert dd._full_width(narrow) == 4 + 4               # ceil(10 * 0.4) + 4
    assert DropDown(["x"], width=30)._full_width(narrow) == 30


def test_a_hovered_row_is_fainter_than_a_selected_one(backend):
    from puikit.color import oklab_distance
    panel = Panel(backend)
    lst = ListView([f"item {i}" for i in range(5)])
    panel.add(lst, x=0, y=0, w=20, h=5)
    _move(panel, 3, 3 * lst._row_h + 0.2)
    panel.render()
    plain = backend.style_at(3, 4 * lst._row_h + 0.2).bg
    hovered = backend.style_at(3, 3 * lst._row_h + 0.2).bg
    if plain is None:
        return  # no pane background to step off: the theme's hover_bg
    selected = panel.theme.selection_inactive_bg
    assert 0 < oklab_distance(plain, hovered) < oklab_distance(plain, selected)


def _gray_rows(backend):
    from puikit import Style
    from puikit.widgets import Label
    gray = (140, 140, 146)
    panel = Panel(backend)
    lst = ListView(["one", "two", "three"], row_factory=lambda text: Label(text, Style(fg=gray)))
    panel.add(lst, x=0, y=0, w=20, h=6)
    panel.focus(lst)
    panel.render()
    return panel, lst, gray


def test_a_selected_rows_own_text_stays_legible_on_the_selection_fill(backend):
    # A row widget's colors are chosen for the pane: gray reads there, but not
    # on the selection's accent. The row's text is lifted on it, even though
    # the panel's auto_ink is off; the other rows keep their color.
    panel, lst, gray = _gray_rows(backend)
    assert not panel.auto_ink
    picked = backend.style_at(0, 0.2)
    assert picked.bg == panel.theme.selection_active_bg
    assert picked.fg != gray
    assert backend.style_at(0, lst._row_h + 0.2).fg == gray


def test_a_lifted_row_text_reads_better_than_the_color_it_was_given(backend):
    from puikit.color import apca_lc
    panel, lst, gray = _gray_rows(backend)
    picked = backend.style_at(0, 0.2)
    assert abs(apca_lc(picked.fg, picked.bg)) > abs(apca_lc(gray, picked.bg))
