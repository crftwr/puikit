"""MacOSBackend tests that run without opening a window."""

import sys

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="macOS-only backend"
)
pytest.importorskip("AppKit", reason="pyobjc not installed")

from AppKit import NSFontAttributeName  # noqa: E402
from CoreFoundation import CFCharacterSetIsLongCharacterMember  # noqa: E402

from puikit import Font, FontSlant, FontWeight, Style, TextAttribute  # noqa: E402
from puikit.backends.macos_backend import (  # noqa: E402
    _BUNDLED_MONO,
    _BUNDLED_UI,
    MacOSBackend,
    _PuiKitView,
    _attr_string,
    _ensure_bundled_fonts,
    _load_tray_image,
    _tray_image_2x_path,
    _tray_image_is_template,
    translate_key,
)
from puikit.event import EventType  # noqa: E402
from puikit.text import display_width, glyph_runs  # noqa: E402


def _advance(font, ch):
    """Rendered advance width of one glyph in ``font`` — used to check a face is
    monospaced by advance (the grid requirement) rather than by the unreliable
    post-table isFixedPitch flag."""
    return _attr_string(ch, {NSFontAttributeName: font}).size().width


def test_base_font_drives_base_unit():
    # The base unit is derived from the base font's glyph box (font -> base
    # unit), and it scales with the font size. _init_fonts needs NSFont only,
    # not a window.
    small = MacOSBackend(base_font=Font(size=12, monospace=True))
    small._init_fonts()
    large = MacOSBackend(base_font=Font(size=24, monospace=True))
    large._init_fonts()
    assert small.base_size[0] >= 1 and small.base_size[1] >= 1
    # A bigger base font means a bigger base unit, both axes.
    assert large.base_size[0] > small.base_size[0]
    assert large.base_size[1] > small.base_size[1]


def test_resolve_font_honors_monospace_and_proportional():
    # No family: monospace=True gives a fixed-advance face (the base grid font),
    # monospace=False gives a proportional one. Check by advance width, not the
    # post-table isFixedPitch flag: the bundled Noto Sans Mono default is
    # monospaced by advance yet reports isFixedPitch False.
    backend = MacOSBackend()
    mono = backend.resolve_font(Font(monospace=True))
    prop = backend.resolve_font(Font())  # default UI font
    assert _advance(mono, "i") == _advance(mono, "M")  # equal advances -> grid
    assert _advance(prop, "i") != _advance(prop, "M")  # proportional


def test_resolve_font_defaults_to_bundled_noto():
    # With no family configured, the default mono/proportional pair is the
    # bundled Noto superfamily (matched metrics keep text from clipping),
    # registered with Core Text so it renders without being installed — the same
    # default the Windows backend uses. The font files are fetched at build time,
    # not committed, so both outcomes are valid: Noto when present, the OS system
    # faces (still mono / proportional) when not.
    backend = MacOSBackend()
    mono = backend.resolve_font(Font(monospace=True))
    prop = backend.resolve_font(Font())
    if _ensure_bundled_fonts():
        assert mono.familyName() == _BUNDLED_MONO
        assert prop.familyName() == _BUNDLED_UI
    else:
        assert mono.isFixedPitch()
        assert not prop.isFixedPitch()


def test_resolve_font_uses_configured_default_faces():
    # An unnamed Font() resolves to the configured ui_font family, and an unnamed
    # Font(monospace=True) to the base (mono) font family — so widgets share one
    # configurable pair of faces instead of each hardcoding the OS system font.
    backend = MacOSBackend(
        base_font=Font(family="Menlo", size=13, monospace=True),
        ui_font=Font(family="Helvetica Neue"),
    )
    assert backend.resolve_font(Font()).familyName() == "Helvetica Neue"
    assert backend.resolve_font(Font(monospace=True)).familyName() == "Menlo"
    # An explicit family still wins over the defaults.
    assert backend.resolve_font(Font(family="Georgia")).familyName() == "Georgia"
    # ui_font=None drops to the default proportional face (bundled Noto Sans, or
    # the OS system UI font if unavailable) — still proportional either way.
    b2 = MacOSBackend(base_font=Font(family="Menlo", size=13, monospace=True))
    assert not b2.resolve_font(Font()).isFixedPitch()


def test_resolve_font_applies_weight_and_slant():
    backend = MacOSBackend()
    bold = backend.resolve_font(Font(weight=FontWeight.BOLD))
    italic = backend.resolve_font(Font(slant=FontSlant.ITALIC))
    from AppKit import NSFontManager

    mgr = NSFontManager.sharedFontManager()
    assert mgr.traitsOfFont_(bold) & 0x2  # NSBoldFontMask
    # Italic is slanted either by a real italic member (the italic symbolic
    # trait) or, for a face with none — like the bundled Noto default — by a
    # synthesized oblique (a shear in the font matrix, matrix[2] != 0).
    italic_trait = mgr.traitsOfFont_(italic) & 0x1  # NSItalicFontMask
    assert italic_trait or italic.matrix()[2] != 0


def test_set_base_font_rederives_the_unit_and_every_inherited_size():
    backend = MacOSBackend(base_font=Font(size=12, monospace=True))
    backend._init_fonts()
    small_w, small_h = backend.base_size
    small_ui = backend._resolve_style_font(Style(font=Font()))
    backend._measure_memo[("x", Style())] = 1.0

    backend._base_font = Font(size=24, monospace=True)
    backend._rebuild_fonts()

    assert backend.base_size[0] > small_w and backend.base_size[1] > small_h
    assert backend._resolve_style_font(Style(font=Font())).pointSize() == 24
    assert small_ui.pointSize() == 12
    assert not backend._measure_memo


def test_set_base_font_before_open_is_what_the_constructor_would_have_had():
    backend = MacOSBackend(base_font=Font(size=12, monospace=True))
    backend.set_base_font(Font(size=20, monospace=True))
    backend._init_fonts()
    assert backend._fonts[TextAttribute.NORMAL].pointSize() == 20


def test_set_appearance_pins_and_releases():
    backend = MacOSBackend()
    try:
        backend.set_appearance("dark")
        assert backend.effective_appearance() == "dark"
        backend.set_appearance("light")
        assert backend.effective_appearance() == "light"
    finally:
        backend.set_appearance(None)
    assert backend.effective_appearance() in ("light", "dark")


def test_style_font_is_cached():
    backend = MacOSBackend()
    style = Style(font=Font(family="Georgia", size=18))
    first = backend._resolve_style_font(style)
    assert backend._resolve_style_font(style) is first


def test_measure_text_base_font_counts_columns():
    backend = MacOSBackend()
    backend._init_fonts()
    # The grid font is an explicit unsized/unnamed monospace request; the
    # default style (font=None) is no longer grid - see the next test.
    assert backend.measure_text("hello", Style(font=Font(monospace=True))) == 5.0


def test_measure_text_default_style_measures_as_drawn():
    backend = MacOSBackend()
    backend._init_fonts()
    # font=None draws as the proportional UI font (Panel._resolve), so it
    # measures as that font too - mirroring measure_line_height. Measuring it
    # by columns over-sized every content-sized default-font label.
    assert backend.measure_text("hello") == backend.measure_text(
        "hello", Style(font=Font()))


def test_measure_text_proportional_is_not_column_count():
    backend = MacOSBackend()
    backend._init_fonts()
    width = backend.measure_text("WWWWW", Style(font=Font()))
    # A proportional run of wide glyphs measures wider than its column count.
    assert width > 5.0


def test_measure_text_answers_a_repeat_from_its_memo(monkeypatch):
    # A frame measures the same strings in the same styles over and over; the
    # second ask is answered by (text, style) without resolving the font again,
    # and with the same width.
    backend = MacOSBackend()
    backend._init_fonts()
    style = Style(font=Font(size=13))
    first = backend.measure_text("file0001.txt", style)
    calls = []
    real = backend._measure_text_uncached
    monkeypatch.setattr(backend, "_measure_text_uncached",
                        lambda *a: (calls.append(a), real(*a))[1])
    assert backend.measure_text("file0001.txt", style) == first and calls == []
    assert backend.measure_text("file0001.txt", Style(font=Font(size=20))) > first
    assert len(calls) == 1
    backend._init_fonts()                       # a new base unit forgets them
    backend.measure_text("file0001.txt", style)
    assert len(calls) == 2


def test_translate_arrow_key():
    event = translate_key("\uf700")  # NSUpArrowFunctionKey
    assert event.type is EventType.KEY
    assert event.key == "up"


def test_translate_context_menu_key():
    # A PC keyboard's Menu key arrives as NSMenuFunctionKey.
    assert translate_key("\uf735").key == "apps"


def test_translate_printable_char():
    event = translate_key("q")
    assert event.key == "q"
    assert event.char == "q"


def test_translate_ideographic_space():
    # Not isprintable(), but typed text (xefm#508).
    event = translate_key("\u3000")
    assert (event.key, event.char) == ("\u3000", "\u3000")


def test_translate_control_keys():
    assert translate_key("\r").key == "enter"
    assert translate_key("\x1b").key == "escape"
    assert translate_key("\x7f").key == "backspace"


def test_translate_shift_tab_is_backward_tab():
    from AppKit import NSEventModifierFlagShift

    # Shift+Tab: charactersIgnoringModifiers applies Shift, so the payload is
    # NSBackTabCharacter (0x19). It must resolve to a shift-modified tab so
    # focus traversal goes backward.
    event = translate_key("\x19", NSEventModifierFlagShift)
    assert event.key == "tab"
    assert "shift" in event.modifiers


def test_translate_modifiers():
    from AppKit import NSEventModifierFlagCommand, NSEventModifierFlagShift

    event = translate_key("a", NSEventModifierFlagShift | NSEventModifierFlagCommand)
    assert event.modifiers == frozenset({"shift", "cmd"})


def test_translate_option_arrows_and_delete_carry_alt_for_word_editing():
    from AppKit import NSEventModifierFlagOption

    # Option+Left/Right and Option+Backspace/Delete reach the field as
    # alt-modified keys — the TextEdit widget turns those into whole-word caret
    # moves and deletions. doCommandBySelector_ re-translates the raw key event
    # (keeping Option), so the word-editing command selectors need no per-name
    # mapping.
    assert translate_key("", NSEventModifierFlagOption).key == "left"
    assert "alt" in translate_key("", NSEventModifierFlagOption).modifiers
    assert translate_key("", NSEventModifierFlagOption).key == "right"
    back = translate_key("\x7f", NSEventModifierFlagOption)
    assert back.key == "backspace" and "alt" in back.modifiers
    fwd = translate_key("", NSEventModifierFlagOption)  # NSDeleteFunctionKey
    assert fwd.key == "delete" and "alt" in fwd.modifiers


def test_translate_unknown_returns_none():
    assert translate_key("") is None
    assert translate_key("\x00") is None


