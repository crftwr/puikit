"""PostEffect descriptor, capability gating, and the macOS Core Image mapping."""

import pytest

from puikit import CRT, PostEffect, PROFILE_GUI_WEB, PROFILE_TUI
from puikit.posteffect import PRESETS
from puikit.backends.memory_backend import MemoryBackend

# A tinted, strongly-rolling effect for the tint / roll-render coverage (no named
# preset ships a tint).
TINTED = PostEffect(tint=(70, 240, 130), bloom=0.28, scanline=0.42, vignette=0.4,
                    glow=0.32, roll=0.45)


# --- the backend-agnostic descriptor -------------------------------------------

def test_default_is_a_noop():
    e = PostEffect()
    assert e.name == "crt"
    assert e.tint is None
    assert e.is_noop


def test_any_strength_or_tint_is_not_a_noop():
    assert not PostEffect(bloom=0.2).is_noop
    assert not PostEffect(tint=(0, 255, 0)).is_noop


def test_strengths_are_clamped_to_unit_range():
    e = PostEffect(bloom=5.0, scanline=-1.0, vignette=0.5)
    assert e.bloom == 1.0
    assert e.scanline == 0.0
    assert e.vignette == 0.5


def test_frozen():
    with pytest.raises(Exception):
        PostEffect().bloom = 0.5  # type: ignore[misc]


def test_with_tint_derives_a_copy():
    base = CRT
    tinted = base.with_tint((10, 20, 30))
    assert base.tint is None            # original untouched
    assert tinted.tint == (10, 20, 30)
    assert tinted.bloom == base.bloom   # everything else preserved


def test_presets():
    assert CRT.tint is None             # meant to pair with a monochrome theme
    assert CRT.bloom > 0 and CRT.glow > 0
    assert PRESETS == {"crt": CRT}      # only the CRT preset ships


def test_roll_field():
    assert PostEffect().roll == 0.0
    assert PostEffect(roll=5).roll == 1.0       # clamped
    assert not PostEffect(roll=0.3).is_noop     # roll alone is a real effect


def test_drop_shadow_field():
    assert PostEffect().drop_shadow == 0.0
    assert PostEffect(drop_shadow=5).drop_shadow == 1.0    # clamped
    assert not PostEffect(drop_shadow=0.4).is_noop         # a real (render-pass) effect


# --- capability gating ---------------------------------------------------------

def test_tui_has_no_post_effects():
    assert not PROFILE_TUI.supports("post_effects")


def test_gui_web_off_until_a_backend_implements_it():
    # The shared GUI profile leaves it off; each backend flips it True in its own
    # PROFILE as the composite pass lands (macOS has, the web canvas has not).
    assert not PROFILE_GUI_WEB.supports("post_effects")


def test_memory_backend_no_post_effects_and_base_set_is_a_safe_noop():
    be = MemoryBackend()
    assert not be.capabilities.supports("post_effects")
    # Inherited base no-op: accepting a call without a capability must not raise.
    be.set_post_effect(CRT)
    be.set_post_effect(None)


# --- macOS Core Image mapping (skipped where Core Image is unavailable) ---------

def _macos():
    mb = pytest.importorskip("puikit.backends.macos_backend")
    if not mb._HAS_COREIMAGE:
        pytest.skip("Core Image unavailable")
    return mb


def test_macos_declares_post_effects_when_coreimage_present():
    mb = _macos()
    assert mb.MacOSBackend().capabilities.supports("post_effects")


def test_macos_filter_chain_with_tint():
    mb = _macos()
    # A tinted effect's color chain (scanlines and vignette are painted in the
    # render pass, not filters).
    names = [f.name() for f in mb._build_ci_filters(TINTED)]
    assert names == ["CIColorMonochrome", "CIColorControls", "CIBloom"]


def test_macos_filter_chain_for_crt_has_no_monochrome():
    mb = _macos()
    names = [f.name() for f in mb._build_ci_filters(CRT)]
    assert "CIColorMonochrome" not in names
    assert "CIBloom" in names


