"""Tests for the interactive widgets, run against TUI and GUI profiles alike."""

import pytest

from puikit import (Event, EventType, Font, Panel, PROFILE_GUI_DESKTOP, PROFILE_TUI, Style,
                    TextAttribute, derive_theme)
from puikit.color import LC_MIN_NONTEXT, apca_lc, legible_ink
from puikit.backends.memory_backend import MemoryBackend
from puikit.widgets.button import _FOCUS_RING
from puikit.widgets import (
    Button,
    Checkbox,
    ComboBox,
    DropDown,
    Label,
    RadioGroup,
    ScrollView,
    TextBlock,
    TextArea,
    TextEdit,
)


@pytest.fixture(params=[PROFILE_TUI, PROFILE_GUI_DESKTOP], ids=["tui", "gui"])
def backend(request):
    return MemoryBackend(width=30, height=12, capabilities=request.param)


def _key(name, char=None, modifiers=frozenset()):
    return Event(type=EventType.KEY, key=name, char=char, modifiers=modifiers)


# --- Checkbox ----------------------------------------------------------------


def test_checkbox_renders_state_and_focus_cue(backend):
    panel = Panel(backend)
    box = Checkbox("Enable", checked=True)
    panel.add(box, x=0, y=0, w=12, h=1)
    panel.render()
    assert backend.snapshot()[0].startswith("[x] Enable")
    # The single focusable widget holds focus: its mark gets the accent ring.
    assert backend.style_at(0, 0).bg == panel.theme.accent


def test_checkbox_unfocused_mark_is_plain(backend):
    panel = Panel(backend)
    first = Checkbox("first")
    second = Checkbox("second")
    panel.add(first, x=0, y=0, w=12, h=1)
    panel.add(second, x=0, y=1, w=12, h=1)
    panel.focus(first)
    panel.render()
    assert not backend.style_at(0, 1).attr & TextAttribute.REVERSE  # second unfocused


def test_checkbox_toggles_on_space_enter_and_click(backend):
    changes = []
    panel = Panel(backend)
    box = Checkbox("x", on_change=changes.append)
    panel.add(box, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("space", char=" "))
    assert box.checked is True
    panel.dispatch_event(_key("enter"))
    assert box.checked is False
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=0, button="left"))
    assert box.checked is True
    assert changes == [True, False, True]


def test_checkbox_hit_region_limited_to_content(backend):
    # In a slot wider than the control, a click in the empty space to the right
    # of the mark + label is ignored; only the control itself is clickable.
    changes = []
    box = Checkbox("Feature", on_change=changes.append)
    panel = Panel(backend)
    panel.add(box, x=0, y=0, w=40, h=1)
    panel.render()  # draw captures the content width
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=30, y=0, button="left"))
    assert box.checked is False and changes == []   # empty area: no toggle
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=2, y=0, button="left"))
    assert box.checked is True                       # on the control: toggles


# --- RadioGroup --------------------------------------------------------------


def test_radiogroup_arrow_keys_move_selection(backend):
    changes = []
    panel = Panel(backend)
    group = RadioGroup(["a", "b", "c"], selected=0, on_change=lambda i, t: changes.append(t))
    panel.add(group, x=0, y=0, w=12, h=3)
    panel.dispatch_event(_key("down"))
    assert group.selected == 1
    panel.dispatch_event(_key("down"))
    panel.dispatch_event(_key("down"))  # clamped at the last option
    assert group.selected == 2
    panel.dispatch_event(_key("up"))
    assert group.selected == 1
    # down->b, down->c, down (clamped, no fire), up->b
    assert changes == ["b", "c", "b"]


def test_radiogroup_click_selects_row(backend):
    panel = Panel(backend)
    group = RadioGroup(["a", "b", "c"])
    panel.add(group, x=0, y=0, w=12, h=3)
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=2, button="left"))
    assert group.selected == 2


def test_radiogroup_renders_marks(backend):
    panel = Panel(backend)
    group = RadioGroup(["a", "b"], selected=1)
    panel.add(group, x=0, y=0, w=12, h=2)
    panel.render()
    lines = backend.snapshot()
    assert lines[0].startswith("( ) a")
    assert lines[1].startswith("(•) b")


# --- DropDown ----------------------------------------------------------------


def test_dropdown_opens_as_layer_and_commits(backend):
    changes = []
    panel = Panel(backend)
    dd = DropDown(["Red", "Green", "Blue"], on_change=lambda i, t: changes.append(t))
    panel.add(dd, x=0, y=0, w=22, h=1)
    panel.render()  # let the field capture panel + screen_rect
    assert dd.view_height() == 1  # the field never grows; the popup floats
    panel.dispatch_event(_key("enter"))  # open -> pushes a popup layer
    assert dd.open is True
    assert len(panel._layers) == 1
    panel.dispatch_event(_key("down"))  # popup cursor 0 -> 1
    panel.dispatch_event(_key("enter"))  # commit Green
    assert dd.open is False
    assert dd.selected == 1
    assert changes == ["Green"]
    assert panel._layers == []  # popup popped


def test_dropdown_escape_closes_without_change(backend):
    panel = Panel(backend)
    dd = DropDown(["Red", "Green"], on_change=lambda i, t: pytest.fail("should not commit"))
    panel.add(dd, x=0, y=0, w=22, h=1)
    panel.render()
    panel.dispatch_event(_key("down"))  # open via down
    assert dd.open is True
    panel.dispatch_event(_key("escape"))
    assert dd.open is False
    assert dd.selected == 0
    assert panel._layers == []


def test_dropdown_click_opens_then_selects_option(backend):
    panel = Panel(backend)
    dd = DropDown(["Red", "Green", "Blue"])
    panel.add(dd, x=0, y=0, w=22, h=1)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=0, button="left"))
    assert dd.open is True
    panel.render()  # the popup draws and captures its width for hit-testing
    # The popup layer sits at y=1; option index 1 is its local row 1.
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=2, y=2, button="left"))
    assert dd.open is False
    assert dd.selected == 1
    assert panel._layers == []


# --- TextEdit ----------------------------------------------------------------


def test_textedit_inserts_and_deletes(backend):
    edits = []
    panel = Panel(backend)
    field = TextEdit("ab", on_change=edits.append)
    panel.add(field, x=0, y=0, w=12, h=1)
    assert field.cursor == 2
    panel.dispatch_event(_key("c", char="c"))
    assert field.text == "abc"
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("X", char="X"))
    assert field.text == "Xabc"
    assert field.cursor == 1
    panel.dispatch_event(_key("backspace"))
    assert field.text == "abc"
    panel.dispatch_event(_key("delete"))
    assert field.text == "bc"
    assert edits[-1] == "bc"


def test_textedit_cursor_movement_keys(backend):
    panel = Panel(backend)
    field = TextEdit("hello")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("home"))
    assert field.cursor == 0
    panel.dispatch_event(_key("right"))
    assert field.cursor == 1
    panel.dispatch_event(_key("end"))
    assert field.cursor == 5
    panel.dispatch_event(_key("left"))
    assert field.cursor == 4


def test_textedit_space_inserts_not_activates(backend):
    panel = Panel(backend)
    field = TextEdit("a")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("space", char=" "))
    assert field.text == "a "