def test_display_list_swaps_on_present():
    backend = MacOSBackend()  # not opened: no window is created
    backend.draw_text(1, 2, "hi", Style(attr=TextAttribute.BOLD))
    backend.draw_box(0, 0, 10, 5)
    assert backend._front == []
    backend.present()
    assert [cmd[0] for cmd in backend._front] == ["text", "box"]
    assert backend._back == []


def test_icons_become_glyph_text_commands():
    backend = MacOSBackend()
    backend.draw_icon(3, 4, "folder")
    backend.present()
    kind, x, y, glyph, _style = backend._front[0]
    assert (kind, x, y, glyph) == ("text", 3, 4, "📁")


def test_profile_declares_gui_capabilities():
    profile = MacOSBackend.PROFILE
    assert profile.supports("pixel_layout")
    assert profile.supports("icons")
    assert profile.supports("images")
    assert profile.supports("animation")
    assert profile.supports("vector_shapes")
    # set_tray shipped (NSStatusItem menu bar extra):
    assert profile.supports("system_tray")


def test_vector_primitives_record_display_list_commands():
    backend = MacOSBackend()  # not opened: no window is created
    backend.draw_round_rect(0, 0, 4, 1, 4.0, Style(bg=(1, 2, 3)), {"fill": True})
    backend.draw_check(0, 0, 1, 1, Style(fg=(255, 255, 255)))
    backend.present()
    assert [cmd[0] for cmd in backend._front] == ["round_rect", "check"]
    rr = backend._front[0]
    assert rr[5] == 4.0  # radius carried through
    assert rr[7] == {"fill": True}


def test_animation_progress_and_easing():
    from puikit.backends.macos_backend import Animation

    anim = Animation(kind="fade", duration=0.2, start=100.0)
    assert anim.progress(100.0) == 0.0
    assert anim.eased(100.0) == 0.0
    assert anim.progress(100.1) == pytest.approx(0.5)
    assert anim.eased(100.1) == pytest.approx(0.75)  # ease-out is past linear
    assert anim.progress(100.2) == 1.0
    assert anim.eased(100.2) == 1.0
    assert not anim.done(100.19)
    assert anim.done(100.2)
    # Zero duration completes immediately (defensive).
    assert Animation(kind="fade", duration=0.0, start=100.0).done(100.0)


def test_animate_registers_and_groups_wrap_commands():
    backend = MacOSBackend()  # not opened: no window, no timer thread needed
    widget = object()
    backend.animate(widget, {"transition": "fade", "duration_ms": 150})
    assert id(widget) in backend._animations
    assert backend._animations[id(widget)].duration == pytest.approx(0.15)

    backend.begin_group(widget)
    backend.draw_text(0, 0, "hi")
    backend.end_group(widget)
    backend.present()
    kinds = [cmd[0] for cmd in backend._front]
    assert kinds == ["group_begin", "text", "group_end"]
    assert backend._front[0][1] == id(widget)
    backend.close()  # invalidates the animation timer


def test_animation_kinds_carry_their_hints():
    from puikit import Rect

    backend = MacOSBackend()
    slide_w, scale_w, color_w = object(), object(), object()
    backend.animate(slide_w, {"transition": "slide", "from_dx": -8, "duration_ms": 300})
    backend.animate(scale_w, {"transition": "scale", "from_scale": 0.5})
    backend.animate(color_w, {"transition": "highlight", "color": (205, 49, 49)})
    assert backend._animations[id(slide_w)].kind == "slide"
    assert backend._animations[id(slide_w)].hints["from_dx"] == -8
    assert backend._animations[id(scale_w)].hints["from_scale"] == 0.5
    assert backend._animations[id(color_w)].hints["color"] == (205, 49, 49)

    # Group markers carry the widget rect so transforms know their pivot.
    rect = Rect(2, 3, 10, 5)
    backend.begin_group(scale_w, rect)
    backend.end_group(scale_w)
    backend.present()
    assert backend._front[0] == ("group_begin", id(scale_w), rect, False)
    backend.close()


class _FakeTimer:
    """Stand-in for NSTimer that records its interval, invalidation, and the
    run-loop mode it was added in (None until added)."""

    def __init__(self, interval):
        self.interval = interval
        self.invalidated = False
        self.mode = None

    def invalidate(self):
        self.invalidated = True


def _patch_nstimer(monkeypatch):
    """Replace NSTimer and NSRunLoop so the frame timer can be exercised without
    a real run loop. The frame timer is created unscheduled and added in the
    common modes (see _ensure_animation_timer); the fake run loop records the
    mode on the timer so a test can assert it."""
    from puikit.backends import macos_backend as mb

    created = []

    class _FakeNSTimer:
        @staticmethod
        def scheduledTimerWithTimeInterval_repeats_block_(interval, repeats, block):
            timer = _FakeTimer(interval)
            created.append(timer)
            return timer

        @staticmethod
        def timerWithTimeInterval_repeats_block_(interval, repeats, block):
            timer = _FakeTimer(interval)
            created.append(timer)
            return timer

    class _FakeNSRunLoop:
        @staticmethod
        def currentRunLoop():
            return _FakeNSRunLoop()

        def addTimer_forMode_(self, timer, mode):
            timer.mode = mode

    monkeypatch.setattr(mb, "NSTimer", _FakeNSTimer)
    monkeypatch.setattr(mb, "NSRunLoop", _FakeNSRunLoop)
    return created


def test_frame_timer_runs_slow_for_idle_pump_only(monkeypatch):
    # A permanent tick callback (e.g. XeFM's filesystem pump) with no animation
    # keeps the timer alive but at the slow idle rate, not 60fps.
    _patch_nstimer(monkeypatch)
    backend = MacOSBackend()
    backend.request_animation_ticks(lambda: True)
    assert backend._anim_timer.interval == pytest.approx(MacOSBackend._IDLE_TICK_INTERVAL)


def test_frame_timer_speeds_up_for_animation_then_slows_back(monkeypatch):
    _patch_nstimer(monkeypatch)
    backend = MacOSBackend()

    # Idle pump established at the slow rate.
    backend.request_animation_ticks(lambda: True)
    idle_timer = backend._anim_timer
    assert idle_timer.interval == pytest.approx(MacOSBackend._IDLE_TICK_INTERVAL)

    # An animation starts: recreate at 60fps, retiring the slow timer.
    backend.animate(object(), {"duration_ms": 200})
    assert backend._anim_timer is not idle_timer
    assert idle_timer.invalidated
    assert backend._anim_timer.interval == pytest.approx(MacOSBackend._ANIM_INTERVAL)

    # Animation finishes but the pump remains: drop back to the slow rate.
    fast_timer = backend._anim_timer
    backend._animations.clear()
    backend._on_animation_tick(fast_timer)
    assert fast_timer.invalidated
    assert backend._anim_timer.interval == pytest.approx(MacOSBackend._IDLE_TICK_INTERVAL)


def test_frame_timer_fires_during_live_resize_tracking(monkeypatch):
    # The frame timer is added in the *common* run-loop modes: a default-mode
    # timer stops firing while the loop is in event-tracking mode (a live window
    # resize, menu tracking), which froze the shader background for the whole
    # drag and left the newly exposed window area white (xefm issue #290).
    from puikit.backends.macos_backend import NSRunLoopCommonModes

    _patch_nstimer(monkeypatch)
    backend = MacOSBackend()
    backend.request_animation_ticks(lambda: True)
    assert backend._anim_timer.mode == NSRunLoopCommonModes


def test_frame_timer_stops_when_nothing_left(monkeypatch):
    _patch_nstimer(monkeypatch)
    backend = MacOSBackend()

    # Register a callback that unregisters itself on the next tick.
    backend._tick_callbacks = [lambda: False]
    backend._ensure_animation_timer()
    timer = backend._anim_timer
    assert timer is not None

    backend._on_animation_tick(timer)
    assert timer.invalidated
    assert backend._anim_timer is None
    assert backend._anim_timer_interval is None


def test_call_on_main_thread_posts_via_apphelper(monkeypatch):
    # The backend hands the callback to AppHelper.callAfter, which performs a
    # selector on the main thread (waking a blocked run loop). We only assert the
    # hand-off; the actual main-thread hop needs a running loop.
    from puikit.backends import macos_backend as mb

    posted = []
    monkeypatch.setattr(mb.AppHelper, "callAfter", lambda fn, *a, **k: posted.append(fn))

    backend = MacOSBackend()
    sentinel = lambda: None  # noqa: E731
    backend.call_on_main_thread(sentinel)
    assert posted == [sentinel]


def test_macos_backend_advertises_main_thread_dispatch():
    backend = MacOSBackend()
    assert backend.capabilities.supports("main_thread_dispatch")


def test_menu_shortcut_parsed_to_key_equivalent():
    # A puikit shortcut hint parses into (keyEquivalent char, modifier mask) for
    # native NSMenuItem rendering: letters lowercased (Shift lives in the mask),
    # named keys mapped to their control/function chars, punctuation kept.
    from AppKit import (
        NSEventModifierFlagCommand,
        NSEventModifierFlagOption,
        NSEventModifierFlagShift,
    )
    from puikit.backends._macos_menu import _key_equivalent

    assert _key_equivalent("V") == ("v", 0)
    assert _key_equivalent("Enter") == ("\r", 0)
    assert _key_equivalent("Backspace") == ("\x08", 0)
    assert _key_equivalent("Tab") == ("\t", 0)
    assert _key_equivalent("Shift-X") == ("x", NSEventModifierFlagShift)
    assert _key_equivalent("Cmd-Enter") == ("\r", NSEventModifierFlagCommand)
    assert _key_equivalent("Alt-Enter") == ("\r", NSEventModifierFlagOption)
    assert _key_equivalent("Cmd-Shift-C") == (
        "c", NSEventModifierFlagCommand | NSEventModifierFlagShift)
    assert _key_equivalent("Shift-=") == ("=", NSEventModifierFlagShift)
    assert _key_equivalent(";") == (";", 0)
    # The minus key: the last '-' is the key, the others separate modifiers.
    assert _key_equivalent("-") == ("-", 0)
    assert _key_equivalent("Cmd--") == ("-", NSEventModifierFlagCommand)
    assert _key_equivalent("Cmd-Shift--") == (
        "-", NSEventModifierFlagCommand | NSEventModifierFlagShift)
    assert _key_equivalent("Cmd-") is None    # a dangling separator names no key
    # An unknown modifier makes the whole hint unrepresentable (no wrong glyph).
    assert _key_equivalent("Hyper-Z") is None


