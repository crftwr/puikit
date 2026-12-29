"""WindowsBackend tests. Most run without opening a window (mirroring
test_macos_backend.py's philosophy); a couple exercise a real window since,
unlike PyObjC/AppKit, this backend's only dependency is ctypes/stdlib, so
opening one is cheap and safe in CI on a Windows runner."""

import ctypes
import math
import struct
import sys
import threading
import time
import zlib
from ctypes import wintypes

import pytest

# Skip at COLLECTION time: the imports below reach _win32_native, whose module
# body calls ctypes.WinDLL, which does not exist off Windows. importorskip on
# "ctypes.wintypes" does NOT work as a guard here -- that module imports fine on
# macOS/Linux -- and a pytestmark gates execution, not import.
if sys.platform != "win32":
    pytest.skip("Windows-only backend", allow_module_level=True)

from puikit import CRT, PostEffect, Rect  # noqa: E402
from puikit.backend import Backend, Style, TextAttribute  # noqa: E402
from puikit.font import Font, FontWeight  # noqa: E402
from puikit.backends._image_cache import MISS  # noqa: E402
from puikit.image import source_key  # noqa: E402
from puikit.backends.windows_backend import (  # noqa: E402
    Animation, WindowsBackend, _drop_shadow_params, _controls_matrix, _glow_controls,
    _luma_matrix, _text_shadow_runs, _SRGB_DECODE, _SRGB_ENCODE,
    _roll_band_top, _roll_falloff,
)
from puikit.backends import _win32_native as native  # noqa: E402
from puikit.backends import windows_backend  # noqa: E402

# A tinted, strongly-rolling effect for the tint / roll coverage (no named preset
# ships a tint). Mirrors tests/test_posteffect.py's TINTED.
_TINTED = PostEffect(tint=(70, 240, 130), bloom=0.28, scanline=0.42, vignette=0.4, glow=0.32, roll=0.45)


def _png(path, w, h):
    """Write a minimal valid RGB PNG of the given pixel size (same helper as
    tests/test_image_widgets.py, duplicated to keep this file standalone)."""
    raw = bytearray()
    for _ in range(h):
        raw.append(0)  # filter type 0
        raw += bytes((120, 120, 120) * w)

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")
    path.write_bytes(data)
    return str(path)


def test_base_font_drives_base_unit():
    # The base unit is derived from the base font's glyph box (font -> base
    # unit), and it scales with the font size. _init_fonts needs no window.
    small = WindowsBackend(base_font=Font(size=12, monospace=True))
    small._init_fonts()
    large = WindowsBackend(base_font=Font(size=24, monospace=True))
    large._init_fonts()
    try:
        assert small.base_size[0] >= 1 and small.base_size[1] >= 1
        # A bigger base font means a bigger base unit, both axes.
        assert large.base_size[0] > small.base_size[0]
        assert large.base_size[1] > small.base_size[1]
    finally:
        small.close()
        large.close()


def test_set_base_font_before_open_is_what_the_constructor_would_have_had():
    backend = WindowsBackend(base_font=Font(size=12, monospace=True))
    backend.set_base_font(Font(size=20, monospace=True))
    assert backend._base_size_pt() == 20


def test_set_appearance_pins_and_releases():
    backend = WindowsBackend()
    backend.set_appearance("dark")
    assert backend.effective_appearance() == "dark"
    backend.set_appearance("light")
    assert backend.effective_appearance() == "light"
    backend.set_appearance(None)
    assert backend.effective_appearance() in ("light", "dark")


def test_a_title_bar_is_left_alone_until_the_app_asks(monkeypatch):
    calls = []
    monkeypatch.setattr(native, "set_title_bar_dark",
                        lambda hwnd, dark: calls.append((hwnd, dark)))
    backend = WindowsBackend()
    backend._apply_appearance(1)
    assert calls == []
    backend.set_appearance("dark")
    backend._apply_appearance(1)
    assert calls == [(1, True)]


def test_style_font_is_cached():
    backend = WindowsBackend()
    try:
        style = Style(font=Font(family="Georgia", size=18))
        first = backend._resolve_style_font(style)
        assert backend._resolve_style_font(style) is first
    finally:
        backend.close()


def test_a_font_resolves_by_identity_and_by_value_alike():
    # The identity fast path (xefm#901) answers what the lookup by value would:
    # an equal Font made anew gets the same format, and the answers go with
    # the formats when the fonts are rebuilt.
    backend = WindowsBackend()
    backend._init_fonts()
    try:
        font = Font(family="Georgia", size=18)
        first = backend._resolve_style_font(Style(font=font))
        assert backend._resolve_style_font(Style(font=font)) is first
        assert backend._resolve_style_font(Style(font=Font(family="Georgia", size=18))) is first
        bold = backend._resolve_style_font(Style(font=font, attr=TextAttribute.BOLD))
        assert bold is not first
        grid = backend._grid_run_fonts(None, int(TextAttribute.NORMAL))
        assert grid[0] is backend._fonts[TextAttribute.NORMAL]
        assert backend._fonts_by_id
        backend._rebuild_fonts()
        assert all(entry[0] is not font for entry in backend._fonts_by_id.values())
        assert backend._grid_run_fonts(None, int(TextAttribute.NORMAL))[0] is backend._fonts[TextAttribute.NORMAL]
    finally:
        backend.close()


def test_measure_text_base_font_counts_columns():
    backend = WindowsBackend()
    backend._init_fonts()
    try:
        # The grid font is an explicit unsized/unnamed monospace request; the
        # default style (font=None) is no longer grid - see the next test.
        # (Mirrors test_macos_backend.py, which was updated when font=None
        # started measuring as the UI font; this twin was left behind.)
        assert backend.measure_text("hello", Style(font=Font(monospace=True))) == 5.0
    finally:
        backend.close()


def test_measure_text_default_style_measures_as_drawn():
    backend = WindowsBackend()
    backend._init_fonts()
    try:
        # font=None draws as the proportional UI font (Panel._resolve), so it
        # measures as that font too - mirroring measure_line_height. Measuring
        # it by columns over-sized every content-sized default-font label.
        assert backend.measure_text("hello") == backend.measure_text(
            "hello", Style(font=Font()))
    finally:
        backend.close()


def test_measure_text_proportional_is_not_column_count():
    backend = WindowsBackend()
    backend._init_fonts()
    try:
        width = backend.measure_text("WWWWW", Style(font=Font()))
        # A proportional run of wide glyphs measures wider than its column count.
        assert width > 5.0
    finally:
        backend.close()


def test_measure_line_height_default_font_measures_ui_font():
    # font=None is DRAWN as the UI font (Panel._resolve substitutes it), so it
    # must be MEASURED as the UI font too. Both default faces share one line box
    # (docs/font_system.md §3.1): with a deliberately mismatched pair (short mono
    # base, taller proportional UI face) the unit grows to hold the UI face, and
    # both faces then measure exactly one row. The descenders that once clipped
    # under a mono-sized row fit inside the unit itself.
    backend = WindowsBackend(
        base_font=Font(family="Consolas", size=30.0, monospace=True),
        ui_font=Font(family="Segoe UI"),
    )
    backend._init_fonts()
    try:
        default_h = backend.measure_line_height(Style())  # font=None -> UI font
        grid_h = backend.measure_line_height(Style(font=Font(monospace=True)))
        assert grid_h == 1.0 and default_h == 1.0
        _, mono_line = native.measure_text_dwrite(
            backend._dwrite_factory, "Mg", backend._fonts[TextAttribute.NORMAL])
        _, ui_line = native.measure_text_dwrite(
            backend._dwrite_factory, "Mg", backend._resolve_style_font(Style(font=Font())))
        assert ui_line > mono_line  # the pair is mismatched the way the test needs
        assert backend._base_h >= ui_line  # and the unit holds the taller face
    finally:
        backend.close()


def test_font_metrics_split_sums_to_line_height():
    backend = WindowsBackend(base_font=Font(size=30.0, monospace=True))
    backend._init_fonts()
    try:
        fm = backend.font_metrics(Style())  # font=None -> UI font
        assert fm.ascent > 0 and fm.descent > 0
        # ascent+descent is one line box; matches measure_line_height (which
        # ceils to the pixel grid, so allow a small rounding slack).
        assert abs(fm.line_height - backend.measure_line_height(Style())) < 0.05
        # A larger explicit font has a proportionally taller box.
        big = backend.font_metrics(Style(font=Font(size=60)))
        assert big.line_height > fm.line_height * 1.5
    finally:
        backend.close()


def test_draw_text_baseline_offsets_by_ascent():
    # The default draw_text_baseline puts the top of the box one ascent above
    # the baseline. Two fonts drawn at the same baseline_y therefore share a
    # baseline even though their box tops differ.
    backend = WindowsBackend(base_font=Font(size=30.0, monospace=True))
    backend.open()
    try:
        drawn = []
        original = backend.draw_text
        backend.draw_text = lambda x, y, text, style=Style(): drawn.append((y, style))
        backend.draw_text_baseline(0, 5.0, "Ag", Style(font=Font()))
        backend.draw_text_baseline(0, 5.0, "Ag", Style(font=Font(size=60)))
        backend.draw_text = original
        (y_small, s_small), (y_big, s_big) = drawn
        # baseline - ascent: the bigger font (bigger ascent) starts higher up.
        assert y_big < y_small
        assert abs((5.0 - y_small) - backend.font_metrics(s_small).ascent) < 1e-6
        assert abs((5.0 - y_big) - backend.font_metrics(s_big).ascent) < 1e-6
    finally:
        backend.close()


def test_font_params_resolves_default_fonts():
    # The default mono/proportional pair is the bundled Noto superfamily (whose
    # matched metrics keep text from clipping), loaded from a custom DirectWrite
    # collection. The font files are fetched at build time, not committed, so
    # both outcomes are valid: Noto when present, the OS pair when not.
    backend = WindowsBackend()
    try:
        mono = backend._font_params(Font(monospace=True))[0]
        prop = backend._font_params(Font())[0]
        if backend._ensure_font_collection() is not None:
            assert (mono, prop) == ("Noto Sans Mono", "Noto Sans")
        else:
            assert (mono, prop) == ("Consolas", "Segoe UI")
    finally:
        backend.close()


def test_explicit_family_overrides_bundled_default():
    # An app that names a family still gets it (via the system collection).
    backend = WindowsBackend()
    try:
        assert backend._font_params(Font(family="Consolas", monospace=True))[0] == "Consolas"
        assert backend._font_params(Font(family="Segoe UI"))[0] == "Segoe UI"
    finally:
        backend.close()


def test_font_params_weight_matches_dwrite_scale():
    backend = WindowsBackend()
    try:
        _, weight, _italic, _size = backend._font_params(Font(weight=FontWeight.BOLD))
        assert weight == 700
    finally:
        backend.close()


def test_display_list_swaps_on_present():
    backend = WindowsBackend()  # not opened: no window is created
    try:
        backend.draw_text(1, 2, "hi", Style(attr=TextAttribute.BOLD))
        backend.draw_box(0, 0, 10, 5)
        assert backend._front == []
        backend.present()
        assert [cmd[0] for cmd in backend._front] == ["text", "box"]
        assert backend._back == []
    finally:
        backend.close()


def test_icons_become_glyph_text_commands():
    backend = WindowsBackend()
    try:
        backend.draw_icon(3, 4, "folder")
        backend.present()
        kind, x, y, glyph, _style = backend._front[0]
        assert (kind, x, y, glyph) == ("text", 3, 4, "📁")
    finally:
        backend.close()


def test_profile_declares_gui_capabilities():
    profile = WindowsBackend.PROFILE
    assert profile.supports("pixel_layout")
    assert profile.supports("icons")
    assert profile.supports("animation")
    assert profile.supports("vector_shapes")
    assert profile.supports("native_menus")
    assert profile.supports("images")  # WIC-decoded ID2D1Bitmap, see _render_image
    # IME + both drag-and-drop directions (_win32_ime.py / _win32_dragdrop.py):
    assert profile.supports("ime")
    assert profile.supports("drag_and_drop")
    assert profile.supports("os_drag_drop")
    assert profile.supports("system_tray")  # set_tray: Shell_NotifyIconW
    # Unused by any PuiKit app to date (see MacOSBackend.PROFILE, same three False):
    assert not profile.supports("clipboard_rich")
    assert not profile.supports("native_file_dialog")
    assert not profile.supports("media_keys")


def test_vector_primitives_record_display_list_commands():
    backend = WindowsBackend()  # not opened: no window is created
    try:
        backend.draw_round_rect(0, 0, 4, 1, 4.0, Style(bg=(1, 2, 3)), {"fill": True})
        backend.draw_check(0, 0, 1, 1, Style(fg=(255, 255, 255)))
        backend.present()
        assert [cmd[0] for cmd in backend._front] == ["round_rect", "check"]
        rr = backend._front[0]
        assert rr[5] == 4.0  # radius carried through
        assert rr[7] == {"fill": True}
    finally:
        backend.close()


def test_animation_progress_and_easing():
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
    backend = WindowsBackend()  # not opened: no window, no timer needed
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
    backend.close()  # tolerates closing a never-opened backend


def test_animation_kinds_carry_their_hints():
    backend = WindowsBackend()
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


# --- a real window: cheap and safe here since the only dependency is ctypes ---


def test_open_close_roundtrip_creates_real_window():
    backend = WindowsBackend(width=40, height=12, title="puikit-test")
    backend.open()
    try:
        assert backend._hwnd != 0
        assert backend.size[0] > 0 and backend.size[1] > 0
        backend.draw_text(1, 1, "hello")
        backend.draw_box(0, 0, 10, 5, hints={"fill": True}, style=Style(bg=(10, 20, 30)))
        backend.present()
        backend._render()  # exercises the real Direct2D/DirectWrite draw path
    finally:
        backend.close()
    assert backend._hwnd == 0


# --- frame autosave: minimized saves and unreachable restores ---


def _delete_autosave(name):
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf"Software\PuiKit\FrameAutosave\{name}")
    except OSError:
        pass


def test_autosave_while_minimized_saves_the_normal_frame():
    """Saving with the window minimized must not persist the iconic
    placeholder rect (parked at -32000,-32000, caption-bar sized) — the next
    launch would restore the window unreachably off-screen, leaving only a
    taskbar button whose hover thumbnail is a bare title bar."""
    name = "puikit-test-autosave-iconic"
    _delete_autosave(name)
    backend = WindowsBackend(width=40, height=12, title="puikit-test",
                             frame_autosave_name=name)
    backend.open()
    try:
        before = wintypes.RECT()
        assert native.user32.GetWindowRect(backend._hwnd, ctypes.byref(before))
        native.user32.ShowWindow(backend._hwnd, native.SW_MINIMIZE)
        backend._save_autosave_frame()
        saved = windows_backend._load_autosave_rect(name)
        assert saved is not None
        x, y, w, h = saved
        # The normal-state frame: same size as before minimizing, nowhere
        # near the -32000 parking position. (x/y may differ from the screen
        # rect by the work-area offset — placement coordinates.)
        assert (w, h) == (before.right - before.left, before.bottom - before.top)
        assert x > -30000 and y > -30000
    finally:
        backend.close()
        _delete_autosave(name)


def test_unreachable_autosave_frame_is_ignored():
    """A saved frame on no current monitor (a disconnected display, or a
    poisoned pre-fix iconic rect) is discarded in favor of the default
    frame, not restored to where the user cannot reach it."""
    name = "puikit-test-autosave-offscreen"
    windows_backend._save_autosave_rect(name, -32000, -32000, 314, 71)
    backend = WindowsBackend(width=40, height=12, title="puikit-test",
                             frame_autosave_name=name)
    backend.open()
    try:
        rect = wintypes.RECT()
        assert native.user32.GetWindowRect(backend._hwnd, ctypes.byref(rect))
        assert rect.left > -30000 and rect.top > -30000
        assert rect.right - rect.left > 314  # default frame, not the saved one
    finally:
        backend.close()
        _delete_autosave(name)


def test_autosave_roundtrip_restores_a_visible_frame():
    name = "puikit-test-autosave-roundtrip"
    _delete_autosave(name)
    first = WindowsBackend(width=40, height=12, title="puikit-test",
                           frame_autosave_name=name)
    first.open()
    native.user32.SetWindowPos(first._hwnd, None, 220, 140, 500, 320,
                               native.SWP_NOZORDER | native.SWP_NOACTIVATE)
    first.close()  # saves the frame
    second = WindowsBackend(width=40, height=12, title="puikit-test",
                            frame_autosave_name=name)
    second.open()
    try:
        rect = wintypes.RECT()
        assert native.user32.GetWindowRect(second._hwnd, ctypes.byref(rect))
        assert (rect.left, rect.top) == (220, 140)
        assert (rect.right - rect.left, rect.bottom - rect.top) == (500, 320)
    finally:
        second.close()
        _delete_autosave(name)


def test_autosave_rect_on_screen_validation():
    # The minimized parking rect and degenerate sizes are rejected...
    assert not windows_backend._autosave_rect_on_screen(-32000, -32000, 314, 71)
    assert not windows_backend._autosave_rect_on_screen(100, 100, 0, 0)
    # ...while a rect overlapping the primary monitor (which owns the
    # origin by definition) is accepted.
    assert windows_backend._autosave_rect_on_screen(10, 10, 300, 200)


def test_draw_shadow_renders_with_blur_effect():
    """Exercises the D3D11/DXGI/ID2D1DeviceContext + ID2D1Effect(Gaussian
    Blur) path directly: command-list capture, effect retarget, DrawImage
    compositing (see WindowsBackend._render_shadow)."""
    backend = WindowsBackend(width=40, height=20, title="puikit-shadow-test")
    backend.open()
    try:
        assert backend._shadow_effect is not None
        backend.draw_shadow(5, 5, 20, 10, radius=4.0, bg=(40, 40, 40))
        backend.draw_box(5, 5, 20, 10, hints={"fill": True}, style=Style(bg=(40, 40, 40)))
        backend.present()
        backend._render()
    finally:
        backend.close()