def test_textedit_inserts_ideographic_space(backend):
    # U+3000 fails isprintable(); typed_char used to drop it (xefm#508).
    panel = Panel(backend)
    field = TextEdit("あいう")
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("\u3000", char="\u3000"))
    panel.dispatch_event(_key("お", char="お"))
    assert field.text == "あいう\u3000お"


def test_textedit_ime_composition_then_commit(backend):
    # Marked (preedit) text is shown without touching the buffer; a committed
    # character (the shape insertText: produces) clears it and inserts.
    panel = Panel(backend)
    field = TextEdit("")
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(
        Event(type=EventType.IME_COMPOSITION, hints={"preedit": "に", "caret": 1})
    )
    assert field._preedit == "に"
    assert field.text == ""  # buffer untouched while composing
    panel.dispatch_event(_key("本", char="本"))  # commit
    assert field.text == "本"
    assert field._preedit == ""


def test_textedit_wide_chars_advance_two_columns(backend):
    # Wide (CJK) glyphs occupy two display columns, so the second glyph is
    # placed two cells along, not one — no overlap.
    panel = Panel(backend)
    field = TextEdit("あい", width=12)
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()
    line = backend.snapshot()[0]
    assert line[1] == "あ"
    assert line[3] == "い"  # placed at column 1 + width("あ")=2
    assert line[2] == " "   # the wide glyph's second cell, left blank on the grid


def test_textedit_requests_input_position_when_focused(backend):
    # While focused the field reports its caret to the backend (drives the IME
    # candidate window). The memory backend records the call via Panel.
    calls = []
    backend.request_text_input = lambda x, y, hints: calls.append((x, y))
    panel = Panel(backend)
    field = TextEdit("hi")
    panel.add(field, x=2, y=1, w=12, h=1)
    panel.render()
    assert calls  # at least one caret report from the focused field


def test_textedit_input_position_keeps_fractional_row():
    # A field laid out at a fractional row origin (a dialog centers it by a
    # fraction of a row on a pixel backend) must report a fractional caret y, so
    # the IME candidate window aligns with the field's bottom edge rather than
    # rounding down a whole row. Drives _notify_input_position directly with a
    # fractional screen_rect so no pixel-layout backend is needed.
    from types import SimpleNamespace

    calls = []
    ctx = SimpleNamespace(
        panel=SimpleNamespace(request_text_input=lambda x, y, hints: calls.append((x, y))),
        screen_rect=(2.0, 3.25, 12.0, 1.0),
        measure_text=lambda s: float(len(s)),
    )
    TextEdit("hi")._notify_input_position(
        ctx, anchor_col=0.0, field_h=1.0, disp="hi", view=0, pre_start=2,
    )
    (_x, y), = calls
    assert y == 3.25  # sy + field_h - 1, not int() -> 3


def test_textedit_input_position_stays_fixed_while_composition_grows(backend):
    # The IME candidate window must anchor to where composition *started*, not
    # chase the in-progress preedit caret — native apps (Notepad, VS Code) keep
    # the candidate window stationary for the duration of one composition;
    # feeding the backend the moving caret instead makes the window visibly
    # jitter rightward as a word gets longer.
    calls = []
    backend.request_text_input = lambda x, y, hints: calls.append((x, y))
    panel = Panel(backend)
    field = TextEdit("")
    panel.add(field, x=2, y=1, w=16, h=1)
    panel.render()  # draw() is what reports the caret position, via _notify_input_position
    panel.dispatch_event(
        Event(type=EventType.IME_COMPOSITION, hints={"preedit": "に", "caret": 1})
    )
    panel.render()
    panel.dispatch_event(
        Event(type=EventType.IME_COMPOSITION, hints={"preedit": "にほ", "caret": 2})
    )
    panel.render()
    panel.dispatch_event(
        Event(type=EventType.IME_COMPOSITION, hints={"preedit": "にほん", "caret": 3})
    )
    panel.render()
    xs = {x for x, _y in calls}
    assert len(xs) == 1  # the anchor never moved as the preedit grew


def test_textedit_input_position_follows_target_clause(backend):
    # Once a multi-clause conversion is underway (space pressed, then the user
    # cycles clauses with left/right), the candidate window must follow the
    # clause currently selected for conversion — carried as "target_start" in
    # the IME_COMPOSITION hints (GCS_COMPATTR on Windows, a nonzero-length
    # selectedRange on macOS).
    calls = []
    backend.request_text_input = lambda x, y, hints: calls.append((x, y))
    panel = Panel(backend)
    field = TextEdit("")
    panel.add(field, x=2, y=1, w=16, h=1)
    panel.dispatch_event(
        Event(
            type=EventType.IME_COMPOSITION,
            hints={"preedit": "にほんご", "caret": 2, "target_start": 0},
        )
    )
    panel.render()
    first_call = calls[-1]
    panel.dispatch_event(
        Event(
            type=EventType.IME_COMPOSITION,
            hints={"preedit": "にほんご", "caret": 4, "target_start": 2},
        )
    )
    panel.render()
    second_call = calls[-1]
    assert first_call != second_call  # the anchor moved to the new target clause


def test_textedit_reports_composition_character_positions(backend):
    # The field reports the base-unit x of every composition-character boundary
    # so a per-character IME (macOS firstRectForCharacterRange:) can anchor its
    # candidate window under the exact clause being converted, not just a single
    # fixed point.
    seen = []
    backend.request_text_input = lambda x, y, hints: seen.append(hints)
    panel = Panel(backend)
    field = TextEdit("")
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(
        Event(
            type=EventType.IME_COMPOSITION,
            hints={"preedit": "abcd", "caret": 4, "target_start": 0, "target_end": 0},
        )
    )
    panel.render()
    # Field at x=0 draws its glyphs from column 1; one boundary per character plus
    # the end position, each a whole column on the grid.
    assert seen[-1]["ime_char_xs"] == [1, 2, 3, 4, 5]


def test_textedit_marks_selected_clause_with_thick_underline(backend):
    # The whole composition carries a thin underline; the clause selected for
    # conversion (target_start..target_end, cycled with left/right) adds a thick
    # underline on top so the user can see which segment is active. A backend
    # without a thick rule keeps just the plain underline from the UNDERLINE bit.
    panel = Panel(backend)
    field = TextEdit("")
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(
        Event(
            type=EventType.IME_COMPOSITION,
            hints={"preedit": "abcd", "caret": 4, "target_start": 1, "target_end": 3},
        )
    )
    panel.render()
    # Field at x=0 draws its glyphs from column 1 (one column of padding); the
    # selected clause is "bc" (indices 1..2).
    attrs = [backend.style_at(col, 0).attr for col in (1, 2, 3, 4)]
    for attr in attrs:
        assert attr & TextAttribute.UNDERLINE       # every composed glyph underlined
    thick = [bool(attr & TextAttribute.UNDERLINE_THICK) for attr in attrs]
    assert thick == [False, True, True, False]       # only the selected clause