def test_menu_sets_display_only_key_equivalent_and_does_not_fire():
    # The content menu shows accelerators (keyEquivalent set) but is a
    # _NonFiringMenu whose performKeyEquivalent: declines, so the keystroke is
    # never swallowed by the menu — it falls through to the app's key handling.
    from AppKit import NSEventModifierFlagCommand, NSMenu
    from puikit.backends import _macos_menu as mm
    from puikit.menu import Menu, MenuItem

    menu = Menu(
        MenuItem("Copy Name(s)", on_select=lambda: None, shortcut="Cmd-Shift-C"),
        MenuItem("View File", on_select=lambda: None, shortcut="V"),
        MenuItem("Reverse Sort", on_select=lambda: None),          # unbound
        MenuItem("Sort By", submenu=Menu(title="Sort By"), shortcut="S"),  # parent
    )
    responder = mm._MenuResponder.alloc().init()
    ns_menu = mm._build_menu(menu, responder)

    assert isinstance(ns_menu, mm._NonFiringMenu)
    assert isinstance(ns_menu, NSMenu)
    assert ns_menu.performKeyEquivalent_(None) is False  # declines -> no hijack

    copy, view, reverse, sort_by = (ns_menu.itemAtIndex_(i) for i in range(4))
    assert copy.keyEquivalent() == "c"
    assert copy.keyEquivalentModifierMask() & NSEventModifierFlagCommand
    assert view.keyEquivalent() == "v"
    assert reverse.keyEquivalent() == ""    # unbound -> no accelerator
    assert sort_by.keyEquivalent() == ""    # parents carry no accelerator
    assert sort_by.hasSubmenu()


# --- IME context gating --------------------------------------------------------

class _SpyContext:
    """Stand-in for the NSTextInputContext, recording activate/deactivate so the
    focus-gated IME engagement can be checked without a key window."""

    def __init__(self):
        self.calls = []

    def activate(self):
        self.calls.append("activate")

    def deactivate(self):
        self.calls.append("deactivate")

    def invalidateCharacterCoordinates(self):
        self.calls.append("invalidate")

    def discardMarkedText(self):
        pass


class _FakeBackend:
    _text_input_active = False


def _view_with_spy():
    from Foundation import NSMakeRect
    view = _PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, 10, 10))
    view.backend = _FakeBackend()
    view._input_context = _SpyContext()
    return view, view._input_context


def test_input_context_hidden_in_command_mode():
    # inputContext() reports nil in command mode so the system treats the view as
    # not a text-input client — no inline IME UI on the window, even on app
    # reactivation (which the system re-queries, unlike becomeFirstResponder). It
    # exposes the real context once a text widget holds focus.
    view, spy = _view_with_spy()
    view.backend._text_input_active = False
    assert view.inputContext() is None
    view.backend._text_input_active = True
    assert view.inputContext() is spy


def test_input_context_disengaged_in_command_mode():
    # No text widget focused: the context is deactivated, so a CJK input source
    # is not left armed while navigating (its input-mode indicator won't show).
    view, spy = _view_with_spy()
    view.backend._text_input_active = False
    view._sync_input_context()
    assert spy.calls == ["deactivate"]


def test_input_context_engaged_when_text_focused():
    # A text widget holds focus: the context is activated so IME composition works.
    view, spy = _view_with_spy()
    view.backend._text_input_active = True
    view._sync_input_context()
    assert spy.calls == ["activate"]


def test_request_text_input_defers_reinvalidate_on_move(monkeypatch):
    # macOS pulls the IME caret rect (firstRectForCharacterRange): an invalidate
    # issued from inside the setMarkedText: callback — the widget re-reporting its
    # caret as the user cycles conversion clauses with left/right — is swallowed
    # while the IME is mid-update. So request_text_input re-issues it on the next
    # run-loop turn, but ONLY when the anchor actually moved, so the per-frame
    # caret re-assertion (blink, raw kana typing) schedules nothing.
    from puikit.backends import macos_backend as mb

    posted = []
    monkeypatch.setattr(mb.AppHelper, "callAfter", lambda fn, *a, **k: posted.append(fn))

    backend = MacOSBackend()
    view, spy = _view_with_spy()
    backend._view = view
    view.backend = backend
    backend._text_input_active = True

    # First move off the origin: invalidate now + a deferred re-query scheduled.
    backend.request_text_input(3.0, 5.0)
    assert spy.calls == ["invalidate"]
    assert posted == [backend._reinvalidate_ime_coordinates]

    # Same position (a blink re-assertion): invalidate again, but nothing new
    # deferred — the clause anchor didn't move.
    spy.calls.clear()
    backend.request_text_input(3.0, 5.0)
    assert spy.calls == ["invalidate"]
    assert len(posted) == 1

    # A new position (the selected clause moved): schedule another re-query.
    backend.request_text_input(7.0, 5.0)
    assert len(posted) == 2

    # The deferred callback re-invalidates while the view is alive, and is a safe
    # no-op after teardown (it runs a turn later, possibly after the field closed).
    spy.calls.clear()
    backend._reinvalidate_ime_coordinates()
    assert spy.calls == ["invalidate"]
    backend._view = None
    backend._reinvalidate_ime_coordinates()  # must not raise


def test_ime_caret_x_indexes_reported_character_layout():
    # firstRectForCharacterRange: positions the candidate window under the exact
    # composition character the IME asks about. _ime_caret_x maps that char offset
    # to the base-unit x the widget reported for each character boundary, so the
    # window follows the selected clause; out-of-range offsets clamp to the ends.
    from AppKit import NSNotFound

    backend = MacOSBackend()
    backend._input_caret = (99.0, 5.0)  # the single-anchor fallback

    # No composition reported yet: fall back to the anchor x for any offset.
    assert backend._ime_caret_x(0) == 99.0
    assert backend._ime_caret_x(3) == 99.0

    # A composition of 4 chars → 5 boundary positions.
    backend.request_text_input(10.0, 5.0, {"ime_char_xs": [10.0, 12.0, 14.0, 16.0, 18.0]})
    assert backend._ime_caret_x(0) == 10.0     # composition start
    assert backend._ime_caret_x(2) == 14.0     # the clause starting at char 2
    assert backend._ime_caret_x(4) == 18.0     # past the last char (end boundary)
    assert backend._ime_caret_x(9) == 18.0     # beyond the layout clamps to the end
    assert backend._ime_caret_x(NSNotFound) == 10.0  # unknown range -> reported anchor

    # Composition ends: layout is cleared, back to the single anchor.
    backend.request_text_input(20.0, 5.0)
    assert backend._input_char_xs is None
    assert backend._ime_caret_x(2) == 20.0


def test_begin_end_text_input_toggle_the_context():
    # begin/end_text_input flip the flag and mirror it onto the context, and
    # end_text_input tears down any composition first.
    backend = MacOSBackend()
    view, spy = _view_with_spy()
    backend._view = view
    view.backend = backend

    backend.begin_text_input()
    assert backend._text_input_active is True
    assert spy.calls == ["activate"]

    spy.calls.clear()
    backend.end_text_input()
    assert backend._text_input_active is False
    assert spy.calls == ["deactivate"]


def test_losing_focus_mid_composition_does_not_render_inside_the_frame(monkeypatch):
    # Panel.render calls end_text_input when the focused field is gone. The
    # composition it tears down says so in an event, and an app renders on every
    # event: that was a frame inside the frame, and the process ended.
    from Foundation import NSMakeRange
    from puikit.event import EventType

    backend = MacOSBackend()
    view, _spy = _view_with_spy()
    backend._view = view
    view.backend = backend
    seen, posted = [], []
    backend._handler = lambda event: seen.append(event)
    monkeypatch.setattr(backend, "call_on_main_thread", posted.append)
    backend.begin_text_input()
    view.setMarkedText_selectedRange_replacementRange_(
        "にほ", NSMakeRange(2, 0), NSMakeRange(0, 0))
    seen.clear()

    backend.end_text_input()
    assert seen == [], "not from inside the call"
    assert not view.hasMarkedText()
    for callback in posted:
        callback()
    assert [(e.type, e.hints["preedit"]) for e in seen] == [(EventType.IME_COMPOSITION, "")]


def _batch_segments(backend, text):
    """The column segmentation _render_text performs, as (text, column) pairs:
    one entry per batched run or solo glyph. Mirrors the draw loop without
    needing a graphics context."""
    ns_font = backend._fonts[TextAttribute.NORMAL]
    runs = glyph_runs(text)
    widths = [max(1, display_width(g)) for g in runs]
    on_grid = backend._grid_batchable(ns_font, runs, widths)
    out, col, i, n = [], 0, 0, len(runs)
    while i < n:
        if on_grid[i]:
            j = i
            while j < n and on_grid[j]:
                j += 1
            out.append(("".join(runs[i:j]), col))
            col += j - i
            i = j
        else:
            out.append((runs[i], col))
            col += widths[i]
            i += 1
    return out


def test_grid_batches_only_glyphs_that_advance_one_column():
    # The grid path draws a run of glyphs as ONE kerned string, which is only
    # sound while every glyph in it advances by the base face's advance. Ordinary
    # text does; a glyph the face draws at another advance must be excluded, or
    # it drags everything after it in the same string off the column grid.
    backend = MacOSBackend(base_font=Font(size=12, monospace=True))
    backend._init_fonts()
    ns_font = backend._fonts[TextAttribute.NORMAL]

    def batchable(glyph):
        return backend._grid_batchable(ns_font, [glyph], [max(1, display_width(glyph))])[0]

    # Latin from the base face itself: batchable, and that is the fast path.
    for ch in "Ma0 .-_/":
        assert batchable(ch), ch
    # Off-grid by fallback: the base face lacks these, so the cascade draws them
    # at its own advance (Noto CJK, 12.0 against a 7.2 grid).
    for ch in "♡★":
        assert not batchable(ch), ch
        assert _advance(ns_font, ch) != _advance(ns_font, "M")
    # Off-grid while *covered*: U+25B6 is in Noto Sans Mono at double advance,
    # yet East-Asian-Ambiguous, so display_width calls it one column. A coverage
    # test would wrongly batch this one.
    # Through CoreFoundation: on macOS 27 this returns a CFCharacterSet that
    # PyObjC cannot call the NSCharacterSet method on.
    assert CFCharacterSetIsLongCharacterMember(ns_font.coveredCharacterSet(), 0x25B6)
    assert not batchable("▶")


def test_grid_segmentation_keeps_columns_after_an_off_grid_glyph():
    # The regression itself: text after ♡ / ▶ must still start on its own column.
    backend = MacOSBackend(base_font=Font(size=12, monospace=True))
    backend._init_fonts()

    assert _batch_segments(backend, "Deselected: ♡aaa") == [
        ("Deselected: ", 0), ("♡", 12), ("aaa", 13),
    ]
    assert _batch_segments(backend, "cols ▶ after") == [
        ("cols ", 0), ("▶", 5), (" after", 6),
    ]
    # A wide glyph still takes two columns, and Latin either side stays batched.
    assert _batch_segments(backend, "a漢b") == [("a", 0), ("漢", 1), ("b", 3)]
    # Pure ASCII is untouched: one segment, one draw call.
    assert _batch_segments(backend, "Selected: test.txt") == [("Selected: test.txt", 0)]


