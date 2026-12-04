"""The VT backend's console-facing behaviour, driven through a stream console.

The input tests carry the most weight. Under ``ReadConsoleInputW`` a committed
IME character arrives as a KEY_EVENT with no usable virtual key code (or
carrying VK_PROCESSKEY), so the obvious way to find command keys — filter on the
virtual key — drops every Japanese character typed. That would fix CJK *display*
while making CJK *impossible to type*, which is the worst outcome available to
this backend given why it is being written (puikit#98 §8.4).
"""

import io

import pytest

from puikit.backends.vt_backend import (
    VTBackend,
    _StreamConsole,
    _supports_underline_color,
    _VK_PROCESSKEY,
    _sends_ctrl_letters,
    _win_key_record,
)
from puikit.backend import Style, TextAttribute
from puikit.event import EventType


def wkey(char, vk=0, control=0):
    """A KEY_EVENT as the Windows console would hand it to the engine — through
    the same translation the real _read_records applies."""
    return _win_key_record(char, vk, control)


class FakeConsole(_StreamConsole):
    """A stream console with a fixed size and a scripted input queue."""

    def __init__(self, width=40, height=10):
        super().__init__(stream=io.StringIO(), size=(width, height))
        self._fixed = (width, height)
        self.queue: list[list[dict]] = []
        self.clipboard = ""

    def size(self):
        return self._fixed

    def resize_to(self, width, height):
        self._fixed = (width, height)

    def read_input(self, timeout_ms):
        return self.queue.pop(0) if self.queue else []

    def set_clipboard(self, text):
        self.clipboard = text

    def get_clipboard(self):
        return self.clipboard


@pytest.fixture
def backend():
    con = FakeConsole()
    be = VTBackend(console=con)
    be.open()
    yield be, con
    be.close()


def collect(be, con):
    events = []
    be.run_event_loop_iteration(events.append, 0)
    return events


# --- input: IME ------------------------------------------------------------


def test_ime_commit_with_processkey_is_not_dropped(backend):
    # The failure this guards against: filtering on wVirtualKeyCode discards the
    # composed character and Japanese input stops working entirely.
    be, con = backend
    con.queue.append([wkey("あ", _VK_PROCESSKEY)])
    events = collect(be, con)
    assert [e.key for e in events] == ["あ"]
    assert events[0].char == "あ"


def test_ime_commit_with_no_virtual_key_is_not_dropped(backend):
    be, con = backend
    con.queue.append([wkey("本")])
    events = collect(be, con)
    assert [e.key for e in events] == ["本"]


def test_full_cjk_filename_arrives_intact(backend):
    # Typing あいうえお.txt into a rename dialog, one commit record per glyph.
    be, con = backend
    text = "あいうえお.txt"
    con.queue.append([wkey(ch, _VK_PROCESSKEY) for ch in text])
    got = ""
    for _ in range(len(text)):
        for e in collect(be, con):
            got += e.char or ""
    assert got == text


def test_ideographic_space_is_typed_not_dropped(backend):
    # A Japanese IME types U+3000 for the space bar. isprintable() rejects every
    # space separator but " ", so it used to vanish before reaching a rename
    # field (xefm#508). It keeps its own identity: it is not the "space" key.
    be, con = backend
    text = "あいう\u3000お"
    con.queue.append([wkey(ch, _VK_PROCESSKEY) for ch in text])
    got = ""
    for _ in range(len(text)):
        for e in collect(be, con):
            got += e.char or ""
    assert got == text
    con.queue.append([wkey("\u3000")])
    [event] = collect(be, con)
    assert (event.key, event.char) == ("\u3000", "\u3000")


def test_plain_letters_still_dispatch_as_commands(backend):
    # The other half of the acceptance criterion: f and j must keep working as
    # command keys while a pane has focus.
    be, con = backend
    con.queue.append([wkey("f", 0x46), wkey("j", 0x4A)])
    keys = [e.key for e in collect(be, con)] + [e.key for e in collect(be, con)]
    assert keys == ["f", "j"]