def test_macos_bloom_radius_stays_below_scanline_pitch():
    # Bloom is a content filter applied over the painted scanlines, so its radius
    # must stay under the pitch or it washes the lines out (TINTED has scanlines).
    mb = _macos()
    bloom = [f for f in mb._build_ci_filters(TINTED) if f.name() == "CIBloom"][0]
    assert float(bloom.valueForKey_("inputRadius")) <= mb._SCANLINE_PERIOD * 0.6


def test_macos_bloom_radius_uncapped_without_scanlines():
    # With no scanlines to protect, the bloom radius grows with the strength into a
    # wide halo — the scanline-pitch cap only applies when scanlines are drawn.
    mb = _macos()
    bloom = [f for f in mb._build_ci_filters(PostEffect(bloom=0.5))
             if f.name() == "CIBloom"][0]
    assert float(bloom.valueForKey_("inputRadius")) > mb._SCANLINE_PERIOD  # ~9px, not 2


def test_macos_drop_shadow_is_a_text_render_not_a_content_filter():
    """drop_shadow is applied while the glyphs are drawn (an NSShadow attribute on
    the text) — scoped to the text/ink, not a whole-frame composite (that would
    shadow the fills too, giving ugly boxes). So it adds NO content filter, and the
    backend builds a soft, downward NSShadow only when the active effect asks."""
    mb = _macos()
    assert mb._build_ci_filters(PostEffect(drop_shadow=0.6)) == []  # not a content filter
    be = mb.MacOSBackend()
    assert be._drop_shadow_ns() is None  # no active effect -> no shadow
    be._post_effect = PostEffect(drop_shadow=0.6)
    sh = be._drop_shadow_ns()
    assert sh is not None
    assert sh.shadowOffset().height < 0  # cast downward (negative y is down here)
    assert sh.shadowBlurRadius() > 0
    assert be._drop_shadow_ns() is sh  # cached (same object across calls)


def test_macos_roll_band_top_sweeps_through():
    mb = _macos()
    h, bh = 600.0, 48.0
    assert mb._roll_band_top(0.0, h, bh) == -bh          # starts just above the top
    assert mb._roll_band_top(1.0, h, bh) == h            # ends just below the bottom
    assert 0 < mb._roll_band_top(0.5, h, bh) < h         # mid-sweep is on screen


def test_macos_roll_scheduling_lifecycle():
    import time
    mb = _macos()
    be = mb.MacOSBackend()
    be.set_post_effect(CRT)                               # roll > 0
    be._roll_user_active = lambda t: True                # pretend the app is in use
    assert be._crt_roll is not None
    assert be._crt_roll_tick in be._tick_callbacks
    assert not be._roll_active()                          # waits before first roll

    be._crt_roll["next"] = time.monotonic() - 1          # due now
    be._crt_roll_tick()
    assert be._roll_active()                              # a roll started

    be._crt_roll["start"] = time.monotonic() - 999       # past its duration
    be._crt_roll_tick()
    assert not be._roll_active()                          # and ended

    be.set_post_effect(None)                             # clearing stops it
    assert be._crt_roll is None
    assert be._crt_roll_tick() is False                  # tick unregisters itself


def test_macos_roll_gated_on_active_use():
    import time
    mb = _macos()
    be = mb.MacOSBackend()
    be.set_post_effect(CRT)
    now = time.monotonic()
    be._crt_roll["next"] = now - 1                        # a roll is due
    # No key window -> not active: the due roll must NOT start, and the ticker
    # parks itself (returns False) so it stops consuming frames while idle.
    assert be._roll_user_active(now) is False
    assert be._crt_roll_tick() is False
    assert not be._roll_active()
    # Actively used -> the due roll starts.
    be._roll_user_active = lambda t: True
    assert be._crt_roll_tick() is True
    assert be._roll_active()
    # An in-flight roll keeps going to completion even if the app goes inactive.
    be._roll_user_active = lambda t: False
    assert be._crt_roll_tick() is True
    assert be._roll_active()


def test_macos_dispatch_records_input_activity():
    from puikit import Event, EventType
    mb = _macos()
    be = mb.MacOSBackend()
    be._last_input_time = 0.0
    be._dispatch(Event(type=EventType.MOUSE_MOVE, x=1.0, y=1.0))
    assert be._last_input_time > 0.0