def test_glyph_metrics_memoized_per_face():
    backend = MacOSBackend(base_font=Font(size=12, monospace=True))
    backend._init_fonts()
    ns_font = backend._fonts[TextAttribute.NORMAL]
    backend._grid_batchable(ns_font, ["M", "♡"], [1, 1])
    cache = backend._glyph_metric_cache[id(ns_font)]
    assert set(cache) == {"M", "♡"}
    # (advance, ink_x, ink_width): the base face advances "M" by the grid
    # advance; ♡ comes from the cascade at a wider one.
    assert cache["M"][0] == pytest.approx(backend._grid_advance)
    assert cache["♡"][0] > backend._grid_advance
    assert cache["♡"][2] > 0.0  # real ink, so _solo_fit has something to seat


def test_solo_fit_seats_an_oversized_glyph_without_touching_one_that_fits():
    # A glyph excluded from a batched run is placed alone at its column, but it
    # was drawn for a wider box than the grid gives it. _solo_fit is the
    # horizontal (scale, translate) that keeps its ink inside that cell.
    backend = MacOSBackend(base_font=Font(size=12, monospace=True))
    backend._init_fonts()
    ns_font = backend._fonts[TextAttribute.NORMAL]
    cell = float(backend._base_w)

    def seated(glyph, columns=1):
        """Where the glyph's ink lands in its cell after _solo_fit, as
        (left, right) offsets from the cell's left edge."""
        slot = columns * cell
        _, ink_x, ink_w = backend._glyph_metrics(ns_font, glyph)
        fit = backend._solo_fit(ns_font, glyph, slot)
        scale, shift = (1.0, 0.0) if fit is None else fit
        left = scale * ink_x + shift
        return left, left + scale * ink_w, slot

    # ♡ is inked wider than a column: scaled down, and the result fills the cell
    # exactly without crossing either edge.
    left, right, slot = seated("♡")
    assert backend._solo_fit(ns_font, "♡", cell)[0] < 1.0    # scaled
    assert left == pytest.approx(0.0) and right == pytest.approx(slot)

    # ▶ carries narrow ink in a double-wide advance: no scaling, just a nudge
    # back inside the cell. Squeezing this one would needlessly distort it.
    assert backend._solo_fit(ns_font, "▶", cell)[0] == 1.0
    left, right, slot = seated("▶")
    assert left >= -0.01 and right <= slot + 0.01

    # A glyph whose ink already fits is left exactly as the face designed it —
    # ideographic punctuation hugs one side of its em box on purpose, and a CJK
    # ideograph's slack in a two-column slot is the face's own side bearing.
    for glyph in "。「」漢あ":
        assert backend._solo_fit(ns_font, glyph, 2 * cell) is None, glyph
    for glyph in "ｱｲｳ":  # halfwidth katakana: one column, narrow ink
        assert backend._solo_fit(ns_font, glyph, cell) is None, glyph


# --- set_tray image loading -------------------------------------------------

def _write_png(path, size, rgba=(0, 0, 0, 255)):
    """Minimal solid-color RGBA PNG, enough for NSImage to load."""
    import struct
    import zlib

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(
            ">I", zlib.crc32(body))

    raw = b"".join(b"\x00" + bytes(rgba) * size for _ in range(size))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def test_tray_image_template_naming_convention():
    # AppKit's imageNamed: rule, applied to paths: "Template" stem suffix,
    # judged before the @2x scale suffix.
    assert _tray_image_is_template("/a/MenuExtraTemplate.png")
    assert _tray_image_is_template("/a/MenuExtraTemplate@2x.png")
    assert not _tray_image_is_template("/a/icon.png")
    assert not _tray_image_is_template("/a/icon@2x.png")
    assert not _tray_image_is_template("/a/Template-notes.png")  # prefix only
    assert _tray_image_2x_path("/a/icon.png") == "/a/icon@2x.png"


def test_load_tray_image_applies_template_and_2x_sibling(tmp_path):
    _write_png(tmp_path / "MenuExtraTemplate.png", 18)
    _write_png(tmp_path / "MenuExtraTemplate@2x.png", 36)
    image = _load_tray_image(str(tmp_path / "MenuExtraTemplate.png"))
    assert image is not None
    assert image.isTemplate()
    # The point size stays the 1x size; the @2x file rides along as a second
    # representation at that same point size, so AppKit picks it on Retina.
    assert (image.size().width, image.size().height) == (18.0, 18.0)
    assert len(image.representations()) == 2
    assert all((rep.size().width, rep.size().height) == (18.0, 18.0)
               for rep in image.representations())


def test_load_tray_image_plain_png_is_not_template(tmp_path):
    _write_png(tmp_path / "icon.png", 16)
    image = _load_tray_image(str(tmp_path / "icon.png"))
    assert image is not None
    assert not image.isTemplate()
    assert len(image.representations()) == 1


def test_load_tray_image_missing_file_returns_none(tmp_path):
    assert _load_tray_image(str(tmp_path / "nope.png")) is None


def test_load_tray_image_svg_vector_template(tmp_path):
    # NSImage loads SVG natively on macOS 11+, so a "…Template.svg" gives a
    # resolution-independent template image — no @2x sibling needed (and the
    # rep reports no fixed pixel size; it rasterizes on demand at any scale).
    (tmp_path / "MenuExtraTemplate.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18">'
        '<rect width="18" height="18"/></svg>')
    image = _load_tray_image(str(tmp_path / "MenuExtraTemplate.svg"))
    assert image is not None
    assert image.isTemplate()
    assert (image.size().width, image.size().height) == (18.0, 18.0)
    assert len(image.representations()) == 1


# --- native menu: key equivalents stay display-only --------------------------
#
# A puikit MenuItem.shortcut is a display hint; the app owns key dispatch
# (_NonFiringMenu). But an active app's menu-bar dispatch can fire an item
# from AppKit's cached equivalent table without consulting that override, so
# _MenuResponder.fire_ re-routes an activation carried by the item's own chord
# back to the app's key handling. These cover that routing decision.


class _FakeKeyEvent:
    """Stands in for the NSEvent _current_key_event returns: fire_'s matching
    only reads charactersIgnoringModifiers() and modifierFlags()."""

    def __init__(self, chars, flags):
        self._chars = chars
        self._flags = flags

    def charactersIgnoringModifiers(self):
        return self._chars

    def modifierFlags(self):
        return self._flags


def _menu_fixture(forward=None, shortcut="Command-Shift-C"):
    """A responder plus one registered NSMenuItem carrying ``shortcut``.
    Returns (responder, ns_item, activated) where ``activated`` records the
    puikit item's on_select firing."""
    from puikit.backends import _macos_menu
    from puikit.menu import Menu, MenuItem

    activated = []
    menu = Menu(MenuItem("Copy", on_select=lambda: activated.append(True),
                         shortcut=shortcut))
    ns_menu, responder = _macos_menu.build_popup_menu(menu)
    responder._forward_key = forward
    return responder, ns_menu.itemArray()[0], activated


def test_menu_fire_forwards_its_own_key_equivalent(monkeypatch):
    from AppKit import NSEventModifierFlagCommand, NSEventModifierFlagShift

    from puikit.backends import _macos_menu

    forwarded = []
    responder, ns_item, activated = _menu_fixture(forward=forwarded.append)
    chord = _FakeKeyEvent("C", NSEventModifierFlagCommand | NSEventModifierFlagShift)
    monkeypatch.setattr(_macos_menu, "_current_key_event", lambda: chord)
    responder.fire_(ns_item)
    assert forwarded == [chord]
    assert activated == []


def test_menu_fire_activates_on_mouse_selection(monkeypatch):
    from puikit.backends import _macos_menu

    forwarded = []
    responder, ns_item, activated = _menu_fixture(forward=forwarded.append)
    # A mouse activation has no keyDown as the current event.
    monkeypatch.setattr(_macos_menu, "_current_key_event", lambda: None)
    responder.fire_(ns_item)
    assert activated == [True]
    assert forwarded == []


def test_menu_fire_activates_on_return_over_open_menu(monkeypatch):
    from puikit.backends import _macos_menu

    forwarded = []
    responder, ns_item, activated = _menu_fixture(forward=forwarded.append)
    # Keyboard navigation of an OPEN menu ends in a Return keyDown — a real
    # interactive selection, which must keep activating (it does not match the
    # item's own equivalent).
    monkeypatch.setattr(_macos_menu, "_current_key_event",
                        lambda: _FakeKeyEvent("\r", 0))
    responder.fire_(ns_item)
    assert activated == [True]
    assert forwarded == []


def test_menu_fire_without_forwarder_always_activates(monkeypatch):
    from AppKit import NSEventModifierFlagCommand, NSEventModifierFlagShift

    from puikit.backends import _macos_menu

    # A popup's responder has no forwarder: even a matching chord activates
    # (an equivalent pressed while a popup is open is an interactive choice).
    responder, ns_item, activated = _menu_fixture(forward=None)
    chord = _FakeKeyEvent("C", NSEventModifierFlagCommand | NSEventModifierFlagShift)
    monkeypatch.setattr(_macos_menu, "_current_key_event", lambda: chord)
    responder.fire_(ns_item)
    assert activated == [True]


# --- native menu: the bar follows the Panel's modality -----------------------
#
# The OS bar is outside the Panel's layer stack, so a click on it never passes
# through dispatch_event: without a gate, every item goes on driving the file
# list under an open dialog (xefm#388). Panel._menu_bar_active is what the
# responder asks here.


def test_menu_bar_items_go_inert_when_the_gate_says_so(monkeypatch):
    from puikit.backends import _macos_menu
    from puikit.menu import Menu, MenuItem

    active = {"value": True}
    activated = []
    menu = Menu(MenuItem("File", submenu=Menu(
        MenuItem("New", on_select=lambda: activated.append(True)))))
    main, responder = _macos_menu.build_menu_bar(
        menu, "App", is_active=lambda: active["value"])
    # Index 0 is the standard application menu; the bar's own entries follow.
    ns_item = main.itemAtIndex_(1).submenu().itemAtIndex_(0)
    monkeypatch.setattr(_macos_menu, "_current_key_event", lambda: None)
    assert responder.validateMenuItem_(ns_item) is True

    active["value"] = False
    assert responder.validateMenuItem_(ns_item) is False  # greys out whole
    responder.fire_(ns_item)
    assert activated == []  # ... and refuses to fire if AppKit asks anyway

    active["value"] = True
    responder.fire_(ns_item)
    assert activated == [True]