def test_shadow_inside_a_fading_group_keeps_the_device():
    """The exact shape of a modal opening: a drop shadow drawn *inside* a group
    that is mid-transition, so an offscreen layer (PushLayer) is open around it.

    The shadow used to record its caster by splitting the frame's batch —
    EndDraw, retarget to a command list, retarget back, BeginDraw. That holds
    only while nothing else is open on the context. With a fading group's layer
    unbalanced, the interposed EndDraw put the device context into an error
    state; the backend read the failure as device loss and answered with a full
    _recreate_render_target(), ~280ms, on the first frame of every shadowed
    modal — the one frame the user is actually waiting for.

    The caster is now recorded before the frame opens, so this frame must
    complete on the same device it started on.
    """
    backend = WindowsBackend(width=40, height=20, title="puikit-shadow-fade-test")
    backend.open()
    try:
        # A post effect is part of the repro, not decoration: it captures the
        # frame into a command list, so the error state left by the interposed
        # EndDraw surfaces as a failure to close that capture. This is the Cyber
        # theme's shape (bloom + glow + vignette).
        backend.set_post_effect(PostEffect(bloom=0.78, glow=0.60, vignette=0.30))
        device, target = backend._d3d_device, backend._target_bitmap
        widget = object()
        backend.animate(widget, {"transition": "scale", "from_scale": 0.92,
                                 "fade": True, "duration_ms": 200})
        rect = Rect(5, 5, 20, 10)
        backend.begin_group(widget, rect)
        backend.draw_shadow(5, 5, 20, 10, radius=4.0, bg=(40, 40, 40))
        backend.draw_box(5, 5, 20, 10, hints={"fill": True}, style=Style(bg=(40, 40, 40)))
        backend.draw_text(6, 6, "opening")
        backend.end_group(widget)
        backend.present()
        backend._render()
        # A recreate swaps both of these for fresh COM objects, so identity here
        # is the observable for "the frame was not dropped".
        assert backend._d3d_device is device
        assert backend._target_bitmap is target
    finally:
        backend.close()


def test_fade_group_renders_through_pushlayer():
    """A fade transition composites its group through an offscreen layer
    (ID2D1RenderTarget::PushLayer[40] / PopLayer[41] with
    D2D1_LAYER_PARAMETERS.opacity) instead of folding the group opacity into
    every brush — the Direct2D analog of macOS's transparency layer (see
    docs/animation.md). This drives the real vtable calls against a
    live device context: a wrong slot index or struct layout would fault or
    fail EndDraw here."""
    backend = WindowsBackend(width=40, height=20, title="puikit-fade-test")
    backend.open()
    try:
        widget = object()
        backend.animate(widget, {"transition": "fade", "duration_ms": 200})
        rect = Rect(2, 2, 20, 8)
        backend.begin_group(widget, rect)
        backend.draw_box(2, 2, 20, 8, hints={"fill": True}, style=Style(bg=(40, 40, 40)))
        backend.draw_text(3, 3, "fading")
        backend.end_group(widget)
        backend.present()
        backend._render()  # mid-fade: opens/pops a real transparency layer
        # The group alpha is applied by the layer, never folded into a brush.
        assert not hasattr(backend, "_group_alpha_stack")
    finally:
        backend.close()


def test_layer_params_struct_matches_native_layout():
    """D2D1_LAYER_PARAMETERS must match d2d1.h's v1.0 struct byte-for-byte
    (default ctypes alignment, no _pack_): 2 rects/matrix worth of floats plus
    two pointers, an enum, a float, and an options enum. A silently wrong size
    would corrupt the PushLayer call at runtime."""
    import ctypes

    p = native.D2D1_LAYER_PARAMETERS(
        contentBounds=native.infinite_rect(),
        geometricMask=None,
        maskAntialiasMode=native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE,
        maskTransform=native.D2D1_MATRIX_3X2_F.identity(),
        opacity=0.5,
        opacityBrush=None,
        layerOptions=native.D2D1_LAYER_OPTIONS_NONE,
    )
    assert p.opacity == pytest.approx(0.5)
    # contentBounds(4f) + geometricMask(ptr) + maskAntialiasMode(u32) +
    # maskTransform(6f) + opacity(f) + opacityBrush(ptr) + layerOptions(u32),
    # padded to 8-byte pointer alignment.
    ptr = ctypes.sizeof(ctypes.c_void_p)
    expected = 4 * 4 + ptr + 4 + 6 * 4 + 4 + ptr + 4
    # Round up to the struct's alignment (pointer-sized) for the trailing pad.
    expected = (expected + ptr - 1) // ptr * ptr
    assert ctypes.sizeof(native.D2D1_LAYER_PARAMETERS) == expected


def test_resize_rebinds_swapchain_target():
    """WM_SIZE must unbind, ResizeBuffers, and rebind a fresh target bitmap
    (native.swapchain_resize) rather than the old single-call rt_resize."""
    backend = WindowsBackend(width=40, height=20, title="puikit-resize-test")
    backend.open()
    try:
        original_bitmap = backend._target_bitmap
        lparam = (60 << 16) | 320
        backend._handle_message(backend._hwnd, native.WM_SIZE, 0, lparam)
        assert backend._target_bitmap is not None
        assert backend._target_bitmap is not original_bitmap
        backend.draw_text(1, 1, "resized")
        backend.present()
        backend._render()  # target bitmap must still be drawable post-resize
    finally:
        backend.close()


def test_clipboard_roundtrip():
    backend = WindowsBackend()
    backend.open()
    try:
        backend.set_clipboard("puikit windows backend clipboard test")
        assert backend.get_clipboard() == "puikit windows backend clipboard test"
    finally:
        backend.close()


# --- images (WIC decode -> ID2D1Bitmap) -------------------------------------


def _in_frame(backend):
    """Open the frame's allowance for waiting on the image worker, generously:
    a test wants the picture, not the timing (_image_loader.FRAME_WAIT).
    With a render thread, its first frame (open()'s paint) ends first, or that
    frame's end would close the allowance under the test."""
    if backend._render_thread is not None:
        assert backend._render_thread.wait_idle()
    backend._image_wait_deadline = time.perf_counter() + 10.0


def test_image_decodes_and_caches(tmp_path):
    backend = WindowsBackend()
    backend.open()
    try:
        path = _png(tmp_path / "test.png", 40, 20)
        _in_frame(backend)
        cached = backend._get_image(path)
        assert cached is not None
        bitmap, bw, bh = cached.image
        assert cached.size == (40, 20)
        assert (bw, bh) == (40, 20)   # no box given: full size
        assert backend._get_image(path).image[0] is bitmap  # cache hit, same bitmap
    finally:
        backend.close()


def test_image_missing_path_caches_as_failure(tmp_path):
    backend = WindowsBackend()
    backend.open()
    try:
        missing = str(tmp_path / "does_not_exist.png")
        _in_frame(backend)
        assert backend._get_image(missing) is None
        # Under the source's cache identity, not its bare path: a path names a
        # location, and source_key pins the pixels that were at it (puikit#144).
        # Membership is read in the cache's own vocabulary — MISS is "nothing is
        # stored here", None is "stored, and what is stored is a failure" — which
        # is the distinction the retry-once behavior rests on.
        cached = backend._image_cache.get(source_key(missing))
        assert cached is not MISS  # the attempt is remembered
        assert cached is None      # and remembered as a failure
    finally:
        backend.close()


def test_draw_image_renders_without_error(tmp_path):
    backend = WindowsBackend(width=20, height=10)
    backend.open()
    try:
        path = _png(tmp_path / "test.png", 40, 20)
        backend.draw_image(1, 1, path, {"w": 10, "h": 5, "fit": "contain"})
        backend.present()
        # The frame waits for the worker only FRAME_WAIT (4 ms); a slow VM
        # misses that now and then, and the decode lands for a later frame.
        deadline = time.monotonic() + 5.0
        backend._render()  # the frame waits for the worker, then DrawBitmap
        while backend._image_cache.get(source_key(path)) is MISS and time.monotonic() < deadline:
            time.sleep(0.01)
            backend._invalidate_ui_cache()   # draw the list again, not the kept UI bitmap
            backend._render()
        assert backend._image_cache.get(source_key(path)) is not MISS
    finally:
        backend.close()


def test_image_file_is_decoded_on_the_worker_at_the_shown_size(tmp_path):
    from conftest import Inbox
    from puikit.backends import _image_loader

    backend = WindowsBackend()
    backend.open()
    inbox = Inbox()
    backend._image_loader = _image_loader.ImageLoader(
        backend._image_decoded, inbox, windows_backend._decode_image_file)
    try:
        path = _png(tmp_path / "photo.png", 2400, 1200)
        hints = {"w": 30, "h": 30, "fit": "contain"}
        assert backend._get_image(path, 0, 0, hints) is None   # outside a frame
        assert backend._get_image(path, 0, 0, hints) is None   # one job only
        inbox.run(1)
        entry = backend._get_image(path, 0, 0, hints)
        target = backend._unit_rect(0, 0, 30, 30)
        # Contained: the long side spans the box's width, in device pixels.
        assert entry.pixels == round(target.right - target.left)
        assert entry.full == 2400 and entry.size == (2400, 1200)
        _bitmap, bw, bh = entry.image
        assert bw == entry.pixels and bh == round(entry.pixels / 2)

        # Zoomed to a quarter: more pixels are asked for, the old bitmap drawn
        # meanwhile (its source rect scaled to the smaller bitmap).
        backend.draw_image(0, 0, path, {**hints, "src": (0.0, 0.0, 0.25, 0.25)})
        backend.present()
        backend._render()
        assert source_key(path) in backend._image_jobs
        inbox.run(1)
        zoomed = backend._get_image(path, 0, 0, hints)
        assert zoomed.pixels == min(4 * entry.pixels, 2400)
    finally:
        backend.close()


def test_svg_is_decoded_by_resvg_and_may_be_zoomed_past_its_own_size(tmp_path):
    from conftest import Inbox
    from puikit import _resvg
    from puikit.backends import _image_loader

    if not _resvg.available():
        pytest.skip("puikit-resvg not installed")
    path = str(tmp_path / "button.svg")
    with open(path, "w") as f:
        f.write('<svg xmlns="http://www.w3.org/2000/svg" width="190" height="36">'
                '<rect width="190" height="36" fill="#0969da"/></svg>')
    backend = WindowsBackend()
    backend.open()
    inbox = Inbox()
    backend._image_loader = _image_loader.ImageLoader(
        backend._image_decoded, inbox, windows_backend._decode_image_file)
    try:
        hints = {"w": 30, "h": 30, "fit": "contain"}
        assert backend._get_image(path, 0, 0, hints) is None
        inbox.run(1)
        entry = backend._get_image(path, 0, 0, hints)
        target = backend._unit_rect(0, 0, 30, 30)
        # Laid out at its CSS size; the bitmap is what the box needs, and a
        # vector has no full resolution to stop at.
        assert entry.size == (190, 36) and entry.full == _resvg.MAX_SIDE
        assert abs(entry.pixels - (target.right - target.left)) <= 1
        backend.draw_image(0, 0, path, {**hints, "src": (0.0, 0.0, 0.25, 0.25)})
        backend.present()
        backend._render()
        inbox.run(1)
        zoomed = backend._get_image(path, 0, 0, hints)
        assert zoomed.pixels > 190 and zoomed.pixels >= 3 * entry.pixels
    finally:
        backend.close()