@pytest.mark.parametrize("widget", [TextEdit, TextArea])
def test_composition_is_drawn_in_the_text_color(backend, widget):
    # The accent on a dark field is under 2:1, so the composition stays as
    # readable as committed text and its underline carries the accent, lifted
    # there to where a rule can be seen.
    panel = Panel(backend)
    panel.add(widget(""), x=0, y=0, w=16, h=1)
    panel.dispatch_event(
        Event(type=EventType.IME_COMPOSITION, hints={"preedit": "abcd", "caret": 4})
    )
    panel.render()
    style = backend.style_at(1, 0)
    theme = panel.theme
    assert style.fg == theme.text
    assert style.attr & TextAttribute.UNDERLINE
    assert style.underline_color == legible_ink(theme.accent, theme.control_bg, LC_MIN_NONTEXT)
    assert abs(apca_lc(style.underline_color, theme.control_bg)) >= LC_MIN_NONTEXT - 1


def test_composition_underline_is_the_plain_accent_where_it_reads(backend):
    panel = Panel(backend)
    panel.theme = derive_theme(
        background=(255, 255, 255), foreground=(30, 30, 30), muted=(110, 110, 110),
        accent=(0, 122, 204), surface=(235, 235, 238), selection=(120, 180, 240))
    panel.add(TextEdit("x"), x=0, y=0, w=16, h=1)
    panel.dispatch_event(
        Event(type=EventType.IME_COMPOSITION, hints={"preedit": "abcd", "caret": 4})
    )
    panel.render()
    styles = [backend.style_at(col, 0) for col in range(1, 6)]
    assert sum(s.underline_color == (0, 122, 204) for s in styles) == 4
    assert sum(s.underline_color is None for s in styles) == 1  # the committed "x"


def _blink_renders(panel, field, monkeypatch, seconds=3.0):
    """How many renders the blink tick asks for over ``seconds`` of ticks."""
    clock = [1000.0]
    monkeypatch.setattr("puikit.panel.time.monotonic", lambda: clock[0])
    renders = []
    real = panel.render
    monkeypatch.setattr(panel, "render", lambda: (renders.append(1), real()))
    field._blink_phase = None
    field._blink_tick()
    for _ in range(int(seconds * 10)):
        clock[0] += 0.1
        field._blink_tick()
    return len(renders)


@pytest.mark.parametrize("secondary", [False, True])
def test_caret_holds_still_in_a_window_that_is_not_active(monkeypatch, secondary):
    # A field left focused in a hidden window (a closed chooser, the console
    # hidden to the tray) kept blinking: a full re-render twice a second for as
    # long as the app ran. The caret blinks only in the active window.
    backend = MemoryBackend(width=20, height=6, capabilities=PROFILE_GUI_DESKTOP)
    window = backend.create_window(20, 6) if secondary else None
    if not secondary:
        backend.main_window.show()
    panel = Panel(backend, window=window)
    field = TextEdit("hi")
    panel.add(field, x=1, y=1, w=10, h=1)
    panel.render()
    assert field._focused_now is True
    assert _blink_renders(panel, field, monkeypatch) > 0  # active: it blinks

    if secondary:
        window.hide()
    else:
        backend.main_window_active = False
    assert panel.caret_visible is True
    # At most the one render that leaves the caret drawn steady.
    assert _blink_renders(panel, field, monkeypatch) <= 1

    if secondary:
        window.show()
    else:
        backend.main_window_active = True
    assert _blink_renders(panel, field, monkeypatch) > 0  # active again: it blinks


@pytest.mark.parametrize("overlay_input", ["none", "mouse"])
def test_caret_blinks_in_a_window_that_never_takes_focus_while_it_is_shown(
        monkeypatch, overlay_input):
    # A picker driven by a global hook (Keyhac's chooser) never becomes the key
    # window - its keys are routed by the app - so key status cannot be what
    # lets its caret blink. Shown, it blinks; hidden, it costs nothing.
    from puikit import WindowStyle
    backend = MemoryBackend(width=20, height=6, capabilities=PROFILE_GUI_DESKTOP)
    window = backend.create_window(
        20, 6, style=WindowStyle(activates=False, overlay_input=overlay_input))
    window.active = False  # never key
    panel = Panel(backend, window=window)
    field = TextEdit("hi")
    panel.add(field, x=1, y=1, w=10, h=1)
    panel.render()
    assert _blink_renders(panel, field, monkeypatch) > 0

    window.hide()
    assert _blink_renders(panel, field, monkeypatch) <= 1


def test_a_panel_that_takes_keys_without_activating_blinks_only_while_key(monkeypatch):
    from puikit import WindowStyle
    backend = MemoryBackend(width=20, height=6, capabilities=PROFILE_GUI_DESKTOP)
    window = backend.create_window(
        20, 6, style=WindowStyle(activates=False, overlay_input="keyboard"))
    panel = Panel(backend, window=window)
    field = TextEdit("hi")
    panel.add(field, x=1, y=1, w=10, h=1)
    panel.render()
    assert _blink_renders(panel, field, monkeypatch) > 0
    window.active = False
    assert _blink_renders(panel, field, monkeypatch) <= 1


def test_blink_tick_retires_when_field_leaves_the_tree():
    # The caret-blink tick re-renders to advance the blink phase. When the field
    # leaves the widget tree (its dialog closed) draw stops running, so a stale
    # _focused_now would keep the tick re-rendering forever — a CPU-burning loop
    # leaked per dialog open/close. The tick must retire instead. (Driven directly:
    # the blink only *registers* on a vector backend, but the retire logic — clear
    # _focused_now, render, keep only if draw re-set it — is backend-independent.)
    backend = MemoryBackend(width=20, height=6)
    panel = Panel(backend)
    field = TextEdit("hi")
    panel.add(field, x=1, y=1, w=10, h=1)
    panel.render()  # draws the field focused -> _focused_now True
    assert field._focused_now is True
    field._blinking = True  # simulate the registered blink

    # Still in the tree: the tick re-renders, draw re-sets the flag, keeps ticking.
    assert field._blink_tick() is True
    assert field._focused_now is True

    # Dialog closes — the field is no longer drawn: the tick retires.
    panel.remove(field)
    assert field._blink_tick() is False
    assert field._blinking is False


def test_textedit_shift_arrow_selects_and_typing_replaces(backend):
    panel = Panel(backend)
    field = TextEdit("hello")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("right", modifiers=frozenset({"shift"})))
    panel.dispatch_event(_key("right", modifiers=frozenset({"shift"})))
    assert field.selection_text == "he"
    panel.dispatch_event(_key("X", char="X"))  # typing replaces the selection
    assert field.text == "Xllo"
    assert field.selection_text == ""  # selection cleared after the edit


def test_textedit_backspace_deletes_selection(backend):
    panel = Panel(backend)
    field = TextEdit("hello")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("home"))
    for _ in range(3):
        panel.dispatch_event(_key("right", modifiers=frozenset({"shift"})))
    assert field.selection_text == "hel"
    panel.dispatch_event(_key("backspace"))
    assert field.text == "lo"
    assert field.cursor == 0


def test_textedit_select_all_then_replace(backend):
    panel = Panel(backend)
    field = TextEdit("hello")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("a", char="a", modifiers=frozenset({"cmd"})))
    assert field.selection_text == "hello"
    panel.dispatch_event(_key("Z", char="Z"))
    assert field.text == "Z"  # whole field replaced, "a" never typed in


def test_textedit_plain_arrow_collapses_selection(backend):
    panel = Panel(backend)
    field = TextEdit("hello")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("a", char="a", modifiers=frozenset({"cmd"})))
    panel.dispatch_event(_key("left"))  # collapse to selection start
    assert field.selection_text == ""
    assert field.cursor == 0


