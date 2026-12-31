"""macOS native GUI backend built on PyObjC.

Uses whatever macOS frameworks fit the job — AppKit/Cocoa for windows and
events today; CoreGraphics, CoreText, and others as rendering grows.

The backend keeps a display list of drawing intents (text runs, boxes,
scrollbars, icons, images) in base-unit coordinates; a custom NSView renders the
list in pixels on each draw pass, so the same widget code that runs on
curses gets real rectangles, color text, and emoji icons here.

A compiled C++ CoreText extension is planned for the hot rendering path
(see CLAUDE.md, Multi-Language Policy); this pure-PyObjC renderer is the
reference implementation and the graceful fallback when the extension is
unavailable.
"""

from __future__ import annotations

import math
import logging
import os
import random
import sys
import time
import uuid
import warnings
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from collections.abc import Callable
from typing import Any

from AppKit import (
    NSApp,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSApplicationActivationPolicyRegular,
    NSAppearance,
    NSAppearanceNameAqua,
    NSAppearanceNameDarkAqua,
    NSAttributedString,
    NSBackingStoreBuffered,
    NSBezierPath,
    NSBitmapImageRep,
    NSColor,
    NSCursor,
    NSDate,
    NSDeviceRGBColorSpace,
    NSDefaultRunLoopMode,
    NSDragOperationCopy,
    NSDragOperationLink,
    NSDragOperationMove,
    NSDragOperationNone,
    NSDraggingItem,
    NSEvent,
    NSEventMaskAny,
    NSEventMaskKeyDown,
    NSEventMaskKeyUp,
    NSEventMaskLeftMouseDown,
    NSEventMaskLeftMouseDragged,
    NSEventMaskLeftMouseUp,
    NSEventMaskOtherMouseDown,
    NSEventMaskOtherMouseUp,
    NSEventMaskRightMouseDown,
    NSEventMaskRightMouseUp,
    NSEventMaskScrollWheel,
    NSEventModifierFlagCommand,
    NSEventModifierFlagControl,
    NSEventModifierFlagOption,
    NSEventModifierFlagShift,
    NSEventTypeApplicationDefined,
    NSEventTypeRightMouseDown,
    NSEventTypeRightMouseUp,
    NSEventTypeKeyDown,
    NSPasteboard,
    NSPasteboardTypeFileURL,
    NSPasteboardTypeHTML,
    NSPasteboardTypeRTF,
    NSPasteboardTypeString,
    NSTimer,
    NSBoldFontMask,
    NSFont,
    NSFontAttributeName,
    NSWindowAbove,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorIgnoresCycle,
    NSWindowCollectionBehaviorTransient,
    NSFontManager,
    NSFontWeightBold,
    NSFontWeightRegular,
    NSForegroundColorAttributeName,
    NSItalicFontMask,
    NSImage,
    NSKernAttributeName,
    NSMutableAttributedString,
    NSShadowAttributeName,
    NSStrokeWidthAttributeName,
    NSMutableParagraphStyle,
    NSParagraphStyleAttributeName,
    NSCompositingOperationCopy,
    NSCompositingOperationSourceOver,
    NSGraphicsContext,
    NSRectClip,
    NSRectFill,
    NSRectFillUsingOperation,
    NSShadow,
    NSTerminateCancel,
    NSTerminateNow,
    NSTextInputContext,
    NSTrackingActiveAlways,
    NSTrackingActiveInKeyWindow,
    NSTrackingArea,
    NSTrackingCursorUpdate,
    NSTrackingInVisibleRect,
    NSTrackingMouseEnteredAndExited,
    NSTrackingMouseMoved,
    NSStrikethroughStyleAttributeName,
    NSUnderlineColorAttributeName,
    NSUnderlineStyleAttributeName,
    NSUnderlineStyleSingle,
    NSUnderlineStyleThick,
    NSView,
    NSWorkspace,
    NSFloatingWindowLevel,
    NSNormalWindowLevel,
    NSWindowAnimationBehaviorNone,
    NSWindow,
    NSPanel,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskFullSizeContentView,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskNonactivatingPanel,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
    NSWindowStyleMaskUtilityWindow,
    NSWindowTitleHidden,
)
from Foundation import (
    NSAffineTransform,
    NSMakeRange,
    NSMakeRect,
    NSMakeSize,
    NSNotFound,
    NSNumber,
    NSObject,
    NSRunLoop,
    NSRunLoopCommonModes,
    NSURL,
    NSZeroPoint,
)
import objc
from PyObjCTools import AppHelper

from ..background import Scene, Shader, Wallpaper
from . import _macos_accessibility, _screen_mark, _shader_graph
from ._drop_policy import drop_operation_macos
from ._metal import HAVE_METAL as _HAS_METAL, MetalBackground, PIXEL_FORMAT as _METAL_PIXEL_FORMAT
from ._metal_scene import MetalSceneRenderer

#: What runs on a GPU layer as a background or foreground: PuiKit's passes
#: (Shader) or the app's puikit.gpu draw (Scene, #308).
_SCENES = (Shader, Scene)
from ._render_scale import ScaleCalibration
from ._scene_motion import SceneMotion, approach as _scene_approach, motion_alias as _motion_alias
from ._scene_motion import smoothstep as _scene_smoothstep

try:
    from Quartz import CAMetalLayer, CATransaction
except ImportError:  # pragma: no cover - older/partial PyObjC
    CAMetalLayer = None
    CATransaction = None
from .. import _fatal
from ..backend import Backend, DEFAULT_STYLE, EventHandler, ScreenMarker, Style, TextAttribute, WindowHandle, WindowStyle, _block_commands, _moved_command, _run_tick_callbacks, is_transparent
from ..capability import PROFILE_GUI_DESKTOP, CapabilityProfile
from ..image import is_raster, source_key
from ._image_cache import MISS, ImageCache
from . import _image_loader as _loader
from ..widgets import _terminal_trace
from ._macos_image_loader import decode as _decode_image
from ._macos_image_loader import pixel_size as _imageio_pixel_size
from ._macos_image_loader import vector_size as _vector_size
from ..easing import resolve as _resolve_easing
from ..event import CONTROL_CHAR_KEYS, Event, EventType, char_key_event, is_typed_char
from ..font import Font, FontMetrics, FontWeight, default_face
from ..text import _one_line, cjk_segments, display_width, glyph_runs as _glyph_runs, utf16_units

try:
    from Quartz import (
        CGColorSpaceCreateDeviceRGB,
        CGContextBeginTransparencyLayer,
        CGContextDrawLinearGradient,
        CGContextDrawRadialGradient,
        CGContextEndTransparencyLayer,
        CGContextRestoreGState,
        CGContextSaveGState,
        CGContextScaleCTM,
        CGContextSetAlpha,
        CGContextTranslateCTM,
        CGGradientCreateWithColorComponents,
        kCGGradientDrawsAfterEndLocation,
        kCGGradientDrawsBeforeStartLocation,
    )

    _HAS_QUARTZ = True
    _DEVICE_RGB = CGColorSpaceCreateDeviceRGB()
except ImportError:  # animation gracefully degrades to immediate switches
    _HAS_QUARTZ = False
    _DEVICE_RGB = None

#: Vignette falloff, in units of the rect's half-extent after an aspect-correct
#: scale (see _fx_vignette): clear out to _INNER, fully dark by _OUTER.
#: Edge midpoints sit at radius 1.0, corners at ~1.41 — so _OUTER just past the
#: corners darkens them most while leaving the mid-edges only partly dimmed.
_VIGNETTE_INNER = 0.55
_VIGNETTE_OUTER = 1.45

#: Rolling "vertical hold" band (see _fx_band / _crt_roll_tick). A roll
#: fires every _ROLL_GAP seconds (randomized in that range) and sweeps a band of
#: height _ROLL_BAND_H points down the screen over _ROLL_DUR seconds.
_ROLL_GAP = (5.0, 13.0)
_ROLL_DUR = (1.6, 3.2)
_ROLL_BAND_H = 144.0
#: Rolls only fire while the app is being used: its window is key AND the last
#: key/mouse input was within this many seconds. Keeps the 60fps sweep (and its
#: redraw cost) off when the user is away or in another app. An in-flight roll
#: always finishes regardless.
_ROLL_IDLE_TIMEOUT = 60.0
#: Where the band is brightest, as a fraction from its top (0) to bottom (1): the
#: leading (lower) edge is the bright head, with the intensity ramping up from the
#: weak upper trail to the peak, then a short fade over the final stretch.
_ROLL_PEAK = 0.85


def _roll_band_top(progress: float, view_h: float, band_h: float) -> float:
    """Top-edge y (flipped coords: 0 = screen top) of the rolling band at
    ``progress`` 0..1. At 0 the band sits just above the top; at 1 just below the
    bottom — so it sweeps fully through the screen. Pure, for unit tests."""
    return progress * (view_h + band_h) - band_h


def _cg_rgba(r: float, g: float, b: float, a: float) -> Any:
    """A device-RGB CGColor, for the effect's layers (the colours the render
    pass drew them in)."""
    from Quartz import CGColorCreate
    return CGColorCreate(_DEVICE_RGB, (r, g, b, a))


def _roll_falloff(pos: float) -> float:
    """Bottom-weighted intensity across the band at fractional position ``pos``
    (0 = band top / trailing, 1 = leading/bottom edge): ramps up from the weak top
    to a peak at ``_ROLL_PEAK``, then a short fade to the leading edge. Pure."""
    if pos <= _ROLL_PEAK:
        return pos / _ROLL_PEAK
    return (1.0 - pos) / (1.0 - _ROLL_PEAK)

try:
    # Core Image drives the color side of the post-processing effect (tint / glow
    # / bloom / vignette). Kept in its own guard: without it the post_effects
    # capability is declared off and set_post_effect no-ops, exactly like a
    # backend that never had it. NOTE scanlines are NOT a CIFilter — AppKit's
    # layer content filters only honor Apple's built-in CIFilters, silently
    # dropping a custom CIFilter/CIKernel subclass — so scanlines are a layer of
    # in a layer of their own over the UI instead (see _sync_effect_layer).
    from Quartz import CIColor, CIFilter

    _HAS_COREIMAGE = True
except ImportError:
    _HAS_COREIMAGE = False

#: Scanline pitch in points (one dark + one light row). The CIBloom radius is
#: capped against it when scanlines are on (see _build_ci_filters): it was what
#: kept a bloom from washing out lines painted under it. The lines now lie over
#: the bloom, in the effect's layer; the cap stays, part of the look every
#: backend draws (docs/post_effects.md section 4).
_SCANLINE_PERIOD = 4.0

try:
    import CoreText

    _HAS_CORETEXT = True
except ImportError:  # bundled-font registration unavailable; use OS system fonts
    _HAS_CORETEXT = False

_DEFAULT_FG = (230, 230, 230)
_DEFAULT_BG = (24, 24, 24)

#: An animated background is the one thing that keeps a file manager redrawing
#: while nobody is using it, so it coasts to a stop when the app goes idle or
#: loses focus and spins back up on the next input — the same park/re-arm shape
#: as the CRT roll ticker (see ``_ensure_roll_ticker``), which is re-armed from
#: ``_dispatch``.
#:
#: The *ramp* matters as much as the parking. Cutting the motion dead would be as
#: noticeable as the motion itself, so the rate eases between 0 and 1 over these
#: spans rather than switching: the scene visibly coasts to a halt and glides back
#: up. Resuming is quicker than stopping so input feels answered, and both ends of
#: each ramp are smoothed (see ``_smoothstep``) so the speed never changes abruptly.
#:
#: What the scene comes to rest *as* is the scene's own call (``Shader.idle``): it
#: either holds its last frame or dissolves away to the backdrop. A scene that is
#: nothing but motion has no frame worth freezing on, so it asks to fade.
#:
#: The two rest states want opposite things from the rate, which is why they are
#: separate rules rather than one shared ramp. A *freezing* scene rides the
#: coast-down ramp below, because the ramp is how it arrives at the frame it will
#: hold. A *dissolving* scene keeps full speed and simply goes: slowing it as well
#: would put a visible deceleration on screen for the whole fade, which is the
#: "it stopped" reading the fade exists to avoid. Its presence ramp (``_bg_fade``)
#: uses these same spans; its rate does not ramp at all.
#:
#: Seconds of no input before the animation starts slowing.
_BG_IDLE_TIMEOUT = 15.0
#: How long the drawable keeps a size before the background's scale is
#: measured for it (_render_scale): not on every step of a resize.
_BG_SCALE_SETTLE = 0.3
#: Seconds the coast-down and the spin-up take. Long on purpose: at these spans the
#: rate changes by under 0.2% of full speed per frame, which puts the change below
#: the threshold where the eye reads it as the animation "doing" something. The
#: cost is that the background keeps running for the ramp's length after you stop
#: — parking is deferred, not skipped.
_BG_RAMP_DOWN = 40.0
_BG_RAMP_UP = 15.0
#: How many frames the tick will retry a final frame the compositor withheld a
#: drawable for before parking anyway. Half a second: long enough to outlast a
#: resize or a moment of occlusion, short enough that a window which can never
#: present does not hold the frame timer open on the strength of one lost frame.
_BG_PARK_RETRIES = 30

#: NSView autoresizing masks (AppKit constants, spelled out so the import block
#: does not have to carry two more names): the UI view tracks its container's size.
_NS_VIEW_WIDTH_SIZABLE = 2
#: NSRectEdgeMaxY: in a flipped view, the bottom edge of a rect.
_NS_MAX_Y_EDGE = 3
_NS_VIEW_HEIGHT_SIZABLE = 16

#: Eases 0..1 with zero slope at both ends (shared: _scene_motion).
_smoothstep = _scene_smoothstep


#: Moves a ramp toward its target (shared with the foreground: _scene_motion).
_approach = _scene_approach


#: ``PUIKIT_BG_PROFILE=1`` prints a timing summary for the animated background
#: every :data:`_BG_PROFILE_FRAMES` frames: how long the scene's generator ran, how
#: long stroking it took, and the whole frame for comparison. Off by default and
#: costs nothing when off — the timing calls are behind this flag, not merely
#: discarded — so it can be left in place. Aimed at answering "is a dense scene
#: affordable on the real window context?", which an offscreen bitmap benchmark
#: cannot: this measures the layer-backed view the app actually draws into.
_BG_PROFILE = bool(os.environ.get("PUIKIT_BG_PROFILE"))
_BG_PROFILE_FRAMES = 60

# Bundled default fonts (puikit/fonts): Noto Sans + Noto Sans Mono — the same
# metrics-matched superfamily the Windows backend bundles, so an unnamed default
# Font() resolves to the same faces on both platforms and the base unit (derived
# from the mono face) fits the UI face without text clipping. Registered with
# Core Text at process scope so they render without being installed; the backend
# falls back to the OS system mono/UI fonts if the files are absent or Core Text
# is unavailable. The files are fetched at build time, not committed.
_FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fonts")
_BUNDLED_MONO = "Noto Sans Mono"
_BUNDLED_UI = "Noto Sans"
_BUNDLED_FONT_FILES = (
    "NotoSans-Regular.ttf", "NotoSans-Bold.ttf",
    "NotoSansMono-Regular.ttf", "NotoSansMono-Bold.ttf",
)

# Optional Noto CJK JP faces (proportional + mono, Regular only). They give
# Japanese a *bundled* face — prepended to each resolved font's fallback cascade
# (see _with_cjk_cascade) so Japanese renders and measures in Noto CJK rather
# than the OS font (Hiragino). Absent files just leave the OS fallback in place.
_BUNDLED_CJK_UI = "Noto Sans CJK JP"
_BUNDLED_CJK_MONO = "Noto Sans Mono CJK JP"
_BUNDLED_CJK_FILES = (
    "NotoSansCJKjp-Regular.otf",
    "NotoSansMonoCJKjp-Regular.otf",
)

# Registration is a process-wide side effect, so it runs once and the result is
# cached: None = not yet attempted, True/False = whether the bundled families
# are usable.
_bundled_fonts_registered: bool | None = None
_cjk_fonts_registered: bool | None = None


def _ensure_bundled_fonts() -> bool:
    """Register the bundled Noto faces with Core Text (process scope) on first
    use so they resolve by family name without being installed, and report
    whether they are usable. Idempotent and process-global; returns False (so
    callers fall back to the OS system fonts) when Core Text is unavailable, a
    font file is missing, or registration fails. Success is confirmed by
    resolving the families rather than by the API return, so an 'already
    registered' error on a re-run in the same process still counts as usable."""
    global _bundled_fonts_registered
    if _bundled_fonts_registered is not None:
        return _bundled_fonts_registered
    _bundled_fonts_registered = False
    if not _HAS_CORETEXT:
        return False
    paths = [os.path.join(_FONT_DIR, f) for f in _BUNDLED_FONT_FILES]
    if not all(os.path.exists(p) for p in paths):
        return False
    try:
        scope = CoreText.kCTFontManagerScopeProcess
        for path in paths:
            CoreText.CTFontManagerRegisterFontsForURL(NSURL.fileURLWithPath_(path), scope, None)
    except Exception:  # any Core Text failure -> OS system fonts
        return False
    if (NSFont.fontWithName_size_(_BUNDLED_UI, 12.0) is None
            or NSFont.fontWithName_size_(_BUNDLED_MONO, 12.0) is None):
        return False
    _bundled_fonts_registered = True
    return True


def _ensure_cjk_fonts() -> bool:
    """Register the optional Noto CJK JP faces (process scope) on first use, so
    ``_with_cjk_cascade`` can name them in a fallback cascade. Idempotent and
    process-global; returns False (leaving the OS's own CJK fallback in place)
    when Core Text is unavailable or the large CJK files were not downloaded."""
    global _cjk_fonts_registered
    if _cjk_fonts_registered is not None:
        return _cjk_fonts_registered
    _cjk_fonts_registered = False
    if not _HAS_CORETEXT:
        return False
    paths = [os.path.join(_FONT_DIR, f) for f in _BUNDLED_CJK_FILES]
    if not all(os.path.exists(p) for p in paths):
        return False
    try:
        scope = CoreText.kCTFontManagerScopeProcess
        for path in paths:
            CoreText.CTFontManagerRegisterFontsForURL(NSURL.fileURLWithPath_(path), scope, None)
    except Exception:  # any Core Text failure -> OS CJK fallback
        return False
    if (NSFont.fontWithName_size_(_BUNDLED_CJK_UI, 12.0) is None
            or NSFont.fontWithName_size_(_BUNDLED_CJK_MONO, 12.0) is None):
        return False
    _cjk_fonts_registered = True
    return True


def _with_cjk_cascade(ns: Any, size: float, monospace: bool) -> Any:
    """Return ``ns`` with the bundled Noto CJK JP face **prepended** to its
    fallback cascade, so any glyph ``ns`` itself lacks (Japanese) both renders
    and *measures* in the embedded CJK face instead of the OS font. Returns ``ns``
    unchanged when the CJK faces are not bundled.

    The system's own default cascade is preserved *after* the CJK entry, so
    emoji and every other script keep their existing OS fallback. Bold/italic
    Japanese resolves to the Regular CJK face (Noto CJK ships Regular only here);
    that is metrically exact — its advances are weight-invariant. Naming the face
    by *family* here does mean Core Text applies no trait matching to it, so the
    weight does not come back bold on its own: the draw path synthesizes it with
    a per-range stroke (see _with_cjk_faux_bold, issue #238), and the oblique
    above covers the slant. Both ``NSAttributedString.size`` (measurement) and
    ``-drawAtPoint:`` (drawing) honor the cascade, so the two stay in
    agreement."""
    if ns is None or not _ensure_cjk_fonts():
        return ns
    family = _BUNDLED_CJK_MONO if monospace else _BUNDLED_CJK_UI
    cjk_desc = CoreText.CTFontDescriptorCreateWithNameAndSize(family, size)
    default = CoreText.CTFontCopyDefaultCascadeListForLanguages(ns, None) or []
    cascade = [cjk_desc] + list(default)
    desc = CoreText.CTFontDescriptorCreateCopyWithAttributes(
        ns.fontDescriptor(), {CoreText.kCTFontCascadeListAttribute: cascade})
    # Size 0.0 (not ``size``) so Core Text takes the size from the descriptor's
    # own matrix/size attribute unchanged. ``ns`` already carries its point size:
    # a normally sized face in a size attribute, and a *synthetic oblique* (see
    # _oblique) in its text-transform matrix — whose diagonal IS the point size.
    # Passing ``size`` here would RE-scale that oblique matrix, blowing an italic
    # up to size² (a 14pt italic rendered at 196pt) since the bundled Noto UI
    # face has no real italic member and always takes the oblique path.
    return CoreText.CTFontCreateWithFontDescriptor(desc, 0.0, None) or ns


# Slant used to synthesize an italic (oblique) for a face that ships no real
# italic member — 12 degrees, the conventional synthetic-italic angle.
_OBLIQUE_SHEAR = math.tan(math.radians(12.0))


def _oblique(ns: Any) -> Any:
    """A synthetic oblique of ``ns``: the same face sheared by a fixed slant, for
    an italic request against a family with no real italic member (the bundled
    Noto faces ship upright + bold only). The shear is horizontal, so advances
    are unchanged and grid / proportional layout is unaffected — matching the
    Windows backend, where DirectWrite obliques a face that lacks an italic.
    Returns ``ns`` unchanged if the transform can't be built."""
    size = ns.pointSize()
    transform = NSAffineTransform.transform()
    transform.setTransformStruct_((size, 0.0, _OBLIQUE_SHEAR * size, size, 0.0, 0.0))
    return NSFont.fontWithDescriptor_textTransform_(ns.fontDescriptor(), transform) or ns

# Stroke width used to synthesize a bold for the CJK fallback run, as the
# percentage of the point size that NSStrokeWidthAttributeName expects. Negative
# = stroke *and* fill (a plain embolden); the stroke takes the foreground color,
# so a DIM run's alpha carries through unchanged.
#
# -5.0 thickens a stem by 2.40% of the em, which is what a real Japanese bold
# does: measured against the OS faces that ship one, Hiragino Kaku Gothic ProN
# W3->W6 is +2.39% and YuGothic Medium->Bold +2.48% (Hiragino Sans W3->W7, a
# heavier W7, is +3.08%). Deliberately NOT matched to the Latin face's own
# regular->bold delta, which is +6.21% — CJK bolds are proportionally far
# lighter than Latin ones because a kanji packs many more strokes into the em,
# and thickening one by 6% closes the counters of dense glyphs (鬱, 議) into a
# blot at UI sizes. Advances are untouched at any stroke width (the outline is
# stroked in place), so the column grid and every measurement stay exact.
_CJK_FAUX_BOLD_STROKE = -5.0


def _cjk_bold_ranges(text: str) -> list[tuple[int, int]]:
    """``(location, length)`` of each maximal CJK run in ``text``, as UTF-16
    offsets — the unit NSAttributedString ranges are in, so astral-plane kanji
    (Ext B, surrogate pairs in UTF-16) land on the right characters instead of
    sliding the range left by one per preceding pair."""
    ranges: list[tuple[int, int]] = []
    loc = 0
    for segment, cjk in cjk_segments(text):
        length = utf16_units(segment)
        if cjk:
            if ranges and ranges[-1][0] + ranges[-1][1] == loc:
                ranges[-1] = (ranges[-1][0], ranges[-1][1] + length)
            else:
                ranges.append((loc, length))
        loc += length
    return ranges


def _with_cjk_faux_bold(ns_text: Any, text: str) -> Any:
    """``ns_text`` with a synthetic bold applied to its Japanese characters only.

    The bundled Noto CJK JP faces ship Regular alone, and ``_with_cjk_cascade``
    names one by *family* — which bypasses the trait matching Core Text's own
    default cascade would do — so a bold run's kanji come back at regular weight
    while its Latin, drawn by the primary face's real bold, thickens (issue #238;
    verified offscreen as byte-identical ink for bold vs. regular Japanese).
    Windows and the web backend never had this: DirectWrite and CSS both
    synthesize a missing bold on their own. This is the macOS equivalent.

    The stroke is applied per-range rather than to the whole string precisely
    because a run mixes the two: the Latin already carries a real bold and
    stroking it too would double-embolden it. Emoji and every other script the
    OS cascade supplies are likewise left alone — only ``text.is_cjk``
    characters, the ones routed to the Regular-only face, are emboldened."""
    ranges = _cjk_bold_ranges(text)
    if not ranges:
        return ns_text
    mutable = NSMutableAttributedString.alloc().initWithAttributedString_(ns_text)
    for location, length in ranges:
        mutable.addAttribute_value_range_(
            NSStrokeWidthAttributeName, _CJK_FAUX_BOLD_STROKE, (location, length))
    return mutable


# Upper bound on the attributed-string / measured-width caches. Picked well
# above the run count of any single frame so steady-state UIs never evict, yet
# small enough that a flood of unique text stays a bounded blip.
_ATTR_CACHE_MAX = 8192

# A run carrying any of these attributes is drawn by AppKit (-drawAtPoint:)
# rather than as a kept CTLine: Core Text draws no underline, strikethrough or
# NSShadow, so those are AppKit's to draw (see _shaped_line).
_APPKIT_ONLY_ATTRS = (NSUnderlineStyleAttributeName, NSStrikethroughStyleAttributeName,
                      NSShadowAttributeName)

# MacOSBackend.input_pending: the events that count as waiting input, and the
# run-loop mode it looks in - one nothing is scheduled in, so the look runs no
# timer or callback.
_INPUT_EVENT_MASK = (
    NSEventMaskKeyDown | NSEventMaskKeyUp | NSEventMaskLeftMouseDown
    | NSEventMaskLeftMouseUp | NSEventMaskRightMouseDown | NSEventMaskRightMouseUp
    | NSEventMaskOtherMouseDown | NSEventMaskOtherMouseUp | NSEventMaskScrollWheel)
_INPUT_PEEK_MODE = "PuiKitInputPeek"


#: TextAttribute bits as ints, for the per-run text path (_render_text).
_BOLD = int(TextAttribute.BOLD)
_DIM = int(TextAttribute.DIM)
_ITALIC = int(TextAttribute.ITALIC)
_REVERSE = int(TextAttribute.REVERSE)
_STRIKETHROUGH = int(TextAttribute.STRIKETHROUGH)
_UNDERLINE = int(TextAttribute.UNDERLINE)
_UNDERLINE_THICK = int(TextAttribute.UNDERLINE_THICK)
#: measure_text answers kept by (text, style) (see measure_text).
_MEASURE_MEMO_MAX = 8192

# Formal NSTextInputClient conformance: adopting the protocol makes PyObjC
# apply Apple's own method signatures (NSRange struct args, the CGRect return
# and the actualRange out-pointer), so the IME methods bridge correctly.
# Hand-written signatures got these subtly wrong, which raised exceptions in
# firstRectForCharacterRange: and mis-bridged insertText:'s range argument.
_NS_TEXT_INPUT_CLIENT = objc.protocolNamed("NSTextInputClient")

# The protocol declares the actualRange argument of firstRectForCharacterRange:
# and attributedSubstringForProposedRange: as a bare NSRange* pointer, not an
# OUT pointer — and PyObjC enforces that exact signature for protocol
# conformance (it rejects an `o^{_NSRange}` override and ignores per-class
# metadata for it). So when the IME passes a non-NULL pointer, PyObjC bridges it
# into an opaque PyObjCPointer and emits an ObjCPointerWarning on every call
# (issue #60). The pointer is an optional out-param both methods already handle
# defensively, so the warning is pure noise. Silence just this NSRange pointer
# warning (other opaque-pointer warnings still surface) while keeping the formal
# conformance, which is what fixed the real firstRect/insertText bridging bugs.
warnings.filterwarnings(
    "ignore",
    category=objc.ObjCPointerWarning,
    message=r"PyObjCPointer created.*_NSRange",
)

# Cocoa function-key code points -> PuiKit symbolic key names.
_FUNCTION_KEYS = {
    0xF700: "up",
    0xF701: "down",
    0xF702: "left",
    0xF703: "right",
    0xF728: "delete",
    0xF729: "home",
    0xF72B: "end",
    0xF72C: "pageup",
    0xF72D: "pagedown",
    0xF735: "apps",  # NSMenuFunctionKey: a PC keyboard's context-menu key
    # Function keys F1-F12 (NSF1FunctionKey = 0xF704 .. F12 = 0xF70F).
    **{0xF704 + i: f"f{i + 1}" for i in range(12)},
}

# The shared table plus AppKit's own codes. translate_key reads
# charactersIgnoringModifiers, so Ctrl+J arrives as "j", never as LF.
_CONTROL_KEYS = {
    **CONTROL_CHAR_KEYS,
    "\x03": "enter",  # numeric keypad enter
    "\x19": "tab",    # Shift+Tab: AppKit sends NSBackTabCharacter (0x19), with
                      # the shift flag set, so it resolves to a shift-modified tab
}

# Icon names -> emoji glyphs. macOS renders these as full-color glyphs, which
# serves as the MVP icon implementation; SF Symbols can replace this later.
_ICON_GLYPHS = {
    "folder": "📁",
    "file": "📄",
    "warning": "⚠️",
    "error": "❌",
    "info": "ℹ️",
    "check": "✅",
}


# PuiKit drag-operation names <-> AppKit NSDragOperation bits. Move is checked
# before copy when naming the *result*, since a session that ended as a move
# also implies the bytes were copied to the receiver — the move is the stronger
# intent and the one the app must act on (delete the originals).
_DRAG_OP_BITS = {
    "copy": NSDragOperationCopy,
    "move": NSDragOperationMove,
    "link": NSDragOperationLink,
}


def _drag_mask(operations: tuple[str, ...]) -> int:
    """OR the named operations into an NSDragOperation mask (copy if empty)."""
    mask = 0
    for op in operations:
        mask |= _DRAG_OP_BITS.get(op, 0)
    return mask or NSDragOperationCopy


def _drag_op_name(operation: int) -> str:
    """Name the operation a finished drag session settled on."""
    for name in ("move", "copy", "link"):  # priority: report move over copy
        if operation & _DRAG_OP_BITS[name]:
            return name
    return "none"


def _modifier_names(modifier_flags: int) -> frozenset[str]:
    """Decode a Cocoa modifier-flag bitmask into contract modifier names."""
    return frozenset(
        name
        for flag, name in (
            (NSEventModifierFlagShift, "shift"),
            (NSEventModifierFlagControl, "ctrl"),
            (NSEventModifierFlagOption, "alt"),
            (NSEventModifierFlagCommand, "cmd"),
        )
        if modifier_flags & flag
    )


#: ``NSEvent.buttonNumber`` of the buttons past left and right.
_OTHER_BUTTONS = {2: "middle", 3: "back", 4: "forward"}


def translate_key(characters: str, modifier_flags: int = 0) -> Event | None:
    """Translate a Cocoa key event payload into a PuiKit Event.

    Module-level so the mapping is testable without opening a window."""
    if not characters:
        return None
    modifiers = _modifier_names(modifier_flags)
    ch = characters[0]
    code = ord(ch)
    if code in _FUNCTION_KEYS:
        return Event(type=EventType.KEY, key=_FUNCTION_KEYS[code], modifiers=modifiers)
    if ch in _CONTROL_KEYS:
        return Event(type=EventType.KEY, key=_CONTROL_KEYS[ch], modifiers=modifiers)
    if is_typed_char(ch):
        # The shared contract helper names space, lowercases letters (keeping
        # Shift), and drops the now-redundant Shift from a shifted glyph (Rule 3):
        # charactersIgnoringModifiers already baked Shift into ``ch`` while
        # dropping Cmd/Ctrl/Option, so Cmd/Ctrl/Alt survive in ``modifiers``.
        return char_key_event(ch, modifiers)
    return None




def _flip_height() -> float | None:
    """Primary screen height, the constant that converts between AppKit's
    bottom-left origin and the portable top-left origin (frame_px /
    move_to_px / screen_frames). The primary screen is screens()[0], whose
    AppKit origin is always (0, 0). None when headless."""
    from AppKit import NSScreen
    screens = NSScreen.screens()
    if not screens:
        return None
    return float(screens[0].frame().size.height)


def _ns_color(color: tuple[int, ...], alpha: float = 1.0):
    # An RGBA 4-tuple folds its alpha channel into the opacity; a 3-tuple is
    # opaque. ``alpha`` multiplies on top (e.g. a dim or shadow tint).
    if len(color) == 4:
        r, g, b, a = color
        alpha = alpha * (a / 255.0)
    else:
        r, g, b = color
    return NSColor.colorWithSRGBRed_green_blue_alpha_(r / 255, g / 255, b / 255, alpha)


def _is_grid_font(font: Any) -> bool:
    """Whether ``font`` lays out one glyph per base-unit column, so it must be
    drawn through the grid path (kerned to base_w) rather than flowed at its
    natural advance. True for the base grid font (``None``) and for an unsized,
    unnamed monospace request — both resolve to the same fixed-advance face the
    base unit was derived from. This mirrors ``log_view._grid_aligned`` exactly:
    LogView wraps such a font by counting columns (one column == base_w), so it
    must also *render* at base_w, or the rendered line falls short of the wrap
    width and wraps early (issue #62)."""
    return font is None or (
        font.monospace and font.family is None and font.size is None
    )


def _attr_string(text: str, attrs) -> Any:
    """Build an NSAttributedString for drawing or measuring.

    The convenience methods -[NSString drawAtPoint:withAttributes:],
    -drawInRect:withAttributes:, and -sizeWithAttributes: each leak ~1.5 KB
    *per call* in this AppKit/PyObjC stack (verified in isolation), independent
    of the string or whether an autorelease pool wraps the call. Text-heavy
    frames issue hundreds to thousands of such calls per render, so the leak
    accumulated into the hundreds of MB / GB as the view redrew. The equivalent
    NSAttributedString methods (-drawAtPoint: / -size) do not leak, so every
    text draw and measurement routes through this helper instead.

    A second, subtler leak motivates the cache in front of this builder (see
    MacOSBackend._cached_attr_string): drawing an attributed string built from a
    *fresh* Python str into a layer-backed view leaves the bridged
    OC_PythonUnicode proxy retained by the layer's display list. Widgets that
    rebuild their text every render (e.g. a re-wrapping MarkdownView) thus
    minted a new proxy per run per frame that never came back. Reusing one
    immutable NSAttributedString per (text, style) keeps the proxy count bounded
    by distinct content rather than growing with frame count."""
    return NSAttributedString.alloc().initWithString_attributes_(text, attrs)


def _shaped_line(ns_text: Any, attrs: dict) -> "tuple[Any, float]":
    """``(CTLine, baseline)`` to draw ``ns_text`` from, or ``(None, 0.0)`` when
    it has to stay with -[NSAttributedString drawAtPoint:] (#200).

    -drawAtPoint: resolves font fallback, shapes the run and lays out its line
    on every call, every frame; a CTLine kept beside the cached attributed
    string does that once, and CTLineDraw then only paints the glyphs. The two
    are pixel-identical for what is drawn here, provided the line is placed at
    the baseline AppKit would choose, which is measured off the run's *primary*
    face (the NSFont the attributes name, not a fallback the cascade supplied):
    ``round(line height + descender)`` for a run whose paragraph style pins its
    line height, ``round(ascender)`` for one without. That is NSStringDrawing's
    rule as observed at 1x, 2x and 3x and at fractional origins; the pixel
    check in tests/test_macos_backend.py keeps it honest on each macOS.

    Kept with AppKit, because Core Text would draw them differently:

    - underline, strikethrough and shadow (_APPKIT_ONLY_ATTRS), which Core Text
      does not draw at all;
    - a line with a colour-glyph face (Apple Color Emoji), whose bitmaps AppKit
      snaps to the pixel grid on its own terms - a pixel off at 1x and 3x;
    - a face with a slanted matrix (an oblique synthesized for a family with no
      italic), which AppKit shears about a different origin."""
    if not _HAS_CORETEXT or any(k in attrs for k in _APPKIT_ONLY_ATTRS):
        return None, 0.0
    font = attrs.get(NSFontAttributeName)
    if font is None:
        return None, 0.0
    line = CoreText.CTLineCreateWithAttributedString(ns_text)
    for glyph_run in CoreText.CTLineGetGlyphRuns(line):
        face = CoreText.CTRunGetAttributes(glyph_run).get(CoreText.kCTFontAttributeName)
        if face is None:
            continue
        if CoreText.CTFontGetSymbolicTraits(face) & CoreText.kCTFontColorGlyphsTrait:
            return None, 0.0
        matrix = CoreText.CTFontGetMatrix(face)
        if matrix.b or matrix.c:
            return None, 0.0
    para = attrs.get(NSParagraphStyleAttributeName)
    if para is not None:
        baseline = round(para.maximumLineHeight() + font.descender())
    else:
        baseline = round(font.ascender())
    return line, float(baseline)