def test_wic_decode_pixels_scales_and_turns_upright(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    # Stored 64x32, red left / blue right, orientation 6: shown 32x64, red on top.
    stored = Image.new("RGB", (64, 32), (0, 0, 255))
    stored.paste((255, 0, 0), (0, 0, 32, 32))
    exif = Image.Exif()
    exif[0x0112] = 6
    path = str(tmp_path / "o6.jpg")
    stored.save(path, "JPEG", quality=95, exif=exif)

    factory = native.wic_thread_factory()
    data, w, h, full_w, full_h = native.wic_decode_pixels(factory, path, 32)
    assert (w, h, full_w, full_h) == (16, 32, 32, 64)
    assert len(data) == w * h * 4

    def pixel(x, y):
        b, g, r, _a = data[(y * w + x) * 4:(y * w + x) * 4 + 4]
        return r, g, b

    top, bottom = pixel(8, 4), pixel(8, 28)
    assert top[0] > 200 and top[2] < 60
    assert bottom[2] > 200 and bottom[0] < 60

    seen = []
    native.wic_decode_pixels(factory, path, lambda fw, fh: seen.append((fw, fh)) or 0)
    assert seen == [(32, 64)]
    assert native.wic_decode_pixels(factory, str(tmp_path / "missing.png")) is None


def test_wic_decode_pixels_runs_on_another_thread(tmp_path):
    # The worker has a COM apartment and a WIC factory of its own.
    path = _png(tmp_path / "test.png", 40, 20)
    result = []
    thread = threading.Thread(
        target=lambda: result.append(windows_backend._decode_image_file(path, 10)))
    thread.start()
    thread.join(30)
    data, w, h, full_w, full_h = result[0]
    assert (w, h, full_w, full_h) == (10, 5, 40, 20)


def test_profile_supports_images():
    assert WindowsBackend.PROFILE.supports("images")


# --- IME (mode gating + surrogate pairs) ------------------------------------


def test_ime_mode_gating_round_trips_context():
    backend = WindowsBackend(width=20, height=10, title="puikit-ime-test")
    backend.open()
    try:
        assert backend._text_input_active is False
        assert backend._default_himc != 0  # captured by disable_ime() in open()
        backend.begin_text_input()
        assert backend._text_input_active is True
        backend.end_text_input()
        assert backend._text_input_active is False
    finally:
        backend.close()


def test_target_clause_start_finds_first_target_attribute():
    from puikit.backends import _win32_ime

    # "input input TARGET TARGET input" — 0 = ATTR_INPUT, ATTR_TARGET_CONVERTED marks the clause under conversion.
    attrs = bytes([0, 0, _win32_ime.ATTR_TARGET_CONVERTED, _win32_ime.ATTR_TARGET_CONVERTED, 0])
    original = _win32_ime._get_composition_attrs
    _win32_ime._get_composition_attrs = lambda himc: attrs
    try:
        assert _win32_ime._target_clause_start(0) == 2
    finally:
        _win32_ime._get_composition_attrs = original


def test_target_clause_start_defaults_to_zero_without_a_target_run():
    # Raw kana input before any conversion: every character is ATTR_INPUT, no
    # ATTR_TARGET_* run exists yet, so the anchor stays at the composition
    # start (no jitter while typing — see _win32_ime's module docstring).
    from puikit.backends import _win32_ime

    original = _win32_ime._get_composition_attrs
    _win32_ime._get_composition_attrs = lambda himc: bytes([0, 0, 0])
    try:
        assert _win32_ime._target_clause_start(0) == 0
    finally:
        _win32_ime._get_composition_attrs = original


def test_ime_commit_dispatches_committed_characters_as_key_events():
    """WM_IME_COMPOSITION carrying a GCS_RESULTSTR must deliver the committed
    text as KEY events directly (see _win32_ime's module docstring) — Windows
    does not synthesize WM_CHAR for it since DefWindowProc is never invoked
    for this message."""
    from puikit.backends import _win32_ime
    from puikit.event import EventType

    backend = WindowsBackend()
    events = []
    backend._handler = events.append
    backend._hwnd = 12345  # any nonzero placeholder; read_composition is mocked
    try:
        original = _win32_ime.read_composition
        _win32_ime.read_composition = lambda hwnd, lparam: (None, 0, 0, "あい")  # "あい"
        try:
            backend._on_ime_composition(0)
        finally:
            _win32_ime.read_composition = original

        assert len(events) == 3
        assert events[0].type == EventType.IME_COMPOSITION
        assert events[0].hints == {"preedit": "", "caret": 0}
        assert [e.char for e in events[1:]] == ["あ", "い"]
    finally:
        backend.close()


def test_ime_composition_update_without_result_does_not_dispatch_commit():
    from puikit.backends import _win32_ime
    from puikit.event import EventType

    backend = WindowsBackend()
    events = []
    backend._handler = events.append
    backend._hwnd = 12345
    try:
        original = _win32_ime.read_composition
        _win32_ime.read_composition = lambda hwnd, lparam: ("あ", 1, 0, None)
        try:
            backend._on_ime_composition(0)
        finally:
            _win32_ime.read_composition = original

        assert len(events) == 1
        assert events[0].type == EventType.IME_COMPOSITION
        assert events[0].hints == {"preedit": "あ", "caret": 1, "target_start": 0}
    finally:
        backend.close()


def test_surrogate_pair_combines_into_one_astral_character():
    backend = WindowsBackend()
    events = []
    backend._handler = events.append
    try:
        backend._on_char(0xD83D)  # high surrogate half of U+1F600
        assert events == []  # buffered, nothing dispatched until the pair completes
        backend._on_char(0xDE00)  # low surrogate half
        assert len(events) == 1
        assert events[0].char == "\U0001F600"
        assert events[0].key == "\U0001F600"
        assert backend._pending_high_surrogate is None
    finally:
        backend.close()


def test_lone_low_surrogate_without_pending_high_is_dropped():
    backend = WindowsBackend()
    events = []
    backend._handler = events.append
    try:
        backend._on_char(0xDE00)  # low surrogate with no preceding high half
        assert events == []
    finally:
        backend.close()


def test_ideographic_space_wm_char_dispatches():
    # A Japanese IME's full-width space arrives as WM_CHAR U+3000; it failed
    # isprintable() and was dropped (xefm#508).
    backend = WindowsBackend()
    events = []
    backend._handler = events.append
    try:
        backend._on_char(0x3000)
        assert [(e.key, e.char) for e in events] == [("\u3000", "\u3000")]
    finally:
        backend.close()


def test_ctrl_backspace_is_a_ctrl_modified_backspace(monkeypatch):
    # Windows delivers Ctrl+Backspace as WM_CHAR 0x7F (plain Backspace is 0x08);
    # it must reach the field as a ctrl-modified backspace so the widget deletes
    # a whole word. The Ctrl comes from live key state, faked here.
    import puikit.backends.windows_backend as wb
    from puikit.event import EventType

    monkeypatch.setattr(wb, "_key_modifiers", lambda: frozenset({"ctrl"}))
    backend = WindowsBackend()
    events = []
    backend._handler = events.append
    try:
        backend._on_char(0x7F)
        assert len(events) == 1
        assert events[0].type == EventType.KEY
        assert events[0].key == "backspace"
        assert "ctrl" in events[0].modifiers
    finally:
        backend.close()


def _pump_keystroke(backend, vk, char_code):
    """Queue a keydown and the WM_CHAR TranslateMessage would post behind it,
    then dispatch both through the window procedure the way the event loop
    does. The WM_CHAR sits in the real queue while the keydown is handled."""
    hwnd = backend._hwnd
    native.user32.PostMessageW(hwnd, native.WM_CHAR, char_code, 0)
    backend._handle_message(hwnd, native.WM_KEYDOWN, vk, 0)
    msg = wintypes.MSG()
    while native.user32.PeekMessageW(ctypes.byref(msg), hwnd, native.WM_CHAR,
                                     native.WM_CHAR, native.PM_REMOVE):
        backend._handle_message(hwnd, msg.message, msg.wParam, msg.lParam)


@pytest.mark.parametrize("letter, code", [("j", 0x0A), ("m", 0x0D), ("i", 0x09), ("h", 0x08)])
def test_ctrl_letter_whose_code_is_a_named_key_dispatches_once(monkeypatch, letter, code):
    # Ctrl+J/M/I/H queue WM_CHAR LF/CR/TAB/BS behind the keydown; read as
    # enter/tab/backspace, a Ctrl-J binding also pressed Enter (xefm#760).
    from puikit.event import EventType

    monkeypatch.setattr(windows_backend, "_key_modifiers", lambda: frozenset({"ctrl"}))
    backend = WindowsBackend(width=40, height=12, title="puikit-ctrl-letter")
    backend.open()
    events = []
    backend._handler = events.append
    try:
        _pump_keystroke(backend, ord(letter.upper()), code)
        assert [(e.type, e.key, e.modifiers) for e in events] == [
            (EventType.KEY, letter, frozenset({"ctrl"}))]
    finally:
        backend._handler = None
        backend.close()


def test_ctrl_enter_still_arrives_as_enter(monkeypatch):
    # Ctrl+Enter also queues LF; VK_RETURN is not a letter, so that LF must
    # survive as a ctrl-modified enter.
    monkeypatch.setattr(windows_backend, "_key_modifiers", lambda: frozenset({"ctrl"}))
    backend = WindowsBackend(width=40, height=12, title="puikit-ctrl-enter")
    backend.open()
    events = []
    backend._handler = events.append
    try:
        _pump_keystroke(backend, native.VK_RETURN, 0x0A)
        assert [(e.key, e.modifiers) for e in events] == [("enter", frozenset({"ctrl"}))]
    finally:
        backend._handler = None
        backend.close()


def test_ctrl_letter_leaves_a_char_it_did_not_produce(monkeypatch):
    # Only the control code the letter itself produces is dropped: an AltGr
    # chord (Ctrl+Alt) that types a glyph keeps it.
    monkeypatch.setattr(windows_backend, "_key_modifiers", lambda: frozenset({"ctrl", "alt"}))
    backend = WindowsBackend(width=40, height=12, title="puikit-altgr")
    backend.open()
    events = []
    backend._handler = events.append
    try:
        _pump_keystroke(backend, ord("Q"), ord("@"))
        assert [e.key for e in events] == ["q", "@"]
    finally:
        backend._handler = None
        backend.close()


# --- drag-out (begin_file_drag) ---------------------------------------------


def test_begin_file_drag_returns_false_for_empty_paths():
    backend = WindowsBackend()  # not opened: no window, no OLE calls needed
    try:
        assert backend.begin_file_drag([]) is False
    finally:
        backend.close()


# --- file clipboard (CF_HDROP) ------------------------------------------------


def test_dropfiles_payload_layout():
    data = native.dropfiles_bytes(["C:\\a.txt", "C:\\b b.txt"])
    p_files, x, y, f_nc, f_wide = struct.unpack("<IiiII", data[:20])
    assert (p_files, f_wide) == (20, 1)
    assert data[20:].decode("utf-16-le") == "C:\\a.txt\0C:\\b b.txt\0\0"


def test_file_clipboard_round_trip(tmp_path):
    """Writes the real clipboard: what Explorer would paste, and what an
    Explorer Cut reads back as."""
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("a")
    b.write_text("b")
    # A window owns what it writes: opened with no owner, EmptyClipboard
    # leaves the clipboard ownerless and SetClipboardData then fails.
    backend = WindowsBackend()
    backend.open()
    try:
        before = backend.clipboard_change_count()
        assert backend.set_clipboard_files([str(a), str(b)], cut=True)
        assert backend.clipboard_change_count() != before
        got = backend.get_clipboard_files()
        assert (got.paths, got.cut) == ((str(a), str(b)), True)
        backend.set_clipboard_files([str(a)])
        got = backend.get_clipboard_files()
        assert (got.paths, got.cut) == ((str(a),), False)
    finally:
        backend.close()


def test_premultiply_bgra_matches_reference():
    """Premultiplied output must equal channel*alpha//255 for every pixel."""
    import random

    from puikit.backends import _win32_native as native

    random.seed(0)
    raw = bytes(random.randrange(256) for _ in range(4 * 50))
    result = native._premultiply_bgra(raw)
    for i in range(0, len(raw), 4):
        b, g, r, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        assert result[i] == (b * a) // 255
        assert result[i + 1] == (g * a) // 255
        assert result[i + 2] == (r * a) // 255
        assert result[i + 3] == a


# --- CRT post-effect (see WindowsBackend.set_post_effect / _build_crt_chain) ---


def test_profile_declares_post_effects():
    # The Direct2D-effects CRT composite is implemented, so the capability is on
    # (a terminal backend leaves it off and set_post_effect no-ops).
    assert WindowsBackend.PROFILE.supports("post_effects")


def test_luma_matrix_gives_every_channel_the_rec709_luminance():
    m = _luma_matrix()
    assert (m._11, m._21, m._31) == pytest.approx((0.2125, 0.7154, 0.0721))  # -> R out
    assert (m._12, m._22, m._32) == pytest.approx((0.2125, 0.7154, 0.0721))  # -> G out
    assert m._44 == pytest.approx(1.0) and m._54 == 0.0                      # alpha kept


def test_controls_matrix_is_identity_without_glow_and_keeps_grey_grey():
    ident = _controls_matrix(1.0, 1.0, 0.0)
    assert (ident._11, ident._12, ident._22, ident._51) == pytest.approx((1.0, 0.0, 1.0, 0.0))
    c, sat, b = _glow_controls(0.5)
    m = _controls_matrix(c, sat, b)
    # A grey v stays grey: (v - 0.5) * c + 0.5 + b on every channel.
    for v in (0.0, 0.3, 0.8):
        out = [v * (getattr(m, f"_1{j}") + getattr(m, f"_2{j}") + getattr(m, f"_3{j}")) + getattr(m, f"_5{j}")
               for j in (1, 2, 3)]
        assert out == pytest.approx([(v - 0.5) * c + 0.5 + b] * 3)


def test_srgb_tables_round_trip():
    assert _SRGB_DECODE[0] == 0.0 and _SRGB_DECODE[-1] == pytest.approx(1.0)
    assert _SRGB_DECODE[128] == pytest.approx(0.2158605, abs=1e-6)
    assert _SRGB_ENCODE[55] == pytest.approx(0.5018, abs=1e-3)   # linear 0.2157 -> sRGB 0.502


def test_roll_helpers_sweep_and_fall_off():
    # Pure geometry, mirroring test_posteffect.py's macOS coverage.
    h, bh = 600.0, 48.0
    assert _roll_band_top(0.0, h, bh) == -bh          # starts just above the top
    assert _roll_band_top(1.0, h, bh) == h            # ends just below the bottom
    assert 0 < _roll_band_top(0.5, h, bh) < h         # mid-sweep is on screen
    assert _roll_falloff(0.0) == 0.0                  # transparent at the trailing edge
    assert _roll_falloff(1.0) == pytest.approx(0.0)   # and the leading edge
    assert _roll_falloff(0.85) == pytest.approx(1.0)  # brightest at _ROLL_PEAK


def test_roll_scheduling_lifecycle():
    # No window needed: set_post_effect wires the roll ticker; the chain build
    # no-ops without a render target. Mirrors the macOS roll lifecycle test.
    import time

    be = WindowsBackend()
    be.set_post_effect(CRT)                               # roll > 0
    be._window_active = True
    be._last_input_time = time.monotonic()               # pretend the app is in use
    assert be._crt_roll is not None
    assert be._crt_roll_tick in be._tick_callbacks
    assert not be._roll_active()                          # waits before the first roll

    be._crt_roll["next"] = time.monotonic() - 1          # due now
    be._crt_roll_tick()
    assert be._roll_active()                              # a roll started

    be._crt_roll["start"] = time.monotonic() - 999       # past its duration
    be._crt_roll_tick()
    assert not be._roll_active()                          # and ended
    assert be._roll_needs_clear                           # a final clean frame is forced

    be.set_post_effect(None)                              # clearing stops it
    assert be._crt_roll is None
    assert be._crt_roll_tick() is False                   # tick unregisters itself


def test_roll_gated_on_active_use():
    import time

    be = WindowsBackend()
    be.set_post_effect(CRT)
    now = time.monotonic()
    be._crt_roll["next"] = now - 1                        # a roll is due
    # Inactive window -> not in use: the due roll must NOT start and the ticker
    # parks itself (returns False) so it stops consuming frames.
    be._window_active = False
    assert be._roll_user_active(now) is False
    assert be._crt_roll_tick() is False
    assert not be._roll_active()
    # Actively used -> the due roll starts.
    be._window_active = True
    be._last_input_time = now
    assert be._crt_roll_tick() is True
    assert be._roll_active()
    # An in-flight roll keeps going to completion even once the app goes inactive.
    be._window_active = False
    assert be._crt_roll_tick() is True
    assert be._roll_active()


def test_dispatch_records_input_and_rearms_parked_roll():
    from puikit import Event, EventType

    be = WindowsBackend()
    be.set_post_effect(CRT)
    be._tick_callbacks = []                               # simulate a parked ticker
    be._last_input_time = 0.0
    be._dispatch(Event(type=EventType.MOUSE_MOVE, x=1.0, y=1.0))
    assert be._last_input_time > 0.0                      # activity stamped
    assert be._crt_roll_tick in be._tick_callbacks        # ticker re-armed


def test_render_with_crt_effect_composites():
    """The full path against a real swap chain: the UI runs through the effect
    graph into the effect bitmap, and the scanline/vignette overlays are painted. A wrong effect graph, matrix
    blob, or gradient-brush vtable slot would fault or fail EndDraw here."""
    backend = WindowsBackend(width=40, height=16, title="puikit-crt-test")
    backend.open()
    try:
        backend.set_post_effect(CRT)
        assert backend._post_effect is not None and backend._crt is not None
        backend.draw_text(1, 1, "phosphor")
        backend.draw_box(0, 0, 12, 6, hints={"fill": True}, style=Style(bg=(4, 15, 7)))
        backend.present()
        backend._render()  # the UI through the effect graph, then the overlays
    finally:
        backend.close()


def test_crt_chain_composition_matches_effect():
    backend = WindowsBackend(width=40, height=16, title="puikit-crt-chain")
    backend.open()
    try:
        backend.set_post_effect(CRT)                       # no tint, glow + bloom
        assert backend._crt["graded"] is not None
        assert backend._crt["halo"] is not None            # bloom present
        backend.set_post_effect(PostEffect(tint=(70, 240, 130)))
        assert backend._crt["graded"] is not None and backend._crt["halo"] is None
        backend.set_post_effect(PostEffect(scanline=0.4))  # overlays only: the UI as it is
        assert backend._crt is not None and backend._crt["graded"] is None
        backend.set_post_effect(None)                      # cleared
        assert backend._crt is None
    finally:
        backend.close()


def test_render_with_active_roll_band_draws():
    """Forces a roll on and renders it: exercises the linear-gradient-brush band
    fill inside the real composite pass."""
    import time

    backend = WindowsBackend(width=40, height=20, title="puikit-crt-roll")
    backend.open()
    try:
        backend.set_post_effect(_TINTED)
        backend._crt_roll.update(active=True, start=time.monotonic(), duration=1.0)
        assert backend._roll_active()
        backend.draw_box(0, 0, 20, 10, hints={"fill": True}, style=Style(bg=(4, 15, 7)))
        backend.present()
        backend._render()
    finally:
        backend.close()


def _effect_readback(effect, w, h, paint):
    """``paint(dc, brush)`` draws a UI image over transparency; return it
    through the post effect's colour (_effect_ui) as BGRA bytes. No window;
    needs only a D2D device (WARP-capable)."""
    try:
        factory = native.create_d2d_factory()
        d3d = native.create_d3d11_device()
        _, dc = native.create_d2d_device_context(factory, d3d)
    except OSError:
        pytest.skip("no D2D device available")
    target = native.dc_create_target_bitmap(dc, w, h)
    be = WindowsBackend.__new__(WindowsBackend)
    for name, val in dict(
        _render_target=dc, _target_bitmap=target, _frame_target=target, _dpi_scale=1.0,
        _hwnd=0, _post_effect=None, _crt=None, _crt_roll=None, _tick_callbacks=[],
        _animations={}, _anim_timer_running=False, _last_input_time=0.0, _window_active=True,
    ).items():
        setattr(be, name, val)
    be._brush = native.rt_create_solid_color_brush(dc, native.D2D1_COLOR_F(1, 1, 1, 1))
    be._client_size_px = lambda: (w, h)
    be.set_post_effect(effect)
    ui = native.dc_create_command_list(dc)
    native.dc_set_target(dc, ui)
    native.rt_begin_draw(dc)
    native.rt_clear(dc, native.D2D1_COLOR_F(0, 0, 0, 0))
    paint(dc, be._brush)
    native.rt_end_draw(dc)
    native.command_list_close(ui)
    native.dc_set_target(dc, target)
    out = be._effect_ui(ui)
    assert out is be._fx_bitmap
    pixels = _read_back(dc, out, w, h)
    ui.release()
    return pixels


# Core Image's CIColorMonochrome (tint (70, 240, 130)) then CIColorControls (glow
# 0.5), rendered on macOS from these colours (xefm#1034).
_CI_COLOURS = [(0, 0, 0), (32, 32, 32), (64, 64, 64), (96, 96, 96), (128, 128, 128), (160, 160, 160),
               (192, 192, 192), (224, 224, 224), (255, 0, 0), (0, 255, 0), (0, 0, 255), (128, 64, 32),
               (32, 64, 128), (200, 120, 60)]
_CI_TINT_GLOW = [(41, 41, 41), (39, 64, 45), (34, 98, 55), (22, 138, 68), (0, 178, 83), (0, 220, 100),
                 (42, 255, 129), (191, 255, 207), (0, 177, 82), (179, 255, 199), (31, 113, 59),
                 (29, 120, 61), (34, 101, 55), (0, 193, 89)]


def test_post_effect_colour_matches_core_image():
    cell = 8
    w, h = cell * len(_CI_COLOURS), cell

    def paint(dc, brush):
        for i, (r, g, b) in enumerate(_CI_COLOURS):
            native.brush_set_color(brush, native.D2D1_COLOR_F(r / 255, g / 255, b / 255, 1.0))
            native.rt_fill_rectangle(dc, native.D2D1_RECT_F(i * cell, 0, (i + 1) * cell, h), brush)

    px = _effect_readback(PostEffect(tint=(70, 240, 130), glow=0.5), w, h, paint)
    for i, want in enumerate(_CI_TINT_GLOW):
        o = ((h // 2) * w + i * cell + cell // 2) * 4
        got = (px[o + 2], px[o + 1], px[o])
        assert px[o + 3] == 255
        assert max(abs(a - b) for a, b in zip(got, want)) <= 2, (_CI_COLOURS[i], got, want)


def test_post_effect_colour_leaves_transparency_transparent():
    def paint(dc, brush):
        native.brush_set_color(brush, native.D2D1_COLOR_F(1.0, 1.0, 1.0, 0.5))
        native.rt_fill_rectangle(dc, native.D2D1_RECT_F(0, 0, 16, 16), brush)

    px = _effect_readback(PostEffect(tint=(70, 240, 130), glow=0.5), 32, 16, paint)
    assert abs(px[(8 * 32 + 8) * 4 + 3] - 128) <= 2        # a half-covered pixel keeps its alpha
    assert px[(8 * 32 + 24) * 4 + 3] == 0                  # bare: nothing (the background shows)


def test_bloom_halos_outside_the_ui_in_its_colour_and_keeps_it_bright():
    # CIBloom: max(pixel, blur * strength). The band keeps its brightness, and
    # beyond it the halo is the band's own colour at a falling alpha.
    w, h = 64, 48
    band = (51, 245, 121)

    def paint(dc, brush):
        native.brush_set_color(brush, native.D2D1_COLOR_F(*(c / 255 for c in band), 1.0))
        native.rt_fill_rectangle(dc, native.D2D1_RECT_F(0, 16, w, 32), brush)

    px = _effect_readback(PostEffect(bloom=0.5), w, h, paint)

    def at(x, y):
        o = (y * w + x) * 4
        return px[o + 2], px[o + 1], px[o], px[o + 3]

    r, g, b, a = at(32, 24)
    assert a == 255 and abs(g - 245) <= 2                  # not dimmed
    alphas = [at(32, 15 - d)[3] for d in range(0, 12, 3)]
    assert alphas[0] > 40 and alphas == sorted(alphas, reverse=True) and alphas[-1] < alphas[0], alphas
    r, g, b, a = at(32, 15)
    straight = [c * 255 / a for c in (r, g, b)]            # the halo's colour is the band's
    assert max(abs(s - t) for s, t in zip(straight, band)) <= 8, (straight, a)


# --- text drop shadow (the Segment LCD look; see _drop_shadow_params / _render_text) ---


def test_drop_shadow_params_grow_and_cap():
    # Pure mapping, mirroring the roll-helper coverage above.
    assert _drop_shadow_params(0.0) is None          # off at/below zero
    assert _drop_shadow_params(-1.0) is None
    dx, dy, peak, sigma = _drop_shadow_params(0.6)
    assert dy > dx > 0                               # offset down-right, deeper than wide
    assert sigma == pytest.approx(0.6 * 1.6 / 2)     # NSShadow's blur radius, halved
    assert peak == pytest.approx(min(0.6, 0.2 + 0.6 * 0.45))
    dx2, dy2, peak2, sigma2 = _drop_shadow_params(1.0)   # a deeper shadow spreads further
    assert dx2 > dx and dy2 > dy and sigma2 > sigma
    assert peak2 == pytest.approx(0.6)               # and its alpha saturates at the cap


def test_drop_shadow_only_effect_skips_the_composite_pass():
    # drop_shadow is drawn under the text, not composited, so a shadow-only
    # effect leaves _crt None (no frame capture) while still arming the shadow.
    be = WindowsBackend()
    be.set_post_effect(PostEffect(drop_shadow=0.6))
    assert be._post_effect is not None
    assert be._drop_shadow is not None
    assert be._crt is None
    # Clearing the effect disarms the shadow.
    be.set_post_effect(None)
    assert be._drop_shadow is None


def _settled(backend):
    """Wait out the render thread's paint from open(), if there is one."""
    if backend._render_thread is not None:
        assert backend._render_thread.wait_idle()


def test_text_shadow_runs_break_at_other_commands_own_backgrounds_and_rows():
    plain, filled = Style(fg=(1, 2, 3)), Style(fg=(1, 2, 3), bg=(9, 9, 9))
    front = [
        ("clip_push", 0, 0, 10, 5),
        ("text", 0, 0, "a", plain), ("text", 1, 0, "b", plain),   # one row: one run
        ("text", 0, 1, "x", plain),                     # another row: a new run
        ("text", 0, 2, "c", filled),                    # its own bg: a new run
        ("fill", 0, 3, 10, 1, plain),
        ("clip_push", 2, 0, 20, 2),
        ("text", 0, 3, "d", plain),                     # after a fill, inside both clips
        ("clip_pop",), ("clip_pop",),
        ("text", 0, 4, "e", plain),                     # no clip in force
    ]
    assert _text_shadow_runs(front) == [
        (0, 2, (0, 0, 10, 5)), (2, 1, (0, 0, 10, 5)), (3, 1, (0, 0, 10, 5)), (4, 1, (2, 0, 10, 2)),
        (5, 1, None)]


def _plan_backend(line_heights):
    """A backend with only what _text_shadow_plan reads: 10x20 px units, a
    shadow of no reach, a 1000x1000 window, and each font's line height."""
    be = WindowsBackend.__new__(WindowsBackend)
    be._shadow_plans = {}
    be._drop_shadow = (0.0, 0.0, 0.5, 0.0)
    be._dpi_scale = 1.0
    be._base_w, be._base_h = 10.0, 20.0
    be._client_size_px = lambda: (1000, 1000)
    be._text_width = lambda text, style: float(len(text))
    be.measure_line_height = lambda style: line_heights[style.font]
    return be


def test_a_text_shadow_slot_holds_a_tall_fonts_whole_line():
    """A heading's run reaches the bottom of its own line, not of one row:
    a slot one row tall cut its glyphs at the baseline (xefm's README title)."""
    heading = Font(family="Segoe UI", size=28)
    be = _plan_backend({heading: 2.4})
    over = math.ceil(0.25 * 20)
    front = [("text", 0, 0, "body", Style()), ("text", 0, 3, "Title", Style(font=heading))]
    (body, body_rect), (title, title_rect) = [step for step in be._text_shadow_plan(front) if step]
    assert body_rect[3] == 20 + over                    # one row, as before
    assert title_rect[3] == math.ceil(3 * 20 + 2.4 * 20) + over


def _text_and_blits(monkeypatch):
    """Count text draws (into the text buffer or the frame) and the frame's
    bitmap draws (a run out of the buffer; not the buffer's own, which
    composes each run once), and the frame's flushes."""
    calls = {"text": [], "blit": 0, "flush": 0}
    real_layout, real_bitmap, real_flush = native.rt_draw_text_layout, native.rt_draw_bitmap, native.rt_flush
    monkeypatch.setattr(native, "rt_draw_text_layout",
                        lambda rt, x, y, layout, brush, *o: (calls["text"].append((x, y)),
                                                             real_layout(rt, x, y, layout, brush, *o))[1])
    buffer_dcs = set()
    real_context = native.d2d_device_create_context

    def context(*a, **k):
        dc = real_context(*a, **k)
        buffer_dcs.add(dc.addr)
        return dc
    monkeypatch.setattr(native, "d2d_device_create_context", context)

    def bitmap(rt, *a, **k):
        if rt.addr not in buffer_dcs:
            calls["blit"] += 1
        return real_bitmap(rt, *a, **k)

    def flush(rt):
        calls["flush"] += 1
        return real_flush(rt)
    monkeypatch.setattr(native, "rt_draw_bitmap", bitmap)
    monkeypatch.setattr(native, "rt_flush", flush)
    return calls


def _shadowed_rows(backend, texts):
    backend.clear()
    for y, text in enumerate(texts):
        backend.draw_box(0, y, 20, 1, hints={"fill": True}, style=Style(bg=(200, 210, 190)))
        backend.draw_text(1, y, text, style=Style(fg=(22, 32, 22)))
    backend.present()
    _settled(backend)


def _reset(calls):
    calls["text"].clear()
    calls["blit"] = calls["flush"] = 0


def test_drop_shadow_draws_the_text_once_through_the_buffer(monkeypatch):
    """xefm#901: with a text drop shadow, each run is drawn once, into the
    text buffer; the frame blurs the buffer for the shadow and draws the run
    out of it (one bitmap draw a run). A repaint of the same list draws
    neither: the UI bitmap is reused. Without a shadow the buffer goes."""
    backend = WindowsBackend(width=40, height=16, title="puikit-text-shadow-test")
    backend.open()
    _settled(backend)
    calls = _text_and_blits(monkeypatch)
    try:
        backend.set_post_effect(PostEffect(drop_shadow=0.6))
        _shadowed_rows(backend, ("abc", "de"))
        _reset(calls)
        backend._render()
        assert len(calls["text"]) == 2              # each row once, into the buffer
        assert calls["blit"] == 2                   # a run per row (the box breaks it)
        assert calls["flush"] == 0                  # both fit: no wait for the frame
        w, h = backend._client_size_px()
        assert backend._text_buffer.size == (w, 2 * h)   # room for runs of lists before
        _reset(calls)
        backend._render()
        assert calls["text"] == [] and calls["blit"] == 0   # the UI bitmap, drawn again
        # A new list while the UI bitmap holds the old one.
        _shadowed_rows(backend, ("fgh", "ij"))
        backend._ui_cache, backend._ui_cache_front = backend._ui_bitmap, object()
        _reset(calls)
        backend._render()
        assert len(calls["text"]) == 2 and calls["blit"] == 2
        backend.set_post_effect(None)
        assert backend._text_buffer is None       # no shadow, no window-sized bitmap
        _reset(calls)
        backend._render()
        assert len(calls["text"]) == 2 and calls["blit"] == 0
    finally:
        backend.close()


def test_a_full_text_buffer_costs_a_flush_not_the_blur(monkeypatch):
    """More runs than the buffer holds: at the first run past the page, the
    frame flushes and the buffer takes the rest, as a new page. Every run
    still goes through the buffer - blurred, drawn once."""
    backend = WindowsBackend(width=40, height=16, title="puikit-text-shadow-full-test")
    backend.open()
    _settled(backend)
    calls = _text_and_blits(monkeypatch)
    try:
        backend.set_post_effect(PostEffect(drop_shadow=0.6))
        # A run a row, each as wide as the window and padded taller than a row:
        # one per row of the buffer, so sixteen do not fit.
        rows = [f"{i:02d} " + "x" * 36 for i in range(16)]
        monkeypatch.setattr(windows_backend, "_SHADOW_BUFFER_MAX", backend._client_size_px()[1])
        _shadowed_rows(backend, rows)
        _reset(calls)
        backend._render()
        # Each at least once: a page packs the tallest runs first, and a page
        # started at a run the first one left out may take some again.
        assert len(calls["text"]) >= len(rows)
        assert calls["blit"] == len(rows)
        assert calls["flush"] >= 1
    finally:
        backend.close()


def _read_back(dc, bitmap, w: int, h: int) -> bytes:
    """A target bitmap's BGRA pixels, through a CPU-readable copy."""
    import ctypes

    from puikit.backends._win32_native import (
        ComPtr, D2D1_SIZE_U, D2D1_PIXEL_FORMAT, D2D1_BITMAP_PROPERTIES1, hresult_ok,
        DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_PREMULTIPLIED,
    )

    class _MappedRect(ctypes.Structure):
        _fields_ = [("pitch", ctypes.c_uint32), ("bits", ctypes.POINTER(ctypes.c_uint8))]

    props = D2D1_BITMAP_PROPERTIES1(
        D2D1_PIXEL_FORMAT(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_PREMULTIPLIED),
        96.0, 96.0, 2 | 4, None)                     # CANNOT_DRAW | CPU_READ
    out = ctypes.c_void_p()
    hr = dc.call(57, ctypes.c_int32,
                 [D2D1_SIZE_U, ctypes.c_void_p, ctypes.c_uint32,
                  ctypes.POINTER(D2D1_BITMAP_PROPERTIES1), ctypes.POINTER(ctypes.c_void_p)],
                 D2D1_SIZE_U(w, h), None, 0, ctypes.byref(props), ctypes.byref(out))
    assert hresult_ok(hr), hex(hr & 0xFFFFFFFF)
    staging = ComPtr(out.value or 0)
    try:
        hr = staging.call(8, ctypes.c_int32, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p],
                          None, bitmap.addr, None)
        assert hresult_ok(hr), "CopyFromBitmap " + hex(hr & 0xFFFFFFFF)
        mapped = _MappedRect()
        hr = staging.call(14, ctypes.c_int32, [ctypes.c_uint32, ctypes.POINTER(_MappedRect)],
                          1, ctypes.byref(mapped))
        assert hresult_ok(hr), "Map " + hex(hr & 0xFFFFFFFF)
        raw = bytes(ctypes.cast(mapped.bits, ctypes.POINTER(ctypes.c_uint8 * (mapped.pitch * h)))[0])
        staging.call(15, None, [])                   # Unmap
        return b"".join(raw[y * mapped.pitch:y * mapped.pitch + w * 4] for y in range(h))
    finally:
        staging.release()


def _paged_and_roomy(monkeypatch, draw):
    """Render the list ``draw`` makes, with a drop shadow, from a buffer
    roomy enough for every run and from the window-sized one: the frame's
    flushes and the UI bitmap's pixels of each."""
    pixels, flushes, heights = [], [], []
    for roomy in (True, False):
        backend = WindowsBackend(width=40, height=16, title="puikit-text-shadow-page-test")
        backend.open()
        _settled(backend)
        calls = _text_and_blits(monkeypatch)
        try:
            monkeypatch.setattr(windows_backend, "_SHADOW_BUFFER_MAX",
                                16384 if roomy else backend._client_size_px()[1])   # the window's
            backend.set_post_effect(PostEffect(drop_shadow=0.6))
            if roomy:
                with backend._exclusive():
                    w, h = backend._client_size_px()
                    backend._client_size_px = lambda: (w, h * 4)
                    backend._ensure_text_buffer()
                    del backend._client_size_px
            backend.clear()
            draw(backend)
            backend.present()
            _settled(backend)
            with backend._exclusive():
                backend._invalidate_ui_cache()
                _reset(calls)
                backend._render()
                flushes.append(calls["flush"])
                pixels.append(_read_back(backend._render_target, backend._ui_bitmap,
                                         *backend._ui_bitmap_size))
                heights.append(backend._ui_bitmap_size[1])
        finally:
            backend.close()
    diffs = [abs(a - b) for a, b in zip(pixels[0], pixels[1])]
    # A slot's blur reaches a little past the padding: a few levels where the
    # two buffers put different runs beside it. A wrong run is a hundred.
    big = [i for i, d in enumerate(diffs) if d > 4]
    stride = len(pixels[0]) // heights[0]
    return flushes, (len(big), max(diffs), sorted({i // stride for i in big})[:40])


def test_runs_placed_during_the_frame_draw_as_runs_placed_before_it(monkeypatch):
    """xefm#901 hand check: runs past what the buffer took before the frame
    are drawn into it while the frame's batch is open, over the slots of runs
    the frame has already drawn. Each must be read after it is drawn: the
    frame's pixels match the same list drawn from a buffer roomy enough to
    take every run before the frame. (They did not when each such run was
    drawn as the frame reached it, with the buffer's batch left open: the
    frame read slots still holding the earlier runs, and file names landed
    on other rows.)"""
    def draw(backend):
        for y in range(16):
            backend.draw_box(0, y, 20, 1, hints={"fill": True}, style=Style(bg=(200, 210, 190)))
            backend.draw_text(1, y, f"{y:02d} " + "x" * 36, style=Style(fg=(22, 32, 22)))
    flushes, (count, worst, rows) = _paged_and_roomy(monkeypatch, draw)
    assert flushes[0] == 0 and flushes[1] >= 1      # all before the frame; some during it
    assert count == 0, (count, worst, rows)


def test_a_page_always_holds_the_run_it_starts_at(monkeypatch):
    """xefm#901 hand check: the first page, packed tallest first, can leave
    out the list's first run (a short one, behind a run as tall as the
    window); the page started at that run must hold it, or the frame stops
    mid-batch and the window goes black."""
    def draw(backend):
        backend.draw_text(1, 0, "menu", style=Style(fg=(22, 32, 22)))
        backend.draw_box(0, 1, 40, 1, hints={"fill": True}, style=Style(bg=(200, 210, 190)))
        for y in range(1, 16):                       # one run, as tall as the window
            backend.draw_text(0, y, f"{y:02d} " + "y" * 36, style=Style(fg=(22, 32, 22)))
    flushes, (count, worst, rows) = _paged_and_roomy(monkeypatch, draw)
    assert flushes[0] == 0 and flushes[1] >= 1
    assert count == 0, (count, worst, rows)


def test_no_text_buffer_without_a_drop_shadow(monkeypatch):
    backend = WindowsBackend(width=40, height=16, title="puikit-text-shadow-off-test")
    backend.open()
    _settled(backend)
    try:
        backend.clear()
        backend.draw_text(1, 0, "abc", style=Style(fg=(22, 32, 22)))
        backend.present()
        backend._render()
        assert backend._text_buffer is None
    finally:
        backend.close()


def test_the_ui_bitmap_is_kept_until_the_list_changes(monkeypatch):
    """xefm#901: the display list is drawn into an offscreen bitmap once, and a
    frame that does not change it (a background tick, an equal list presented
    again) draws that bitmap; a new list, or a resize, draws the layer again."""
    backend = WindowsBackend(width=40, height=16, title="puikit-ui-bitmap-test")
    backend.open()
    _settled(backend)
    passes = []
    real = backend._render_display_list
    monkeypatch.setattr(backend, "_render_display_list",
                        lambda now, front=None: (passes.append(front), real(now, front))[1])
    try:
        backend.clear()
        backend.draw_text(1, 1, "hello")
        backend.present()
        backend._render()
        backend._render()
        assert len(passes) == 1
        layer = backend._ui_bitmap
        assert layer is not None and backend._ui_cache is layer
        backend.clear()
        backend.draw_text(1, 1, "hello")
        backend.present()
        backend._render()
        assert len(passes) == 1               # an equal list: the pixels stand
        backend.clear()
        backend.draw_text(1, 1, "world")
        backend.present()
        backend._render()
        assert len(passes) == 2
        assert backend._ui_bitmap is layer    # the same bitmap, drawn over
        backend._recreate_render_target()
        backend._render()
        assert len(passes) == 3                      # a new device, a new layer
        assert backend._ui_bitmap is not layer
    finally:
        backend.close()


def test_a_grid_run_is_one_draw_call_on_the_grid(monkeypatch):
    """A row of single-column glyphs is drawn as one spaced text layout, not a
    call per glyph (the macOS grid path's batching), and its glyphs still land
    one base unit apart. A wide glyph is drawn alone in its two-column cell."""
    backend = WindowsBackend(width=40, height=16, title="puikit-grid-run-test")
    backend.open()
    texts, layouts = [], []
    real_text, real_layout = native.rt_draw_text, native.rt_draw_text_layout
    monkeypatch.setattr(native, "rt_draw_text",
                        lambda *a: (texts.append(a[1]), real_text(*a))[1])
    monkeypatch.setattr(native, "rt_draw_text_layout",
                        lambda rt, x, y, layout, brush, *o: (layouts.append((x, layout)), real_layout(rt, x, y, layout, brush, *o))[1])
    try:
        backend.draw_text(2, 1, "file0001.txt", style=Style())
        backend.draw_text(2, 2, "ab\u65e5cd", style=Style())
        backend.present()
        backend._render()
        assert texts == ["\u65e5"]                 # only the wide CJK cell alone
        assert len(layouts) == 3                   # "file0001.txt", "ab", "cd"
        x0, layout = layouts[0]
        assert x0 == 2 * backend._base_w
        widths = native.text_layout_cluster_widths(layout, 12)
        assert widths == pytest.approx([backend._base_w] * 12, abs=1e-3)
        assert layouts[2][0] == (2 + 4) * backend._base_w   # after "ab" + a 2-column glyph
    finally:
        backend.close()


def test_render_with_drop_shadow_effect():
    """The real draw path for the Segment LCD look: text (grid and flow fonts)
    drawn into the text buffer by its own device context, blurred, and drawn
    back out against a live swap chain. A wrong target or an unbalanced batch
    would fault or fail EndDraw here."""
    backend = WindowsBackend(width=40, height=16, title="puikit-lcd-test")
    backend.open()
    try:
        backend.set_post_effect(PostEffect(drop_shadow=0.6))
        assert backend._post_effect is not None and backend._crt is None
        lcd = Style(fg=(22, 32, 22), bg=(209, 225, 173))
        backend.draw_box(0, 0, 20, 6, hints={"fill": True}, style=Style(bg=(209, 225, 173)))
        backend.draw_text(1, 1, "88:88", style=lcd)                       # grid path
        backend.draw_text(1, 3, "segment", style=Style(                   # flow path
            fg=(22, 32, 22), font=Font(family="Consolas", size=16)))
        backend.present()
        backend._render()   # each run through the text buffer
        assert backend._text_buffer is not None
    finally:
        backend.close()


def test_flow_run_keeps_the_primary_baseline_through_fallback(monkeypatch):
    """xefm#788: DirectWrite gives a line the baseline of its tallest run, so
    a glyph the named font lacks (⧸, taken from Segoe UI Symbol, 1.079 em tall)
    used to drop the whole name ~10 px at 40 DIP in Courier New. Every flow run
    must land its baseline where a run of the primary font alone does,
    whichever face fallback (or the CJK override) picked."""
    backend = WindowsBackend(width=60, height=16, title="puikit-fallback-baseline-test")
    backend.open()
    drawn = []
    real_draw = native.rt_draw_text_layout

    def record(rt, x, y, layout, brush):
        drawn.append(y + native.text_layout_get_line_metrics(layout).baseline)
        real_draw(rt, x, y, layout, brush)

    monkeypatch.setattr(native, "rt_draw_text_layout", record)
    try:
        style = Style(font=Font(family="Courier New", size=40))
        names = ["plain.txt", "a\u29f8b.txt", "us \U0001f1fa\U0001f1f8.txt", "\u65e5\u672c.txt"]
        for name in names:
            backend.draw_text(1, 1, name, style=style)
        backend.present()
        backend._render()
        assert len(drawn) == len(names)
        assert max(drawn) - min(drawn) < 0.5, drawn
    finally:
        backend.close()


@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n", "\v", "\f", "\x85", "\u2028", "\u2029"])
def test_flow_run_with_a_line_break_keeps_the_first_lines_baseline(monkeypatch, line_break):
    """NO_WRAP stops DirectWrite wrapping, not breaking: a line break in the
    text still makes a second line, and a one-entry GetLineMetrics answers
    E_NOT_SUFFICIENT_BUFFER. Raised from WM_PAINT, that lost the frame and
    wrote one traceback per paint. Apps draw names they did not write, so the
    run has to draw, its first line where a plain run's is."""
    backend = WindowsBackend(width=60, height=16, title="puikit-line-break-test")
    backend.open()
    drawn = []
    real_draw = native.rt_draw_text_layout

    def record(rt, x, y, layout, brush):
        drawn.append(y + native.text_layout_get_line_metrics(layout).baseline)
        real_draw(rt, x, y, layout, brush)

    monkeypatch.setattr(native, "rt_draw_text_layout", record)
    try:
        style = Style(font=Font())
        backend.draw_text(1, 1, "first", style=style)
        backend.draw_text(1, 1, f"first{line_break}second", style=style)
        backend.present()
        backend._render()
        assert len(drawn) == 2
        assert abs(drawn[0] - drawn[1]) < 0.5, drawn
    finally:
        backend.close()


@pytest.mark.parametrize("line_break", ["\n", "\r", "\v", "\f", "\x85", "\u2028", "\u2029"])
def test_a_line_break_draws_and_measures_as_a_space(line_break):
    """#217: draw_text is one line. DirectWrite would start a second line at
    the break (NO_WRAP included) and measure the run as its longest line; a
    break now draws and measures as one space, as the VT backend's blank
    cell does."""
    backend = WindowsBackend(width=60, height=16, title="puikit-one-line-test")
    backend.open()
    try:
        style = Style(font=Font())
        assert backend.measure_text(f"first{line_break}second", style) == \
            backend.measure_text("first second", style)
        backend.draw_text(1, 1, f"first{line_break}second", style=style)
        assert backend._back[-1][3] == "first second"
    finally:
        backend.close()


@pytest.mark.parametrize("mono, ui", [
    (None, None),                    # the bundled, metrics-matched Noto pair
    ("Courier New", "MS Gothic"),    # UI face shorter in both ascent and descent
    ("Consolas", "Segoe UI"),        # UI face the taller one
])
def test_default_faces_share_one_baseline(monkeypatch, mono, ui):
    """docs/font_system.md §3.1: the mono (grid) and UI default faces put
    their baselines on the same line, and the unit holds either face's line."""
    backend = WindowsBackend(width=60, height=16, title="puikit-line-box-test",
                             base_font=Font(family=mono, size=40, monospace=True),
                             ui_font=Font(family=ui))
    backend.open()
    drawn = {}
    real_text, real_layout = native.rt_draw_text, native.rt_draw_text_layout

    def grid(rt, glyph, fmt, rect, brush):
        ascent, _ = native.font_line_metrics_dwrite(backend._dwrite_factory, fmt)
        drawn.setdefault("grid", rect.top + ascent)
        real_text(rt, glyph, fmt, rect, brush)

    def flow(rt, x, y, layout, brush):
        # A grid run is drawn as a text layout too (one per run), at column 1;
        # the flow run at column 4.
        which = "grid" if x < 3 * backend._base_w else "flow"
        drawn.setdefault(which, y + native.text_layout_get_line_metrics(layout).baseline)
        real_layout(rt, x, y, layout, brush)

    monkeypatch.setattr(native, "rt_draw_text", grid)
    monkeypatch.setattr(native, "rt_draw_text_layout", flow)
    try:
        backend.draw_text(1, 1, "H", style=Style())
        backend.draw_text(4, 1, "H", style=Style(font=Font()))
        backend.present()
        backend._render()
        assert abs(drawn["grid"] - drawn["flow"]) < 0.5, drawn
        for fmt in (backend._fonts[TextAttribute.NORMAL], backend._resolve_style_font(Style(font=Font()))):
            ascent, descent = native.font_line_metrics_dwrite(backend._dwrite_factory, fmt)
            assert backend._base_h >= ascent + descent - 0.01
        assert backend.measure_line_height(Style(font=Font())) == 1.0
        assert backend.font_metrics(Style(font=Font())) == backend.font_metrics(Style(font=Font(monospace=True)))
    finally:
        backend.close()


def test_matched_pair_keeps_the_mono_unit():
    """For the bundled Noto pair the shared box is the mono face's own line."""
    import math
    backend = WindowsBackend()
    backend._init_fonts()
    _, line_h = native.measure_text_dwrite(backend._dwrite_factory, "M", backend._fonts[TextAttribute.NORMAL])
    assert backend._base_h == max(1.0, math.ceil(line_h))


# --- DPI scale vs. cached text formats -------------------------------------


def test_style_font_cache_does_not_survive_a_dpi_change():
    """A text format is created at a point size already multiplied by
    _dpi_scale, so one cached at a different scale draws and measures at the
    wrong size. _rebuild_fonts must drop them all."""
    backend = WindowsBackend()
    prop = Style(font=Font())
    backend._dpi_scale = 1.0
    backend._init_fonts()
    small_px = backend.measure_line_height(prop) * backend._base_h
    backend._dpi_scale = 2.0
    backend._rebuild_fonts()
    large_px = backend.measure_line_height(prop) * backend._base_h
    assert large_px == pytest.approx(2 * small_px, rel=0.05)


def test_open_discards_fonts_resolved_before_the_window_existed():
    """A Panel measures its content-sized widgets at set_layout() time, before
    open() -- when _dpi_scale is still the 1.0 placeholder. open() is the first
    point the window's monitor is known, so nothing resolved before it may
    survive, or on a HiDPI display that text renders at half the size of the
    grid text beside it (which _init_fonts always builds at the real scale)."""
    backend = WindowsBackend(width=40, height=12, title="puikit-dpi-test")
    backend.measure_line_height(Style(font=Font()))
    backend.measure_text("Keyboard hook", Style(font=Font()))
    assert backend._style_fonts, "precondition: the pre-open measure cached a format"
    backend.open()
    try:
        assert backend._style_fonts == {}
        assert backend._line_height_cache == {}
        assert backend._width_cache == {}
    finally:
        backend.close()


def test_system_tray_capability_matches_the_implementation():
    """set_tray is implemented (Shell_NotifyIconW), so the capability must say
    so — an app that asks before calling would otherwise skip a working tray."""
    import inspect

    assert WindowsBackend.PROFILE.supports("system_tray")
    assert WindowsBackend.set_tray is not Backend.set_tray
    # The additive image parameter (a .ico path) is part of the override too.
    assert "image" in inspect.signature(WindowsBackend.set_tray).parameters


# --- multi-window: create_window / WinWindowHandle -------------------------


def _secondary(backend, w=30, h=5, **kw):
    """A secondary window bound to a Panel, plus the panel."""
    from puikit import Panel
    win = backend.create_window(w, h, **kw)
    return win, Panel(backend, window=win)


def test_closing_a_window_drops_its_clear_color():
    # The clear color is recorded per window on every render, keyed by the
    # handle. Left behind, it keeps the handle - and through on_event the app's
    # window object - alive after the close (Keyhac #377).
    from puikit.widgets import Label
    from puikit.layout import VSplit, Item
    backend = WindowsBackend(width=20, height=6, title="puikit-mw-clear")
    backend.open()
    try:
        win, panel = _secondary(backend)
        panel.set_layout(VSplit(Item(Label("x"), weight=1)))
        panel.render()
        assert win in backend._clear_colors
        win.close()
        assert win not in backend._clear_colors
    finally:
        backend.close()


def test_a_window_starts_hidden_and_takes_an_opacity():
    import ctypes
    backend = WindowsBackend(width=20, height=6, title="puikit-mw-opacity",
                             start_hidden=True)
    backend.open()
    try:
        def layered():
            return bool(native.user32.GetWindowLongW(win.hwnd, native.GWL_EXSTYLE)
                        & native.WS_EX_LAYERED)

        def alpha():
            value = ctypes.c_ubyte()
            assert native.user32.GetLayeredWindowAttributes(
                ctypes.c_void_p(win.hwnd), None, ctypes.byref(value), None)
            return value.value

        win = backend.create_window(10, 4, start_hidden=True)
        assert not native.user32.IsWindowVisible(win.hwnd)
        win.set_opacity(1.0)
        assert not layered(), "a window that never fades stays an ordinary one"
        win.set_opacity(0.0)
        assert layered() and alpha() == 0
        win.show()
        assert native.user32.IsWindowVisible(win.hwnd) and alpha() == 0
        win.set_opacity(0.5)
        assert alpha() == 128
        win.set_opacity(3)
        assert alpha() == 255
        win.close()
        win.set_opacity(0.5)  # closed: nothing to do
    finally:
        backend.close()


def test_multi_window_capability_declared():
    assert WindowsBackend.PROFILE.supports("multi_window")


def test_create_window_before_open_raises():
    backend = WindowsBackend(width=20, height=6)
    with pytest.raises(RuntimeError):
        backend.create_window(10, 3)


def test_create_window_is_ui_thread_only():
    backend = WindowsBackend(width=20, height=6, title="puikit-mw-thread")
    backend.open()
    try:
        result = {}

        def worker():
            try:
                backend.create_window(10, 3)
            except Exception as e:  # noqa: BLE001 - the assertion is the type
                result["error"] = e

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        assert isinstance(result.get("error"), RuntimeError)
    finally:
        backend.close()


def test_secondary_window_has_its_own_hwnd_and_display_list():
    from puikit import WindowStyle
    from puikit.widgets import Label

    backend = WindowsBackend(width=40, height=12, title="puikit-mw-main")
    backend.open()
    main = __import__("puikit").Panel(backend)
    main.add(Label("main text"), 0, 0, 20, 1)
    main.render()
    try:
        win, popup = _secondary(
            backend, 30, 5, title="popup",
            style=WindowStyle(frameless=True, topmost=True, activates=False))
        popup.add(Label("popup text"), 0, 0, 20, 1)
        popup.render()
        main.render()  # re-render main AFTER the secondary

        assert win.hwnd and win.hwnd != backend._hwnd
        assert not win.closed
        assert win.window_style.frameless is True
        assert win.size_units == (30.0, 5.0)
        # Each window owns its display list; neither leaks into the other.
        main_text = [c[3] for c in backend._front_main if c and c[0] == "text"]
        popup_text = [c[3] for c in win.front if c and c[0] == "text"]
        assert "main text" in main_text and "popup text" not in main_text
        assert "popup text" in popup_text and "main text" not in popup_text
        # Its own swap chain on the shared device.
        assert win.swap_chain is not None and win.target_bitmap is not None
    finally:
        backend.close()


def test_secondary_window_paints_and_resizes():
    from puikit.widgets import Label

    backend = WindowsBackend(width=40, height=12, title="puikit-mw-paint")
    backend.open()
    try:
        win, popup = _secondary(backend, 30, 5)
        popup.add(Label("painted"), 0, 0, 20, 1)
        popup.render()
        # The real Direct2D path for a secondary window (retarget -> draw ->
        # present), driven through the window procedure as WM_PAINT does.
        backend._handle_message(win.hwnd, native.WM_PAINT, 0, 0)
        # Resizing rebinds its swap-chain bitmap and leaves the device context
        # pointed back at the MAIN window's target.
        before = win.target_bitmap
        backend._handle_message(win.hwnd, native.WM_SIZE, 0, (17 << 16) | 400)
        assert win.target_bitmap is not None and win.target_bitmap is not before
        assert backend._frame_target is backend._target_bitmap
        # The main window still renders after all that.
        backend._render()
    finally:
        backend.close()


def test_secondary_input_goes_to_the_window_not_the_app_handler():
    from puikit.event import EventType
    from puikit.widgets import Button

    backend = WindowsBackend(width=40, height=12, title="puikit-mw-input")
    backend.open()
    app_events = []
    backend._handler = app_events.append
    try:
        clicked = []
        win, popup = _secondary(backend, 30, 5)
        popup.add(Button("Go", on_click=lambda: clicked.append(1)), 0, 0, 10, 1)
        popup.render()
        assert win.on_event is not None  # the Panel bound itself

        # Click inside the button, in that window's client pixels.
        px = int(2 * backend._base_w) | (int(0 * backend._base_h) << 16)
        backend._handle_message(win.hwnd, native.WM_LBUTTONDOWN, 0, px)
        backend._handle_message(win.hwnd, native.WM_LBUTTONUP, 0, px)
        assert clicked == [1]
        assert app_events == []  # the app's main-window handler saw nothing

        # Keyboard too: a chooser's filter field is typed into, so WM_KEYDOWN /
        # WM_CHAR must reach the window's handler, not the app's.
        seen = []
        win.on_event = seen.append
        # VK_DOWN goes through WM_KEYDOWN (_VK_KEYS); a printable character
        # arrives as WM_CHAR, the way TranslateMessage delivers it.
        backend._handle_message(win.hwnd, native.WM_KEYDOWN, native.VK_DOWN, 0)
        backend._handle_message(win.hwnd, native.WM_CHAR, ord("k"), 0)
        assert [(e.type, e.key) for e in seen] == [
            (EventType.KEY, "down"), (EventType.KEY, "k")]
        assert app_events == []
    finally:
        backend._handler = None
        backend.close()


def test_main_window_close_goes_to_the_quit_handler():
    """With a quit handler (Backend.set_quit_handler), the main window's close
    button and Alt-F4 ask the app instead of destroying the window; the app
    quits by calling quit() once it decides to."""
    backend = WindowsBackend(width=40, height=12, title="puikit-quit-request")
    backend.open()
    try:
        asked = []
        backend.set_quit_handler(lambda: asked.append(1))
        assert backend._handle_message(backend._hwnd, native.WM_CLOSE, 0, 0) == 0
        assert asked == [1]
        assert native.user32.IsWindowVisible(backend._hwnd)   # not destroyed
        assert not backend._quit_requested
        backend.quit()
        assert backend._quit_requested
    finally:
        backend.close()


def test_user_close_fires_on_close_and_does_not_quit_the_app():
    backend = WindowsBackend(width=40, height=12, title="puikit-mw-close")
    backend.open()
    try:
        win, _popup = _secondary(backend, 30, 5)
        closed = []
        win.on_close = lambda: closed.append(1)
        backend._handle_message(win.hwnd, native.WM_CLOSE, 0, 0)
        assert closed == [1]
        assert win.closed
        assert not backend._quit_requested       # only the MAIN window quits
        assert win not in backend._secondary_windows
        assert win.swap_chain is None and win.target_bitmap is None
        win.close()                              # idempotent
    finally:
        backend.close()


def test_backend_close_closes_secondary_windows():
    backend = WindowsBackend(width=40, height=12, title="puikit-mw-teardown")
    backend.open()
    win, _popup = _secondary(backend, 30, 5)
    hwnd = win.hwnd
    backend.close()
    assert win.closed
    assert backend._secondary_windows == []
    assert hwnd not in backend._hwnd_windows


# --- multi-window IME: per-window context association ------------------------
#
# IMM32 associates an input context per HWND, so everything the main window
# does for the IME has to be done for a popup too, against the popup's own
# HWND — otherwise a chooser's filter box types ASCII but never composes.


def _has_ime_context(hwnd):
    """ImmGetContext != NULL, i.e. this window currently has an input context
    attached (text mode). NULL == detached by disable_ime (command mode)."""
    from puikit.backends import _win32_ime

    himc = _win32_ime.imm32.ImmGetContext(hwnd)
    if himc:
        _win32_ime.imm32.ImmReleaseContext(hwnd, himc)
    return bool(himc)


def test_secondary_window_starts_ime_gated_like_the_main_window():
    backend = WindowsBackend(width=40, height=12, title="puikit-mw-ime-gate")
    backend.open()
    try:
        win, _popup = _secondary(backend, 30, 5)
        # Its own saved default context, and detached until a field asks for it
        # — a bare `j` in a popup's list must stay a command key.
        assert win.default_himc != 0
        assert not _has_ime_context(win.hwnd)
    finally:
        backend.close()


def test_text_input_engages_the_scoped_window_not_the_main_one():
    backend = WindowsBackend(width=40, height=12, title="puikit-mw-ime-scope")
    backend.open()
    try:
        win, _popup = _secondary(backend, 30, 5)
        # Panel.render() enters _window_scope before _sync_text_input, so this
        # is the state begin_text_input actually sees for a popup's field.
        with backend._window_scope(win):
            backend.begin_text_input()
        assert backend._text_input_hwnd == win.hwnd
        assert _has_ime_context(win.hwnd)
        assert not _has_ime_context(backend._hwnd)  # main window stays gated

        with backend._window_scope(win):
            backend.end_text_input()
        assert backend._text_input_hwnd == 0
        assert not _has_ime_context(win.hwnd)
    finally:
        backend.close()


def test_what_the_ime_says_while_we_cancel_waits_for_the_frame(monkeypatch):
    # Cancelling a composition makes the IME send WM_IME_* at once, from inside
    # end_text_input - which Panel.render calls. Handled there, the window's
    # render was a frame inside the frame, and the process ended
    # (crftwr/yorozu#3, the palette closed mid-composition).
    from puikit.backends import _win32_ime
    from puikit.event import EventType
    backend = WindowsBackend(width=40, height=12, title="puikit-mw-ime-cancel")
    backend.open()
    try:
        win, _panel = _secondary(backend, 30, 5)
        seen = []
        win.on_event = lambda event: seen.append((event.type, backend._active_win))
        monkeypatch.setattr(_win32_ime, "cancel_composition", lambda hwnd: (
            backend._handle_ime_message(hwnd, _win32_ime.WM_IME_ENDCOMPOSITION, 0, 0)))
        with backend._window_scope(win):
            backend.begin_text_input()
            backend.end_text_input()
            assert seen == [], "not from inside the call"
        backend._drain_main_thread_callbacks()
        assert seen == [(EventType.IME_COMPOSITION, win)], "afterwards, in its window"
    finally:
        backend.close()


def test_what_waits_for_a_window_that_closed_meanwhile_is_dropped(monkeypatch):
    from puikit.backends import _win32_ime
    backend = WindowsBackend(width=40, height=12, title="puikit-mw-ime-gone")
    backend.open()
    try:
        win, _panel = _secondary(backend, 30, 5)
        seen = []
        win.on_event = seen.append
        monkeypatch.setattr(_win32_ime, "cancel_composition", lambda hwnd: (
            backend._handle_ime_message(hwnd, _win32_ime.WM_IME_ENDCOMPOSITION, 0, 0)))
        with backend._window_scope(win):
            backend.begin_text_input()
            backend.end_text_input()
        win.close()
        backend._drain_main_thread_callbacks()
        assert seen == []
    finally:
        backend.close()


def test_closing_a_window_mid_text_input_releases_the_flag():
    backend = WindowsBackend(width=40, height=12, title="puikit-mw-ime-close")
    backend.open()
    try:
        win, _popup = _secondary(backend, 30, 5)
        with backend._window_scope(win):
            backend.begin_text_input()
        win.close()  # the popup's Panel never gets to call end_text_input
        assert backend._text_input_active is False
        assert backend._text_input_hwnd == 0
    finally:
        backend.close()


def test_secondary_window_composition_reaches_its_own_panel():
    """WM_IME_COMPOSITION on a popup must produce an IME_COMPOSITION event for
    that window's Panel (inline preedit), not fall through to DefWindowProc's
    floating composition box, and must read the composition from the popup's
    HWND."""
    from puikit.backends import _win32_ime
    from puikit.event import EventType

    backend = WindowsBackend(width=40, height=12, title="puikit-mw-ime-compose")
    backend.open()
    app_events = []
    backend._handler = app_events.append
    try:
        win, _popup = _secondary(backend, 30, 5)
        seen = []
        win.on_event = seen.append
        read_hwnds = []

        original = _win32_ime.read_composition

        def fake(hwnd, lparam):
            read_hwnds.append(hwnd)
            return ("あ", 1, 0, None)

        _win32_ime.read_composition = fake
        try:
            result = backend._handle_message(
                win.hwnd, _win32_ime.WM_IME_COMPOSITION, 0, _win32_ime.GCS_COMPSTR)
        finally:
            _win32_ime.read_composition = original

        assert result == 0  # handled here, never forwarded to DefWindowProc
        assert read_hwnds == [win.hwnd]
        assert [(e.type, e.hints) for e in seen] == [
            (EventType.IME_COMPOSITION, {"preedit": "あ", "caret": 1, "target_start": 0})]
        assert app_events == []  # the main window's handler saw nothing
    finally:
        backend._handler = None
        backend.close()


def test_secondary_window_setcontext_suppresses_the_os_composition_box():
    from puikit.backends import _win32_ime

    backend = WindowsBackend(width=40, height=12, title="puikit-mw-ime-setctx")
    backend.open()
    try:
        win, _popup = _secondary(backend, 30, 5)
        seen = []
        original = _win32_ime.strip_show_composition_window
        _win32_ime.strip_show_composition_window = lambda lp: (seen.append(lp), original(lp))[1]
        try:
            backend._handle_message(
                win.hwnd, _win32_ime.WM_IME_SETCONTEXT, 1,
                _win32_ime.ISC_SHOWUICOMPOSITIONWINDOW)
        finally:
            _win32_ime.strip_show_composition_window = original
        assert seen == [_win32_ime.ISC_SHOWUICOMPOSITIONWINDOW]
    finally:
        backend.close()


# --- animation pacing (WM_TIMER starvation; see _ensure_animation_timer) -------


class _FakeClock:
    """A monotonic clock that advances a fixed step on every read, so the pacing
    logic can be driven deterministically without sleeping."""

    def __init__(self, step=0.010):
        self.now = 1000.0
        self.step = step

    def monotonic(self):
        self.now += self.step
        return self.now


def _armed(monkeypatch, clock):
    """A headless backend with the animation tick armed and _on_animation_tick
    counting instead of rendering. Returns (backend, ticks)."""
    monkeypatch.setattr(windows_backend.time, "monotonic", clock.monotonic)
    be = WindowsBackend()
    ticks = []
    be._on_animation_tick = lambda: ticks.append(1)
    be._anim_timer_running = True
    be._anim_next_tick = clock.now
    return be, ticks


def test_pump_animation_tick_honors_the_frame_deadline(monkeypatch):
    clock = _FakeClock(step=0.001)
    be, ticks = _armed(monkeypatch, clock)
    try:
        be._pump_animation_tick()            # deadline already reached: ticks
        assert len(ticks) == 1
        be._pump_animation_tick()            # 1ms later: too early, no frame
        assert len(ticks) == 1
        for _ in range(30):                  # past the ~16ms frame: ticks again
            be._pump_animation_tick()
        assert len(ticks) == 2
    finally:
        be.close()


def test_pump_animation_tick_is_inert_when_nothing_animates(monkeypatch):
    clock = _FakeClock()
    be, ticks = _armed(monkeypatch, clock)
    try:
        be._anim_timer_running = False
        be._pump_animation_tick()
        assert ticks == []
    finally:
        be.close()


def test_a_slow_frame_never_leaves_the_deadline_in_the_past(monkeypatch):
    # Guards against a tick-storm: advancing the deadline by one frame from a
    # deadline long past would land it behind `now`, so the next pump would fire
    # immediately, _animation_wait_ms would stay 0, and the loop would spin.
    clock = _FakeClock(step=0.200)           # every "frame" takes 200ms
    be, _ticks = _armed(monkeypatch, clock)
    try:
        be._pump_animation_tick()
        assert be._anim_next_tick > clock.now
        clock.step = 0.0                     # hold the clock at the frame it ended on
        assert be._animation_wait_ms() > 0   # so the loop sleeps instead of spinning
    finally:
        be.close()


def test_animation_wait_is_infinite_while_idle_and_bounded_while_animating(monkeypatch):
    clock = _FakeClock(step=0.0)
    be, _ticks = _armed(monkeypatch, clock)
    try:
        assert be._animation_wait_ms() == 0   # a frame is already due
        be._anim_next_tick = clock.now + 0.010
        assert 0 < be._animation_wait_ms() <= 16
        be._anim_timer_running = False
        assert be._animation_wait_ms() == native.INFINITE
    finally:
        be.close()


def test_saturated_message_queue_still_animates(monkeypatch):
    # The regression this pacing exists for: holding a key down floods the queue
    # with autorepeat WM_KEYDOWNs, each dragging a repaint behind it, and WM_TIMER
    # is the lowest-priority message on Windows -- so a loop that waited for the
    # timer to arrive would never tick and an animated background froze until the
    # key was released. Here PeekMessageW always reports a message (the queue is
    # never empty), and frames must still be produced.
    clock = _FakeClock(step=0.010)
    be, ticks = _armed(monkeypatch, clock)
    dispatched = []

    def peek(_msg, _hwnd, _lo, _hi, _flags):
        return 1                              # a message is always waiting

    def dispatch(_msg):
        dispatched.append(1)
        if len(dispatched) >= 20:
            be._quit_requested = True
        return 0

    def never_waits(*_args):
        raise AssertionError("waited for a message while the queue was full")

    monkeypatch.setattr(native.user32, "PeekMessageW", peek)
    monkeypatch.setattr(native.user32, "TranslateMessage", lambda _msg: None)
    monkeypatch.setattr(native.user32, "DispatchMessageW", dispatch)
    monkeypatch.setattr(native.user32, "MsgWaitForMultipleObjectsEx", never_waits)
    try:
        be.run_event_loop(lambda _event: None)
        assert len(dispatched) == 20
        # 20 dispatches x 10ms of clock, one frame per ~16ms: several ticks, not none.
        assert len(ticks) >= 5
    finally:
        be.close()


def test_idle_loop_waits_on_the_queue_instead_of_spinning(monkeypatch):
    # The other half: an empty queue must block in the wait (bounded by the frame
    # deadline) rather than peek in a tight loop.
    clock = _FakeClock(step=0.010)
    be, _ticks = _armed(monkeypatch, clock)
    be._anim_timer_running = False            # nothing animating: an indefinite wait
    waits = []

    def wait(count, handles, timeout, wake_mask, flags):
        waits.append((count, handles, timeout, wake_mask, flags))
        be._quit_requested = True
        return 0

    monkeypatch.setattr(native.user32, "PeekMessageW", lambda *_a: 0)
    monkeypatch.setattr(native.user32, "MsgWaitForMultipleObjectsEx", wait)
    try:
        be.run_event_loop(lambda _event: None)
        assert waits == [(0, None, native.INFINITE, native.QS_ALLINPUT,
                          native.MWMO_INPUTAVAILABLE)]
    finally:
        be.close()


def test_wm_timer_still_ticks_for_native_modal_loops(monkeypatch):
    # The SetTimer source is kept because a native modal loop (a tracked popup
    # menu, a drag) pumps messages while run_event_loop is not running. It goes
    # through the same deadline gate, so it never double-ticks a frame.
    clock = _FakeClock(step=0.001)
    be, ticks = _armed(monkeypatch, clock)
    try:
        be._handle_message(0, native.WM_TIMER, windows_backend._TIMER_ID, 0)
        assert len(ticks) == 1
        be._handle_message(0, native.WM_TIMER, windows_backend._TIMER_ID, 0)
        assert len(ticks) == 1                # same frame: gated, not run twice
    finally:
        be.close()



def test_a_lone_surrogate_measures_and_draws_instead_of_raising():
    """A name an application truncated by UTF-16 units arrives as a lone
    surrogate, and every measure and every draw of the string holding it used
    to raise UnicodeEncodeError - out of a paint, into the window procedure,
    on every mouse move after it. It is one broken character, not a window
    that cannot paint."""
    backend = WindowsBackend(width=30, height=6, title="puikit-surrogate-test")
    backend.open()
    try:
        broken = "a truncated name \ud842"
        assert backend.measure_text(broken) > 0
        backend.draw_text(0, 0, broken)
        backend.present()
        backend._render()
    finally:
        backend.close()


# --- screen marks: a layered, click-through window per mark -------------------


# Declared here rather than in the backend: nothing in puikit calls either,
# and every prototype is explicit on 64-bit (a default c_int restype would
# truncate the HWND GetForegroundWindow returns).
native.user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
native.user32.GetWindowLongW.restype = wintypes.LONG
native.user32.GetForegroundWindow.argtypes = []
native.user32.GetForegroundWindow.restype = wintypes.HWND

_GWL_EXSTYLE = -20


def _mark_pixels(marker):
    """The mark's own DIB read back as (a, r, g, b) per pixel, row-major.

    The only way to check what a mark actually painted: it presents no swap
    chain and gets no WM_PAINT, so its pixels live in the DIB section
    UpdateLayeredWindow was handed."""
    hdc, hbitmap, _previous = marker._surface
    w, h = marker._surface_size
    buffer = (ctypes.c_uint32 * (w * h))()
    info = native.BITMAPINFO()
    info.bmiHeader.biSize = ctypes.sizeof(native.BITMAPINFOHEADER)
    info.bmiHeader.biWidth = w
    info.bmiHeader.biHeight = -h  # top-down, like the surface itself
    info.bmiHeader.biPlanes = 1
    info.bmiHeader.biBitCount = 32
    info.bmiHeader.biCompression = native.BI_RGB
    native.gdi32.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HBITMAP, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_void_p, ctypes.POINTER(native.BITMAPINFO), ctypes.c_uint]
    native.gdi32.GetDIBits(hdc, hbitmap, 0, h, buffer, ctypes.byref(info),
                           native.DIB_RGB_COLORS)

    def at(x, y):
        v = buffer[y * w + x]
        return ((v >> 24) & 255, (v >> 16) & 255, (v >> 8) & 255, v & 255)

    return at


@pytest.fixture
def marking_backend():
    backend = WindowsBackend(width=30, height=8, title="puikit-mark-test")
    backend.open()
    yield backend
    backend.close()


class TestScreenMarks:
    """A rectangle drawn over other applications (capability
    ``screen_markers``). Windows draws one as a layered window whose pixels,
    alpha included, are handed over by UpdateLayeredWindow."""

    def test_a_mark_is_click_through_and_never_activates(self, marking_backend):
        """The properties that make it a mark rather than a window: clicks
        reach what it points at, it carries its own per-pixel alpha, it takes
        no activation and it stays out of Alt-Tab."""
        mark = marking_backend.mark_screen(300, 300, 200, 100)
        ex = native.user32.GetWindowLongW(mark._hwnd, _GWL_EXSTYLE) & 0xFFFFFFFF
        assert ex & native.WS_EX_TRANSPARENT
        assert ex & native.WS_EX_LAYERED
        assert ex & native.WS_EX_NOACTIVATE
        assert ex & native.WS_EX_TOOLWINDOW
        assert ex & native.WS_EX_TOPMOST
        mark.close()

    def test_a_mark_above_a_window_is_just_above_it(self, marking_backend):
        target = marking_backend._hwnd
        mark = marking_backend.mark_screen(300, 300, 200, 100, above=target)
        ex = native.user32.GetWindowLongW(mark._hwnd, _GWL_EXSTYLE) & 0xFFFFFFFF
        assert not ex & native.WS_EX_TOPMOST
        assert native.user32.GetWindow(target, native.GW_HWNDPREV) == mark._hwnd
        assert native.user32.IsWindowVisible(mark._hwnd)
        mark.restack()
        assert native.user32.GetWindow(target, native.GW_HWNDPREV) == mark._hwnd
        mark.close()

    def test_a_window_that_does_not_exist_gets_no_visible_mark(self, marking_backend):
        mark = marking_backend.mark_screen(300, 300, 200, 100, above=0x7FFFFFF0)
        assert not native.user32.IsWindowVisible(mark._hwnd)
        mark.close()

    def test_showing_a_mark_does_not_move_the_foreground(self, marking_backend):
        before = native.user32.GetForegroundWindow()
        mark = marking_backend.mark_screen(300, 300, 200, 100)
        assert native.user32.GetForegroundWindow() == before
        mark.close()

    def test_a_size_given_is_the_size_used(self, marking_backend):
        mark = marking_backend.mark_screen(300, 300, 240, 120)
        rect = wintypes.RECT()
        native.user32.GetWindowRect(mark._hwnd, ctypes.byref(rect))
        assert (rect.right - rect.left, rect.bottom - rect.top) == (240, 120)
        assert (rect.left, rect.top) == (300, 300)
        mark.close()

    def test_without_a_size_it_fits_its_text(self, marking_backend):
        short = marking_backend.mark_screen(300, 300, text="A")
        long = marking_backend.mark_screen(300, 400, text="A much longer label")
        assert long._rect[2] > short._rect[2] > 0
        short.close()
        long.close()

    def test_max_width_is_what_opts_into_wrapping(self, marking_backend):
        """Without a width there is nothing to wrap to, so the only line
        breaks are the ones in the text."""
        text = ("A tooltip long enough that it has to wrap somewhere sensible "
                "rather than run off the edge of the screen.")
        unwrapped = marking_backend.mark_screen(300, 300, text=text)
        wrapped = marking_backend.mark_screen(300, 400, text=text, max_width=220)
        assert wrapped._rect[2] <= 220
        assert unwrapped._rect[2] > 220
        assert wrapped._rect[3] > unwrapped._rect[3], "it should grow down"
        unwrapped.close()
        wrapped.close()

    def test_a_newline_breaks_a_line_without_any_width(self, marking_backend):
        one = marking_backend.mark_screen(300, 300, text="one")
        two = marking_backend.mark_screen(300, 400, text="one\ntwo")
        assert two._rect[3] > one._rect[3]
        one.close()
        two.close()

    def test_it_can_be_moved_and_re_wraps_to_its_new_width(self, marking_backend):
        """Animating a mark is this in a loop. A width is a width whenever it
        arrives, so a mark made narrower re-flows instead of keeping lines
        that no longer fit inside it."""
        text = "A label with enough words in it to wrap more than once."
        mark = marking_backend.mark_screen(300, 300, text=text, max_width=400)
        wide = len(mark._spec["lines"])
        mark.set_rect(500, 320, 200, None)
        rect = wintypes.RECT()
        native.user32.GetWindowRect(mark._hwnd, ctypes.byref(rect))
        assert (rect.left, rect.top) == (500, 320)
        assert rect.right - rect.left == 200
        assert len(mark._spec["lines"]) > wide
        mark.close()

    def test_the_inside_of_an_outline_stays_see_through(self, marking_backend):
        """What a mark is for: the outline is painted, everything else is left
        transparent, so the application underneath shows through the middle."""
        mark = marking_backend.mark_screen(
            300, 300, 200, 100, style=Style(fg=(255, 90, 90)), line_width=4.0)
        at = _mark_pixels(mark)
        assert at(100, 50) == (0, 0, 0, 0), "the interior must paint nothing"
        alpha, red, _g, _b = at(100, 1)
        assert alpha == 255 and red > 200, "the outline must be opaque"
        mark.close()

    def test_a_filled_mark_paints_its_background(self, marking_backend):
        mark = marking_backend.mark_screen(
            300, 300, 200, 100, fill=True,
            style=Style(fg=(0, 0, 0), bg=(250, 240, 170)))
        alpha, r, g, b = _mark_pixels(mark)(100, 50)
        assert (alpha, r, g, b) == (255, 250, 240, 170)
        mark.close()

    def test_a_resized_mark_gets_a_surface_that_fits(self, marking_backend):
        """A DIB section is a fixed size, so the surface is rebuilt while the
        window it feeds survives."""
        mark = marking_backend.mark_screen(300, 300, 200, 100)
        hwnd = mark._hwnd
        mark.set_rect(300, 300, 320, 140)
        assert mark._surface_size == (320, 140)
        assert mark._hwnd == hwnd
        mark.close()

    def test_closing_is_idempotent(self, marking_backend):
        mark = marking_backend.mark_screen(300, 300, 200, 100)
        mark.close()
        assert mark.closed
        mark.close()
        assert mark.closed

    def test_a_timeout_closes_it(self, marking_backend):
        mark = marking_backend.mark_screen(300, 300, 200, 100, timeout=0.01)
        assert not mark.closed
        assert mark._cancel_timeout is not None
        mark.close()

    def test_closing_the_backend_takes_every_mark_off_the_screen(self):
        """A backend that stopped without closing them would leave rectangles
        painted over the user's screen with nothing left to remove them."""
        backend = WindowsBackend(width=30, height=8, title="puikit-mark-test")
        backend.open()
        mark = backend.mark_screen(300, 300, 200, 100)
        backend.close()
        assert mark.closed
        assert not backend._markers
        assert backend._mark_rt is None

    def test_before_open_a_mark_is_closed_rather_than_an_error(self):
        """The base contract: a mark the backend cannot make costs the caller
        nothing and needs no branch."""
        backend = WindowsBackend(width=30, height=8)
        mark = backend.mark_screen(300, 300, 200, 100)
        assert mark.closed


def test_a_press_in_a_secondary_window_captures_that_window(monkeypatch):
    """The mouse capture a press takes belongs to the window pressed in.

    Capture is what keeps a drag alive once the pointer leaves the window it
    started in, and that is precisely what a frameless window's own resize
    edge and drag handle are: dragging an edge outwards, or carrying the
    window by a handle, puts the pointer outside within a few pixels.
    Capturing the *main* window instead sent every later move and the
    button-up there, so those gestures stopped dead at the border - on
    Windows only, since macOS routes a drag to the window that took the
    mouse-down and has no capture to point at the wrong one.
    """
    backend = WindowsBackend(width=30, height=8, title="puikit-test-capture")
    backend.open()
    try:
        window = backend.create_window(20, 6, title="puikit-test-secondary")
        captured = []
        monkeypatch.setattr(native.user32, "SetCapture",
                            lambda hwnd: captured.append(hwnd) or 0)
        with backend._window_scope(window):
            backend._on_mouse_down(native.WM_LBUTTONDOWN, 0)
        assert captured == [window.hwnd]
        assert window.hwnd != backend._hwnd     # the bug's two candidates differ

        # The main window still captures itself when the press is its own.
        captured.clear()
        backend._on_mouse_down(native.WM_LBUTTONDOWN, 0)
        assert captured == [backend._hwnd]
    finally:
        backend.close()


def test_badged_icon_draws_the_dot_into_a_new_icon():
    """set_tray(badge=...) on Windows composites the badge into a copy of the
    tray icon: a new handle the caller owns, the original left untouched."""
    import ctypes

    from puikit.backends import windows_backend as wb

    _h_icon, h_small = wb._load_app_icons()
    if not h_small:
        pytest.skip("no app icon to badge in this process")
    badged = wb._badged_icon(h_small, (230, 40, 40))
    assert badged and badged != h_small
    wb.native.user32.DestroyIcon.argtypes = (ctypes.c_void_p,)
    assert wb.native.user32.DestroyIcon(ctypes.c_void_p(badged))


def test_tray_icon_draws_the_busy_bar_and_a_faint_badge():
    import ctypes

    from puikit.backends import windows_backend as wb

    _h_icon, h_small = wb._load_app_icons()
    if not h_small:
        pytest.skip("no app icon to draw on in this process")
    for args in (((255, 149, 0), 0.3, None), (None, 1.0, 0.5), ((0, 122, 204), 1.0, 1.0)):
        drawn = wb._tray_icon(h_small, *args)
        assert drawn and drawn != h_small
        wb.native.user32.DestroyIcon.argtypes = (ctypes.c_void_p,)
        assert wb.native.user32.DestroyIcon(ctypes.c_void_p(drawn))


def test_the_tray_icon_is_drawn_again_while_it_blinks_or_is_busy():
    """Windows has no animation for a tray icon: a timer draws it again while
    the badge pulses or the bar is busy, and stops when neither is."""
    backend = WindowsBackend()
    backend.open()
    try:
        backend.set_tray(title="probe", badge=(255, 149, 0))
        assert not backend._tray_moving, "a steady badge needs no redraw"
        backend.set_tray_blinking(True)
        assert backend._tray_moving
        backend.set_tray_blinking(False)
        backend.set_tray_busy(True)
        assert backend._tray_moving
        backend.set_tray()
        assert not backend._tray_busy and not backend._tray_blinking
    finally:
        backend.close()


def test_app_icons_are_loaded_once():
    """crftwr/keyhac#185: every set_tray / set_tray_image loaded the app icons
    afresh and never freed them - +6 GDI / +2 USER per call, the GDI quota
    gone in ~14 minutes of tray animation. Loaded once, the handles repeat
    and the process's GDI count stays flat."""
    from puikit.backends import windows_backend as wb

    first = wb._load_app_icons()
    get_gui = wb.native.user32.GetGuiResources
    get_gui.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    get_gui.restype = ctypes.c_uint
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    process = kernel.GetCurrentProcess()
    GR_GDIOBJECTS = 0
    before = get_gui(process, GR_GDIOBJECTS)
    for _ in range(50):
        assert wb._load_app_icons() == first
    assert get_gui(process, GR_GDIOBJECTS) == before


def test_a_busy_queue_still_paints_once_a_frame(monkeypatch):
    """WM_PAINT comes only when the queue is empty, so a stream of input that
    keeps invalidating the window would hold the paint off for as long as it
    lasts. After each dispatched message the loop sends a pending paint itself
    once a frame has passed since the last — and never sooner."""
    be = WindowsBackend.__new__(WindowsBackend)
    be._hwnd = 1234
    be._last_paint = 0.0
    pending = {"region": True}
    sent = []
    monkeypatch.setattr(native.user32, "GetUpdateRect", lambda hwnd, rect, erase: pending["region"])
    monkeypatch.setattr(native.user32, "UpdateWindow", lambda hwnd: sent.append(hwnd))
    clock = {"now": 10.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    be._paint_if_starved()
    assert sent == [1234]                       # waiting since long ago: paint now
    be._last_paint = clock["now"]
    clock["now"] += 0.005
    be._paint_if_starved()
    assert sent == [1234]                       # painted 5 ms ago: let the queue run
    clock["now"] += 0.02
    pending["region"] = False
    be._paint_if_starved()
    assert sent == [1234]                       # nothing to paint
    pending["region"] = True
    be._paint_if_starved()
    assert sent == [1234, 1234]


def test_a_folded_autorepeat_dispatches_every_press(monkeypatch):
    """A held key repeats faster than a busy window takes messages, and Windows
    then folds the repeats into one WM_KEYDOWN's repeat count (lParam bits
    0-15). Each counted press is dispatched, as macOS delivers each repeat."""
    from puikit.backends.windows_backend import _repeat_count
    assert _repeat_count(0) == 1 and _repeat_count(1) == 1
    assert _repeat_count(0x4153_0004) == 4          # scan code and flags above bit 15
    be = WindowsBackend.__new__(WindowsBackend)
    events = []
    monkeypatch.setattr(be, "_dispatch", events.append, raising=False)
    monkeypatch.setattr(windows_backend, "_key_modifiers", lambda: frozenset())
    be._on_key_down(0x28, None, 3)                  # VK_DOWN, three presses folded
    assert [e.key for e in events] == ["down"] * 3
    events.clear()
    be._pending_high_surrogate = None
    be._on_char(ord("a"), 2)
    assert [e.key for e in events] == ["a", "a"]


def test_measure_text_answers_a_repeat_from_its_memo_until_fonts_change(monkeypatch):
    backend = WindowsBackend()
    backend._init_fonts()
    style = Style(font=Font(size=13))
    first = backend.measure_text("file0001.txt", style)
    calls = []
    real = backend._measure_text_uncached
    monkeypatch.setattr(backend, "_measure_text_uncached",
                        lambda *a: (calls.append(a), real(*a))[1])
    assert backend.measure_text("file0001.txt", style) == first and calls == []
    backend._rebuild_fonts()                    # a DPI change: widths change too
    backend.measure_text("file0001.txt", style)
    assert len(calls) == 1


def test_a_click_on_the_toast_runs_the_latest_on_click_once():
    """The callback message names no notification, so only the latest counts."""
    backend = WindowsBackend.__new__(WindowsBackend)
    backend._hwnd_windows = {}
    clicks = []
    backend._notification_click = lambda: clicks.append(1)
    message = (0, windows_backend._WM_TRAY_CALLBACK, 0, native.NIN_BALLOONUSERCLICK)
    assert backend._handle_message(*message) == 0
    assert backend._handle_message(*message) == 0
    assert clicks == [1]


def test_flow_layouts_are_kept_between_frames(monkeypatch):
    """xefm#866: a flow run's layout is built once and drawn again in later
    frames - moved to another row or in another colour - and dropped with the
    formats when the fonts are rebuilt. Measuring builds none for the cache."""
    backend = WindowsBackend(width=60, height=16, title="puikit-flow-layout-cache-test")
    backend.open()
    built = []
    real_build = native.dwrite_create_text_layout

    names = ["report.txt", "議事録.pdf"]

    def counting(factory, text, fmt, *args):
        if text in names:                       # not the line-height probes
            built.append(text)
        return real_build(factory, text, fmt, *args)

    monkeypatch.setattr(native, "dwrite_create_text_layout", counting)
    try:
        style = Style(font=Font(family="Segoe UI", size=14))
        for name in names:                      # measure first, as a pane does
            backend.measure_text(name, style)
        measured = len(built)
        assert not backend._flow_layouts
        for frame in range(3):
            for row, name in enumerate(names):
                fg = (255, 0, 0) if frame == 1 else (200, 200, 200)
                backend.draw_text(2, row + frame, name, style=Style(fg=fg, font=style.font))
            backend.present()
            backend._render()
        assert len(built) - measured == len(names)
        assert len(backend._flow_layouts) == len(names)
        backend._rebuild_fonts()
        assert not backend._flow_layouts
        backend.draw_text(2, 1, names[0], style=style)
        backend.present()
        backend._render()
        assert len(backend._flow_layouts) == 1
    finally:
        backend.close()
    assert not backend._flow_layouts


def test_flow_layout_cache_is_bounded(monkeypatch):
    """The oldest kept layout is released once the cache holds more than
    _FLOW_LAYOUT_CACHE runs."""
    monkeypatch.setattr(windows_backend, "_FLOW_LAYOUT_CACHE", 3)
    backend = WindowsBackend(width=60, height=16, title="puikit-flow-layout-bound-test")
    backend.open()
    try:
        style = Style(font=Font(family="Segoe UI", size=14))
        for i in range(5):
            backend._flow_layout(f"name {i}", style)
        assert [key[0] for key in backend._flow_layouts] == ["name 2", "name 3", "name 4"]
    finally:
        backend.close()


def test_grid_plan_splits_a_run_where_drawing_must():
    """puikit#202: where grid text splits into batched runs and lone cells is
    worked out once per text, and a CJK glyph goes alone only when a CJK face
    is there to take it."""
    backend = WindowsBackend.__new__(WindowsBackend)
    backend._grid_plans, backend._grid_plans_widened = {}, None
    total, plan = backend._grid_plan("ab日本éx", True)
    assert total == 8
    assert plan == (
        (0, "ab", (("a", 1, False), ("b", 1, False))),
        (2, None, (("日", 2, True),)),
        (4, None, (("本", 2, True),)),
        (6, "éx", (("é", 1, False), ("x", 1, False))),
    )
    assert backend._grid_plan("ab日本éx", True) is backend._grid_plan("ab日本éx", True)
    _total, plan = backend._grid_plan("a日", False)
    assert plan == ((0, "a", (("a", 1, False),)), (1, None, (("日", 2, False),)))


def test_grid_plans_are_bounded(monkeypatch):
    monkeypatch.setattr(windows_backend, "_GRID_LAYOUT_CACHE", 3)
    backend = WindowsBackend.__new__(WindowsBackend)
    backend._grid_plans, backend._grid_plans_widened = {}, None
    for i in range(5):
        backend._grid_plan(f"row {i}", True)
    assert [key[0] for key in backend._grid_plans] == ["row 2", "row 3", "row 4"]


def test_a_brush_is_made_once_per_colour(monkeypatch):
    """xefm#901: each (colour, alpha) gets a brush of its own, made on first
    use and kept, so switching colours costs no SetColor; a new render target
    starts the table again, and a table grown past _BRUSH_CACHE (an alpha that
    animated) is emptied between frames."""
    from puikit.backends import windows_backend as wb
    backend = WindowsBackend(width=40, height=10, title="puikit-brush-table-test")
    backend.open()
    _settled(backend)
    made, sets = [], []
    real_make, real_set = native.rt_create_solid_color_brush, native.brush_set_color
    monkeypatch.setattr(native, "rt_create_solid_color_brush",
                        lambda rt, colour: (made.append(1), real_make(rt, colour))[1])
    monkeypatch.setattr(native, "brush_set_color", lambda brush, colour: (sets.append(1), real_set(brush, colour)))
    try:
        backend._drop_brushes()
        backend._set_brush((10, 20, 30))
        first = backend._brush
        backend._set_brush((10, 20, 30))
        assert len(made) == 1
        backend._set_brush((10, 20, 30), 0.5)
        assert backend._brush is not first and len(made) == 2
        backend._set_brush((10, 20, 30))
        assert backend._brush is first and len(made) == 2
        backend._set_brush((10, 20, 30, 128))
        assert len(made) == 3
        assert sets == []
        backend._recreate_render_target()
        assert backend._brushes == {}
        backend._set_brush((10, 20, 30))
        assert backend._brush is not first
        monkeypatch.setattr(wb, "_BRUSH_CACHE", 4)
        for i in range(5):
            backend._set_brush((10, 20, 30), i / 10)
        backend._render()
        assert len(backend._brushes) <= 4
    finally:
        backend.close()


def test_a_com_method_is_resolved_once_per_pointer(monkeypatch):
    """puikit#203: the vtable is read on a pointer's first call of a method,
    not on every call, and a released pointer keeps nothing."""
    backend = WindowsBackend(width=40, height=10, title="puikit-com-bound-test")
    backend.open()
    _settled(backend)                               # the render thread's first frame reads too
    reads = []
    real = native._read_ptr
    monkeypatch.setattr(native, "_read_ptr", lambda address: (reads.append(address), real(address))[1])
    try:
        brush = native.rt_create_solid_color_brush(backend._render_target, native.D2D1_COLOR_F(1, 1, 1, 1))
        native.brush_set_opacity(brush, 0.5)
        first = len(reads)
        assert first == 2                       # the vtable, then the slot
        native.brush_set_opacity(brush, 0.25)
        assert len(reads) == first
        brush.release()
        assert brush._bound is None
    finally:
        backend.close()


def test_a_com_method_called_with_another_signature_is_rebound():
    """A method declared two ways on one pointer is bound for each: the cache
    once kept the first signature, so a c_float array passed where a later
    caller declared c_void_p raised, every frame, on the render thread."""
    import ctypes
    backend = WindowsBackend(width=40, height=10, title="puikit-com-sig-test")
    backend.open()
    _settled(backend)
    try:
        brush = native.rt_create_solid_color_brush(backend._render_target, native.D2D1_COLOR_F(1, 1, 1, 1))
        # IUnknown::QueryInterface (index 0) declared with a char* IID, then a
        # void* one; a null IID only answers E_NOINTERFACE.
        iid = (ctypes.c_float * 4)()
        out = ctypes.c_void_p()
        brush.call(0, ctypes.c_long, [ctypes.c_char_p, ctypes.c_void_p], b"\0" * 16, ctypes.byref(out))
        brush.call(0, ctypes.c_long, [ctypes.c_void_p, ctypes.c_void_p], iid, ctypes.byref(out))
        brush.release()
    finally:
        backend.close()


def test_grid_plans_follow_set_wide_chars():
    from puikit import text
    backend = WindowsBackend.__new__(WindowsBackend)
    backend._grid_plans, backend._grid_plans_widened = {}, None
    assert backend._grid_plan("a○", False)[0] == 2
    text.set_wide_chars("○")
    try:
        assert backend._grid_plan("a○", False)[0] == 3
    finally:
        text.set_wide_chars("")
    assert backend._grid_plan("a○", False)[0] == 2


# --- the frame pipeline (xefm Discussion #901, _render_thread.py) ---


def _pipelined(monkeypatch, **kw):
    monkeypatch.setenv("PUIKIT_RENDER_THREAD", "1")
    backend = WindowsBackend(**kw)
    assert backend._pipeline
    return backend


def test_the_window_scope_is_per_thread():
    # The UI thread scopes a secondary window while it handles that window's
    # messages; the render thread, drawing the main window meanwhile, must
    # still see the main window.
    backend = WindowsBackend()
    marker = object()
    seen = {}
    with backend._window_scope(marker):
        assert backend._active_win is marker
        t = threading.Thread(target=lambda: seen.setdefault("win", backend._active_win))
        t.start()
        t.join()
    assert seen["win"] is None
    assert backend._active_win is None


def test_paint_hands_the_frame_to_the_render_thread(monkeypatch):
    backend = _pipelined(monkeypatch, width=40, height=12, title="puikit-pipeline-test")
    backend.open()
    try:
        thread = backend._render_thread
        assert thread is not None
        drawn_on = []
        render = backend._render
        monkeypatch.setattr(backend, "_render",
                            lambda: (drawn_on.append(threading.get_ident()), render()))
        backend.draw_text(1, 1, "hello")
        backend.present()
        backend._handle_message(backend._hwnd, native.WM_PAINT, 0, 0)
        assert thread.wait_idle()
        assert drawn_on and set(drawn_on) == {thread.ident}
        # The recording is of the list just drawn; a newer list makes it stale
        # without present() releasing it under the render thread.
        front = backend._front_main
        assert backend._ui_cache_front is front
        backend.draw_text(1, 2, "again")
        backend.present()
        assert backend._ui_cache is not None    # not released by present()
        backend._handle_message(backend._hwnd, native.WM_PAINT, 0, 0)
        assert thread.wait_idle()
        assert backend._ui_cache_front is backend._front_main
        assert backend._ui_cache_front is not front
    finally:
        backend.close()
    assert backend._render_thread is None
    assert not thread._thread.is_alive()


def test_resize_and_font_change_wait_for_the_frame(monkeypatch):
    backend = _pipelined(monkeypatch, width=40, height=20, title="puikit-pipeline-resize")
    backend.open()
    try:
        thread = backend._render_thread
        for i in range(20):
            backend.draw_text(1, 1, f"frame {i}")
            backend.draw_text(1, 2, "日本語のファイル名")
            backend.present()
            backend._handle_message(backend._hwnd, native.WM_PAINT, 0, 0)
            if i % 5 == 0:
                lparam = ((60 + i) << 16) | (320 + i)
                backend._handle_message(backend._hwnd, native.WM_SIZE, 0, lparam)
            if i == 10:
                backend.set_base_font(Font(size=16, monospace=True))
        assert thread.wait_idle()
        assert thread.frames >= 1
        assert backend._target_bitmap is not None
    finally:
        backend.close()


def test_a_direct_render_waits_for_the_render_thread(monkeypatch):
    backend = _pipelined(monkeypatch, width=40, height=12, title="puikit-pipeline-direct")
    backend.open()
    try:
        backend.draw_text(1, 1, "hello")
        backend.present()
        backend._handle_message(backend._hwnd, native.WM_PAINT, 0, 0)
        backend._render()   # holds the same lock, so never inside its frame
        assert backend._render_thread.wait_idle()
    finally:
        backend.close()


# --- the timer asks for no frame right after one (xefm#1034) ------------------


class _StillClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


def _ticking(monkeypatch):
    """A headless backend with one live tick callback (a shader background's,
    say), counting the repaints the animation tick asks for."""
    clock = _StillClock()
    monkeypatch.setattr(windows_backend.time, "monotonic", clock.monotonic)
    be = WindowsBackend()
    be._hwnd = 1
    asked = []
    monkeypatch.setattr(windows_backend.native.user32, "InvalidateRect",
                        lambda *a: asked.append(1), raising=False)
    be._tick_callbacks = [lambda: True]
    return be, clock, asked


def test_the_timer_skips_the_frame_right_after_one(monkeypatch):
    be, clock, asked = _ticking(monkeypatch)
    be._last_frame_at = clock.now - 0.004
    be._on_animation_tick()
    assert asked == []


def test_the_timer_draws_when_no_frame_came_lately(monkeypatch):
    be, clock, asked = _ticking(monkeypatch)
    be._last_frame_at = clock.now - 0.020
    be._on_animation_tick()
    assert asked == [1]


def test_call_later_zero_runs_from_the_loop_not_a_timer(monkeypatch):
    """call_later(0) is "once the input waiting is handled": the event loop
    runs it, in order, instead of a WM_TIMER, which takes 10-16 ms - the wait
    a frame Panel put off behind a key's release had (xefm#1034). A fallback
    timer is armed once, for a modal loop of Windows' own, and killed when the
    calls run; a cancelled call does not run."""
    be = WindowsBackend.__new__(WindowsBackend)
    be._hwnd = 1234
    be._soon = []
    be._soon_timer_armed = False
    be._later_timers = {}
    be._later_timer_next_id = 1000
    be._assert_ui_thread = lambda name: None
    be._watch_callback = lambda cb: cb
    timers = []
    monkeypatch.setattr(native.user32, "SetTimer", lambda hwnd, i, ms, cb: timers.append(("set", i, ms)))
    monkeypatch.setattr(native.user32, "KillTimer", lambda hwnd, i: timers.append(("kill", i)))
    ran = []
    be.call_later(0, lambda: ran.append("a"))
    cancel = be.call_later(0, lambda: ran.append("b"))
    be.call_later(0, lambda: ran.append("c"))
    cancel()
    assert ran == [] and timers == [("set", windows_backend._SOON_TIMER_ID, windows_backend._SOON_TIMER_MS)]
    be._run_soon()
    assert ran == ["a", "c"]
    assert timers[-1] == ("kill", windows_backend._SOON_TIMER_ID) and not be._soon_timer_armed
    be.call_later(0.05, lambda: None)            # a real delay still takes a timer
    assert timers[-1] == ("set", 1003, 50)


def test_a_shadow_run_keeps_its_slot_wherever_it_is_drawn():
    """The text shadow's runs stay in the buffer from list to list
    (_cache_text_runs): a run's key leaves out where on screen it is, so a
    scrolled row finds its slot again, but keeps what its pixels depend on -
    text, style and where its glyphs fall within a pixel."""
    be = WindowsBackend.__new__(WindowsBackend)
    be._base_w, be._base_h = 9.0, 19.0
    style = Style(fg=(200, 200, 200))
    run = lambda y, text="name.txt", s=style: (((("text", 2.0, y, text, s),), (10, int(y * 19) - 6, 120, int(y * 19) + 25)))
    assert be._run_key(run(3)) == be._run_key(run(7))
    assert be._run_key(run(3)) != be._run_key(run(3, "other.txt"))
    assert be._run_key(run(3)) != be._run_key(run(3, s=Style(fg=(1, 2, 3))))


def test_a_band_packs_runs_on_shelves_and_a_limit_leaves_out_what_does_not_fit():
    from puikit.backends.windows_backend import _pack_band
    items = [("a", 60, 20), ("b", 30, 20), ("c", 60, 20), ("a", 60, 20), ("d", 10, 5)]
    assert _pack_band(items, 100) == ({"a": (0, 0), "b": (60, 0), "c": (0, 20), "d": (90, 0)}, 40)
    assert _pack_band([("a", 60, 20), ("c", 60, 20), ("d", 60, 20)], 100, limit=40) == \
        ({"a": (0, 0), "c": (0, 20)}, 40)


def _ring_backend(monkeypatch, size):
    """A backend with a text buffer of ``size`` and no device: each band is
    recorded (its top, its height, its runs' texts), not drawn, and the
    buffer never grows."""
    from puikit.backends.windows_backend import _TextBuffer
    be = WindowsBackend.__new__(WindowsBackend)
    be._base_w, be._base_h = 10.0, 20.0
    buffer = _TextBuffer()
    buffer.size = size
    drawn = []
    monkeypatch.setattr(be, "_draw_band", lambda buffer, y0, h, runs: drawn.append(
        (y0, h, sorted(step[0][0][3] for step, _x, _y in runs))))
    monkeypatch.setattr(be, "_grow_text_buffer", lambda need=0: False)
    return be, buffer, drawn


def _ring_plan(texts, w=100):
    style = Style(fg=(1, 1, 1))
    return [((("text", 0.0, float(i), t, style),), (0, i * 20, w, i * 20 + 20))
            for i, t in enumerate(texts)]


def _bands_of(buffer):
    return [(y, h, sorted(k[4][0][2] for k in keys)) for y, h, keys in buffer.bands]


def test_a_list_draws_its_new_runs_as_one_band_at_the_head_of_the_ring(monkeypatch):
    """The runs a list brings are drawn together, one band below the last;
    the runs it shares with the list before are not drawn again."""
    be, buffer, drawn = _ring_backend(monkeypatch, (100, 100))
    assert be._cache_text_runs(buffer, object(), _ring_plan(["a", "b"]))
    assert be._cache_text_runs(buffer, object(), _ring_plan(["b", "c", "d"]))
    assert be._cache_text_runs(buffer, object(), _ring_plan(["b", "c", "d"]))   # nothing new
    assert drawn == [(0, 40, ["a", "b"]), (40, 40, ["c", "d"])]
    assert buffer.head == 80
    assert buffer.placed[0] == (0, 20, 100, 20)       # b, where the first band put it


def test_a_full_ring_drops_its_oldest_band_and_draws_again_what_the_list_still_shows(monkeypatch):
    """Scrolling on: the band that does not fit below the head goes to the
    top, over the oldest bands; a run of theirs the list still draws joins
    the new band, so the free room stays one stretch."""
    be, buffer, drawn = _ring_backend(monkeypatch, (100, 100))
    assert be._cache_text_runs(buffer, object(), _ring_plan(["s", "a", "b"]))      # 0..60
    assert be._cache_text_runs(buffer, object(), _ring_plan(["s", "c", "d"]))      # 60..100
    assert be._cache_text_runs(buffer, object(), _ring_plan(["s", "e"]))           # wraps
    assert drawn[2] == (0, 40, ["e", "s"])            # s was in the band it went over
    assert _bands_of(buffer) == [(60, 40, ["c", "d"]), (0, 40, ["e", "s"])]
    assert buffer.head == 40
    assert be._cache_text_runs(buffer, object(), _ring_plan(["s", "e", "f"]))      # 40..60
    assert drawn[3] == (40, 20, ["f"])


def test_runs_a_buffer_cannot_hold_are_paged(monkeypatch):
    be, buffer, drawn = _ring_backend(monkeypatch, (100, 50))
    assert not be._cache_text_runs(buffer, object(), _ring_plan(["a", "b", "c"]))
    assert buffer.cache == {} and buffer.bands == [] and drawn == []


def test_a_shadow_buffer_its_runs_crowd_grows_twice_as_tall(monkeypatch):
    """When a list's runs do not fit the text buffer, it grows once, to twice
    what they need, so runs keep being found from list to list; the height is
    kept, in window heights, for the buffers made after it."""
    backend = WindowsBackend(width=40, height=16, title="puikit-text-shadow-grow-test")
    backend.open()
    _settled(backend)
    try:
        backend.set_post_effect(PostEffect(drop_shadow=0.6))
        backend._text_buffer_rows = 1.0                      # the window's height
        rows = [f"{i:02d} " + "x" * 36 for i in range(16)]   # a run a row, a window's worth
        _shadowed_rows(backend, rows)
        backend._render()
        w, h = backend._client_size_px()
        assert backend._text_buffer.size[1] >= 2 * h
        assert backend._text_buffer_rows >= 2.0
    finally:
        backend.close()


def test_a_block_puts_on_the_display_list_what_its_calls_would():
    from puikit.panel import _Block
    from puikit.backend import Style
    b = WindowsBackend.__new__(WindowsBackend)
    b._back = []
    b.measure_text = lambda text, style: float(len(text))
    flow = Style(font=__import__("puikit").Font(size=12.0))
    block = _Block((("fill_rect", (0, 0, 10, 1, Style(bg=(1, 2, 3))), {}),
                    ("draw_text", (1, 0, "a", flow), {}),
                    ("draw_text", (2, 0, "b", flow), {}),
                    ("fill_rect", (0, 0, 2, 1, Style(bg=(4, 5, 6))), {"opacity": 0.5})), (10, 1), ())
    b.draw_block(block, 3.0, 4.0)
    assert b._back == [("fill", 3.0, 4.0, 10, 1, Style(bg=(1, 2, 3))),
                       ("text", 4.0, 4.0, "ab", flow),
                       ("fill", 3.0, 4.0, 2, 1, Style(bg=(4, 5, 6)), 0.5)]


# --- pointer shape ---------------------------------------------------------


@pytest.fixture
def pointer_backend(monkeypatch):
    """A backend with a main window and one secondary, no real HWNDs, and the
    cursors SetCursor was given (as IDC_* ids)."""
    applied = []
    monkeypatch.setattr(native.user32, "LoadCursorW", lambda _inst, idc: idc.value)
    monkeypatch.setattr(native.user32, "SetCursor", applied.append)
    monkeypatch.setattr(native.user32, "DefWindowProcW", lambda *a: 0)
    b = WindowsBackend()
    b._hwnd = 100
    popup = windows_backend.WinWindowHandle.__new__(windows_backend.WinWindowHandle)
    popup.hwnd = 200
    b._hwnd_windows[200] = popup
    return b, popup, applied


def _set_cursor_msg(b, hwnd, hit=native.HTCLIENT):
    return b._handle_message(hwnd, native.WM_SETCURSOR, hwnd,
                             (native.WM_MOUSEMOVE << 16) | hit)


def test_pointer_shape_survives_the_next_mouse_move(pointer_backend):
    b, _popup, applied = pointer_backend
    assert _set_cursor_msg(b, 100) == 1
    b.set_pointer_shape("col-resize")   # applied at once: the pointer may be still
    b.set_pointer_shape("col-resize")   # unchanged: nothing to do
    assert _set_cursor_msg(b, 100) == 1
    b.set_pointer_shape(None)
    assert applied == [native.IDC_ARROW, native.IDC_SIZEWE, native.IDC_SIZEWE,
                       native.IDC_ARROW]


def test_unknown_pointer_shape_is_the_arrow(pointer_backend):
    b, _popup, applied = pointer_backend
    b.set_pointer_shape("no-such-cursor")
    _set_cursor_msg(b, 100)
    assert applied == [native.IDC_ARROW]


def test_window_border_keeps_the_system_cursor(pointer_backend):
    b, _popup, applied = pointer_backend
    _set_cursor_msg(b, 100)
    applied.clear()
    HTLEFT = 10
    assert _set_cursor_msg(b, 100, HTLEFT) == 0   # DefWindowProc's answer
    b.set_pointer_shape("text")
    assert applied == []


def test_each_window_keeps_its_own_pointer_shape(pointer_backend):
    b, popup, applied = pointer_backend
    _set_cursor_msg(b, 200)
    applied.clear()
    b.set_pointer_shape("text")         # the main window renders behind the popup
    assert applied == []
    with b._window_scope(popup):
        b.set_pointer_shape("pointer")
    assert applied == [native.IDC_HAND]
    _set_cursor_msg(b, 100)
    _set_cursor_msg(b, 200)
    assert applied[1:] == [native.IDC_IBEAM, native.IDC_HAND]


@pytest.mark.parametrize("hwnd", [100, 200])
def test_a_window_the_pointer_left_does_not_set_it(pointer_backend, hwnd):
    b, popup, applied = pointer_backend
    _set_cursor_msg(b, hwnd)
    applied.clear()
    b._handle_message(hwnd, native.WM_MOUSELEAVE, 0, 0)
    with b._window_scope(popup if hwnd == 200 else None):
        b.set_pointer_shape("text")
    assert applied == []


def test_every_pointer_shape_is_a_real_system_cursor():
    b = WindowsBackend()
    assert all(b._load_cursor(shape) for shape in b._CURSORS)


def test_pointer_shape_on_a_real_window():
    """Through the real window procedure: SendMessage reaches our handler, and
    the OS reports the cursor we asked for."""
    get_cursor = ctypes.WinDLL("user32").GetCursor
    get_cursor.restype = ctypes.c_void_p
    b = WindowsBackend()
    b.open()
    try:
        b.set_pointer_shape("col-resize")
        send = ctypes.WinDLL("user32").SendMessageW
        send.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
        send.restype = ctypes.c_ssize_t
        assert send(b._hwnd, native.WM_SETCURSOR, b._hwnd,
                    (native.WM_MOUSEMOVE << 16) | native.HTCLIENT) == 1
        assert get_cursor() == b._load_cursor("col-resize")
    finally:
        b.close()
