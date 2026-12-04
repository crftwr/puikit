"""Curses input translation: get_wch() returns str chars and int key codes.

These exercise the pure translation logic without opening a real terminal
(constructing CursesBackend does not touch curses).
"""

import pytest

curses = pytest.importorskip("curses")  # missing on Windows

from puikit.backends import curses_backend  # noqa: E402
from puikit.backends.curses_backend import (  # noqa: E402
    CursesBackend,
    _csi_modifiers,
    _escape_complete,
    _extended_key_event,
    _meta_char_event,
    _parse_csi_key,
)
from puikit.event import EventType


def test_translate_char_multibyte_is_character_event():
    be = CursesBackend()
    ev = be._translate_char("あ")  # committed CJK character from get_wch()
    assert ev.type is EventType.KEY
    assert ev.key == "あ"
    assert ev.char == "あ"


def test_translate_char_ascii():
    be = CursesBackend()
    ev = be._translate_char("a")
    assert ev.key == "a" and ev.char == "a"


def test_translate_char_space_separators_are_character_events():
    # U+3000 (the IME's full-width space) and U+00A0 fail isprintable() but are
    # text (xefm#508). An int from get_wch below 256 takes the same gate;
    # anything above is a keycode, so U+3000 only ever arrives as a str.
    be = CursesBackend()
    for ch in ("\u3000", "\u00a0"):
        ev = be._translate_char(ch)
        assert (ev.key, ev.char) == (ch, ch)
    assert be._translate(0xA0).char == "\u00a0"


def test_translate_char_control_keys():
    be = CursesBackend()
    assert be._translate_char("\t").key == "tab"
    assert be._translate_char("\r").key == "enter"
    assert be._translate_char("\x1b").key == "escape"
    assert be._translate_char("\x7f").key == "backspace"
    # Control chars carry no printable char payload.
    assert be._translate_char("\t").char is None


def test_translate_str_dispatches_to_char_path():
    be = CursesBackend()
    ev = be._translate("漢")
    assert ev.type is EventType.KEY and ev.char == "漢"


def test_ctrl_letter_becomes_ctrl_modified_key():
    # Ctrl+A/C/X/V arrive as bytes 0x01/0x03/0x18/0x16; they drive the same
    # selection/clipboard shortcuts the GUI gets from Cmd.
    be = CursesBackend()
    for byte, letter in [("\x01", "a"), ("\x03", "c"), ("\x18", "x"), ("\x16", "v")]:
        ev = be._translate_char(byte)
        assert ev.type is EventType.KEY
        assert ev.key == letter
        assert "ctrl" in ev.modifiers
        assert ev.char is None  # a command chord, not text


def test_ctrl_space_becomes_a_ctrl_modified_space():
    # Ctrl+Space arrives as the NUL byte, one below the Ctrl+letter run; it is
    # the only chord on a printable a terminal can encode (Shift+Space arrives
    # as a plain space), so it must not be dropped.
    be = CursesBackend()
    ev = be._translate_char("\x00")
    assert ev.type is EventType.KEY
    assert ev.key == "space"
    assert ev.modifiers == frozenset({"ctrl"})


def test_ctrl_letter_does_not_shadow_named_control_keys():
    # Ctrl+I/J/M/H/[ collide with tab/enter/backspace/escape; the named key wins.
    be = CursesBackend()
    assert be._translate_char("\t").key == "tab"
    assert be._translate_char("\r").key == "enter"
    assert be._translate_char("\x08").key == "backspace"
    assert be._translate_char("\x1b").key == "escape"


# --- modified function-key (word-editing) decoding ------------------------------


def test_csi_modifiers_decode_xterm_parameter():
    # mod = 1 + bitmask(Shift=1, Alt=2, Ctrl=4): 5 -> Ctrl, 3 -> Alt, 6 -> Shift+Ctrl.
    assert _csi_modifiers(1) == frozenset()
    assert _csi_modifiers(5) == frozenset({"ctrl"})
    assert _csi_modifiers(3) == frozenset({"alt"})
    assert _csi_modifiers(2) == frozenset({"shift"})
    assert _csi_modifiers(6) == frozenset({"shift", "ctrl"})