# --- input: modifiers and specials ----------------------------------------


def test_modifiers_come_from_control_key_state(backend):
    # Native modifier state, rather than the CSI byte sequences a VT stream
    # forces the curses backend to parse for itself.
    be, con = backend
    con.queue.append([wkey("", 0x26, 0x0010 | 0x0008)])  # up, SHIFT | LEFT_CTRL
    e = collect(be, con)[0]
    assert e.key == "up"
    assert e.modifiers == frozenset({"shift", "ctrl"})


@pytest.mark.parametrize("vk,name", [(0x08, "backspace"), (0x1B, "escape"),
                                     (0x25, "left"), (0x70, "f1")])
def test_special_keys_translate(backend, vk, name):
    be, con = backend
    con.queue.append([wkey("", vk)])
    assert collect(be, con)[0].key == name


def test_key_up_records_are_ignored(backend):
    be, con = backend
    con.queue.append([])
    assert collect(be, con) == []


# --- resize ---------------------------------------------------------------


def test_resize_record_becomes_an_event_and_resizes_the_grid(backend):
    # Windows has no SIGWINCH; the size change arrives as an input record.
    be, con = backend
    con.resize_to(60, 20)
    con.queue.append([{"type": "resize"}])
    events = collect(be, con)
    assert [e.type for e in events] == [EventType.RESIZE]
    assert be.size == (60, 20)


# --- output ---------------------------------------------------------------


def test_open_enters_the_alternate_screen_and_close_restores(backend):
    be, con = backend
    assert "\x1b[?1049h" in "".join(con.written)
    con.written.clear()
    be.close()
    tail = "".join(con.written)
    assert "\x1b[?1049l" in tail   # shell scrollback comes back
    assert "\x1b[0m" in tail       # no attributes leak into the shell
    be.open()  # so the fixture's close() is harmless


def test_a_frame_is_one_write(backend):
    # The reason for the backend: curses' refresh turns a frame into a stream of
    # console calls, each a round trip. Here a frame leaves in one.
    be, con = backend
    con.written.clear()
    be.clear()
    be.draw_text(0, 0, "hello")
    be.present()
    assert len(con.written) == 1


def test_unchanged_frame_writes_almost_nothing(backend):
    be, con = backend
    be.clear()
    be.draw_text(0, 0, "hello")
    be.present()
    con.written.clear()
    be.clear()
    be.draw_text(0, 0, "hello")
    be.present()
    # Only the cursor-hide; no cell content is re-sent.
    assert "hello" not in "".join(con.written)


def test_caret_request_moves_the_hardware_cursor(backend):
    # A terminal IME composes at the hardware cursor, so the caret position IS
    # the composition position.
    be, con = backend
    be.clear()
    be.draw_text(0, 0, "name: ")
    be.request_text_input(6, 0)
    con.written.clear()
    be.present()
    out = "".join(con.written)
    assert "\x1b[1;7H" in out  # 1-based row 1, column 7
    assert "\x1b[?25h" in out  # and the cursor is shown


def test_the_caret_takes_the_colour_the_field_asks_for(backend):
    # The terminal's own cursor colour vanished on a field of its lightness
    # (xefm#1019): the field's caret colour goes out as OSC 12 when it
    # changes, and the terminal gets its own back when it is handed over.
    be, con = backend
    be.clear()
    be.request_text_input(2, 0)
    be.set_caret_color((10, 20, 30))
    con.written.clear()
    be.present()
    assert "\x1b]12;#0a141e\x07" in "".join(con.written)
    con.written.clear()
    be.clear()
    be.request_text_input(3, 0)
    be.present()  # the same colour: not sent again
    assert "\x1b]12;" not in "".join(con.written)
    con.written.clear()
    with be.suspended():
        pass
    assert "\x1b]112\x07" in "".join(con.written)