@pytest.mark.parametrize("word_mod", ["ctrl", "alt"])
def test_textedit_word_move_left_and_right(backend, word_mod):
    # Ctrl (Windows/terminal) and Alt/Option (macOS/terminal) both jump the
    # caret over whole words, skipping the separators between them.
    mod = frozenset({word_mod})
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("right", modifiers=mod))
    assert field.cursor == 3   # end of "foo"
    panel.dispatch_event(_key("right", modifiers=mod))
    assert field.cursor == 7   # skipped the space, end of "bar"
    panel.dispatch_event(_key("left", modifiers=mod))
    assert field.cursor == 4   # back to the start of "bar"
    panel.dispatch_event(_key("left", modifiers=mod))
    assert field.cursor == 0   # start of "foo"


def test_textedit_word_move_treats_punctuation_as_separator(backend):
    panel = Panel(backend)
    field = TextEdit("a.bc-de", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("right", modifiers=frozenset({"ctrl"})))
    assert field.cursor == 1   # end of "a"; the "." is a separator
    panel.dispatch_event(_key("right", modifiers=frozenset({"ctrl"})))
    assert field.cursor == 4   # skipped "." then end of "bc"


def test_textedit_word_delete_backward(backend):
    edits = []
    panel = Panel(backend)
    field = TextEdit("foo bar baz", on_change=edits.append)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("end"))
    panel.dispatch_event(_key("backspace", modifiers=frozenset({"alt"})))
    assert field.text == "foo bar " and field.cursor == 8
    panel.dispatch_event(_key("backspace", modifiers=frozenset({"ctrl"})))
    assert field.text == "foo " and field.cursor == 4
    assert edits[-1] == "foo "


def test_textedit_word_delete_forward(backend):
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("delete", modifiers=frozenset({"ctrl"})))
    assert field.text == " bar baz" and field.cursor == 0
    panel.dispatch_event(_key("delete", modifiers=frozenset({"ctrl"})))
    assert field.text == " baz" and field.cursor == 0


def test_textedit_word_delete_removes_selection_first(backend):
    # With a selection, a word-delete drops the selection (not an extra word).
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    for _ in range(3):
        panel.dispatch_event(_key("right", modifiers=frozenset({"shift"})))
    assert field.selection_text == "foo"
    panel.dispatch_event(_key("backspace", modifiers=frozenset({"ctrl"})))
    assert field.text == " bar baz" and field.cursor == 0


def test_textedit_shift_ctrl_extends_selection_by_word(backend):
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("right", modifiers=frozenset({"shift", "ctrl"})))
    assert field.selection_text == "foo"
    panel.dispatch_event(_key("right", modifiers=frozenset({"shift", "ctrl"})))
    assert field.selection_text == "foo bar"


def test_textedit_word_move_at_edges_is_a_noop_but_consumed(backend):
    panel = Panel(backend)
    field = TextEdit("hi", width=12)
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("home"))
    assert field.handle_event(_key("left", modifiers=frozenset({"ctrl"}))) is True
    assert field.cursor == 0
    panel.dispatch_event(_key("end"))
    assert field.handle_event(_key("delete", modifiers=frozenset({"alt"}))) is True
    assert field.text == "hi"


def test_textedit_cmd_left_right_jump_to_line_ends(backend):
    # Cmd+Left/Right (macOS) carry the Home/End motion: the caret jumps to the
    # beginning / end of the text instead of dying as an unknown Cmd chord.
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("right"))
    panel.dispatch_event(_key("right", modifiers=frozenset({"cmd"})))
    assert field.cursor == len("foo bar baz")
    panel.dispatch_event(_key("left", modifiers=frozenset({"cmd"})))
    assert field.cursor == 0


def test_textedit_cmd_backspace_deletes_to_line_start(backend):
    # Cmd+Backspace (macOS) deletes from the caret back to the beginning of the
    # line, consuming the chord instead of dying as an unknown Cmd command.
    edits = []
    panel = Panel(backend)
    field = TextEdit("foo bar baz", on_change=edits.append)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("end"))
    for _ in range(4):
        panel.dispatch_event(_key("left"))
    panel.dispatch_event(_key("backspace", modifiers=frozenset({"cmd"})))
    assert field.text == " baz" and field.cursor == 0
    assert edits[-1] == " baz"
    # At the start there is nothing to remove; the chord is still consumed.
    assert panel.dispatch_event(_key("backspace", modifiers=frozenset({"cmd"})))
    assert field.text == " baz" and edits[-1] == " baz"


def test_textedit_cmd_backspace_takes_selection_and_everything_before(backend):
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    for _ in range(4):
        panel.dispatch_event(_key("right"))
    for _ in range(3):
        panel.dispatch_event(_key("right", modifiers=frozenset({"shift"})))
    assert field.selection_text == "bar"
    panel.dispatch_event(_key("backspace", modifiers=frozenset({"cmd"})))
    assert field.text == " baz" and field.cursor == 0
    assert field.selection_text == ""


def test_textedit_cmd_shift_left_right_extend_to_line_ends(backend):
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.dispatch_event(_key("home"))
    for _ in range(4):
        panel.dispatch_event(_key("right"))
    panel.dispatch_event(_key("right", modifiers=frozenset({"cmd", "shift"})))
    assert field.selection_text == "bar baz"
    panel.dispatch_event(_key("left", modifiers=frozenset({"cmd", "shift"})))
    assert field.selection_text == "foo "


def test_textedit_mouse_drag_selects(backend):
    panel = Panel(backend)
    field = TextEdit("hello", width=12)
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()
    # Press at column 1 (buffer index 0), drag to column 4 (index 3). The press
    # is a MOUSE_DOWN (the click only fires on release, over the same widget).
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=1, y=0, button="left"))
    assert field.selection_text == ""
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=4, y=0, button="left"))
    assert field.selection_text == "hel"


def test_textedit_double_click_selects_word(backend):
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.render()
    # Two presses in place on "bar" grab the whole word.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=6, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=6, y=0, button="left"))
    assert field.selection_text == "bar"


def test_textedit_triple_click_selects_all(backend):
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.render()
    for _ in range(3):
        panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=6, y=0, button="left"))
    assert field.selection_text == "foo bar baz"


def test_textedit_double_click_drag_extends_by_word(backend):
    panel = Panel(backend)
    field = TextEdit("foo bar baz", width=16)
    panel.add(field, x=0, y=0, w=16, h=1)
    panel.render()
    # Double-click "foo", then drag into "baz": whole-word edges are kept, so the
    # selection spans all three words even though the drag ends mid-word.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=2, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=2, y=0, button="left"))
    assert field.selection_text == "foo"
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=10, y=0, button="left"))
    assert field.selection_text == "foo bar baz"


def test_textedit_outside_press_drag_in_does_not_select(backend):
    panel = Panel(backend)
    field = TextEdit("abcdef", width=10)
    # Leave columns 0-2 as empty panel space to the left of the field.
    panel.add(field, x=3, y=0, w=10, h=1)
    panel.render()
    # Press on empty space, then drag across the field: not a selection gesture.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=5, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=9, y=0, button="left"))
    assert field.selection_text == ""