def test_inert_menu_bar_still_forwards_its_key_equivalent(monkeypatch):
    from AppKit import NSEventModifierFlagCommand, NSEventModifierFlagShift

    from puikit.backends import _macos_menu

    # The chord is the app's, not the menu's (shortcuts are display-only), so
    # an inert bar must hand it back rather than swallow it: the keystroke
    # belongs to whatever modal layer made the bar inert in the first place.
    forwarded = []
    responder, ns_item, activated = _menu_fixture(forward=forwarded.append)
    responder._is_active = lambda: False
    chord = _FakeKeyEvent("C", NSEventModifierFlagCommand | NSEventModifierFlagShift)
    monkeypatch.setattr(_macos_menu, "_current_key_event", lambda: chord)
    responder.fire_(ns_item)
    assert forwarded == [chord]
    assert activated == []


def test_popup_menu_is_never_gated(monkeypatch):
    from puikit.backends import _macos_menu

    # A context menu is raised by whatever surface is already on top, so its
    # responder carries no gate at all.
    responder, ns_item, activated = _menu_fixture(forward=None)
    assert responder._is_active is None
    monkeypatch.setattr(_macos_menu, "_current_key_event", lambda: None)
    responder.fire_(ns_item)
    assert activated == [True]


def test_popup_menu_draws_the_pending_frame_before_it_opens(monkeypatch):
    # present() only marks the view dirty, and the menu's tracking loop holds
    # the UI thread: without a draw first, a right-click that moved the cursor
    # left the old frame on screen for as long as the menu was open.
    from puikit.backends import _macos_menu

    calls = []

    class _View:
        def displayIfNeeded(self):
            calls.append("draw")

    class _Menu:
        def popUpMenuPositioningItem_atLocation_inView_(self, item, point, view):
            calls.append("popup")

    monkeypatch.setattr(_macos_menu, "build_popup_menu", lambda menu: (_Menu(), None))
    backend = MacOSBackend()
    backend._view = _View()
    backend.popup_menu(object(), 1.0, 2.0)
    assert calls == ["draw", "popup"]


def test_popup_menu_opens_in_the_window_it_was_asked_for_in(monkeypatch):
    # A secondary window's menu was placed by the main window's view, so it
    # opened elsewhere on the screen, or beside a hidden main window.
    from types import SimpleNamespace

    from puikit.backends import _macos_menu

    class _View:
        def displayIfNeeded(self):
            pass

    views = []

    class _Menu:
        def popUpMenuPositioningItem_atLocation_inView_(self, item, point, view):
            views.append(view)

    monkeypatch.setattr(_macos_menu, "build_popup_menu", lambda menu: (_Menu(), None))
    backend = MacOSBackend()
    backend._view, secondary = _View(), _View()
    with backend._window_scope(SimpleNamespace(view=secondary)):
        backend.popup_menu(object(), 1.0, 2.0)
    backend.popup_menu(object(), 1.0, 2.0)
    assert views == [secondary, backend._view]


def test_a_secondary_tray_click_without_a_menu_calls_on_click(monkeypatch):
    from types import SimpleNamespace

    from puikit.backends import macos_backend

    event = SimpleNamespace(type=lambda: macos_backend.NSEventTypeRightMouseUp,
                            modifierFlags=lambda: 0)
    monkeypatch.setattr(macos_backend, "NSApp", SimpleNamespace(currentEvent=lambda: event))
    backend = MacOSBackend()
    clicks = []
    backend._tray_on_click = lambda: clicks.append(1)
    backend._tray_clicked()
    assert clicks == [1]


# --- who gets the click that activates the application -----------------------


class TestTakesFirstClick:
    """``acceptsFirstMouse:``: the click that brings the application forward is
    either spent on activation (the macOS default) or also delivered as a press.
    A drag cannot start without that press, which is why a window full of
    draggable rows asks for it (xefm#431)."""

    def _main_view(self, style=None):
        """A view standing in for the main window's: no ``pk_window``, so it
        reads the style the backend was built with."""
        from Foundation import NSMakeRect
        view = _PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, 10, 10))
        view.backend = MacOSBackend(style=style)
        return view

    def test_default_spends_it_on_activation(self):
        # Unchanged for every app that did not ask: clicking a background window
        # brings it forward and presses nothing.
        assert self._main_view().acceptsFirstMouse_(None) is False

    def test_a_window_that_asked_takes_it(self):
        from puikit.backend import WindowStyle
        view = self._main_view(WindowStyle(takes_first_click=True))
        assert view.acceptsFirstMouse_(None) is True

    def test_a_window_that_never_activates_takes_it_regardless(self):
        # No activation to spend the click on: swallowing it would swallow every
        # click the overlay ever gets.
        from puikit.backend import WindowStyle
        view = self._main_view(WindowStyle(activates=False))
        assert view.acceptsFirstMouse_(None) is True

    def test_a_secondary_window_reads_its_own_style(self):
        # The handle carries the style of the window this view fills; the main
        # window's (default) style has no say over it.
        from types import SimpleNamespace

        from puikit.backend import WindowStyle
        view = self._main_view()
        view.pk_window = SimpleNamespace(
            window_style=WindowStyle(takes_first_click=True))
        assert view.acceptsFirstMouse_(None) is True


class TestOverlayInputWindow:
    """The real NSPanel, built through create_window (no event loop needed).

    Behaviour verified against a live session and asserted here as the
    properties AppKit ends up holding, so a refactor cannot quietly drop one.
    """

    @pytest.fixture
    def backend(self):
        from puikit.backend import WindowStyle
        b = MacOSBackend(activation_policy="accessory")
        b.open()
        b.main_window.hide()
        yield b, WindowStyle
        b.close()

    def test_display_only_is_not_a_panel(self, backend):
        from AppKit import NSPanel
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(activates=False))
        assert not isinstance(win.nswindow, NSPanel)

    def test_an_unrecognized_value_degrades_to_display_only(self, backend):
        from AppKit import NSPanel
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(
            activates=False, overlay_input="telepathy"))
        assert not isinstance(win.nswindow, NSPanel)

    def test_it_is_ignored_on_an_activating_window(self, backend):
        from AppKit import NSPanel
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(
            activates=True, overlay_input="keyboard"))
        assert not isinstance(win.nswindow, NSPanel)

    def test_panel_can_become_key_without_activating(self, backend):
        from AppKit import NSPanel
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(
            activates=False, overlay_input="keyboard"))
        assert isinstance(win.nswindow, NSPanel)
        # The mask needs a titled panel: a borderless one cannot become key.
        assert win.nswindow.canBecomeKeyWindow()
        assert win.nswindow.becomesKeyOnlyIfNeeded() is False
        # Or a utility panel hides itself whenever the app is not active,
        # which for this window is always.
        assert win.nswindow.hidesOnDeactivate() is False

    @pytest.mark.parametrize("overlay_input", ["none", "mouse", "keyboard"])
    def test_only_a_topmost_window_floats(self, backend, overlay_input):
        # AppKit makes a utility panel float unless told otherwise.
        from AppKit import NSFloatingWindowLevel, NSNormalWindowLevel
        b, WindowStyle = backend
        for topmost, level in ((False, NSNormalWindowLevel), (True, NSFloatingWindowLevel)):
            win = b.create_window(20, 4, style=WindowStyle(
                topmost=topmost, activates=False, overlay_input=overlay_input))
            assert win.nswindow.level() == level

    def test_on_demand_leaves_the_keyboard_alone(self, backend):
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(
            activates=False, overlay_input="mouse"))
        assert win.nswindow.becomesKeyOnlyIfNeeded() is True
        assert not win.nswindow.isKeyWindow()

    def test_frameless_panel_hides_the_forced_title_bar(self, backend):
        from AppKit import NSWindowTitleHidden
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(
            frameless=True, activates=False, overlay_input="keyboard"))
        ns = win.nswindow
        assert ns.titlebarAppearsTransparent()
        assert ns.titleVisibility() == NSWindowTitleHidden
        # Full-size content also puts the content rect back to the frame
        # rect, so a frameless panel measures like a frameless window.
        assert (ns.contentView().frame().size.height
                == ns.frame().size.height)

    def test_a_click_leaves_the_keys_where_they_are(self, backend):
        # The view takes text input, which is AppKit's reason to make a
        # becomesKeyOnlyIfNeeded panel key on a click. A "mouse" window has to
        # say no, or a click on a button takes the keys from the application
        # underneath (Yorozu's approval card did).
        b, WindowStyle = backend
        mouse = b.create_window(20, 4, style=WindowStyle(
            activates=False, overlay_input="mouse"))
        keyboard = b.create_window(20, 4, style=WindowStyle(
            activates=False, overlay_input="keyboard"))
        assert mouse.view.needsPanelToBecomeKey() is False
        assert keyboard.view.needsPanelToBecomeKey() is True

    def test_a_never_key_window_tracks_always(self, backend):
        from AppKit import NSTrackingActiveAlways
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(
            activates=False, overlay_input="mouse"))
        win.view.updateTrackingAreas()
        areas = win.view.trackingAreas()
        assert areas, "a window that is never key still needs cursor updates"
        assert all(a.options() & NSTrackingActiveAlways for a in areas)


class TestPointerShapeIsPerWindow:
    """Each window's Panel pushes a pointer shape once per frame from its own
    hover state. One shared slot meant two open windows overwrote each other
    every frame — a chooser popup's I-beam against the console's arrow — and
    the pointer visibly flickered."""

    @pytest.fixture
    def backend(self):
        from puikit.backend import WindowStyle
        b = MacOSBackend(activation_policy="accessory")
        b.open()
        b.main_window.hide()
        yield b, WindowStyle
        b.close()

    def test_each_window_keeps_its_own_shape(self, backend):
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(activates=False))
        with b._window_scope(None):
            b.set_pointer_shape("text")
        with b._window_scope(win):
            b.set_pointer_shape("pointer")
        assert b._pointer_cursors[None][0] == "text"
        assert b._pointer_cursors[win][0] == "pointer"

    def test_a_background_window_does_not_move_the_pointer(self, backend):
        from AppKit import NSCursor
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(activates=False))
        with b._window_scope(None):                 # the console wants an I-beam
            b.set_pointer_shape("text")
        b._cursor_window = win                      # pointer is over the popup
        with b._window_scope(win):
            b.set_pointer_shape("pointer")
        before = NSCursor.currentCursor()
        with b._window_scope(None):                 # ...the console renders again
            b.set_pointer_shape(None)
        assert NSCursor.currentCursor() == before, \
            "a render in another window changed the pointer under this one"
        # ...and the console's own request is still remembered for later.
        assert b._pointer_cursors[None][0] is None

    def test_the_window_under_the_pointer_applies_immediately(self, backend):
        from AppKit import NSCursor
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(activates=False))
        b._cursor_window = win
        with b._window_scope(win):
            b.set_pointer_shape("text")
        assert NSCursor.currentCursor() == NSCursor.IBeamCursor()

    def test_leaving_a_window_stops_it_owning_the_pointer(self, backend):
        from puikit.backends.macos_backend import _NO_CURSOR_WINDOW
        b, WindowStyle = backend
        win = b.create_window(20, 4, style=WindowStyle(activates=False))
        b._cursor_window = win
        win.view.mouseExited_(None)
        assert b._cursor_window is _NO_CURSOR_WINDOW