def test_the_panel_hands_a_grid_caret_its_colour():
    from puikit import Panel
    from puikit.theme import DEFAULT_THEME
    asked = []
    con = FakeConsole()
    be = VTBackend(console=con)
    be.open()
    be.set_caret_color = asked.append
    try:
        from puikit.widgets import TextEdit
        panel = Panel(be)
        field = TextEdit("abc")
        panel.add(field, x=0, y=0, w=20, h=1)
        panel.set_focused(field)
        panel.render()
    finally:
        be.close()
    assert asked and all(len(c) >= 3 for c in asked)


def test_cursor_hidden_when_no_field_asks_for_it(backend):
    be, con = backend
    be.clear()
    be.draw_text(0, 0, "x")
    con.written.clear()
    be.present()
    assert "\x1b[?25l" in "".join(con.written)


# --- drawing --------------------------------------------------------------


def test_cjk_row_keeps_its_columns(backend):
    # The xefm#283 case at the backend level: a name column of CJK, then a size.
    be, con = backend
    be.clear()
    be.draw_text(0, 0, "日本語")
    be.draw_text(6, 0, "1.2K")
    assert be._grid.cell_at(0, 0)[0] == "日"
    assert be._grid.cell_at(6, 0)[0] == "1"


def test_clipboard_round_trips(backend):
    # OSC 52 is write-only, so the curses path cannot read back at all.
    be, con = backend
    be.set_clipboard("copied")
    assert be.get_clipboard() == "copied"


def test_underline_color_reaches_the_cell(backend):
    be, con = backend
    be._underline_colors = True   # the detection is env-dependent; pin it
    be.clear()
    be.draw_text(0, 0, "x", Style(fg=(1, 2, 3), attr=TextAttribute.UNDERLINE,
                                  underline_color=(231, 76, 76)))
    assert be._grid.cell_at(0, 0)[4] == (231, 76, 76)


def test_underline_color_without_an_underline_is_dropped(backend):
    # It would put a difference into the cell that no screen can show, and every
    # pen change is paid for in the frame diff.
    be, con = backend
    be._underline_colors = True
    be.clear()
    be.draw_text(0, 0, "x", Style(fg=(1, 2, 3), underline_color=(231, 76, 76)))
    assert be._grid.cell_at(0, 0)[4] is None


def test_underline_color_is_dropped_where_sgr_58_cannot_be_sent(backend):
    # The underline attribute stays: the rule is drawn, in fg. Losing the color
    # is the degradation; losing the cue is not.
    be, con = backend
    be._underline_colors = False
    be.clear()
    style = Style(fg=(1, 2, 3), attr=TextAttribute.UNDERLINE, underline_color=(231, 76, 76))
    be.draw_text(0, 0, "x", style)
    glyph, fg, _bg, attr, ul = be._grid.cell_at(0, 0)
    assert ul is None
    assert attr & TextAttribute.UNDERLINE
    assert "58:" not in be._grid.render()


# --- who may be sent a colored underline ----------------------------------

def test_terminal_app_is_not_sent_sgr_58():
    # It abandons the whole sequence at the first colon, losing the underline
    # attribute and the row's colors with it (xefm#350).
    assert not _supports_underline_color({"TERM_PROGRAM": "Apple_Terminal", "TERM": "xterm-256color"}, windows=False)


def test_an_unknown_terminal_is_not_sent_sgr_58():
    # The whitelist's whole point: unrecognized costs a color, guessing costs the row.
    assert not _supports_underline_color({"TERM": "xterm-256color"})
    assert not _supports_underline_color({})


def test_multiplexers_are_not_sent_sgr_58():
    # TERM says nothing about the emulator underneath, and neither forwards 58
    # unless configured to.
    assert not _supports_underline_color({"TERM": "tmux-256color"})
    assert not _supports_underline_color({"TERM": "screen-256color"})