# --- the post effect's layer over the UI (scanlines, vignette, roll band) ----------

def _fx_backend(w, h, effect):
    """A backend with a view and a container of w x h points (no window), the
    effect set: its layers are built as on screen."""
    mb = _macos()
    if not mb._HAS_QUARTZ:
        pytest.skip("Quartz unavailable")
    from AppKit import NSView
    from Foundation import NSMakeRect
    be = mb.MacOSBackend()
    be._container = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
    be._view = mb._PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
    be._container.addSubview_(be._view)
    be.set_post_effect(effect)
    return mb, be


def _render_layer(layer, w, h, base):
    """``layer`` composited over a ``base`` grey (0..1) in a w x h bitmap; a
    function (fx, fy) -> grey (green channel) at fractions of the size, fy from
    the top."""
    import Quartz as Q
    bpr = w * 4
    data = bytearray(bpr * h)
    ctx = Q.CGBitmapContextCreate(data, w, h, 8, bpr, Q.CGColorSpaceCreateDeviceRGB(),
                                  Q.kCGImageAlphaPremultipliedLast)
    Q.CGContextSetRGBFillColor(ctx, base, base, base, 1.0)
    Q.CGContextFillRect(ctx, ((0, 0), (w, h)))
    layer.renderInContext_(ctx)
    Q.CGContextFlush(ctx)

    def grey(fx, fy):
        x = min(int(fx * w), w - 1)
        y = min(int(fy * h), h - 1)            # memory row 0 is the top
        return data[y * bpr + x * 4 + 1] / 255.0
    return grey


def test_macos_effect_layers_follow_the_effect():
    """Scanlines, vignette and the roll band are layers over the UI view, built
    for the parts the effect has and dropped with it - the UI is never drawn
    again for them."""
    mb, be = _fx_backend(200, 60, TINTED)
    fx = be._fx_layer
    assert fx is not None and fx.superlayer() is be._container.layer()
    assert fx.zPosition() > be._view.layer().zPosition()       # over the UI
    assert set(be._fx_parts) == {"scan", "vignette", "band"}
    scan = be._fx_parts["scan"]
    assert scan.instanceCount() >= 60 / mb._SCANLINE_PERIOD    # rows down the window
    be.set_post_effect(PostEffect(vignette=0.5))
    assert set(be._fx_parts) == {"vignette"}
    be.set_post_effect(PostEffect(tint=(0, 255, 0)))           # colour filters only
    assert be._fx_layer is None
    assert be._container.layer().sublayers() is None or all(
        layer is not fx for layer in be._container.layer().sublayers())


def test_macos_effect_layers_outlive_a_background_dropped():
    """A shader background's layer dropped (a theme with none after one with
    one) gave up the container's layer backing, and the effect's layer with
    it: they stay."""
    CALayer = pytest.importorskip("Quartz").CALayer
    mb, be = _fx_backend(200, 60, TINTED)
    be._metal_layer = CALayer.layer()
    be._container.layer().insertSublayer_atIndex_(be._metal_layer, 0)
    be._drop_shader_layer()
    assert be._container.layer() is not None
    assert be._fx_layer.superlayer() is be._container.layer()


def test_macos_effect_layers_are_rebuilt_in_a_new_container_layer():
    mb, be = _fx_backend(200, 60, TINTED)
    old = be._fx_layer
    be._container.setWantsLayer_(False)            # something else gave it up
    be._sync_effect_layer()
    assert be._fx_layer is not old
    assert be._fx_layer.superlayer() is be._container.layer()


def test_macos_effect_layers_refit_on_resize():
    NSMakeSize = pytest.importorskip("Foundation").NSMakeSize
    mb, be = _fx_backend(200, 60, TINTED)
    be._container.setFrameSize_(NSMakeSize(300, 400))
    be._on_resize = be._on_resize  # the real handler
    be._sync_effect_layer()
    assert be._fx_layer.frame().size.height == 400
    assert be._fx_parts["scan"].instanceCount() >= 400 / mb._SCANLINE_PERIOD