class TestScreenMarkers:
    """Rectangles drawn on the screen over other applications. An intent, not
    a window: asking instead for a *transparent window* would have made this
    macOS-only, because per-pixel alpha on Windows is a change to how the
    backend presents every frame rather than a style flag."""

    @pytest.fixture
    def backend(self):
        b = MacOSBackend(activation_policy="accessory")
        b.open()
        b.main_window.hide()
        yield b
        b.close()

    def test_a_mark_is_not_hit_tested_and_paints_no_background(self, backend):
        """The three properties that make it a mark rather than a window: a
        click reaches what it points at, the screen shows through, and there
        is no shadow - macOS derives that from the alpha channel, so a window
        painting nothing has one that trails the previous frame when moved."""
        mark = backend.mark_screen(300, 300, 200, 100)
        window = mark._window
        assert window.ignoresMouseEvents()
        assert not window.isOpaque()
        assert not window.hasShadow()
        mark.close()

    def test_it_follows_the_user_between_desktops(self, backend):
        """What it points at is on the screen in front of them, not on the
        desktop the mark happened to be made on."""
        from AppKit import NSWindowCollectionBehaviorCanJoinAllSpaces
        mark = backend.mark_screen(300, 300, 200, 100)
        assert (mark._window.collectionBehavior()
                & NSWindowCollectionBehaviorCanJoinAllSpaces)
        mark.close()

    def test_a_size_given_is_the_size_used(self, backend):
        mark = backend.mark_screen(300, 300, 240, 120)
        frame = mark._window.frame()
        assert (frame.size.width, frame.size.height) == (240, 120)
        mark.close()

    def test_without_a_size_it_fits_its_text(self, backend):
        from puikit import Style
        short = backend.mark_screen(300, 300, text="A",
                                    style=Style(fg=(255, 255, 255)))
        long = backend.mark_screen(300, 400, text="A much longer label",
                                   style=Style(fg=(255, 255, 255)))
        assert long._window.frame().size.width > short._window.frame().size.width
        assert short._window.frame().size.width > 0
        short.close()
        long.close()

    def test_max_width_is_what_opts_into_wrapping(self, backend):
        """Without a width there is nothing to wrap to, so the only line
        breaks are the ones in the text."""
        text = ("A tooltip long enough that it has to wrap somewhere sensible "
                "rather than run off the edge of the screen.")
        unwrapped = backend.mark_screen(300, 300, text=text)
        wrapped = backend.mark_screen(300, 400, text=text, max_width=220)
        assert wrapped._window.frame().size.width <= 220
        assert unwrapped._window.frame().size.width > 220
        assert (wrapped._window.frame().size.height
                > unwrapped._window.frame().size.height), "it should grow down"
        unwrapped.close()
        wrapped.close()

    def test_a_newline_breaks_a_line_without_any_width(self, backend):
        one = backend.mark_screen(300, 300, text="one")
        two = backend.mark_screen(300, 400, text="one\ntwo")
        assert (two._window.frame().size.height
                > one._window.frame().size.height)
        one.close()
        two.close()

    def test_it_can_be_moved(self, backend):
        """Animating a mark is this in a loop; nothing fades, because opacity
        over time is what a backend without per-pixel alpha cannot do."""
        mark = backend.mark_screen(300, 300, 200, 100)
        mark.set_rect(500, 300, 200, 100)
        assert mark._window.frame().origin.x == 500
        mark.close()

    def test_closing_is_idempotent(self, backend):
        mark = backend.mark_screen(300, 300, 200, 100)
        mark.close()
        assert mark.closed
        mark.close()
        assert mark.closed

    def test_a_timeout_closes_it(self, backend):
        mark = backend.mark_screen(300, 300, 200, 100, timeout=0.01)
        assert not mark.closed
        assert mark._cancel_timeout is not None
        mark.close()

    def test_resizing_re_wraps_the_text(self, backend):
        """A width is a width whenever it arrives. Without this a mark
        resized narrower keeps lines that no longer fit inside it."""
        text = ("A tooltip long enough that it has to wrap somewhere sensible "
                "rather than run off the edge of the screen.")
        mark = backend.mark_screen(300, 300, text=text, max_width=400)
        wide = len(mark._spec["lines"])
        mark.set_rect(300, 300, 200, None)
        assert len(mark._spec["lines"]) > wide
        assert mark._window.frame().size.width == 200
        mark.close()

    def test_re_wrapping_is_skipped_when_the_width_has_not_changed(self,
                                                                  backend):
        """set_rect is what an animation calls every frame."""
        mark = backend.mark_screen(300, 300, text="one two three",
                                   max_width=200)
        before = mark._spec["lines"]
        mark.set_rect(400, 300)
        assert mark._spec["lines"] is before
        mark.close()

    def test_closing_the_backend_takes_the_marks_off_the_screen(self):
        """They are floating windows of their own: a backend that stopped
        without closing them would leave rectangles painted over the user's
        screen with nothing left to remove them."""
        b = MacOSBackend(activation_policy="accessory")
        b.open()
        b.main_window.hide()
        mark = b.mark_screen(300, 300, 200, 100)
        b.close()
        assert mark.closed

    def _components(self, colour):
        return (colour.redComponent(), colour.greenComponent(),
                colour.blueComponent())

    def test_a_flash_starts_brighter_than_what_was_asked_for(self, backend):
        """Colour, not opacity: a fade needs per-pixel alpha, which is what a
        backend can lack, while puikit already treats a colour flash as what
        a highlight degrades to where it cannot composite."""
        from puikit import Style
        plain = backend.mark_screen(300, 300, 200, 100,
                                    style=Style(fg=(200, 40, 40)))
        flashing = backend.mark_screen(300, 500, 200, 100,
                                       style=Style(fg=(200, 40, 40)),
                                       flash=True)
        settled = self._components(plain._spec["fg"])
        started = self._components(flashing._spec["fg"])
        assert all(a >= b for a, b in zip(started, settled))
        assert started != settled
        plain.close()
        flashing.close()

    def test_a_flash_settles_on_the_colour_that_was_asked_for(self, backend):
        import time as _time
        from puikit import Style
        from puikit.backends import macos_backend

        mark = backend.mark_screen(300, 300, 200, 100,
                                   style=Style(fg=(200, 40, 40)), flash=True)
        # Run the tick past the end rather than sleeping through it.
        _time.sleep(macos_backend._MARK_FLASH_SECONDS + 0.01)
        backend._tick_callbacks = [cb for cb in backend._tick_callbacks if cb()]
        assert self._components(mark._spec["fg"]) == pytest.approx(
            (200 / 255, 40 / 255, 40 / 255), abs=0.01)
        mark.close()

    def test_a_mark_that_is_closed_mid_flash_stops_ticking(self, backend):
        """Otherwise the tick keeps waking the backend to repaint a window
        that is not on the screen any more."""
        from puikit import Style
        before = list(backend._tick_callbacks)
        mark = backend.mark_screen(300, 300, 200, 100,
                                   style=Style(fg=(200, 40, 40)), flash=True)
        added = [cb for cb in backend._tick_callbacks if cb not in before]
        assert added, "the flash registered no tick"
        mark.close()
        assert all(cb() is False for cb in added)


    def test_the_backend_knows_what_is_on_screen(self, backend):
        mark = backend.mark_screen(300, 300, 200, 100)
        assert mark in backend._markers
        mark.close()
        assert mark not in backend._markers

    def test_a_mark_above_a_window_keeps_to_its_window(self):
        """In a process of its own: the window server hears of a window from
        the run loop, which would also draw the views that earlier tests left
        behind."""
        import subprocess
        import sys
        done = subprocess.run([sys.executable, "-c", _MARK_ABOVE],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr


#: Two ordinary windows, `front` over `back`, and marks made for `back`.
_MARK_ABOVE = """
import time
import Quartz
from AppKit import NSMakeRect, NSWindow
from Foundation import NSDate, NSRunLoop
from puikit.backends.macos_backend import MacOSBackend

backend = MacOSBackend(activation_policy="accessory")
backend.open()
backend.main_window.hide()

def window(x):
    made = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(x, 300, 120, 80), 0, 2, False)
    made.setReleasedWhenClosed_(False)
    made.orderFrontRegardless()
    return made

back, front = window(300), window(350)

def order():
    named = {w.windowNumber(): name for w, name in
             ((back, "back"), (front, "front"), (mark and mark._window, "mark")) if w}
    listed = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, 0)
    return [named[i["kCGWindowNumber"]] for i in listed if i["kCGWindowNumber"] in named]

def until(wanted):
    deadline = time.monotonic() + 5
    while True:
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(0.02))
        if order() == wanted:
            return
        assert time.monotonic() < deadline, (order(), wanted)

mark = None
until(["front", "back"])
# The window in front covers the mark, as it covers the window.
mark = backend.mark_screen(300, 300, 120, 80, above=back.windowNumber())
until(["front", "mark", "back"])
# A window that comes forward leaves its mark behind, until restack().
back.orderFrontRegardless()
until(["back", "front", "mark"])
mark.restack()
until(["mark", "back", "front"])
# Ordering above a window that is gone would put the mark above them all.
back.orderOut_(None)
until(["mark", "front"])
mark.restack()
until(["front"])
back.orderFrontRegardless()
until(["back", "front"])
mark.restack()
until(["mark", "back", "front"])
# A window that does not exist gets no mark on the screen.
mark.close()
mark = backend.mark_screen(300, 300, 120, 80, above=999999999)
assert not mark.closed
until(["back", "front"])
"""


def test_tray_badge_is_a_coloured_backing_under_a_template_image(tmp_path):
    """The badge is a subview under the status item's image, not pixels in
    it: the image stays a template, drawn white over the colour, and keeps
    its place. Shown, recolored, and removed per call."""
    image = tmp_path / "MarkTemplate.png"
    _write_png(image, 18)
    backend = MacOSBackend()
    try:
        backend.set_tray(image=str(image), badge=(230, 40, 40))
        button = backend._status_item.button()
        assert button.image().isTemplate()
        badge = backend._tray_badge
        assert badge is not None and badge.superview() == button
        assert badge.image() is button.image(), "the same image, white on the colour"
        assert badge.contentTintColor() is not None
        backend.set_tray_highlighted(True)
        assert list(button.subviews()[:2]) == [backend._tray_pill, badge], "the pill under it"
        backend.set_tray(image=str(image), badge=(40, 120, 230))
        assert backend._tray_badge is badge, "recolored in place"
        backend.set_tray(image=str(image))
        assert backend._tray_badge is None and badge.superview() is None
    finally:
        backend.set_tray()          # remove the status item


def test_tray_badge_blinks_and_the_item_shows_it_is_busy(tmp_path):
    """The badge pulses by Core Animation until told not to; the busy bar is
    a subview with a stroke going along it, kept through set_tray calls."""
    image = tmp_path / "MarkTemplate.png"
    _write_png(image, 18)
    backend = MacOSBackend()
    try:
        backend.set_tray(image=str(image), badge=(255, 149, 0))
        backend.set_tray_blinking(True)
        layer = backend._tray_badge.layer()
        assert layer.animationForKey_("blink") is not None
        backend.set_tray(image=str(image), badge=(255, 149, 0))
        assert backend._tray_badge.layer().animationForKey_("blink") is not None, "kept"
        backend.set_tray_blinking(False)
        assert backend._tray_badge.layer().animationForKey_("blink") is None
        backend.set_tray_busy(True)
        bar = backend._tray_bar
        assert bar is not None and bar.superview() == backend._status_item.button()
        stroke = bar.layer().sublayers()[0]
        assert stroke.animationForKey_("sweep") is not None
        backend.set_tray(image=str(image))
        assert backend._tray_bar is bar, "busy until told otherwise"
        backend.set_tray_busy(False)
        assert backend._tray_bar is None and bar.superview() is None
    finally:
        backend.set_tray()


def test_set_tray_image_swaps_the_image_and_keeps_the_rest(tmp_path):
    """For animation: the menu, tooltip and badge set_tray stated stay; only
    the image changes, and each frame is loaded once."""
    from puikit import Menu, MenuItem

    first = tmp_path / "AFrameTemplate.png"
    second = tmp_path / "BFrameTemplate.png"
    _write_png(first, 18)
    _write_png(second, 18)
    backend = MacOSBackend()
    try:
        backend.set_tray(menu=Menu(MenuItem("Quit")), tooltip="probe",
                         image=str(first), badge=(230, 40, 40))
        button = backend._status_item.button()
        menu = backend._status_item.menu()
        backend.set_tray_image(str(second))
        swapped = button.image()
        assert swapped is not None and swapped.isTemplate()
        backend.set_tray_image(str(first))
        backend.set_tray_image(str(second))
        assert button.image() is swapped, "loaded once, reused"
        assert backend._status_item.menu() is menu
        assert button.toolTip() == "probe"
        assert backend._tray_badge is not None
        assert backend._tray_badge.image() is swapped, "the badge shows the frame too"
    finally:
        backend.set_tray()


def test_set_tray_while_its_menu_is_open_keeps_the_menu_on_show(tmp_path):
    """An app that states the tray again from a timer while the item's menu
    is open must not take that menu off the item and let it go: AppKit, still
    showing it, touched it freed (Yorozu crashed in
    accessibilityPopUpMenuCreated). The new menu waits for the next click."""
    from puikit import Menu, MenuItem

    image = tmp_path / "ItemTemplate.png"
    _write_png(image, 18)
    backend = MacOSBackend()
    try:
        backend.set_tray(image=str(image), menu=Menu(MenuItem("First")),
                         on_click=lambda: None)
        shown, responder = backend._tray_ns_menu, backend._tray_responder
        # As _tray_clicked has it while performClick runs: the menu on show.
        backend._tray_open = (shown, responder)
        backend._status_item.setMenu_(shown)
        backend.set_tray(image=str(image), menu=Menu(MenuItem("Second")),
                         on_click=lambda: None)
        assert backend._status_item.menu() is shown
        assert backend._tray_open == (shown, responder)
        assert backend._tray_ns_menu is not shown          # the next click's
        assert backend._tray_ns_menu.itemAtIndex_(0).title() == "Second"
        backend._tray_open = None
        backend.set_tray(image=str(image), menu=Menu(MenuItem("Third")),
                         on_click=lambda: None)
        assert backend._status_item.menu() is None          # closed: off again
    finally:
        backend.set_tray()


def test_set_tray_image_without_an_item_does_nothing(tmp_path):
    backend = MacOSBackend()
    backend.set_tray_image(str(tmp_path / "missing.png"))
    assert backend._status_item is None


def test_main_window_active_needs_a_window():
    assert MacOSBackend().main_window.is_active() is False


# --- one line box for the two default faces (docs/font_system.md §3.1) -------


def _paired(mono, ui, size=40.0):
    backend = MacOSBackend(base_font=Font(family=mono, size=size, monospace=True),
                           ui_font=Font(family=ui))
    backend._init_fonts()
    return backend


def _own_line(ns_font):
    import math
    return math.ceil(ns_font.ascender() - ns_font.descender() + ns_font.leading())


@pytest.mark.parametrize("mono, ui", [
    (None, None),                   # the bundled, metrics-matched Noto pair
    ("Menlo", "Helvetica"),         # UI face shorter in both ascent and descent
    ("Courier New", "Georgia"),     # UI face the taller one
])
def test_default_faces_share_one_baseline(mono, ui):
    """The mono and UI default faces put their baselines on the same pixel row,
    and the unit is tall enough for either face's own line."""
    import macos_ink as ink

    backend = _paired(mono, ui)
    grid = ink.baseline_row(backend, "H", Style())
    flow = ink.baseline_row(backend, "H", Style(font=Font()))
    assert abs(grid - flow) <= 1, (grid, flow)
    assert backend._base_h >= _own_line(backend._fonts[TextAttribute.NORMAL])
    assert backend._base_h >= _own_line(backend.resolve_font(Font()))


def test_matched_pair_keeps_the_mono_unit():
    """For the bundled Noto pair the shared box is the mono face's own line:
    nothing about the base unit or where the grid baseline sits changes."""
    backend = _paired(None, None)
    assert backend._base_h == _own_line(backend._fonts[TextAttribute.NORMAL])


def test_default_faces_answer_the_shared_metrics():
    backend = _paired("Courier New", "Georgia")
    mono = backend.font_metrics(Style(font=Font(monospace=True)))
    ui = backend.font_metrics(Style(font=Font()))
    assert mono == ui
    assert mono.ascent + mono.descent == pytest.approx(1.0)
    assert backend.measure_line_height(Style(font=Font())) == 1.0
    bold_ui = Style(attr=TextAttribute.BOLD, font=Font())
    assert backend.measure_line_height(bold_ui) == 1.0
    assert backend.font_metrics(bold_ui) == ui


def test_a_face_of_its_own_keeps_its_metrics():
    """A sized or named face is not part of the shared box: it measures its
    own line."""
    backend = _paired("Courier New", "Georgia")
    assert backend.measure_line_height(Style(font=Font(size=80.0))) > 1.5
    named = backend.font_metrics(Style(font=Font(family="Georgia")))
    assert named != backend.font_metrics(Style(font=Font()))


class _FakeNotificationCenter:
    """Answers the authorization request as told, on the spot."""

    def __init__(self, granted):
        self.granted = granted
        self.requests = []

    def requestAuthorizationWithOptions_completionHandler_(self, _options, handler):
        handler(self.granted, None)

    def addNotificationRequest_withCompletionHandler_(self, request, _handler):
        self.requests.append(request)


@pytest.fixture
def notifying(monkeypatch):
    """A backend with a fake notification center; callAfter runs at once."""
    pytest.importorskip("UserNotifications")
    from puikit.backends import macos_backend

    monkeypatch.setattr(macos_backend.AppHelper, "callAfter",
                        lambda callback, *args: callback(*args))

    def make(granted=True):
        backend = MacOSBackend()
        backend._notification_center_object = _FakeNotificationCenter(granted)
        return backend, backend._notification_center_object

    return make


def test_a_click_on_a_notification_runs_its_on_click_once(notifying):
    backend, center = notifying()
    clicks = []
    assert backend.post_notification("Saved", "report.csv", on_click=lambda: clicks.append(1))
    identifier = str(center.requests[0].identifier())
    backend._notification_clicked(identifier)
    backend._notification_clicked(identifier)
    assert clicks == [1]


def test_a_click_on_a_notification_nobody_holds_does_nothing(notifying):
    backend, _center = notifying()
    backend._notification_clicked("from before this process started")


def test_the_oldest_on_click_goes_past_the_limit(notifying):
    from puikit.backends.macos_backend import _MAX_NOTIFICATION_CLICKS

    backend, center = notifying()
    clicks = []
    for n in range(_MAX_NOTIFICATION_CLICKS + 1):
        backend.post_notification("Saved", on_click=lambda n=n: clicks.append(n))
    backend._notification_clicked(str(center.requests[0].identifier()))
    backend._notification_clicked(str(center.requests[1].identifier()))
    assert clicks == [1]


def test_a_refusal_posts_nothing_and_shows_as_false_from_the_next_call(notifying):
    backend, center = notifying(granted=False)
    assert backend.post_notification("First") is True
    assert center.requests == []
    clicks = []
    assert backend.post_notification("Second", on_click=lambda: clicks.append(1)) is False
    assert center.requests == []
    assert backend._notification_clicks == {}


def test_a_permission_given_since_is_seen_by_the_next_call_not_this_one(notifying):
    """What a call returns stays true of what becomes of its notification."""
    backend, center = notifying(granted=False)
    backend.post_notification("First")
    center.granted = True
    assert backend.post_notification("Second") is False
    assert center.requests == []
    assert backend.post_notification("Third") is True
    assert len(center.requests) == 1


def _key_view(monkeypatch):
    """A text-input view whose dispatched events and input-context hand-offs
    are recorded."""
    view, _spy = _view_with_spy()
    view.backend._text_input_active = True
    got, interpreted = [], []
    view.backend._dispatch = got.append
    monkeypatch.setattr(view, "interpretKeyEvents_", lambda evs: interpreted.extend(evs),
                        raising=False)
    return view, got, interpreted


def _key(chars, plain, flags, code):
    from AppKit import NSEvent, NSEventTypeKeyDown
    return NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
        NSEventTypeKeyDown, (0, 0), flags, 0, 0, None, chars, plain, False, code)