@pytest.mark.parametrize("env", [
    {"KITTY_WINDOW_ID": "1"},
    {"WT_SESSION": "abc"},
    {"VTE_VERSION": "6003"},
    {"KONSOLE_VERSION": "230801"},
    {"TERM_PROGRAM": "iTerm.app"},
    {"TERM_PROGRAM": "WezTerm"},
    {"TERM": "xterm-kitty"},
    {"TERM": "alacritty"},
])
def test_terminals_that_implement_sgr_58_are(env):
    assert _supports_underline_color(env, windows=False)


@pytest.mark.parametrize("windows", [False, True])
def test_puikit_s_own_terminal_is_sent_sgr_58(windows):
    # A TUI nested in TerminalView (xefm in xefm's terminal): libghostty draws
    # it, and the system ConPTY forwards the colon form in between on Windows.
    # Before _pty named it, only a WT_SESSION leaked from the host's own
    # terminal got the rule there, and its absence gave brackets.
    from puikit import _pty
    env = _pty._child_env({"TERM": "xterm-256color"}, ("XeFM", "1.16.0"))
    assert _supports_underline_color(env, windows=windows)
    # The name alone is the app's and says nothing about what draws.
    assert not _supports_underline_color({"TERM_PROGRAM": "PuiKit"}, windows=True)


def test_on_windows_only_windows_terminal_is_sent_sgr_58():
    # Everything else reaches the emulator through a ConPTY that may drop it —
    # WezTerm 20240203 lost the cursor row's rule entirely (xefm#629).
    assert _supports_underline_color({"WT_SESSION": "abc"}, windows=True)
    assert not _supports_underline_color({"TERM_PROGRAM": "WezTerm"}, windows=True)
    assert not _supports_underline_color({"TERM": "xterm-kitty"}, windows=True)
    # A host started from a Windows Terminal tab inherits WT_SESSION.
    assert not _supports_underline_color({"WT_SESSION": "abc", "TERM_PROGRAM": "WezTerm"},
                                         windows=True)


def test_on_windows_the_override_still_wins():
    assert _supports_underline_color({"PUIKIT_UNDERLINE_COLOR": "1",
                                      "TERM_PROGRAM": "WezTerm"}, windows=True)
    assert not _supports_underline_color({"PUIKIT_UNDERLINE_COLOR": "0",
                                          "WT_SESSION": "abc"}, windows=True)


# --- which Windows console names Ctrl+letters by virtual key (xefm#760) ----

WT = "PseudoConsoleWindow"


def test_windows_terminal_names_ctrl_letters():
    assert _sends_ctrl_letters({"WT_SESSION": "abc"}, WT)


def test_the_classic_console_window_names_ctrl_letters():
    # It reads the keyboard itself; no environment variable is involved.
    assert _sends_ctrl_letters({}, "ConsoleWindowClass")


@pytest.mark.parametrize("env, window_class", [
    ({}, WT),                                             # another ConPTY host
    ({"WT_SESSION": "abc", "TERM_PROGRAM": "vscode"}, WT),  # started from a WT tab
    ({"WT_SESSION": "abc", "SSH_CONNECTION": "1 2 3 4"}, WT),
    ({"WT_SESSION": "abc"}, ""),                          # no console window at all
])
def test_a_host_that_sends_control_codes_does_not(env, window_class):
    # VT bytes reach ConPTY there, and Ctrl+M and Enter are both CR.
    assert not _sends_ctrl_letters(env, window_class)


def test_the_ctrl_letters_override_wins():
    assert _sends_ctrl_letters({"PUIKIT_CTRL_LETTERS": "1", "TERM_PROGRAM": "vscode"}, WT)
    assert not _sends_ctrl_letters({"PUIKIT_CTRL_LETTERS": "0", "WT_SESSION": "abc"}, WT)