def test_macos_a_post_effect_does_not_redraw_an_unchanged_frame():
    """With the moving parts in layers, an unchanged list is not drawn again
    because an effect is on (it was, every frame, while they were painted)."""
    mb, be = _fx_backend(200, 60, TINTED)
    be._paint_state = lambda: ()                   # what else is painted: unchanged
    frame = [("text", 0, 0, "x", None)]
    be._frame_unchanged([], frame)                 # the first frame is drawn
    assert be._frame_unchanged(frame, list(frame)) is True


def test_macos_vignette_is_aspect_correct_on_a_wide_window():
    """The vignette darkens all four edges alike on a wide, short window (no
    porthole, the bug CIVignette caused): the radial gradient's ellipse fits the
    layer."""
    w, h = 200, 60
    mb, be = _fx_backend(w, h, PostEffect(vignette=0.85))
    grey = _render_layer(be._fx_parts["vignette"], w, h, 1.0)
    center = grey(0.5, 0.5)
    left, right = grey(0.01, 0.5), grey(0.99, 0.5)
    top, bottom = grey(0.5, 0.01), grey(0.5, 0.99)
    corner = grey(0.01, 0.01)
    assert center > 0.9, "center should stay clear"
    assert corner < center - 0.3, "corners should darken"
    assert abs(left - right) < 0.05 and abs(top - bottom) < 0.05
    assert abs(left - top) < 0.15, f"L/R vs T/B mismatch: {left:.2f} vs {top:.2f}"


def test_macos_roll_band_brightens_where_it_sits():
    """The band lifts the rows it covers, brightest toward its leading (lower)
    edge, and leaves the rest dark."""
    w, h = 16, 400
    mb, be = _fx_backend(w, h, PostEffect(tint=TINTED.tint, roll=TINTED.roll))
    band = be._fx_parts["band"]
    band.setPosition_((w / 2.0, h / 2.0))          # mid-sweep (y grows up)
    grey = _render_layer(be._fx_layer, w, h, 0.0)  # the parent places the band
    rows = [grey(0.5, k / 100.0) for k in range(100)]
    peak = max(range(100), key=lambda k: rows[k])
    assert rows[peak] > 0.15, "band should brighten its rows"
    assert rows[5] < 0.05 and rows[95] < 0.05, "away from the band stays dark"
    # Brightest below the band's middle (its leading edge, moving down).
    assert peak / 100.0 > 0.5


def test_macos_a_roll_is_moved_by_core_animation():
    import time
    mb, be = _fx_backend(200, 300, TINTED)
    be._roll_user_active = lambda t: True
    be._crt_roll["next"] = time.monotonic() - 1     # due now
    be._crt_roll_tick()
    assert be._roll_active()
    anim = be._fx_parts["band"].animationForKey_("roll")
    assert anim is not None
    assert anim.fromValue() > 300 > 0 > anim.toValue()      # top to bottom, y up


def test_macos_roll_is_bottom_weighted():
    """The band is dim at its top (trailing) edge and strongest toward its bottom
    (leading) edge. Tested on the pure falloff, so it's independent of the view's
    flipped-vs-not drawing frame."""
    mb = _macos()
    assert mb._roll_falloff(0.0) == 0.0            # top edge: no light
    assert mb._roll_falloff(0.1) < mb._roll_falloff(0.8)  # weaker up top
    upper = sum(mb._roll_falloff(k / 100.0) for k in range(0, 50)) / 50
    lower = sum(mb._roll_falloff(k / 100.0) for k in range(50, 100)) / 50
    assert lower > upper, "lower half should carry more of the band's intensity"


def test_macos_tint_color_is_carried_through():
    mb = _macos()
    mono = mb._build_ci_filters(TINTED)[0]
    c = mono.valueForKey_("inputColor")
    r, g, b = TINTED.tint
    assert round(c.red() * 255) == r
    assert round(c.green() * 255) == g
    assert round(c.blue() * 255) == b


def test_macos_noop_and_none_produce_empty_chain():
    mb = _macos()
    assert mb._build_ci_filters(PostEffect()) == []
    assert mb._build_ci_filters(None) == []