def test_a_ctrl_chord_in_text_input_is_a_key_not_text(monkeypatch):
    # Through the input context Cocoa swallows Ctrl-Q (its "insert the next key
    # literally") and turns an unbound chord into a bare control character; a
    # terminal widget lost both (xefm#900). A Ctrl chord outside a composition
    # goes straight to a KEY event instead.
    from AppKit import NSEventModifierFlagControl
    view, got, interpreted = _key_view(monkeypatch)
    view.keyDown_(_key("\x11", "q", NSEventModifierFlagControl, 12))
    view.keyDown_(_key("\x03", "c", NSEventModifierFlagControl, 8))
    assert interpreted == []
    assert [(e.key, e.modifiers) for e in got] == [
        ("q", frozenset({"ctrl"})), ("c", frozenset({"ctrl"}))]


def test_a_ctrl_chord_during_a_composition_stays_the_imes(monkeypatch):
    # A Japanese IME converts with Ctrl-J / K / L while composing.
    from AppKit import NSEventModifierFlagControl
    view, got, interpreted = _key_view(monkeypatch)
    view._ensure_ime_state()
    view.marked_text = "にほんご"
    view.keyDown_(_key("\x0a", "j", NSEventModifierFlagControl, 38))
    assert got == [] and len(interpreted) == 1