def _fill_rect(rect, color) -> None:
    """Fill ``rect`` with ``color``, compositing over what is already drawn
    when the color is translucent (an RGBA channel below 255)."""
    _ns_color(color).setFill()
    if len(color) == 4 and color[3] < 255:
        NSRectFillUsingOperation(rect, NSCompositingOperationSourceOver)
    else:
        NSRectFill(rect)


#: ``NSBitmapImageRep`` format flag for straight (non-premultiplied) alpha —
#: ``NSBitmapFormatAlphaNonpremultiplied``. Spelled out rather than imported
#: because the name is missing from some PyObjC builds, and the value is fixed
#: by the framework.
_NS_ALPHA_NON_PREMULTIPLIED = 2

def _image_from_raster(raster: Any) -> Any:
    """An ``NSImage`` over a :class:`~puikit.image.RasterImage`'s pixels.

    The rep is built straight-alpha (``NSBitmapFormatAlphaNonpremultiplied``),
    which is the format the raster promises, so nothing has to be swizzled or
    scaled on the way in — pyobjc copies the buffer once and that is the whole
    cost.

    The image's *size* is then set in pixels explicitly. An ``NSImage`` built
    from a rep otherwise takes its size from the rep's DPI, and everything above
    this line — the fit math, the ``src`` crop — works in whatever units
    ``NSImage.size`` reports. Pinning points to pixels is what keeps a raster
    measuring the same on this backend as it does on every other."""
    try:
        data = bytes(raster.data)
        rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bitmapFormat_bytesPerRow_bitsPerPixel_(
            (data, None, None, None, None),
            raster.width,
            raster.height,
            8,
            4,
            True,
            False,
            NSDeviceRGBColorSpace,
            _NS_ALPHA_NON_PREMULTIPLIED,
            raster.width * 4,
            32,
        )
        if rep is None:
            return None
        image = NSImage.alloc().initWithSize_(NSMakeSize(raster.width, raster.height))
        image.addRepresentation_(rep)
        return image
    except Exception:
        return None


def _wallpaper_rect(bounds, image_size, fit: str):
    """Destination rect for a wallpaper image drawn into ``bounds``, centered and
    scaled per ``fit``: ``"stretch"`` ignores aspect (fills exactly), ``"center"``
    keeps native size, ``"fit"`` contains (letterboxed), and ``"fill"`` (the default,
    and any unknown value) covers (cropping overflow)."""
    bx, by = bounds.origin.x, bounds.origin.y
    bw, bh = bounds.size.width, bounds.size.height
    iw, ih = image_size.width, image_size.height
    if fit == "stretch" or iw <= 0 or ih <= 0:
        return NSMakeRect(bx, by, bw, bh)
    if fit == "center":
        w, h = iw, ih
    elif fit == "fit":
        scale = min(bw / iw, bh / ih)
        w, h = iw * scale, ih * scale
    else:  # "fill" — cover
        scale = max(bw / iw, bh / ih)
        w, h = iw * scale, ih * scale
    return NSMakeRect(bx + (bw - w) / 2.0, by + (bh - h) / 2.0, w, h)


def _ci_filter(name: str, **inputs: "Any") -> "Any":
    """A defaulted CIFilter with ``inputs`` (input key WITHOUT the ``input``
    prefix -> value) set. Content filters must leave ``inputImage`` unset; AppKit
    wires each filter's input to the previous stage's output at composite time."""
    f = CIFilter.filterWithName_(name)
    f.setDefaults()
    for key, value in inputs.items():
        f.setValue_forKey_(value, "input" + key)
    return f


def _build_ci_filters(effect) -> "list[Any]":
    """Translate a ``PostEffect`` into an ordered Core Image *content-filter*
    chain (each filter takes the previous one's output as its input image).

    Pure — takes no view and touches no window — so the mapping is unit-testable
    without opening a screen. Returns ``[]`` for a cleared / no-op effect or when
    Core Image is unavailable.

    Covers the *color* side of the look: ``tint`` (CIColorMonochrome), ``glow``
    (CIColorControls), ``bloom`` (a tight CIBloom halo). ``scanline``,
    ``vignette`` and ``roll`` are in a layer of their own over the UI
    (_sync_effect_layer): scanlines because AppKit content filters ignore custom
    CIFilters, vignette because CIVignette's fixed circular falloff portholes a
    non-square window, and all three so the UI is not drawn again for them.
    ``curvature`` / ``flicker`` are carried by the model but need a geometry warp
    / a per-frame param update on the animation timer — the next increment.
    """
    if not _HAS_COREIMAGE or effect is None or effect.is_noop:
        return []
    filters: list[Any] = []
    if effect.tint is not None:
        r, g, b = effect.tint[:3]
        filters.append(_ci_filter(
            "CIColorMonochrome",
            Color=CIColor.colorWithRed_green_blue_(r / 255.0, g / 255.0, b / 255.0),
            Intensity=1.0,
        ))
    if effect.glow > 0:
        filters.append(_ci_filter(
            "CIColorControls",
            Saturation=1.0 + effect.glow * 0.4,
            Brightness=effect.glow * 0.12,
            Contrast=1.0 + effect.glow * 0.15,
        ))
    if effect.bloom > 0:
        # Radius grows with the strength for a wide, soft halo. It is capped below
        # _SCANLINE_PERIOD *only when scanlines are drawn* (see _SCANLINE_PERIOD);
        # with no scanlines a theme can ask for a broad glow.
        radius = effect.bloom * 18.0
        if effect.scanline > 0:
            radius = min(radius, _SCANLINE_PERIOD * 0.5)
        filters.append(_ci_filter("CIBloom", Radius=radius, Intensity=effect.bloom))
    return filters


@dataclass
class Animation:
    """One running transition; progress is derived from wall-clock time.

    Kinds: "fade" (alpha), "slide" (position, hints from_dx/from_dy in
    base units), "scale" (size, hints from_scale), "highlight" (color overlay,
    hints color/strength)."""

    kind: str
    duration: float  # seconds
    start: float     # time.monotonic() timestamp
    hints: dict[str, Any] = field(default_factory=dict)

    def progress(self, now: float) -> float:
        if self.duration <= 0:
            return 1.0
        return min(1.0, max(0.0, (now - self.start) / self.duration))

    def eased(self, now: float) -> float:
        """Progress shaped by the transition's timing curve. The ``easing`` hint
        names one from ``puikit.easing``; with none named this stays
        ``ease_out_quad`` — the curve that was hardcoded here before easing became
        selectable — so an existing transition is unchanged."""
        return _resolve_easing(self.hints.get("easing"))(self.progress(now))

    def done(self, now: float) -> bool:
        return self.progress(now) >= 1.0


#: "the pointer is not inside any window we own". A distinct object because
#: None is a real key in _pointer_cursors: the main window.
_NO_CURSOR_WINDOW = object()


#: A shader background is drawn first thing in every UI frame (present()), and
#: by the animation timer only when no UI frame has drawn it for this long (a
#: little under a display refresh): see MacOSBackend._background_with_ui.
_BG_WITH_UI_GAP_S = 0.012


class _PuiKitView(NSView, protocols=[_NS_TEXT_INPUT_CLIENT]):
    """Renders the backend's display list; forwards input to the backend.

    Implements the NSTextInputClient protocol so macOS IME (e.g. Japanese)
    works: every keyDown is routed through the text input system, committed
    characters arrive via insertText: (delivered as KEY events with a char),
    in-progress composition arrives via setMarkedText: (delivered as
    IME_COMPOSITION events), and non-text commands (arrows, enter, ...) arrive
    via doCommandBySelector: (re-translated from the current key event)."""

    backend = None  # set right after alloc/init
    # Defaults for what is set on some views only. A lookup that misses on
    # a PyObjC object searches the Objective-C selectors, about 1 ms each:
    # mouseMoved_ asks for pk_window several times, so a miss there made
    # every pointer move lag behind.
    pk_window = None
    _pk_tree = None

    def isFlipped(self):
        return True  # top-left origin, matching base-unit coordinates

    def acceptsFirstResponder(self):
        return True

    def _pk_style(self):
        """The WindowStyle of the window this view fills: a secondary window
        carries it on its handle, the main window on the backend (whose view has
        no ``pk_window``)."""
        handle = getattr(self, "pk_window", None)
        if handle is not None:
            return getattr(handle, "window_style", None)
        return getattr(self.backend, "_window_style", None)

    def acceptsFirstMouse_(self, ns_event):
        # Two windows want the click that activates the application, rather than
        # spending it on activation alone:
        #
        # - one that never activates, which has no activation to spend it on:
        #   the macOS convention would swallow *every* click it ever gets. An
        #   overlay is clicked to act on it, not to bring it forward.
        # - one that asked (``takes_first_click``), because a gesture cannot be
        #   split in two. A drag starts on a press, so a press spent on
        #   activation starts nothing, and dragging a row out of a background
        #   window does nothing until the window has been clicked forward first.
        style = self._pk_style()
        return style is not None and (not style.activates or style.takes_first_click)

    def needsPanelToBecomeKey(self):
        # A click in a panel made with becomesKeyOnlyIfNeeded asks the view
        # under it whether the panel has to become key. A view that takes text
        # input answers yes, so a click on an ``overlay_input="mouse"`` window
        # took the keys from the application underneath - the one thing that
        # value promises not to do. Its keys, if any, are the app's to route.
        style = self._pk_style()
        if style is not None and not style.activates and style.overlay_input == "mouse":
            return False
        return objc.super(_PuiKitView, self).needsPanelToBecomeKey()

    def drawRect_(self, rect):
        if self.backend is None:
            return
        window_handle = getattr(self, "pk_window", None)
        if window_handle is not None:
            # A secondary window's view renders its own display list.
            with self.backend._window_scope(window_handle):
                self.backend._render_into_view()
        else:
            self.backend._render_into_view()

    def _pk_dispatch(self, event):
        """Route input to this view's window: a secondary window's events go
        to its WindowHandle.on_event (a bound Panel installs itself there);
        the main window keeps the run_event_loop handler path."""
        window_handle = getattr(self, "pk_window", None)
        if getattr(self.backend, "_cancelling", 0):
            # end_text_input is tearing a composition down, inside the frame
            # that found the field had lost focus. An app renders on every
            # event: handled here, that would be a frame inside the frame, and
            # the process ends. It waits for the frame, and is dropped if its
            # window closed meanwhile (as on Windows, crftwr/yorozu#3).
            def later():
                if getattr(self, "pk_window", None) is window_handle and self.backend is not None:
                    self._pk_dispatch(event)
            self.backend.call_on_main_thread(later)
            return
        if window_handle is not None:
            if window_handle.on_event is not None:
                window_handle.on_event(event)
            return
        self.backend._dispatch(event)

    # --- accessibility ---------------------------------------------------------
    # What the view shows, for assistive tools and UI automation: made from the
    # display list when one of them asks (_macos_accessibility.Tree).

    def _pk_accessible(self):
        tree = getattr(self, "_pk_tree", None)
        if tree is None:
            tree = self._pk_tree = _macos_accessibility.Tree(self)
        return tree

    def isAccessibilityElement(self):
        return True

    def accessibilityRole(self):
        return "AXGroup"

    def accessibilityChildren(self):
        return self._pk_accessible().top()

    def accessibilityHitTest_(self, point):
        return self._pk_accessible().at(point) or self

    def accessibilityFocusedUIElement(self):
        return self._pk_accessible().focused() or self

    # --- IME state (set by the backend right after the view is created) -------

    def _ensure_ime_state(self) -> None:
        # Lazily initialize composition state, so the protocol methods are safe
        # even if called before the backend wired the view up.
        if not hasattr(self, "marked_text"):
            self.marked_text = ""
            self.marked_range = NSMakeRange(NSNotFound, 0)
            self.selected_range = NSMakeRange(0, 0)

    def keyDown_(self, ns_event):
        # Stash the event so doCommandBySelector: can re-translate it (more
        # reliable than NSApp.currentEvent()).
        self._last_key_event = ns_event
        if self.backend is not None and not self.backend._text_input_active:
            # No text widget focused: deliver a plain command KEY event and do
            # NOT engage the input context. interpretKeyEvents would otherwise
            # feed every keystroke to the IME, so with a CJK input source a
            # single-letter binding ('j', 'f', ...) would start composition
            # instead of dispatching. translate_key reads the layout's base
            # character (charactersIgnoringModifiers) so shortcuts stay stable.
            event = translate_key(
                ns_event.charactersIgnoringModifiers(), ns_event.modifierFlags()
            )
            if event is not None:
                self._pk_dispatch(event)
            return
        # A Control chord outside a composition is a command, never text: send it
        # past the input context. Through it, Cocoa's text system reads Ctrl-Q as
        # "insert the next key literally" and swallows it, and an unbound chord
        # (Ctrl-C, Ctrl-Q's neighbours) comes back to insertText: as a bare
        # control character with no key name - both lost to a terminal widget
        # (xefm#900: an editor's Ctrl-Q quit). A bound one (Ctrl-A ->
        # moveToBeginningOfLine:) was re-translated into this same event anyway.
        # During a composition the chord stays the IME's: a Japanese IME converts
        # with Ctrl-J / K / L.
        self._ensure_ime_state()
        flags = ns_event.modifierFlags()
        if (flags & NSEventModifierFlagControl and not flags & NSEventModifierFlagCommand
                and not self.marked_text):
            event = translate_key(ns_event.charactersIgnoringModifiers(), flags)
            if event is not None:
                self._pk_dispatch(event)
            return
        # A text widget holds focus: hand the key to the input context. It either
        # composes (setMarkedText:), commits text (insertText:), or issues an
        # editing command (doCommandBySelector:) — never a raw key here.
        self.interpretKeyEvents_([ns_event])

    def performKeyEquivalent_(self, ns_event):
        # Ctrl-Tab and Ctrl-Shift-Tab never reach keyDown: in an active app
        # AppKit offers them to the views as a key equivalent and, declined,
        # spends them on the window's key-view loop. They are the app's keys
        # (a browser's tab switch), so they are taken here and dispatched as
        # keyDown would have. Everything else is declined, as before: the
        # menu bar and keyDown see it.
        if ns_event.type() != NSEventTypeKeyDown:
            return False
        flags = ns_event.modifierFlags()
        chars = ns_event.charactersIgnoringModifiers() or ""
        if (chars not in ("\t", "\x19") or not flags & NSEventModifierFlagControl
                or flags & NSEventModifierFlagCommand):
            return False
        window = self.window()
        if window is None or not window.isKeyWindow() or window.firstResponder() is not self:
            return False
        event = translate_key(chars, flags)
        if event is None:
            return False
        self._pk_dispatch(event)
        return True

    def inputContext(self):
        # Expose the input context ONLY while a text widget holds focus; return
        # nil in command mode. This is the canonical Cocoa way to disable text
        # input for a view, and — unlike becomeFirstResponder — the system queries
        # inputContext on app/window *activation* and when the IME hotkey is
        # pressed. becomeFirstResponder fires only on a responder *change*, so on
        # a plain app reactivation (the sole view is already first responder) it
        # never runs; macOS would then auto-activate the context and inline the
        # IME/input-source UI on our window. Gating here keeps the IME truly
        # disengaged in command mode (system-centered switcher), consistently —
        # at launch, on reactivation, and after a text field closes.
        if self.backend is not None and not self.backend._text_input_active:
            return None
        return getattr(self, "_input_context", None)

    def _sync_input_context(self) -> None:
        """Mirror the OS input context to the backend's text-input flag: engage
        the IME only while a text widget holds focus, disengage it otherwise.
        Reads the context directly (not via ``inputContext``, which reports nil in
        command mode) so it can *deactivate* on the way out. ``begin_text_input`` /
        ``end_text_input`` flip the flag on focus and call this to apply the
        transition immediately; ``becomeFirstResponder`` calls it too so the state
        is re-established when the view regains first responder. The nil-gating in
        ``inputContext`` is what covers plain app reactivation (no responder
        change); this handles the immediate, explicit transitions."""
        ctx = getattr(self, "_input_context", None)
        if ctx is None:
            return
        if self.backend is not None and self.backend._text_input_active:
            ctx.activate()
        else:
            ctx.deactivate()

    def becomeFirstResponder(self):
        result = objc.super(_PuiKitView, self).becomeFirstResponder()
        if result:
            self._sync_input_context()
        return result

    def resignFirstResponder(self):
        ctx = self.inputContext()
        if ctx is not None:
            ctx.deactivate()
        if self.hasMarkedText():
            self.unmarkText()
        return objc.super(_PuiKitView, self).resignFirstResponder()

    # --- NSTextInputClient ---------------------------------------------------

    def hasMarkedText(self) -> bool:
        self._ensure_ime_state()
        return self.marked_range.location != NSNotFound

    def markedRange(self):
        self._ensure_ime_state()
        return self.marked_range

    def selectedRange(self):
        self._ensure_ime_state()
        return self.selected_range

    def validAttributesForMarkedText(self):
        return []

    def setMarkedText_selectedRange_replacementRange_(
        self, string, selected_range, replacement_range
    ):
        self._ensure_ime_state()
        text = str(string.string()) if hasattr(string, "string") else str(string)
        self.marked_text = text
        if len(text) > 0:
            self.marked_range = NSMakeRange(0, len(text))
        else:
            self.marked_range = NSMakeRange(NSNotFound, 0)
        self.selected_range = selected_range
        # Tell the widget about the in-progress composition (preedit).
        caret = selected_range.location if selected_range.location != NSNotFound else len(text)
        # A nonzero-length selectedRange is Cocoa's signal that this is a real
        # highlighted *clause* (multi-segment kanji conversion, cycled with
        # left/right) rather than just the raw input cursor advancing as kana
        # is typed (selectedRange.length == 0 then) — mirrors Windows'
        # GCS_COMPATTR target-run check (see _win32_ime's module docstring).
        # The candidate window should track the former and ignore the latter,
        # or it would crawl rightward on every keystroke of untouched input.
        # ``target_end`` bounds that clause so the widget can underline it thickly
        # (native IMEs mark the selected clause with a heavier rule); it collapses
        # onto the start while there's no highlighted clause, so nothing is marked.
        if selected_range.length > 0:
            target_start = int(selected_range.location)
            target_end = int(selected_range.location + selected_range.length)
        else:
            target_start = target_end = 0
        self._pk_dispatch(
            Event(
                type=EventType.IME_COMPOSITION,
                hints={
                    "preedit": text,
                    "caret": int(caret),
                    "target_start": target_start,
                    "target_end": target_end,
                },
            )
        )

    def unmarkText(self):
        self._ensure_ime_state()
        self.marked_text = ""
        self.marked_range = NSMakeRange(NSNotFound, 0)
        self.selected_range = NSMakeRange(0, 0)
        self._pk_dispatch(
            Event(type=EventType.IME_COMPOSITION, hints={"preedit": "", "caret": 0})
        )

    def insertText_replacementRange_(self, string, replacement_range):
        self._ensure_ime_state()
        self.marked_text = ""
        self.marked_range = NSMakeRange(NSNotFound, 0)
        self.selected_range = NSMakeRange(0, 0)
        text = str(string.string()) if hasattr(string, "string") else str(string)
        if not text:
            return
        # A commit ends composition; clear any lingering preedit in the widget.
        self._pk_dispatch(
            Event(type=EventType.IME_COMPOSITION, hints={"preedit": "", "caret": 0})
        )
        # Each committed character is delivered as a KEY event through the shared
        # contract helper — the same normalization translate_key uses — so direct
        # typing matches every backend: Shift+A is key='a' + {shift} (not 'A'),
        # space is the named key, a shifted symbol drops shift. The modifiers come
        # from the originating key event (interpretKeyEvents stashed it); an
        # IME-committed glyph is non-ASCII, so it ignores shift/alt regardless.
        ns_event = getattr(self, "_last_key_event", None)
        mods = _modifier_names(ns_event.modifierFlags()) if ns_event is not None else frozenset()
        for ch in text:
            self._pk_dispatch(char_key_event(ch, mods))

    def doCommandBySelector_(self, selector):
        # Non-text keys (arrows, enter, tab, delete, escape, ...). Re-translate
        # the originating key event rather than mapping every selector by hand.
        ns_event = getattr(self, "_last_key_event", None) or NSApp.currentEvent()
        if ns_event is not None:
            event = translate_key(
                ns_event.charactersIgnoringModifiers(), ns_event.modifierFlags()
            )
            if event is not None:
                self._pk_dispatch(event)

    def firstRectForCharacterRange_actualRange_(self, char_range, actual_range):
        # Position the candidate window at the widget's reported caret. This is
        # called by the IME during composition; ANY exception here aborts the
        # composition session (and macOS logs "Exception raised accessing first
        # rect"), so the whole body is defensive and always returns a rect.
        try:
            # Position for the exact character the IME asks about (char_range),
            # not just the single reported anchor: the composition's glyph layout
            # is known, so the candidate window follows the clause being converted
            # even when the platform re-queries with a stale caret.
            cx = self.backend._ime_caret_x(char_range.location)
            cy = self.backend._input_caret[1]
            bw, bh = self.backend._base_w, self.backend._base_h
            rect = NSMakeRect(cx * bw, cy * bh, bw, bh)
            window = self.window()
            if window is None:
                return NSMakeRect(0, 0, 0, 0)
            window_rect = self.convertRect_toView_(rect, None)
            screen_rect = window.convertRectToScreen_(window_rect)
        except Exception:
            return NSMakeRect(0, 0, 0, 0)
        # Report the range we answered for, when the IME provided an out-pointer.
        if actual_range is not None:
            try:
                actual_range[0] = char_range
            except (TypeError, AttributeError, IndexError):
                pass
        return screen_rect

    def attributedSubstringForProposedRange_actualRange_(self, proposed_range, actual_range):
        return None

    def characterIndexForPoint_(self, point):
        return NSNotFound

    # --- hover ---------------------------------------------------------------

    def updateTrackingAreas(self):
        for area in list(self.trackingAreas()):
            self.removeTrackingArea_(area)
        window_handle = getattr(self, "pk_window", None)
        style = getattr(window_handle, "window_style", None)
        # A window that never becomes key gets no tracking at all under
        # ActiveInKeyWindow - so it never sees mouseMoved (no hover) and never
        # gets cursorUpdate, which is what leaves the pointer shape being
        # fought over between this window and the application underneath.
        # Such a window has to track always.
        never_key = style is not None and not style.activates
        options = (
            NSTrackingMouseMoved
            | NSTrackingMouseEnteredAndExited
            | (NSTrackingActiveAlways if never_key
               else NSTrackingActiveInKeyWindow)
            | NSTrackingInVisibleRect
            # Let AppKit ask us (cursorUpdate_) what pointer to show over the
            # view, so our per-region shape survives AppKit's own cursor passes.
            | NSTrackingCursorUpdate
        )
        area = NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(), options, self, None
        )
        self.addTrackingArea_(area)
        objc.super(_PuiKitView, self).updateTrackingAreas()

    def mouseMoved_(self, ns_event):
        self.backend._cursor_window = getattr(self, "pk_window", None)
        x, y = self._mouse_unit(ns_event)
        self._pk_dispatch(Event(type=EventType.MOUSE_MOVE, x=x, y=y))

    def cursorUpdate_(self, ns_event):
        # AppKit's chance to set the pointer as it enters/moves over the view.
        # Re-assert the shape *this view's window* last requested
        # (set_pointer_shape) so it is not reset to the default arrow between
        # renders; None falls through to the default. Reading the shape per
        # window is what keeps a second window's render from reaching up and
        # changing the pointer over this one.
        handle = getattr(self, "pk_window", None)
        self.backend._cursor_window = handle
        cursor = self.backend._pointer_cursors.get(handle, (None, None))[1]
        if cursor is not None:
            cursor.set()
        else:
            objc.super(_PuiKitView, self).cursorUpdate_(ns_event)

    def mouseEntered_(self, ns_event):
        # The partner of mouseExited_'s off-canvas move, and not a nicety: an
        # app that shapes the pointer per region has to be told where the
        # pointer *arrived*. Crossing a window's edge and stopping there
        # produces this and no mouseMoved - every move event in that gesture
        # was outside the window - so without it the pointer keeps whatever
        # shape it had until the hand moves again, and a resize edge
        # approached from outside says nothing.
        self.backend._cursor_window = getattr(self, "pk_window", None)
        x, y = self._mouse_unit(ns_event)
        self._pk_dispatch(Event(type=EventType.MOUSE_MOVE, x=x, y=y))

    def mouseExited_(self, ns_event):
        if self.backend._cursor_window is getattr(self, "pk_window", None):
            self.backend._cursor_window = _NO_CURSOR_WINDOW
        # Move the pointer off-canvas so nothing reads as hovered.
        self._pk_dispatch(Event(type=EventType.MOUSE_MOVE, x=-1.0, y=-1.0))

    def _mouse_unit(self, ns_event) -> tuple[float, float]:
        # Carry the *fractional* base-unit position. Flooring here would quantize
        # the click at the window origin, but panes are laid out at pixel-snapped,
        # fractional base-unit origins (the layout margin offsets them). Let the
        # single floor in Event.translated happen after the pane origin is
        # subtracted, so the click grid stays aligned with the rendered grid.
        point = self.convertPoint_fromView_(ns_event.locationInWindow(), None)
        cw, ch = self.backend.base_size
        return (point.x / cw, point.y / ch)

    def mouseDown_(self, ns_event):
        # Keep the live NSEvent: a native drag session (begin_file_drag) must be
        # started from the mouse event that produced it.
        self._last_mouse_event = ns_event
        x, y = self._mouse_unit(ns_event)
        mods = _modifier_names(ns_event.modifierFlags())
        if mods == frozenset({"ctrl"}):
            # Control-click is the Mac's secondary click: every Mac app opens
            # its context menu on it, so it arrives as one. Its release is
            # swallowed so no left click follows.
            self._ctrl_click = True
            self._pk_dispatch(Event(type=EventType.MOUSE_CLICK, x=x, y=y,
                                    button="right"))
            return
        self._ctrl_click = False
        # Press and release are reported separately; the Panel decides when the
        # gesture becomes a click (release over the same widget).
        self._pk_dispatch(Event(type=EventType.MOUSE_DOWN, x=x, y=y, button="left",
                                modifiers=mods))

    def mouseUp_(self, ns_event):
        if getattr(self, "_ctrl_click", False):
            self._ctrl_click = False
            return
        x, y = self._mouse_unit(ns_event)
        self._pk_dispatch(Event(type=EventType.MOUSE_UP, x=x, y=y, button="left",
                                modifiers=_modifier_names(ns_event.modifierFlags())))

    def rightMouseDown_(self, ns_event):
        # Right-click acts on press (context menus), so it stays an atomic click.
        x, y = self._mouse_unit(ns_event)
        self._pk_dispatch(Event(type=EventType.MOUSE_CLICK, x=x, y=y, button="right",
                                modifiers=_modifier_names(ns_event.modifierFlags())))

    def otherMouseDown_(self, ns_event):
        # The middle button behaves like the left (press and release, the Panel
        # makes the click); the side buttons are atomic clicks on press, like
        # the right button, since nothing drags with them.
        button = _OTHER_BUTTONS.get(int(ns_event.buttonNumber()))
        if button is None:
            return
        x, y = self._mouse_unit(ns_event)
        mods = _modifier_names(ns_event.modifierFlags())
        kind = EventType.MOUSE_DOWN if button == "middle" else EventType.MOUSE_CLICK
        self._pk_dispatch(Event(type=kind, x=x, y=y, button=button, modifiers=mods))

    def otherMouseUp_(self, ns_event):
        if _OTHER_BUTTONS.get(int(ns_event.buttonNumber())) != "middle":
            return
        x, y = self._mouse_unit(ns_event)
        self._pk_dispatch(Event(type=EventType.MOUSE_UP, x=x, y=y, button="middle",
                                modifiers=_modifier_names(ns_event.modifierFlags())))

    def mouseDragged_(self, ns_event):
        self._last_mouse_event = ns_event
        x, y = self._mouse_unit(ns_event)
        self._pk_dispatch(Event(type=EventType.MOUSE_DRAG, x=x, y=y, button="left",
                                modifiers=_modifier_names(ns_event.modifierFlags())))

    # NSDraggingSource: the operations this view offers as a drag source, set
    # per session by begin_file_drag (copy / move / link). The receiver picks
    # one from this mask.
    def draggingSession_sourceOperationMaskForDraggingContext_(self, session, context):
        return getattr(self, "_drag_mask", NSDragOperationCopy)

    # NSDraggingSource: the session finished. ``operation`` is what the receiver
    # settled on; report it to the app so it performs a move (PuiKit never
    # deletes files itself) or undo bookkeeping.
    def draggingSession_endedAtPoint_operation_(self, session, point, operation):
        callback = getattr(self, "_drag_on_complete", None)
        self._drag_on_complete = None
        self._drag_mask = NSDragOperationNone
        if callback is not None:
            callback(_drag_op_name(operation))

    # NSDraggingDestination: accept files dropped onto the view from other apps
    # (drop-IN). The view was registered for file-URL drags in open(); a drop is
    # turned into a positioned FILE_DROP event carrying the dropped paths, which
    # the Panel routes to the widget under the drop point (e.g. a file pane).

    def _dropped_paths(self, sender) -> list:
        """The local filesystem paths a dragging session carries, in order (empty
        if it holds no file URLs — a text-only or unsupported drag)."""
        urls = sender.draggingPasteboard().readObjectsForClasses_options_([NSURL], None)
        paths = []
        for url in urls or ():
            if url.isFileURL() and url.path():
                paths.append(str(url.path()))
        return paths

    def _drop_unit(self, sender) -> tuple[float, float]:
        point = self.convertPoint_fromView_(sender.draggingLocation(), None)
        cw, ch = self.backend.base_size
        return (point.x / cw, point.y / ch)

    def _drop_feedback(self, sender):
        """The operation the cursor badge shows: what the held modifiers ask
        for (Finder's: Command moves, Option copies, both make an alias), else
        a copy — the app picks the real default at the drop, knowing the target
        volume, which only it can. Nothing for a drag without files."""
        paths = self._dropped_paths(sender)
        if not paths:
            return NSDragOperationNone
        op = self._allowed_operation(sender)
        # Ask the widget under the pointer what it would do with these files
        # here: only it knows the target — whether it is on the same volume
        # (the default move), or takes no drop at all.
        x, y = self._drop_unit(sender)
        query = Event(type=EventType.FILE_DRAG_OVER, x=x, y=y,
                      modifiers=_modifier_names(NSEvent.modifierFlags()),
                      hints={"paths": paths, "operation": op})
        self._pk_dispatch(query)
        effect = query.hints.get("effect") or op
        if effect == "none":
            return NSDragOperationNone
        flag = {"move": NSDragOperationMove, "link": NSDragOperationLink}.get(
            effect, NSDragOperationCopy)
        try:
            mask = int(sender.draggingSourceOperationMask())
        except Exception:  # noqa: BLE001
            return flag
        if mask & flag:
            return flag
        return NSDragOperationCopy if mask & NSDragOperationCopy else NSDragOperationNone

    def _allowed_operation(self, sender) -> str | None:
        """What the held modifiers ask for, if the drag's source allows it —
        a source offering only copy (a mail attachment, say) is not moved
        because Command was down. None for no request, or one refused."""
        op = drop_operation_macos(_modifier_names(NSEvent.modifierFlags()))
        flag = {"move": NSDragOperationMove, "link": NSDragOperationLink,
                "copy": NSDragOperationCopy}.get(op)
        if flag is None:
            return None
        try:
            mask = int(sender.draggingSourceOperationMask())
        except Exception:  # noqa: BLE001 — a sender without one: trust the keys
            return op
        return op if mask & flag else None

    def draggingEntered_(self, sender):
        # Reject a drag that carries no files, so the cursor shows it won't be
        # accepted.
        return self._drop_feedback(sender)

    def draggingUpdated_(self, sender):
        return self._drop_feedback(sender)

    def prepareForDragOperation_(self, sender):
        return bool(self._dropped_paths(sender))

    def performDragOperation_(self, sender) -> bool:
        paths = self._dropped_paths(sender)
        if not paths:
            return False
        x, y = self._drop_unit(sender)
        mods = _modifier_names(NSEvent.modifierFlags())
        self._pk_dispatch(
            Event(type=EventType.FILE_DROP, x=x, y=y, modifiers=mods,
                  hints={"paths": paths, "operation": self._allowed_operation(sender)})
        )
        return True

    def scrollWheel_(self, ns_event):
        delta = ns_event.scrollingDeltaY()
        delta_x = ns_event.scrollingDeltaX()
        if delta == 0 and delta_x == 0:
            return
        # Axis lock: a scroll event drives only its dominant (faster) axis, so a
        # slightly diagonal trackpad swipe scrolls cleanly one way instead of
        # creeping on both axes at once. A tie keeps the vertical axis.
        if abs(delta_x) > abs(delta):
            delta = 0
        else:
            delta_x = 0
        x, y = self._mouse_unit(ns_event)
        scroll = 1 if delta > 0 else (-1 if delta < 0 else 0)
        # A trackpad / precise wheel reports pixel-resolution deltas; convert them
        # to base units so widgets can scroll at pixel granularity, on both axes
        # (a two-finger horizontal swipe drives ``scroll_units_x``). A classic line
        # wheel reports whole lines, so it stays a discrete notch (no unit hints)
        # and widgets fall back to ``scroll``.
        hints = {}
        if ns_event.hasPreciseScrollingDeltas():
            if delta != 0:
                hints["scroll_units"] = delta / self.backend._base_h
            if delta_x != 0:
                hints["scroll_units_x"] = delta_x / self.backend._base_w
        self._pk_dispatch(
            Event(type=EventType.MOUSE_SCROLL, x=x, y=y, scroll=scroll, hints=hints,
                  modifiers=_modifier_names(ns_event.modifierFlags()))
        )


def _make_notification_delegate(UN, clicked):
    """The delegate that shows a notification posted while this application is
    active and reports a click on one. Defined on first use: the protocol exists
    only once UserNotifications, a framework most applications never load, is
    imported. ``clicked`` takes the notification's identifier."""
    global _notification_delegate_class
    if _notification_delegate_class is None:
        options = (UN.UNNotificationPresentationOptionBanner
                   | UN.UNNotificationPresentationOptionList)

        class _PuiKitNotificationDelegate(
                NSObject,
                protocols=[objc.protocolNamed("UNUserNotificationCenterDelegate")]):
            def userNotificationCenter_willPresentNotification_withCompletionHandler_(
                    self, _center, _notification, completion):
                completion(options)

            def userNotificationCenter_didReceiveNotificationResponse_withCompletionHandler_(
                    self, _center, response, completion):
                # Dismissing one from Notification Center comes here too.
                if response.actionIdentifier() == UN.UNNotificationDefaultActionIdentifier:
                    identifier = str(response.notification().request().identifier())
                    # On a thread of the framework's choosing.
                    AppHelper.callAfter(self.clicked, identifier)
                completion()

        _notification_delegate_class = _PuiKitNotificationDelegate
    delegate = _notification_delegate_class.alloc().init()
    delegate.clicked = clicked
    return delegate


_notification_delegate_class = None

#: How many notifications' on_click are held. Notification Center keeps them for
#: as long as the user does, and a long-running application posts without end.
_MAX_NOTIFICATION_CLICKS = 64


class _PuiKitWindowDelegate(NSObject):
    backend = None

    def windowShouldClose_(self, sender):
        backend = self.backend
        if backend is not None and getattr(backend, "_main_window_close", "quit") == "hide":
            sender.orderOut_(None)
            return False
        # The close button of the main window is a request to quit: the app's
        # quit handler, when it has one, decides (Backend.set_quit_handler).
        if backend is not None and backend._quit_request():
            return False
        return True

    def windowWillClose_(self, notification):
        if self.backend is not None:
            self.backend.quit()

    def windowDidResize_(self, notification):
        if self.backend is not None:
            self.backend._on_window_did_resize()

    def windowWillStartLiveResize_(self, notification):
        if self.backend is not None:
            self.backend._on_live_resize(True)

    def windowDidEndLiveResize_(self, notification):
        if self.backend is not None:
            self.backend._on_live_resize(False)