def test_textedit_release_ends_gesture_so_later_drag_is_ignored(backend):
    panel = Panel(backend)
    field = TextEdit("abcdef", width=10)
    panel.add(field, x=3, y=0, w=10, h=1)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=4, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=6, y=0, button="left"))
    assert field.selection_text == "ab"
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=6, y=0, button="left"))
    # A press on empty space then a drag back into the field after the release
    # must not resume extending the earlier selection.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=9, y=0, button="left"))
    assert field.selection_text == "ab"


def test_textedit_copy_and_paste(backend):
    panel = Panel(backend)
    field = TextEdit("hello", width=12)
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()  # let the field capture its panel for clipboard access
    panel.dispatch_event(_key("a", char="a", modifiers=frozenset({"cmd"})))  # select all
    panel.dispatch_event(_key("c", char="c", modifiers=frozenset({"cmd"})))  # copy
    assert panel.get_clipboard() == "hello"
    panel.dispatch_event(_key("end"))  # collapse selection to the end
    panel.dispatch_event(_key("v", char="v", modifiers=frozenset({"cmd"})))  # paste
    assert field.text == "hellohello"


def test_textedit_cut_removes_selection_to_clipboard(backend):
    panel = Panel(backend)
    field = TextEdit("hello", width=12)
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()
    panel.dispatch_event(_key("home"))
    for _ in range(3):
        panel.dispatch_event(_key("right", modifiers=frozenset({"shift"})))
    panel.dispatch_event(_key("x", char="x", modifiers=frozenset({"cmd"})))  # cut "hel"
    assert field.text == "lo"
    assert panel.get_clipboard() == "hel"


def test_textedit_paste_flattens_newlines(backend):
    panel = Panel(backend)
    field = TextEdit("", width=20)
    panel.add(field, x=0, y=0, w=20, h=1)
    panel.render()
    panel.set_clipboard("a\nb\r\nc")
    panel.dispatch_event(_key("v", char="v", modifiers=frozenset({"cmd"})))
    assert field.text == "a b c"  # single-line field flattens newlines


def test_textedit_paste_large_text_lands_with_caret_visible(backend):
    panel = Panel(backend)
    field = TextEdit("", width=12)
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()
    panel.set_clipboard("a" * 5_000)
    panel.dispatch_event(_key("v", char="v", modifiers=frozenset({"cmd"})))
    panel.render()
    assert field.text == "a" * 5_000 and field.cursor == 5_000
    assert field._view > 0  # scrolled so the caret (the text's end) is visible


def test_textedit_scroll_into_view_work_is_bounded_by_field_width():
    # Scrolling the caret into view walks back from the caret, so the measured
    # runs are bounded by the field width, not the text length. The old forward
    # scan advanced one character at a time re-measuring the whole remainder —
    # O(n^2) in the text length, which froze the app when a large clipboard was
    # pasted into a field (xefm#276).
    field = TextEdit("x" * 50_000)
    field.cursor = len(field.text)

    class _Ctx:
        chars = 0

        @staticmethod
        def measure_text(t):
            _Ctx.chars += len(t)
            return float(len(t))

    field._scroll_into_view(_Ctx, field.cursor, field_w=20)
    assert field._view == 50_000 - 19  # the caret sits at the right edge
    assert _Ctx.chars < 51_000  # one full-span measure + a field-width walk


def _long_field(backend, text):
    # A 20-wide field: 18 text columns, the run from the window start may span
    # 17 (the last column is the caret's at the text's end), a 3-column margin.
    panel = Panel(backend)
    field = TextEdit(text, width=20)
    panel.add(field, x=0, y=0, w=20, h=1)
    panel.render()
    return panel, field


def test_textedit_backspace_at_end_scrolls_hidden_start_back_in(backend):
    # Shortening the text never leaves the right of the field empty while text
    # is hidden off its left: the end stays at the right edge and each deleted
    # character brings one hidden one back (xefm#480).
    panel, field = _long_field(backend, "abcdefghijklmnopqrstuvwxyz0123")
    assert field._view == 30 - 17
    for n in range(29, 16, -1):
        panel.dispatch_event(_key("backspace"))
        panel.render()
        assert len(field.text) == n and field._view == n - 17
    for _ in range(3):
        panel.dispatch_event(_key("backspace"))
        panel.render()
    assert field._view == 0  # the whole text fits again


def test_textedit_shrink_mid_text_pulls_the_tail_to_the_right_edge(backend):
    panel, field = _long_field(backend, "x" * 40)
    field._anchor = 30
    panel.dispatch_event(_key("backspace"))  # delete the selected tail
    panel.render()
    assert field.text == "x" * 30 and field._view == 30 - 17


def test_textedit_caret_keeps_left_context_before_scrolling(backend):
    # Moving left, the window follows before the caret reaches the edge, so
    # three columns of what lies ahead stay visible.
    panel, field = _long_field(backend, "x" * 40)
    assert field._view == 23
    while field.cursor > 26:
        panel.dispatch_event(_key("left"))
        panel.render()
        assert field._view == 23  # still clear of the margin
    panel.dispatch_event(_key("left"))
    panel.render()
    assert field.cursor == 25 and field._view == 22


def test_textedit_caret_keeps_right_context_before_scrolling(backend):
    panel, field = _long_field(backend, "x" * 40)
    panel.dispatch_event(_key("home"))
    panel.render()
    while field.cursor < 14:
        panel.dispatch_event(_key("right"))
        panel.render()
        assert field._view == 0
    panel.dispatch_event(_key("right"))
    panel.render()
    # Caret at 15 with 3 columns after it: the run 0..18 no longer fits in 17.
    assert field.cursor == 15 and field._view == 1


def test_textedit_margin_shrinks_in_a_narrow_field(backend):
    # A 6-wide field spans 3 columns: the margin caps at a quarter of that, so
    # the caret still gets a column to move in rather than the window shifting
    # on every keystroke.
    panel = Panel(backend)
    field = TextEdit("x" * 20, width=6)
    panel.add(field, x=0, y=0, w=6, h=1)
    panel.render()
    assert field._view == 17
    panel.dispatch_event(_key("left"))
    panel.render()
    assert field.cursor == 19 and field._view == 17


def test_textedit_selection_renders_highlight(backend):
    panel = Panel(backend)
    field = TextEdit("hello", width=12)
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("home"))
    panel.dispatch_event(_key("right", modifiers=frozenset({"shift"})))
    panel.render()
    # First glyph 'h' sits at field column 1 and is the only selected cell. The
    # field holds focus, so the selection uses the focused text-selection color.
    assert backend.style_at(1, 0).bg == panel.theme.text_selection_bg
    assert backend.style_at(2, 0).bg != panel.theme.text_selection_bg
    # Move focus away: the same selection falls back to the muted (inactive) color.
    other = TextEdit("x", width=4)
    panel.add(other, x=0, y=2, w=4, h=1)
    panel.focus(other)
    panel.render()
    assert backend.style_at(1, 0).bg == panel.theme.text_selection_inactive_bg


# --- masked (password) fields ------------------------------------------------


def test_textedit_mask_shows_glyph_not_plaintext(backend):
    # A masked field displays the mask glyph for every character while the
    # buffer keeps the real value.
    panel = Panel(backend)
    field = TextEdit("abc", width=12, mask="•")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()
    line = backend.snapshot()[0]
    assert line[1:4] == "•••"   # glyphs 1..3, one per character
    assert "a" not in line and "b" not in line and "c" not in line
    assert field.text == "abc"  # buffer untouched