def test_parse_csi_key_modified_arrows_and_delete():
    # xterm: CSI 1 ; <mod> <final> for arrows, CSI <n> ; <mod> ~ for delete etc.
    ev = _parse_csi_key("[1;5D")  # Ctrl+Left
    assert ev.key == "left" and ev.modifiers == frozenset({"ctrl"})
    ev = _parse_csi_key("[1;3C")  # Alt+Right
    assert ev.key == "right" and ev.modifiers == frozenset({"alt"})
    ev = _parse_csi_key("[3;5~")  # Ctrl+Delete
    assert ev.key == "delete" and ev.modifiers == frozenset({"ctrl"})
    ev = _parse_csi_key("[1;6D")  # Shift+Ctrl+Left
    assert ev.key == "left" and ev.modifiers == frozenset({"shift", "ctrl"})


def test_parse_csi_key_unmodified_ss3_and_csi():
    assert _parse_csi_key("OC").key == "right"       # SS3 arrow, app-cursor mode
    assert _parse_csi_key("[C") == _parse_csi_key("[C")
    assert _parse_csi_key("[C").modifiers == frozenset()
    assert _parse_csi_key("[999X") is None           # not a key we recognize


def test_meta_char_event_readline_word_keys():
    # Alt+b / Alt+f move by word, Alt+d deletes forward, Alt+Backspace deletes back.
    assert _meta_char_event("b") == _meta_char_event("b")
    assert _meta_char_event("b").key == "left" and "alt" in _meta_char_event("b").modifiers
    assert _meta_char_event("f").key == "right"
    assert _meta_char_event("d").key == "delete"
    assert _meta_char_event("\x7f").key == "backspace"
    assert _meta_char_event("\x08").key == "backspace"
    assert _meta_char_event("z") is None  # not a word-editing chord


def test_extended_key_event_ncurses_capnames():
    # ncurses pre-assembles Ctrl+Left etc. into an extended key whose capability
    # name (kLFT5) carries the base and the xterm modifier digit.
    ev = _extended_key_event("kLFT5")
    assert ev.key == "left" and ev.modifiers == frozenset({"ctrl"})
    ev = _extended_key_event("kDC3")   # Alt+Delete
    assert ev.key == "delete" and ev.modifiers == frozenset({"alt"})
    ev = _extended_key_event("kRIT")   # no trailing digit -> unmodified
    assert ev.key == "right" and ev.modifiers == frozenset()
    assert _extended_key_event("kSOMETHING") is None


def test_escape_complete_recognizes_sequence_kinds():
    assert not _escape_complete("")        # a bare ESC never completes
    assert not _escape_complete("[")       # CSI still gathering
    assert not _escape_complete("[1;5")    # ...still no final byte
    assert _escape_complete("[1;5D")       # final byte 'D'
    assert _escape_complete("[<0;5;3M")    # SGR mouse ends at 'M'
    assert not _escape_complete("O")       # SS3 needs its final char
    assert _escape_complete("OC")
    assert _escape_complete("b")           # ESC + single meta char


def _drive_key(chars):
    """Feed an ESC-prefixed char stream through one event-loop pass and return
    the single KEY event it produces (mirrors the mouse tests' _FakeStdscr)."""
    be = CursesBackend()
    be._stdscr = _FakeStdscr(chars)
    events = []
    be.run_event_loop_iteration(events.append, timeout_ms=0)
    return events


def test_terminal_ctrl_left_decodes_to_word_move():
    events = _drive_key(["\x1b"] + list("[1;5D"))
    assert len(events) == 1
    assert events[0].type is EventType.KEY
    assert events[0].key == "left" and events[0].modifiers == frozenset({"ctrl"})


def test_terminal_alt_backspace_decodes_to_word_delete():
    events = _drive_key(["\x1b", "\x7f"])
    assert len(events) == 1
    assert events[0].key == "backspace" and events[0].modifiers == frozenset({"alt"})


def test_terminal_bare_escape_is_still_the_escape_key():
    events = _drive_key(["\x1b"])  # nothing follows: a real Escape press
    assert len(events) == 1
    assert events[0].key == "escape"


def test_horizontal_wheel_is_not_a_vertical_scroll():
    # 66 / 67 used to arrive as scroll=-1 both ways (xefm#657).
    be = CursesBackend()
    be._stdscr = _FakeStdscr(_sgr("[<67;2;2M") + _sgr("[<67;2;2M") + _sgr("[<65;2;2M"))
    events = []
    for _ in range(3):
        be.run_event_loop_iteration(events.append, timeout_ms=0)
    # A run sums on its own axis and ends where the axis changes.
    assert [(e.scroll, e.hints.get("scroll_units_x")) for e in events] == [
        (0, -2.0), (-1, None)]
    be._stdscr = _FakeStdscr(_sgr("[<66;2;2M"))
    be.run_event_loop_iteration(events.append, timeout_ms=0)
    assert (events[-1].scroll, events[-1].hints["scroll_units_x"]) == (0, 1.0)