class _PuiKitTrayTarget(NSObject):
    """The status item button's target while the app opens its own window
    from it (set_tray's ``on_click``): AppKit then sends the click here
    instead of opening a menu."""

    backend = None

    def clicked_(self, sender):
        if self.backend is not None:
            self.backend._tray_clicked()


class _PuiKitAppDelegate(NSObject):
    """NSApp's delegate, installed while the app takes its own quit requests:
    ``terminate:`` — the Dock's Quit, logout, a ⌘Q bound by something other
    than our menu — goes to the app's quit handler instead of ending the
    process, and the app calls quit() when it is done."""

    backend = None

    def applicationShouldTerminate_(self, sender):
        backend = self.backend
        if backend is not None and backend._quit_request():
            return NSTerminateCancel
        return NSTerminateNow


class _PuiKitSecondaryWindowDelegate(NSObject):
    """Delegate for secondary windows: closing one never quits the app."""

    handle = None

    def windowWillClose_(self, notification):
        if self.handle is not None:
            self.handle._on_user_close()

    def windowDidResize_(self, notification):
        if self.handle is not None:
            self.handle._on_did_resize()


class MacWindowHandle(WindowHandle):
    """A real secondary NSWindow (capability "multi_window")."""

    def __init__(self, backend, nswindow, view, delegate, style: WindowStyle):
        self._backend = backend
        self.nswindow = nswindow
        self.view = view
        self._delegate = delegate
        self.window_style = style
        # Per-window display list double buffer (routed to by the backend's
        # _front/_back properties while this window is active).
        self.front: list[tuple] = []
        self.back: list[tuple] = []
        self.front_widgets: dict[int, Any] = {}
        self.back_widgets: dict[int, Any] = {}
        self.shown_panel: Any = None
        self.painted_state: tuple | None = None  # see _frame_unchanged
        self._closed = False

    # -- WindowHandle -------------------------------------------------------

    def show(self) -> None:
        if self.window_style.activates:
            self.nswindow.makeKeyAndOrderFront_(None)
        else:
            self.nswindow.orderFrontRegardless()

    def hide(self) -> None:
        self.nswindow.orderOut_(None)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.nswindow.setDelegate_(None)
        self.nswindow.orderOut_(None)
        if self in self._backend._secondary_windows:
            self._backend._secondary_windows.remove(self)
        self._let_go()

    def _let_go(self) -> None:
        # handle -> view/delegate -> handle runs through Objective-C objects,
        # where Python's gc cannot see it: a cycle left here is never collected,
        # and it keeps the window, its layer's backing store and the app's whole
        # Panel alive (Keyhac #325: 3 MB per window, forever).
        self.view.pk_window = None
        self.view._pk_tree = None
        self._delegate.handle = None
        self.front_widgets, self.back_widgets, self.shown_panel = {}, {}, None
        # handle -> on_event -> Panel -> handle is one the gc does see, but the
        # window's backing store (megabytes) is not memory it counts: nothing
        # hurries it, and closed windows pile up until it happens to run.
        self.on_event = self.on_close = None
        # The backend's per-window records are keyed by this handle, which is
        # an ordinary strong reference: left in place, each one keeps the
        # handle - and through its on_event/on_close the app's whole window
        # object - alive for good (Keyhac #377).
        self._backend._clear_colors.pop(self, None)
        self._backend._pointer_cursors.pop(self, None)
        if self._backend._cursor_window is self:
            self._backend._cursor_window = _NO_CURSOR_WINDOW

    def set_title(self, title: str) -> None:
        self.nswindow.setTitle_(title)

    def set_opacity(self, opacity: float) -> None:
        self.nswindow.setAlphaValue_(min(1.0, max(0.0, float(opacity))))

    def frame_px(self) -> tuple[float, float, float, float] | None:
        flip_h = _flip_height()
        if flip_h is None:
            return None
        f = self.nswindow.frame()
        return (float(f.origin.x), flip_h - float(f.origin.y) - float(f.size.height),
                float(f.size.width), float(f.size.height))

    def move_to_px(self, x: float, y: float) -> None:
        flip_h = _flip_height()
        if flip_h is None:
            return
        h = float(self.nswindow.frame().size.height)
        self.nswindow.setFrameOrigin_((x, flip_h - y - h))

    def resize_to_px(self, w: float, h: float) -> None:
        frame = self.frame_px()
        if frame is None:
            return
        # Through the portable frame, which is where the top-left corner this
        # has to hold still is already written down: AppKit's own origin is
        # the bottom-left, so setting the size against it would hold the
        # *bottom* edge and push the top up the screen as the window grows.
        self.set_frame_px(frame[0], frame[1], w, h)

    def set_frame_px(self, x: float, y: float, w: float, h: float) -> None:
        flip_h = _flip_height()
        if flip_h is None:
            return
        w = max(1.0, float(w))
        h = max(1.0, float(h))
        self.nswindow.setFrame_display_(
            NSMakeRect(x, flip_h - y - h, w, h), True)

    @property
    def corner_radius_px(self) -> float:
        # AppKit rounds every window that has a frame - which this one has
        # even when `frameless` hid it, since the mask that separates "key"
        # from "active" is only defined for a titled panel. A genuinely
        # borderless window is the square case. The number is not readable
        # through public API; it is 15 pt on macOS 26 (measured off
        # NSThemeFrame's private cornerRadius, which is not called here), and
        # has been in that region since the flat window style arrived.
        return 0.0 if self._borderless() else 15.0

    def is_active(self) -> bool:
        # Key, and in the active application - isKeyWindow alone stays True in
        # a background app. A panel that takes keys without activating the
        # application (overlay_input="keyboard") is active while it is key.
        # One that never becomes key is active while shown (see the base).
        if self._closed or not self.nswindow.isVisible():
            return False
        style = self.window_style
        if not style.activates and style.overlay_input != "keyboard":
            return True
        if not self.nswindow.isKeyWindow():
            return False
        return bool(NSApp.isActive()) or not style.activates

    def _borderless(self) -> bool:
        style = self.window_style
        overlay = style.overlay_input if not style.activates else "none"
        return style.frameless and overlay not in ("mouse", "keyboard")

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def size_units(self) -> tuple[float, float]:
        bounds = self.view.bounds()
        return (bounds.size.width / self._backend._base_w,
                bounds.size.height / self._backend._base_h)

    # -- delegate callbacks ---------------------------------------------------

    def _on_user_close(self) -> None:
        # The user closed the window: unlike the main window this never quits
        # the app; the app decides in on_close (e.g. Keyhac hides its console).
        self._closed = True
        if self in self._backend._secondary_windows:
            self._backend._secondary_windows.remove(self)
        on_close = self.on_close
        self._let_go()
        if on_close is not None:
            on_close()

    def _on_did_resize(self) -> None:
        if self.on_event is not None:
            w, h = self.size_units
            self.on_event(Event(type=EventType.RESIZE,
                                hints={"w": int(w), "h": int(h)}))


def _tray_image_2x_path(path: str) -> str:
    """The Retina sibling of an image path: ``icon.png`` -> ``icon@2x.png``."""
    root, ext = os.path.splitext(path)
    return root + "@2x" + ext


def _tray_image_is_template(path: str) -> bool:
    """AppKit's ``imageNamed:`` template convention applied to a file path: a
    stem ending in "Template" (before any ``@2x`` scale suffix) marks a
    template image (alpha = ink, recolored by the system)."""
    stem = os.path.splitext(os.path.basename(path))[0]
    if stem.endswith("@2x"):
        stem = stem[: -len("@2x")]
    return stem.endswith("Template")


#: The tray badge's rounded backing, in points: as far beyond the image's
#: sides and top and bottom (a negative margin is inside it), and its corners'
#: radius. About the size of the input source's [あ] in the menu bar.
_TRAY_BADGE_SIDE = 2.0
_TRAY_BADGE_TOP = -0.5
_TRAY_BADGE_RADIUS = 4.5
#: How far the backing's colour goes toward the icon's ink.
_TRAY_BADGE_BLEND = 0.5
#: A blinking backing's pulse: seconds for one, the share of it spent going
#: to the full colour (quick) before fading back (slow), and how faint it
#: gets.
_TRAY_BLINK = 1.6
_TRAY_BLINK_UP = 0.15
_TRAY_BLINK_FAINT = 0.3
#: The busy bar under the image, in points, and one sweep of its stroke.
_TRAY_BAR_WIDTH = 14.0
_TRAY_BAR_HEIGHT = 2.0
_TRAY_BAR_STROKE = 0.35
_TRAY_BAR_SWEEP = 0.9


def _tray_ink(button, alpha: float):
    """The menu bar's ink as a CGColor, for the button's appearance now. A
    CGColor is fixed when it is made, so it is made in that appearance."""
    from AppKit import NSColor
    made = []
    button.effectiveAppearance().performAsCurrentDrawingAppearance_(
        lambda: made.append(NSColor.labelColor().colorWithAlphaComponent_(alpha).CGColor()))
    return made[0] if made else None


def _load_tray_image(path: str):
    """NSImage for a status-item button. Images loaded by *path* get none of
    the ``imageNamed:`` conveniences, so apply them here: add the ``@2x``
    sibling as an extra representation at the same point size, and honor the
    "…Template" naming convention. Returns None when the file cannot be
    loaded."""
    from AppKit import NSBitmapImageRep, NSImage
    image = NSImage.alloc().initWithContentsOfFile_(path)
    if image is None:
        return None
    two_x = _tray_image_2x_path(path)
    if os.path.isfile(two_x):
        rep = NSBitmapImageRep.imageRepWithContentsOfFile_(two_x)
        if rep is not None:
            rep.setSize_(image.size())
            image.addRepresentation_(rep)
    if _tray_image_is_template(path):
        image.setTemplate_(True)
    return image



#: A mark's padding, flash length and flash lift live with the wrapping and
#: sizing they belong to, in _screen_mark.py, so both backends round their
#: text boxes and time their flashes the same way.
_MARK_PADDING = _screen_mark.PADDING
_MARK_FLASH_SECONDS = _screen_mark.FLASH_SECONDS
_MARK_FLASH_LIFT = _screen_mark.FLASH_LIFT


def _lighten_ns(colour):
    """An NSColor lifted toward white, for the bright end of a flash."""
    white = NSColor.whiteColor()
    return colour.blendedColorWithFraction_ofColor_(_MARK_FLASH_LIFT, white)


def _mix_ns_color(start, end, t: float):
    """`start` blended toward `end` by `t`, both NSColors."""
    if end is None:
        return start
    return start.blendedColorWithFraction_ofColor_(max(0.0, min(1.0, t)), end)


def _layer_on_screen(number: int) -> int | None:
    """The level of a window of any application, or None while it is not on
    the screen. Read from the window server, so no permission is needed."""
    from Quartz import (
        CGWindowListCopyWindowInfo,
        kCGWindowListOptionIncludingWindow,
    )
    for info in CGWindowListCopyWindowInfo(
            kCGWindowListOptionIncludingWindow, number) or []:
        if info.get("kCGWindowNumber") == number and info.get("kCGWindowIsOnscreen"):
            return int(info.get("kCGWindowLayer", 0))
    return None


class _MarkerView(NSView):
    """Draws one screen mark: a fill, an outline, and its text.

    A plain NSView rather than a Panel: a mark is a rectangle and some words,
    and hosting the widget machinery would mean exposing the transparent
    click-through window it lives in, which is the surface this exists to
    avoid publishing.
    """

    def isFlipped(self):
        return True

    def drawRect_(self, rect):
        spec = getattr(self, "spec", None)
        if spec is None:
            return
        bounds = self.bounds()
        inset = spec["line_width"] / 2.0
        body = NSMakeRect(inset, inset,
                          max(0.0, bounds.size.width - spec["line_width"]),
                          max(0.0, bounds.size.height - spec["line_width"]))
        radius = spec["radius"]
        path = (NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    body, radius, radius) if radius
                else NSBezierPath.bezierPathWithRect_(body))
        if spec["fill"] and spec["bg"] is not None:
            spec["bg"].setFill()
            path.fill()
        if spec["fg"] is not None and spec["line_width"] > 0:
            spec["fg"].setStroke()
            path.setLineWidth_(spec["line_width"])
            path.stroke()
        y = _MARK_PADDING
        for line in spec["lines"]:
            attributed = _attr_string(line, spec["attrs"])
            attributed.drawAtPoint_((_MARK_PADDING, y))
            y += spec["line_height"]


class MacScreenMarker(ScreenMarker):
    """A screen mark as one transparent, click-through NSWindow."""

    def __init__(self, backend, nswindow, view, spec, above=None):
        self._backend = backend
        self._window = nswindow
        self._view = view
        self._spec = spec
        self._above = above
        self._cancel_timeout = None
        self._closed = False

    def set_rect(self, x, y, w=None, h=None) -> None:
        """lazydocs: ignore"""
        if self._closed:
            return
        # A width is a width whenever it arrives: text wrapped to the one the
        # mark was built with has to re-wrap to a new one, or a mark resized
        # narrower keeps lines that no longer fit inside it.
        self._backend._rewrap(self._spec, w)
        width, height = self._backend._mark_size(self._spec, w, h)
        flip = _flip_height()
        if flip is None:
            return
        self._window.setFrame_display_(
            NSMakeRect(x, flip - y - height, width, height), True)
        self._view.setNeedsDisplay_(True)

    def restack(self) -> None:
        """lazydocs: ignore"""
        if self._closed or self._above is None:
            return
        # Asked first: ordering above a window that is gone puts the mark
        # above every other one, which is what `above` is there to prevent.
        layer = _layer_on_screen(self._above)
        if layer is None:
            self._window.orderOut_(None)
            return
        # Order holds within a level only, so the mark takes the window's.
        if self._window.level() != layer:
            self._window.setLevel_(layer)
        self._window.orderWindow_relativeTo_(NSWindowAbove, self._above)

    def _start_flash(self) -> None:
        """Come up bright and settle, so the eye finds the mark.

        A colour transition, tick by tick. Not opacity: that needs per-pixel
        alpha, which is exactly what a backend can lack - and puikit already
        treats a colour flash as what a "highlight" degrades to where it
        cannot composite.
        """
        spec = self._spec
        base = {"fg": spec["fg"], "bg": spec["bg"]}
        started = time.monotonic()

        def tick() -> bool:
            if self._closed:
                return False
            t = (time.monotonic() - started) / _MARK_FLASH_SECONDS
            if t >= 1.0:
                spec["fg"], spec["bg"] = base["fg"], base["bg"]
                self._view.setNeedsDisplay_(True)
                return False
            for role in ("fg", "bg"):
                colour = self._flash_from[role]
                if colour is not None:
                    spec[role] = _mix_ns_color(colour, base[role], t)
            self._view.setNeedsDisplay_(True)
            return True

        self._flash_from = {
            role: _lighten_ns(base[role]) if base[role] is not None else None
            for role in ("fg", "bg")
        }
        for role in ("fg", "bg"):
            if self._flash_from[role] is not None:
                spec[role] = self._flash_from[role]
        self._view.setNeedsDisplay_(True)
        self._backend.request_animation_ticks(tick)

    def close(self) -> None:
        """lazydocs: ignore"""
        if self._closed:
            return
        self._closed = True
        if self._cancel_timeout is not None:
            self._cancel_timeout()
            self._cancel_timeout = None
        self._window.orderOut_(None)
        self._window.close()
        self._backend._markers.discard(self)

    @property
    def closed(self) -> bool:
        """lazydocs: ignore"""
        return self._closed

def _params_settled(renderer: Any) -> bool:
    """Whether a scene's parameters have reached what was set (a graph
    scene's renderer); a scene without them always has."""
    return bool(getattr(renderer, "params_settled", True))


def _renderer_kind(scene: Any) -> type:
    """The renderer class that draws ``scene`` on a GPU layer."""
    return MetalSceneRenderer if isinstance(scene, Scene) else MetalBackground