def test_textedit_mask_edits_operate_on_real_text(backend):
    # Typing/deleting still edits the true buffer; only the display is masked.
    panel = Panel(backend)
    field = TextEdit("ab", width=12, mask="•")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.dispatch_event(_key("c", char="c"))
    assert field.text == "abc"
    panel.dispatch_event(_key("backspace"))
    assert field.text == "ab"


def test_textedit_mask_disables_copy_and_cut(backend):
    # A password field never surrenders its plaintext to the clipboard.
    panel = Panel(backend)
    field = TextEdit("secret", width=12, mask="•")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()
    panel.set_clipboard("sentinel")
    panel.dispatch_event(_key("a", char="a", modifiers=frozenset({"cmd"})))  # select all
    panel.dispatch_event(_key("c", char="c", modifiers=frozenset({"cmd"})))  # copy (no-op)
    assert panel.get_clipboard() == "sentinel"
    panel.dispatch_event(_key("x", char="x", modifiers=frozenset({"cmd"})))  # cut (no-op)
    assert field.text == "secret"          # nothing removed
    assert panel.get_clipboard() == "sentinel"


def test_textedit_mask_click_positions_caret(backend):
    # Hit-testing measures the masked display, so a click still lands the caret
    # on the right character boundary.
    panel = Panel(backend)
    field = TextEdit("abcd", width=12, mask="•")
    panel.add(field, x=0, y=0, w=12, h=1)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=3, y=0, button="left"))
    assert field.cursor == 2  # column 3 → after the 2nd glyph (padding is column 0)


# --- static text selection ---------------------------------------------------


def test_label_not_selectable_by_default(backend):
    panel = Panel(backend)
    label = Label("hello")
    panel.add(label, x=0, y=0, w=12, h=1)
    assert label.focusable is False
    consumed = panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=0, button="left"))
    assert consumed is False  # a plain label ignores the click


def test_label_drag_selects_and_copies(backend):
    panel = Panel(backend)
    label = Label("hello", selectable=True)
    panel.add(label, x=0, y=0, w=12, h=1)
    assert label.focusable is True
    panel.render()
    # The gesture starts on the raw press (MOUSE_DOWN); the click only fires on
    # release, so a drag-select must anchor at the button-down point.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=3, y=0, button="left"))
    assert label.selection_text() == "hel"
    panel.dispatch_event(_key("c", char="c", modifiers=frozenset({"cmd"})))
    assert panel.get_clipboard() == "hel"


def test_label_select_all_and_highlight(backend):
    panel = Panel(backend)
    label = Label("hi", selectable=True)
    panel.add(label, x=0, y=0, w=12, h=1)
    panel.render()
    panel.dispatch_event(_key("a", char="a", modifiers=frozenset({"cmd"})))
    assert label.selection_text() == "hi"
    panel.render()
    # Both glyphs sit selected: their cells take the focused-selection color
    # (the label holds focus, since the Cmd+A reached it).
    assert backend.style_at(0, 0).bg == panel.theme.text_selection_bg
    assert backend.style_at(1, 0).bg == panel.theme.text_selection_bg


def test_label_selection_dims_when_focus_leaves(backend):
    panel = Panel(backend)
    label = Label("hi", selectable=True)
    other = Label("x", selectable=True)
    panel.add(label, x=0, y=0, w=12, h=1)
    panel.add(other, x=0, y=2, w=12, h=1)
    panel.render()
    panel.dispatch_event(_key("a", char="a", modifiers=frozenset({"cmd"})))
    panel.render()
    assert backend.style_at(0, 0).bg == panel.theme.text_selection_bg  # focused
    # Move focus to the other widget: the selection stays but reads as inactive.
    panel.focus_tab(1)
    panel.render()
    assert backend.style_at(0, 0).bg == panel.theme.text_selection_inactive_bg


def test_textblock_selects_across_rows(backend):
    panel = Panel(backend)
    block = TextBlock("ab\ncd", selectable=True)
    panel.add(block, x=0, y=0, w=12, h=4)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=1, y=1, button="left"))
    # Whole first row plus the first glyph of the second, copied as two lines.
    assert block.selection_text() == "ab\nc"


def test_label_double_click_selects_word(backend):
    panel = Panel(backend)
    label = Label("foo bar baz", selectable=True)
    panel.add(label, x=0, y=0, w=20, h=1)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=5, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=5, y=0, button="left"))
    assert label.selection_text() == "bar"


def test_label_triple_click_selects_whole_row(backend):
    panel = Panel(backend)
    label = Label("foo bar baz", selectable=True)
    panel.add(label, x=0, y=0, w=20, h=1)
    panel.render()
    for _ in range(3):
        panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=5, y=0, button="left"))
    assert label.selection_text() == "foo bar baz"


def test_label_press_reseeds_anchor_not_previous_click(backend):
    panel = Panel(backend)
    label = Label("abcdef", selectable=True)
    panel.add(label, x=0, y=0, w=20, h=1)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=2, y=0, button="left"))
    assert label.selection_text() == "ab"
    # A fresh press elsewhere must not inherit the previous gesture's anchor.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=3, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=5, y=0, button="left"))
    assert label.selection_text() == "de"


def test_label_outside_press_drag_in_does_not_select(backend):
    panel = Panel(backend)
    label = Label("abcdef", selectable=True)
    # Leave columns 0-2 as empty panel space to the left of the label.
    panel.add(label, x=3, y=0, w=10, h=1)
    panel.render()
    # Press on empty space, then drag across the label: not a selection gesture.
    # Two drag points, so a missing guard would leave a non-empty range.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=5, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=9, y=0, button="left"))
    assert label.selection_text() == ""


def test_label_release_ends_gesture_so_later_drag_is_ignored(backend):
    panel = Panel(backend)
    label = Label("abcdef", selectable=True)
    panel.add(label, x=3, y=0, w=10, h=1)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=3, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=5, y=0, button="left"))
    assert label.selection_text() == "ab"
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=5, y=0, button="left"))
    # A press on empty space then a drag back into the label after the release
    # must not resume extending the earlier selection.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=9, y=0, button="left"))
    assert label.selection_text() == "ab"


def test_textblock_double_click_drag_extends_by_word(backend):
    panel = Panel(backend)
    block = TextBlock("foo bar\nbaz qux", selectable=True)
    panel.add(block, x=0, y=0, w=20, h=4)
    panel.render()
    # Double-click "foo", then drag into the second row's "baz": whole-word
    # edges are kept across the row boundary.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=1, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=1, y=0, button="left"))
    assert block.selection_text() == "foo"
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=1, y=1, button="left"))
    assert block.selection_text() == "foo bar\nbaz"


def test_textblock_select_all_copies_all_rows(backend):
    panel = Panel(backend)
    block = TextBlock("ab\ncd", selectable=True)
    panel.add(block, x=0, y=0, w=12, h=4)
    panel.render()
    panel.dispatch_event(_key("a", char="a", modifiers=frozenset({"cmd"})))
    panel.dispatch_event(_key("c", char="c", modifiers=frozenset({"cmd"})))
    assert panel.get_clipboard() == "ab\ncd"