def test_plain_typing_in_text_input_still_goes_through_the_input_context(monkeypatch):
    view, got, interpreted = _key_view(monkeypatch)
    view.keyDown_(_key("a", "a", 0, 0))
    assert got == [] and len(interpreted) == 1


class _KeyWindow:
    """A stand-in for the view's window: key, with ``responder`` first."""

    def __init__(self, responder, key=True):
        self.responder, self.key = responder, key

    def isKeyWindow(self):
        return self.key

    def firstResponder(self):
        return self.responder


def test_ctrl_tab_is_taken_as_a_key_equivalent(monkeypatch):
    # An active app's Ctrl-Tab never reaches keyDown: AppKit offers it to the
    # views as a key equivalent and, declined, spends it on the key-view loop
    # (xefm#1019: a browser's tab switch did nothing). The view takes it there.
    from AppKit import NSEventModifierFlagControl, NSEventModifierFlagShift
    view, got, _interpreted = _key_view(monkeypatch)
    monkeypatch.setattr(view, "window", lambda: _KeyWindow(view), raising=False)
    assert view.performKeyEquivalent_(_key("\t", "\t", NSEventModifierFlagControl, 48))
    assert view.performKeyEquivalent_(
        _key("\x19", "\x19", NSEventModifierFlagControl | NSEventModifierFlagShift, 48))
    assert [(e.key, e.modifiers) for e in got] == [
        ("tab", frozenset({"ctrl"})), ("tab", frozenset({"ctrl", "shift"}))]


def test_other_key_equivalents_are_still_declined(monkeypatch):
    # The menu bar and keyDown keep everything else: a Command chord, a plain
    # Tab, and Ctrl-Tab in a window that is not the key one.
    from AppKit import NSEventModifierFlagCommand, NSEventModifierFlagControl
    view, got, _interpreted = _key_view(monkeypatch)
    monkeypatch.setattr(view, "window", lambda: _KeyWindow(view), raising=False)
    assert not view.performKeyEquivalent_(_key("c", "c", NSEventModifierFlagCommand, 8))
    assert not view.performKeyEquivalent_(_key("\t", "\t", 0, 48))
    assert not view.performKeyEquivalent_(
        _key("\t", "\t", NSEventModifierFlagControl | NSEventModifierFlagCommand, 48))
    monkeypatch.setattr(view, "window", lambda: _KeyWindow(view, key=False), raising=False)
    assert not view.performKeyEquivalent_(_key("\t", "\t", NSEventModifierFlagControl, 48))
    assert got == []


def test_items_macos_adds_to_a_menu_are_taken_out():
    # macOS adds AutoFill, Start Dictation and Emoji & Symbols to a menu
    # titled Edit, Enter Full Screen to one titled View: not the app's items.
    from AppKit import NSMenuItem

    from puikit.backends import _macos_menu
    from puikit.menu import Menu, MenuItem, SEPARATOR
    main, _responder = _macos_menu.build_menu_bar(
        Menu(MenuItem("Edit", submenu=Menu(MenuItem("Copy"), SEPARATOR, MenuItem("Paste")))),
        "App")
    edit = main.itemAtIndex_(1).submenu()
    assert edit.delegate() is edit
    edit.addItem_(NSMenuItem.separatorItem())
    edit.addItem_(NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Start Dictation…", "startDictation:", ""))
    edit.menuNeedsUpdate_(edit)
    titles = [edit.itemAtIndex_(i).title() for i in range(edit.numberOfItems())]
    assert titles == ["Copy", "", "Paste"]


def test_a_block_puts_on_the_display_list_what_its_calls_would():
    from puikit.panel import _Block
    from puikit.backend import Style
    from puikit.backends.macos_backend import MacOSBackend
    b = MacOSBackend()
    b._back = []
    block = _Block((("fill_rect", (0, 0, 10, 1, Style(bg=(1, 2, 3))), {}),
                    ("draw_text", (1, 0, "ab", Style(fg=(9, 9, 9))), {}),
                    ("fill_rect", (0, 0, 2, 1, Style(bg=(4, 5, 6))), {"opacity": 0.5})), (10, 1), ())
    b.draw_block(block, 3.0, 4.0)
    assert b._back == [("fill", 3.0, 4.0, 10, 1, Style(bg=(1, 2, 3))),
                       ("text", 4.0, 4.0, "ab", Style(fg=(9, 9, 9))),
                       ("fill", 3.0, 4.0, 2, 1, Style(bg=(4, 5, 6)), 0.5)]


def test_cached_attr_string_builds_attrs_only_on_a_miss():
    # #204: the flow path passes a builder, so a kept string costs no colour or
    # paragraph-style construction on later frames.
    be = MacOSBackend()
    calls = []

    def build():
        calls.append(1)
        return {}

    first = be._cached_attr_string(("t204", "abc"), "abc", build)
    again = be._cached_attr_string(("t204", "abc"), "abc", build)
    assert again is first
    assert len(calls) == 1


# --- #200: runs drawn from a kept CTLine --------------------------------------

_W = (255, 255, 255)
_CTLINE_SPECIMENS = [
    ("Hello.txt", Style(fg=_W)),
    ("日本語ファイル.txt", Style(fg=_W)),
    ("太字の名前.md", Style(fg=_W, attr=TextAttribute.BOLD)),
    ("ok ★♡▶ ｶﾀｶﾅ", Style(fg=_W)),
    ("Dim, coloured", Style(fg=(200, 80, 30), attr=TextAttribute.DIM)),
    ("Hello 日本語 mixed.txt", Style(fg=_W, font=Font())),
    ("Bold 太字の名前", Style(fg=_W, font=Font(), attr=TextAttribute.BOLD)),
    ("Sized 日本 gy", Style(fg=_W, font=Font(size=20))),
    ("Small 日本 gy", Style(fg=_W, font=Font(size=11))),
    ("Courier gyp", Style(fg=_W, font=Font(family="Courier New", size=16))),
    ("Georgia gyp 日本", Style(fg=_W, font=Font(family="Georgia", size=15))),
    ("مرحبا hello", Style(fg=_W, font=Font())),
    # Kept with AppKit by _shaped_line; drawn the same either way.
    ("party 🎉 ok", Style(fg=_W, font=Font())),
    ("Italic name", Style(fg=_W, font=Font(), attr=TextAttribute.ITALIC)),
    ("Underlined", Style(fg=_W, font=Font(), attr=TextAttribute.UNDERLINE)),
    ("Struck", Style(fg=_W, attr=TextAttribute.STRIKETHROUGH)),
]


def _appkit_only(monkeypatch):
    """Make every run go through -drawAtPoint:, as before #200."""
    import puikit.backends.macos_backend as mb

    monkeypatch.setattr(mb, "_shaped_line", lambda ns_text, attrs: (None, 0.0))


@pytest.mark.parametrize("scale, offset", [(2.0, 0.0), (1.0, 0.0), (2.0, 0.25),
                                           (1.0, 0.5), (3.0, 0.0)])
def test_ctline_runs_match_appkit_pixel_for_pixel(monkeypatch, scale, offset):
    """A run drawn from its kept CTLine lands on exactly the pixels
    -drawAtPoint: puts it on: the baseline rule in _shaped_line is AppKit's."""
    import macos_ink as ink

    def draw(backend):
        for row, (text, style) in enumerate(_CTLINE_SPECIMENS):
            backend._render_text(1, row, text, style)

    size = dict(height=len(_CTLINE_SPECIMENS) * 32, scale=scale, offset=offset)
    kept = ink.font_only_backend()
    ctline = ink.flipped_pixels(lambda: draw(kept), **size)
    with monkeypatch.context() as m:
        _appkit_only(m)
        plain = ink.font_only_backend()
        appkit = ink.flipped_pixels(lambda: draw(plain), **size)
    assert ctline == appkit


@pytest.mark.parametrize("mono, ui", [("Menlo", "Helvetica"), ("Courier New", "Georgia")])
def test_ctline_runs_match_appkit_for_other_default_faces(monkeypatch, mono, ui):
    import macos_ink as ink

    def draw(backend):
        for row, size in enumerate(range(9, 31)):
            backend._render_text(1, row * 2, "Hgjy 日本", Style(fg=_W))
            backend._render_text(30, row * 2, "Hgjy 日本",
                                 Style(fg=_W, font=Font(size=size)))

    kept = _paired(mono, ui, size=14.0)
    ctline = ink.flipped_pixels(lambda: draw(kept), width=900, height=1500)
    with monkeypatch.context() as m:
        _appkit_only(m)
        plain = _paired(mono, ui, size=14.0)
        appkit = ink.flipped_pixels(lambda: draw(plain), width=900, height=1500)
    assert ctline == appkit


def test_ctline_kept_only_where_core_text_draws_the_same():
    import macos_ink as ink

    be = ink.font_only_backend()

    def line_of(text, style):
        be._attr_cache.clear()
        be._render_text(0, 0, text, style)
        (run,) = be._attr_cache.values()
        return run[1]

    assert line_of("plain", Style(font=Font())) is not None
    assert line_of("太字", Style(font=Font(), attr=TextAttribute.BOLD)) is not None
    for text, style in [
        ("party 🎉", Style(font=Font())),
        ("slanted", Style(font=Font(), attr=TextAttribute.ITALIC)),
        ("under", Style(font=Font(), attr=TextAttribute.UNDERLINE)),
        ("struck", Style(font=Font(), attr=TextAttribute.STRIKETHROUGH)),
    ]:
        assert line_of(text, style) is None, text


def test_a_view_without_a_window_handle_reads_it_quickly():
    # A miss on a PyObjC object searches the Objective-C selectors (about
    # 1 ms), and mouseMoved_ reads pk_window on every move: a view that was
    # never given one must still find it at once, on the class.
    import timeit

    view = _PuiKitView.alloc().init()
    assert view.pk_window is None and view._pk_tree is None
    per_read = timeit.timeit(lambda: getattr(view, "pk_window", None), number=200) / 200
    assert per_read < 50e-6