def test_terminal_escape_right_before_a_mouse_report_keeps_the_report():
    # ESC ESC [<65;2;2M: the second ESC opens the wheel report, which must not
    # be typed into the app (xefm#656).
    be = CursesBackend()
    be._stdscr = _FakeStdscr(["\x1b", "\x1b"] + list("[<65;2;2M"))
    events = []
    be.run_event_loop_iteration(events.append, timeout_ms=0)
    be.run_event_loop_iteration(events.append, timeout_ms=0)
    assert [e.type for e in events] == [EventType.KEY, EventType.MOUSE_SCROLL]
    assert events[0].key == "escape" and events[1].scroll == -1


def test_sgr_modifiers_decode_shift():
    be = CursesBackend()
    assert "shift" in be._sgr_modifiers(0x04)
    assert "ctrl" in be._sgr_modifiers(0x10)
    assert be._sgr_modifiers(0x00) == frozenset()


def test_sgr_mouse_press_drag_release_emits_drag():
    # The sequences VS Code's terminal actually sends: ESC[<b;x;y M/m. A left
    # press (b=0) arms drag tracking; a held-button motion (b=32) becomes a
    # MOUSE_DRAG; the lowercase 'm' release disarms it. Coords are 1-based.
    be = CursesBackend()
    # A left press is reported as MOUSE_DOWN (the Panel pairs it with the
    # release); a held-button motion becomes MOUSE_DRAG; the release is MOUSE_UP.
    press = be._parse_sgr_mouse("[<0;5;3M")
    assert press.type is EventType.MOUSE_DOWN and (press.x, press.y) == (4, 2)
    drag = be._parse_sgr_mouse("[<32;8;3M")
    assert drag.type is EventType.MOUSE_DRAG and (drag.x, drag.y) == (7, 2)
    release = be._parse_sgr_mouse("[<0;8;3m")
    assert release.type is EventType.MOUSE_UP and (release.x, release.y) == (7, 2)
    # A stray motion after release (button no longer held) is ignored.
    assert be._parse_sgr_mouse("[<32;9;3M") is None


def test_sgr_mouse_shift_click_and_wheel():
    be = CursesBackend()
    shifted = be._parse_sgr_mouse("[<4;2;2M")  # b=4 -> shift + left press
    assert shifted.type is EventType.MOUSE_DOWN and "shift" in shifted.modifiers
    up = be._parse_sgr_mouse("[<64;2;2M")      # wheel up
    down = be._parse_sgr_mouse("[<65;2;2M")    # wheel down
    assert up.type is EventType.MOUSE_SCROLL and up.scroll == 1
    assert down.type is EventType.MOUSE_SCROLL and down.scroll == -1


def _capture_raw(be):
    """Redirect the backend's real-terminal output to a buffer. The backend
    writes escapes to _raw_out (sys.__stdout__), not sys.stdout, so a plain
    capsys/capfd would miss them — inject a StringIO instead."""
    import io

    buffer = io.StringIO()
    be._raw_out = buffer
    return buffer