@pytest.mark.parametrize("font", [None, Font(size=13)])
@pytest.mark.parametrize("wrap", ["word", "char"])
@pytest.mark.parametrize("w", range(1, 30, 3))
def test_textblock_copy_does_not_carry_the_wrap(backend, wrap, w, font):
    text = ("  indented words,  with   uneven spaces between them\n\n"
            "日本語の文章は、空白なしで折り返されます。mixed テーブル ⚠️ end\n"
            "/a/very/long/path/with-no-spaces/at/all.txt done")
    panel = Panel(backend)
    block = TextBlock(text, style=Style(font=font), wrap=wrap, selectable=True)
    panel.add(block, x=0, y=0, w=w, h=8)
    panel.render()
    assert len(block._sel_glyphs) > 4
    block._select_all()
    assert block.selection_text() == text


def test_textblock_partial_copy_across_a_wrap(backend):
    panel = Panel(backend)
    block = TextBlock("alpha beta gamma delta\nnext", wrap=True, selectable=True)
    panel.add(block, x=0, y=0, w=11, h=4)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=6, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=5, y=1, button="left"))
    assert block.selection_text() == "beta gamma"
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=2, y=2, button="left"))
    assert block.selection_text() == "beta gamma delta\nne"


# --- hover / accent ----------------------------------------------------------


def test_pointer_hover_tints_checkbox_row(backend):
    panel = Panel(backend)
    box = Checkbox("hover me")
    panel.add(box, x=0, y=0, w=12, h=1)
    panel.dispatch_event(Event(type=EventType.MOUSE_MOVE, x=3, y=0))
    panel.render()
    assert backend.style_at(5, 0).bg == panel.theme.hover_bg


def test_mouse_move_updates_pointer_but_is_not_consumed(backend):
    panel = Panel(backend)
    panel.add(Checkbox("x"), x=0, y=0, w=8, h=1)
    consumed = panel.dispatch_event(Event(type=EventType.MOUSE_MOVE, x=2, y=0))
    assert consumed is False
    assert panel.pointer == (2, 0)


def test_button_focus_ring_and_hover(backend):
    panel = Panel(backend)
    btn = Button("OK")
    panel.add(btn, x=0, y=0, w=10, h=1)
    panel.render()
    # Focused single-row button: accent fill. On a grid the focus ring resolves
    # to bold bracket markers in the padding columns. A primary button's fill is
    # *already* the accent, so the brackets take the light fill-contrasting ring
    # (not accent-on-accent) and are drawn bold.
    assert backend.style_at(0, 0).bg == panel.theme.button_bg
    if not panel.backend.capabilities.supports("vector_shapes"):
        cell = backend.style_at(0, 0)
        assert backend.snapshot()[0].startswith("[")
        assert cell.fg == _FOCUS_RING
        assert cell.fg != panel.theme.button_bg   # contrasts the accent fill
        assert cell.attr & TextAttribute.BOLD
    # Hover lightens the fill.
    panel.dispatch_event(Event(type=EventType.MOUSE_MOVE, x=3, y=0))
    panel.render()
    assert backend.style_at(0, 0).bg == panel.theme.button_hover_bg


def test_focused_short_text_button_keeps_label_on_grid(backend):
    # A two-row focused text button must not draw a box-drawing frame on a grid
    # (its top/bottom borders would overwrite the single label row); it gets the
    # accent bracket markers instead, so the label stays visible.
    panel = Panel(backend)
    btn = Button("Apply")
    panel.add(btn, x=0, y=0, w=10, h=2)
    panel.render()
    snap = "\n".join(backend.snapshot())
    assert "Apply" in snap
    if not panel.backend.capabilities.supports("vector_shapes"):
        assert "┌" not in snap and "─" not in snap  # no box frame ate the label
        assert "[" in snap and "]" in snap          # bracket focus cue instead


def test_button_variants_use_accent_and_neutral_fills(backend):
    panel = Panel(backend)
    primary = Button("OK")                          # default variant
    secondary = Button("Cancel", variant="secondary")
    panel.add(primary, x=0, y=0, w=10, h=1)
    panel.add(secondary, x=0, y=2, w=10, h=1)
    panel.render()
    # Primary wears the accent fill; secondary wears the neutral fill, no accent.
    assert backend.style_at(0, 0).bg == panel.theme.button_bg
    assert backend.style_at(0, 2).bg == panel.theme.button_secondary_bg
    assert panel.theme.button_secondary_bg != panel.theme.button_bg


def test_button_rejects_unknown_variant():
    with pytest.raises(ValueError):
        Button("OK", variant="tertiary")


def test_button_fires_on_release_over_button(backend):
    fired = []
    panel = Panel(backend)
    btn = Button("OK", on_click=lambda: fired.append(True))
    panel.add(btn, x=0, y=0, w=10, h=1)
    panel.render()
    # Press does not fire; the release over the button does.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=2, y=0, button="left"))
    assert fired == []
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=2, y=0, button="left"))
    assert fired == [True]


def test_press_moves_focus_and_reports_handled(backend):
    # A press must report handled so the host re-renders immediately — otherwise
    # focus moves internally but the cue only repaints on the next event.
    panel = Panel(backend)
    first, second = Button("A"), Button("B")
    panel.add(first, x=0, y=0, w=6, h=1)
    panel.add(second, x=0, y=2, w=6, h=1)
    panel.render()
    assert panel.focused is first
    handled = panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=1, y=2, button="left"))
    assert panel.focused is second  # focus moved on press
    assert handled is True          # so the host re-renders the new focus cue


def test_button_press_cancelled_by_dragging_off(backend):
    fired = []
    panel = Panel(backend)
    btn = Button("OK", on_click=lambda: fired.append(True))
    panel.add(btn, x=0, y=0, w=10, h=1)
    panel.render()
    # Press, drag the pointer off the button, then release: no click fires.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=2, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=40, y=0, button="left"))
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=40, y=0, button="left"))
    assert fired == []


def test_button_pressed_cue_held_then_cleared(backend):
    from puikit.widgets.button import _darken
    panel = Panel(backend)
    btn = Button("OK")
    panel.add(btn, x=0, y=0, w=10, h=1)
    panel.render()
    base = backend.style_at(0, 0).bg
    # While pressed the fill darkens; the press anchor is captured.
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=2, y=0, button="left"))
    panel.render()
    assert backend.style_at(0, 0).bg == _darken(base)
    # Dragging off clears the cue (the press is cancelled), fill returns to base.
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=40, y=0, button="left"))
    panel.render()
    assert backend.style_at(0, 0).bg == base


def test_dropdown_outside_click_dismisses(backend):
    panel = Panel(backend)
    dd = DropDown(["Red", "Green"])
    panel.add(dd, x=0, y=0, w=22, h=1)
    panel.render()
    panel.dispatch_event(_key("down"))  # open
    assert dd.open is True
    panel.render()
    # A click well outside the popup's rows cancels it without changing value.
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=2, y=15, button="left"))
    assert dd.open is False
    assert dd.selected == 0
    assert panel._layers == []


# --- ScrollView --------------------------------------------------------------


def _scroller():
    cb1, cb2 = Checkbox("one"), Checkbox("two")
    items = [
        (Label("head"), 1),
        (cb1, 1),
        (cb2, 1),
        (Label("filler a"), 1),
        (Label("filler b"), 1),
        (Label("filler c"), 1),
        (Label("filler d"), 1),
    ]
    return ScrollView(items, gap=1), cb1, cb2