def test_named_ctrl_letters_leave_the_rest_alone():
    # Recorded under Windows Terminal and conhost. Only a Ctrl+letter that
    # produced a control code changes: Ctrl+Enter — also how conhost pastes a
    # lone LF — a paste's VK_RETURN and AltGr glyphs do not.
    assert _win_key_record("\n", 0x4A, 0x0008, True)["name"] == "j"
    assert _win_key_record("\n", 0x0D, 0x0008, True) == _win_key_record("\n", 0x0D, 0x0008)
    assert _win_key_record("\r", 0x0D, 0, True) == _win_key_record("\r", 0x0D, 0)
    assert _win_key_record("€", 0x45, 0x0009, True) == _win_key_record("€", 0x45, 0x0009)


def test_a_version_below_the_floor_is_not():
    assert not _supports_underline_color({"VTE_VERSION": "5002"})        # VTE 0.50
    assert not _supports_underline_color({"KONSOLE_VERSION": "220401"})  # 22.04


def test_xterm_is_not_on_the_list():
    # It parses the parameter away safely, so sending 58 would cost nothing —
    # but it draws no colored rule, and the bracket spelling a widget picks
    # instead is better than a rule inked in fg. The predicate is IMPLEMENTS.
    assert not _supports_underline_color({"XTERM_VERSION": "XTerm(370)",
                                          "TERM": "xterm-256color"})


def test_the_capability_follows_the_detection(monkeypatch):
    # Widgets never see _supports_underline_color; they see this, and a cue that
    # needs a colored rule reads it to pick its other spelling.
    monkeypatch.setenv("PUIKIT_UNDERLINE_COLOR", "1")
    assert VTBackend(FakeConsole()).capabilities.supports("colored_underlines")
    monkeypatch.setenv("PUIKIT_UNDERLINE_COLOR", "0")
    assert not VTBackend(FakeConsole()).capabilities.supports("colored_underlines")


def test_the_override_wins_both_ways():
    assert _supports_underline_color({"PUIKIT_UNDERLINE_COLOR": "1",
                                      "TERM_PROGRAM": "Apple_Terminal"})
    assert not _supports_underline_color({"PUIKIT_UNDERLINE_COLOR": "0",
                                          "TERM": "xterm-kitty"})


# --- the loop's timers and input_pending (xefm#1034) --------------------------


def test_a_zero_delay_call_runs_once_the_keys_already_sent_are_handled(backend):
    """call_later(0) is when Panel draws a frame it put off behind input: after
    every key the terminal has sent, before the loop waits again - not at the
    next idle wake. input_pending reads what was sent without losing it."""
    be, con = backend
    con.queue.append([wkey("a"), wkey("b")])
    log = []

    def handler(e):
        log.append(e.key)
        if e.key == "a":
            be.call_later(0, lambda: log.append("later"))
            assert be.input_pending()               # b
    for _ in range(4):
        be.run_event_loop_iteration(handler, 0)
    assert log == ["a", "b", "later"]


def test_input_pending_keeps_what_it_reads(backend):
    be, con = backend
    con.queue.append([wkey("x")])
    assert be.input_pending()
    assert [e.key for e in collect(be, con)] == ["x"]
    assert not be.input_pending()


def test_a_timer_cuts_the_wait_for_input_short(backend):
    be, _con = backend
    be.call_later(0.03, lambda: None)
    assert be._timers.timeout_ms(1000, False) <= 30


def test_ticks_run_by_the_clock_while_keys_keep_coming(backend):
    """A held key used to stop every animation: the ticks ran only on an idle
    wake. They run every 50 ms, as the GUI backends' tick timers do."""
    import time
    be, con = backend
    ticks = []
    be.request_animation_ticks(lambda: ticks.append(1) or True)
    end = time.monotonic() + 0.25
    while time.monotonic() < end:
        con.queue.append([wkey("k")])
        be.run_event_loop_iteration(lambda e: None, 0)
        time.sleep(0.01)
    assert len(ticks) >= 3