class MacOSBackend(Backend):
    """macOS GUI backend (PyObjC). Coordinates stay base unit-based; this backend
    owns the base unit size and converts to pixels at render time."""

    PROFILE = CapabilityProfile(
        {
            **PROFILE_GUI_DESKTOP,
            # Not implemented yet in the MVP; flip these on as features land.
            "drag_and_drop": True,   # drop-IN: NSDraggingDestination (FILE_DROP)
            "os_drag_drop": True,    # drag-OUT: native NSDraggingSource (below)
            "os_share": True,        # share_files: NSSharingServicePicker
            "ime": True,
            "clipboard_rich": True,   # NSPasteboard multi-type write (HTML + plain)
            "native_file_dialog": False,
            "system_tray": True,   # set_tray: NSStatusItem menu bar extra
            "system_notifications": True,  # post_notification: UNUserNotificationCenter
            "media_keys": False,
            "gpu_acceleration": False,
            "post_effects": True,    # Core Image content-filter composite; gated
                                     # on _HAS_COREIMAGE in `capabilities` below.
            "background": True,      # a background (a wallpaper image) drawn under
                                     # the UI in the render pass (see set_background).
            "background_shader": True,  # GPU fragment-shader background; gated on
                                        # _HAS_METAL in `capabilities` below.
            "foreground_shader": True,  # a scene over everything (set_foreground);
                                        # gated with the background's.
            "background_scene": True,  # Scene (app-drawn puikit.gpu) as the background
            "foreground_scene": True,  # ... and as the foreground; gated with the shader's.
            "scene_draw": True,        # a Scene's content as the app's draw(frame) (layer 1)
            "scene_graph": True,       # ... or as a RenderGraph (layer 2, puikit.gpu.graph)
            "scene_view": True,        # SceneView: a CAMetalLayer per view under the UI,
                                     # the UI transparent over it (draw_scene_view).
        }
    )

    @property
    def capabilities(self) -> CapabilityProfile:
        overrides: dict[str, bool] = {}
        if not _HAS_QUARTZ:
            # Without Quartz the fade effect cannot be rendered; declare honestly
            # so the Panel falls back to immediate switches.
            overrides["animation"] = False
        if not _HAS_COREIMAGE:
            overrides["post_effects"] = False
        if not _HAS_METAL or CAMetalLayer is None:
            # No Metal bindings (or no CAMetalLayer): a shader background cannot be
            # composited, so declare it unsupported and let the app fall back.
            overrides["background_shader"] = False
            overrides["foreground_shader"] = False
            overrides["scene_view"] = False
            overrides["background_scene"] = False
            overrides["foreground_scene"] = False
            overrides["scene_draw"] = False
            overrides["scene_graph"] = False
        if overrides:
            return CapabilityProfile({**self.PROFILE, **overrides})
        return self.PROFILE

    def __init__(self, width: int = 100, height: int = 30, title: str = "PuiKit",
                 base_font: Font | None = None, ui_font: Font | None = None,
                 frame_autosave_name: str | None = None,
                 style: "WindowStyle | None" = None,
                 activation_policy: str = "regular",
                 main_window_close: str = "quit",
                 start_hidden: bool = False):
        self._initial_size = (width, height)
        self._title = title
        # Multi-window: secondary windows created via create_window(); while
        # a Panel bound to one renders (or its view draws), _active_win routes
        # the display-list/size properties to that window's state. Must be set
        # before the _front/_back property assignments below.
        self._active_win: MacWindowHandle | None = None
        # set_clear_color, per window (None: the main window).
        self._clear_colors: dict = {}
        self._secondary_windows: list[MacWindowHandle] = []
        #: Live screen marks, so close() can find them and a backend
        #: shutdown can take them off the screen.
        self._markers: set = set()
        # How the window is framed/layered (capability "window_styles"); None
        # is equivalent to WindowStyle() and reproduces the classic app window.
        self._window_style = style if style is not None else WindowStyle()
        # "regular" (Dock icon, may steal focus on open) or "accessory" (an
        # agent app: no Dock icon, never force-activates on open — for
        # menu-bar-extra style apps). Unrecognized values degrade to "regular"
        # per the additive-API recipe.
        self._activation_policy = activation_policy
        # "hide": the close button hides the main window instead of quitting
        # (re-shown via show_main_window(), e.g. from a tray menu). Unknown
        # values degrade to "quit", the classic behavior.
        self._main_window_close = main_window_close
        # True: open() creates the window without ordering it in (a tray app
        # restoring a hidden-at-exit main window); show_main_window() reveals
        # it. The run loop and timers are unaffected while hidden.
        self._start_hidden = start_hidden
        self._status_item = None      # NSStatusItem (set_tray)
        self._notification_center_object = None  # post_notification
        self._notification_delegate = None
        self._notifications_refused = False
        self._notification_clicks = {}  # identifier -> on_click, oldest first
        self._tray_responder = None   # retained menu responder
        self._tray_badge = None       # the badge's coloured backing NSView, if shown
        self._tray_badge_color = None
        self._tray_badge_painted = None   # the colours its backing was last given
        self._tray_blinking = False
        self._tray_busy = False
        self._tray_bar = None             # the busy bar's NSView, if shown
        self._tray_images = {}        # path -> NSImage, for set_tray_image frames
        self._tray_on_click = None    # set_tray's on_click: the menu waits for a secondary click
        self._tray_on_menu = None     # set_tray's on_menu: called before that menu opens
        self._tray_ns_menu = None     # that menu, kept off the item while on_click is set
        self._tray_open = None        # (menu, responder) on show while that menu is open
        self._tray_target = None      # the button's retained target then
        self._tray_highlighted = False
        self._tray_pill = None        # the NSView set_tray_highlighted draws behind it
        # When set, AppKit persists this window's frame (position + size) to the
        # user defaults under this name and restores it on the next launch — the
        # standard NSWindow frame-autosave feature. None keeps the default of
        # opening at the initial size with no restore.
        self._frame_autosave_name = frame_autosave_name
        # The base font is the monospaced grid font, named with the same Font
        # descriptor a text widget uses. The base unit (the layout's length
        # unit) is derived from this font's glyph box on open (base font ->
        # base unit); per-Style proportional fonts never affect it.
        self._base_font = base_font or Font(size=14.0, monospace=True)
        # The UI font is the default *proportional* face: what an unnamed,
        # non-monospace Font() resolves to (markdown prose, message-box text, a
        # plain label). None keeps the OS system UI font. Only its family is read
        # — size comes from the base font (both share one size), so a Font() still
        # scales with base_font. (base_font above is likewise the default mono
        # face an unnamed Font(monospace=True) resolves to.)
        self._ui_font = ui_font
        self._base_w = 1.0
        self._base_h = 1.0
        # Pixels from a row's top to the baseline every default-face run shares
        # (_init_fonts; docs/font_system.md §3.1).
        self._line_ascent = 0.0
        self._window = None
        self._view = None
        self._delegate = None
        self._handler: EventHandler | None = None
        self._quit_requested = False
        # Pointer shape requested by the Panel (set_pointer_shape): the resolved
        # NSCursor (None = default arrow) and the name it was resolved from, so a
        # repeat request is a no-op. The view's cursorUpdate_ re-asserts it.
        # Per window (the handle; None is the main window), because each
        # window's Panel pushes its own shape once per frame and they would
        # otherwise overwrite each other in one slot: with a chooser popup
        # open over the console, the popup's I-beam and the console's arrow
        # alternated at render frequency and the pointer visibly flickered.
        self._pointer_cursors: dict[Any, tuple[str | None, Any]] = {}
        #: The window the pointer is inside, so a *background* window's render
        #: cannot reach up and change the pointer. _NO_CURSOR_WINDOW until a
        #: view reports one (None is a real key: the main window).
        self._cursor_window: Any = _NO_CURSOR_WINDOW
        # Active post-processing effect (set_post_effect); re-applied to the view
        # on open() and kept across resizes because it lives on the layer.
        self._post_effect: Any | None = None
        # Cached NSShadow for the effect's ``drop_shadow`` (rebuilt when the effect
        # changes); None when the active effect has none.
        self._drop_shadow_obj: Any | None = None
        # Rolling-band ("vertical hold") animation state, or None when the active
        # effect has no roll. Keys: active(bool), start, duration, next(start time).
        self._crt_roll: dict | None = None
        # The post effect's layer, over the UI (_sync_effect_layer): its
        # scanlines, vignette and roll band, composited by Core Animation - the
        # UI is never drawn again for them. None until an effect needs it.
        self._fx_layer: Any | None = None
        self._fx_parts: dict = {}
        # Active background behind the UI (set_background): a Shader (GPU), a
        # Wallpaper (static image), or None (solid). A Shader drives a per-frame
        # tick and paints its own layer; a Wallpaper is drawn by the render pass.
        self._background: Any | None = None
        # The animation's own clock, in seconds of *animated* time. Deliberately not
        # wall-clock: it advances only by what was actually drawn (dt x the current
        # rate), so a background that coasted to a stop and parked resumes exactly
        # where it left off instead of jumping ahead by the idle stretch.
        # Render pixels per point the shader layer is drawn at (see _fit_shader_layer).
        self._shader_pixel_scale: float = 1.0
        # The scene's clock (seconds of *animated* time), rate, fade, seeds and
        # tick state (SceneMotion; the _bg_* names alias it). The clock advances
        # only by what was drawn, so a scene that parked resumes where it stopped.
        self._bg_motion = SceneMotion()
        # Loaded NSImage per wallpaper path, so the file is decoded once (not every
        # frame); keyed by the expanded path.
        self._wallpaper_images: dict[str, Any] = {}
        # GPU background (Shader kind): the container view holding the UI view, the
        # Metal renderer, and the CAMetalLayer composited beneath the UI. All three
        # stay None until a shader background is actually set — see
        # _sync_shader_layer — so an app that never uses one creates no Metal
        # objects, and a machine without Metal never gets past the guard.
        self._container: Any = None
        self._metal: Any = None
        self._metal_layer: Any = None
        # How finely the shader background renders here, measured (_render_scale).
        self._bg_scale = ScaleCalibration()
        self._bg_size_seen: tuple = ()
        self._bg_size_since = 0.0
        self._bg_contents_rect: Any = None
        # The foreground (set_foreground): a scene over the UI and the post
        # effect, in a layer of its own at the top of the container, cleared to
        # transparent. Its own renderer, motion and share of the GPU.
        self._foreground: Any = None
        self._fg_metal: Any = None
        self._fg_layer: Any = None
        self._fg_motion = SceneMotion()
        self._fg_scale = ScaleCalibration()
        self._fg_size_seen: tuple = ()
        self._fg_size_since = 0.0
        self._fg_contents_rect: Any = None
        self._fg_pixel_scale = 1.0
        self._fg_ui_drawn_at = 0.0
        self._fg_from_ui = False
        # SceneViews (draw_scene_view): id(view) -> {"view", "layer", "depth"}, a
        # CAMetalLayer each under the UI view, and the puikit.gpu device they share.
        self._scene_views: dict[int, dict] = {}
        self._gpu_device: Any = None
        # True for the span of a live window resize (delegate bracket). While set,
        # the GPU layer presents inside the resize's CA transaction — see
        # _on_live_resize — so the shader tracks the dragged edge instead of
        # lagging it.
        self._in_live_resize: bool = False
        # A live-resize step left undrawn because a newer one was already
        # queued (_on_window_did_resize): drawn when the drag ends, should no
        # later step draw it first.
        self._resize_deferred: bool = False
        # Opacity of UI surface fills (1 = opaque UI); lower composites them
        # translucently so a wallpaper behind them shows through. Backend-wide and
        # wallpaper-agnostic — set from the active theme via set_surface_opacity,
        # independent of which wallpaper (the 3D scene, a future static image).
        self._surface_opacity: float = 1.0
        # Nesting depth of reveal-exempt (opaque overlay) groups during the render
        # pass; while > 0 the background does not dissolve surface fills, so
        # an overlay layer occludes the base instead of showing it through.
        self._reveal_exempt_depth: int = 0
        # Wall-clock (monotonic) of the last user input, for the roll's active-use
        # gate (see _roll_user_active). Seeded to launch time so a roll can fire
        # right away if the window opens focused.
        self._last_input_time: float = time.monotonic()
        # Display list double buffer: widgets fill `_back`, drawRect reads
        # `_front`. Plain lists for the main window; the identically-named
        # properties below route to a secondary window's lists while one is
        # active (see _window_scope).
        self._back_main: list[tuple] = []
        self._front_main: list[tuple] = []
        # The widgets behind the ids in the group markers of each list, and the
        # Panel (a weakref) that drew the front one: for accessibility, which
        # reads them only when the OS asks. They live as long as the list, so
        # an id never stands for a later widget.
        self._front_widgets_main: dict[int, Any] = {}
        self._back_widgets_main: dict[int, Any] = {}
        self._shown_panel_main: Any = None
        #: Counts frames, whichever window they are in.
        self._frames_presented = 0
        self._fonts: dict[TextAttribute, Any] = {}
        # Per-Style font cache: resolved NSFonts keyed by (Font, bold, italic).
        self._style_fonts: dict[tuple, Any] = {}
        # Immutable NSAttributedStrings keyed by (text, style-signature), each
        # kept with the CTLine it is drawn from (see _shaped_line), and
        # measured widths keyed the same way. Both bound the per-render text
        # work AND the OC_PythonUnicode proxy retention described in
        # _attr_string; cleared wholesale when they exceed _ATTR_CACHE_MAX so a
        # stream of unique text (a busy log) can never grow them without bound.
        self._attr_cache: dict[tuple, Any] = {}
        # The context _draw_run last drew a CTLine into: (NSGraphicsContext,
        # its CGContext or None when it is not flipped). Fetching the CGContext
        # costs more than drawing a short line, so it is fetched once per
        # context and dropped at the end of each frame (_render_into_view).
        self._ct_target: tuple | None = None
        self._width_cache: dict[tuple, float] = {}
        # How a grid run lays out, by (face, text): see _grid_plan.
        self._grid_plan_cache: dict[tuple, tuple] = {}
        # measure_text's answers by (text, style), in front of the font lookup
        # it would otherwise repeat per call; dropped whenever fonts change.
        self._measure_memo: dict[tuple, float] = {}
        # Counts the resets of the measures above; Panel keeps its own memo of
        # default-style widths and drops it when this moves.
        self._measure_epoch = 0
        # Per-face memo of (advance, ink_x, ink_width) per glyph — what the grid
        # path needs to decide whether it may batch a glyph into a kerned run
        # and, when it may not, how to seat it in its cell (see _grid_batchable
        # / _solo_fit). Nested by id(NSFont) so the hot loop hashes a bare glyph
        # string rather than allocating a key tuple per character; both levels
        # are bounded (resolved faces by _style_fonts, glyphs by the scripts
        # actually drawn).
        self._glyph_metric_cache: dict[int, dict[str, tuple[float, float, float]]] = {}
        # Decoded images keyed by source identity (puikit.image.source_key).
        # Without this, _render_image decoded a fresh NSImage from disk on every
        # frame for every visible image; the AppKit/CoreGraphics backing-store
        # caches behind those accumulate as animations drive repeated redraws (a
        # native memory leak invisible to Python object counts).
        #
        # Keyed by identity rather than by path for two reasons that arrived
        # together: a path names a location, and the same location holds
        # different pixels after a rebuild — so a path-keyed cache drew the old
        # picture — and a RasterImage has no path at all. Budgeted rather than
        # merely bounded for the same second reason: a decoded 24-megapixel
        # photo is ~100 MB of RGBA, and "one entry per distinct source" is no
        # longer a small number of megabytes.
        self._image_cache = ImageCache(wake=self._wake_image_cache)
        # Files decoded off the UI thread (xefm#732): the worker, created on the
        # first large picture, and the cache keys it is decoding right now.
        self._image_loader: _loader.ImageLoader | None = None
        self._image_jobs: set[Any] = set()
        # When the frame being drawn stops waiting for the worker (see
        # _image_loader.FRAME_WAIT); None outside a frame.
        self._image_wait_deadline: float | None = None
        self._animations: dict[int, Animation] = {}  # keyed by id(widget)
        self._anim_timer = None
        self._anim_timer_interval: float | None = None  # rate of the live timer
        self._tick_callbacks: list[Any] = []
        # On-screen caret position (base units) reported by the focused text
        # widget; positions the IME candidate window.
        self._input_caret: tuple[float, float] = (0.0, 0.0)
        # Base-unit x of each composition-character boundary (absolute), reported
        # alongside the caret so firstRectForCharacterRange: can answer for the
        # exact clause the IME is converting. None while there's no composition.
        self._input_char_xs: list[float] | None = None
        # Whether a text widget holds focus. While False, keyDown delivers plain
        # command KEY events and never engages the IME (so single-letter
        # bindings work under any input source); while True it routes through
        # the OS text-input services (insertText / IME composition).
        self._text_input_active = False
        # Set while end_text_input tears a composition down (see _pk_dispatch).
        self._cancelling = 0
        # Retained NSMenu target for the installed app menu bar, so item
        # callbacks survive (an NSMenuItem does not retain its target).
        self._menu_responder: Any = None
        # The last set_menu_bar call, so set_quit_handler can rebuild the bar
        # with the application menu's Quit item changed.
        self._menu_bar_args: tuple | None = None
        # NSApp's delegate while a quit handler is set (retained: NSApp holds
        # its delegate weakly).
        self._app_delegate: Any = None

    # --- lifecycle ---------------------------------------------------------

    def open(self) -> None:
        self._note_ui_thread()
        app = NSApplication.sharedApplication()
        if self._activation_policy == "accessory":
            app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        else:  # "regular" and anything unrecognized degrade to the old behavior
            app.setActivationPolicy_(NSApplicationActivationPolicyRegular)

        self._init_fonts()
        w_px = self._initial_size[0] * self._base_w
        h_px = self._initial_size[1] * self._base_h
        ws = self._window_style
        if ws.frameless:
            style = NSWindowStyleMaskBorderless
        else:
            style = (
                NSWindowStyleMaskTitled
                | NSWindowStyleMaskClosable
                | NSWindowStyleMaskMiniaturizable
            )
            if ws.resizable:
                style |= NSWindowStyleMaskResizable
        self._window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(120, 120, w_px, h_px), style, NSBackingStoreBuffered, False
        )
        self._window.setTitle_(self._title)
        if ws.topmost:
            self._window.setLevel_(NSFloatingWindowLevel)

        self._view = _PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, w_px, h_px))
        self._view.backend = self
        # IME composition state + the text input context used by becomeFirstResponder.
        self._view.marked_text = ""
        self._view.marked_range = NSMakeRange(NSNotFound, 0)
        self._view.selected_range = NSMakeRange(0, 0)
        self._view._input_context = NSTextInputContext.alloc().initWithClient_(self._view)
        # A container holds the UI view so a shader background can be composited
        # *under* it. A CALayer draws its sublayers above its own contents, so the
        # GPU layer cannot live inside _view — it has to be a sibling behind it,
        # which is what the container provides. _view fills the container and
        # autoresizes with it, so every bounds-based call site is unaffected (they
        # all read _view.bounds(), never the content view).
        container = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, w_px, h_px))
        container.setAutoresizesSubviews_(True)
        self._view.setAutoresizingMask_(_NS_VIEW_WIDTH_SIZABLE | _NS_VIEW_HEIGHT_SIZABLE)
        container.addSubview_(self._view)
        self._container = container
        self._window.setContentView_(container)
        self._window.setAcceptsMouseMovedEvents_(True)
        self._window.makeFirstResponder_(self._view)
        # A post effect set before open() (e.g. from the launch theme) now has a
        # view to attach to; re-assert it (no-op when none / unsupported).
        self._apply_post_effect()
        # Likewise a foreground set before there was a container to hold it.
        self._sync_foreground_layer()
        self._ensure_foreground_ticker()
        # Accept files dropped onto the window from other apps (drop-IN): the view
        # becomes an NSDraggingDestination for file URLs and turns a drop into a
        # FILE_DROP event (see the NSDraggingDestination methods on _PuiKitView).
        self._view.registerForDraggedTypes_([NSPasteboardTypeFileURL])

        # Restore the saved frame (if any) and enable ongoing autosave. Setting
        # the frame from the saved name resizes the content view, which size()
        # reads live, so the restored geometry is in effect before the first
        # paint.
        if self._frame_autosave_name:
            self._window.setFrameUsingName_(self._frame_autosave_name)
            self._window.setFrameAutosaveName_(self._frame_autosave_name)

        self._delegate = _PuiKitWindowDelegate.alloc().init()
        self._delegate.backend = self
        self._window.setDelegate_(self._delegate)

        if self._start_hidden:
            pass  # window stays ordered out; show_main_window() reveals it
        elif self._window_style.activates:
            self._window.makeKeyAndOrderFront_(None)
            # An accessory (agent) app must not yank focus from the frontmost
            # app at launch; its window still becomes key when clicked.
            if self._activation_policy != "accessory":
                app.activateIgnoringOtherApps_(True)
        else:
            # Display-only overlay: show without taking key status or focus.
            self._window.orderFrontRegardless()

    def set_tray(self, title: str | None = None, menu: Any = None,
                 tooltip: str | None = None, image: str | None = None,
                 badge: tuple[int, int, int] | None = None,
                 on_click=None, on_menu=None) -> None:
        from AppKit import (NSImageLeading, NSImageOnly, NSNoImage,
                            NSStatusBar, NSVariableStatusItemLength)
        if title is None and image is None:
            if self._status_item is not None:
                NSStatusBar.systemStatusBar().removeStatusItem_(self._status_item)
                self._status_item = None
                self._tray_responder = None
                self._tray_badge = None
                self._tray_bar = None
                self._tray_on_click = self._tray_ns_menu = None
                self._tray_highlighted = False
                self._tray_pill = None
            return
        if self._status_item is None:
            self._status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(
                NSVariableStatusItemLength)
        button = self._status_item.button()
        ns_image = _load_tray_image(image) if image is not None else None
        button.setImage_(ns_image)
        button.setTitle_(title or "")
        if ns_image is None:
            button.setImagePosition_(NSNoImage)
        elif title:
            button.setImagePosition_(NSImageLeading)
        else:
            button.setImagePosition_(NSImageOnly)
        if tooltip is not None:
            button.setToolTip_(tooltip)
        self._set_tray_badge(button, badge)
        self._show_tray_bar(button)
        if menu is not None:
            from ._macos_menu import build_popup_menu
            ns_menu, responder = build_popup_menu(menu)
            self._tray_responder = responder  # NSMenuItem does not retain targets
            self._tray_ns_menu = ns_menu
        self._tray_on_click = on_click
        self._tray_on_menu = on_menu if on_click is not None else None
        if on_click is None:
            button.setTarget_(None)
            button.setAction_(None)
            self._status_item.setMenu_(self._tray_ns_menu)
        else:
            # A status item with a menu opens it on any click, before any
            # action is sent; so the menu stays off the item and is put on it
            # only for the secondary click that opens it (_tray_clicked).
            # Not while it is open: an app's timer that states the tray again
            # then would take the menu on show off the item and let it go, and
            # AppKit, still showing it, touched it freed (Yorozu, SIGSEGV in
            # accessibilityPopUpMenuCreated). The new menu is the one put on
            # the item for the next secondary click.
            if self._tray_open is None:
                self._status_item.setMenu_(None)
            if self._tray_target is None:
                self._tray_target = _PuiKitTrayTarget.alloc().init()
                self._tray_target.backend = self
            button.setTarget_(self._tray_target)
            button.setAction_("clicked:")
            # On the release, not the press: the button tracks the mouse
            # from the press until it is let go, in a tracking loop where no
            # ordinary timer fires; a menu opened from the press takes that
            # release itself, and the button's loop then waits for the next
            # click anywhere, with every timer of the app held up.
            button.sendActionOn_(NSEventMaskLeftMouseUp | NSEventMaskRightMouseUp)

    def _tray_clicked(self) -> None:
        """The status item was pressed while ``on_click`` is set: the menu on
        a secondary click, if there is one, otherwise the app's own window."""
        event = NSApp.currentEvent()
        secondary = event is not None and (
            int(event.type()) in (int(NSEventTypeRightMouseDown), int(NSEventTypeRightMouseUp))
            or bool(int(event.modifierFlags()) & int(NSEventModifierFlagControl)))
        if secondary and self._tray_ns_menu is not None and self._status_item is not None:
            if self._tray_on_menu is not None:
                try:
                    self._tray_on_menu()
                except Exception:
                    logging.getLogger(__name__).exception("tray on_menu failed")
            # Tracked while performClick runs; taken off again afterwards so
            # that the next primary click reaches the action. The menu on show
            # and its responder are held until it closes, whatever set_tray
            # puts in their place meanwhile.
            self._tray_open = (self._tray_ns_menu, self._tray_responder)
            try:
                self._status_item.setMenu_(self._tray_ns_menu)
                self._status_item.button().performClick_(None)
            finally:
                self._tray_open = None
                if self._status_item is not None:
                    self._status_item.setMenu_(None)
            return
        on_click = self._tray_on_click
        if on_click is not None:
            try:
                on_click()
            except Exception:
                logging.getLogger(__name__).exception("tray on_click failed")

    def tray_frame_px(self):
        if self._status_item is None:
            return None
        window = self._status_item.button().window()
        flip_h = _flip_height()
        if window is None or flip_h is None or not window.isVisible():
            return None
        f = window.frame()
        return (float(f.origin.x), flip_h - float(f.origin.y) - float(f.size.height),
                float(f.size.width), float(f.size.height))

    def set_tray_highlighted(self, highlighted: bool) -> None:
        """A pill behind the item, as the system draws one while an item's
        menu is open. ``highlight:`` shows nothing on a status bar button
        since macOS 26 (measured), and drew a look of its own before that,
        so the pill is drawn here on every version alike."""
        from AppKit import NSColor, NSMakeRect, NSView, NSWindowBelow
        self._tray_highlighted = bool(highlighted)
        if self._status_item is None:
            return
        button = self._status_item.button()
        if not highlighted:
            if self._tray_pill is not None:
                self._tray_pill.removeFromSuperview()
                self._tray_pill = None
            return
        if self._tray_pill is None:
            bounds = button.bounds()
            pill = NSView.alloc().initWithFrame_(NSMakeRect(
                0, 0, bounds.size.width, bounds.size.height))
            pill.setWantsLayer_(True)
            pill.layer().setCornerRadius_(min(bounds.size.height, bounds.size.width) / 2)
            pill.setAutoresizingMask_(2 | 16)  # as wide and high as the button
            button.addSubview_positioned_relativeTo_(pill, NSWindowBelow, None)
            self._tray_pill = pill
        # The menu bar's ink, faint: light on a dark bar and dark on a light
        # one. A CGColor is fixed when it is made, so it is made in the
        # button's appearance, each time the pill is shown.
        ink = _tray_ink(button, 0.2)
        if ink is not None:
            self._tray_pill.layer().setBackgroundColor_(ink)

    def post_notification(self, title: str, text: str = "", on_click=None) -> bool:
        center = self._notification_center()
        if center is None:
            return False
        import UserNotifications as UN

        content = UN.UNMutableNotificationContent.alloc().init()
        content.setTitle_(title)
        content.setBody_(text)
        identifier = str(uuid.uuid4())
        request = UN.UNNotificationRequest.requestWithIdentifier_content_trigger_(
            identifier, content, None)
        # What this call returns has to agree with what becomes of the
        # notification: where it says False, nothing is posted, even if the
        # answer has since changed.
        posting = not self._notifications_refused

        def on_authorization(granted, _error):
            # On a thread of the framework's choosing. A bool is all it writes.
            self._notifications_refused = not granted
            if posting and granted:
                center.addNotificationRequest_withCompletionHandler_(request, None)

        if posting and on_click is not None:
            self._notification_clicks[identifier] = on_click
            while len(self._notification_clicks) > _MAX_NOTIFICATION_CLICKS:
                del self._notification_clicks[next(iter(self._notification_clicks))]
        center.requestAuthorizationWithOptions_completionHandler_(
            UN.UNAuthorizationOptionAlert | UN.UNAuthorizationOptionSound,
            on_authorization)
        # Asked again every time, which only prompts once: a user who changes
        # their mind in System Settings is seen by the next call.
        return posting

    def _notification_clicked(self, identifier: str) -> None:
        on_click = self._notification_clicks.pop(identifier, None)
        if on_click is not None:
            on_click()

    def _notification_center(self):
        """The notification center, or None where this process cannot have one.

        Asking for it outside an application bundle raises, so the bundle is
        checked first and an exception still counts as "no center"."""
        if self._notification_center_object is not None:
            return self._notification_center_object
        from Foundation import NSBundle
        if NSBundle.mainBundle().bundleIdentifier() is None:
            return None
        try:
            import UserNotifications as UN
            center = UN.UNUserNotificationCenter.currentNotificationCenter()
            # Without a delegate the OS drops a notification posted while this
            # application is the active one.
            self._notification_delegate = _make_notification_delegate(
                UN, self._notification_clicked)
            center.setDelegate_(self._notification_delegate)
        except Exception:
            return None
        self._notification_center_object = center
        return center

    def set_tray_image(self, image: str | None) -> None:
        if self._status_item is None:
            return
        # Loaded once per path: an animation alternates a few frames several
        # times a second, and each load reads the file and its @2x sibling.
        if image is None:
            ns_image = None
        else:
            ns_image = self._tray_images.get(image)
            if ns_image is None:
                ns_image = _load_tray_image(image)
                if ns_image is None:
                    return
                self._tray_images[image] = ns_image
        self._status_item.button().setImage_(ns_image)
        if self._tray_badge is not None:
            self._tray_badge.setImage_(ns_image)  # the same frame on the colour
            self._paint_tray_badge(self._status_item.button())  # the bar may have changed

    def _set_tray_badge(self, button, color) -> None:
        """Show, recolor or remove the badge: a rounded backing in ``color``,
        blended with the icon's ink, where the status item's image is, the
        image drawn on it in its own colour.

        A subview over the button draws over what the button draws, so the
        backing is an image view of its own, the same image in it: the
        button's image stays a template, recolored by the system, and the
        icon keeps its place and its shape. A dot beside or over it was lost
        on a wallpaper of about its colour, read as the icon changing its
        shape, or moved the icon to make room."""
        from AppKit import (NSColor, NSImageAlignCenter, NSImageScaleNone, NSImageView,
                            NSMakeRect)
        if color is None:
            if self._tray_badge is not None:
                self._tray_badge.removeFromSuperview()
                self._tray_badge = None
                self._tray_badge_painted = None
            return
        if self._tray_badge is None:
            bounds = button.bounds()
            image = button.image()
            iw, ih = ((image.size().width, image.size().height)
                      if image is not None else (bounds.size.width, bounds.size.height))
            w = min(bounds.size.width, iw + 2 * _TRAY_BADGE_SIDE)
            h = min(bounds.size.height, ih + 2 * _TRAY_BADGE_TOP)
            view = NSImageView.alloc().initWithFrame_(NSMakeRect(
                (bounds.size.width - w) / 2, (bounds.size.height - h) / 2, w, h))
            view.setImageScaling_(NSImageScaleNone)
            view.setImageAlignment_(NSImageAlignCenter)
            # The icon's own colour, as the system draws the template: the
            # backing is what changes, not the icon.
            view.setContentTintColor_(NSColor.labelColor())
            view.setWantsLayer_(True)
            view.layer().setCornerRadius_(_TRAY_BADGE_RADIUS)
            # Kept in the middle as the button resizes: every margin flexible.
            view.setAutoresizingMask_(1 | 4 | 8 | 32)
            # Over the highlight's pill, when there is one, which shows round it.
            button.addSubview_positioned_relativeTo_(view, NSWindowAbove, self._tray_pill)
            self._tray_badge = view
        self._tray_badge.setImage_(button.image())
        self._tray_badge_color = color
        self._paint_tray_badge(button)

    def _paint_tray_badge(self, button) -> None:
        """The backing's colour, halfway to the icon's ink as the bar is now:
        a light tint on a dark bar, a dark one on a light bar. The pure colour
        was close to a wallpaper of about its colour; blended with the ink it
        stands apart from the bar the way the icon itself does."""
        if self._tray_badge is None or self._tray_badge_color is None:
            return
        from AppKit import NSColor, NSColorSpace
        ink = []
        button.effectiveAppearance().performAsCurrentDrawingAppearance_(
            lambda: ink.append(NSColor.labelColor().colorUsingColorSpace_(NSColorSpace.sRGBColorSpace())))
        k = _TRAY_BADGE_BLEND
        if ink and ink[0] is not None:
            ir, ig, ib = ink[0].redComponent(), ink[0].greenComponent(), ink[0].blueComponent()
        else:
            ir = ig = ib = 1.0
        r, g, b = (c / 255 for c in self._tray_badge_color)
        rgb = (r + (ir - r) * k, g + (ig - g) * k, b + (ib - b) * k)
        layer = self._tray_badge.layer()
        painted = (rgb, self._tray_blinking)
        if painted == self._tray_badge_painted and (
                not self._tray_blinking or layer.animationForKey_("blink") is not None):
            return  # as it is: a pulse going on is not started over
        self._tray_badge_painted = painted
        full = NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, 1.0).CGColor()
        layer.setBackgroundColor_(full)
        layer.removeAnimationForKey_("blink")
        if self._tray_blinking:
            from Quartz import (CAKeyframeAnimation, CAMediaTimingFunction,
                                kCAMediaTimingFunctionEaseInEaseOut, kCAMediaTimingFunctionEaseOut)
            faint = NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, _TRAY_BLINK_FAINT).CGColor()
            pulse = CAKeyframeAnimation.animationWithKeyPath_("backgroundColor")
            pulse.setValues_([faint, full, faint])
            pulse.setKeyTimes_([0.0, _TRAY_BLINK_UP, 1.0])
            pulse.setTimingFunctions_([
                CAMediaTimingFunction.functionWithName_(kCAMediaTimingFunctionEaseOut),
                CAMediaTimingFunction.functionWithName_(kCAMediaTimingFunctionEaseInEaseOut)])
            pulse.setDuration_(_TRAY_BLINK)
            pulse.setRepeatCount_(float("inf"))
            layer.addAnimation_forKey_(pulse, "blink")

    def set_tray_blinking(self, blinking: bool) -> None:
        self._tray_blinking = bool(blinking)
        if self._status_item is not None:
            self._paint_tray_badge(self._status_item.button())

    def set_tray_busy(self, busy: bool) -> None:
        self._tray_busy = bool(busy)
        if self._status_item is not None:
            self._show_tray_bar(self._status_item.button())

    def _show_tray_bar(self, button) -> None:
        """The busy bar: a faint track under the image in the menu bar's ink,
        a short stroke of it going from end to end and back. Core Animation
        moves it, so nothing of the app runs for it."""
        if not self._tray_busy:
            if self._tray_bar is not None:
                self._tray_bar.removeFromSuperview()
                self._tray_bar = None
            return
        if self._tray_bar is not None:
            return
        from AppKit import NSMakeRect, NSView
        from Quartz import (CABasicAnimation, CALayer, CAMediaTimingFunction,
                            kCAMediaTimingFunctionEaseInEaseOut)
        bounds = button.bounds()
        bw, bh = bounds.size.width, bounds.size.height
        image = button.image()
        ih = image.size().height if image is not None else bh
        w, h = min(_TRAY_BAR_WIDTH, bw), _TRAY_BAR_HEIGHT
        # Just under the image, where the bar is tall enough for it (the bar
        # by a notch is); on a lower bar over the image's foot, the most
        # there is room for.
        top = min((bh + ih) / 2 + 1.0, bh - h - 0.5)
        if not button.isFlipped():
            top = bh - top - h
        bar = NSView.alloc().initWithFrame_(NSMakeRect((bw - w) / 2, top, w, h))
        bar.setWantsLayer_(True)
        track = bar.layer()
        track.setCornerRadius_(h / 2)
        track.setBackgroundColor_(_tray_ink(button, 0.25))
        stroke = CALayer.layer()
        sw = w * _TRAY_BAR_STROKE
        stroke.setBounds_(((0, 0), (sw, h)))
        stroke.setPosition_((sw / 2, h / 2))
        stroke.setCornerRadius_(h / 2)
        stroke.setBackgroundColor_(_tray_ink(button, 1.0))
        sweep = CABasicAnimation.animationWithKeyPath_("position.x")
        sweep.setFromValue_(sw / 2)
        sweep.setToValue_(w - sw / 2)
        sweep.setDuration_(_TRAY_BAR_SWEEP)
        sweep.setAutoreverses_(True)
        sweep.setRepeatCount_(float("inf"))
        sweep.setTimingFunction_(
            CAMediaTimingFunction.functionWithName_(kCAMediaTimingFunctionEaseInEaseOut))
        stroke.addAnimation_forKey_(sweep, "sweep")
        track.addSublayer_(stroke)
        bar.setAutoresizingMask_(1 | 4 | 8 | 32)  # kept in the middle as the button resizes
        button.addSubview_(bar)
        self._tray_bar = bar

    def _show_main_window(self) -> None:
        if self._window is not None:
            self._window.makeKeyAndOrderFront_(None)
            NSApp.activateIgnoringOtherApps_(True)

    def _hide_main_window(self) -> None:
        # Same as the windowShouldClose_ "hide" path: order out, keep running.
        if self._window is not None:
            self._window.orderOut_(None)

    def _is_main_window_visible(self) -> bool:
        return self._window is not None and bool(self._window.isVisible())

    def _is_main_window_active(self) -> bool:
        # The key window of the active application: isKeyWindow alone stays
        # True for an app in the background, whose key window is only the
        # one that will take keys when it is activated again.
        return (self._window is not None and bool(NSApp.isActive())
                and bool(self._window.isKeyWindow()))

    def set_base_font(self, font: Font) -> None:
        self._assert_ui_thread("set_base_font")
        self._base_font = font
        if self._window is None:
            return  # open() derives the base unit from it
        self._rebuild_fonts()
        w, h = self.size
        self._dispatch(Event(type=EventType.RESIZE, hints={"w": w, "h": h}))
        for handle in list(self._secondary_windows):
            handle._on_did_resize()
        self._view.setNeedsDisplay_(True)

    def _rebuild_fonts(self) -> None:
        """Drop everything derived from the base font and derive it again. An
        unsized Font inherits the base size, so every resolved face can be
        stale, and these caches are keyed by the identity of a face."""
        self._style_fonts.clear()
        self._attr_cache.clear()
        self._width_cache.clear()
        self._glyph_metric_cache.clear()
        self._grid_plan_cache.clear()
        self._init_fonts()

    def set_appearance(self, appearance: str | None) -> None:
        self._assert_ui_thread("set_appearance")
        # The app's appearance, which its windows and menus inherit: secondary
        # windows and the tray menu need nothing of their own.
        name = {"light": NSAppearanceNameAqua,
                "dark": NSAppearanceNameDarkAqua}.get(appearance)
        NSApplication.sharedApplication().setAppearance_(
            NSAppearance.appearanceNamed_(name) if name is not None else None)

    def effective_appearance(self) -> str | None:
        best = NSApplication.sharedApplication().effectiveAppearance() \
            .bestMatchFromAppearancesWithNames_(
                [NSAppearanceNameAqua, NSAppearanceNameDarkAqua])
        return "dark" if best == NSAppearanceNameDarkAqua else "light"

    def pointer_position_px(self) -> tuple[float, float] | None:
        """The live pointer, flipped into portable screen coordinates.
        ``NSEvent.mouseLocation`` is a class method: it answers where the
        pointer is now, with no event and no window in the question."""
        flip_h = _flip_height()
        if flip_h is None:
            return None
        point = NSEvent.mouseLocation()
        return (float(point.x), flip_h - float(point.y))

    def screen_frames(self) -> list:
        """[(frame, visible_frame)] per screen, main screen first, each an
        (x, y, w, h) tuple in portable screen coordinates - top-left origin,
        the same space WindowHandle.frame_px()/move_to_px() use."""
        from AppKit import NSScreen
        flip_h = _flip_height()
        if flip_h is None:
            return []

        def _flip(r):
            return (float(r.origin.x),
                    flip_h - float(r.origin.y) - float(r.size.height),
                    float(r.size.width), float(r.size.height))

        return [(_flip(screen.frame()), _flip(screen.visibleFrame()))
                for screen in NSScreen.screens()]

    # --- screen marks -------------------------------------------------------

    def mark_screen(self, x, y, w=None, h=None, *, text="",
                    style=DEFAULT_STYLE, radius=None, fill=False,
                    line_width=1.0, max_width=None, timeout=None,
                    flash=False, above=None):
        """Draw a rectangle on the screen (Backend API).

        One borderless, floating, non-activating window that paints no
        background and is not hit-tested, so the desktop shows through
        wherever the mark does not paint and clicks reach whatever it points
        at.  The shadow goes too: macOS derives it from the alpha channel, so
        a window painting nothing has a shadow that needs invalidating by
        hand on every content change, and a mark being moved would trail the
        previous frame's outline.

        lazydocs: ignore
        """
        self._assert_ui_thread("mark_screen")
        flip = _flip_height()
        if flip is None:
            return ScreenMarker()

        spec = self._mark_spec(text, style, radius, fill, line_width,
                               max_width, w)
        width, height = self._mark_size(spec, w, h)

        window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, flip - y - height, width, height),
            NSWindowStyleMaskBorderless, NSBackingStoreBuffered, False)
        window.setLevel_(NSFloatingWindowLevel)
        window.setReleasedWhenClosed_(False)
        window.setIgnoresMouseEvents_(True)
        window.setOpaque_(False)
        window.setBackgroundColor_(NSColor.clearColor())
        window.setHasShadow_(False)
        # Follow the user rather than pinning the mark to the desktop it was
        # created on: what it points at is on the screen in front of them.
        # One made for a window stays on that window's desktop instead, also a
        # full-screen one, and out of Mission Control and the window cycle.
        window.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces if above is None
            else NSWindowCollectionBehaviorTransient
            | NSWindowCollectionBehaviorIgnoresCycle
            | NSWindowCollectionBehaviorFullScreenAuxiliary)

        view = _MarkerView.alloc().initWithFrame_(
            NSMakeRect(0, 0, width, height))
        view.spec = spec
        window.setContentView_(view)
        marker = MacScreenMarker(self, window, view, spec, above)
        if above is None:
            window.orderFrontRegardless()
        else:
            marker.restack()
        self._markers.add(marker)
        if flash:
            marker._start_flash()
        if timeout is not None:
            marker._cancel_timeout = self.call_later(timeout, marker.close)
        return marker

    def _mark_spec(self, text, style, radius, fill, line_width, max_width,
                   explicit_width):
        """Everything the mark's view needs, resolved once.

        Wrapping happens here because it needs a width, and a width is
        exactly what a mark sized to its text does not have - unless the
        caller says `max_width`, which is what opting into wrapping means.
        An explicit `w` is a width too, so text wraps to that.
        """
        # The same resolution the ordinary text path uses: the prebuilt base
        # faces for style.font=None, the per-Style face otherwise. Reaching
        # for _ui_font directly gets NSNull before open() has built one.
        if style.font is None:
            weight = (TextAttribute.BOLD
                      if style.attr & TextAttribute.BOLD
                      else TextAttribute.NORMAL)
            ns_font = self._fonts[weight]
        else:
            ns_font = self._resolve_style_font(style)
        attrs = {
            NSFontAttributeName: ns_font,
            NSForegroundColorAttributeName: _ns_color(
                style.fg if style.fg is not None else (255, 255, 255)),
        }
        measure = lambda t: float(_attr_string(t, attrs).size().width)
        limit = explicit_width if explicit_width is not None else max_width
        lines = self._mark_lines(text, measure, limit)
        line_height = float(_attr_string("Ag", attrs).size().height) if lines else 0.0
        return {
            "text": text,
            "max_width": max_width,
            "wrapped_to": limit,
            "lines": lines,
            "attrs": attrs,
            "measure": measure,
            "line_height": line_height,
            "radius": 0.0 if radius is None else float(radius),
            "fill": bool(fill),
            "line_width": float(line_width),
            "fg": _ns_color(style.fg) if style.fg is not None else None,
            "bg": _ns_color(style.bg) if style.bg is not None else None,
        }

    def _rewrap(self, spec, width) -> None:
        """Re-flow the text to `width`, when that is a different width."""
        _screen_mark.rewrap(spec, width)

    @staticmethod
    def _mark_lines(text, measure, limit):
        return _screen_mark.lines(text, measure, limit)

    def _mark_size(self, spec, w, h):
        """The mark's size: what was asked for, or what the text needs."""
        return _screen_mark.size(spec, w, h)

    PLATFORM_NAME = "macos"

    def create_window(self, width: int, height: int, title: str = "",
                      style: WindowStyle | None = None, *,
                      platform_options=None, start_hidden: bool = False) -> MacWindowHandle:
        """A real secondary NSWindow sharing this backend's base unit and
        fonts. Bind a Panel with Panel(backend, window=handle)."""
        self._assert_ui_thread("create_window")
        self._own_platform_options(platform_options, ())  # takes none yet
        if self._view is None:
            raise RuntimeError("open() the backend before create_window()")

        ws = style if style is not None else WindowStyle()
        w_px = width * self._base_w
        h_px = height * self._base_h
        if ws.frameless:
            mask = NSWindowStyleMaskBorderless
        else:
            mask = (NSWindowStyleMaskTitled
                    | NSWindowStyleMaskClosable
                    | NSWindowStyleMaskMiniaturizable)
            if ws.resizable:
                mask |= NSWindowStyleMaskResizable
        # A keyboard-taking non-activating window has to be an NSPanel: the
        # style mask that gives "key without activating the app" is defined
        # only for panels, and a borderless NSWindow cannot become key at all.
        # Utility+Titled goes with it because a *borderless* panel still
        # cannot become key - the mask needs a titled panel to work, and a
        # utility panel's slim title bar is the closest thing to none.
        # "keyboard" takes key status; "mouse" only lets clicks through.
        # Both are the same NSPanel; anything else (including an unrecognized
        # value) is the plain non-activating window.
        overlay = ws.overlay_input if not ws.activates else "none"
        panel = overlay in ("mouse", "keyboard")
        if panel:
            mask = (NSWindowStyleMaskTitled
                    | NSWindowStyleMaskUtilityWindow
                    | NSWindowStyleMaskNonactivatingPanel)
            if ws.resizable:
                mask |= NSWindowStyleMaskResizable
            if ws.frameless:
                # The titled mask is forced by the panel, not asked for, so
                # `frameless` still has to mean "no chrome": full-size content
                # puts the content view under the title bar, and the two
                # settings below make that title bar invisible. It also puts
                # the content rect back to the frame rect, so the window
                # measures the same as a plain frameless one.
                mask |= NSWindowStyleMaskFullSizeContentView
            nswindow = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(160, 160, w_px, h_px), mask, NSBackingStoreBuffered,
                False
            )
            # Without this a utility panel hides itself whenever the owning
            # application is not active - which, for this window, is always.
            nswindow.setHidesOnDeactivate_(False)
            if ws.frameless:
                nswindow.setTitlebarAppearsTransparent_(True)
                nswindow.setTitleVisibility_(NSWindowTitleHidden)
            if overlay == "mouse":
                # Clicks reach the panel without it taking key status, so the
                # window the user was working in keeps its focus, its caret
                # and its selection.
                nswindow.setBecomesKeyOnlyIfNeeded_(True)
        else:
            nswindow = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(160, 160, w_px, h_px), mask, NSBackingStoreBuffered,
                False
            )
        nswindow.setTitle_(title)
        if not ws.movable:
            # The user cannot drag it; the app still can, through move_to_px /
            # set_frame_px. For a window that draws its own chrome this is the
            # difference between one gesture and two: `frameless` hides the
            # title bar the panel mask forces, and AppKit keeps dragging the
            # window by it regardless of whether anything is drawn there.
            nswindow.setMovable_(False)
        if ws.frameless:
            # AppKit animates some windows, panels among them, as they come and
            # go. A frameless one is the app's to animate (set_opacity).
            nswindow.setAnimationBehavior_(NSWindowAnimationBehaviorNone)
        # Said either way: AppKit makes a utility panel float from the start, so
        # one that is not to be topmost has to be brought down.
        nswindow.setLevel_(NSFloatingWindowLevel if ws.topmost else NSNormalWindowLevel)
        # AppKit's default releases a closed window while the Python handle
        # still references it; lifetime stays with the handle instead.
        nswindow.setReleasedWhenClosed_(False)

        view = _PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, w_px, h_px))
        view.backend = self
        view.marked_text = ""
        view.marked_range = NSMakeRange(NSNotFound, 0)
        view.selected_range = NSMakeRange(0, 0)
        view._input_context = NSTextInputContext.alloc().initWithClient_(view)
        nswindow.setContentView_(view)
        nswindow.setAcceptsMouseMovedEvents_(True)
        nswindow.makeFirstResponder_(view)

        delegate = _PuiKitSecondaryWindowDelegate.alloc().init()
        handle = MacWindowHandle(self, nswindow, view, delegate, ws)
        view.pk_window = handle
        delegate.handle = handle
        nswindow.setDelegate_(delegate)

        if start_hidden:
            pass  # AppKit has it off the screen until it is ordered in
        elif ws.activates:
            nswindow.makeKeyAndOrderFront_(None)
        elif overlay == "keyboard":
            # Key, but the application is never activated: the style mask is
            # what makes those two separable.
            nswindow.makeKeyAndOrderFront_(None)
            # That orders it only among the windows of an application that is
            # not active: one that is not topmost came up with the keys behind
            # the active application's window.
            nswindow.orderFrontRegardless()
        else:
            nswindow.orderFrontRegardless()

        self._secondary_windows.append(handle)
        return handle

    def close(self) -> None:
        # Marks before windows: they are floating windows of their own, and a
        # backend that stopped without closing them would leave rectangles
        # painted over the user's screen with nothing left to remove them.
        for marker in list(self._markers):
            marker.close()
        for handle in list(self._secondary_windows):
            handle.close()
        if self._image_loader is not None:
            self._image_loader.close()
            self._image_loader = None
        if self._anim_timer is not None:
            self._anim_timer.invalidate()
            self._anim_timer = None
        self._anim_timer_interval = None
        self._animations.clear()
        self._tick_callbacks.clear()
        self._crt_roll = None
        self._background = None
        self._foreground = None
        self._fg_motion.running = False
        if self._window is not None:
            self._window.setDelegate_(None)
            self._window.orderOut_(None)
            # Cut the view's and the delegate's way back to this backend before
            # forgetting them. AppKit still holds the view, and the next turn of
            # the run loop can call into it (the pending display of the window
            # just shown, among others); with its backend still set it went on
            # into a backend whose window and view are gone, and the process
            # died of SIGTRAP inside CFRunLoopRun / NSApp.run - which is also
            # what an app reopening a backend runs into (#195). Each callback
            # already stops at `backend is None`; the secondary windows' close
            # (_let_go) does the same.
            if self._view is not None:
                self._view.backend = None
                self._view._pk_tree = None
            if self._delegate is not None:
                self._delegate.backend = None
            self._window = None
            self._view = None
            self._delegate = None
            self._front_widgets_main, self._back_widgets_main = {}, {}
            self._shown_panel_main = None

    def _base_size_pt(self) -> float:
        """Point size an unsized font inherits — the base font's size, the same
        size the base grid unit is derived from."""
        return float(self._base_font.size) if self._base_font.size is not None else 14.0

    def resolve_font(self, font: Font, bold: bool = False, italic: bool = False) -> Any:
        """Turn a Font descriptor into a native NSFont. Shared by the base font
        and per-Style widget fonts, so both name fonts the same way.

        ``family`` is honored if installed. With no family, the request falls
        back to the backend's configured **default face** for its role: the base
        (mono/grid) font for a ``monospace`` request, the ``ui_font`` for a
        proportional one — so widgets share one configurable pair of fonts
        instead of each hardcoding the OS system face. When that default itself
        names no family, it drops to the bundled Noto pair (metrics-matched, so
        text does not clip — the same default the Windows backend uses), or to
        the OS system monospaced / UI font if the bundled files are unavailable
        (the base grid font must stay fixed-advance to tile the grid).
        ``bold``/``italic`` force those traits on top of the descriptor.

        A font that names no size inherits the **base font's** size — the same
        size the base grid unit is derived from — so an unsized ``Font()`` (the
        markdown body, a default label) scales with ``base_font`` / --font-size
        instead of pinning to a constant."""
        size = float(font.size) if font.size is not None else self._base_size_pt()
        want_bold = bold or font.bold
        weight = NSFontWeightBold if want_bold else NSFontWeightRegular
        family = font.family
        if family is None:
            default = self._base_font if font.monospace else self._ui_font
            family = default.family if default is not None else None
        # A default that still names no family drops to the bundled Noto pair
        # (metrics-matched, so text does not clip) — the same default the Windows
        # backend uses — or to the OS system fonts below if the bundled files are
        # unavailable.
        if family is None and _ensure_bundled_fonts():
            family = _BUNDLED_MONO if font.monospace else _BUNDLED_UI
        ns = None
        if family:
            ns = NSFont.fontWithName_size_(family, size)
        if ns is None:
            if font.monospace:
                ns = (
                    NSFont.monospacedSystemFontOfSize_weight_(size, weight)
                    or NSFont.fontWithName_size_("Menlo", size)
                )
            else:
                ns = NSFont.systemFontOfSize_weight_(size, weight)
        # Apply traits a named family does not already encode. Bold and italic
        # are applied separately (not as one combined mask): a family may have a
        # bold face but no bold-italic member — asking for both at once can drop
        # the bold, so bold is applied first and kept, then italic is layered on.
        want_italic = italic or font.italic
        mgr = NSFontManager.sharedFontManager()
        if want_bold:
            ns = mgr.convertFont_toHaveTrait_(ns, NSBoldFontMask) or ns
        if want_italic:
            slanted = mgr.convertFont_toHaveTrait_(ns, NSItalicFontMask)
            if slanted is not None and (mgr.traitsOfFont_(slanted) & NSItalicFontMask):
                ns = slanted  # a real italic member
            else:
                # No real italic (the bundled Noto faces ship upright + bold
                # only) — synthesize an oblique so italic prose is still slanted,
                # keeping any bold already applied above.
                ns = _oblique(ns)
        # Prepend the bundled Noto CJK JP face to the fallback cascade (a no-op
        # when the CJK files are absent), so Japanese in this font renders and
        # measures in the embedded face instead of the OS's (Hiragino). Applied
        # last, after all trait conversions, so nothing strips the cascade.
        ns = _with_cjk_cascade(ns, size, font.monospace)
        return ns

    def _init_fonts(self) -> None:
        # Build the base font from its Font descriptor, then DERIVE the base
        # unit from its glyph box (base font -> base unit). The base font is
        # monospaced, so its advance and line height are canonical.
        self._measure_memo.clear()   # widths are in the base unit derived below
        self._grid_plan_cache.clear()  # planned against the grid advance below
        self._measure_epoch += 1  # and the Panels' default-style memos (DrawContext.measure_text)
        regular = self.resolve_font(self._base_font)
        bold = self.resolve_font(self._base_font, bold=True)
        self._fonts = {TextAttribute.NORMAL: regular, TextAttribute.BOLD: bold}
        advance = _attr_string("M", {NSFontAttributeName: regular}).size().width
        self._base_w = math.ceil(advance)
        # One line box for the two default faces (docs/font_system.md §3.1): the
        # unit is as tall as the taller ascent over the deeper descent, and every
        # default-face run puts its baseline on one line. The whole-pixel round-up
        # goes above that line, where a pinned line height puts it (see
        # _default_para), so a metrics-matched pair (the bundled Noto) draws
        # exactly as the mono face alone did.
        ui = self.resolve_font(Font())
        descent = max(-regular.descender(), -ui.descender())
        self._base_h = math.ceil(max(regular.ascender() + regular.leading(),
                                     ui.ascender() + ui.leading()) + descent)
        self._line_ascent = self._base_h - descent
        # Natural advance of the monospaced base font, before the base unit was
        # rounded up. A constant kern of (base_w - grid_advance) added after each
        # glyph makes a run advance exactly one base unit per glyph, so a whole
        # run can be drawn in a single call yet still land on the grid columns
        # (see _render_text).
        self._grid_advance = advance
        # Pre-bridge the kern as ONE NSNumber, reused for every text run. The
        # kern goes into the id-typed NSKernAttributeName slot, so PyObjC has to
        # wrap the Python number in an ObjC object; a *fresh* Python float per
        # call (e.g. recomputing base_w - grid_advance inline) makes a new
        # wrapper each time that is then retained for the process lifetime — a
        # ~16 byte-per-text-run leak that, across redraws, grew RSS without
        # bound (verified in isolation). One shared NSNumber bridges once.
        self._grid_kern = NSNumber.numberWithDouble_(self._base_w - advance)
        # Pin the line box to the base unit so drawAtPoint places the baseline
        # deterministically. The text engine's default line height for a font
        # varies by launch/link context: a bundled .app resolves Noto's oversized
        # usWin vertical metrics (a ~30pt box for an 18pt font) where a terminal
        # run uses the ~24pt typographic box, which drops the baseline and spills
        # descenders past the cell. A fixed line height keeps every row on the
        # grid regardless of context.
        # Per-line-height paragraph styles, cached so a redraw does not
        # allocate: the grid path and the default faces pin to the shared line
        # (_default_para), a face of its own to its own typographic box
        # (_line_height_para).
        self._flow_para_cache: dict[float, Any] = {}

    def _default_para(self, ns_font: Any) -> Any:
        """The paragraph style for a default face (docs/font_system.md §3.1):
        drawAtPoint puts the baseline a pinned line height minus the face's
        descent below the origin (the pinned height's slack goes above the
        glyphs), so pinning to the shared ascent plus this face's own descent
        puts every default face's baseline on the same line."""
        return self._pinned_para(self._line_ascent - ns_font.descender())

    def _line_height_para(self, ns_font: Any) -> Any:
        """A paragraph style pinning the line box to ``ns_font``'s typographic
        height (ascent + descent + leading), so drawAtPoint places the baseline
        the same way regardless of the launch context's default line-height
        metric — see _init_fonts for why that default is unreliable for Noto."""
        return self._pinned_para(
            math.ceil(ns_font.ascender() - ns_font.descender() + ns_font.leading()))

    def _pinned_para(self, lh: float) -> Any:
        para = self._flow_para_cache.get(lh)
        if para is None:
            para = NSMutableParagraphStyle.alloc().init()
            para.setMinimumLineHeight_(float(lh))
            para.setMaximumLineHeight_(float(lh))
            self._flow_para_cache[lh] = para
        return para

    def _resolve_style_font(self, style: Style) -> Any:
        """The NSFont for a Style carrying a per-widget font, cached by request.
        Attribute bold/italic compose with the font's own weight/slant (the
        stronger wins; either italic source makes it italic — see §5)."""
        font = style.font
        attr = int(style.attr)
        bold = bool(attr & _BOLD)
        italic = bool(attr & _ITALIC)
        key = (font, bold, italic)
        ns = self._style_fonts.get(key)
        if ns is None:
            ns = self.resolve_font(font, bold=bold, italic=italic)
            self._style_fonts[key] = ns
        return ns

    def _grid_plan(self, ns_font: Any, text: str) -> "tuple[int, list[tuple[bool, str, int, int]]]":
        """How ``text`` lays out on the grid in ``ns_font``: its width in
        columns, and its pieces in order as ``(batched, text, column, width)``
        - a batched segment drawn as one kerned string, or a glyph placed alone
        (see _grid_batchable). Splitting a run into glyphs and testing each one
        is pure Python per character, and the same rows are drawn frame after
        frame (a terminal's screen, a file list), so the plan is kept per
        (face, text) until the fonts change; cleared wholesale past
        _ATTR_CACHE_MAX, as the attributed strings are."""
        key = (id(ns_font), text)
        cached = self._grid_plan_cache.get(key)
        if cached is not None:
            return cached
        runs = _glyph_runs(text)
        widths = [max(1, display_width(glyph)) for glyph in runs]
        on_grid = self._grid_batchable(ns_font, runs, widths)
        plan: list[tuple[bool, str, int, int]] = []
        col = i = 0
        n = len(runs)
        while i < n:
            if on_grid[i]:
                j = i
                while j < n and on_grid[j]:
                    j += 1
                plan.append((True, "".join(runs[i:j]), col, j - i))
                col += j - i
                i = j
            else:
                plan.append((False, runs[i], col, widths[i]))
                col += widths[i]
                i += 1
        result = (col, plan)
        if len(self._grid_plan_cache) >= _ATTR_CACHE_MAX:
            self._grid_plan_cache.clear()
        self._grid_plan_cache[key] = result
        return result

    def _grid_batchable(self, ns_font: Any, runs: list[str], widths: list[int]) -> list[bool]:
        """Per glyph run, whether the grid path may fold it into a **batched**
        kerned draw rather than placing it alone at its column.

        The constant kern (`_grid_kern`) turns the base face's own advance into
        exactly one base unit, so a whole run of base-face glyphs can be drawn
        as one string and still land on the columns. It corrects one advance,
        though — the base face's. A glyph the face draws at any *other* advance
        slides every glyph after it in the same batched string off the grid, so
        such a glyph is excluded here and drawn solo (see `_render_text`).

        Two ways a single-column glyph earns exclusion, both ordinary in real
        text:

        - the base face **lacks** it, so Core Text's cascade supplies it at the
          fallback's advance — U+2661 HEART and U+2605 STAR come from Noto CJK
          at 12.0 against a 7.2 grid, halfwidth katakana at 6.0;
        - the base face **has** it, at a non-column advance — U+25B6 BLACK
          RIGHT-POINTING TRIANGLE is double-advance (14.4) in Noto Sans Mono.

        Neither is East Asian Wide, so `display_width` calls both one column and
        only the face knows better: hence measuring, where a coverage test would
        catch the first kind and miss the second. Wide glyphs are excluded
        outright — they already take their 2-cell slot alone.

        Measured once per (face, glyph) and memoized. The emboldening
        `_with_cjk_faux_bold` applies never moves an advance (docs/font_system.md
        §9.1), so the plain face is the right thing to measure.
        """
        # This runs per glyph of every grid run drawn, so the memo is read
        # inline here (one dict lookup, no key tuple) and _glyph_metrics is
        # entered only to fill a miss.
        cache = self._glyph_metric_cache.setdefault(id(ns_font), {})
        grid_advance = self._grid_advance
        out: list[bool] = []
        for glyph, w in zip(runs, widths):
            if w != 1:
                out.append(False)  # a wide glyph takes its 2-cell slot alone
                continue
            m = cache.get(glyph) or self._glyph_metrics(ns_font, glyph)
            out.append(abs(m[0] - grid_advance) < 0.01)
        return out

    def _glyph_metrics(self, ns_font: Any, glyph: str) -> tuple[float, float, float]:
        """``(advance, ink_x, ink_width)`` of one glyph run in ``ns_font``, in
        points, with ``ink_x`` measured from the run's draw origin.

        The *advance* is the layout box the text engine reserves; the *ink* is
        where the glyph's outline actually lands inside it. The grid path needs
        both and they routinely disagree — U+25B6 ▶ has a double-wide advance
        carrying narrow ink, U+2661 ♡ the reverse — so a cell's fit cannot be
        judged from either one alone.

        Memoized per (face, glyph): a cascade lookup plus a CoreText line build
        is far too costly per frame, and the answer depends on nothing else.
        """
        cache = self._glyph_metric_cache.setdefault(id(ns_font), {})
        m = cache.get(glyph)
        if m is None:
            attr = _attr_string(glyph, {NSFontAttributeName: ns_font})
            advance = attr.size().width
            ink_x, ink_w = 0.0, advance
            if _HAS_CORETEXT:
                box = CoreText.CTLineGetImageBounds(
                    CoreText.CTLineCreateWithAttributedString(attr), None)
                ink_x, ink_w = box.origin.x, box.size.width
            m = (advance, ink_x, ink_w)
            cache[glyph] = m
        return m

    def _solo_fit(self, ns_font: Any, glyph: str, slot: float) -> tuple[float, float] | None:
        """Horizontal ``(scale, translate)`` seating a solo glyph's ink inside
        the ``slot``-point-wide cell it is drawn in, or None when it already
        sits inside and should be left exactly as the face designed it.

        A glyph excluded from a batched run (`_grid_batchable`) is placed alone
        at its column, which fixes the *columns* but not the glyph: it was drawn
        for a wider box than the grid gives it, so its ink can cross into the
        neighbouring cell. U+2661 ♡ is the visible case — Noto CJK draws it
        10.2pt wide where the grid column is 8.

        The correction is deliberately the smallest one that works, because a
        glyph's position inside its box is usually **designed** and must not be
        second-guessed: ideographic punctuation (U+3002 。) hugs the left of its
        em on purpose, and a CJK ideograph's slack inside a two-column slot is
        the face's own side bearing. So a glyph whose ink already fits is
        returned untouched; one that overflows is nudged the minimum distance
        back inside; and only ink genuinely *wider* than the cell is scaled
        down, horizontally, leaving the baseline and every vertical metric
        alone.
        """
        _, ink_x, ink_w = self._glyph_metrics(ns_font, glyph)
        if ink_w <= 0.0:
            return None  # a space or other blank: nothing to seat
        scale = slot / ink_w if ink_w > slot else 1.0
        left = scale * ink_x
        shift = 0.0
        if left + scale * ink_w > slot:
            shift = slot - (left + scale * ink_w)   # overhangs right: pull it in
        if left + shift < 0.0:
            shift = -left                           # overhangs left: push it in
        if scale == 1.0 and abs(shift) < 0.01:
            return None
        return (scale, shift)

    def _cached_attr_string(self, key: tuple, text: str, attrs, cjk_bold: bool = False) -> Any:
        """An NSAttributedString for (text, style ``key``), reused across frames.
        ``attrs`` is the attribute dictionary, or a callable returning it, so a
        caller whose dictionary is costly to build (the flow path: colours,
        paragraph style) builds it only on a miss (#204). See _attr_string for
        the leak this prevents and _ATTR_CACHE_MAX for the bound.

        ``cjk_bold`` emboldens the run's Japanese in place (see
        _with_cjk_faux_bold). It is folded into the cached object rather than
        applied per draw, so the synthesis costs one mutable copy per distinct
        (text, style) instead of one per frame."""
        return self._cached_run(key, text, attrs, cjk_bold)[0]

    def _cached_run(self, key: tuple, text: str, attrs, cjk_bold: bool = False) -> tuple:
        """``(attributed string, CTLine or None, baseline)`` for (text, style
        ``key``), built on a miss and kept like the attributed string alone
        used to be (_cached_attr_string). Draw it with _draw_run."""
        run = self._attr_cache.get(key)
        if run is None:
            if callable(attrs):
                attrs = attrs()
            s = _attr_string(text, attrs)
            if cjk_bold:
                s = _with_cjk_faux_bold(s, text)
            run = (s, *_shaped_line(s, attrs))
            if len(self._attr_cache) >= _ATTR_CACHE_MAX:
                self._attr_cache.clear()
            self._attr_cache[key] = run
        return run

    def _draw_run(self, run: tuple, origin: Any) -> None:
        """Draw a run from _cached_run at ``origin``, the top-left of its line
        box: from its kept CTLine when it has one, else through AppKit. A
        context that is not flipped (an offscreen bitmap a test draws into)
        goes through AppKit too, so _shaped_line's baseline rule only has to
        hold for the view's own orientation.

        The whole text matrix - the flip and the position - is set on every
        draw, in one call: -drawAtPoint: leaves a matrix of its own behind, so
        nothing set before can be trusted."""
        ns_text, line, baseline = run
        if line is not None:
            ctx = NSGraphicsContext.currentContext()
            target = self._ct_target
            if target is None or target[0] is not ctx:
                flipped = ctx is not None and ctx.isFlipped()
                target = self._ct_target = (ctx, ctx.CGContext() if flipped else None)
            cg = target[1]
            if cg is not None:
                CoreText.CGContextSetTextMatrix(
                    cg, (1.0, 0.0, 0.0, -1.0, origin.x, origin.y + baseline))
                CoreText.CTLineDraw(line, cg)
                return
        ns_text.drawAtPoint_(origin)

    def _wants_cjk_faux_bold(self, bold: bool) -> bool:
        """Whether a bold run drawn in ``ns_font`` needs its Japanese emboldened
        by hand. Only when the bundled Regular-only CJK cascade is the thing
        supplying those glyphs: without it ``_with_cjk_cascade`` is a no-op and
        Core Text's own default cascade resolves Japanese against the *traits*
        of the requested font, picking a real bold system face (Hiragino W6) on
        its own — synthesizing there would double-embolden it."""
        return bool(bold) and _ensure_cjk_fonts()

    def measure_text(self, text: str, style: Style = DEFAULT_STYLE) -> float:
        """Displayed width of ``text`` in base units — see _measure_text_uncached.
        A frame measures the same strings in the same few styles many times (a
        file list elides every name), so the answer is kept by (text, style).
        A line break counts as a space, as draw_text draws it (#217)."""
        text = _one_line(text)
        key = (text, style)
        width = self._measure_memo.get(key)
        if width is None:
            width = self._measure_text_uncached(text, style)
            if len(self._measure_memo) >= _MEASURE_MEMO_MAX:
                self._measure_memo.clear()
            self._measure_memo[key] = width
        return width

    def _measure_text_uncached(self, text: str, style: Style = DEFAULT_STYLE) -> float:
        """Displayed width in base units. A grid font (an unsized, unnamed
        monospace face) tiles the grid one column per glyph; a real per-Style
        font is measured natively and divided by the base unit width, so the
        result stays in base units.

        font=None is NOT a grid font here, mirroring measure_line_height:
        Panel's _resolve() draws it as the proportional UI font, so it must be
        measured as that font too — measuring it by columns over-sized every
        content-sized default-font label to its monospace width, leaving dead
        space between the drawn text and the next widget. Only an explicit
        unsized/unnamed monospace request measures by columns."""
        font = style.font if style.font is not None else Font()
        if _is_grid_font(font):
            return float(display_width(text))
        if style.font is None:
            style = Style(attr=style.attr, font=font)
        ns_font = self._resolve_style_font(style)
        key = (text, id(ns_font))
        width = self._width_cache.get(key)
        if width is None:
            width = _attr_string(text, {NSFontAttributeName: ns_font}).size().width
            if len(self._width_cache) >= _ATTR_CACHE_MAX:
                self._width_cache.clear()
            self._width_cache[key] = width
        return width / self._base_w if self._base_w else float(len(text))

    def measure_line_height(self, style: Style = DEFAULT_STYLE) -> float:
        """Row pitch in base units. A grid font is exactly one base unit (that
        is how the unit was derived in _init_fonts); a real per-Style font
        reports its own line height, rounded up to whole pixels so successive
        rows land on the device-pixel grid, then expressed in base units.

        font=None is NOT a grid font here: Panel's _resolve() draws it as the
        proportional UI font (_DEFAULT_UI_FONT), so it is measured as that font
        too — measuring it as one mono row under-sizes a content-sized
        default-font container and its clip trims the taller UI font's
        descenders. Only an explicit unsized/unnamed monospace request stays a
        true grid row."""
        if not self._base_h:
            return 1.0
        font = style.font if style.font is not None else Font()
        # Both default faces share the one line box the unit was built from.
        if _is_grid_font(font) or default_face(font):
            return 1.0
        ns_font = self._resolve_style_font(Style(attr=style.attr, font=font))
        line_px = ns_font.ascender() - ns_font.descender() + ns_font.leading()
        return math.ceil(line_px) / self._base_h

    def measure_font_size(self, style: Style = DEFAULT_STYLE) -> float:
        """Resolved point size in points. A Style that names no size folds to the
        base grid font, so its size is the base font's — the size a relative
        heading scales off of (docs/font_system.md §7)."""
        font = style.font
        if font is None or font.size is None:
            return self._base_size_pt()
        return float(font.size)

    def font_metrics(self, style: Style = DEFAULT_STYLE) -> FontMetrics:
        if not self._base_h:
            return FontMetrics(ascent=1.0, descent=0.0)
        # font=None is drawn as the UI font (see measure_line_height); measure
        # that. NSFont's descender is negative (below the baseline), so negate
        # it. ascent + descent matches measure_line_height's line box, split at
        # the baseline for mixed-font alignment (draw_text_baseline).
        font = style.font if style.font is not None else Font()
        if default_face(font):
            # The shared line box (§3.1): draw_text_baseline then agrees with
            # draw_text for either default face.
            ascent = self._line_ascent / self._base_h
            return FontMetrics(ascent=ascent, descent=1.0 - ascent)
        ns_font = self._resolve_style_font(Style(attr=style.attr, font=font))
        ascent_px = ns_font.ascender() + ns_font.leading()
        descent_px = -ns_font.descender()
        return FontMetrics(ascent=ascent_px / self._base_h, descent=descent_px / self._base_h)

    # --- geometry ----------------------------------------------------------

    # --- multi-window routing ------------------------------------------------

    @property
    def _front(self) -> list:
        return self._active_win.front if self._active_win else self._front_main

    @_front.setter
    def _front(self, value: list) -> None:
        if self._active_win:
            self._active_win.front = value
        else:
            self._front_main = value

    @property
    def _back(self) -> list:
        return self._active_win.back if self._active_win else self._back_main

    @_back.setter
    def _back(self, value: list) -> None:
        if self._active_win:
            self._active_win.back = value
        else:
            self._back_main = value

    @property
    def _front_widgets(self) -> dict[int, Any]:
        return self._active_win.front_widgets if self._active_win else self._front_widgets_main

    @property
    def _back_widgets(self) -> dict[int, Any]:
        return self._active_win.back_widgets if self._active_win else self._back_widgets_main

    @property
    def _shown_panel(self) -> Any:
        return self._active_win.shown_panel if self._active_win else self._shown_panel_main

    def _note_panel(self, panel: Any) -> None:
        if self._active_win:
            self._active_win.shown_panel = weakref.ref(panel)
        else:
            self._shown_panel_main = weakref.ref(panel)

    def _swap_widgets(self) -> None:
        if self._active_win:
            win = self._active_win
            win.front_widgets, win.back_widgets = win.back_widgets, {}
        else:
            self._front_widgets_main, self._back_widgets_main = self._back_widgets_main, {}
        self._frames_presented += 1

    def _target_view(self):
        return self._active_win.view if self._active_win else self._view

    @contextmanager
    def _window_scope(self, window):
        previous = self._active_win
        self._active_win = window
        try:
            yield
        finally:
            self._active_win = previous

    @property
    def size(self) -> tuple[int, int]:
        view = self._target_view()
        if view is None:
            return self._initial_size
        bounds = view.bounds()
        return (int(bounds.size.width // self._base_w), int(bounds.size.height // self._base_h))

    @property
    def size_units(self) -> tuple[float, float]:
        view = self._target_view()
        if view is None:
            return (float(self._initial_size[0]), float(self._initial_size[1]))
        bounds = view.bounds()
        return (bounds.size.width / self._base_w, bounds.size.height / self._base_h)

    @property
    def base_size(self) -> tuple[int, int]:
        return (int(self._base_w), int(self._base_h))

    # --- drawing (display list, base-unit coordinates) ----------------------------

    def clear(self) -> None:
        self._back = []

    def draw_text(self, x: int, y: int, text: str, style: Style = DEFAULT_STYLE) -> None:
        # One line: a break would make drawAtPoint start a second (#217).
        self._back.append(("text", x, y, _one_line(text), style))

    def draw_block(self, block: Any, x: float, y: float) -> None:
        """A recorded block (DrawContext.draw_block): the display-list commands
        its calls make, made once with the block at the origin (so they are
        exactly what those calls put on the list, flow text joined and all),
        then put on the list moved to (x, y) in one pass."""
        cmds = block.backend_data.get("mac")
        if cmds is None:
            cmds = block.backend_data["mac"] = _block_commands(self, block)
        self._back.extend([_moved_command(c, x, y) for c in cmds])

    def draw_box(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("box", x, y, w, h, style, hints or {}))

    def fill_rect(self, x: float, y: float, w: float, h: float, style: Style = DEFAULT_STYLE,
                  *, opacity: float | None = None) -> None:
        # The floor rides along only when named, so a plain fill keeps its shape.
        self._back.append(("fill", x, y, w, h, style) if opacity is None
                          else ("fill", x, y, w, h, style, opacity))

    def draw_round_rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        radius: float | None,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("round_rect", x, y, w, h, radius, style, hints or {}))

    def draw_check(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("check", x, y, w, h, style))

    def draw_chevron(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        expanded: bool,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("chevron", x, y, w, h, expanded, style))

    def draw_polyline(self, x: float, y: float, points: Any, style: Style = DEFAULT_STYLE,
                      width: float = 1.0) -> None:
        self._back.append(("polyline", x, y, points, style, width))

    def dim_rect(
        self, x: int, y: int, w: int, h: int, scrim: Any = None, per_cell: bool = False,
        fade: bool = False,
    ) -> None:
        # Compositing backend: the dim is a real translucent overlay, correct on
        # any theme, so the whole-cell ``scrim``/``per_cell``/``fade`` hints are
        # ignored.
        self._back.append(("dim", x, y, w, h))

    def draw_shadow(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        radius: float | None = None,
        corners: tuple[str, ...] | None = None,
        bg: tuple[int, ...] | None = None,
    ) -> None:
        self._back.append(("shadow", x, y, w, h, radius, corners, bg))

    def begin_group(self, key: Any, rect: Any = None, opaque: bool = False) -> None:
        self._back.append(("group_begin", id(key), rect, opaque))
        self._back_widgets[id(key)] = key

    def end_group(self, key: Any) -> None:
        self._back.append(("group_end", id(key)))

    def push_clip(self, x: float, y: float, w: float, h: float) -> None:
        self._back.append(("clip_push", x, y, w, h))

    def pop_clip(self) -> None:
        self._back.append(("clip_pop",))

    # --- animation -------------------------------------------------------------

    def animate(self, widget: Any, hints: dict[str, Any] | None = None) -> None:
        hints = hints or {}
        self._animations[id(widget)] = Animation(
            kind=hints.get("transition", "fade"),
            duration=hints.get("duration_ms", 200) / 1000.0,
            start=time.monotonic(),
            hints=hints,
        )
        self._ensure_animation_timer()

    def request_animation_ticks(self, callback) -> None:
        if callback not in self._tick_callbacks:
            self._tick_callbacks.append(callback)
        self._ensure_animation_timer()

    def input_pending(self) -> bool:
        """A key, mouse button or wheel event waits in the application's
        queue, not yet dispatched - Panel.render skips a frame the next event
        would replace. Looked at without removing it, in a run-loop mode of
        its own: in the default mode the look could run a timer or a
        callAfter callback in the middle of the frame. Pointer moves are left
        out, so a moving mouse does not starve the frame."""
        if NSApp is None or self._view is None:
            return False
        try:
            event = NSApp.nextEventMatchingMask_untilDate_inMode_dequeue_(
                _INPUT_EVENT_MASK, None, _INPUT_PEEK_MODE, False)
        except Exception:   # noqa: BLE001 - never let a peek break a frame
            return False
        return event is not None

    def call_on_main_thread(self, callback) -> None:
        # callAfter posts via performSelectorOnMainThread, which signals a run-loop
        # source and wakes a loop blocked in nextEventMatchingMask; the callback
        # then runs on the main (UI) thread. This is what lets an app be fully
        # event-driven — a worker enqueues, wakes the UI thread to drain, and no
        # idle polling timer is needed.
        AppHelper.callAfter(callback)

    #: Frame-timer rates. A live animation wants smooth 60fps; a permanent tick
    #: callback with no animation (e.g. XeFM's idle filesystem-monitoring pump)
    #: only polls queues, so it runs far slower — 10Hz keeps reload/loading
    #: latency imperceptible while cutting idle CPU wakeups 6x, letting macOS
    #: coalesce timers and nap.
    _ANIM_INTERVAL = 1 / 60.0
    _IDLE_TICK_INTERVAL = 1 / 10.0

    def _ensure_animation_timer(self) -> None:
        """(Re)create the frame timer at the rate the current work needs: 60fps
        while any animation is live, the slow idle-poll rate when only permanent
        tick callbacks remain. Recreates the NSTimer only when the required rate
        actually changes, so steady state costs nothing."""
        if not self._animations and not self._tick_callbacks:
            return
        # A live widget animation, an in-flight roll sweep, OR a continuously
        # animating background wants smooth 60fps; otherwise the slow idle-poll
        # rate (a roll only waiting to fire, a bare filesystem pump, or a *static*
        # wallpaper needs nothing faster).
        # Both animated background kinds count. A shader is easy to forget here
        # because it does not repaint the UI — but the tick is now the *only* thing
        # advancing it, so leaving it out drops it to the idle rate and it animates
        # at 10fps.
        # A SceneView that animates likewise: its tick re-renders, but at the idle
        # rate it would draw 10 frames a second (smooth only while pointer moves
        # brought renders of their own).
        fast = (bool(self._animations) or self._bg_running or self._fg_motion.running
                or self._scene_views_animating())
        interval = self._ANIM_INTERVAL if fast else self._IDLE_TICK_INTERVAL
        if self._anim_timer is not None and self._anim_timer_interval == interval:
            return
        if self._anim_timer is not None:
            self._anim_timer.invalidate()
        self._anim_timer_interval = interval
        self._anim_timer = NSTimer.timerWithTimeInterval_repeats_block_(
            interval, True, self._on_animation_tick
        )
        # Added in the *common* modes, not the default mode a scheduledTimer gets:
        # a live window resize (and menu/scroll tracking) runs the loop in the
        # event-tracking mode, where a default-mode timer stops firing — which
        # froze the shader background for the whole drag and left the newly
        # exposed window area blank (issue: white band while resizing).
        NSRunLoop.currentRunLoop().addTimer_forMode_(self._anim_timer,
                                                     NSRunLoopCommonModes)

    def _on_animation_tick(self, timer) -> None:
        now = time.monotonic()
        finished = [anim for anim in self._animations.values() if anim.done(now)]
        self._animations = {
            key: anim for key, anim in self._animations.items() if not anim.done(now)
        }
        # Layout-level animations (Panel "size" transitions) re-render the
        # display list themselves; a callback returning False is done. Dispatch
        # is fault-isolated (_run_tick_callbacks): this runs as an NSTimer
        # selector, where an escaping exception is swallowed by PyObjC — a bare
        # comprehension left a raising callback registered to raise again every
        # frame, with everything after it skipped (xefm#333).
        self._tick_callbacks = _run_tick_callbacks(self._tick_callbacks)
        # Fire each finished transition's completion hook (a drawer slide-out pops
        # its layer here) BEFORE the redraw below, so the hook's re-render rebuilds
        # the display list without the popped layer — otherwise the now-untransformed
        # group would flash back at its rest position for one frame.
        for anim in finished:
            on_complete = anim.hints.get("on_complete")
            if on_complete is not None:
                on_complete()
        # Only repaint per-frame when something is actually animating. A permanent
        # tick callback (e.g. an idle filesystem-monitoring pump) keeps this timer
        # alive but must NOT drag the whole window through a 60fps re-rasterization
        # while nothing moves — such callbacks request their own redraw via
        # render()/present() when they genuinely change state. ``finished`` gets one
        # last frame so a just-completed animation lands at its rest position.
        if self._view is not None and (self._animations or finished):
            self._view.setNeedsDisplay_(True)
        if not self._animations and not self._tick_callbacks:
            # One last redraw at the final state has been requested above.
            timer.invalidate()
            self._anim_timer = None
            self._anim_timer_interval = None
        else:
            # Animations that just finished leave only the idle pump behind; drop
            # back to the slow rate so we stop waking at 60fps to poll empty
            # queues. No-op (same rate) in steady state.
            self._ensure_animation_timer()

    def call_later(self, delay_seconds: float, callback: Callable[[], None]) -> Callable[[], None]:
        """One-shot NSTimer on the main run loop — a real OS timer instead of
        the base class's animation-tick fallback, so a pending timer never
        drags the 60fps tick alive. UI-thread-only, enforced: scheduledTimer
        attaches to the CALLING thread's run loop, so a worker-thread call
        would otherwise silently never fire."""
        self._assert_ui_thread("call_later")
        callback = self._watch_callback(callback)

        def _fire(timer) -> None:
            callback()

        nstimer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            delay_seconds, False, _fire
        )

        def cancel() -> None:
            # NSTimer must also be invalidated on the thread that scheduled it.
            self._assert_ui_thread("cancel (from call_later)")
            nstimer.invalidate()

        return cancel

    def draw_scrollbar(
        self, x: int, y: int, h: int, pos: float, ratio: float,
        style: Style = DEFAULT_STYLE, orientation: str = "vertical",
        surface: tuple[int, int, int] | None = None,
    ) -> None:
        # ``surface`` is only meaningful to the character-grid half-block bar; the
        # vector render paints just the thin bar, so the row already shows the
        # surface around it. Accepted for signature parity, not recorded.
        self._back.append(("scrollbar", x, y, h, pos, ratio, style, orientation))

    def draw_icon(self, x: int, y: int, icon_name: str, style: Style = DEFAULT_STYLE) -> None:
        glyph = _ICON_GLYPHS.get(icon_name, "❓")
        self._back.append(("text", x, y, glyph, style))

    def draw_image(self, x: int, y: int, source: Any, hints: dict[str, Any] | None = None) -> None:
        self._back.append(("image", x, y, source, hints or {}))

    def draw_scene_view(self, x: float, y: float, w: float, h: float, view: Any) -> None:
        self._back.append(("scene_view", x, y, w, h, view))

    def present(self) -> None:
        old, self._front = self._front, self._back
        self._back = []
        self._swap_widgets()
        view = self._target_view()
        if view is not None and self._active_win is None:
            # The background's frame goes to the GPU before the UI is rasterized,
            # so the two overlap (_background_with_ui); the foreground's likewise.
            self._background_with_ui()
            self._foreground_with_ui()
            self._scene_views_with_ui()
        if view is not None:
            # A list the view shows already is not drawn again.
            if not self._frame_unchanged(old, self._front):
                view.setNeedsDisplay_(True)
            # Rasterize now rather than at AppKit's next display cycle, which
            # comes with a display refresh: a frame that starts at once is
            # likelier to be done for the next one (xefm#1034: update to raster
            # ~15 ms instead of ~21 ms at the median, see docs/frame_timing.md).
            # A flood of events (a trackpad's precise scrolling) no longer
            # rasterizes once per event, as it did before Panel.render put a
            # frame off while input waits: the events queued are handled
            # first, and one frame shows them all.
            view.displayIfNeeded()

    _painted_state_main: tuple | None = None  # the main window's, see below

    def _frame_unchanged(self, old: list, new: list) -> bool:
        """Whether the view shows ``new`` already: the same display list as
        the last, painted with the same things besides it (_paint_state).
        Never while something drawn is not in the list moves: an animation
        (its transform follows the clock). A post effect does not count: its
        moving parts are layers of their own. Not the first frame."""
        state = self._paint_state()
        # Kept on the window's own handle, so that it goes with the window.
        if self._active_win is not None:
            before, self._active_win.painted_state = self._active_win.painted_state, state
        else:
            before, self._painted_state_main = self._painted_state_main, state
        same_state = before == state
        if not old or not same_state or self._animations:
            return False
        return old == new

    def _paint_state(self) -> tuple:
        """What _render_frame paints with besides the display list, for
        _frame_unchanged: a change here repaints the view. Add to it
        whatever a render path starts to read from the backend."""
        view = self._target_view()
        size = (view.bounds().size.width, view.bounds().size.height) if view is not None else None
        return (size, self._clear_colors.get(self._active_win), id(self._background),
                self._surface_opacity, self._base_w, self._base_h, self._grid_kern,
                id(self._fonts.get(TextAttribute.NORMAL)), self._metal_layer is not None,
                # The text's drop shadow is painted with the glyphs.
                self._post_effect if self._active_win is None else None)

    # --- pixel rendering (called from the view's drawRect) --------------------

    def _render_into_view(self) -> None:
        start = time.perf_counter()
        self._image_wait_deadline = start + _loader.FRAME_WAIT
        try:
            self._render_frame()
        finally:
            self._image_wait_deadline = None
            self._ct_target = None
        # PUIKIT_TERM_TRACE (xefm#1034): when this frame reached the screen.
        _terminal_trace.rasterized(start, time.perf_counter())

    def _render_frame(self) -> None:
        """Draw the display list."""
        frame_start = time.perf_counter() if _BG_PROFILE else 0.0
        # Clear the frame, to the theme's page as the Panel set it for this window
        # (set_clear_color), else the neutral dark default - what shows where no
        # widget draws, as when a crossfade lets both screens through. When the
        # background names a backdrop, that wins: the opacity-dissolved surface
        # fills (and any bare gaps) fall back to *it*, so a light-theme app stays
        # light where dissolved and a dark scene line reads against it. A shader
        # clears to transparent below and uses neither.
        clear = self._clear_colors.get(self._active_win) or _DEFAULT_BG
        # Backgrounds (wallpaper/shader) and post effects composite on the
        # main window only; a secondary window renders its display list over
        # the plain clear color.
        bg = None if self._active_win is not None else self._background
        if bg is not None and getattr(bg, "backdrop", None) is not None:
            clear = bg.backdrop
        if isinstance(bg, _SCENES) and self._metal_layer is not None:
            # A shader paints the GPU layer *behind* this view, so the view must
            # not lay down an opaque backdrop over it. Clear to transparent with
            # Copy (not the default source-over, which would leave the previous
            # frame's pixels), then let the UI composite onto the layer showing
            # through. The shader itself clears to the backdrop on its side.
            NSGraphicsContext.currentContext().setCompositingOperation_(
                NSCompositingOperationCopy)
            NSColor.clearColor().setFill()
            NSRectFill(self._target_view().bounds())
            NSGraphicsContext.currentContext().setCompositingOperation_(
                NSCompositingOperationSourceOver)
        else:
            _ns_color(clear).setFill()
            NSRectFill(self._target_view().bounds())
        now = time.monotonic()
        # The background is drawn *before* the display list, so every widget paints
        # over it — it shows through only where the UI leaves the cleared background
        # bare (or paints a translucent fill). Dispatch on the kind.
        if isinstance(bg, Wallpaper):
            self._render_wallpaper(bg)
        # A Shader is deliberately absent here: it paints its own layer, kicked
        # off by present() before this raster (_background_with_ui) and by the
        # frame tick between UI frames; a repaint of the UI alone (a resize, an
        # exposed area) never redraws it. The transparent clear above is all this
        # pass owes it.
        group_stack: list[tuple] = []  # (group_state, reveal_exempt)
        # An overlay layer (modal viewer, dialog, menu) marks its group opaque so
        # its surface fills occlude rather than dissolve under an active reveal —
        # otherwise the base file manager behind it would show through. Counts
        # nesting so a widget's own groups inside the layer inherit the exemption.
        self._reveal_exempt_depth = 0
        # NSGraphicsContext states this frame pushed (clip_push) and not yet
        # popped: the stack is left as AppKit handed it over when a command
        # raises. A list whose clips do not pair is a bug, and ends the app
        # (_unpaired_clips) rather than being drawn some other way.
        clip_depth = 0
        try:
            for command in self._front:
                kind = command[0]
                if kind == "text":
                    self._render_text(*command[1:])
                elif kind == "box":
                    self._render_box(*command[1:])
                elif kind == "scrollbar":
                    self._render_scrollbar(*command[1:])
                elif kind == "image":
                    self._render_image(*command[1:])
                elif kind == "scene_view":
                    self._render_scene_hole(*command[1:])
                elif kind == "fill":
                    self._render_fill(*command[1:])
                elif kind == "round_rect":
                    self._render_round_rect(*command[1:])
                elif kind == "check":
                    self._render_check(*command[1:])
                elif kind == "chevron":
                    self._render_chevron(*command[1:])
                elif kind == "polyline":
                    self._render_polyline(*command[1:])
                elif kind == "dim":
                    self._render_dim(*command[1:])
                elif kind == "shadow":
                    self._render_shadow(*command[1:])
                elif kind == "group_begin":
                    exempt = len(command) > 3 and command[3]
                    if exempt:
                        self._reveal_exempt_depth += 1
                    group_stack.append(
                        (self._begin_group_render(command[1], command[2], now), exempt))
                elif kind == "group_end":
                    if group_stack:
                        state, exempt = group_stack.pop()
                        self._end_group_render(state, now)
                        if exempt:
                            self._reveal_exempt_depth -= 1
                elif kind == "clip_push":
                    # NSRectClip works in the current transform, so a clip set
                    # inside an animated group travels with the transition.
                    NSGraphicsContext.saveGraphicsState()
                    clip_depth += 1
                    NSRectClip(self._unit_rect(*command[1:]))
                elif kind == "clip_pop":
                    # Never below this frame's own pushes: the state under them
                    # is AppKit's, saved around drawRect, and popping it makes
                    # AppKit's own restore abort the process with "Attempt to
                    # pop an empty graphics context stack" (SIGTRAP).
                    if clip_depth == 0:
                        self._unpaired_clips("popped a clip it never pushed")
                    NSGraphicsContext.restoreGraphicsState()
                    clip_depth -= 1
            if clip_depth:
                self._unpaired_clips(f"left {clip_depth} clip(s) pushed")
        finally:
            while group_stack:
                state, _exempt = group_stack.pop()
                self._end_group_render(state, now)
            while clip_depth > 0:
                NSGraphicsContext.restoreGraphicsState()
                clip_depth -= 1
            self._reveal_exempt_depth = 0
        # Scanlines, vignette and the roll band are in the effect's layer, over
        # this one (_sync_effect_layer), not drawn here: a roll's every frame
        # would record the whole UI again and the GPU paint it again
        # (xefm#1034, docs/frame_timing.md section 4).
        if _BG_PROFILE:
            self._bg_profile_frame(time.perf_counter() - frame_start)

    def _unpaired_clips(self, what: str) -> None:
        """End the app over a display list whose clips do not pair. Drawn on,
        an unmatched pop takes AppKit's own state, saved around drawRect, and
        AppKit's restore then aborts the process with "Attempt to pop an empty
        graphics context stack" (SIGTRAP), naming nothing in Python."""
        _fatal.fatal(
            f"the display list drawn on macOS {what}.",
            "The Panel pairs every push_clip with a pop_clip in one frame, and "
            "refuses a render inside a render, so this is a PuiKit bug: please "
            "report it. The stack below is the drawing of the list, not the "
            "code that built it.")

    def _bg_profile_stats(self) -> dict:
        """The profiling accumulator, created on first use."""
        stats = getattr(self, "_bg_stats", None)
        if stats is None:
            stats = self._bg_stats = {"n": 0, "frame": 0.0, "gen": 0.0,
                                      "stroke": 0.0, "segs": 0, "paths": 0,
                                      "ui": 0, "kind": "none",
                                      "t0": time.perf_counter()}
        return stats

    def _bg_profile_frame(self, frame_seconds: float) -> None:
        """Record one UI repaint. Only called while PUIKIT_BG_PROFILE is set.

        For a segment background this *is* the animation's frame — the scene is
        drawn inside this pass — so it also drives the report. A shader's animation
        is decoupled from UI repaints, so there it only counts how often the UI
        actually redrew, and the tick drives the report instead.
        """
        stats = self._bg_profile_stats()
        stats["ui"] += 1
        stats["frame"] += frame_seconds
        if stats["kind"] != "shader":
            stats["n"] += 1
            if stats["n"] >= _BG_PROFILE_FRAMES:
                self._bg_profile_report()

    def _bg_profile_tick(self, seconds: float) -> None:
        """Record one shader tick — the background's real per-frame CPU cost."""
        stats = self._bg_profile_stats()
        stats["kind"] = "shader"
        stats["stroke"] += seconds
        stats["n"] += 1
        if stats["n"] >= _BG_PROFILE_FRAMES:
            self._bg_profile_report()

    def _bg_profile_report(self) -> None:
        """Print the averages since the last report and start a fresh window."""
        stats = self._bg_stats
        n = max(1, stats["n"])
        # Measured, not assumed: the achieved rate is the number that says whether
        # the animation is actually smooth. Cost per frame looks identical whether
        # the timer is running at 60Hz or 10Hz, which is exactly how a background
        # stuck at the idle rate goes unnoticed.
        elapsed = max(1e-6, time.perf_counter() - stats["t0"])
        fps = n / elapsed
        if stats["kind"] == "shader":
            # Two separate numbers, because they are no longer the same thing: what
            # the background costs per animated frame, and how often the UI had to
            # repaint at all. A healthy idle app shows a near-zero repaint count.
            ui = stats["ui"]
            ui_ms = stats["frame"] / ui * 1000 if ui else 0.0
            sys.stderr.write(
                "[puikit bg] shader   {:5.1f} fps | rate {:4.2f} | tick {:5.2f}ms | "
                "UI repaints {:3d} ({:5.2f}ms each)\n"
                .format(fps, self._bg_rate, stats["stroke"] / n * 1000, ui, ui_ms))
        else:
            scene = (stats["gen"] + stats["stroke"]) / n * 1000
            sys.stderr.write(
                "[puikit bg] segments {:5.1f} fps | rate {:4.2f} | frame {:5.2f}ms | "
                "scene {:5.2f}ms (generate {:5.2f} + stroke {:5.2f}) | {:5.0f} segments "
                "in {:3.0f} paths\n"
                .format(fps, self._bg_rate, stats["frame"] / n * 1000, scene,
                        stats["gen"] / n * 1000, stats["stroke"] / n * 1000,
                        stats["segs"] / n, stats["paths"] / n))
        sys.stderr.flush()
        stats.update({"n": 0, "frame": 0.0, "gen": 0.0, "stroke": 0.0,
                      "segs": 0, "paths": 0, "ui": 0,
                      "t0": time.perf_counter()})

    def _render_shader(self, bg: Any, now: float) -> bool:
        """Draw one frame of the shader background onto its GPU layer. Returns
        whether the frame actually reached the layer.

        Called at the start of each UI frame (_background_with_ui) and, between
        UI frames, from the animation timer (_background_tick). The whole cost here is packing 64 bytes
        of uniforms and encoding a three-vertex draw — it does not scale with what
        the shader actually paints, which is the entire reason this kind exists.

        The eased fade scales the scene's opacity uniform, so a scene that
        dissolves when idle needs nothing of the shader itself: every scene already
        mixes its colour over the backdrop by that uniform, and 0 leaves the bare
        backdrop.

        The return value matters only on the last frame before parking (see
        ``_background_tick``): the compositor can withhold a drawable while the
        window is occluded or mid-resize, and parking on a *skipped* final frame
        would leave the layer holding the frame before it — for a fading scene,
        the one still showing the scene. No layer at all counts as drawn: there is
        nothing on screen to be left stale.
        """
        if self._metal is None or self._metal_layer is None:
            return True
        mark = time.perf_counter() if _BG_PROFILE else 0.0
        fraction, changing = self._shader_fraction(bg, now)
        if fraction is None:
            return True                    # not measurable yet: the layer is hidden
        layer = self._metal_layer
        # While the fraction changes, the frame and the layer's contentsRect
        # must land together: present inside the transaction that sets it,
        # as a live resize does. The rect's own change counts too: the ease's
        # last frame is no longer "changing" but still moves it.
        rect = self._part_rect(layer, fraction)
        sync = changing or self._in_live_resize or rect != self._bg_contents_rect
        if sync != bool(layer.presentsWithTransaction()):
            layer.setPresentsWithTransaction_(sync)
        if CATransaction is not None:
            CATransaction.begin()
            CATransaction.setDisableActions_(True)
        try:
            if rect != self._bg_contents_rect:
                self._bg_contents_rect = rect
                layer.setContentsRect_(rect)
            drawn = self._metal.render_to_layer(layer, self._bg_clock,
                                                _smoothstep(self._bg_fade),
                                                wait=sync,
                                                seed=self._bg_seeds.seed,
                                                seed_prev=self._bg_seeds.prev,
                                                seed_mix=self._bg_seeds.mix,
                                                pixel_scale=self._shader_pixel_scale * fraction,
                                                fraction=fraction, force=changing)
        finally:
            if CATransaction is not None:
                CATransaction.commit()
        if _BG_PROFILE:
            self._bg_profile_tick(time.perf_counter() - mark)
        return drawn

    def _shader_fraction(self, bg: Any, now: float) -> "tuple[float | None, bool]":
        """The fraction of its scale the scene renders at this frame, measured
        for this machine (_render_scale), and whether it is changing (being
        measured or eased). ``None``: a new scene not yet measurable, hidden.
        Sets the layer's opacity as the measurement fades it in."""
        cal, metal, layer = self._bg_scale, self._metal, self._metal_layer
        size = layer.drawableSize()
        key = (round(size.width), round(size.height))
        if key != self._bg_size_seen:
            self._bg_size_seen, self._bg_size_since = key, now
        if now - self._bg_size_since >= _BG_SCALE_SETTLE and metal.settled:
            cal.begin((id(bg), key), fade_in=cal.pending or cal.key[0] != id(bg), now=now,
                      adaptive=getattr(bg, "adaptive_scale", True))
        rate = float(getattr(bg, "frame_rate", 0.0) or 0.0) or 60.0
        timings = metal.gpu_watch.take_timings()
        metal.timed = cal.measuring
        if cal.measuring:
            decided = False
            for f, ms in timings:
                decided = cal.record(ms, rate, now, fraction=f) or decided
            if not timings:
                decided = cal.record(None, rate, now)
            if decided:
                a, b = cal.model or (0.0, 0.0)
                logging.getLogger(__name__).debug(
                    "background scale %.2f (%.1f + %.1f f^2 ms a frame, %.1f ms allowed)",
                             cal.factor, a, b, cal.allowed)
        opacity = cal.opacity(now)
        if abs(float(layer.opacity()) - opacity) > 1e-3:
            if CATransaction is not None:
                CATransaction.begin()
                CATransaction.setDisableActions_(True)
            layer.setOpacity_(opacity)
            if CATransaction is not None:
                CATransaction.commit()
        if cal.pending:
            return None, False
        fraction = cal.fraction(now)
        return fraction, cal.busy or abs(fraction - cal.factor) > 1e-4

    @staticmethod
    def _part_rect(layer: Any, fraction: float) -> tuple:
        """The contentsRect showing the drawable's top-left part a frame of
        ``fraction`` draws (unit coordinates from the bottom left), half a
        pixel in from its far edges, past which the frame did not draw."""
        size = layer.drawableSize()
        w, h = max(1.0, size.width), max(1.0, size.height)
        fx = max(0.5, w * fraction - 0.5) / w
        fy = max(0.5, h * fraction - 0.5) / h
        return ((0.0, 1.0 - fy), (fx, fy))

    def _render_wallpaper(self, bg: Any) -> None:
        """Draw the wallpaper image under the display list, scaled into the live
        bounds per its ``fit``. The decoded NSImage is cached by path so only the
        first frame pays the load; a path that fails to load draws nothing (the
        backdrop clear already painted), so a bad path degrades gracefully."""
        image = self._wallpaper_image(bg.image)
        if image is None:
            return
        bounds = self._view.bounds()
        dst = _wallpaper_rect(bounds, image.size(), bg.fit)
        image.drawInRect_fromRect_operation_fraction_(
            dst, NSMakeRect(0, 0, 0, 0), NSCompositingOperationSourceOver, bg.opacity
        )

    def _wallpaper_image(self, path: str) -> Any:
        """The decoded, cached NSImage for ``path`` (``~`` expanded), or ``None`` if
        it cannot be loaded. Cached (including the ``None`` miss) so a missing or
        broken file is not re-read every frame."""
        if path not in self._wallpaper_images:
            expanded = os.path.expanduser(path)
            self._wallpaper_images[path] = NSImage.alloc().initWithContentsOfFile_(expanded)
        return self._wallpaper_images[path]

    def _begin_group_render(self, key: int, rect: Any, now: float) -> tuple:
        """Set up the group's transition effect (alpha or CTM transform).
        Returns state for _end_group_render."""
        animation = self._animations.get(key)
        if animation is None or not _HAS_QUARTZ:
            return (None, rect, False, False)
        cg = NSGraphicsContext.currentContext().CGContext()
        eased = animation.eased(now)
        if animation.hints.get("out") and animation.kind in ("fade", "scale"):
            # Played backwards: from rest to the transition's from-state (a layer
            # fading away, the base zooming up as it fades) - see Panel.animate.
            eased = 1.0 - eased
        if animation.kind == "fade":
            CGContextSaveGState(cg)
            CGContextSetAlpha(cg, eased)
            CGContextBeginTransparencyLayer(cg, None)
            return (animation, rect, True, True)
        if animation.kind == "slide":
            # Position: an offset (in base units) interpolated against the rest
            # place. Slide in decays it to zero (1 - p); slide out ("out") grows it
            # from zero (a drawer sliding back off its edge). Linear (constant
            # velocity), matching the Panel's geometry transitions, so a slide
            # reads the same on GUI and TUI.
            lin = animation.progress(now)
            slide_p = lin if animation.hints.get("out") else (1.0 - lin)
            dx = animation.hints.get("from_dx", 0.0) * self._base_w * slide_p
            dy = animation.hints.get("from_dy", 2.0) * self._base_h * slide_p
            CGContextSaveGState(cg)
            CGContextTranslateCTM(cg, dx, dy)
            return (animation, rect, True, False)
        if animation.kind == "scale" and rect is not None:
            # Size: grow from from_scale to full size around the rect center.
            from_scale = animation.hints.get("from_scale", 0.7)
            scale = from_scale + (1.0 - from_scale) * eased
            cx = (rect.x + rect.w / 2.0) * self._base_w
            cy = (rect.y + rect.h / 2.0) * self._base_h
            CGContextSaveGState(cg)
            # A scale may opt into fading in as it grows ("fade": True) — the
            # "materialize" look a modal wants, where scaling alone reads as a
            # fully-opaque box lurching to size. It needs the SAME offscreen
            # transparency layer a plain fade does (see animation.md):
            # compositing the group once at the group alpha, rather than
            # multiplying each primitive's alpha, which double-blends where the
            # dialog's own fills overlap. Opened before the CTM so the layer
            # covers the transformed content.
            fade = bool(animation.hints.get("fade", False))
            if fade:
                CGContextSetAlpha(cg, eased)
                CGContextBeginTransparencyLayer(cg, None)
            CGContextTranslateCTM(cg, cx, cy)
            CGContextScaleCTM(cg, scale, scale)
            CGContextTranslateCTM(cg, -cx, -cy)
            return (animation, rect, True, fade)
        # "highlight" draws its color overlay at group end; unknown kinds no-op.
        return (animation, rect, False, False)

    def _end_group_render(self, state: tuple, now: float) -> None:
        animation, rect, gstate_saved, layer_opened = state
        if not _HAS_QUARTZ:
            return
        if layer_opened or gstate_saved:
            cg = NSGraphicsContext.currentContext().CGContext()
            if layer_opened:
                CGContextEndTransparencyLayer(cg)
            if gstate_saved:
                CGContextRestoreGState(cg)
        if animation is not None and animation.kind == "highlight" and rect is not None:
            # Color: a tint over the widget that fades back to normal.
            strength = animation.hints.get("strength", 0.45)
            color = animation.hints.get("color", (229, 229, 16))
            alpha = strength * (1.0 - animation.eased(now))
            if alpha > 0:
                _ns_color(color, alpha).setFill()
                NSRectFillUsingOperation(
                    self._unit_rect(rect.x, rect.y, rect.w, rect.h),
                    NSCompositingOperationSourceOver,
                )

    def _unit_rect(self, x: int, y: int, w_units: int, h_units: int):
        return NSMakeRect(
            x * self._base_w, y * self._base_h, w_units * self._base_w, h_units * self._base_h
        )

    def _drop_shadow_ns(self) -> "Any | None":
        """The NSShadow for the active effect's ``drop_shadow`` (a soft shadow under
        the drawn glyphs — the reflective-LCD "segments cast a shadow" look), or
        ``None`` when the effect has none. Applied only to *text* (the ink), as an
        NSAttributedString attribute — NOT as a whole-context shadow: a context
        shadow also shadows the background/row/selection *fills*, and a filled rect's
        rectangular shadow reads as ugly boxes/underlines behind the text. So the
        drop shadow is scoped to the ink here, in the one place that draws it. Built
        once per effect and cached; the offset is down-right (negative y is down in
        this view, as for the popup shadow) and grows with the strength."""
        eff = self._post_effect
        strength = getattr(eff, "drop_shadow", 0.0) if eff is not None else 0.0
        if strength <= 0:
            return None
        if self._drop_shadow_obj is None:
            depth = 0.6 + strength * 1.4  # points
            sh = NSShadow.alloc().init()
            sh.setShadowOffset_(NSMakeSize(depth * 0.5, -depth))
            sh.setShadowBlurRadius_(strength * 1.6)
            sh.setShadowColor_(_ns_color((0, 0, 0), min(0.6, 0.2 + strength * 0.45)))
            self._drop_shadow_obj = sh
        return self._drop_shadow_obj

    def _render_text(self, x: int, y: int, text: str, style: Style) -> None:
        fg = style.fg or _DEFAULT_FG
        bg = style.bg
        # The attribute bits as a plain int: IntFlag's & builds an enum member
        # per test, which this per-run path paid several times a run.
        attr = int(style.attr)
        if attr & _REVERSE:
            fg, bg = (bg or _DEFAULT_BG), (style.fg or _DEFAULT_FG)
        alpha = 0.55 if attr & _DIM else 1.0

        # A per-Style font that names a family, size, or is non-monospace flows
        # by its natural advances; the base grid font (font=None) AND an unsized,
        # unnamed monospace request — the very face the base unit was derived
        # from — tile the grid one glyph per base unit column. Routing the latter
        # through the flow path (its natural advance is a hair under the
        # rounded-up base unit) drifts it left of the grid and made LogView's
        # column-counted wrap fall short of the pane, wrapping early (#62).
        if not _is_grid_font(style.font):
            self._render_flow_text(x, y, text, style, fg, bg, alpha)
            return

        underline = bool(attr & _UNDERLINE)
        thick = bool(attr & _UNDERLINE_THICK)
        strike = bool(attr & _STRIKETHROUGH)
        # font=None uses the prebuilt NORMAL/BOLD base faces; a grid-aligned
        # per-Style monospace font resolves to the same face honoring its own
        # weight/slant (a monospaced bold/italic keeps the base advance, so the
        # column grid and the kern below stay exact).
        if style.font is None:
            bold = bool(attr & _BOLD)
            weight = TextAttribute.BOLD if bold else TextAttribute.NORMAL
            ns_font = self._fonts[weight]
        else:
            bold = bool(attr & _BOLD) or style.font.bold
            ns_font = self._resolve_style_font(style)
        cjk_bold = self._wants_cjk_faux_bold(bold)
        attrs = {
            NSFontAttributeName: ns_font,
            NSForegroundColorAttributeName: _ns_color(fg, alpha),
        }
        if underline:
            attrs[NSUnderlineStyleAttributeName] = (
                NSUnderlineStyleThick if thick else NSUnderlineStyleSingle
            )
            if style.underline_color is not None:
                attrs[NSUnderlineColorAttributeName] = _ns_color(style.underline_color, alpha)
        if strike:
            attrs[NSStrikethroughStyleAttributeName] = NSUnderlineStyleSingle
        shadow = self._drop_shadow_ns()
        if shadow is not None:
            attrs[NSShadowAttributeName] = shadow

        # Lock each glyph to its base unit column without drawing it in its own
        # call. The base unit width is the monospaced advance rounded *up*, so a
        # run drawn as one string would drift left a fraction of a pixel per
        # glyph; a constant kern of (base_w - grid_advance) added after each
        # glyph cancels that drift exactly, so columns stay aligned and the clip
        # rect still trims the boundary glyph at the pane edge. Drawing each
        # contiguous batchable segment in one call (rather than per glyph) also
        # collapses the draw count; see _attr_string for why these go through
        # NSAttributedString rather than -[NSString draw…WithAttributes:].
        # What may share a batched segment is _grid_batchable's call: a wide
        # (East Asian) glyph takes its 2-cell slot alone so the next glyph does
        # not overlap it, and so does any single-column glyph the face advances
        # by something other than the kern-corrected grid column.
        total, plan = self._grid_plan(ns_font, text)
        if bg is not None and not is_transparent(bg):
            self._fill_text_bg(self._unit_rect(x, y, total, 1), bg)
        kerned = dict(attrs)
        kerned[NSKernAttributeName] = self._grid_kern
        kerned[NSParagraphStyleAttributeName] = self._default_para(ns_font)
        # id(ns_font) keys the cache by the exact resolved face, covering both
        # the NORMAL/BOLD base faces and any grid-aligned per-Style monospace.
        # cjk_bold rides in the signature because it changes the cached object,
        # not just how it is drawn. Both branches below pass it: a solo glyph is
        # routinely Japanese (every wide ideograph, and halfwidth katakana via
        # its off-grid 6.0 advance), and it may equally be an emoji, which
        # _with_cjk_faux_bold declines on its own.
        sig = (id(ns_font), fg, alpha, underline, thick, strike, shadow is not None, cjk_bold,
               style.underline_color if underline else None)
        for batched, seg, col, width in plan:
            if batched:
                self._draw_run(self._cached_run(("gseg", seg, *sig), seg, kerned, cjk_bold),
                               self._unit_rect(x + col, y, 1, 1).origin)
            else:
                # Tagged apart from a batched segment: the two carry different
                # attributes (no kern here), so one glyph can appear as both.
                solo = self._cached_run(("gsolo", seg, *sig), seg, attrs, cjk_bold)
                origin = self._unit_rect(x + col, y, width, 1).origin
                # A glyph drawn for a wider box than its cell would spill its ink
                # over the neighbour; _solo_fit returns the horizontal transform
                # that seats it (None for the common case that it already fits).
                fit = self._solo_fit(ns_font, seg, width * self._base_w)
                if fit is None:
                    self._draw_run(solo, origin)
                else:
                    scale, shift = fit
                    gctx = NSGraphicsContext.currentContext()
                    gctx.saveGraphicsState()
                    try:
                        seat = NSAffineTransform.transform()
                        # x -> scale*x + tX, y untouched. tX is solved so the ink
                        # lands where _solo_fit put it *relative to this cell*:
                        # scale*(origin.x + ink_x) + tX == origin.x + scale*ink_x + shift.
                        seat.setTransformStruct_(
                            (scale, 0.0, 0.0, 1.0, origin.x * (1.0 - scale) + shift, 0.0))
                        seat.concat()
                        self._draw_run(solo, origin)
                    finally:
                        gctx.restoreGraphicsState()

    def _render_flow_text(
        self, x: int, y: int, text: str, style: Style, fg, bg, alpha: float
    ) -> None:
        """Render text with a real per-Style font: a single run drawn at its
        natural advances from the run origin (no per-glyph grid placement), so
        proportional and sized text flow continuously; the pane clip trims the
        overflow. This is the GUI "no text grid" path (docs/font_system.md §9)."""
        ns_font = self._resolve_style_font(style)
        underline = bool(style.attr & TextAttribute.UNDERLINE)
        thick = bool(style.attr & TextAttribute.UNDERLINE_THICK)
        strike = bool(style.attr & TextAttribute.STRIKETHROUGH)
        # Either source of bold counts: the attribute, or the Style's own font
        # weight (>= SEMI_BOLD) — the same "stronger wins" composition
        # _resolve_style_font applies when it picks the face.
        bold = bool(style.attr & TextAttribute.BOLD) or (
            style.font is not None and style.font.bold)
        cjk_bold = self._wants_cjk_faux_bold(bold)
        shadow = self._drop_shadow_ns()
        key = ("f", text, id(ns_font), tuple(fg) if fg else None, alpha,
               underline, thick, strike, shadow is not None, cjk_bold,
               style.underline_color if underline else None)

        def build_attrs() -> dict:
            # Only on a cache miss: a kept string never reads these (#204).
            attrs = {
                NSFontAttributeName: ns_font,
                NSForegroundColorAttributeName: _ns_color(fg, alpha),
                NSParagraphStyleAttributeName: (self._default_para(ns_font)
                                                if default_face(style.font)
                                                else self._line_height_para(ns_font)),
            }
            if underline:
                attrs[NSUnderlineStyleAttributeName] = (
                    NSUnderlineStyleThick if thick else NSUnderlineStyleSingle
                )
                if style.underline_color is not None:
                    attrs[NSUnderlineColorAttributeName] = _ns_color(
                        style.underline_color, alpha)
            if strike:
                attrs[NSStrikethroughStyleAttributeName] = NSUnderlineStyleSingle
            if shadow is not None:
                attrs[NSShadowAttributeName] = shadow
            return attrs

        run = self._cached_run(key, text, build_attrs, cjk_bold)
        origin = self._unit_rect(x, y, 1, 1).origin
        if bg is not None and not is_transparent(bg):
            width = run[0].size().width
            self._fill_text_bg(NSMakeRect(origin.x, origin.y, width, self._base_h), bg)
        self._draw_run(run, origin)

    def _render_box(
        self, x: int, y: int, w: int, h: int, style: Style, hints: dict[str, Any]
    ) -> None:
        rect = self._unit_rect(x, y, w, h)
        if hints.get("fill"):
            _fill_rect(rect, style.bg or _DEFAULT_BG)
        # Inset by half the line width so the 1px stroke lands on the pixel grid.
        rect = NSMakeRect(
            rect.origin.x + 0.5, rect.origin.y + 0.5, rect.size.width - 1, rect.size.height - 1
        )
        _ns_color(style.fg or _DEFAULT_FG).setStroke()
        path = NSBezierPath.bezierPathWithRect_(rect)
        path.setLineWidth_(1.0)
        path.stroke()

    def _ui_fill_alpha(self) -> float:
        """Opacity for UI *surface* fills (pane / row backgrounds). ``1.0`` in
        normal rendering; when the surface opacity is lowered (set_surface_opacity,
        so a wallpaper shows through) the surfaces composite translucently at that
        value. Text, strokes, and framed dialog boxes are unaffected — only the flat
        surface fills routed through _render_fill — so the UI stays legible. Fills
        inside a reveal-exempt (opaque) group — an overlay layer such as a
        full-window viewer or a modal dialog — stay opaque so they occlude the base
        UI instead of dissolving it into view."""
        if self._reveal_exempt_depth > 0:
            return 1.0
        return self._surface_opacity

    def _fill_text_bg(self, rect, bg) -> None:
        """Paint a text run's own background. It is a surface fill like any
        other, so it composites at the surface opacity: an inline code span's box
        then reads as the same translucent panel as a code block's row fill, and
        not as an opaque patch over the scene."""
        alpha = self._ui_fill_alpha()
        if alpha >= 1.0:
            _ns_color(bg).setFill()
            NSRectFill(rect)
            return
        _ns_color(bg, alpha=alpha).setFill()
        NSRectFillUsingOperation(rect, NSCompositingOperationSourceOver)

    def _render_fill(self, x: float, y: float, w: float, h: float, style: Style,
                     opacity: float | None = None) -> None:
        rect = self._unit_rect(x, y, w, h)
        color = style.bg or _DEFAULT_BG
        alpha = self._ui_fill_alpha()
        if opacity is not None:
            alpha = max(alpha, min(1.0, opacity))  # a mark keeps its own floor
        if alpha >= 1.0:
            _fill_rect(rect, color)  # opaque fast path (also handles RGBA colors)
            return
        # Reveal the 3D background: composite the surface over what is already
        # drawn (the scene) at the reduced opacity.
        _ns_color(color, alpha=alpha).setFill()
        NSRectFillUsingOperation(rect, NSCompositingOperationSourceOver)

    def _rounded_path(self, rect, r: float, corners: tuple[str, ...] | None):
        """An NSBezierPath around ``rect`` with corner radius ``r`` on the named
        ``corners`` (``"tl"``/``"tr"``/``"br"``/``"bl"``, screen-oriented; the
        view is flipped so top = smaller y). ``corners is None`` rounds all four,
        matching the stock rounded-rect path."""
        if corners is None:
            return NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, r, r)
        minx, miny = rect.origin.x, rect.origin.y
        maxx, maxy = minx + rect.size.width, miny + rect.size.height

        def rad(name: str) -> float:
            return r if name in corners else 0.0

        path = NSBezierPath.bezierPath()
        path.moveToPoint_((minx + rad("tl"), miny))
        path.lineToPoint_((maxx - rad("tr"), miny))
        if rad("tr"):
            path.appendBezierPathWithArcFromPoint_toPoint_radius_((maxx, miny), (maxx, maxy), r)
        path.lineToPoint_((maxx, maxy - rad("br")))
        if rad("br"):
            path.appendBezierPathWithArcFromPoint_toPoint_radius_((maxx, maxy), (minx, maxy), r)
        path.lineToPoint_((minx + rad("bl"), maxy))
        if rad("bl"):
            path.appendBezierPathWithArcFromPoint_toPoint_radius_((minx, maxy), (minx, miny), r)
        path.lineToPoint_((minx, miny + rad("tl")))
        if rad("tl"):
            path.appendBezierPathWithArcFromPoint_toPoint_radius_((minx, miny), (maxx, miny), r)
        path.closePath()
        return path

    def _render_round_rect(
        self, x: float, y: float, w: float, h: float, radius, style: Style, hints: dict[str, Any]
    ) -> None:
        rect = self._unit_rect(x, y, w, h)
        r = radius if radius is not None else min(rect.size.width, rect.size.height) / 2.0
        r = max(0.0, min(r, rect.size.width / 2.0, rect.size.height / 2.0))
        # A subset of corners to round (the rest stay square), e.g. a Drawer's
        # inner edge; absent means a uniformly rounded rect.
        corners = hints.get("corners")
        if hints.get("fill") and style.bg is not None:
            # NSBezierPath.fill composites source-over by default, so an RGBA
            # fill (translucent control face) blends over what is already drawn.
            _ns_color(style.bg).setFill()
            self._rounded_path(rect, r, corners).fill()
        if style.fg is not None:
            line = float(hints.get("line_width", 1.0))
            # Inset by half the line width so the stroke lands on the pixel grid.
            inset = NSMakeRect(
                rect.origin.x + line / 2.0, rect.origin.y + line / 2.0,
                rect.size.width - line, rect.size.height - line,
            )
            ir = max(0.0, min(r, inset.size.width / 2.0, inset.size.height / 2.0))
            _ns_color(style.fg).setStroke()
            path = self._rounded_path(inset, ir, corners)
            path.setLineWidth_(line)
            path.stroke()

    def _render_check(self, x: float, y: float, w: float, h: float, style: Style) -> None:
        rect = self._unit_rect(x, y, w, h)
        ox, oy = rect.origin.x, rect.origin.y
        pw, ph = rect.size.width, rect.size.height
        # A check stroked across the box (view is flipped: larger y is lower).
        path = NSBezierPath.bezierPath()
        path.moveToPoint_((ox + pw * 0.24, oy + ph * 0.52))
        path.lineToPoint_((ox + pw * 0.42, oy + ph * 0.70))
        path.lineToPoint_((ox + pw * 0.78, oy + ph * 0.30))
        path.setLineWidth_(max(1.4, ph * 0.13))
        path.setLineCapStyle_(1)   # NSLineCapStyleRound
        path.setLineJoinStyle_(1)  # NSLineJoinStyleRound
        _ns_color(style.fg or _DEFAULT_FG).setStroke()
        path.stroke()

    def _render_chevron(
        self, x: float, y: float, w: float, h: float, expanded: bool, style: Style
    ) -> None:
        rect = self._unit_rect(x, y, w, h)
        cx = rect.origin.x + rect.size.width / 2.0
        cy = rect.origin.y + rect.size.height / 2.0
        # Both arms run at 45° from the apex (equal x/y reach in device pixels),
        # so the two arms meet at exactly 90°. `k` is the short half-extent,
        # sized to fill the box (capped by the smaller of width/height); the mark
        # keeps the same size when it rotates open, pivoting about the center.
        # View is flipped (larger y is lower).
        k = min(rect.size.width, rect.size.height) * 0.24
        path = NSBezierPath.bezierPath()
        if expanded:   # ⌄ apex at bottom-center, arms up-left / up-right
            path.moveToPoint_((cx - 2 * k, cy - k))
            path.lineToPoint_((cx,         cy + k))
            path.lineToPoint_((cx + 2 * k, cy - k))
        else:          # › apex at right-center, arms up-left / down-left
            path.moveToPoint_((cx - k, cy - 2 * k))
            path.lineToPoint_((cx + k, cy))
            path.lineToPoint_((cx - k, cy + 2 * k))
        path.setLineWidth_(max(1.4, k * 0.5))
        path.setLineCapStyle_(1)   # NSLineCapStyleRound
        path.setLineJoinStyle_(1)  # NSLineJoinStyleRound
        _ns_color(style.fg or _DEFAULT_FG).setStroke()
        path.stroke()

    def _render_polyline(self, x: float, y: float, points: Any, style: Style,
                         width: float) -> None:
        bw, bh = self._base_w, self._base_h
        path = NSBezierPath.bezierPath()
        line_to = path.lineToPoint_
        path.moveToPoint_(((x + points[0]) * bw, (y + points[1]) * bh))
        for i in range(2, len(points), 2):
            line_to(((x + points[i]) * bw, (y + points[i + 1]) * bh))
        path.setLineWidth_(width)
        path.setLineCapStyle_(1)   # NSLineCapStyleRound
        path.setLineJoinStyle_(1)  # NSLineJoinStyleRound
        _ns_color(style.fg or _DEFAULT_FG).setStroke()
        path.stroke()

    def _render_dim(self, x: int, y: int, w: int, h: int) -> None:
        # Real transparency: a translucent dark overlay on whatever was
        # already drawn below.
        _ns_color((0, 0, 0), 0.45).setFill()
        NSRectFillUsingOperation(self._unit_rect(x, y, w, h), NSCompositingOperationSourceOver)

    def _render_shadow(
        self, x: int, y: int, w: int, h: int,
        radius: float | None = None, corners: tuple[str, ...] | None = None,
        bg: tuple[int, ...] | None = None,
    ) -> None:
        # Fill the layer's silhouette while an NSShadow is active; the blurred
        # shadow remains visible around the layer content drawn on top. A rounded
        # panel (a Drawer) passes a radius and a corner subset so the shadow
        # follows the rounded outline. The caster is filled with the layer's own
        # surface color (``bg``), not the window-dark default: the content on top
        # snaps to whole base units and can leave a sub-unit sliver of the caster
        # exposed at the edge, which reads as a hard dark fringe (a "TUI" shadow)
        # if the caster does not match the surface. ``bg`` is None only for a
        # backend/caller that predates the themed caster; keep the old default.
        NSGraphicsContext.saveGraphicsState()
        try:
            shadow = NSShadow.alloc().init()
            # The view is flipped (top-left origin), so a positive Y offset casts the
            # shadow upward. macOS panels/menus drop their shadow straight down with no
            # horizontal bias, so use a negative Y offset and zero X. Mimic the native
            # look: a wide, soft blur at low opacity rather than a tight dark edge.
            shadow.setShadowOffset_(NSMakeSize(0.0, -8.0))
            shadow.setShadowBlurRadius_(24.0)
            shadow.setShadowColor_(_ns_color((0, 0, 0), 0.33))
            shadow.set()
            _ns_color(bg if bg is not None else _DEFAULT_BG).setFill()
            rect = self._unit_rect(x, y, w, h)
            if radius:
                r = max(0.0, min(radius, rect.size.width / 2.0, rect.size.height / 2.0))
                self._rounded_path(rect, r, corners).fill()
            else:
                # Source-over, not bare NSRectFill: NSRectFill composites with COPY,
                # which replaces pixels directly and so casts no shadow — the blurred
                # edge composited against the empty (white) backing showed as a white
                # halo instead of a soft dark shadow (#48). Source-over blends the
                # silhouette and lets the active NSShadow render, matching the
                # rounded path above.
                NSRectFillUsingOperation(rect, NSCompositingOperationSourceOver)
        finally:
            NSGraphicsContext.restoreGraphicsState()

    def _render_scrollbar(
        self, x: int, y: int, h: int, pos: float, ratio: float, style: Style,
        orientation: str = "vertical",
    ) -> None:
        track_color = _ns_color(style.bg or (60, 60, 60))
        thumb_color = _ns_color(style.fg or (150, 150, 150))
        if orientation == "horizontal":
            # Match the vertical bar's px thickness (one base-unit *width*); a full
            # base-unit row would be base_h tall — too thick. Centered in the row.
            thick = self._base_w
            top = y * self._base_h + (self._base_h - thick) / 2.0
            track_w = h * self._base_w
            left = x * self._base_w
            track_color.setFill()
            NSRectFill(NSMakeRect(left, top, track_w, thick))
            thumb_w = max(2.0, track_w * ratio)
            thumb_x = left + (track_w - thumb_w) * pos
            thumb_color.setFill()
            NSRectFill(NSMakeRect(thumb_x, top, thumb_w, thick))
            return
        track = self._unit_rect(x, y, 1, h)
        track_color.setFill()
        NSRectFill(track)
        # Pixel-level thumb: size and position are computed in device pixels
        # (not snapped to whole base units), so the scroll position is exact.
        track_h = track.size.height
        thumb_h = max(2.0, track_h * ratio)
        thumb_y = track.origin.y + (track_h - thumb_h) * pos
        thumb_color.setFill()
        NSRectFill(NSMakeRect(track.origin.x, thumb_y, track.size.width, thumb_h))

    def _render_image(self, x: int, y: int, source: Any, hints: dict[str, Any]) -> None:
        entry = self._load_image(source, x, y, hints)
        if entry is None:
            return   # not decodable, or still decoding on the worker
        image = entry.image
        iw, ih = image.size().width, image.size().height
        w_units = hints.get("w", max(1, round(iw / self._base_w)))
        h_units = hints.get("h", max(1, round(ih / self._base_h)))
        target = self._unit_rect(x, y, w_units, h_units)
        dest, source_rect = self._fit_rects(
            hints.get("fit", "fill"), target, iw, ih, hints.get("src")
        )
        if entry.full:
            # A zoom that needs more pixels than the bitmap has, or a zoom-out
            # that needs far fewer, asks the worker for another size; this one
            # is drawn until it arrives.
            need = self._needed_side(dest, source_rect, iw, ih)
            if _loader.wants_redecode(entry, need):
                self._request_image(source, need)
        # SourceOver already honors the image's own per-pixel alpha (an RGBA
        # PNG); the "alpha" hint is an extra global opacity (the fraction).
        opacity = float(hints.get("alpha", 1.0))
        image.drawInRect_fromRect_operation_fraction_respectFlipped_hints_(
            dest,
            source_rect,
            2,  # NSCompositingOperationSourceOver
            opacity,
            True,
            None,
        )

    def _load_image(self, source: Any, x: int = 0, y: int = 0,
                    hints: dict[str, Any] | None = None) -> Any:
        """The cached :class:`~puikit.backends._image_loader.Decoded` for
        a path or a :class:`~puikit.image.RasterImage`, or ``None`` when it
        cannot be built *or is still being decoded* (xefm#732).

        A raster is already pixels and is wrapped here. A file is never read on
        this thread, not even its header: the worker reads it and decodes it at
        the pixel size the draw at ``x, y`` with ``hints`` needs. The frame
        waits for it out of a small per-frame allowance, which is enough for a
        small picture; otherwise nothing is drawn for it until the result
        arrives and redraws the frame.

        A failure is cached too — as ``None`` — so a missing or undecodable
        source is attempted once rather than once per frame, which is the same
        bargain the Windows backend strikes."""
        key = source_key(source)
        cached = self._image_cache.get(key)
        if cached is not MISS:
            return cached
        if is_raster(source):
            image = _image_from_raster(source)
            entry = None if image is None else _loader.Decoded(image, nbytes=source.nbytes)
            self._image_cache.put(key, entry, source.nbytes, owner=source)
            return entry
        self._request_image(source, self._side_for(x, y, hints or {}))
        deadline = self._image_wait_deadline
        if deadline is not None and self._image_loader is not None:
            if self._image_loader.wait(key, deadline - time.perf_counter()):
                cached = self._image_cache.get(key)
                return None if cached is MISS else cached
        return None

    def _side_for(self, x: int, y: int, hints: dict[str, Any]):
        """For a file not read yet: a function from its pixel size to the long
        side to decode it at, which the worker calls once it has read the size.
        It fills the box ``hints`` give, or is 0 (full size) when they give none,
        since the box then follows the image's own size. Pure geometry, worked
        out from values taken here, so it is safe on the worker."""
        if "w" not in hints or "h" not in hints:
            return 0
        target = self._unit_rect(x, y, hints["w"], hints["h"])
        fit, src = hints.get("fit", "fill"), hints.get("src")
        scale = self._backing_scale()

        def side(iw: int, ih: int) -> int:
            dest, source_rect = self._fit_rects(fit, target, iw, ih, src)
            return self._needed_side(dest, source_rect, iw, ih, scale)
        return side

    def _backing_scale(self) -> float:
        window = self._active_win.nswindow if self._active_win else self._window
        return window.backingScaleFactor() if window is not None else 1.0

    def _needed_side(self, dest, source_rect, iw: float, ih: float,
                     scale: float | None = None) -> int:
        """Device pixels the image's long side needs for ``source_rect`` of it
        (a zero rect: all of it) to fill ``dest`` at ``scale`` (by default,
        this window's display)."""
        if scale is None:
            scale = self._backing_scale()
        sw, sh = source_rect.size.width, source_rect.size.height
        if sw <= 0 or sh <= 0:
            sw, sh = iw, ih
        return _loader.needed_side(dest.size.width, dest.size.height,
                                   sw, sh, iw, ih, scale)

    def _request_image(self, source: Any, side: Any) -> None:
        """Queue a decode of ``source`` at ``side`` pixels on its long side,
        unless one for it is already under way."""
        key = source_key(source)
        if key in self._image_jobs:
            return
        self._image_jobs.add(key)
        if self._image_loader is None:
            self._image_loader = _loader.ImageLoader(
                self._image_decoded, AppHelper.callAfter, _decode_image)
        self._image_loader.submit(key, source, side)

    def _image_decoded(self, key: Any, entry: Any) -> None:
        """A worker's result, on the UI thread: cache it and redraw, which
        draws the picture wherever the current frame shows it."""
        self._image_jobs.discard(key)
        if entry is _loader.DROPPED:
            return   # overtaken; the next draw that still wants it asks again
        self._image_cache.put(key, entry, entry.nbytes if entry is not None else 0)
        if self._image_wait_deadline is not None:
            return   # delivered to the frame being drawn, which draws it
        # Every window, not just the active one: which of them shows the
        # picture is in their display lists, and a redraw is cheap next to it.
        views = [self._view] + [h.view for h in self._secondary_windows]
        for view in views:
            if view is not None:
                view.setNeedsDisplay_(True)

    def _wake_image_cache(self) -> None:
        AppHelper.callAfter(self._image_cache.drain)

    def image_size(self, source: Any) -> tuple[int, int] | None:
        """The image's size in **pixels**, read through ImageIO.

        The base class parses the file header itself and knows four formats;
        ImageIO knows every format this backend can draw, which is what makes the
        size available for a HEIC or a camera RAW — and an unknown size is what
        an application reads as "I cannot show this", so the two answers have to
        agree about what is drawable.

        Pixels, not points: ``CGImageSourceCopyPropertiesAtIndex`` reports the
        stored dimensions without decoding a single one of them, where
        ``NSImage.size`` would report the file's DPI-scaled *point* size and make
        a 144-DPI photo measure half its real width."""
        if is_raster(source):
            return source.size
        size = _imageio_pixel_size(source)
        if size is None:
            size = super().image_size(source)
        if size is None and isinstance(source, (str, os.PathLike)):
            # An SVG: ImageIO does not read it, but the draw does (NSImage
            # renders it), so it has a size - in points, a browser's pixels.
            size = _vector_size(source)
        return size

    def image_formats(self) -> frozenset[str]:
        """The file extensions AppKit's own image loader reads — ImageIO's list,
        which on a current macOS runs to HEIC, AVIF, JPEG XL, DICOM and every
        major camera RAW alongside the ordinary formats.

        Asked of the system rather than written down here, because it *is* a
        property of the system: the same question on the same code answers
        differently on a newer macOS, and that is the answer an application
        deciding whether it must decode a file itself needs.

        The same list :mod:`puikit._platform_image` answers with, because it is
        the same decoder — here it happens to be the backend's own, and there it
        is borrowed by a backend that has none of its own (a terminal)."""
        from .._platform_image import extensions

        # ImageIO lists no SVG, but the draw reads it: NSImage renders SVG.
        return extensions() | {".svg"}

    def _fit_rects(self, fit: str, target, iw: float, ih: float, src=None):
        """Destination and source rects for an object-fit. The geometry lives
        in puikit.image (shared with the TUI placeholder); here it is mapped
        onto the pixel target rect. A zero source rect means the whole image.

        An explicit ``src`` crop — normalized ``(x, y, w, h)`` fractions, from
        the ``src`` hint (see ``puikit.image.zoom_window``) — replaces the source
        the fit would derive, which is how a pan/zoom viewer scrolls around a
        magnified image without re-encoding it. The fractions are scaled by the
        image's own size *here*, so the DPI-dependent gap between an NSImage's
        point size and its pixel size never leaks into the caller. The fit still
        shapes the *destination*, so ``CONTAIN`` keeps letterboxing the
        aspect-locked box it always did."""
        from ..image import CONTAIN, COVER, contain_box, cover_source

        whole = NSMakeRect(0, 0, 0, 0)
        tw, th = target.size.width, target.size.height
        # Scale the normalized crop by the image's point size, then flip Y:
        # Cocoa's source rect is bottom-left origin, so a top-left fraction band
        # (y..y+h from the top) sits at (1 - y - h) from the bottom.
        if src is None:
            source = whole
        else:
            fx, fy, fw, fh = src
            source = NSMakeRect(fx * iw, ih * (1.0 - fy - fh), fw * iw, fh * ih)
        if fit == CONTAIN:
            ox, oy, bw, bh = contain_box(tw, th, iw, ih)
            return NSMakeRect(target.origin.x + ox, target.origin.y + oy, bw, bh), source
        if fit == COVER:
            if src is not None:
                return target, source
            sx, sy, sw, sh = cover_source(iw, ih, tw, th)
            return target, NSMakeRect(sx, sy, sw, sh)
        if src is not None:
            return target, source
        # FILL (and the aspect modes, whose rect is already aspect-correct):
        # stretch the whole image across the whole target.
        return target, whole

    # --- event loop ----------------------------------------------------------

    def begin_text_input(self) -> None:
        """A text widget took focus: route keys through the OS text-input system
        (keyDown reads this flag) and activate the input context so IME works."""
        self._text_input_active = True
        if self._view is not None:
            self._view._sync_input_context()  # flag True -> activate

    def end_text_input(self) -> None:
        """Focus left the text widget: drop back to plain command KEY events and
        tear down any in-progress composition so it can't leak into the next
        field."""
        self._text_input_active = False
        if self._view is not None:
            self._cancelling += 1
            try:
                if self._view.hasMarkedText():
                    self._view.unmarkText()
                # Read the context directly: inputContext() now reports nil (the flag
                # just went False), but we still need to tear down any composition.
                ctx = getattr(self._view, "_input_context", None)
                if ctx is not None:
                    ctx.discardMarkedText()
                self._view._sync_input_context()  # flag False -> deactivate
            finally:
                self._cancelling -= 1

    def request_text_input(self, x: float, y: float, hints: dict[str, Any] | None = None) -> None:
        """Record where the focused text widget's caret is (base units, possibly
        fractional), so the IME candidate window (firstRectForCharacterRange)
        appears next to it — aligned with the field's bottom edge even when the
        field sits at a fractional row origin."""
        moved = (float(x), float(y)) != self._input_caret
        self._input_caret = (float(x), float(y))
        char_xs = (hints or {}).get("ime_char_xs")
        self._input_char_xs = [float(v) for v in char_xs] if char_xs else None
        if self._view is not None:
            ctx = self._view.inputContext()
            if ctx is not None:
                ctx.invalidateCharacterCoordinates()
                # macOS is a *pull* model: the IME re-reads firstRectForCharacterRange
                # only when it decides its coordinates are stale. When the anchor
                # moves mid-composition — the user cycles conversion clauses with
                # left/right, so the widget re-reports the caret from *inside* the
                # setMarkedText: callback that is delivering that change — the
                # invalidate above lands while the IME is still mid-update and is
                # swallowed: it has already positioned its candidate panel for this
                # keystroke and won't re-query until its own geometry next changes
                # (pressing space to cycle candidates resizes the list, which does).
                # So the panel lags a keystroke behind the selected clause. Re-issue
                # the invalidate once the callback has unwound, on the next run-loop
                # turn, so the panel follows the clause immediately. Gated on an
                # actual move so the per-frame caret re-assertion (caret blink,
                # raw kana typing with a fixed anchor) schedules no needless work.
                if moved:
                    AppHelper.callAfter(self._reinvalidate_ime_coordinates)

    def _ime_caret_x(self, location: int) -> float:
        """Base-unit x of the caret rect for composition offset ``location`` (the
        location of a firstRectForCharacterRange: query). Uses the per-character
        layout the widget reported when it's available — so the candidate window
        anchors under the exact clause the IME is converting — and falls back to
        the single reported caret x otherwise (no composition, or a location the
        IME never gave a layout for)."""
        xs = self._input_char_xs
        if xs and location != NSNotFound:
            return xs[max(0, min(int(location), len(xs) - 1))]
        return self._input_caret[0]

    def _reinvalidate_ime_coordinates(self) -> None:
        """Deferred companion to ``request_text_input``'s invalidate (see there):
        forces the IME to re-query the caret rect on a later run-loop turn. Runs
        after the composition callback has unwound, so guard against teardown."""
        if self._view is None:
            return
        ctx = self._view.inputContext()
        if ctx is not None:
            ctx.invalidateCharacterCoordinates()

    # --- clipboard -----------------------------------------------------------

    def get_clipboard(self) -> str:
        """Plain-text contents of the real system pasteboard."""
        text = NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString)
        return str(text) if text is not None else ""

    def set_clipboard(self, text: str) -> None:
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        pb.setString_forType_(text, NSPasteboardTypeString)

    def set_clipboard_rich(
        self, text: str, *, html: str | None = None, rtf: str | None = None
    ) -> None:
        """Write plain ``text`` and any ``rtf`` / ``html`` reps to the system
        pasteboard as separate types, so a rich editor pastes with formatting
        while a plain target reads the string. Types are declared richest-first
        (RTF, then HTML, then plain); a reader picks the best it supports."""
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        types = []
        if rtf is not None:
            types.append(NSPasteboardTypeRTF)
        if html is not None:
            types.append(NSPasteboardTypeHTML)
        types.append(NSPasteboardTypeString)
        pb.declareTypes_owner_(types, None)
        if rtf is not None:
            pb.setString_forType_(rtf, NSPasteboardTypeRTF)
        if html is not None:
            pb.setString_forType_(html, NSPasteboardTypeHTML)
        pb.setString_forType_(text, NSPasteboardTypeString)

    # --- file clipboard (capability "clipboard_files") ---------------------------

    def set_clipboard_files(self, paths: list[str], cut: bool = False) -> bool:
        """Write ``paths`` as file URLs, which Finder pastes as files. macOS
        has no cut for files (Finder moves on Cmd-Opt-V), so ``cut`` is not
        written."""
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        urls = [NSURL.fileURLWithPath_(str(p)) for p in paths]
        return bool(pb.writeObjects_(urls))

    def get_clipboard_files(self):
        from ..clipboard import ClipboardFiles
        urls = NSPasteboard.generalPasteboard().readObjectsForClasses_options_(
            [NSURL], {"NSPasteboardURLReadingFileURLsOnlyKey": True})
        paths = tuple(str(u.path()) for u in (urls or ()) if u.isFileURL() and u.path())
        return ClipboardFiles(paths) if paths else None

    def clipboard_change_count(self) -> int | None:
        return int(NSPasteboard.generalPasteboard().changeCount())

    # --- pointer shape -------------------------------------------------------

    # CSS/X cursor name -> NSCursor factory selector. Names AppKit has no cursor
    # for (e.g. "wait") fall through to the default arrow rather than guess.
    _CURSORS = {
        "text": "IBeamCursor",
        "vertical-text": "IBeamCursorForVerticalLayout",
        "pointer": "pointingHandCursor",
        "crosshair": "crosshairCursor",
        "not-allowed": "operationNotAllowedCursor",
        "no-drop": "operationNotAllowedCursor",
        "grab": "openHandCursor",
        "grabbing": "closedHandCursor",
        "context-menu": "contextualMenuCursor",
        "col-resize": "resizeLeftRightCursor",
        "ew-resize": "resizeLeftRightCursor",
        "row-resize": "resizeUpDownCursor",
        "ns-resize": "resizeUpDownCursor",
        # The diagonals AppKit has and does not publish. A window resized from
        # a corner has no other honest pointer - the public map's nearest
        # neighbours name one axis and mean it - and the alternative to asking
        # for them is that every corner in every app reads as "not draggable".
        # Guarded by respondsToSelector below, so a release that withdrew them
        # gets the arrow back rather than an exception; the same pair Qt and
        # Chromium have used for this since the cursors existed.
        "nwse-resize": "_windowResizeNorthWestSouthEastCursor",
        "nw-resize": "_windowResizeNorthWestSouthEastCursor",
        "se-resize": "_windowResizeNorthWestSouthEastCursor",
        "nesw-resize": "_windowResizeNorthEastSouthWestCursor",
        "ne-resize": "_windowResizeNorthEastSouthWestCursor",
        "sw-resize": "_windowResizeNorthEastSouthWestCursor",
    }

    def set_pointer_shape(self, shape: str | None) -> None:
        """Set the real OS pointer (NSCursor) under the mouse. ``shape`` is a
        CSS/X cursor name resolved via ``_CURSORS``; ``None`` (or an unknown
        name) resets to the default arrow. The resolved cursor is applied now
        and re-asserted from the view's ``cursorUpdate_`` so AppKit's own cursor
        passes keep it. The Panel gates this on the ``pointer_shape``
        capability.

        Recorded **against the window being rendered**, and applied now only
        when the pointer is actually inside that window. Each window's Panel
        pushes a shape once per frame from its own hover state, so one shared
        slot meant the frontmost popup's I-beam and a background window's
        arrow overwrote each other every frame - a visibly flickering
        pointer. A background window still records its shape; it takes effect
        when the pointer arrives, via ``cursorUpdate_``."""
        window = self._active_win
        if window is not None and window.closed:
            return  # a frame drawn after its close: nothing would drop the record
        current, _cursor = self._pointer_cursors.get(window, (None, None))
        if shape == current:
            return
        selector = self._CURSORS.get(shape) if shape else None
        # respondsToSelector, not hasattr: the diagonal resize cursors are
        # AppKit's own and unpublished, so a release that dropped one must
        # cost this call an arrow and nothing else.
        if selector and not NSCursor.respondsToSelector_(selector):
            selector = None
        resolved = getattr(NSCursor, selector)() if selector else None
        self._pointer_cursors[window] = (shape, resolved)
        if window is not self._cursor_window:
            return
        # The named cursors are only available once NSApplication is up; guard
        # so a missing one resets to the arrow (or no-ops) rather than raising.
        cursor = resolved or NSCursor.arrowCursor()
        if cursor is not None:
            cursor.set()

    def set_post_effect(self, effect: Any | None) -> None:
        """Composite a CRT / phosphor effect over the whole window, or clear it
        with ``None`` (see ``puikit.posteffect.PostEffect``). Realized as Core
        Image *content filters* on the layer-backed view: the frame the display
        list rasterizes is run through the filter chain by AppKit before it hits
        the screen, so nothing in the render path changes. Cheap to toggle — the
        app calls this once when a theme recommends an effect. Stored so open()
        can re-attach it, and the layer keeps it across window resizes."""
        self._post_effect = None if (effect is None or effect.is_noop) else effect
        self._drop_shadow_obj = None  # rebuilt lazily for the new effect
        self._apply_post_effect()

    def set_clear_color(self, color: Any | None) -> None:
        # Set by the Panel on every render; a change repaints with that frame.
        if self._active_win is not None and self._active_win.closed:
            return  # a frame drawn after its close: nothing would drop the record
        self._clear_colors[self._active_win] = tuple(color[:3]) if color else None

    def set_background(self, background: Any | None) -> None:
        """Set the background behind the display list (see ``Backend.set_background``):
        a ``Shader`` (GPU fragment shader), a ``Wallpaper`` (static image), or
        ``None`` (solid). A shader registers a permanent redraw tick; a
        wallpaper draws once per frame (no
        tick). Idempotent to re-set (e.g. on a theme switch): a no-op / cleared
        background drops any tick and the next frame paints without it. Survives
        window resizes — the background re-fits to the live bounds."""
        self._background = None if (background is None or background.is_noop) else background
        # A GLSL-only Shader runs as a render graph where the compiler is here.
        self._background = _shader_graph.as_scene(self._background, "msl")
        if isinstance(self._background, _SCENES):
            # A new background starts from the beginning of its own clock, at full
            # rate and fully present — switching theme is itself user activity, so
            # it should not arrive mid-coast or half faded out.
            self._bg_motion.scene_set()
            self._bg_scale.reset()          # measured again, faded in (_render_scale)
        # A shader draws on the GPU into its own layer beneath the UI, so it needs
        # that layer attached (and the UI view made transparent so it shows
        # through); anything else needs it gone so the UI is opaque again.
        self._sync_shader_layer()
        # After the sync: a new scene clears the stop a failed one left behind.
        self._ensure_background_ticker()
        if self._view is not None:
            self._view.setNeedsDisplay_(True)

    def _sync_shader_layer(self) -> None:
        """Attach or detach the GPU background layer to match the active background.

        Attaching is lazy — the Metal device, renderer and layer are created the
        first time a shader background is actually set, so an app that never uses
        one pays nothing and a machine without Metal simply never gets here. On
        detach the layer is removed and the UI view goes back to being opaque, so
        the ordinary render path is byte-for-byte what it was before.
        """
        shader = self._background if isinstance(self._background, _SCENES) else None
        if shader is None:
            self._drop_shader_layer()
            return
        if not _HAS_METAL:
            return
        kind = _renderer_kind(shader)
        if self._metal is None or not isinstance(self._metal, kind):
            self._metal = kind()
            self._metal.gpu_watch.on_stop = (
                lambda: self.call_on_main_thread(self._shader_stopped_drawing))
            if not self._metal.available:
                return
        if not self._metal.set_shader(shader):
            # Compile failure: report once and leave the layer off, so the frame
            # shows the plain backdrop rather than a stale or garbage scene.
            sys.stderr.write(f"[puikit] background shader failed to compile: "
                             f"{self._metal.error}\n")
            if self._metal_layer is not None:
                self._metal_layer.removeFromSuperlayer()
                self._metal_layer = None
            return
        if self._shader_stopped:
            self._drop_shader_layer()      # the same scene set again: still failed
            return
        if self._metal_layer is None and self._container is not None:
            layer = CAMetalLayer.layer()
            layer.setDevice_(self._metal.device)
            layer.setPixelFormat_(_METAL_PIXEL_FORMAT)
            layer.setFramebufferOnly_(True)
            # The compositor, not a timer, decides when this is presented; drawing
            # is driven from the same frame tick as the UI so the two stay in step.
            # (During a live resize the present is transactional instead — see
            # _on_live_resize — and a layer born mid-drag starts that way.)
            layer.setPresentsWithTransaction_(self._in_live_resize)
            self._container.setWantsLayer_(True)
            self._container.layer().insertSublayer_atIndex_(layer, 0)
            layer.setZPosition_(-2.0)      # under everything, SceneView layers (-1) included
            self._metal_layer = layer
        if self._metal_layer is not None:
            self._metal_layer.setDevice_(self._metal.device)   # the renderer may be new
        if self._container is not None and self._container.layer() is not None:
            # The container's own layer wears the scene's backdrop color. It only
            # shows in the sliver a resize step exposes before the GPU layer's
            # next frame covers it — which used to be the window's default white,
            # the most visible thing a dark scene could flash. 0.08 grey mirrors
            # the renderer's backdrop default (_metal._rgba).
            backdrop = getattr(shader, "backdrop", None)
            if backdrop is None:
                r = g = b = 0.08
            else:
                r, g, b = (backdrop[0] / 255.0, backdrop[1] / 255.0,
                           backdrop[2] / 255.0)
            self._container.layer().setBackgroundColor_(
                NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, 1.0).CGColor())
        self._fit_shader_layer()
        self._sync_effect_layer()          # the effect's layer stays over the UI

    def _drop_shader_layer(self) -> None:
        """Detach the GPU layer, so the frame paints its own opaque backdrop."""
        if self._metal_layer is None:
            return
        self._metal_layer.removeFromSuperlayer()
        self._metal_layer = None
        # Also give up layer backing. Hosting the GPU layer requires it,
        # but leaving it on afterwards makes every *other* background pay
        # whatever it costs for the rest of the session — and quietly
        # skews any before/after comparison between kinds. Kept while the
        # effect's layer lives in it (_sync_effect_layer).
        if (self._container is not None and self._fx_layer is None and self._fg_layer is None
                and not self._scene_views):
            self._container.setWantsLayer_(False)
        self._sync_effect_layer()

    @property
    def _shader_stopped(self) -> bool:
        """Whether the active scene failed on the GPU and must not draw again."""
        return self._metal is not None and self._metal.gpu_watch.stopped is not None

    def _shader_stopped_drawing(self) -> None:
        """The scene failed on the GPU (``GpuWatch.on_stop``, hopped to the main
        thread): show the plain backdrop instead of a frozen or garbage frame. The
        tick parks itself on its next turn. A new scene set by the time this runs
        has cleared the stop and keeps its layer."""
        if not self._shader_stopped:
            return
        self._drop_shader_layer()
        if self._view is not None:
            self._view.setNeedsDisplay_(True)

    def _fit_shader_layer(self) -> None:
        """Match the GPU layer to the container's size in *pixels* (the layer is
        addressed in device pixels, the view in points), so the shader gets the
        real resolution on a Retina display and re-fits across a resize."""
        if self._metal_layer is None or self._container is None:
            return
        bounds = self._container.bounds()
        scale = self._window.backingScaleFactor() if self._window is not None else 1.0
        # A shader's cost is per pixel, so a scene that declares itself soft enough
        # renders below native resolution and lets the compositor scale it up — on a
        # Retina display that is the difference between affordable and not.
        background = self._background
        shader_scale = (background.render_scale(scale) if isinstance(background, _SCENES)
                        else getattr(background, "resolution_scale", 1.0))
        # What the scene is told one point is worth (BackgroundUniforms.pixel_scale).
        self._shader_pixel_scale = scale * shader_scale
        # Implicit actions off: this layer is app-managed (not view-managed), so a
        # bare setFrame_ would be animated over CA's default quarter second — a
        # layer chasing the window edge through a resize, blank behind it. The
        # geometry must land in this transaction, not ease toward it.
        if CATransaction is not None:
            CATransaction.begin()
            CATransaction.setDisableActions_(True)
        try:
            self._metal_layer.setFrame_(bounds)
            self._metal_layer.setContentsScale_(scale)
            self._metal_layer.setDrawableSize_(
                NSMakeSize(max(1.0, bounds.size.width * scale * shader_scale),
                           max(1.0, bounds.size.height * scale * shader_scale)))
        finally:
            if CATransaction is not None:
                CATransaction.commit()

    def set_surface_opacity(self, opacity: float) -> None:
        """Set the opacity of UI surface fills so a wallpaper shows through (see the
        base ``Backend.set_surface_opacity``). Clamped to ``0``..``1`` and read by
        ``_ui_fill_alpha`` per fill. Background-agnostic: it does not start or stop an
        animation's tick (``set_background`` owns that) — a static wallpaper needs no
        tick — so a lone repaint applies the new value."""
        self._surface_opacity = 0.0 if opacity < 0.0 else 1.0 if opacity > 1.0 else float(opacity)
        if self._view is not None:
            self._view.setNeedsDisplay_(True)

    @property
    def has_wallpaper(self) -> bool:
        """True while any background (animation or image) is set (see
        ``Backend.has_wallpaper``) — a ``reveal_mode="transparent"`` pane then drops
        its fill regardless of the surface opacity, so the background shows at full
        strength even at ``opacity == 1``."""
        return self._background is not None

    def _background_tick(self) -> bool:
        """Frame callback for an animation background: request a redraw each frame
        while one is active, else return False to unregister (a bare tick callback
        does not itself trigger a repaint — see _on_animation_tick — so it must ask).
        A static wallpaper never registers this, so it does not spin the timer."""
        background = self._background
        if not isinstance(background, _SCENES) or self._shader_stopped:
            self._bg_running = False
            return False
        now = time.monotonic()
        if not self._bg_from_ui and now - self._bg_ui_drawn_at < _BG_WITH_UI_GAP_S:
            return True     # a UI frame drew it just now (_background_with_ui)
        # The fade and rate ease toward their targets and the clock advances by
        # what was animated (SceneMotion.step: why a dissolving scene keeps its
        # speed, why dt is clamped, why reduced motion never fades).
        fade_target = self._bg_motion.step(now, background, self._bg_user_active(now),
                                           self.reduced_motion, _BG_RAMP_UP, _BG_RAMP_DOWN,
                                           fade_target=self._bg_fade_target(now))

        # A shader owns its own layer *behind* the UI, so advancing it does not
        # touch a single UI pixel — draw straight into that layer and leave the
        # view alone. Marking the view dirty instead would repaint the entire file
        # manager 60 times a second purely to move a background, which measured
        # ~8ms/frame of pure waste.
        #
        # Drawn *before* the park check below, unlike the rate-only version this
        # replaces: the frame that stays on screen has to be the settled one, and
        # for a fading scene that is the empty frame, not the last one with the
        # scene still in it.
        drawn = self._render_shader(background, now)

        if self._bg_motion.settled(fade_target) and _params_settled(self._metal):
            # Fully coasted and fully resolved: drop the callback so the frame
            # timer can fall back to the idle rate (or stop). The frame just drawn
            # stays on screen — the shader's layer keeps its last drawable — so
            # parking leaves either the frozen scene or the bare backdrop,
            # whichever the scene asked for. _dispatch re-arms on the next input.
            #
            # A frame the compositor refused a drawable for is retried rather than
            # parked on, since the layer would keep the frame before it. Bounded,
            # because a window that can never get a drawable must not hold the
            # timer open forever — the point of parking is the battery.
            if drawn or self._bg_park_retries >= _BG_PARK_RETRIES:
                self._bg_motion.park()
                return False
            self._bg_park_retries += 1
            return True
        self._bg_park_retries = 0
        return True

    def _bg_user_active(self, now: float) -> bool:
        """Whether the app is being *used*: the window holds focus and input was
        recent. An animation the user cannot see (another app is front) or has
        walked away from is pure battery drain. Mirrors ``_roll_user_active``."""
        window = self._window
        if window is not None and not window.isKeyWindow():
            return False
        return (now - self._last_input_time) < _BG_IDLE_TIMEOUT

    @property
    def _bg_dissolves(self) -> bool:
        """True when the active scene answers an idle park by dissolving away
        rather than freezing (``Shader.idle == "fade"``), and reduced motion is not
        overriding that. Decides which of the two rate rules ``_background_tick``
        follows — the coast-down ramp, or full speed until gone."""
        background = self._background
        return (isinstance(background, _SCENES) and background.fades_when_idle
                and not self.reduced_motion)

    def _bg_target(self, now: float) -> float:
        """The rate a *freezing* scene should be heading toward: full while the app
        is being used, zero once it is not.

        Only consulted when the scene is not dissolving (see ``_bg_dissolves``),
        because coasting to a halt is what a freeze resolves *to* — the ramp is
        there so the last frame is arrived at rather than cut to. A dissolving
        scene has no such frame to arrive at and keeps full speed instead.

        Reduced motion targets zero through this same ramp whatever the scene says:
        it decelerates to a stop and holds its last frame as a still backdrop.
        """
        if self.reduced_motion:
            return 0.0
        return 1.0 if self._bg_user_active(now) else 0.0

    def _bg_fade_target(self, now: float) -> float:
        """How present the scene should be heading toward: full unless it declares
        ``idle="fade"`` and the app has gone idle, in which case zero.

        Two things deliberately do *not* fade. A scene with the default
        ``idle="freeze"`` never does — its last frame is a composed image worth
        keeping. And reduced motion never does, however the scene is marked: it is
        not idleness, the user is still there, and a slow dissolve is exactly the
        motion the setting asks to be rid of. Its rest state is the still frame,
        which is why this rides a separate ramp from ``_bg_target`` rather than
        reusing the rate.
        """
        background = self._background
        if not isinstance(background, _SCENES) or not background.fades_when_idle:
            return 1.0
        if self.reduced_motion:
            return 1.0
        return 1.0 if self._bg_user_active(now) else 0.0

    def _on_reduced_motion_changed(self) -> None:
        """Re-arm the ticker so the change is acted on now: turning reduced motion
        *on* needs a tick to ramp the scene down (it may have been parked), and
        turning it *off* needs one to ramp back up. Re-applying the post effect
        starts or stops its rolling band to match."""
        self._ensure_background_ticker()
        self._ensure_foreground_ticker()
        self._apply_post_effect()

    @property
    def _live_post_effect(self) -> Any | None:
        """The stored effect as it should actually be composited *right now* —
        stripped of its moving parts while reduced motion is on (see
        ``PostEffect.without_motion``). The stored value is left untouched, so
        turning the setting back off restores the full effect without the app
        re-issuing it."""
        effect = self._post_effect
        if effect is None or not self.reduced_motion:
            return effect
        return effect.without_motion()

    # The background's motion (clock, rate, fade, seeds, tick state) lives in
    # a SceneMotion (_scene_motion), shared with the foreground's; these names
    # stay as they were for the code, the tests and the tools that read them.
    _bg_clock = _motion_alias("clock")
    _bg_rate = _motion_alias("rate")
    _bg_fade = _motion_alias("fade")
    _bg_seeds = _motion_alias("seeds")
    _bg_running = _motion_alias("running")
    _bg_last_tick = _motion_alias("last_tick")
    _bg_park_retries = _motion_alias("park_retries")

    _bg_from_ui = False
    _bg_ui_drawn_at = 0.0

    def _background_with_ui(self) -> None:
        """Draw the background's frame first thing in a UI frame.

        The scene is the GPU's work and the UI's raster the CPU's, so a frame
        kicked off here is rendered while present() rasterizes the UI, and the
        two reach the screen together. The animation timer draws it only
        between UI frames (_BG_WITH_UI_GAP_S). Before this the timer alone drew
        it, and a scrolling UI held the main thread so much of each refresh
        that the timer, which never catches up on a missed fire, drew 20-26
        frames a second at uneven gaps; drawn with the UI it keeps 48-57 at
        an even 16.7 ms, with no cost to the UI (xefm#1034,
        docs/frame_timing.md). A parked scene stays parked: a UI frame does
        not wake it."""
        if not self._bg_running:
            return
        self._bg_from_ui = True
        try:
            if self._background_tick():
                self._bg_ui_drawn_at = time.monotonic()
        except Exception as e:   # noqa: BLE001 - a background must not break a frame
            logging.getLogger(__name__).error(f"background frame failed: {e}")
        finally:
            self._bg_from_ui = False

    def _ensure_background_ticker(self) -> None:
        """Re-arm the background tick if it parked itself while idle. Cheap to call
        on every input: returns immediately once running."""
        if (self._bg_running or not isinstance(self._background, _SCENES)
                or self._shader_stopped):
            return
        # The first dt is from now, not the whole idle stretch.
        self._bg_motion.arm(time.monotonic())
        self.request_animation_ticks(self._background_tick)

    # --- the foreground: a scene over everything --------------------------------
    #
    # Back to front the window is background (the shader's layer), UI (the
    # view), post effect (_fx_layer) and foreground: a CAMetalLayer at the top
    # of the container, not opaque, its frames cleared to transparent and the
    # scene's premultiplied colour composited over all of it. It runs as the
    # background does - its own SceneMotion and ScaleCalibration, drawn with
    # each UI frame and by its tick between them, parked when idle - and takes
    # no input (a layer is not in the view hierarchy's hit testing).

    def set_foreground(self, scene: Any | None) -> None:
        """See ``Backend.set_foreground``."""
        scene = scene if isinstance(scene, _SCENES) and not scene.is_noop else None
        scene = _shader_graph.as_scene(scene, "msl")
        self._foreground = scene
        if scene is not None:
            self._fg_motion.scene_set()
            self._fg_scale.reset()
        self._sync_foreground_layer()
        self._ensure_foreground_ticker()

    def set_scene_params(self, layer: str, transition: "float | None" = None,
                         **values: Any) -> None:
        """See ``Backend.set_scene_params``: the running graph scene's
        parameters change, and a parked scene wakes until they settle."""
        if layer not in ("background", "foreground"):
            raise ValueError(f"layer is background or foreground, not {layer!r}")
        bg = layer == "background"
        scene = self._background if bg else self._foreground
        renderer = self._metal if bg else self._fg_metal
        if not isinstance(scene, Scene):
            return                          # no scene there: nothing to change
        if scene.graph is None:
            raise ValueError(f"the {layer} scene is a draw, which has no parameters")
        state = getattr(renderer, "params", None)
        if state is None:
            return                          # not running (no Metal, or it stopped)
        state.set(values, transition)
        if self.reduced_motion:
            state.jump()                    # no easing under reduced motion
        if bg:
            self._ensure_background_ticker()
        else:
            self._ensure_foreground_ticker()

    def set_scene_budget(self, background: float = 0.25, foreground: float = 0.25) -> None:
        """See ``Backend.set_scene_budget``."""
        self._bg_scale.set_budget(background)
        self._fg_scale.set_budget(foreground)

    def _sync_foreground_layer(self) -> None:
        scene = self._foreground
        if scene is None or not _HAS_METAL or CAMetalLayer is None:
            self._drop_foreground_layer()
            return
        kind = _renderer_kind(scene)
        if self._fg_metal is None or not isinstance(self._fg_metal, kind):
            self._fg_metal = kind()
            self._fg_metal.transparent = True
            if kind is MetalSceneRenderer:
                # A Scene whose draw raised leaves nothing over the UI rather
                # than its last frame frozen there.
                self._fg_metal.gpu_watch.on_stop = (
                    lambda: self.call_on_main_thread(self._drop_foreground_layer))
            if not self._fg_metal.available:
                self._fg_metal = None
                return
        if not self._fg_metal.set_shader(scene):
            sys.stderr.write(f"[puikit] foreground shader failed to compile: "
                             f"{self._fg_metal.error}\n")
            self._drop_foreground_layer()
            return
        if self._fg_layer is None and self._container is not None:
            layer = CAMetalLayer.layer()
            layer.setDevice_(self._fg_metal.device)
            layer.setPixelFormat_(_METAL_PIXEL_FORMAT)
            layer.setFramebufferOnly_(True)
            layer.setOpaque_(False)
            layer.setPresentsWithTransaction_(self._in_live_resize)
            layer.setZPosition_(20.0)          # over the UI and the effect's layer
            self._container.setWantsLayer_(True)
            self._container.layer().addSublayer_(layer)
            self._fg_layer = layer
        if self._fg_layer is not None:
            self._fg_layer.setDevice_(self._fg_metal.device)   # the renderer may be new
        self._fit_foreground_layer()

    # --- SceneView (draw_scene_view) ------------------------------------------------
    # Each view gets a CAMetalLayer in the container, just under the UI view's
    # layer (over a shader background's), framed to the view's rect. present()
    # draws them before the UI is rasterized, and the raster clears the view's
    # rect to transparent (_render_scene_hole), so the layer shows through there
    # and anything the UI draws later in the list - a popup, a menu - covers it.
    # The hole is cut under the current clip, so a view scrolled half out of
    # its pane shows only the half that is in.

    def _scene_views_animating(self) -> bool:
        """Whether a SceneView on screen redraws every frame (the frame timer's rate)."""
        return any(e["view"].moving and e["view"].error is None
                   for e in self._scene_views.values())

    def _scene_views_with_ui(self) -> None:
        animating = self._scene_views_animating()
        self._update_scene_views()
        if self._scene_views_animating() != animating:
            self._ensure_animation_timer()     # to 60fps, or back to the idle rate

    def _update_scene_views(self) -> None:
        ops = [c for c in self._front if c[0] == "scene_view"]
        live = {id(c[5]) for c in ops}
        for key in [k for k in self._scene_views if k not in live]:
            self._scene_views.pop(key)["layer"].removeFromSuperlayer()
        if not ops or self._container is None or not _HAS_METAL or CAMetalLayer is None:
            return
        if self._gpu_device is None:
            from ..gpu._metal import MetalDevice
            try:
                self._gpu_device = MetalDevice()
            except Exception as e:  # no device: the views stay empty, said once
                sys.stderr.write(f"[puikit] SceneView has no Metal device: {e}\n")
                self._gpu_device = False
        if not self._gpu_device:
            return
        self._container.setWantsLayer_(True)
        root = self._container.layer()
        scale = self._window.backingScaleFactor() if self._window is not None else 1.0
        now = time.monotonic()
        gap = self._scene_view_gap()
        # One transaction for the geometry and the frames: while the window is
        # resized live, the layers present with it (presentsWithTransaction,
        # as the shader background does), so a view's new size, place and
        # picture land in the commit that moves the window edge.
        if CATransaction is not None:
            CATransaction.begin()
            CATransaction.setDisableActions_(True)
        try:
            for _, x, y, w, h, view in ops:
                entry = self._scene_views.get(id(view))
                if entry is None:
                    layer = CAMetalLayer.layer()
                    layer.setDevice_(self._gpu_device._device)
                    layer.setPixelFormat_(_METAL_PIXEL_FORMAT)
                    layer.setFramebufferOnly_(True)
                    # Ordered by zPosition, as the effect and foreground layers
                    # are: under the UI view's layer (0), over a shader
                    # background (-2). AppKit adds the view's layer when it
                    # likes, so sublayer order alone would not hold.
                    layer.setZPosition_(-1.0)
                    entry = self._scene_views[id(view)] = {"view": view, "layer": layer,
                                                         "depth": None, "size": None,
                                                         "drawn_at": 0.0}
                layer = entry["layer"]
                if layer.superlayer() is not root:
                    # New, or the container's layer was replaced.
                    layer.removeFromSuperlayer()
                    root.addSublayer_(layer)
                if bool(layer.presentsWithTransaction()) != self._in_live_resize:
                    layer.setPresentsWithTransaction_(self._in_live_resize)
                rect = self._view.convertRect_toView_(self._unit_rect(x, y, w, h),
                                                      self._container)
                layer.setFrame_(rect)
                layer.setContentsScale_(scale)
                size = (max(1.0, round(rect.size.width * scale)),
                        max(1.0, round(rect.size.height * scale)))
                resized = size != entry["size"]
                if resized:
                    entry["size"] = size
                    layer.setDrawableSize_(NSMakeSize(*size))
                # A frame drawn sooner than the display can show the last one
                # waits in nextDrawable, on this thread, for a drawable to come
                # free - an event's render and the tick's in the same refresh,
                # every step of a live resize. So one is skipped then, unless
                # the size changed (the picture would stretch until the next).
                if resized or now - entry["drawn_at"] >= gap:
                    if self._draw_scene_view(entry, scale, wait=self._in_live_resize):
                        entry["drawn_at"] = now
        finally:
            if CATransaction is not None:
                CATransaction.commit()

    def _scene_view_gap(self) -> float:
        """Least seconds between two frames of a view: most of a display
        refresh, and while a live resize steps, a 30fps beat for frames that
        do not change size (the steps draw the ones that do)."""
        if self._in_live_resize:
            return 1 / 30
        fps = 60.0
        screen = self._window.screen() if self._window is not None else None
        if screen is not None and hasattr(screen, "maximumFramesPerSecond"):
            fps = float(screen.maximumFramesPerSecond()) or 60.0
        return 0.7 / fps

    def _draw_scene_view(self, entry: dict, scale: float, wait: bool = False) -> bool:
        """One frame of one view: its draw into the layer's next drawable.
        ``wait`` presents with the transaction (a live resize). Whether a
        frame was drawn."""
        from ..gpu._metal import Texture
        view, layer, device = entry["view"], entry["layer"], self._gpu_device
        if view.error is not None:
            return False
        drawable = layer.nextDrawable()
        if drawable is None:
            return False
        color = Texture.wrap(drawable.texture(), "bgra8unorm")
        depth = None
        if view.depth:
            depth = entry["depth"]
            if depth is None or (depth.width, depth.height) != (color.width, color.height):
                depth = entry["depth"] = device.create_texture(
                    color.width, color.height, "depth32float", ("render",))
        encoder = device.create_command_encoder()
        if not view.render_frame({"device": device, "encoder": encoder, "color": color,
                                  "depth": depth, "width": color.width,
                                  "height": color.height, "scale": scale}):
            # The view shows its error from the next render on, without a layer.
            self._scene_views.pop(id(view), None)
            layer.removeFromSuperlayer()
            if self._view is not None:
                self._view.setNeedsDisplay_(True)
            return False
        if wait:
            encoder.mtl.commit()
            encoder.mtl.waitUntilScheduled()
            drawable.present()
        else:
            encoder.mtl.presentDrawable_(drawable)
            device.submit(encoder)
        return True

    def _render_scene_hole(self, x: float, y: float, w: float, h: float, view: Any) -> None:
        """Clear the view's rect to transparent, so its layer shows."""
        if id(view) not in self._scene_views:
            return
        context = NSGraphicsContext.currentContext()
        context.setCompositingOperation_(NSCompositingOperationCopy)
        NSColor.clearColor().setFill()
        NSRectFill(self._unit_rect(x, y, w, h))
        context.setCompositingOperation_(NSCompositingOperationSourceOver)

    def _drop_foreground_layer(self) -> None:
        if self._fg_layer is None:
            return
        self._fg_layer.removeFromSuperlayer()
        self._fg_layer = None

    def _fit_foreground_layer(self) -> None:
        """Size the layer's drawable to the container in pixels at the scene's
        scale (as _fit_shader_layer does for the background)."""
        if self._fg_layer is None or self._container is None:
            return
        if self._fg_layer.superlayer() is not self._container.layer():
            # The container's layer was replaced: the layer goes into the new one.
            self._fg_layer.removeFromSuperlayer()
            self._container.setWantsLayer_(True)
            self._container.layer().addSublayer_(self._fg_layer)
        bounds = self._container.bounds()
        scale = self._window.backingScaleFactor() if self._window is not None else 1.0
        scene = self._foreground
        shader_scale = scene.render_scale(scale) if scene is not None else 1.0
        self._fg_pixel_scale = scale * shader_scale
        if CATransaction is not None:
            CATransaction.begin()
            CATransaction.setDisableActions_(True)
        try:
            self._fg_layer.setFrame_(bounds)
            self._fg_layer.setContentsScale_(scale)
            self._fg_layer.setDrawableSize_(
                NSMakeSize(max(1.0, bounds.size.width * scale * shader_scale),
                           max(1.0, bounds.size.height * scale * shader_scale)))
        finally:
            if CATransaction is not None:
                CATransaction.commit()

    def _foreground_fraction(self, now: float) -> "tuple[float | None, bool]":
        """The foreground's measured fraction this frame, and whether it is
        changing (as _shader_fraction, for the foreground's own calibration)."""
        scene, cal, metal, layer = self._foreground, self._fg_scale, self._fg_metal, self._fg_layer
        size = layer.drawableSize()
        key = (round(size.width), round(size.height))
        if key != self._fg_size_seen:
            self._fg_size_seen, self._fg_size_since = key, now
        if now - self._fg_size_since >= _BG_SCALE_SETTLE and metal.settled:
            cal.begin((id(scene), key), fade_in=cal.pending or cal.key[0] != id(scene), now=now,
                      adaptive=getattr(scene, "adaptive_scale", True))
        rate = float(getattr(scene, "frame_rate", 0.0) or 0.0) or 60.0
        timings = metal.gpu_watch.take_timings()
        metal.timed = cal.measuring
        if cal.measuring:
            decided = False
            for f, ms in timings:
                decided = cal.record(ms, rate, now, fraction=f) or decided
            if not timings:
                decided = cal.record(None, rate, now)
            if decided:
                logging.getLogger(__name__).debug("foreground scale %.2f", cal.factor)
        opacity = cal.opacity(now)
        if abs(float(layer.opacity()) - opacity) > 1e-3:
            if CATransaction is not None:
                CATransaction.begin()
                CATransaction.setDisableActions_(True)
            layer.setOpacity_(opacity)
            if CATransaction is not None:
                CATransaction.commit()
        if cal.pending:
            return None, False
        fraction = cal.fraction(now)
        return fraction, cal.busy or abs(fraction - cal.factor) > 1e-4

    def _render_foreground(self, now: float) -> bool:
        """Draw one frame of the foreground onto its layer (as _render_shader
        does the background's). Returns whether it reached the layer."""
        if self._fg_metal is None or self._fg_layer is None or self._foreground is None:
            return True
        fraction, changing = self._foreground_fraction(now)
        if fraction is None:
            return True
        layer = self._fg_layer
        rect = self._part_rect(layer, fraction)
        sync = changing or self._in_live_resize or rect != self._fg_contents_rect
        if sync != bool(layer.presentsWithTransaction()):
            layer.setPresentsWithTransaction_(sync)
        if CATransaction is not None:
            CATransaction.begin()
            CATransaction.setDisableActions_(True)
        try:
            if rect != self._fg_contents_rect:
                self._fg_contents_rect = rect
                layer.setContentsRect_(rect)
            motion = self._fg_motion
            return self._fg_metal.render_to_layer(
                layer, motion.clock, _smoothstep(motion.fade), wait=sync,
                seed=motion.seeds.seed, seed_prev=motion.seeds.prev, seed_mix=motion.seeds.mix,
                pixel_scale=self._fg_pixel_scale * fraction, fraction=fraction, force=changing)
        finally:
            if CATransaction is not None:
                CATransaction.commit()

    def _foreground_tick(self) -> bool:
        """The foreground's frame callback (as _background_tick): ease, advance,
        draw, and park once settled."""
        scene = self._foreground
        if scene is None or (self._fg_metal is not None and self._fg_metal.gpu_watch.stopped is not None):
            self._fg_motion.running = False
            return False
        now = time.monotonic()
        if not self._fg_from_ui and now - self._fg_ui_drawn_at < _BG_WITH_UI_GAP_S:
            return True     # a UI frame drew it just now (_foreground_with_ui)
        motion = self._fg_motion
        fade_target = motion.step(now, scene, self._bg_user_active(now), self.reduced_motion,
                                  _BG_RAMP_UP, _BG_RAMP_DOWN)
        drawn = self._render_foreground(now)
        if motion.settled(fade_target) and _params_settled(self._fg_metal):
            if drawn or motion.park_retries >= _BG_PARK_RETRIES:
                motion.park()
                return False
            motion.park_retries += 1
            return True
        motion.park_retries = 0
        return True

    def _foreground_with_ui(self) -> None:
        """Draw the foreground's frame first thing in a UI frame, as the
        background's (_background_with_ui)."""
        if not self._fg_motion.running:
            return
        self._fg_from_ui = True
        try:
            if self._foreground_tick():
                self._fg_ui_drawn_at = time.monotonic()
        except Exception as e:   # noqa: BLE001 - a foreground must not break a frame
            logging.getLogger(__name__).error(f"foreground frame failed: {e}")
        finally:
            self._fg_from_ui = False

    def _ensure_foreground_ticker(self) -> None:
        if self._fg_motion.running or self._foreground is None or self._fg_layer is None:
            return
        self._fg_motion.arm(time.monotonic())
        self.request_animation_ticks(self._foreground_tick)

    def _apply_post_effect(self) -> None:
        """(Re)attach the stored effect's filter chain to the view. Safe to call
        with no view yet (open() calls it again) or without Core Image."""
        self._sync_roll()  # start/stop the rolling-band animation (view-independent)
        if self._view is None or not _HAS_COREIMAGE:
            return
        filters = _build_ci_filters(self._live_post_effect)
        # layerUsesCoreImageFilters lets a layer-backed NSView run CI filters over
        # its own drawn content; contentFilters is that chain (empty = cleared).
        self._view.setWantsLayer_(True)
        self._view.setLayerUsesCoreImageFilters_(True)
        self._view.setContentFilters_(filters)
        self._view.setNeedsDisplay_(True)
        self._sync_effect_layer()

    # --- the post effect's layer over the UI ------------------------------------
    #
    # The window, back to front: the background (the shader's layer), the UI
    # (the view), the post effect, the foreground. A post effect belongs to the
    # UI's side: each part is realized as cheaply as the backend can - the
    # colour filters (tint / glow / bloom) on the view itself, the scanlines,
    # vignette and roll band in this layer, over the UI and the background, as
    # they were when painted into the UI and in the order Windows draws them.
    # Core Animation composites it; the UI is not drawn again when a band
    # moves. A foreground goes over it.

    def _sync_effect_layer(self) -> None:
        """Build, refit or drop the effect's layer to match the live effect and
        the container's size. Cheap; called on effect changes, resizes and when
        the background's layer comes or goes."""
        effect = self._live_post_effect
        container = self._container
        wants = (effect is not None and container is not None and _HAS_QUARTZ
                 and (effect.scanline > 0 or effect.vignette > 0 or effect.roll > 0))
        if not wants:
            if self._fx_layer is not None:
                self._fx_layer.removeFromSuperlayer()
            self._fx_layer, self._fx_parts = None, {}
            return
        from Quartz import CALayer
        CATransaction.begin()
        CATransaction.setDisableActions_(True)
        try:
            if self._fx_layer is not None and (
                    container.layer() is None
                    or self._fx_layer.superlayer() is not container.layer()):
                # The container's layer was replaced (layer backing given up and
                # taken again): build the effect's layer anew in the new one.
                self._fx_layer.removeFromSuperlayer()
                self._fx_layer, self._fx_parts = None, {}
            if self._fx_layer is None:
                container.setWantsLayer_(True)
                layer = CALayer.layer()
                layer.setZPosition_(10.0)          # above the UI view's layer (a foreground: higher)
                container.layer().addSublayer_(layer)
                self._fx_layer, self._fx_parts = layer, {}
            bounds = container.bounds()
            self._fx_layer.setFrame_(bounds)
            w, h = bounds.size.width, bounds.size.height
            self._fx_scanlines(effect.scanline, w, h)
            self._fx_vignette(effect.vignette, w, h)
            self._fx_band(effect if effect.roll > 0 else None, w, h)
        finally:
            CATransaction.commit()

    def _fx_part(self, name: str, make: Any) -> Any:
        part = self._fx_parts.get(name)
        if part is None:
            part = self._fx_parts[name] = make()
            self._fx_layer.addSublayer_(part)
        return part

    def _fx_drop(self, name: str) -> None:
        part = self._fx_parts.pop(name, None)
        if part is not None:
            part.removeFromSuperlayer()

    def _fx_scanlines(self, strength: float, w: float, h: float) -> None:
        """Dark rows every ``_SCANLINE_PERIOD`` points from the top, half the
        period tall, at ``strength`` (at most 0.7) opacity: one row repeated."""
        if strength <= 0:
            self._fx_drop("scan")
            return
        from Quartz import CALayer, CAReplicatorLayer, CATransform3DMakeTranslation
        rep_ = self._fx_part("scan", CAReplicatorLayer.layer)
        rep_.setFrame_(((0.0, 0.0), (w, h)))
        line_h = _SCANLINE_PERIOD / 2.0
        if not rep_.sublayers():
            rep_.addSublayer_(CALayer.layer())
        row = rep_.sublayers()[0]
        row.setFrame_(((0.0, h - line_h), (w, line_h)))   # the top row (y grows up)
        row.setBackgroundColor_(_cg_rgba(0.0, 0.0, 0.0, min(strength, 0.7)))
        rep_.setInstanceCount_(int(math.ceil(h / _SCANLINE_PERIOD)) + 1)
        rep_.setInstanceTransform_(CATransform3DMakeTranslation(0.0, -_SCANLINE_PERIOD, 0.0))

    def _fx_vignette(self, strength: float, w: float, h: float) -> None:
        """Darken toward the edges on an ellipse fitting the window: clear out to
        ``_VIGNETTE_INNER``, ``strength`` black by ``_VIGNETTE_OUTER`` (radii in
        half-extents, so every edge midpoint dims alike and the corners most)."""
        if strength <= 0:
            self._fx_drop("vignette")
            return
        from Quartz import CAGradientLayer
        g = self._fx_part("vignette", CAGradientLayer.layer)
        g.setFrame_(((0.0, 0.0), (w, h)))
        g.setType_("radial")
        g.setStartPoint_((0.5, 0.5))
        reach = 0.5 + 0.5 * _VIGNETTE_OUTER               # unit space: 0.5 = the edge
        g.setEndPoint_((reach, reach))
        g.setColors_([_cg_rgba(0.0, 0.0, 0.0, 0.0), _cg_rgba(0.0, 0.0, 0.0, min(strength, 1.0))])
        g.setLocations_([_VIGNETTE_INNER / _VIGNETTE_OUTER, 1.0])

    def _fx_band(self, effect: Any, w: float, h: float) -> None:
        """The roll band: a gradient _ROLL_BAND_H points tall following the
        _roll_falloff profile, parked below the window between rolls; a roll
        moves it with a Core Animation animation (_fx_roll)."""
        if effect is None:
            self._fx_drop("band")
            return
        from Quartz import CAGradientLayer
        g = self._fx_part("band", CAGradientLayer.layer)
        r, gr, b = (min(255, c + 110) / 255.0 for c in (effect.tint or (170, 255, 185))[:3])
        peak = effect.roll * 0.9
        g.setColors_([_cg_rgba(r, gr, b, 0.0), _cg_rgba(r, gr, b, peak), _cg_rgba(r, gr, b, 0.0)])
        g.setLocations_([0.0, _ROLL_PEAK, 1.0])
        g.setStartPoint_((0.5, 1.0))                       # the band's top (y grows up)
        g.setEndPoint_((0.5, 0.0))
        g.setBounds_(((0.0, 0.0), (w, _ROLL_BAND_H)))
        g.setPosition_((w / 2.0, -_ROLL_BAND_H))           # parked out of sight

    def _fx_roll(self, duration: float) -> None:
        """Sweep the band from just above the top to just below the bottom
        (_roll_band_top's path) over ``duration`` seconds, linearly."""
        band = self._fx_parts.get("band")
        if band is None or self._container is None:
            return
        from Quartz import CABasicAnimation
        h = self._container.bounds().size.height
        # Centre y in a y-up layer for a band top at t (y-down): h - t - band/2.
        start = h - _roll_band_top(0.0, h, _ROLL_BAND_H) - _ROLL_BAND_H / 2.0
        end = h - _roll_band_top(1.0, h, _ROLL_BAND_H) - _ROLL_BAND_H / 2.0
        from Foundation import NSNumber
        anim = CABasicAnimation.animationWithKeyPath_("position.y")
        # NSNumbers, not Python floats: a bridged float is not something Core
        # Animation interpolates - the band stayed where it was parked.
        anim.setFromValue_(NSNumber.numberWithDouble_(start))
        anim.setToValue_(NSNumber.numberWithDouble_(end))
        anim.setDuration_(duration)
        band.addAnimation_forKey_(anim, "roll")

    def _sync_roll(self) -> None:
        """Start or stop the rolling-band animation to match the active effect.
        The ticker (see _crt_roll_tick) schedules rolls and drives the per-frame
        redraw while one sweeps; it also parks itself when the app goes idle and
        is re-armed from _dispatch on the next input (see _ensure_roll_ticker)."""
        effect = self._live_post_effect  # no roll at all under reduced motion
        wants = effect is not None and effect.roll > 0
        if wants:
            if self._crt_roll is None:
                self._crt_roll = {"active": False, "start": 0.0, "duration": 0.0,
                                  "next": 0.0}
            self._ensure_roll_ticker()
        else:
            # The tick callback unregisters itself once _crt_roll is None; clearing
            # it also stops _render_into_view from drawing the band.
            self._crt_roll = None

    def _ensure_roll_ticker(self) -> None:
        """Register the roll frame-callback if the effect wants a roll and it is
        not already running. Reschedules the next roll from now, so resuming after
        an idle stretch doesn't fire one instantly. A no-op (returns early) while
        the ticker is already registered, so it's cheap to call on every input."""
        if self._crt_roll is None or self._crt_roll_tick in self._tick_callbacks:
            return
        self._crt_roll["next"] = time.monotonic() + random.uniform(*_ROLL_GAP)
        self.request_animation_ticks(self._crt_roll_tick)

    def _roll_user_active(self, now: float) -> bool:
        """Whether the app is actively in use: its window is key AND the last input
        was recent. Gates *starting* a roll, not finishing one."""
        win = self._window
        if win is None or not win.isKeyWindow():
            return False
        return (now - self._last_input_time) < _ROLL_IDLE_TIMEOUT

    def _crt_roll_tick(self) -> bool:
        """Frame callback: advance an in-flight roll to completion, else start one
        only while the app is actively used. Returns False to unregister — when the
        effect no longer wants a roll, or when idle (to drop the timer; _dispatch
        re-arms on the next input)."""
        roll = self._crt_roll
        if roll is None:
            return False
        now = time.monotonic()
        if roll["active"]:
            # An in-flight roll always finishes its sweep, even if the user goes
            # idle or the window deactivates mid-roll.
            # Core Animation moves the band (_fx_roll): nothing to redraw.
            if now - roll["start"] >= roll["duration"]:
                roll["active"] = False
                roll["next"] = now + random.uniform(*_ROLL_GAP)
            return True
        if not self._roll_user_active(now):
            return False  # park the ticker while idle/inactive; _dispatch re-arms
        if now >= roll["next"]:
            roll["active"] = True
            roll["start"] = now
            roll["duration"] = random.uniform(*_ROLL_DUR)
            self._fx_roll(roll["duration"])
        return True

    def _roll_active(self) -> bool:
        return self._crt_roll is not None and self._crt_roll["active"]

    def open_url(self, url: str) -> bool:
        """Open ``url`` via the workspace: an http(s) URL in the default browser,
        anything else (a bare path) as a file URL in its default app."""
        ns = NSURL.URLWithString_(url)
        if ns is None or ns.scheme() is None:
            ns = NSURL.fileURLWithPath_(url)
        return bool(NSWorkspace.sharedWorkspace().openURL_(ns))

    # --- share sheet (capability "os_share") ---------------------------------

    def share_files(self, paths: list[str], anchor: Any = None) -> bool:
        """Show ``NSSharingServicePicker`` for ``paths`` (file URLs), popping
        out of the ``anchor`` rect (base units) of the window in front, or out
        of its middle. The picker is asynchronous: it is kept referenced until
        the next one, and the service the user picks sends the files."""
        from AppKit import NSSharingServicePicker

        view = self._target_view()
        if view is None:
            return False
        urls = [NSURL.fileURLWithPath_(str(p)) for p in paths]
        if anchor is not None:
            x, y, w, h = anchor
            rect = NSMakeRect(x * self._base_w, y * self._base_h,
                              max(1.0, w * self._base_w), max(1.0, h * self._base_h))
        else:
            bounds = view.bounds()
            rect = NSMakeRect(bounds.size.width / 2, bounds.size.height / 2, 1.0, 1.0)
        picker = NSSharingServicePicker.alloc().initWithItems_(urls)
        self._share_picker = picker
        # The view is flipped: its max-Y edge is the bottom of the rect, so the
        # picker hangs below the row as a context menu would.
        picker.showRelativeToRect_ofView_preferredEdge_(rect, view, _NS_MAX_Y_EDGE)
        return True

    # --- drag source ---------------------------------------------------------

    def begin_file_drag(
        self,
        paths: list[str],
        event: Event | None = None,
        operations: tuple[str, ...] = ("copy",),
        on_complete: Callable[[str], None] | None = None,
    ) -> bool:
        """Begin a native file-drag session from the content view.

        The view adopts ``NSDraggingSource``; each path becomes an
        ``NSDraggingItem`` whose pasteboard writer is a file ``NSURL`` (so the
        receiver gets real files), imaged with the file's Finder icon. The
        session starts from the live mouse ``NSEvent`` last seen by the view —
        AppKit requires a drag to begin from the originating mouse event, which
        is why we cache it rather than synthesize one from ``event``.

        ``operations`` becomes the session's source mask; the chosen operation
        is reported to ``on_complete`` when the session ends (the view's
        ``draggingSession:endedAtPoint:operation:``). PuiKit never deletes the
        originals on a move — the app does, from ``on_complete``."""
        if self._view is None or not paths:
            return False
        ns_event = getattr(self._view, "_last_mouse_event", None) or NSApp.currentEvent()
        if ns_event is None:
            return False
        origin = self._view.convertPoint_fromView_(ns_event.locationInWindow(), None)
        workspace = NSWorkspace.sharedWorkspace()
        side = 32.0  # icon box in points; stagger stacked items so each shows
        items = []
        for i, path in enumerate(paths):
            path = str(path)
            url = NSURL.fileURLWithPath_(path)
            item = NSDraggingItem.alloc().initWithPasteboardWriter_(url)
            frame = NSMakeRect(
                origin.x - side / 2, origin.y - side / 2 - i * 6.0, side, side
            )
            item.setDraggingFrame_contents_(frame, workspace.iconForFile_(path))
            items.append(item)
        self._view._drag_mask = _drag_mask(operations)
        self._view._drag_on_complete = on_complete
        self._view.beginDraggingSessionWithItems_event_source_(
            items, ns_event, self._view
        )
        return True

    # --- native menus --------------------------------------------------------

    def set_menu_bar(self, menu: Any, is_active: Any | None = None) -> None:
        from ._macos_menu import install_menu_bar

        self._menu_bar_args = (menu, is_active)
        handler = getattr(self, "_quit_handler", None)
        self._menu_responder = install_menu_bar(
            menu, self._title, forward_key=self._forward_menu_key,
            is_active=is_active,
            quit=(handler, getattr(self, "_quit_shortcut", None)) if handler else None,
        )

    def set_quit_handler(self, handler, shortcut: str | None = None) -> None:
        super().set_quit_handler(handler, shortcut)
        # terminate: (the Dock's Quit, logout) reaches the handler through
        # NSApp's delegate; the close button through the window's.
        app = NSApplication.sharedApplication()
        if handler is not None:
            if self._app_delegate is None:
                self._app_delegate = _PuiKitAppDelegate.alloc().init()
                self._app_delegate.backend = self
            app.setDelegate_(self._app_delegate)
        elif self._app_delegate is not None and app.delegate() is self._app_delegate:
            app.setDelegate_(None)
        # The application menu's Quit item changes with it.
        if self._menu_bar_args is not None and self._menu_bar_args[0] is not None:
            self.set_menu_bar(*self._menu_bar_args)

    def _forward_menu_key(self, ns_event) -> None:
        """Deliver a menu-bar key-equivalent chord to the ordinary key path.
        Shortcut hints on puikit menu items are display-only (_NonFiringMenu),
        but AppKit can fire one from its cached equivalent table anyway; the
        responder hands the keystroke back here so it dispatches — and the app
        repaints — exactly as if the menu had never seen it."""
        view = self._view
        if view is not None:
            view.keyDown_(ns_event)

    def popup_menu(
        self, menu: Any, x: float, y: float, on_done: Any | None = None
    ) -> None:
        from Foundation import NSMakePoint

        from ._macos_menu import build_popup_menu

        ns_menu, responder = build_popup_menu(menu)
        # `responder` stays referenced here through the synchronous popup loop,
        # so its item callbacks survive the tracking session.
        point = NSMakePoint(x * self._base_w, y * self._base_h)
        # Put the frame the app rendered for this menu on screen first. present()
        # only marks the view dirty, and the tracking loop below holds the UI
        # thread — so a right-click that moved the cursor onto the clicked row
        # left the old frame up while the menu was open, and nothing showed
        # which row the menu was for. One synchronous draw, once per menu.
        # In the window it was asked for in, which may be a secondary one.
        view = self._target_view()
        if view is not None:
            view.displayIfNeeded()
        # popUpMenuPositioningItem_ runs its own tracking loop and returns when
        # the menu closes: the UI thread is held for as long as the user reads
        # the menu, which is theirs to spend, not a stall.
        with self._watchdog_paused():
            ns_menu.popUpMenuPositioningItem_atLocation_inView_(None, point, view)
        if on_done is not None:
            on_done()

    def _dispatch(self, event: Event) -> None:
        # Every key/mouse/resize event flows through here — record it as user
        # activity and re-arm the roll ticker if it parked itself while idle.
        self._last_input_time = time.monotonic()
        self._ensure_roll_ticker()
        self._ensure_background_ticker()
        self._ensure_foreground_ticker()
        if self._handler is not None:
            self._handler(event)

    def _on_resize(self) -> None:
        # The GPU background layer does not autoresize with the container (it is a
        # CALayer, not a view), so it is refitted here — otherwise the shader would
        # keep rendering at the old resolution and stretch.
        self._fit_shader_layer()
        self._sync_effect_layer()       # the effect's layer likewise
        self._fit_foreground_layer()
        started = time.monotonic()
        w, h = self.size
        self._dispatch(Event(type=EventType.RESIZE, hints={"w": w, "h": h}))
        # And a scene frame at the new size within this step. The frame timer
        # alone leaves a beat between the window reaching a size and the shader
        # next painting it, and during a live resize that beat is exactly the
        # blank band at the dragged edge. windowDidResize fires per step of the
        # drag, so a frame each step keeps the scene glued to the edge; the
        # clock is not advanced (the tick owns that). The app's own frame for
        # the new size usually drew it already, with the UI (present ->
        # _background_with_ui): a second one here waited for the GPU again -
        # presented with the transaction while the window resizes - and made
        # each step of the drag take twice the GPU wait. So only a step whose
        # UI frame did not draw a scene draws it here.
        if (isinstance(self._background, _SCENES) and self._metal_layer is not None
                and self._bg_ui_drawn_at < started):
            self._render_shader(self._background, time.monotonic())
        if self._fg_layer is not None and self._fg_ui_drawn_at < started:
            self._render_foreground(time.monotonic())

    def _on_window_did_resize(self) -> None:
        """A window size change: lay out and draw at the new size, except a
        step of a live resize that a newer one already waits behind.

        AppKit resizes from the drag events in the app's own queue, one step
        per event. A step that takes about as long as the pointer takes to
        send the next one leaves the app a step behind for the whole drag, and
        while the window shrinks macOS shows no step until it gets the frame for
        the size the window has now - so it showed nothing at all, for a fifth
        of a second at a time, until the drag turned and the app caught up.
        Skipping a step the queue already has a successor for keeps the app on
        the newest size."""
        if self._in_live_resize and self._drag_pending():
            self._resize_deferred = True
            return
        self._resize_deferred = False
        self._on_resize()

    def _drag_pending(self) -> bool:
        """A left-button drag event waits in the queue (looked at without
        removing it, in the input peek's own run-loop mode: input_pending)."""
        if NSApp is None:
            return False
        try:
            event = NSApp.nextEventMatchingMask_untilDate_inMode_dequeue_(
                NSEventMaskLeftMouseDragged, None, _INPUT_PEEK_MODE, False)
        except Exception:   # noqa: BLE001 - never let a peek break a resize
            return False
        return event is not None

    def _on_live_resize(self, active: bool) -> None:
        """Bracket a live window resize (delegate will-start / did-end).

        While the user drags, the layer presents with the Core Animation
        transaction (and _render_shader waits for it — see render_to_layer's
        ``wait``), so each frame lands in the same commit that moves the window
        edge; presented asynchronously instead, the layer trails the edge and the
        gap shows as a blank band. The transactional present costs a scheduling
        wait per frame, so it is confined to the drag rather than left on."""
        self._in_live_resize = active
        if self._metal_layer is not None:
            self._metal_layer.setPresentsWithTransaction_(active)
        if self._fg_layer is not None:
            self._fg_layer.setPresentsWithTransaction_(active)
        if not active and self._resize_deferred:
            self._resize_deferred = False
            self._on_resize()

    def run_event_loop(self, handler: EventHandler) -> None:
        self._handler = self._watch_handler(handler)
        self._quit_requested = False
        NSApp.run()
        self._handler = None

    def run_event_loop_iteration(self, handler: EventHandler, timeout_ms: int = 0) -> bool:
        if self._quit_requested:
            return False
        self._handler = self._watch_handler(handler)
        until = NSDate.dateWithTimeIntervalSinceNow_(timeout_ms / 1000.0)
        ns_event = NSApp.nextEventMatchingMask_untilDate_inMode_dequeue_(
            NSEventMaskAny, until, NSDefaultRunLoopMode, True
        )
        if ns_event is not None:
            NSApp.sendEvent_(ns_event)
        self._handler = None
        return not self._quit_requested

    def quit(self) -> None:
        self._quit_requested = True
        NSApp.stop_(None)
        # stop() only takes effect after an event is processed; post a wake-up.
        wake = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            NSEventTypeApplicationDefined, NSZeroPoint, 0, 0.0, 0, None, 0, 0, 0
        )
        NSApp.postEvent_atStart_(wake, True)