def test_scrollview_scrolls_and_clamps(backend):
    panel = Panel(backend)
    scroller, _, _ = _scroller()
    panel.add(scroller, x=0, y=0, w=20, h=5)
    panel.render()
    assert scroller.offset == 0.0
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-3))
    assert scroller.offset == 3.0
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=99))
    assert scroller.offset == 0.0  # clamped back to the top


def test_scrollview_tab_cycles_focus_with_wraparound(backend):
    panel = Panel(backend)
    scroller, cb1, cb2 = _scroller()
    panel.add(scroller, x=0, y=0, w=20, h=5)
    assert scroller._focused is cb1
    panel.dispatch_event(_key("tab"))
    assert scroller._focused is cb2
    panel.dispatch_event(_key("tab"))
    assert scroller._focused is cb1  # wrapped around
    panel.dispatch_event(_key("tab", modifiers=frozenset({"shift"})))
    assert scroller._focused is cb2  # shift+tab goes backward


def test_scrollview_mouse_click_routes_with_offset(backend):
    panel = Panel(backend)
    scroller, cb1, cb2 = _scroller()
    panel.add(scroller, x=0, y=0, w=20, h=5)
    panel.render()
    # cb1 sits at content y=2 (head row 0, gap row 1). Click it directly.
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=2, button="left"))
    assert cb1.checked is True
    # Scroll down by 2, then the same screen row 2 lands on a later widget.
    panel.dispatch_event(Event(type=EventType.MOUSE_SCROLL, x=1, y=1, scroll=-2))
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=2, button="left"))
    assert cb2.checked is True  # content y = 2 + offset(2) = 4 -> cb2


def test_scrollview_focused_child_shows_focus_cue(backend):
    panel = Panel(backend)
    scroller, cb1, cb2 = _scroller()
    panel.add(scroller, x=0, y=0, w=20, h=8)
    panel.render()
    # cb1 is the focused child of the focused ScrollView: its mark gets the
    # accent ring. cb1 is at content/screen y=2.
    assert backend.style_at(0, 2).bg == panel.theme.accent
    assert backend.style_at(0, 4).bg != panel.theme.accent  # cb2 not focused


@pytest.mark.parametrize(
    "make",
    [
        lambda: DropDown(["Red", "Green", "Blue"]),
        lambda: TextEdit("edit me"),
        lambda: ComboBox(["Alpha", "Beta"], text="Al"),
    ],
    ids=["dropdown", "textedit", "combobox"],
)
def test_single_row_control_focus_brackets_on_grid(backend, make):
    # On a grid the accent focus ring resolves to bold bracket markers in the
    # field's padding columns. (MemoryBackend renders the grid path under both
    # palettes; the real vector path returns early in draw_focus_brackets — see
    # test_vector_widgets.)
    panel = Panel(backend)
    spacer = Button("x")  # a second focusable widget to hold focus away
    control = make()
    panel.add(spacer, x=0, y=0, w=20, h=1)
    panel.add(control, x=0, y=1, w=24, h=1)
    panel.focus(control)
    panel.render()
    line = backend.snapshot()[1]
    cell = backend.style_at(0, 1)
    assert line.startswith("[") and line.rstrip().endswith("]")
    assert cell.fg == panel.theme.accent
    assert cell.attr & TextAttribute.BOLD
    # Blurred: no brackets.
    panel.focus(spacer)
    panel.render()
    assert not backend.snapshot()[1].startswith("[")


def test_the_blink_tick_retires_when_its_window_closes():
    """A closed window leaves its panel's focus where it was. A tick that only
    watched focus would run, and hold the field and its panel, for good."""
    backend = MemoryBackend(width=20, height=6, capabilities=PROFILE_GUI_DESKTOP)
    window = backend.create_window(20, 6)
    panel = Panel(backend, window=window)
    field = TextEdit("hi")
    panel.add(field, x=1, y=1, w=10, h=1)
    panel.render()
    assert field._focused_now is True and field._blink_tick() is True
    window.close()
    assert field._blink_tick() is False
    assert field._blinking is False


def test_caret_is_inked_against_its_field():
    # The caret is a fill, so auto-ink never reached it: a light theme text colour
    # vanished into a light field whose text had been darkened. Given the field's
    # fill, it is inked like the text -- and left alone where it already reads.
    from puikit import Item, Panel, VSplit
    from puikit.backends.memory_backend import MemoryBackend
    from puikit.capability import PROFILE_GUI_DESKTOP
    from puikit.color import LC_BODY, apca_lc
    from puikit.theme import derive_theme
    from puikit.widgets.base import Widget

    light_text, white_field, dark_field = (207, 230, 234), (250, 247, 242), (40, 59, 63)
    theme = derive_theme(background=(3, 22, 26), foreground=light_text, muted=(127, 166, 173),
                         accent=(40, 120, 136), surface=(238, 232, 224), selection=(190, 178, 164))

    class _Caret(Widget):
        def __init__(self, on):
            self.on = on

        def draw(self, ctx):
            ctx.draw_caret(0, 0, height=1.0, theme=ctx.panel.theme, on=self.on)

    class _VectorBackend(MemoryBackend):
        @property
        def capabilities(self):   # the caret is a vector shape; the grid backend hides them
            return PROFILE_GUI_DESKTOP

    def caret_color(on):
        backend = _VectorBackend(width=12, height=3, capabilities=PROFILE_GUI_DESKTOP)
        fills = []
        real = backend.fill_rect
        backend.fill_rect = lambda x, y, w, h, style=None, **kw: (fills.append(style), real(x, y, w, h, style, **kw))
        panel = Panel(backend, theme=theme)
        panel.set_layout(VSplit(Item(_Caret(on), hints={"surface": "content"})))
        panel.render()
        return [s.bg for s in fills if s is not None and s.bg not in (None, theme.surface_bg("content"))][-1]

    on_white = caret_color(white_field)
    assert abs(apca_lc(on_white, white_field)) >= LC_BODY - 0.5
    assert sum(on_white) < sum(light_text)
    assert caret_color(dark_field) == light_text


def test_textedit_placeholder_shows_only_while_empty(backend):
    # The placeholder is drawn in an empty field and is never part of the text;
    # typing (or composing) replaces it.
    panel = Panel(backend)
    field = TextEdit("", width=20, placeholder="Type here")
    panel.add(field, x=0, y=0, w=20, h=1)
    panel.render()
    row = backend.snapshot()[0]
    assert "Type here" in row
    col = "".join(row).index("Type here")
    assert backend.style_at(col, 0).attr & TextAttribute.DIM, "drawn dimmed"
    assert field.text == ""
    panel.dispatch_event(_key("x", char="x"))
    panel.render()
    assert "Type here" not in backend.snapshot()[0]
    assert field.text == "x"
    panel.dispatch_event(_key("backspace"))
    panel.dispatch_event(
        Event(type=EventType.IME_COMPOSITION, hints={"preedit": "に", "caret": 1})
    )
    panel.render()
    assert "Type here" not in backend.snapshot()[0]


def test_textedit_placeholder_clips_to_field(backend):
    panel = Panel(backend)
    field = TextEdit("", width=8, placeholder="A very long placeholder")
    panel.add(field, x=0, y=0, w=8, h=1)
    panel.render()
    assert "A very" in backend.snapshot()[0]
    assert "long" not in backend.snapshot()[0]