def test_set_clipboard_emits_osc52(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    be = CursesBackend()
    out = _capture_raw(be)
    be.set_clipboard("hi")
    # OSC 52 to selection "c" with base64("hi") == "aGk=", BEL-terminated.
    assert out.getvalue() == "\x1b]52;c;aGk=\x07"
    assert be.get_clipboard() == "hi"  # process-local buffer kept for paste


def test_set_clipboard_wraps_for_tmux(monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,123,0")
    be = CursesBackend()
    out = _capture_raw(be)
    be.set_clipboard("hi")
    text = out.getvalue()
    assert text.startswith("\x1bPtmux;") and text.endswith("\x1b\\")
    assert "aGk=" in text


def test_pointer_shape_capability_is_opt_in():
    # A terminal cannot reliably honor OSC 22 and the support is unprobeable, so
    # the capability is off unless the backend is constructed with it.
    assert CursesBackend().capabilities.supports("pointer_shape") is False
    assert CursesBackend(pointer_shape=True).capabilities.supports("pointer_shape") is True


def test_set_pointer_shape_emits_osc22_only_on_change():
    be = CursesBackend(pointer_shape=True)
    out = _capture_raw(be)
    be.set_pointer_shape("text")
    be.set_pointer_shape("text")  # unchanged: no second emit
    be.set_pointer_shape(None)    # reset to default arrow
    assert out.getvalue() == "\x1b]22;text\x07\x1b]22;\x07"


def test_set_pointer_shape_noop_when_disabled():
    be = CursesBackend()  # capability off
    out = _capture_raw(be)
    be.set_pointer_shape("text")
    assert out.getvalue() == ""


def test_bare_motion_is_mouse_move_only_under_all_motion_tracking():
    # Mode 1002 (default) never reports button-less motion, so a stray is ignored.
    assert CursesBackend()._parse_sgr_mouse("[<32;9;3M") is None
    # Mode 1003 (with pointer shapes) reports hover as MOUSE_MOVE.
    ev = CursesBackend(pointer_shape=True)._parse_sgr_mouse("[<32;9;3M")
    assert ev.type is EventType.MOUSE_MOVE and (ev.x, ev.y) == (8, 2)


# --- dead-terminal (EOF busy-spin) detection ------------------------------------


def test_idle_wake_that_blocked_does_not_arm_quit():
    # A live but idle terminal: get_wch() blocked ~the full timeout before
    # returning "no input". No streak accumulates and the loop keeps running.
    be = CursesBackend()
    for _ in range(CursesBackend._DEAD_TERMINAL_WAKE_STREAK * 2):
        be._note_idle_wake(timeout_ms=50, elapsed_s=0.050)
    assert be._empty_wake_streak == 0
    assert be._quit_requested is False


def test_instant_idle_wakes_arm_quit_after_streak():
    # A dead terminal: timeout(50) returns instantly with no input, over and
    # over. Once the streak crosses the threshold the backend requests quit so
    # the caller's loop exits instead of busy-spinning a CPU core.
    be = CursesBackend()
    for _ in range(CursesBackend._DEAD_TERMINAL_WAKE_STREAK - 1):
        be._note_idle_wake(timeout_ms=50, elapsed_s=0.0)
    assert be._quit_requested is False  # not yet
    be._note_idle_wake(timeout_ms=50, elapsed_s=0.0)
    assert be._quit_requested is True


def test_a_real_blocked_wake_resets_the_streak():
    # A single genuine idle wake (blocked ~timeout) breaks a run of instant
    # wakes, so transient instant returns never accumulate to a false positive.
    be = CursesBackend()
    for _ in range(CursesBackend._DEAD_TERMINAL_WAKE_STREAK - 1):
        be._note_idle_wake(timeout_ms=50, elapsed_s=0.0)
    be._note_idle_wake(timeout_ms=50, elapsed_s=0.050)  # really blocked
    assert be._empty_wake_streak == 0
    for _ in range(CursesBackend._DEAD_TERMINAL_WAKE_STREAK - 1):
        be._note_idle_wake(timeout_ms=50, elapsed_s=0.0)
    assert be._quit_requested is False


def test_nonblocking_poll_instant_returns_are_not_eof():
    # timeout_ms == 0 is a non-blocking poll; an instant empty read is normal
    # (e.g. escape-sequence collection) and must never be read as a dead terminal.
    be = CursesBackend()
    for _ in range(CursesBackend._DEAD_TERMINAL_WAKE_STREAK * 2):
        be._note_idle_wake(timeout_ms=0, elapsed_s=0.0)
    assert be._empty_wake_streak == 0
    assert be._quit_requested is False


# --- mouse-wheel scroll coalescing ---------------------------------------------


class _FakeStdscr:
    """A stdscr whose get_wch() replays a scripted list of chars, one per call,
    raising curses.error (as a real timeout does) once the script is exhausted.
    Lets the event-loop iteration run against buffered input without a terminal."""

    def __init__(self, chars):
        self._chars = list(chars)

    def timeout(self, ms):
        pass

    def get_wch(self):
        if not self._chars:
            raise curses.error("no input")
        return self._chars.pop(0)


def _sgr(seq):
    """Expand an SGR mouse report body (e.g. "[<64;2;2M") into the ESC-prefixed
    char stream get_wch() would deliver it as."""
    return ["\x1b"] + list(seq)


_WHEEL_UP = "[<64;2;2M"
_WHEEL_DOWN = "[<65;2;2M"


def _drain(be):
    events = []
    while be.run_event_loop_iteration(events.append, timeout_ms=0):
        if not be._stdscr._chars and be._pending_event is None:
            break
    return events


def test_scroll_burst_coalesces_into_one_event():
    # Three wheel-up notches already buffered collapse to a single MOUSE_SCROLL
    # carrying the summed delta, so the app repaints once for the whole burst.
    be = CursesBackend()
    be._stdscr = _FakeStdscr(_sgr(_WHEEL_UP) + _sgr(_WHEEL_UP) + _sgr(_WHEEL_UP))
    events = _drain(be)
    scrolls = [e for e in events if e.type is EventType.MOUSE_SCROLL]
    assert len(scrolls) == 1
    assert scrolls[0].scroll == 3


def test_scroll_burst_nets_opposite_directions():
    # Up + up + down sums to the net displacement rather than three frames.
    be = CursesBackend()
    be._stdscr = _FakeStdscr(_sgr(_WHEEL_UP) + _sgr(_WHEEL_UP) + _sgr(_WHEEL_DOWN))
    scrolls = [e for e in _drain(be) if e.type is EventType.MOUSE_SCROLL]
    assert len(scrolls) == 1
    assert scrolls[0].scroll == 1


def test_scroll_coalesce_defers_trailing_key():
    # A key typed right after a scroll burst ends the run: the burst is delivered
    # coalesced and the key survives, in order, on the next iteration.
    be = CursesBackend()
    be._stdscr = _FakeStdscr(_sgr(_WHEEL_UP) + _sgr(_WHEEL_UP) + ["a"])
    events = _drain(be)
    assert len(events) == 2
    assert events[0].type is EventType.MOUSE_SCROLL and events[0].scroll == 2
    assert events[1].type is EventType.KEY and events[1].key == "a"


def test_scroll_coalesce_stops_at_different_modifiers():
    # Shift+wheel (horizontal intent) must not merge into a plain vertical burst;
    # it ends the run and is delivered separately.
    shift_up = "[<68;2;2M"  # 64 wheel | 4 shift
    be = CursesBackend()
    be._stdscr = _FakeStdscr(_sgr(_WHEEL_UP) + _sgr(shift_up))
    events = _drain(be)
    scrolls = [e for e in events if e.type is EventType.MOUSE_SCROLL]
    assert len(scrolls) == 2
    assert scrolls[0].scroll == 1 and "shift" not in scrolls[0].modifiers
    assert scrolls[1].scroll == 1 and "shift" in scrolls[1].modifiers


# --- pointer-motion (hover / drag) coalescing ----------------------------------


def test_drag_burst_keeps_latest_position():
    # A quick splitter drag buffers many motion reports; only the final position
    # matters, so the burst collapses to a single MOUSE_DRAG at the last point
    # (the preceding press is a distinct gesture and stays separate).
    be = CursesBackend()
    be._stdscr = _FakeStdscr(
        _sgr("[<0;6;3M")      # left press: arms the drag
        + _sgr("[<32;6;3M")   # drag to x=5
        + _sgr("[<32;9;3M")   # drag to x=8
        + _sgr("[<32;13;3M")  # drag to x=12
    )
    events = _drain(be)
    assert [e.type for e in events] == [EventType.MOUSE_DOWN, EventType.MOUSE_DRAG]
    assert (events[1].x, events[1].y) == (12, 2)


def test_move_burst_keeps_latest_position():
    # Bare hover motion (all-motion tracking) collapses the same way.
    be = CursesBackend(pointer_shape=True)
    be._stdscr = _FakeStdscr(
        _sgr("[<32;6;3M") + _sgr("[<32;9;3M") + _sgr("[<32;13;3M")
    )
    moves = [e for e in _drain(be) if e.type is EventType.MOUSE_MOVE]
    assert len(moves) == 1
    assert (moves[0].x, moves[0].y) == (12, 2)


def test_drag_coalesce_defers_release():
    # The button release that ends a drag is a different gesture: it stops the
    # run and is delivered after the coalesced drag, in order.
    be = CursesBackend()
    be._mouse_down = True  # already dragging
    be._stdscr = _FakeStdscr(
        _sgr("[<32;9;3M")     # drag to x=8
        + _sgr("[<32;13;3M")  # drag to x=12
        + _sgr("[<0;13;3m")   # left release -> MOUSE_UP
    )
    events = _drain(be)
    assert [e.type for e in events] == [EventType.MOUSE_DRAG, EventType.MOUSE_UP]
    assert (events[0].x, events[0].y) == (12, 2)


# --- PDCurses (windows-curses) KEY_MOUSE translation -----------------------------
#
# windows-curses reads console input records, not a VT byte stream, so mouse
# input arrives as KEY_MOUSE + getmouse() (enabled via mousemask in
# _set_mouse_tracking) and must translate to the same gesture stream as the SGR
# parser. Every constant _nc_mouse_event reads is pinned to a known value so
# the tests are deterministic on any curses build (ncurses and PDCurses assign
# different bits, and some builds lack BUTTON5_*).

_NC_BITS = {
    "BUTTON1_PRESSED": 0x1, "BUTTON1_RELEASED": 0x2, "BUTTON1_CLICKED": 0x4,
    "BUTTON1_DOUBLE_CLICKED": 0x8,
    "BUTTON2_PRESSED": 0x10, "BUTTON2_CLICKED": 0x20,
    "BUTTON3_PRESSED": 0x40, "BUTTON3_CLICKED": 0x80,
    "BUTTON4_PRESSED": 0x100, "BUTTON5_PRESSED": 0x200,
    "REPORT_MOUSE_POSITION": 0x400,
    "BUTTON_SHIFT": 0x1000, "BUTTON_CTRL": 0x2000, "BUTTON_ALT": 0x4000,
    "ALL_MOUSE_EVENTS": 0x7FF,
}


@pytest.fixture
def nc_mouse(monkeypatch):
    for name, value in _NC_BITS.items():
        monkeypatch.setattr(curses, name, value, raising=False)

    def feed(be, bstate, x=5, y=3):
        monkeypatch.setattr(curses, "getmouse", lambda: (0, x, y, 0, bstate))
        return be._nc_mouse_event()

    return feed


def test_nc_mouse_press_drag_release(nc_mouse):
    be = CursesBackend()
    press = nc_mouse(be, _NC_BITS["BUTTON1_PRESSED"], x=5, y=3)
    assert press.type is EventType.MOUSE_DOWN
    assert (press.x, press.y, press.button) == (5, 3, "left")
    drag = nc_mouse(be, _NC_BITS["REPORT_MOUSE_POSITION"], x=8, y=3)
    assert drag.type is EventType.MOUSE_DRAG and (drag.x, drag.y) == (8, 3)
    release = nc_mouse(be, _NC_BITS["BUTTON1_RELEASED"], x=8, y=3)
    assert release.type is EventType.MOUSE_UP and release.button == "left"
    # A stray motion after release (button no longer held) is ignored.
    assert nc_mouse(be, _NC_BITS["REPORT_MOUSE_POSITION"], x=9, y=3) is None


def test_nc_mouse_bare_motion_is_move_only_under_pointer_shapes(nc_mouse):
    assert nc_mouse(CursesBackend(), _NC_BITS["REPORT_MOUSE_POSITION"]) is None
    ev = nc_mouse(CursesBackend(pointer_shape=True), _NC_BITS["REPORT_MOUSE_POSITION"])
    assert ev.type is EventType.MOUSE_MOVE


def test_nc_mouse_wheel(nc_mouse):
    be = CursesBackend()
    up = nc_mouse(be, _NC_BITS["BUTTON4_PRESSED"])
    down = nc_mouse(be, _NC_BITS["BUTTON5_PRESSED"])
    assert up.type is EventType.MOUSE_SCROLL and up.scroll == 1
    assert down.type is EventType.MOUSE_SCROLL and down.scroll == -1


def test_nc_mouse_non_left_buttons_click_on_press(nc_mouse):
    be = CursesBackend()
    middle = nc_mouse(be, _NC_BITS["BUTTON2_PRESSED"])
    right = nc_mouse(be, _NC_BITS["BUTTON3_PRESSED"])
    assert middle.type is EventType.MOUSE_CLICK and middle.button == "middle"
    assert right.type is EventType.MOUSE_CLICK and right.button == "right"


def test_nc_mouse_folded_click_is_atomic_click(nc_mouse):
    # mouseinterval(0) should prevent folding, but a build that still reports
    # BUTTON1_CLICKED gets the atomic click the event contract allows.
    ev = nc_mouse(CursesBackend(), _NC_BITS["BUTTON1_CLICKED"])
    assert ev.type is EventType.MOUSE_CLICK and ev.button == "left"


def test_nc_mouse_modifiers(nc_mouse):
    be = CursesBackend()
    ev = nc_mouse(be, _NC_BITS["BUTTON1_PRESSED"] | _NC_BITS["BUTTON_SHIFT"])
    assert ev.type is EventType.MOUSE_DOWN and ev.modifiers == frozenset({"shift"})
    ev = nc_mouse(be, _NC_BITS["BUTTON4_PRESSED"] | _NC_BITS["BUTTON_CTRL"])
    assert ev.type is EventType.MOUSE_SCROLL and ev.modifiers == frozenset({"ctrl"})


def test_key_mouse_keycode_routes_through_getmouse(nc_mouse, monkeypatch):
    # The event loop path: get_wch() returns the KEY_MOUSE keycode, and the
    # backend resolves it via getmouse() into a pointer event.
    monkeypatch.setattr(curses, "KEY_MOUSE", 0o631, raising=False)
    be = CursesBackend()
    monkeypatch.setattr(curses, "getmouse", lambda: (0, 4, 2, 0, _NC_BITS["BUTTON1_PRESSED"]))
    be._stdscr = _FakeStdscr([0o631])
    events = []
    be.run_event_loop_iteration(events.append, timeout_ms=0)
    assert len(events) == 1
    assert events[0].type is EventType.MOUSE_DOWN and (events[0].x, events[0].y) == (4, 2)


def test_set_mouse_tracking_uses_mousemask_on_pdcurses(monkeypatch):
    # On Windows no DECSET escapes are written (there is no VT input stream to
    # answer them); the classic mousemask channel is enabled instead, with
    # mouseinterval(0) so press/release arrive unfolded.
    import io

    calls = []
    monkeypatch.setattr(curses_backend, "_PDCURSES", True)
    monkeypatch.setattr(curses, "ALL_MOUSE_EVENTS", 0x7FF, raising=False)
    monkeypatch.setattr(curses, "REPORT_MOUSE_POSITION", 0x400, raising=False)
    monkeypatch.setattr(curses, "mousemask", lambda m: calls.append(("mask", m)), raising=False)
    monkeypatch.setattr(curses, "mouseinterval", lambda ms: calls.append(("interval", ms)), raising=False)

    be = CursesBackend()
    out = io.StringIO()
    be._raw_out = out
    be._set_mouse_tracking(True)
    be._set_mouse_tracking(False)

    assert out.getvalue() == ""  # no xterm tracking escapes on this path
    assert ("interval", 0) in calls
    assert ("mask", 0x7FF | 0x400) in calls
    assert calls[-1] == ("mask", 0)


def test_set_mouse_tracking_writes_decset_on_ncurses(monkeypatch):
    import io

    monkeypatch.setattr(curses_backend, "_PDCURSES", False)
    be = CursesBackend()
    out = io.StringIO()
    be._raw_out = out
    be._set_mouse_tracking(True)
    assert out.getvalue() == "\x1b[?1000h\x1b[?1002h\x1b[?1006h"


def test_input_pending_looks_at_the_terminal_and_keeps_what_it_read():
    """Panel puts a frame off while a key waits (xefm#1034): the key is read
    without waiting and handed back in turn, and a mouse report does not
    count (it may be a mere move)."""
    be = CursesBackend()
    be._stdscr = _FakeStdscr(["a"])
    assert be.input_pending()
    events = []
    be.run_event_loop_iteration(events.append, timeout_ms=0)
    assert [e.key for e in events] == ["a"]
    assert not be.input_pending()
    be._stdscr = _FakeStdscr([curses.KEY_MOUSE])
    assert not be.input_pending()


def test_a_zero_delay_call_runs_after_the_keys_waiting():
    be = CursesBackend()
    be._stdscr = _FakeStdscr(["a", "b"])
    log = []

    def handler(e):
        log.append(e.key)
        if e.key == "a":
            be.call_later(0, lambda: log.append("later"))
    for _ in range(4):
        be.run_event_loop_iteration(handler, timeout_ms=0)
    assert log == ["a", "b", "later"]
