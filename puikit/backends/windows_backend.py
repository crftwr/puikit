"""Windows native GUI backend, built on raw ctypes (no pywin32/comtypes).

Uses plain user32/kernel32 stdcall exports for the window and message loop,
and Direct2D + DirectWrite (also via ctypes — see ``_win32_native.py``) for
rendering: antialiased vector shapes and real proportional/sized fonts, the
same capability tier as the macOS backend's CoreGraphics/CoreText. Text
*metrics* are measured through DirectWrite's own layout engine — the same
system that renders the run — since GDI's metrics for the same font/text can
disagree with DirectWrite's actual layout by a wide margin; GDI is used only
for the monospace base/grid font's cell size (see ``measure_text`` and
``docs/windows_backend.md`` §3).

Like the macOS backend, this one keeps a display list of drawing intents
(text runs, boxes, scrollbars, icons) in base-unit coordinates between
clear() and present(); a dispatcher renders the list in pixels on each
WM_PAINT, so the same widget code that runs on curses and macOS gets real
rectangles, color text, and emoji icons here too.

IME (mode-gated, inline preedit — see ``_win32_ime.py``) and both drag-and-drop
directions (hand-built ``IDropTarget``/``IDropSource``/``IDataObject`` COM
objects — see ``_win32_dragdrop.py``) are implemented, as is the system tray
(``Shell_NotifyIconW`` — see ``set_tray``); a few capabilities unused by any
PuiKit app so far (``clipboard_rich``, ``native_file_dialog``, ``media_keys``)
remain deferred — see the PROFILE override below.
"""

from __future__ import annotations

import logging
import ctypes
import functools
import math
import os
import random
import sys
import threading
import time
from ctypes import wintypes
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import Any

from . import _screen_mark, _shader_graph, _tray_motion, _win32_dragdrop, _win32_ime
from . import _win32_native as native
from ._win32_keys import chord_glyph, chord_vk
from ._d3d_scene import D3DSceneRenderer
from ._d3d_shader import HAVE_D3D_SHADER, D3DShaderBackground


def _params_settled(renderer: Any) -> bool:
    """No graph parameter still easing (a renderer without parameters is)."""
    return bool(getattr(renderer, "params_settled", True))
from ._render_scale import ScaleCalibration
from ._scene_motion import SceneMotion, approach as _scene_approach, motion_alias as _motion_alias
from ._scene_motion import smoothstep as _scene_smoothstep
from ..background import Scene, Shader, Wallpaper
from ..backend import (_block_commands, _moved_command, 
    Backend, DEFAULT_STYLE, EventHandler, ScreenMarker, Style, TextAttribute,
    WindowHandle, WindowStyle, _run_tick_callbacks, is_transparent,
)
from ..capability import PROFILE_GUI_DESKTOP, CapabilityProfile
from ..image import is_raster, source_key
from ._image_cache import MISS, ImageCache
from . import _image_loader as _loader
from . import _frame_stats
from ._render_thread import RenderThread, pipeline_wanted
from ..easing import resolve as _resolve_easing
from ..event import CONTROL_CHAR_KEYS, Event, EventType, char_key_event, is_typed_char
from ..font import Font, FontMetrics, default_face, grid_aligned
from .. import _resvg
from .. import text as _text
from ..text import _one_line, display_width, glyph_runs as _glyph_runs, is_cjk, cjk_segments, utf16_units

#: What runs on the scene surfaces: a Shader, or a Scene (puikit.gpu, #308).
_SCENES = (Shader, Scene)


def _renderer_kind(scene: Any) -> type:
    return D3DSceneRenderer if isinstance(scene, Scene) else D3DShaderBackground


# Bundled default fonts (puikit/fonts): Noto Sans + Noto Sans Mono, a
# designed-together superfamily whose proportional and monospace faces share
# metrics, so the base unit (derived from the mono face) fits the UI face and
# text does not clip. Loaded into a DirectWrite custom font collection so they
# render without being installed; a missing-files fallback to the OS fonts keeps
# the backend working if the package data is absent.
_FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fonts")
_BUNDLED_MONO = "Noto Sans Mono"
_BUNDLED_UI = "Noto Sans"
_BUNDLED_FAMILIES = frozenset({_BUNDLED_MONO, _BUNDLED_UI})
_BUNDLED_FONT_FILES = (
    "NotoSans-Regular.ttf", "NotoSans-Bold.ttf",
    "NotoSansMono-Regular.ttf", "NotoSansMono-Bold.ttf",
)

# Optional Noto CJK JP faces (proportional + mono, Regular only), added to the
# SAME custom collection when present. DirectWrite's own DrawText/DrawTextLayout
# is format-based (one family per call) and cannot be handed a custom font
# fallback, so instead the backend draws the CJK segments of a run (text.is_cjk)
# with a text format naming one of these families — the embedded face — while
# Latin keeps the primary format. Absent files leave the OS's CJK fallback (Yu
# Gothic) in place; the required check on _BUNDLED_FONT_FILES stays independent
# so a missing CJK download never disables the whole (Latin) collection. Regular
# only: DirectWrite synthesizes bold from it (advances are weight-invariant).
_BUNDLED_CJK_UI = "Noto Sans CJK JP"
_BUNDLED_CJK_MONO = "Noto Sans Mono CJK JP"
_BUNDLED_CJK_FAMILIES = frozenset({_BUNDLED_CJK_UI, _BUNDLED_CJK_MONO})
_BUNDLED_CJK_FILES = (
    "NotoSansCJKjp-Regular.otf",
    "NotoSansMonoCJKjp-Regular.otf",
)

_DEFAULT_FG = (230, 230, 230)
_DEFAULT_BG = (24, 24, 24)

# --- animated background behind the UI (see set_background) --------------------
#: The animated background coasts to a stop when the app is idle or unfocused and
#: spins back up on the next input — the same park/re-arm shape as the CRT roll.
#: Seconds of no input before the animation begins slowing.
_logger = logging.getLogger(__name__)
_BG_IDLE_TIMEOUT = 15.0
#: How long the window keeps a size before the background's scale is measured
#: for it (_render_scale): not on every step of a drag.
_BG_SCALE_SETTLE = 0.3
#: Seconds the coast-down and spin-up ramps take (see _approach / _smoothstep).
#: A scene that declares ``idle="fade"`` dissolves over these same spans on its own
#: ramp (_bg_fade) but does **not** ride the rate ramp: it keeps full speed until it
#: is gone, since a visible deceleration during the fade is the "it has stopped"
#: reading the fade exists to avoid — see MacOSBackend.
_BG_RAMP_DOWN = 40.0
_BG_RAMP_UP = 15.0


#: _exclusive's stand-in when there is no render thread to hold off.
_NO_LOCK = nullcontext()


def _holds_render_lock(method: Callable) -> Callable:
    """Run a WindowsBackend method holding off the render thread, for a method
    that changes what a frame reads (see WindowsBackend._exclusive)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._exclusive():
            return method(self, *args, **kwargs)
    return wrapper


#: Eases 0..1 with zero slope at both ends (shared: _scene_motion).
_smoothstep = _scene_smoothstep


#: Moves a ramp toward its target (shared with the foreground: _scene_motion).
_approach = _scene_approach


def _wallpaper_dest(bw: float, bh: float, iw: float, ih: float, fit: str
                    ) -> tuple[float, float, float, float]:
    """Destination rect (x, y, w, h) in pixels for a wallpaper image drawn into a
    ``bw`` x ``bh`` client area, centered and scaled per ``fit`` — the Windows twin
    of MacOSBackend._wallpaper_rect. ``"stretch"`` fills exactly, ``"center"`` keeps
    native size, ``"fit"`` contains (letterboxed), ``"fill"`` (default) covers
    (overflow is clipped by the swap-chain target)."""
    if fit == "stretch" or iw <= 0 or ih <= 0:
        return (0.0, 0.0, bw, bh)
    if fit == "center":
        w, h = iw, ih
    elif fit == "fit":
        scale = min(bw / iw, bh / ih)
        w, h = iw * scale, ih * scale
    else:  # "fill" — cover
        scale = max(bw / iw, bh / ih)
        w, h = iw * scale, ih * scale
    return ((bw - w) / 2.0, (bh - h) / 2.0, w, h)


# Drop-shadow tuning (see _render_shadow): matched to macOS's NSShadow values
# in macos_backend.py (offset (0, -8), blur radius 24, black @ 0.33 alpha).
# Direct2D's Gaussian Blur "standard deviation" isn't the same unit as Core
# Graphics' blur radius (roughly radius ~= 2-3x sigma), so this starts near
# blur_radius/3 rather than copying the number directly.
_SHADOW_Y_OFFSET = 8.0
_SHADOW_BLUR_SIGMA = 8.0
_SHADOW_ALPHA = 0.33

# --- CRT post-effect (see set_post_effect / _build_crt_chain) -----------------
# The pixel-space constants below are quoted at 96 dpi (device scale 1.0) and
# multiplied by self._dpi_scale at use, so the look holds its physical size on a
# hi-dpi display. The mapping mirrors MacOSBackend's Core Image / render-pass
# split, so both platforms read the same PostEffect the same way.
#
# Scanline pitch (one dark + one light row) in dip. Kept above the bloom blur
# sigma so the additive bloom pass doesn't wash the painted lines out.
_SCANLINE_PERIOD = 4.0
# Vignette falloff, as a fraction of the window half-extent: the gradient is
# clear until _INNER and reaches full corner darkness at _OUTER. Edge midpoints
# sit at 1.0 and corners at ~1.41, so _OUTER just past the corners dims them most
# while leaving the mid-edges only partly darkened (matches the macOS values).
_VIGNETTE_INNER = 0.55
_VIGNETTE_OUTER = 1.45
# Rolling "vertical hold" band: fires every _ROLL_GAP s (randomized) and sweeps a
# band _ROLL_BAND_H dip tall down the screen over _ROLL_DUR s. Rolls only start
# while the app is actively used (key window + input within _ROLL_IDLE_TIMEOUT);
# an in-flight roll always finishes. _ROLL_PEAK is where the band is brightest,
# as a fraction from its top (0) to its leading bottom edge (1).
_ROLL_GAP = (5.0, 13.0)
_ROLL_DUR = (1.6, 3.2)
_ROLL_BAND_H = 144.0
_ROLL_IDLE_TIMEOUT = 60.0
_ROLL_PEAK = 0.85


def _roll_band_top(progress: float, view_h: float, band_h: float) -> float:
    """Top-edge y (0 = screen top) of the rolling band at ``progress`` 0..1. At 0
    the band sits just above the top; at 1 just below the bottom — so it sweeps
    fully through the screen. Pure, for unit tests. Mirrors the macOS helper."""
    return progress * (view_h + band_h) - band_h


def _roll_falloff(pos: float) -> float:
    """Bottom-weighted intensity across the band at fractional position ``pos``
    (0 = band top / trailing, 1 = leading/bottom edge): ramps up to a peak at
    ``_ROLL_PEAK``, then a short fade to the leading edge. Pure. Mirrors macOS."""
    if pos <= _ROLL_PEAK:
        return pos / _ROLL_PEAK
    return (1.0 - pos) / (1.0 - _ROLL_PEAK)




#: Grid text layouts kept between frames (see _grid_segment_layout): a few
#: screens of distinct rows, file names and status text.
_GRID_LAYOUT_CACHE = 4096

#: Solid brushes kept per (colour, alpha) (see _set_brush). A frame draws with
#: a handful; past this many an alpha has been animating, and they all go.
_BRUSH_CACHE = 512

#: Flow (proportional) text layouts kept between frames (see _flow_layout):
#: the same budget as the grid's, a few screens of file names and labels.
_FLOW_LAYOUT_CACHE = 4096

# TextAttribute bits as plain ints. ``style.attr & TextAttribute.BOLD`` goes
# through the enum machinery (a Python-level __and__ building a new flag); the
# render path tests four to six bits per text command, so it converts once and
# tests these instead (xefm#884).
_A_BOLD, _A_ITALIC = int(TextAttribute.BOLD), int(TextAttribute.ITALIC)
_A_REVERSE, _A_DIM = int(TextAttribute.REVERSE), int(TextAttribute.DIM)
_A_UNDERLINE, _A_STRIKE = int(TextAttribute.UNDERLINE), int(TextAttribute.STRIKETHROUGH)
_A_BOLD_ITALIC = _A_BOLD | _A_ITALIC
# Entries in _fonts_by_id before it starts over (see _font_by_identity).
_FONTS_BY_ID_MAX = 256


# PeekMessage ranges for input_pending: every key message, and the mouse
# messages after WM_MOUSEMOVE (buttons, wheel).
_WM_KEYFIRST, _WM_KEYLAST = 0x0100, 0x0109
_WM_LBUTTONDOWN, _WM_MOUSELAST = 0x0201, 0x020E
_PM_NOYIELD = 0x0002


def _repeat_count(lparam: int) -> int:
    """How many presses one WM_KEYDOWN / WM_CHAR stands for: bits 0-15 of its
    lParam. A held key autorepeats at the keyboard rate, and when the window is
    slower than that Windows folds the repeats it could not deliver into the
    pending message's count rather than queueing more — so a backend that
    dispatches each message once loses those presses, and a held arrow key
    moves the cursor at the speed the app repaints instead of the speed the
    user set. macOS delivers every repeat as its own event. Pure."""
    return max(1, lparam & 0xFFFF)


def _drop_shadow_params(strength: float) -> "tuple[float, float, float, float] | None":
    """Down-right offset ``(dx, dy)``, ``peak`` alpha, and blur ``sigma`` (all dip
    except the unitless alpha) for a text ``drop_shadow`` of ``strength`` (0..1),
    or ``None`` when off — the reflective-LCD "segments cast a shadow" look (see
    set_post_effect / _shadow_run). All three follow
    MacOSBackend._drop_shadow_ns: its offset and color, and its NSShadow blur
    radius (``strength * 1.6`` pt) as a Gaussian of half that deviation. Pure,
    for unit tests. The dip values are scaled by _dpi_scale at draw."""
    if strength <= 0:
        return None
    depth = 0.6 + strength * 1.4                 # dip; grows with the strength
    peak = min(0.6, 0.2 + strength * 0.45)       # darker/denser as it deepens
    sigma = strength * 1.6 / 2.0                 # dip; NSShadow's blur radius / 2
    return (depth * 0.5, depth, peak, sigma)     # offset down-right (y is down)


def _text_shadow_runs(front: list) -> "list[tuple[int, int, tuple | None]]":
    """The display list's text grouped for the drop shadow, as ``(ordinal of
    the run's first text command, how many text commands it holds, the clip in
    force)``, where the clip is the intersection of the ``clip_push`` rects
    around it in base units ``(x0, y0, x1, y1)``, or None. A run is
    consecutive ``text`` commands on one row: it breaks at any other command
    (a fill, a clip, a group boundary), so its shadow is drawn where the text
    was, over what came before and under what comes after; a text with a
    background of its own starts a new one, so the shadow lands on that
    background; and so does a text on another row, so a row's run is the same
    wherever the row is drawn (a scroll finds its shadow kept,
    _cache_text_runs) and the row below casts its shadow over this one, as
    macOS's shadow per draw does. Pure, for unit tests."""
    runs: list = []
    current: "list | None" = None
    clips: list = []
    ordinal = 0
    row = None
    for command in front:
        kind = command[0]
        if kind == "text":
            if current is None or _text_bg(command[4]) is not None or command[2] != row:
                current = [ordinal, 0, clips[-1] if clips else None]
                runs.append(current)
                row = command[2]
            current[1] += 1
            ordinal += 1
            continue
        current = None
        if kind == "clip_push":
            x, y, w, h = command[1:5]
            rect = (x, y, x + w, y + h)
            if clips:
                outer = clips[-1]
                rect = (max(rect[0], outer[0]), max(rect[1], outer[1]),
                        min(rect[2], outer[2]), min(rect[3], outer[3]))
            clips.append(rect)
        elif kind == "clip_pop" and clips:
            clips.pop()
    return [(first, count, clip) for first, count, clip in runs]


def _pack_band(items, width: int, limit: "int | None" = None) -> "tuple[dict, int]":
    """Shelf-pack ``items`` ``(key, w, h)`` in their order (tallest first, as
    the callers sort them) into a band ``width`` wide: each on the first shelf
    it fits beside the runs already there, else on a new shelf below. Returns
    ``({key: (x, y)}, the band's height)``, y from the band's top; a key seen
    again shares its first slot. With ``limit``, an item that would make the
    band taller than that is left out (missing from the map). Pure, for unit
    tests."""
    shelves: list = []                  # [y, height, x used]
    height = 0
    placed: dict = {}
    for key, w, h in items:
        if key in placed:
            continue
        for shelf in shelves:
            if h <= shelf[1] and shelf[2] + w <= width:
                placed[key] = (shelf[2], shelf[0])
                shelf[2] += w
                break
        else:
            if limit is not None and height + h > limit:
                continue
            shelves.append([height, h, w])
            placed[key] = (0, height)
            height += h
    return placed, height


class _TextBuffer:
    """The text drop shadow's buffer (see _shadow_run): ``final``, a bitmap
    holding runs of text each over its shadow, ready to draw, with its own
    device context. Runs are drawn a band at a time (_draw_band): their glyphs
    into ``scratch``, a bitmap the window's size, whose blur (``blur``, then
    ``tint``, which keeps alpha times the shadow's peak) is drawn into the
    band of ``final`` at the shadow's offset, and the glyphs over it - one blur
    and two draws for the band, however many runs it holds.

    What it holds for ``front``, the display list: ``placed`` maps the ordinal
    of a run's first text command to its slot ``(x, y, w, h)`` in ``final``,
    for the runs from the ``start``-th text command on (_pack_text_page).
    ``params`` are the shadow and DPI the effects were set for.

    Runs stay from list to list (_cache_text_runs): ``cache`` maps a run's key
    (_run_key) to its slot, in ``bands``, a ring: ``[y, height, keys]``, oldest
    first, each the runs one list brought, and ``head``, where the next band
    goes. Room for a band is made by dropping the oldest bands; a run of one
    the list still draws goes into the new band, drawn again. So the free room
    is one stretch, from the head to the oldest band, and never fragments."""

    __slots__ = ("dc", "final", "scratch", "size", "scratch_size", "blur", "tint", "params",
                 "front", "start", "placed", "cache", "bands", "head")

    def __init__(self) -> None:
        self.dc: Any = None
        self.final: Any = None
        self.scratch: Any = None
        self.size: "tuple[int, int]" = (0, 0)
        self.scratch_size: "tuple[int, int]" = (0, 0)
        self.blur: Any = None
        self.tint: Any = None
        self.params: Any = None
        self.front: Any = None
        self.start = 0
        self.placed: dict = {}
        self.cache: dict = {}
        self.bands: list = []
        self.head = 0

    def forget(self) -> None:
        """Drop the runs kept (what is in ``final`` is drawn over band by band)."""
        self.cache = {}
        self.bands = []
        self.head = 0

    def release(self) -> None:
        for resource in (self.tint, self.blur, self.scratch, self.final, self.dc):
            if resource is not None:
                resource.release()
        self.dc = self.final = self.scratch = self.blur = self.tint = None
        self.size = self.scratch_size = (0, 0)
        self.params = None
        self.front = None
        self.placed = {}
        self.forget()


#: ``PUIKIT_SHADOW_CACHE=0``: the text shadow's runs are drawn and blurred
#: again for every new display list, as before the cache (_cache_text_runs).
_SHADOW_CACHE = os.environ.get("PUIKIT_SHADOW_CACHE", "1") != "0"
#: The text buffer's tallest (Direct2D's bitmap limit), and the most memory
#: ``final`` takes (BGRA, 4 bytes a pixel) when it grows (_grow_text_buffer).
_SHADOW_BUFFER_MAX = 16384
_SHADOW_BUFFER_BYTES = 192 * 1024 * 1024


def _color_f(color: tuple, alpha: float = 1.0) -> "native.D2D1_COLOR_F":
    """``color`` (RGB or RGBA, 0-255) times ``alpha`` as a D2D colour."""
    if len(color) == 4:
        r, g, b, a = color
        alpha = alpha * (a / 255.0)
    else:
        r, g, b = color
    return native.D2D1_COLOR_F(r / 255, g / 255, b / 255, alpha)


def _text_bg(style: Style) -> "tuple | None":
    """The background a ``text`` command paints itself, or None (see _render_text)."""
    bg = style.bg
    if int(style.attr) & _A_REVERSE:
        bg = style.fg or _DEFAULT_FG
    return None if bg is None or is_transparent(bg) else bg


# The post effect's colour, as macOS's Core Image filters compute it (xefm#1034;
# WindowsBackend._build_crt_chain): in linear light.
_LUMA_709 = (0.2125, 0.7154, 0.0721)


def _srgb_to_linear(v: float) -> float:
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(v: float) -> float:
    return v * 12.92 if v <= 0.0031308 else 1.055 * v ** (1.0 / 2.4) - 0.055


# The sRGB curve both ways, as table-transfer tables (interpolated between
# entries; 256 of them land within rounding of the exact curve).
_SRGB_DECODE = [_srgb_to_linear(i / 255.0) for i in range(256)]
_SRGB_ENCODE = [_linear_to_srgb(i / 255.0) for i in range(256)]


def _matrix(rows: list) -> "native.D2D1_MATRIX_5X4_F":
    """A Direct2D 5x4 colour matrix from its rows: one per input channel (r, g,
    b, a) and the bias, each listing what it gives the outputs (r, g, b, a)."""
    return native.D2D1_MATRIX_5X4_F(*(v for row in rows for v in row))


def _opaque_matrix() -> "native.D2D1_MATRIX_5X4_F":
    """The colour as it is, alpha 1 (the colour matrix in premultiplied mode
    divides it out first): the grading's input, its alpha put back at the end."""
    return _matrix([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 0], [0, 0, 0, 1]])


def _luma_matrix() -> "native.D2D1_MATRIX_5X4_F":
    """Every channel the Rec. 709 luminance (CIColorMonochrome's), alpha kept."""
    lr, lg, lb = _LUMA_709
    return _matrix([[lr, lr, lr, 0], [lg, lg, lg, 0], [lb, lb, lb, 0], [0, 0, 0, 1], [0, 0, 0, 0]])


def _scale_matrix(k: float) -> "native.D2D1_MATRIX_5X4_F":
    """Every channel, alpha too, times ``k``: the bloom's strength."""
    return _matrix([[k, 0, 0, 0], [0, k, 0, 0], [0, 0, k, 0], [0, 0, 0, k], [0, 0, 0, 0]])


def _glow_controls(glow: float) -> tuple:
    """The CIColorControls macOS's glow asks for: contrast, saturation,
    brightness."""
    return 1.0 + glow * 0.15, 1.0 + glow * 0.4, glow * 0.12


def _controls_matrix(contrast: float, saturation: float, brightness: float) -> "native.D2D1_MATRIX_5X4_F":
    """CIColorControls on linear colour, as one matrix: contrast about 0.5, then
    saturation about the Rec. 709 luminance, then brightness added. Pure."""
    c, sat = contrast, saturation
    rows = []
    for i in range(3):
        rows.append([c * (sat * (1.0 if i == j else 0.0) + (1.0 - sat) * _LUMA_709[i]) for j in range(3)] + [0.0])
    bias = 0.5 * (1.0 - c) + brightness
    rows += [[0.0, 0.0, 0.0, 1.0], [bias, bias, bias, 0.0]]
    return _matrix(rows)


def _linear_tint(tint: tuple) -> tuple:
    """The tint's colour in linear light."""
    return tuple(_srgb_to_linear(c / 255.0) for c in tint[:3])


def _bloom_radius(effect: Any) -> float:
    """CIBloom's radius macOS asks for, in points: it grows with the strength,
    held to half a scanline when scanlines are drawn."""
    radius = effect.bloom * 18.0
    if effect.scanline > 0:
        radius = min(radius, _SCANLINE_PERIOD * 0.5)
    return radius

# Icon names -> emoji glyphs, same MVP icon implementation as the macOS
# backend (draw_icon just queues a "text" command for the glyph).
_ICON_GLYPHS = {
    "folder": "📁",
    "file": "📄",
    "warning": "⚠️",
    "error": "❌",
    "info": "ℹ️",
    "check": "✅",
}

# WM_KEYDOWN virtual-key codes for keys that never produce a WM_CHAR.
_VK_KEYS = {
    native.VK_LEFT: "left",
    native.VK_RIGHT: "right",
    native.VK_UP: "up",
    native.VK_DOWN: "down",
    native.VK_HOME: "home",
    native.VK_END: "end",
    native.VK_PRIOR: "pageup",
    native.VK_NEXT: "pagedown",
    native.VK_DELETE: "delete",
    native.VK_INSERT: "insert",
    native.VK_APPS: "apps",   # the context-menu key
    # Function keys F1-F12 (VK_F1 = 0x70 .. VK_F12 = 0x7B).
    **{0x70 + i: f"f{i + 1}" for i in range(12)},
}

_VK_LETTER_RANGE = range(0x41, 0x5B)  # 'A'-'Z'
# Keydowns that never stand for a glyph of their own under Ctrl / Alt: the
# modifiers themselves, Space (Alt+Space is the window menu), a key the IME is
# taking, a character SendInput injected.
_VK_NOT_A_GLYPH = frozenset({
    native.VK_SHIFT, native.VK_CONTROL, native.VK_MENU,
    native.VK_LCONTROL, native.VK_RCONTROL, native.VK_LMENU, native.VK_RMENU,
    native.VK_SPACE, native.VK_PROCESSKEY, native.VK_PACKET,
})
_VK_DIGIT_RANGE = range(0x30, 0x3A)  # '0'-'9'

_BUTTON_BY_MSG = {
    native.WM_LBUTTONDOWN: "left",
    native.WM_LBUTTONUP: "left",
    native.WM_RBUTTONDOWN: "right",
    native.WM_RBUTTONUP: "right",
    native.WM_MBUTTONDOWN: "middle",
    native.WM_MBUTTONUP: "middle",
}

#: ``HIWORD(wParam)`` of WM_XBUTTON*: XBUTTON1 is back, XBUTTON2 forward.
_XBUTTONS = {1: "back", 2: "forward"}

MK_LBUTTON = 0x0001
WHEEL_DELTA = 120  # one notch of a classic wheel; Precision Touchpad gestures
# report finer fractions of this for sub-notch, pixel-smooth scrolling.

_WIDTH_CACHE_MAX = 8192
#: measure_text answers kept by (text, style) (see measure_text).
_MEASURE_MEMO_MAX = 8192
_TIMER_ID = 1
#: call_later(0)'s fallback timer (see call_later): fires only while a modal
#: loop of Windows' own (a menu, a window drag) keeps run_event_loop from
#: running the calls first.
_SOON_TIMER_ID = 2
#: Its period: SetTimer's floor (USER_TIMER_MINIMUM).
_SOON_TIMER_MS = 10
#: Not a clear color: set_clear_color's "never set" (None is "no color").
_NO_CLEAR = object()
#: The animation timer asks for no frame when one started this recently (a
#: little under a display refresh): the frame that just started already shows
#: this tick's state - a shader background, a fade - and a second one now would
#: be drawn but never seen (Present does not wait for the refresh).
_TICK_FRAME_GAP_S = 0.012
#: Target interval between animation ticks (~60fps). The deadline the event
#: loop's wait is bounded by, and the rate limit both tick sources share.
_ANIM_FRAME_SECONDS = 1.0 / 60.0
_WM_ACTIVATE = 0x0006  # wParam low word: 0 = WA_INACTIVE, nonzero = activated


def _rules(style: Style, underline: bool, strike: bool, under_y: float, strike_y: float):
    """The horizontal rules a text run draws, as ``(y, color)`` pairs — the
    underline first, then the strikethrough. A rule's color is None when it inks
    in the text color, which is every rule except an underline carrying an
    explicit ``Style.underline_color``; the caller only swaps the brush where a
    color is given."""
    rules = []
    if underline:
        rules.append((under_y, style.underline_color))
    if strike:
        rules.append((strike_y, None))
    return rules


def _key_modifiers() -> frozenset[str]:
    mods = set()
    if native.user32.GetKeyState(native.VK_SHIFT) & 0x8000:
        mods.add("shift")
    if native.user32.GetKeyState(native.VK_CONTROL) & 0x8000:
        mods.add("ctrl")
    if native.user32.GetKeyState(native.VK_MENU) & 0x8000:
        mods.add("alt")
    return frozenset(mods)


def _discard_queued_char(hwnd: int | None, code: int) -> None:
    """Drop the WM_CHAR a Ctrl+letter keydown queued, when it carries `code`.

    TranslateMessage posts that WM_CHAR before the keydown is dispatched, so it
    is already in the queue here. Most such codes are ignored by _on_char, but
    Ctrl+J/M/I/H produce LF/CR/TAB/BS — which _on_char reads as enter, tab and
    backspace — so the one keypress used to arrive as two keys (xefm#760).
    Removing it here keeps no state across messages: a WM_CHAR that never
    arrives leaves nothing behind to swallow a later Ctrl+Enter (also LF). Any
    other code is left alone (an AltGr glyph, a layout that maps differently).
    """
    msg = wintypes.MSG()
    if not native.user32.PeekMessageW(ctypes.byref(msg), hwnd, native.WM_CHAR,
                                      native.WM_CHAR, native.PM_NOREMOVE):
        return
    if msg.wParam & 0xFFFF != code:
        return
    native.user32.PeekMessageW(ctypes.byref(msg), hwnd, native.WM_CHAR,
                               native.WM_CHAR, native.PM_REMOVE)


def _scan_vk(lparam: int) -> int:
    """The virtual key the keydown's scan code stands for under the current
    layout, or 0 when it maps to none."""
    scan = (lparam >> 16) & 0xFF
    if lparam & (1 << 24):  # extended key
        scan |= 0xE000
    return native.user32.MapVirtualKeyExW(scan, native.MAPVK_VSC_TO_VK_EX,
                                          native.user32.GetKeyboardLayout(0))


def _typed_text(vk: int, lparam: int, strip: bool) -> str | None:
    """What ``vk`` types under the current layout and keyboard state, with
    Ctrl and Alt released when ``strip``: ToUnicodeEx with the no-state-change
    flag, so a half-typed dead key survives the lookup. None for nothing, a
    dead key, or more than one character."""
    state = (ctypes.c_ubyte * 256)()
    if not native.user32.GetKeyboardState(state):
        return None
    if strip:
        for key in (native.VK_CONTROL, native.VK_LCONTROL, native.VK_RCONTROL,
                    native.VK_MENU, native.VK_LMENU, native.VK_RMENU):
            state[key] = 0
    buf = ctypes.create_unicode_buffer(8)
    scan = (lparam >> 16) & 0xFF
    count = native.user32.ToUnicodeEx(vk, scan, state, buf, len(buf),
                                      native.TOUNICODE_NO_STATE_CHANGE,
                                      native.user32.GetKeyboardLayout(0))
    return buf.value[:1] if count == 1 else None


def _discard_queued_chord_char(hwnd: int | None, glyph: str) -> None:
    """Drop what TranslateMessage queued for a Ctrl / Alt punctuation chord
    the keydown has already reported: a WM_CHAR holding a control code (Ctrl+-
    queues 0x1F, Ctrl+[ queues 0x1B, which _on_char would read as Escape), or
    the WM_SYSCHAR of an Alt chord (unread here, and DefWindowProc beeps on
    it). Anything else is left alone, as _discard_queued_char does."""
    msg = wintypes.MSG()
    if native.user32.PeekMessageW(ctypes.byref(msg), hwnd, native.WM_CHAR,
                                  native.WM_CHAR, native.PM_NOREMOVE):
        code = msg.wParam & 0xFFFF
        if code < 0x20 or code == 0x7F:
            native.user32.PeekMessageW(ctypes.byref(msg), hwnd, native.WM_CHAR,
                                       native.WM_CHAR, native.PM_REMOVE)
    if native.user32.PeekMessageW(ctypes.byref(msg), hwnd, native.WM_SYSCHAR,
                                  native.WM_SYSCHAR, native.PM_NOREMOVE):
        if chr(msg.wParam & 0xFFFF) == glyph:
            native.user32.PeekMessageW(ctypes.byref(msg), hwnd, native.WM_SYSCHAR,
                                       native.WM_SYSCHAR, native.PM_REMOVE)


@dataclass
class Animation:
    """One running transition; ported near-verbatim from the macOS backend's
    ``Animation`` — see its docstring for the per-kind transitions this
    drives (fade/slide/scale/highlight)."""

    kind: str
    duration: float  # seconds
    start: float  # time.monotonic() timestamp
    hints: dict[str, Any] = field(default_factory=dict)

    def progress(self, now: float) -> float:
        if self.duration <= 0:
            return 1.0
        return min(1.0, max(0.0, (now - self.start) / self.duration))

    def eased(self, now: float) -> float:
        """Progress shaped by the transition's timing curve — see the macOS
        backend's ``Animation.eased``; the two must stay identical so a named
        curve plays the same on both."""
        return _resolve_easing(self.hints.get("easing"))(self.progress(now))

    def done(self, now: float) -> bool:
        return self.progress(now) >= 1.0


# --- window class registration (process-global; one class, many windows) ---

_CLASS_NAME = "PuiKitWindowClass"
_class_registered = False
_ERROR_CLASS_ALREADY_EXISTS = 1410
_hwnd_backends: dict[int, "WindowsBackend"] = {}

# Custom message used to wake the UI thread's GetMessage loop when a worker
# thread schedules a callback via call_on_main_thread; PostMessageW queues it
# on the window-owning thread regardless of what that thread is blocked on.
_WM_CALL_ON_MAIN_THREAD = native.WM_APP + 1
_WM_TRAY_CALLBACK = native.WM_APP + 2
_TRAY_ICON_ID = 1


def _window_style_flags(ws: WindowStyle) -> tuple[int, int]:
    """A WindowStyle as (ex_style, style) Win32 flags — the mapping documented
    in docs/window_management.md. Shared by the main window (open) and every
    secondary one (create_window), so the two cannot drift."""
    if ws.frameless:
        style = native.WS_POPUP
    else:
        style = native.WS_OVERLAPPEDWINDOW
        if not ws.resizable:
            style &= ~(native.WS_THICKFRAME | native.WS_MAXIMIZEBOX)
    ex_style = 0
    if ws.topmost:
        ex_style |= native.WS_EX_TOPMOST
    if not ws.activates:
        ex_style |= native.WS_EX_NOACTIVATE
    if ws.tool:
        ex_style |= native.WS_EX_TOOLWINDOW
    return ex_style, style


class WinWindowHandle(WindowHandle):
    """A real secondary HWND (capability "multi_window").

    Secondary windows share the backend's D3D11 device, ID2D1DeviceContext,
    fonts and base unit; only the DXGI swap chain and its target bitmap are
    per-window. Rendering retargets the shared device context at that bitmap
    (_render_window), which is the standard Direct2D 1.1 multi-window shape
    and far cheaper than a device per window.
    """

    def __init__(self, backend: "WindowsBackend", hwnd: int, style: WindowStyle):
        self._backend = backend
        self.hwnd = hwnd
        self.window_style = style
        # This window's own IME default input context, detached at creation so
        # the window starts in command mode like the main one; re-attached
        # while a text widget in it has focus (see _win32_ime.py). IMM32
        # associations are per-HWND, so a popup needs its own saved handle —
        # the main window's is useless to it.
        self.default_himc = 0
        # Per-window display list double buffer (the backend's _front/_back
        # route here while this window is the active one — see _window_scope).
        self.front: list[tuple] = []
        self.back: list[tuple] = []
        # Per-window swap chain + its bound target bitmap; recreated with the
        # device on loss (see WindowsBackend._create_render_resources).
        self.swap_chain: Any = None
        self.target_bitmap: Any = None
        self._closed = False

    # -- WindowHandle ---------------------------------------------------------

    def show(self) -> None:
        if self._closed:
            return
        # SW_SHOWNA for a display-only overlay: shown without taking activation,
        # matching WS_EX_NOACTIVATE and MacWindowHandle.orderFrontRegardless.
        native.user32.ShowWindow(
            self.hwnd,
            native.SW_SHOW if self.window_style.activates else native.SW_SHOWNA)

    def hide(self) -> None:
        if not self._closed:
            native.user32.ShowWindow(self.hwnd, native.SW_HIDE)

    def set_opacity(self, opacity: float) -> None:
        if self._closed:
            return
        alpha = round(min(1.0, max(0.0, float(opacity))) * 255)
        u = native.user32
        ex_style = u.GetWindowLongW(self.hwnd, native.GWL_EXSTYLE)
        if not ex_style & native.WS_EX_LAYERED:
            if alpha == 255:
                return
            # DWM applies one alpha to the whole layered window, whatever its
            # swap chain presents. The style is added by the first fade and
            # stays: taking it off again could show a frame without content.
            u.SetWindowLongW(self.hwnd, native.GWL_EXSTYLE,
                             ex_style | native.WS_EX_LAYERED)
        u.SetLayeredWindowAttributes(self.hwnd, 0, alpha, native.LWA_ALPHA)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._backend._forget_window(self)
        hwnd, self.hwnd = self.hwnd, 0
        if hwnd:
            native.user32.DestroyWindow(hwnd)

    def is_active(self) -> bool:
        # The foreground window, as is_main_window_active asks of the main one.
        # WS_EX_NOACTIVATE never makes it that, whatever overlay_input says,
        # so a non-activating window is active while shown (see the base).
        if self._closed or not self.hwnd:
            return False
        u = native.user32
        if not self.window_style.activates:
            return bool(u.IsWindowVisible(self.hwnd))
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = ctypes.c_void_p
        return (u.GetForegroundWindow() or 0) == int(self.hwnd)

    def set_title(self, title: str) -> None:
        if not self._closed:
            native.user32.SetWindowTextW(self.hwnd, title)

    def frame_px(self) -> tuple[float, float, float, float] | None:
        # Virtual-screen pixels are already the portable top-left convention.
        if self._closed or not self.hwnd:
            return None
        rect = wintypes.RECT()
        if not native.user32.GetWindowRect(self.hwnd, ctypes.byref(rect)):
            return None
        return (float(rect.left), float(rect.top),
                float(rect.right - rect.left), float(rect.bottom - rect.top))

    def move_to_px(self, x: float, y: float) -> None:
        if self._closed:
            return
        native.user32.SetWindowPos(
            self.hwnd, None, int(x), int(y), 0, 0,
            native.SWP_NOZORDER | native.SWP_NOACTIVATE | native.SWP_NOSIZE)

    def resize_to_px(self, w: float, h: float) -> None:
        if self._closed:
            return
        # The window rect is already the portable frame here, so there is no
        # top-left to preserve by hand: SWP_NOMOVE holds the origin, and the
        # WM_SIZE this generates resizes the swap chain and reports the new
        # size to the app.
        native.user32.SetWindowPos(
            self.hwnd, None, 0, 0, max(1, int(w)), max(1, int(h)),
            native.SWP_NOZORDER | native.SWP_NOACTIVATE | native.SWP_NOMOVE)

    def set_frame_px(self, x: float, y: float, w: float, h: float) -> None:
        if self._closed:
            return
        # One SetWindowPos: origin and size land in the same window-server
        # update, so an edge that holds the far side still never shows the
        # intermediate frame where it had moved.
        native.user32.SetWindowPos(
            self.hwnd, None, int(x), int(y), max(1, int(w)), max(1, int(h)),
            native.SWP_NOZORDER | native.SWP_NOACTIVATE)

    @property
    def corner_radius_px(self) -> float:
        # Windows 11 (build 22000+) rounds a top-level window through DWM,
        # including a popup; earlier releases are square. DWM will not report
        # the radius back, so this is the documented default rounding rather
        # than a measurement - which is the number an app drawing its own
        # border needs to clear.
        return 8.0 if sys.getwindowsversion().build >= 22000 else 0.0

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def size_units(self) -> tuple[float, float]:
        cw, ch = self._client_size_px()
        return (cw / self._backend._base_w, ch / self._backend._base_h)

    # -- internals ------------------------------------------------------------

    def _client_size_px(self) -> tuple[int, int]:
        if self._closed or not self.hwnd:
            return (1, 1)
        rect = wintypes.RECT()
        native.user32.GetClientRect(self.hwnd, ctypes.byref(rect))
        return (max(rect.right - rect.left, 1), max(rect.bottom - rect.top, 1))

    def _on_user_close(self) -> None:
        # The user clicked the close button. Unlike the main window this never
        # quits the app; the app decides in on_close.
        on_close = self.on_close
        self.close()
        if on_close is not None:
            on_close()


def _is_topmost(hwnd: int) -> bool:
    return bool(native.user32.GetWindowLongW(hwnd, native.GWL_EXSTYLE)
                & native.WS_EX_TOPMOST)


class WinScreenMarker(ScreenMarker):
    """A screen mark as one layered, click-through window.

    Its pixels — the alpha channel included — are handed to the compositor by
    UpdateLayeredWindow from a DIB section Direct2D renders into. That is the
    whole mechanism: a layered window gets no WM_PAINT and presents no swap
    chain, so the mark is repainted by drawing the DIB again and calling that
    one function (see _win32_native.create_layered_surface). It is why a mark
    can be see-through where it paints nothing while an ordinary puikit window
    — which does present a swap chain, and so cannot be layered — cannot.
    """

    def __init__(self, backend: "WindowsBackend", hwnd: int, spec: dict,
                 rect: tuple, above: int | None = None):
        self._backend = backend
        self._hwnd = hwnd
        self._above = above
        self._spec = spec
        self._rect = rect  # (x, y, w, h) in screen pixels
        self._surface: tuple | None = None  # (hdc, hbitmap, previous)
        self._surface_size = (0, 0)
        self._cancel_timeout: Callable[[], None] | None = None
        self._flash_from: dict = {}
        self._closed = False

    # -- ScreenMarker ---------------------------------------------------------

    def set_rect(self, x: float, y: float,
                 w: float | None = None, h: float | None = None) -> None:
        """lazydocs: ignore"""
        if self._closed:
            return
        # A width is a width whenever it arrives: text wrapped to the one the
        # mark was built with has to re-wrap to a new one, or a mark resized
        # narrower keeps lines that no longer fit inside it.
        _screen_mark.rewrap(self._spec, w)
        width, height = _screen_mark.size(self._spec, w, h)
        self._rect = (x, y, width, height)
        self._backend._draw_mark(self)

    def restack(self) -> None:
        """lazydocs: ignore"""
        if self._closed or self._above is None:
            return
        user32, above = native.user32, self._above
        if not user32.IsWindowVisible(above) or user32.IsIconic(above):
            user32.ShowWindow(self._hwnd, native.SW_HIDE)
            return
        flags = native.SWP_NOMOVE | native.SWP_NOSIZE | native.SWP_NOACTIVATE
        # A topmost window is above every other, so the mark has to be one
        # exactly when its window is.
        topmost = _is_topmost(above)
        if _is_topmost(self._hwnd) != topmost:
            user32.SetWindowPos(
                self._hwnd, native.HWND_TOPMOST if topmost else native.HWND_NOTOPMOST,
                0, 0, 0, 0, flags)
        # SetWindowPos puts a window *below* the one named, so name the one
        # that is above the target now.
        before = user32.GetWindow(above, native.GW_HWNDPREV)
        if before == self._hwnd:
            user32.ShowWindow(self._hwnd, native.SW_SHOWNA)
            return
        if not before or _is_topmost(before) != topmost:
            before = native.HWND_TOPMOST if topmost else native.HWND_TOP
        user32.SetWindowPos(self._hwnd, before, 0, 0, 0, 0,
                            flags | native.SWP_SHOWWINDOW)

    def close(self) -> None:
        """lazydocs: ignore"""
        if self._closed:
            return
        self._closed = True
        if self._cancel_timeout is not None:
            self._cancel_timeout()
            self._cancel_timeout = None
        if self._surface is not None:
            native.destroy_layered_surface(*self._surface)
            self._surface = None
        if self._hwnd:
            hwnd, self._hwnd = self._hwnd, 0
            native.user32.DestroyWindow(hwnd)
        self._backend._markers.discard(self)

    @property
    def closed(self) -> bool:
        """lazydocs: ignore"""
        return self._closed

    # -- internals ------------------------------------------------------------

    def _surface_dc(self, width: int, height: int) -> int:
        """The memory DC to draw this frame into, resized if the mark has.

        A DIB section is a fixed size, so a mark that changed size gets a new
        one — the HWND survives, since UpdateLayeredWindow carries the new
        size with the new pixels."""
        if self._surface is not None and self._surface_size != (width, height):
            native.destroy_layered_surface(*self._surface)
            self._surface = None
        if self._surface is None:
            self._surface = native.create_layered_surface(width, height)
            self._surface_size = (width, height)
        return self._surface[0]

    def _start_flash(self) -> None:
        """Come up bright and settle, so the eye finds the mark.

        A colour transition, tick by tick — the same one MacScreenMarker runs,
        and for the same reason: opacity over time needs per-pixel alpha of a
        kind a backend can lack, and puikit already treats a colour flash as
        what a "highlight" degrades to where it cannot composite.
        """
        spec = self._spec
        base = {"fg": spec["fg"], "bg": spec["bg"]}
        started = time.monotonic()

        def tick() -> bool:
            if self._closed:
                return False
            t = (time.monotonic() - started) / _screen_mark.FLASH_SECONDS
            if t >= 1.0:
                spec["fg"], spec["bg"] = base["fg"], base["bg"]
                self._backend._draw_mark(self)
                return False
            for role in ("fg", "bg"):
                colour = self._flash_from[role]
                if colour is not None:
                    spec[role] = _screen_mark.mix_rgb(colour, base[role], t)
            self._backend._draw_mark(self)
            return True

        self._flash_from = {
            role: _screen_mark.lift_rgb(base[role]) if base[role] is not None else None
            for role in ("fg", "bg")
        }
        for role in ("fg", "bg"):
            if self._flash_from[role] is not None:
                spec[role] = self._flash_from[role]
        self._backend._draw_mark(self)
        self._backend.request_animation_ticks(tick)

def _global_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    backend = _hwnd_backends.get(hwnd)
    if backend is not None:
        return backend._handle_message(hwnd, msg, wparam, lparam)
    return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)


# Kept at module scope so the ctypes callback trampoline is never garbage
# collected while any window using this class still exists.
_WNDPROC_TRAMPOLINE = native.WNDPROC(_global_wndproc)


#: Resource id of the application icon embedded in the host .exe. Resource
#: compilers assign id 1 to the first ICON in a script (as XeFM's does:
#: ``1 ICON "XeFM.ico"``), and it is the de-facto convention for the app icon.
_APP_ICON_RESOURCE_ID = 1


#: The (large, small) app icons, loaded once - see _load_app_icons.
_app_icons: tuple[int, int] | None = None


def _load_app_icons() -> tuple[int, int]:
    """
    Load the host executable's embedded application icon as a (large, small)
    HICON pair for the window class - this is what shows in the title-bar
    top-left, the taskbar, and Alt-Tab.

    Falls back to the generic system application icon when the running module has
    no such resource (e.g. under a bare ``python.exe`` in development), so a
    window always has *some* icon rather than a blank one.

    **Loaded once and kept.** LoadImageW without LR_SHARED hands back icons
    the caller owns, and nothing destroyed them: each call leaked 6 GDI and 2
    USER objects (measured, crftwr/keyhac#185). That was invisible while only
    window-class registration and a startup set_tray called it, and not once
    set_tray / set_tray_image ran on every tray state change and animation
    frame - twice a second, the process's 10,000-object GDI quota was gone in
    about 14 minutes, and every drawing in it failed. The window class holds
    these icons for the life of the process anyway, so one load is the right
    count.
    """
    global _app_icons
    if _app_icons is None:
        _app_icons = _load_app_icons_uncached()
    return _app_icons


def _load_app_icons_uncached() -> tuple[int, int]:
    """The one load behind _load_app_icons."""
    u = native.user32
    # HICON/HANDLE returns must be pointer-width, or ctypes truncates them to a
    # 32-bit int and hands back an invalid handle.
    u.LoadImageW.restype = ctypes.c_void_p
    u.LoadIconW.restype = ctypes.c_void_p

    IMAGE_ICON = 1
    LR_DEFAULTCOLOR = 0x0000
    IDI_APPLICATION = 32512
    SM_CXICON, SM_CYICON = 11, 12
    SM_CXSMICON, SM_CYSMICON = 49, 50

    hinst = native.get_module_handle()

    def _load(cx: int, cy: int) -> int:
        return u.LoadImageW(
            ctypes.c_void_p(hinst),
            ctypes.c_void_p(_APP_ICON_RESOURCE_ID),  # MAKEINTRESOURCE(1)
            IMAGE_ICON, cx, cy, LR_DEFAULTCOLOR,
        ) or 0

    h_big = _load(u.GetSystemMetrics(SM_CXICON), u.GetSystemMetrics(SM_CYICON))
    h_small = _load(u.GetSystemMetrics(SM_CXSMICON), u.GetSystemMetrics(SM_CYSMICON))
    if not h_big:
        # No app icon embedded in this module - use the OS default so the window
        # is not left iconless.
        h_big = u.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0
        h_small = h_small or h_big
    return h_big, h_small


def _load_icon_file(path: str) -> int:
    """Load a ``.ico`` file as an HICON at the small-icon metric (what the
    tray renders at: 16 px at 100% DPI, scaling with the display). The shell
    picks the best-fitting size out of the file. Returns 0 on failure; the
    caller owns the handle (DestroyIcon)."""
    u = native.user32
    u.LoadImageW.restype = ctypes.c_void_p

    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    SM_CXSMICON, SM_CYSMICON = 49, 50

    return u.LoadImageW(
        None, path, IMAGE_ICON,
        u.GetSystemMetrics(SM_CXSMICON), u.GetSystemMetrics(SM_CYSMICON),
        LR_LOADFROMFILE,
    ) or 0


class _ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", ctypes.c_int), ("xHotspot", ctypes.c_ulong),
                ("yHotspot", ctypes.c_ulong), ("hbmMask", ctypes.c_void_p),
                ("hbmColor", ctypes.c_void_p)]


def _taskbar_ink() -> tuple[int, int, int]:
    """The taskbar's text colour: black on a light taskbar, else white."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows"
                            r"\CurrentVersion\Themes\Personalize") as key:
            light = winreg.QueryValueEx(key, "SystemUsesLightTheme")[0]
    except OSError:
        light = 0
    return (0, 0, 0) if light else (255, 255, 255)


def _badged_icon(h_icon: int, color: tuple[int, int, int]) -> int:
    """``h_icon`` on a steady badge: see ``_tray_icon``."""
    return _tray_icon(h_icon, color)


def _tray_icon(h_icon: int, badge: tuple[int, int, int] | None = None,
               opacity: float = 1.0, busy_at: float | None = None,
               template: bool = False) -> int:
    """A copy of ``h_icon`` at the small-icon metric, with what macOS puts
    round its status item drawn in: a rounded square in ``badge`` halfway to
    the taskbar's ink under it at ``opacity``, and with ``busy_at`` (0 to 1)
    the busy bar under it, its stroke that far along. A ``template`` icon is
    a shape only, as on macOS: it is drawn in the taskbar's ink, whole on the
    backing; any other is drawn a little smaller, the colour round it. 0 on
    failure. The caller owns the returned handle (DestroyIcon).

    Drawn into a 32-bit DIB with straight alpha, which is the form
    CreateIconIndirect takes for an alpha icon: the icon first (DrawIconEx
    keeps its alpha), then the colour blended in under it with an
    anti-aliased edge, so its corners are round rather than a staircase at
    16 px."""
    if not h_icon:
        return 0
    u, g = native.user32, native.gdi32
    SM_CXSMICON = 49
    DI_NORMAL = 0x0003
    size = u.GetSystemMetrics(SM_CXSMICON) or 16
    u.DrawIconEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                             ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                             ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    u.DrawIconEx.restype = ctypes.c_int
    u.CreateIconIndirect.argtypes = [ctypes.POINTER(_ICONINFO)]
    u.CreateIconIndirect.restype = ctypes.c_void_p
    g.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                               ctypes.c_uint, ctypes.c_void_p]
    g.CreateBitmap.restype = ctypes.c_void_p

    hdc = g.CreateCompatibleDC(None)
    if not hdc:
        return 0
    info = native.BITMAPINFO()
    info.bmiHeader.biSize = ctypes.sizeof(native.BITMAPINFOHEADER)
    info.bmiHeader.biWidth = size
    info.bmiHeader.biHeight = -size          # top-down rows
    info.bmiHeader.biPlanes = 1
    info.bmiHeader.biBitCount = 32
    info.bmiHeader.biCompression = native.BI_RGB
    bits = ctypes.c_void_p()
    color_bitmap = g.CreateDIBSection(hdc, ctypes.byref(info),
                                      native.DIB_RGB_COLORS,
                                      ctypes.byref(bits), None, 0)
    mask = None
    try:
        if not color_bitmap:
            return 0
        previous = g.SelectObject(hdc, color_bitmap)
        x, y, side, bar = _tray_motion.layout(
            size, badge is not None and not template, busy_at is not None)
        u.DrawIconEx(hdc, x, y, h_icon, side, side, 0, None, DI_NORMAL)
        g.SelectObject(hdc, previous)

        pixels = (ctypes.c_ubyte * (size * size * 4)).from_address(bits.value)
        # Halfway to the taskbar's ink, as on macOS: it stands apart from the
        # taskbar the way its text does.
        ink = _taskbar_ink()
        if template:
            _tray_motion.ink_in(pixels, size, ink)
        if busy_at is not None:
            _tray_motion.busy_bar(pixels, size, x, y + side - bar, side, bar, ink, busy_at)
        if badge is not None:
            _tray_motion.back_with(pixels, size, _tray_motion.mix(badge, ink), opacity)

        mask = g.CreateBitmap(size, size, 1, 1, None)
        icon_info = _ICONINFO(1, 0, 0, mask, color_bitmap)
        return u.CreateIconIndirect(ctypes.byref(icon_info)) or 0
    finally:
        if mask:
            g.DeleteObject(mask)
        if color_bitmap:
            g.DeleteObject(color_bitmap)
        g.DeleteDC(hdc)


def _register_window_class() -> None:
    global _class_registered
    if _class_registered:
        return
    wc = native.WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(native.WNDCLASSEXW)
    wc.style = native.CS_HREDRAW | native.CS_VREDRAW | native.CS_OWNDC
    wc.lpfnWndProc = _WNDPROC_TRAMPOLINE
    wc.hInstance = native.get_module_handle()
    wc.hCursor = native.user32.LoadCursorW(None, ctypes.c_void_p(native.IDC_ARROW))
    h_icon, h_icon_sm = _load_app_icons()
    if h_icon:
        wc.hIcon = h_icon
    if h_icon_sm:
        wc.hIconSm = h_icon_sm
    wc.lpszClassName = _CLASS_NAME
    atom = native.user32.RegisterClassExW(ctypes.byref(wc))
    if not atom and ctypes.get_last_error() != _ERROR_CLASS_ALREADY_EXISTS:
        raise OSError(f"RegisterClassExW failed: {ctypes.get_last_error()}")
    _class_registered = True


_AUTOSAVE_REGISTRY_ROOT = r"Software\PuiKit\FrameAutosave"


def _apps_use_light_theme() -> bool:
    """Settings > Personalization > Colors, "Choose your app mode". Light where
    the value is absent, as Windows treats it."""
    import winreg
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return bool(winreg.QueryValueEx(key, "AppsUseLightTheme")[0])
    except OSError:
        return True


def _load_autosave_rect(name: str) -> tuple[int, int, int, int] | None:
    """Read back a frame saved by `_save_autosave_rect`, or None if unset/invalid."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{_AUTOSAVE_REGISTRY_ROOT}\\{name}") as key:
            value, _ = winreg.QueryValueEx(key, "Frame")
        x, y, w, h = (int(part) for part in value.split(","))
        return x, y, w, h
    except (OSError, ValueError):
        return None


def _save_autosave_rect(name: str, x: int, y: int, w: int, h: int) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{_AUTOSAVE_REGISTRY_ROOT}\\{name}") as key:
        winreg.SetValueEx(key, "Frame", 0, winreg.REG_SZ, f"{x},{y},{w},{h}")


def _autosave_rect_on_screen(x: int, y: int, w: int, h: int) -> bool:
    """Whether a saved frame would actually be reachable if restored: a
    positive size on some current monitor. Guards against restoring a frame
    from a since-disconnected display, or the minimized placeholder rect at
    (-32000, -32000) that pre-fix saves could persist — either would show a
    window the user cannot find. Falling back to the default frame is always
    the better outcome."""
    if w <= 0 or h <= 0:
        return False
    rect = wintypes.RECT(x, y, x + w, y + h)
    return bool(native.user32.MonitorFromRect(ctypes.byref(rect), native.MONITOR_DEFAULTTONULL))


def _decode_image_file(path: Any, side: Any) -> Any:
    """The image worker's decode (xefm#732): WIC, with this thread's own
    factory, down to premultiplied pixels — see ``native.wic_decode_pixels``.
    An SVG goes to resvg instead (Direct2D's own SVG draws no text), rendered
    at the size the draw needs, in the same premultiplied BGRA."""
    if _resvg.is_svg(path) and _resvg.available():
        rendered = _resvg.render(path, side)
        if rendered is None:
            return None
        rgba, w, h, full_w, full_h = rendered
        # The sixth item: a vector, which may be asked for any size.
        return _resvg.premultiplied_to_bgra(rgba), w, h, full_w, full_h, True
    return native.wic_decode_pixels(native.wic_thread_factory(), str(path), side)


class WindowsBackend(Backend):
    """Windows GUI backend (ctypes + Direct2D/DirectWrite). Coordinates stay
    base unit-based; this backend owns the base unit size and converts to
    pixels at render time."""

    PROFILE = CapabilityProfile(
        {
            **PROFILE_GUI_DESKTOP,
            "drag_and_drop": True,  # drop-IN: IDropTarget + RegisterDragDrop (_win32_dragdrop.py)
            "os_drag_drop": True,  # drag-OUT: IDropSource + DoDragDrop (_win32_dragdrop.py)
            "os_share": True,      # share_files: DataTransferManager (_win32_share.py)
            "ime": True,  # mode-gated, inline preedit (_win32_ime.py)
            "system_tray": True,  # set_tray: Shell_NotifyIconW tray icon + menu
            "system_notifications": True,  # post_notification: the tray icon's toast
            # Unused by any PuiKit app to date (see MacOSBackend.PROFILE, which
            # leaves the same three False) — not on this backend's punch list.
            "clipboard_rich": False,
            "native_file_dialog": False,
            "multi_window": True,  # create_window: a real HWND per window, each
                                   # with its own DXGI swap chain on the shared
                                   # D3D device (see WinWindowHandle).
            "media_keys": False,
            "post_effects": True,  # Direct2D-effects CRT composite (set_post_effect)
            "background": True,  # a wallpaper image drawn under the UI in the
                                 # render pass (see set_background).
            "background_shader": True,  # GPU (D3D11 + HLSL) fragment-shader
                                        # background; gated on HAVE_D3D_SHADER below.
            "foreground_shader": True,  # a scene over everything (set_foreground);
                                        # gated with the background's.
            "background_scene": True,   # Scene (puikit.gpu on the D3D device) as the
            "foreground_scene": True,   # background and the foreground (_d3d_scene),
            "scene_draw": True,         # its content the app's draw(frame) (layer 1)
            "scene_graph": True,        # or a RenderGraph (layer 2); gated below.
        }
    )

    @property
    def capabilities(self) -> CapabilityProfile:
        # Declare the shader background only when the D3D11 shader-compile path is
        # actually usable (d3dcompiler present); otherwise the app falls back to a
        # segment background or a solid color, same as the macOS Metal gate.
        if not HAVE_D3D_SHADER:
            return CapabilityProfile({**self.PROFILE, "background_shader": False,
                                      "foreground_shader": False, "background_scene": False,
                                      "foreground_scene": False, "scene_draw": False,
                                      "scene_graph": False})
        return self.PROFILE

    def __init__(
        self,
        width: int = 100,
        height: int = 30,
        title: str = "PuiKit",
        base_font: Font | None = None,
        ui_font: Font | None = None,
        frame_autosave_name: str | None = None,
        style: WindowStyle | None = None,
        activation_policy: str = "regular",
        main_window_close: str = "quit",
        start_hidden: bool = False,
    ):
        self._initial_size = (width, height)
        self._title = title
        # How the window is framed/layered (capability "window_styles"); None
        # is equivalent to WindowStyle() and reproduces the classic app window.
        self._window_style = style if style is not None else WindowStyle()
        # Accepted for signature parity with MacOSBackend; Dock activation
        # policy is a macOS concept, so it is a no-op here.
        self._activation_policy = activation_policy
        # "hide": the close button hides the main window instead of quitting
        # (re-shown via show_main_window(), e.g. from the tray menu).
        self._main_window_close = main_window_close
        # True: open() creates the window without showing it (a tray app
        # restoring a hidden-at-exit main window); show_main_window() reveals
        # it. Everything else about open() — fonts, swap chain, timers — is
        # unaffected, so the event loop runs normally while hidden.
        self._start_hidden = start_hidden
        self._tray_installed = False
        self._notification_click = None  # post_notification's on_click
        self._tray_menu = None
        self._tray_hicon = 0  # HICON loaded from set_tray(image=…); ours to destroy
        self._tray_badge = None  # the badge color, re-drawn on each image swap
        self._tray_image = None  # the .ico set_tray or set_tray_image gave
        self._tray_blinking = False
        self._tray_busy = False
        self._tray_moving = False  # whether a redraw is due for the badge's pulse or the bar
        self._tray_on_click = None  # set_tray's on_click: a left click calls it
        self._tray_on_menu = None   # set_tray's on_menu: called before the menu opens
        # Windows has no built-in analogue of AppKit's NSWindow frame-autosave,
        # so this is emulated with a registry value under this name: the frame
        # is restored from it on open() and written back to it in close().
        # None (the default) keeps opening at the initial size with no restore.
        self._frame_autosave_name = frame_autosave_name
        # The base font is the monospaced grid font, named with the same Font
        # descriptor a text widget uses. The base unit (the layout's length
        # unit) is derived from this font's glyph box on open.
        self._base_font = base_font or Font(size=14.0, monospace=True)
        self._appearance: str | None = None   # set_appearance
        self._appearance_asked = False
        # Default *proportional* face for an unnamed non-monospace Font() (see
        # _font_params). None keeps the OS UI font (Segoe UI). Only its family is
        # read; size comes from the base font.
        self._ui_font = ui_font
        self._base_w = 1.0
        self._base_h = 1.0
        # Pixels from a row's top to the baseline every default-face run shares
        # (_init_fonts; docs/font_system.md §3.1).
        self._line_ascent = 0.0
        # Physical pixels per DIP for the window's current monitor (1.0 == 96
        # DPI / 100% scaling). Set from the real monitor DPI on open() and on
        # WM_DPICHANGED. Font point sizes are multiplied by it (see
        # _font_params) so glyphs rasterize at the display's true pixel
        # density; the base unit, derived from the scaled base font, scales
        # with it, so all base-unit layout stays resolution-independent.
        self._dpi_scale = 1.0
        self._hwnd = 0
        self._d2d_factory: Any = None
        self._dwrite_factory: Any = None
        # Grid text runs as spaced text layouts (see _grid_segment_layout),
        # least recently drawn first; None marks a run that cannot be batched.
        self._grid_layouts: "OrderedDict[tuple, Any]" = OrderedDict()
        self._grid_plans: dict[tuple, tuple] = {}
        self._grid_plans_widened: Any = None
        # Flow runs as drawn (see _flow_layout): (layout, line baseline),
        # least recently drawn first.
        self._flow_layouts: "OrderedDict[tuple, tuple[Any, float]]" = OrderedDict()
        # Custom DirectWrite collection of the bundled Noto faces, loaded once
        # (lazily); None once loading has been attempted and failed/skipped, so
        # the backend falls back to the OS fonts.
        self._font_collection: Any = None
        self._font_collection_loaded = False
        # `_render_target` is an ID2D1DeviceContext (see _win32_native.py's
        # D3D11/DXGI/Direct2D-1.1 section) bound to `_swap_chain`'s back
        # buffer (`_target_bitmap`) -- everything else in this file keeps
        # calling it through the plain ID2D1RenderTarget rt_* functions,
        # since a device context is a strict superset of that vtable.
        self._render_target: Any = None
        self._d3d_device: Any = None
        self._d2d_device: Any = None
        self._swap_chain: Any = None
        self._target_bitmap: Any = None
        # One reusable Gaussian Blur effect for draw_shadow (see
        # _render_shadow) -- effects are meant to be persistent and
        # reconfigured, not recreated every frame, same reasoning as the one
        # reusable `_brush` below.
        self._shadow_effect: Any = None
        # Recorded caster silhouettes feeding that blur, keyed by geometry (see
        # _prepare_shadows). Built outside the frame's draw batch, and kept
        # across frames while the display list still draws them.
        self._shadow_casters: dict[tuple, Any] = {}
        # Active CRT post-processing effect (set_post_effect), or None. When set,
        # _render draws the UI through a Direct2D-effects graph (_effect_ui) and
        # the overlays over it (_render_crt_overlays). See
        # puikit.posteffect.PostEffect.
        self._post_effect: Any | None = None
        # The persistent effect graph consuming it, (re)built by _build_crt_chain
        # whenever the effect or the render target changes; None while there's no
        # effect (or before the target exists). Holds the ID2D1Effect objects
        # (reconfigured, not recreated, each frame) — a dict of ComPtrs.
        self._crt: dict[str, Any] | None = None
        # Text drop-shadow params (offset dx, dy; core alpha; blur sigma — see
        # _drop_shadow_params) from the active effect's ``drop_shadow``, or None.
        # Unlike the CRT composite this is not a full-frame pass — each text run
        # is drawn through the text buffer under itself (_shadow_run), so a
        # drop-shadow-only theme needs no composite.
        self._drop_shadow: tuple[float, float, float, float] | None = None
        # The text drop shadow's buffer (_shadow_run): made on the first run
        # with a shadow, released when the shadow goes. And the run plans of
        # the last few display lists (_text_shadow_plan).
        self._text_buffer: "_TextBuffer | None" = None
        # The text buffer's height in window heights (_grow_text_buffer).
        self._text_buffer_rows = 2.0
        self._shadow_plans: dict[int, tuple] = {}
        # The current draw's render target: the swap-chain bitmap, the UI bitmap,
        # or a command list recording the UI for a post effect (_record_display_list).
        self._frame_target: Any = None
        # The UI bitmap: the display list drawn into an offscreen bitmap, drawn
        # over the background on every frame until the list changes (see
        # _acquire_ui_cache). _ui_cache is that bitmap while it holds the
        # current list, else None; _ui_bitmap keeps the bitmap itself.
        self._ui_cache: Any = None
        # A solid brush per (colour, alpha) the frames draw with (see _set_brush).
        self._brushes: dict[tuple, Any] = {}
        # Rolling "vertical hold" band animation state (None = no roll running);
        # see _sync_roll / _crt_roll_tick.
        self._crt_roll: dict[str, Any] | None = None
        # Roll gating: last input time and whether our window is active. A roll
        # only *starts* while the app is in use, so its 60fps sweep doesn't run
        # (and redraw) while the user is away or in another app.
        self._last_input_time = 0.0
        self._window_active = True
        # Set for the one frame a roll finishes so _on_animation_tick forces a
        # final repaint to clear the band, even though the roll is no longer active.
        self._roll_needs_clear = False
        self._brush: Any = None
        self._handler: EventHandler | None = None
        self._quit_requested = False
        self._main_thread_lock = threading.Lock()
        self._main_thread_callbacks: list[Callable[[], None]] = []
        # call_later one-shots: WM_TIMER id -> callback. Ids start above
        # _TIMER_ID so the animation timer's id can never collide.
        self._later_timers: dict[int, Callable[[], None]] = {}
        self._later_timer_next_id = 1000
        # call_later(0) calls, in order: run by the event loop once no input
        # waits (_run_soon), not by a timer.
        self._soon: list[tuple[int, Callable[[], None]]] = []
        self._soon_timer_armed = False
        # Presses of a folded key repeat still to dispatch (see _dispatch_repeats).
        self._repeats_left = 0
        # Display list double buffer: widgets fill `_back`, WM_PAINT reads
        # `_front`. Accessed through the _front/_back properties, which route
        # to the active secondary window's own pair when one is scoped.
        self._back_main: list[tuple] = []
        self._front_main: list[tuple] = []
        # The frame pipeline (xefm Discussion #901, _render_thread.py): with
        # it, WM_PAINT hands the presented list to a render thread instead of
        # replaying it here. Decided now because the D2D factory and the D3D
        # device are created thread-safe for it; the thread starts in open().
        self._pipeline = pipeline_wanted()
        self._render_thread: RenderThread | None = None
        # Creating a text format is check-then-create on both threads with a
        # pipeline (measuring here, drawing there); two racing creations would
        # leak one format and key caches by an address that is then freed.
        self._format_lock = threading.RLock()
        # PUIKIT_FPS=1: a frame-rate line logged once a second (_frame_stats.py).
        self._stats = _frame_stats.FrameStats(self._pipeline) if _frame_stats.wanted() else None
        self._gpu_timer = None
        self._gpu_timer_failed = False
        # Secondary windows (capability multi_window), and the one currently
        # scoped by _window_scope (None == the main window).
        self._secondary_windows: list[WinWindowHandle] = []
        # Live screen marks, and the DC render target + brush they all draw
        # through (built on first use, since most apps never make a mark).
        self._markers: set = set()
        self._mark_rt: Any = None
        self._mark_brush: Any = None
        self._hwnd_windows: dict[int, WinWindowHandle] = {}
        self._active_win: WinWindowHandle | None = None
        # set_clear_color, per window (None: the main window).
        self._clear_colors: dict = {}
        # set_pointer_shape, per window (None: the main window): the name asked
        # for and its HCURSOR. _cursor_hwnd is the window whose client area the
        # pointer is in, 0 when it is in none of ours.
        self._pointer_cursors: dict[WinWindowHandle | None, tuple[str | None, int | None]] = {}
        self._cursor_hwnd = 0
        self._fonts: dict[TextAttribute, Any] = {}
        # Per-Style text formats cached by (Font, bold, italic).
        self._style_fonts: dict[tuple, Any] = {}
        # Embedded CJK (Noto CJK JP) text formats, mirroring the two above but
        # naming the CJK family — used for the CJK segments of a run. Populated
        # only when the optional CJK files are bundled (_cjk_available).
        self._cjk_available = False
        self._cjk_fonts: dict[TextAttribute, Any] = {}   # grid (mono) CJK formats
        self._style_cjk_fonts: dict[tuple, Any] = {}     # flow CJK formats
        # Baseline shift (px) per (primary_fmt, cjk_fmt) pair, so a CJK segment
        # sits on the primary font's baseline (see _cjk_baseline_dy).
        self._cjk_dy_cache: dict[tuple, float] = {}
        # What a run's font resolves to, by the Font object's identity (see
        # _font_by_identity): the formats, and for grid text its baselines.
        self._fonts_by_id: dict[tuple, tuple] = {}
        self._line_height_cache: dict[int, float] = {}
        self._font_metrics_cache: dict[int, tuple[float, float]] = {}
        self._width_cache: dict[tuple, float] = {}
        # measure_text's answers by (text, style), in front of the font lookup
        # it would otherwise repeat per call; dropped whenever fonts change.
        self._measure_memo: dict[tuple, float] = {}
        # Counts the resets of the measures above; Panel keeps its own memo of
        # default-style widths and drops it when this moves.
        self._measure_epoch = 0
        self._animations: dict[int, Animation] = {}
        self._anim_timer_running = False
        self._last_frame_at = 0.0     # when the main window's last frame started
        # Deadline for the next animation tick, time.monotonic()-based. Both
        # tick sources (the event loop's bounded wait and WM_TIMER) go through
        # _pump_animation_tick, which honors this, so whichever gets there first
        # drives the frame and the other one no-ops.
        self._anim_next_tick = 0.0
        # When the main window last painted (see _paint_if_starved).
        self._last_paint = 0.0
        self._tick_callbacks: list[Any] = []
        self._transform_stack: list[Any] = [native.D2D1_MATRIX_3X2_F.identity()]
        self._input_caret: tuple[float, float] = (0.0, 0.0)
        # IME mode-gating (see _win32_ime.py): the window's default input
        # context, detached in command mode and re-attached in text mode.
        self._text_input_active = False
        self._default_himc = 0
        # Which HWND begin_text_input() last engaged, so closing a secondary
        # window that still holds text input releases the flag (its Panel goes
        # away with it and never gets to call end_text_input).
        self._text_input_hwnd = 0
        # Set while end_text_input cancels a composition: the IME answers at
        # once, from inside that call, and the call is made while a frame is
        # drawn (see _dispatch).
        self._cancelling = 0
        # WM_CHAR delivers one UTF-16 code unit per message; a non-BMP
        # character (astral emoji, some CJK) arrives as a high surrogate then
        # a low one across two messages — this holds the high half while
        # waiting for its pair (see _on_char).
        self._pending_high_surrogate: int | None = None
        self._drop_target: Any = None  # the live IDropTarget (_win32_dragdrop.DropTarget), once open()
        self._menu_responder: Any = None
        self._menu_bar_hmenu = 0
        self._tracking_mouse = False
        self._wic_factory: Any = None
        # The WIC decoder extension list, enumerated once (see image_formats).
        # Codecs are installed and uninstalled by the user, but not while the
        # process is looking.
        self._formats_cache: frozenset[str] | None = None
        # Decoded ID2D1Bitmaps keyed by source identity
        # (puikit.image.source_key): (bitmap, natural_w, natural_h), or None for
        # a source that failed to decode (so a missing/corrupt image doesn't
        # retry-and-fail every single frame).
        #
        # Identity rather than path, because the same path holds different
        # pixels after a rebuild and a RasterImage has no path at all; budgeted
        # rather than unbounded, because a raster admits pictures measured in
        # tens of megabytes each. Evicting releases the ID2D1Bitmap — a COM
        # reference nothing else is holding.
        self._image_cache = ImageCache(
            on_evict=lambda cached: cached.image[0].release(),
            wake=self._wake_image_cache)
        # Files decoded off the UI thread (xefm#732): the worker, created on the
        # first file, the cache keys it is decoding right now, and when the
        # frame being drawn stops waiting for it (_image_loader.FRAME_WAIT).
        self._image_loader: _loader.ImageLoader | None = None
        self._image_jobs: set[Any] = set()
        self._image_wait_deadline: float | None = None
        # Active background behind the UI (set_background): a Shader (GPU), a
        # Wallpaper (static image), or None (solid). A Shader drives a per-frame
        # tick and is composited beneath the UI; a Wallpaper the render pass draws.
        self._background: Any | None = None
        # The scene's clock (seconds of *animated* time), rate, fade, seeds and
        # tick state (SceneMotion; the _bg_* names alias it, as on macOS).
        self._bg_motion = SceneMotion()
        # Opacity of UI surface fills (1 = opaque UI); lower composites them
        # translucently so a background behind them shows through. Backend-wide and
        # background-agnostic — set from the active theme via set_surface_opacity.
        self._surface_opacity: float = 1.0
        # Nesting depth of reveal-exempt (opaque overlay) groups during the render
        # pass; while > 0 the surface reveal does not dissolve fills, so an overlay
        # layer (a modal dialog) occludes the base instead of showing it through.
        self._reveal_exempt_depth: int = 0
        # GPU background (Shader kind): the D3D11 renderer + composition swap chain,
        # created lazily the first time a shader background is set (see
        # _sync_shader_layer), so an app that never uses one pays nothing.
        self._d3d_shader: Any = None
        # How finely the shader background renders here, measured (_render_scale).
        self._bg_scale = ScaleCalibration()
        self._bg_size_seen: tuple = ()
        self._bg_size_since = 0.0
        self._bg_opacity = 1.0
        # The foreground (set_foreground): a scene over the UI and the post
        # effect, rendered into a texture of its own cleared to transparent and
        # composited last with premultiplied alpha. Its own renderer, motion and
        # share of the GPU.
        self._foreground: Any = None
        self._fg_d3d: Any = None
        self._fg_motion = SceneMotion()
        self._fg_scale = ScaleCalibration()
        self._fg_size_seen: tuple = ()
        self._fg_size_since = 0.0
        self._fg_opacity = 1.0
        self._fg_tex: Any = None            # this frame's (_render)

    # --- lifecycle -----------------------------------------------------------

    def open(self) -> None:
        self._note_ui_thread()
        # Per-monitor DPI awareness must be set before the first window is
        # created; otherwise Windows bitmap-stretches a 96-DPI surface and text
        # blurs on any display scaled above 100%. Setting it here (rather than
        # in a manifest) covers both the bundled app and plain `python -m xefm`.
        native.set_process_dpi_awareness()
        _register_window_class()

        # Create the window at a provisional size first so its monitor DPI can
        # be read (per-monitor aware), then derive the base unit and correct the
        # frame to the requested base-unit size. Layouts re-resolve from the
        # live size each render, so the provisional size is never shown.
        # Through the shared helper, which this used to duplicate line for
        # line - the drift its docstring promises cannot happen was already
        # here, and a flag added to one would have missed the other.
        ex_style, win_style = _window_style_flags(self._window_style)
        self._hwnd = native.user32.CreateWindowExW(
            ex_style,
            _CLASS_NAME,
            self._title,
            win_style,
            100,
            100,
            800,
            600,
            None,
            None,
            native.get_module_handle(),
            None,
        )
        if not self._hwnd:
            raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
        _hwnd_backends[self._hwnd] = self
        self._apply_appearance(self._hwnd)

        # _rebuild_fonts, not _init_fonts: text formats resolved *before* the
        # window existed were built at the placeholder 1.0 scale, and they live
        # in _style_fonts, which _init_fonts does not touch. A Panel measures at
        # set_layout() time -- before open() -- so a content-sized widget's
        # proportional UI font is normally already cached by now, and on a HiDPI
        # monitor it would keep rasterizing (and measuring) at half size next to
        # correctly scaled grid text. Discard everything DPI-derived instead.
        self._dpi_scale = native.get_dpi_for_window(self._hwnd) / 96.0
        self._rebuild_fonts()
        self._apply_initial_frame()

        self._create_render_resources()

        # Command mode is the default focus state (no text widget starts
        # focused), so the IME starts disabled; begin_text_input re-attaches
        # the saved default context. See _win32_ime.py.
        self._default_himc = _win32_ime.disable_ime(self._hwnd)
        # OLE must be initialized on this thread before RegisterDragDrop.
        _win32_dragdrop.ensure_ole_initialized()
        self._drop_target = _win32_dragdrop.register_drop_target(
            self._hwnd, self._dispatch_file_drop, self._query_file_drag)

        if self._pipeline:
            self._render_thread = RenderThread(self._render_on_thread, name="puikit-render")

        if not self._start_hidden:
            show_cmd = native.SW_SHOW if self._window_style.activates else native.SW_SHOWNA
            native.user32.ShowWindow(self._hwnd, show_cmd)
            native.user32.UpdateWindow(self._hwnd)

    def _apply_initial_frame(self) -> None:
        """Size (and optionally position) the window to the requested base-unit
        size in physical pixels, or restore the saved autosave frame. Called
        once from open(), after the base unit is known for this monitor's DPI."""
        flags = native.SWP_NOZORDER | native.SWP_NOACTIVATE
        if self._frame_autosave_name:
            saved = _load_autosave_rect(self._frame_autosave_name)
            if saved is not None and _autosave_rect_on_screen(*saved):
                x, y, w, h = saved
                native.user32.SetWindowPos(self._hwnd, None, x, y, w, h, flags)
                return
        w_px = int(self._initial_size[0] * self._base_w)
        h_px = int(self._initial_size[1] * self._base_h)
        # (w, h) include the non-client frame; pad a bit so the *client* area
        # starts near the requested size (matches the old CreateWindow sizing).
        native.user32.SetWindowPos(self._hwnd, None, 100, 100, w_px + 16, h_px + 39, flags)

    @_holds_render_lock
    def _rebuild_fonts(self) -> None:
        """Recreate every cached text format at the current DPI scale and
        re-derive the base unit from the rescaled base font. Called whenever
        _dpi_scale changes -- from open(), once the window's monitor is known,
        and on WM_DPICHANGED -- so glyphs re-rasterize at the new pixel density.
        Safe between frames: the display list stores Style objects and resolves
        them to text formats at paint time, never holding a format across
        frames."""
        self._drop_text_layouts()   # keyed by the formats released below
        for fmt in self._fonts.values():
            fmt.release()
        self._fonts.clear()
        for fmt in self._style_fonts.values():
            fmt.release()
        self._style_fonts.clear()
        self._forget_fonts_by_id()
        self._release_cjk_fonts()  # rebuilt by _init_fonts() below at the new DPI
        self._width_cache.clear()
        self._line_height_cache.clear()
        self._measure_memo.clear()
        self._measure_epoch += 1  # and the Panels' default-style memos (DrawContext.measure_text)
        self._font_metrics_cache.clear()
        self._invalidate_ui_cache()  # the UI bitmap's glyphs are at the old DPI
        self._init_fonts()

    def _create_render_resources(self) -> None:
        """Build the D3D11 device -> DXGI swap chain -> ID2D1DeviceContext
        chain (see _win32_native.py) and the reusable brush/shadow-blur
        effect that ride on top of it. Called from open() and, on device
        loss, from _recreate_render_target()."""
        cw, ch = self._client_size_px()
        self._d3d_device = native.create_d3d11_device(multithreaded=self._pipeline)
        self._d2d_device, self._render_target = native.create_d2d_device_context(self._d2d_factory, self._d3d_device)
        self._swap_chain = native.create_swapchain_for_hwnd(self._d3d_device, self._hwnd, cw, ch)
        self._target_bitmap = native.swapchain_bind_target(self._render_target, self._swap_chain, cw, ch)
        self._brush = native.rt_create_solid_color_brush(self._render_target, native.D2D1_COLOR_F(1, 1, 1, 1))
        self._brush_shared = self._brush
        self._brush_key = None
        # Grayscale text, said rather than left to the default: the UI bitmap
        # is transparent, and ClearType needs the pixels under a glyph. The
        # premultiplied swap-chain target was getting grayscale already (a
        # pixel readback matched it exactly, xefm#901), so this changes
        # nothing on screen - it only keeps a transition frame, drawn straight
        # into the frame, identical to the layer.
        native.rt_set_text_antialias_mode(self._render_target, native.D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE)
        self._shadow_effect = native.dc_create_effect(self._render_target, native.CLSID_D2D1GaussianBlur)
        native.effect_set_value_float(
            self._shadow_effect, native.D2D1_GAUSSIANBLUR_PROP_STANDARD_DEVIATION, _SHADOW_BLUR_SIGMA
        )
        self._frame_target = self._target_bitmap
        # Effects are bound to this device context, so (re)build the CRT chain
        # against the freshly created target — this also restores it after a
        # device-loss recreate, not just at first open.
        self._build_crt_chain()
        # Rebuild the shader renderer against the fresh D3D device if a shader
        # background is active (a device-loss recreate; at first open there is no
        # background yet, so this no-ops). _release_render_resources dropped the
        # stale one, which pointed at the now-freed device.
        self._sync_shader_layer()
        self._sync_foreground_renderer()   # likewise the foreground's
        # Secondary windows' swap chains live on the same device, so a
        # device-loss recreate has to rebuild theirs too (empty at first open).
        for handle in self._secondary_windows:
            self._create_window_surface(handle)

    def _release_render_resources(self) -> None:
        self._release_crt_chain()
        # Secondary swap chains ride on the device being torn down; drop them
        # first. The handles survive — _create_render_resources rebuilds their
        # surfaces on the new device.
        for handle in self._secondary_windows:
            self._release_window_surface(handle)
        # Made on this device context, so they cannot outlive it.
        self._release_ui_bitmap()
        self._release_text_buffer()
        for caster in self._shadow_casters.values():
            caster.release()
        self._shadow_casters.clear()
        # The shader renderer holds the D3D device's immediate context and its own
        # textures — tear it down before the device it lives on. It is rebuilt by
        # _create_render_resources when the device is recreated.
        if self._d3d_shader is not None:
            self._d3d_shader.close()
            self._d3d_shader = None
        if self._fg_d3d is not None:
            self._fg_d3d.close()
            self._fg_d3d = None
        if self._gpu_timer is not None:
            self._gpu_timer.release()
            self._gpu_timer = None
        self._drop_brushes()
        for attr in ("_shadow_effect", "_target_bitmap", "_brush", "_render_target", "_d2d_device", "_swap_chain", "_d3d_device"):
            obj = getattr(self, attr)
            if obj is not None:
                obj.release()
                setattr(self, attr, None)
        self._brush_shared = None
        self._frame_target = None

    def _save_autosave_frame(self) -> None:
        if not (self._frame_autosave_name and self._hwnd):
            return
        if native.user32.IsIconic(self._hwnd):
            # GetWindowRect on a minimized window reports the iconic
            # placeholder parked at (-32000, -32000), caption-bar sized;
            # persisting that strands the window far off-screen on the next
            # launch. The placement's rcNormalPosition is the restored-state
            # frame. Its workspace-vs-screen origin can differ by the work
            # area offset when the taskbar sits at the top/left edge — a
            # bounded skew, unlike the poisoned frame.
            wp = native.WINDOWPLACEMENT()
            wp.length = ctypes.sizeof(wp)
            if not native.user32.GetWindowPlacement(self._hwnd, ctypes.byref(wp)):
                return
            rect = wp.rcNormalPosition
        else:
            rect = wintypes.RECT()
            if not native.user32.GetWindowRect(self._hwnd, ctypes.byref(rect)):
                return
        _save_autosave_rect(
            self._frame_autosave_name,
            rect.left,
            rect.top,
            rect.right - rect.left,
            rect.bottom - rect.top,
        )

    def _render_on_thread(self) -> None:
        """One frame on the render thread (see _render_thread.py), holding its
        lock. The window may have gone between the request and now."""
        if self._hwnd and self._render_target is not None:
            self._render()

    def _stop_render_thread(self) -> None:
        """Finish the frame being drawn and end the render thread; frames are
        drawn on this thread from here on."""
        thread, self._render_thread = self._render_thread, None
        if thread is not None:
            thread.stop()

    def _close_impl(self) -> None:
        self._stop_render_thread()
        self._save_autosave_frame()
        if self._anim_timer_running and self._hwnd:
            native.user32.KillTimer(self._hwnd, _TIMER_ID)
        self._anim_timer_running = False
        self._animations.clear()
        self._tick_callbacks.clear()
        self._drop_text_layouts()   # keyed by the formats released below
        for fmt in self._fonts.values():
            fmt.release()
        self._fonts.clear()
        for fmt in self._style_fonts.values():
            fmt.release()
        self._style_fonts.clear()
        self._forget_fonts_by_id()
        self._release_cjk_fonts()
        if self._menu_bar_hmenu:
            from . import _win32_menu

            _win32_menu.destroy_menu_recursive(self._menu_bar_hmenu)
            self._menu_bar_hmenu = 0
        if self._image_loader is not None:
            self._image_loader.close()
            self._image_loader = None
        # Releases each held ID2D1Bitmap through the cache's own eviction hook.
        self._image_cache.clear()
        if self._wic_factory is not None:
            self._wic_factory.release()
            self._wic_factory = None
        # Marks before the render resources and the factory below: each is
        # a window of its own, and a backend that stopped without closing them
        # would leave rectangles painted over the user's screen with nothing
        # left to remove them.
        for marker in list(self._markers):
            marker.close()
        self._release_mark_target()
        self._release_render_resources()
        if self._font_collection is not None:
            self._font_collection.release()
            self._font_collection = None
        self._font_collection_loaded = False
        self._drop_text_layouts()
        if self._dwrite_factory is not None:
            self._dwrite_factory.release()
            self._dwrite_factory = None
        if self._d2d_factory is not None:
            self._d2d_factory.release()
            self._d2d_factory = None
        if self._hwnd:
            if self._drop_target is not None:
                _win32_dragdrop.revoke_drop_target(self._hwnd, self._drop_target)
                self._drop_target = None
            _hwnd_backends.pop(self._hwnd, None)
            native.user32.DestroyWindow(self._hwnd)
            self._hwnd = 0

    # --- fonts -----------------------------------------------------------------

    def _base_size_pt(self) -> float:
        return float(self._base_font.size) if self._base_font.size is not None else 14.0

    def _ensure_font_collection(self) -> Any:
        """The bundled-Noto DirectWrite collection, loaded on first use; None if
        the font files are absent (then the backend falls back to OS fonts)."""
        if not self._font_collection_loaded:
            self._font_collection_loaded = True
            if self._dwrite_factory is None:
                self._dwrite_factory = native.create_dwrite_factory()
            paths = [os.path.join(_FONT_DIR, f) for f in _BUNDLED_FONT_FILES]
            if all(os.path.exists(p) for p in paths):
                # Fold the optional CJK faces into the same collection when they
                # were downloaded, so their family names resolve for the CJK
                # segments. Their absence must NOT drop the (required) Latin
                # faces, so they are appended only when all present.
                cjk_paths = [os.path.join(_FONT_DIR, f) for f in _BUNDLED_CJK_FILES]
                have_cjk = all(os.path.exists(p) for p in cjk_paths)
                try:
                    self._font_collection = native.create_font_collection_from_files(
                        self._dwrite_factory, paths + (cjk_paths if have_cjk else []))
                    self._cjk_available = have_cjk and self._font_collection is not None
                except OSError:
                    self._font_collection = None
        return self._font_collection

    def _font_params(self, font: Font) -> tuple[str, int, bool, float]:
        """Map a Font descriptor to (family, weight, italic, size-in-points).
        DirectWrite's DWRITE_FONT_WEIGHT uses the same 100..900 CSS-like
        scale as puikit.font.FontWeight, so the same integer drives it
        directly with no remapping."""
        # Scale the point size to physical pixels: the render target draws in
        # raw device pixels (no ID2D1DeviceContext::SetDpi), so a HiDPI display
        # needs the glyphs rasterized larger to hit its true pixel density. The
        # base unit and every measure_* result are derived from this scaled
        # size, so they stay in resolution-independent base units regardless.
        size = float(font.size) if font.size is not None else self._base_size_pt()
        size *= self._dpi_scale
        weight = int(font.weight)
        italic = font.italic
        # A Style that names no family falls back to the backend's configured
        # default face for its role — the base (mono/grid) font for a monospace
        # request, the ui_font for a proportional one — so widgets share one
        # configurable pair. A default that itself names no family drops to the
        # bundled Noto pair (metrics-matched, so text does not clip), or the OS
        # mono/UI face if the bundled fonts are unavailable.
        family = font.family
        if family is None:
            default = self._base_font if font.monospace else self._ui_font
            family = default.family if default is not None else None
        if family is None:
            if self._ensure_font_collection() is not None:
                family = _BUNDLED_MONO if font.monospace else _BUNDLED_UI
            else:
                family = "Consolas" if font.monospace else "Segoe UI"
        return family, weight, italic, size

    def _create_text_format(self, font: Font, bold: bool = False, italic: bool = False) -> Any:
        # Lazily create the DWrite factory so font resolution (and the base
        # unit derivation below) also works standalone, without a window —
        # mirrors MacOSBackend.resolve_font, which similarly needs no window.
        if self._dwrite_factory is None:
            self._dwrite_factory = native.create_dwrite_factory()
        family, weight, font_italic, size = self._font_params(font)
        if bold:
            weight = max(weight, 700)
        style = 2 if (italic or font_italic) else 0  # DWRITE_FONT_STYLE_ITALIC
        # A bundled family (Latin or CJK) resolves from our custom collection;
        # anything else (an OS font, or an app-named family) uses the system
        # collection.
        bundled = family in _BUNDLED_FAMILIES or family in _BUNDLED_CJK_FAMILIES
        collection = self._ensure_font_collection() if bundled else None
        return native.dwrite_create_text_format(self._dwrite_factory, family, weight, style, size, collection=collection)

    def _create_cjk_text_format(self, font: Font, bold: bool = False, italic: bool = False) -> Any:
        """A text format like ``_create_text_format`` but naming the embedded
        Noto CJK JP family (mono for a monospace font, proportional otherwise) at
        the same size/weight/slant — used to draw a run's CJK segments. Weight is
        honored; the Regular-only CJK face is faux-bolded by DirectWrite, whose
        advances are weight-invariant, so measurement stays exact."""
        if self._dwrite_factory is None:
            self._dwrite_factory = native.create_dwrite_factory()
        _, weight, font_italic, size = self._font_params(font)
        if bold:
            weight = max(weight, 700)
        style = 2 if (italic or font_italic) else 0
        family = _BUNDLED_CJK_MONO if font.monospace else _BUNDLED_CJK_UI
        return native.dwrite_create_text_format(
            self._dwrite_factory, family, weight, style, size, collection=self._ensure_font_collection())

    def _init_fonts(self) -> None:
        self._forget_fonts_by_id()   # names the formats replaced below
        if self._d2d_factory is None:
            self._d2d_factory = native.create_d2d_factory(multithreaded=self._pipeline)
        self._fonts = {
            TextAttribute.NORMAL: self._create_text_format(self._base_font),
            TextAttribute.BOLD: self._create_text_format(self._base_font, bold=True),
        }
        # Grid CJK formats (the base/mono font), built once _ensure_font_collection
        # (called above via _create_text_format) has reported whether the CJK
        # faces are bundled. Grid text draws a CJK cell with these.
        if self._cjk_available:
            self._cjk_fonts = {
                TextAttribute.NORMAL: self._create_cjk_text_format(self._base_font),
                TextAttribute.BOLD: self._create_cjk_text_format(self._base_font, bold=True),
            }
        # Derived through DirectWrite (measure_text_dwrite), the same system
        # that measures every other Font request (measure_text/
        # measure_line_height) — using GDI here instead, as a first pass did,
        # measured Consolas's "M" advance as 10px vs DirectWrite's 7.7px for
        # the identical font/size. That mismatch is invisible for grid text
        # (each glyph gets its own clipped cell, sized whatever base_w is),
        # but it broke any *explicit* Font(monospace=True) request — like
        # LogView's pinned grid font — whose width is measured through
        # measure_text (DirectWrite) while wrap_columns assumed base_w (then
        # GDI): the two disagreed enough to wrap lines well short of the
        # actual pane width.
        if self._dwrite_factory is None:
            self._dwrite_factory = native.create_dwrite_factory()
        adv_w, _ = native.measure_text_dwrite(self._dwrite_factory, "M", self._fonts[TextAttribute.NORMAL])
        self._base_w = max(1.0, math.ceil(adv_w))
        # One line box for the two default faces (docs/font_system.md §3.1):
        # the unit is as tall as the taller ascent over the deeper descent, and
        # every default-face run puts its baseline at the taller ascent. For a
        # metrics-matched pair (the bundled Noto) this is the mono face's own
        # line, as before. DirectWrite's descent here holds the line gap.
        mono_ascent, mono_descent = native.font_line_metrics_dwrite(
            self._dwrite_factory, self._fonts[TextAttribute.NORMAL])
        # A format of its own, released here: _style_fonts must hold nothing
        # this early (open() checks it, so no pre-DPI format can survive).
        ui_format = self._create_text_format(Font())
        try:
            ui_ascent, ui_descent = native.font_line_metrics_dwrite(self._dwrite_factory, ui_format)
        finally:
            ui_format.release()
        self._line_ascent = max(mono_ascent, ui_ascent)
        self._base_h = max(1.0, math.ceil(self._line_ascent + max(mono_descent, ui_descent)))

    def _font_by_identity(self, kind: str, font: Any, bits: int) -> Any:
        """What ``kind`` resolved to for this very ``font`` object with these
        bold/italic ``bits``, or None.

        Every text command resolves its font, and the lookups by value hash
        the Font - a dataclass whose enum fields hash in Python - several
        times over: about a tenth of a file list's draw pass (xefm#901). A
        widget's Font is usually one long-lived object, so its identity finds
        the answer first. The entry holds the Font, so its id cannot be
        reused while the entry lives, and is checked against it anyway.
        Emptied with the formats (_forget_fonts_by_id)."""
        hit = self._fonts_by_id.get((kind, id(font), bits))
        if hit is not None and hit[0] is font:
            return hit[1]
        return None

    def _keep_font_by_identity(self, kind: str, font: Any, bits: int, value: Any) -> None:
        cache = self._fonts_by_id
        if len(cache) >= _FONTS_BY_ID_MAX:
            cache.clear()   # fonts made per draw (a dialog's Font()) never repeat
        cache[(kind, id(font), bits)] = (font, value)

    def _forget_fonts_by_id(self) -> None:
        self._fonts_by_id.clear()

    def _resolve_style_font(self, style: Style) -> Any:
        font = style.font
        a = int(style.attr)
        fmt = self._font_by_identity("text", font, a & _A_BOLD_ITALIC)
        if fmt is not None:
            return fmt
        fmt = self._resolve_style_font_by_value(font, a)
        self._keep_font_by_identity("text", font, a & _A_BOLD_ITALIC, fmt)
        return fmt

    def _resolve_style_font_by_value(self, font: Any, a: int) -> Any:
        bold = bool(a & _A_BOLD)
        italic = bool(a & _A_ITALIC)
        key = (font, bold, italic)
        fmt = self._style_fonts.get(key)
        if fmt is None:
            with self._format_lock:
                fmt = self._style_fonts.get(key)
                if fmt is None:
                    fmt = self._create_text_format(font, bold=bold, italic=italic)
                    self._style_fonts[key] = fmt
        return fmt

    def _resolve_style_cjk_font(self, style: Style) -> Any:
        """The embedded-CJK format matching ``style`` (family swapped for the
        Noto CJK JP face), cached like ``_resolve_style_font``. Used for a run's
        CJK segments so they render/measure in the embedded face."""
        font = style.font
        a = int(style.attr)
        fmt = self._font_by_identity("cjk", font, a & _A_BOLD_ITALIC)
        if fmt is not None:
            return fmt
        fmt = self._resolve_style_cjk_font_by_value(font, a)
        self._keep_font_by_identity("cjk", font, a & _A_BOLD_ITALIC, fmt)
        return fmt

    def _resolve_style_cjk_font_by_value(self, font: Any, a: int) -> Any:
        bold = bool(a & _A_BOLD)
        italic = bool(a & _A_ITALIC)
        key = (font, bold, italic)
        fmt = self._style_cjk_fonts.get(key)
        if fmt is None:
            with self._format_lock:
                fmt = self._style_cjk_fonts.get(key)
                if fmt is None:
                    fmt = self._create_cjk_text_format(font, bold=bold, italic=italic)
                    self._style_cjk_fonts[key] = fmt
        return fmt

    def _release_cjk_fonts(self) -> None:
        """Release every cached CJK text format (grid + flow). ``_cjk_available``
        is left as-is: whether the faces are bundled does not change; only the
        format objects (DPI-sized) are torn down, to be rebuilt on demand."""
        for fmt in self._cjk_fonts.values():
            fmt.release()
        self._cjk_fonts.clear()
        for fmt in self._style_cjk_fonts.values():
            fmt.release()
        self._style_cjk_fonts.clear()
        self._forget_fonts_by_id()
        # Keyed by format ids that just went stale (and the primary formats are
        # torn down alongside every caller of this), so drop the shifts too.
        self._cjk_dy_cache.clear()

    def _cjk_baseline_dy(self, primary_fmt: Any, cjk_fmt: Any) -> float:
        """Vertical pixels to add to a CJK segment's draw-rect top so its
        baseline sits on the primary font's baseline. DirectWrite places each
        format's baseline at ``rect_top + ascent``; Noto CJK's ascent exceeds the
        Latin face's, so at a shared top the CJK baseline falls lower (the mixed
        run then looks like the Japanese is dropped below the line). Shift up by
        ``primary_ascent - cjk_ascent`` to re-align. DrawText does not clip to the
        rect, so the taller CJK glyph is not trimmed by the shift."""
        key = (id(primary_fmt), id(cjk_fmt))
        dy = self._cjk_dy_cache.get(key)
        if dy is None:
            if self._dwrite_factory is None:
                self._dwrite_factory = native.create_dwrite_factory()
            primary_ascent, _ = native.font_line_metrics_dwrite(self._dwrite_factory, primary_fmt)
            cjk_ascent, _ = native.font_line_metrics_dwrite(self._dwrite_factory, cjk_fmt)
            dy = primary_ascent - cjk_ascent
            self._cjk_dy_cache[key] = dy
        return dy

    def _build_flow_layout(self, text: str, style: Style) -> Any:
        """An ``IDWriteTextLayout`` for a **flow** (proportional/sized) run in
        ``style``'s primary format, with every CJK range overridden onto the
        bundled Noto CJK JP family from the custom collection. DirectWrite then
        shapes the whole run in one pass — font fallback AND baseline alignment —
        so ``GetMetrics`` (measure) and ``DrawTextLayout`` (draw) agree by
        construction, with no per-segment reconciliation; the drawer re-anchors the
        line's baseline (``_flow_baseline_fix``).

        A Latin-only run (or one with no CJK, or when the CJK faces are absent)
        gets no overrides: it is already a single-format single-pass layout. The
        caller owns the returned layout and must ``release()`` it — measuring
        builds one and lets it go; drawing asks ``_flow_layout``, which keeps
        them."""
        if self._dwrite_factory is None:
            self._dwrite_factory = native.create_dwrite_factory()
        primary = self._resolve_style_font(style)
        layout = native.dwrite_create_text_layout(self._dwrite_factory, text, primary)
        if self._cjk_available and any(is_cjk(c) for c in text):
            # The flow path never sees a grid-aligned font (those go to
            # _render_text's grid branch), so style.font is a real font here;
            # mono for a monospace request, else the proportional CJK face —
            # the same choice _create_cjk_text_format makes.
            family = _BUNDLED_CJK_MONO if (style.font is not None and style.font.monospace) else _BUNDLED_CJK_UI
            collection = self._ensure_font_collection()
            # DWRITE_TEXT_RANGE positions are UTF-16 code units, so advance the
            # offset by each segment's UTF-16 length (astral CJK is 2 units).
            u16 = 0
            for seg, seg_cjk in cjk_segments(text):
                seg_len = utf16_units(seg)
                if seg_cjk:
                    native.text_layout_set_font_collection(layout, collection, u16, seg_len)
                    native.text_layout_set_font_family(layout, family, u16, seg_len)
                u16 += seg_len
        return layout

    def _flow_layout(self, text: str, style: Style) -> tuple[Any, float]:
        """The layout a flow run is drawn with, and its line's baseline, kept
        between frames: ``(layout, baseline)``. The backend owns the layout —
        never ``release()`` it.

        A layout holds the shaped glyphs and their advances from the run's own
        origin, nothing of where it is drawn or in what colour (the brush and
        the origin are DrawTextLayout's arguments), so a file name that scrolls
        to another row, or turns into the cursor row, draws the layout of the
        frame before. What it is built from is the key: the text, the primary
        format (its font, weight, style and DPI size; the CJK family follows
        from the same font), and whether the bundled CJK faces are in. The
        formats are released only in ``_rebuild_fonts`` and ``_close_impl``,
        which drop these first (``_drop_text_layouts``), so a format address in
        a key never names a different format.

        Only drawing comes here. Measuring keeps building a layout of its own
        and letting it go: eliding a name measures every growing prefix of it
        (``text._fit_prefix``), dozens of strings that are never drawn, and a
        layout kept for each would push out the ones that are."""
        primary = self._resolve_style_font(style)
        key = (text, primary.addr, self._cjk_available)
        cache = self._flow_layouts
        entry = cache.get(key)
        if entry is not None:
            cache.move_to_end(key)
            return entry
        layout = self._build_flow_layout(text, style)
        try:
            baseline = native.text_layout_get_line_metrics(layout).baseline
        except OSError:
            layout.release()
            raise
        entry = (layout, baseline)
        cache[key] = entry
        while len(cache) > _FLOW_LAYOUT_CACHE:
            _key, (old, _baseline) = cache.popitem(last=False)
            old.release()
        return entry

    def _flow_baseline_fix(self, line_baseline: float, style: Style) -> float:
        """Pixels to shift a laid-out flow run UP so its baseline lands where a
        run of the primary font alone would. DirectWrite gives a line its
        baseline from the *tallest* run on it, so any range drawn in a taller
        face — a CJK range overridden onto Noto CJK, or a glyph DirectWrite
        falls back to a system font for (Segoe UI Symbol / Emoji for ⧸ or 🇺🇸)
        — pushes every glyph, the primary font's included, down by (that face's
        ascent − primary ascent). The line's own
        ``baseline`` already holds that maximum, so read it rather than guess
        which faces fallback picked (xefm#788).

        A default face aims at the shared baseline of the row (§3.1), so the
        answer is negative when that face is the shorter of the pair: the run
        moves *down* onto the line it shares with the other face.
        ``line_baseline`` is the layout's own (``_flow_layout`` reads it once,
        when it builds the layout)."""
        return line_baseline - self._baseline_px(style)

    def _baseline_px(self, style: Style) -> float:
        """Pixels from a run's top to where its baseline belongs: the row's
        shared baseline for the two default faces, the font's own ascent for a
        face of its own (a named family or a size)."""
        if default_face(style.font):
            return self._line_ascent
        return self._font_line_metrics(self._resolve_style_font(style))[0]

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
        # A grid-aligned font (an unsized/unnamed monospace request) tiles one
        # glyph per base-unit column, so it measures in columns (display_width)
        # — NOT by DirectWrite's natural advance; measuring an explicit
        # Font(monospace=True) by natural advance made a wide (CJK) glyph 1.67
        # columns rather than 2, so it rendered and wrapped unlike macOS.
        # font=None is NOT grid-aligned here, mirroring measure_line_height
        # and the macOS backend: the Panel draws it as the proportional UI
        # font, so it must measure as that font too.
        font = style.font if style.font is not None else Font()
        if grid_aligned(font):
            return float(display_width(text))
        if style.font is None:
            style = Style(attr=style.attr, font=font)
        # Measured through DirectWrite itself (the same system that renders
        # it via DrawText), not GDI: GDI's metrics for the same font/text can
        # disagree with DirectWrite's actual layout by a wide margin (verified
        # ~40% wider for a proportional UI font), which invisibly widened a
        # text background fill (e.g. a reverse-styled label) past the glyphs
        # it was meant to sit behind.
        text_format = self._resolve_style_font(style)
        key = (text, id(text_format))
        width = self._width_cache.get(key)
        if width is None:
            # Measure the same single-pass layout the run is DRAWN with (primary
            # format + per-range CJK overrides), so a mixed Latin/CJK run's width
            # is DirectWrite's own shaped width — measure == draw by construction,
            # no per-segment summation. widthIncludingTrailingWhitespace matches
            # the old measure_text_dwrite (trailing spaces keep their advance).
            layout = self._build_flow_layout(text, style)
            width = native.text_layout_get_metrics(layout).widthIncludingTrailingWhitespace if text else 0.0
            layout.release()
            if len(self._width_cache) >= _WIDTH_CACHE_MAX:
                self._width_cache.clear()
            self._width_cache[key] = width
        return width / self._base_w if self._base_w else float(len(text))

    def measure_line_height(self, style: Style = DEFAULT_STYLE) -> float:
        if not self._base_h:
            return 1.0
        # font=None does NOT mean "one grid row" here: Panel's _resolve()
        # substitutes it with the proportional UI font (_DEFAULT_UI_FONT) before
        # it is ever drawn, so a content-sized default-font widget (e.g. the
        # title bar) must be MEASURED as that UI font too — measuring it as one
        # mono row under-sizes the pane and the container clip then trims the
        # taller UI font's descenders. Measure the same font that will draw.
        # (An explicit font measures itself; the base grid font naturally
        # measures to exactly 1.0, since base_h was derived from it.)
        measured = style if style.font is not None else Style(attr=style.attr, font=Font())
        # Both default faces share the one line box the unit was built from.
        if default_face(measured.font):
            return 1.0
        # Same DirectWrite-vs-GDI mismatch as measure_text (above): probe a
        # representative string ("Mg", ascender+descender) through the actual
        # renderer rather than GDI's (disagreeing) line metrics.
        text_format = self._resolve_style_font(measured)
        key = id(text_format)
        height = self._line_height_cache.get(key)
        if height is None:
            if self._dwrite_factory is None:
                self._dwrite_factory = native.create_dwrite_factory()
            _, height = native.measure_text_dwrite(self._dwrite_factory, "Mg", text_format)
            self._line_height_cache[key] = height
        return math.ceil(height) / self._base_h

    def measure_font_size(self, style: Style = DEFAULT_STYLE) -> float:
        font = style.font
        if font is None or font.size is None:
            return self._base_size_pt()
        return float(font.size)

    def font_metrics(self, style: Style = DEFAULT_STYLE) -> FontMetrics:
        if not self._base_h:
            return FontMetrics(ascent=1.0, descent=0.0)
        # font=None is drawn as the UI font (see measure_line_height), so its
        # metrics are that font's. ascent + descent here equals the value
        # measure_line_height returns (both are one line's box), just split at
        # the baseline so a caller can align mixed fonts (draw_text_baseline).
        measured = style if style.font is not None else Style(attr=style.attr, font=Font())
        if default_face(measured.font):
            # The shared line box (§3.1): draw_text_baseline then agrees with
            # draw_text for either default face.
            ascent = self._line_ascent / self._base_h
            return FontMetrics(ascent=ascent, descent=1.0 - ascent)
        ascent_px, descent_px = self._font_line_metrics(self._resolve_style_font(measured))
        return FontMetrics(ascent=ascent_px / self._base_h, descent=descent_px / self._base_h)

    def _font_line_metrics(self, text_format: Any) -> tuple[float, float]:
        """(ascent, descent) in pixels of ``text_format``'s own font, cached
        per format."""
        key = id(text_format)
        cached = self._font_metrics_cache.get(key)
        if cached is None:
            if self._dwrite_factory is None:
                self._dwrite_factory = native.create_dwrite_factory()
            cached = native.font_line_metrics_dwrite(self._dwrite_factory, text_format)
            self._font_metrics_cache[key] = cached
        return cached

    # --- geometry ----------------------------------------------------------

    def _client_size_px(self) -> tuple[int, int]:
        if self._active_win is not None:
            return self._active_win._client_size_px()
        if not self._hwnd:
            return (
                max(int(self._initial_size[0] * self._base_w), 1),
                max(int(self._initial_size[1] * self._base_h), 1),
            )
        rect = wintypes.RECT()
        native.user32.GetClientRect(self._hwnd, ctypes.byref(rect))
        return (max(rect.right - rect.left, 1), max(rect.bottom - rect.top, 1))

    # --- multi-window routing ----------------------------------------------

    @property
    def _active_win(self) -> "WinWindowHandle | None":
        """The secondary window _window_scope has scoped, or None for the main
        window - per thread. The UI thread scopes a secondary window while it
        handles that window's messages, and the render thread (#901), drawing
        the main window meanwhile, must still see the main window's display
        list and size, so the scope is a thread-local."""
        local = self.__dict__.get("_win_local")
        return None if local is None else getattr(local, "win", None)

    @_active_win.setter
    def _active_win(self, value: "WinWindowHandle | None") -> None:
        local = self.__dict__.get("_win_local")
        if local is None:
            local = self.__dict__["_win_local"] = threading.local()
        local.win = value

    def _exclusive(self):
        """Hold off the render thread (when there is one) while the caller
        changes what a frame reads: the swap chain, the text formats, the
        effect chain, the image cache. A no-op without a pipeline."""
        thread = self._render_thread
        return thread.lock if thread is not None else _NO_LOCK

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

    def _target_hwnd(self) -> int:
        return self._active_win.hwnd if self._active_win else self._hwnd

    def _target_himc(self) -> int:
        """The saved default IME context of the window `_target_hwnd` names.
        IMM32 associates contexts per-HWND, so text input in a secondary window
        must re-attach *that* window's context, not the main window's."""
        return self._active_win.default_himc if self._active_win else self._default_himc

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
        cw, ch = self._client_size_px()
        return (int(cw // self._base_w), int(ch // self._base_h))

    @property
    def size_units(self) -> tuple[float, float]:
        cw, ch = self._client_size_px()
        return (cw / self._base_w, ch / self._base_h)

    @property
    def base_size(self) -> tuple[int, int]:
        return (int(self._base_w), int(self._base_h))

    @property
    def logical_pixel_scale(self) -> float:
        """The base unit is in device pixels (its fonts are made at the
        window's DPI), so a logical pixel is the DPI scale of them: an image
        then shows at the size macOS gives it, in points."""
        return self._dpi_scale

    # --- drawing (display list, base-unit coordinates) ----------------------

    def clear(self) -> None:
        self._back = []
        if self._stats is not None and self._active_win is None:
            self._stats.ui_begin()

    def draw_text(self, x: int, y: int, text: str, style: Style = DEFAULT_STYLE) -> None:
        # A widget that positions glyphs itself (TextEdit, ComboBox) measures
        # each character's x with measure_text and issues one draw_text call
        # per character. DirectWrite's DrawText is not perfectly additive
        # across independent calls — each call carries its own hinting/side-
        # bearing — so drawing each character separately visibly drifts
        # (gaps/overlap) even though every call agrees on position. Merging
        # contiguous same-style flow-text runs back into one command here
        # restores a single DrawText call per logical run (self-consistent,
        # like the macOS backend's one CoreText measurement system), without
        # changing the widget-level per-character API at all. Grid text
        # (style.font is None) never has this problem — each glyph already
        # gets its own clipped cell — so only the flow-text path is merged.
        #
        # One line: DirectWrite starts a new line at a break even in a NO_WRAP
        # layout, so the run would draw below itself (#217).
        text = _one_line(text)
        if style.font is not None and self._back and self._back[-1][0] == "text":
            _, px, py, ptext, pstyle = self._back[-1]
            if pstyle == style and py == y:
                prev_w = self.measure_text(ptext, pstyle)
                if abs((px + prev_w) - x) < 0.01:
                    self._back[-1] = ("text", px, py, ptext + text, pstyle)
                    return
        self._back.append(("text", x, y, text, style))

    def draw_block(self, block: Any, x: float, y: float) -> None:
        """A recorded block (DrawContext.draw_block): the display-list commands
        its calls make, made once with the block at the origin (so they are
        exactly what those calls put on the list, flow text joined and all),
        then put on the list moved to (x, y) in one pass."""
        cmds = block.backend_data.get("win")
        if cmds is None:
            cmds = block.backend_data["win"] = _block_commands(self, block)
        self._back.extend([_moved_command(c, x, y) for c in cmds])

    def draw_box(
        self, x: int, y: int, w: int, h: int, style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None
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
        self, x: float, y: float, w: float, h: float, style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None
    ) -> None:
        self._back.append(("check", x, y, w, h, style))

    def draw_chevron(
        self, x: float, y: float, w: float, h: float, expanded: bool, style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None
    ) -> None:
        self._back.append(("chevron", x, y, w, h, expanded, style))

    def draw_polyline(self, x: float, y: float, points: Any, style: Style = DEFAULT_STYLE,
                      width: float = 1.0) -> None:
        self._back.append(("polyline", x, y, points, style, width))

    def dim_rect(
        self, x: int, y: int, w: int, h: int, scrim: Any = None, per_cell: bool = False,
        fade: bool = False,
    ) -> None:
        # Compositing backend: a real translucent overlay; the whole-cell
        # ``scrim``/``per_cell``/``fade`` hints (for the TUI stand-ins) do not
        # apply.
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

    def end_group(self, key: Any) -> None:
        self._back.append(("group_end", id(key)))

    def push_clip(self, x: float, y: float, w: float, h: float) -> None:
        self._back.append(("clip_push", x, y, w, h))

    def pop_clip(self) -> None:
        self._back.append(("clip_pop",))

    def draw_scrollbar(
        self, x: int, y: int, h: int, pos: float, ratio: float,
        style: Style = DEFAULT_STYLE, orientation: str = "vertical",
        surface: tuple[int, int, int] | None = None,
    ) -> None:
        # ``surface`` matters only to the character-grid half-block bar; the vector
        # render paints just the thin bar, so the row already shows the surface
        # around it. Accepted for signature parity, not recorded.
        self._back.append(("scrollbar", x, y, h, pos, ratio, style, orientation))

    def draw_icon(self, x: int, y: int, icon_name: str, style: Style = DEFAULT_STYLE) -> None:
        glyph = _ICON_GLYPHS.get(icon_name, "❓")
        self._back.append(("text", x, y, glyph, style))

    def draw_image(self, x: int, y: int, source: Any, hints: dict[str, Any] | None = None) -> None:
        self._back.append(("image", x, y, source, hints or {}))

    # --- animation -----------------------------------------------------------

    def animate(self, widget: Any, hints: dict[str, Any] | None = None) -> None:
        hints = hints or {}
        self._animations[id(widget)] = Animation(
            kind=hints.get("transition", "fade"),
            duration=hints.get("duration_ms", 200) / 1000.0,
            start=time.monotonic(),
            hints=hints,
        )
        self._ensure_animation_timer()

    def request_animation_ticks(self, callback: Callable[[], bool]) -> None:
        if callback not in self._tick_callbacks:
            self._tick_callbacks.append(callback)
        self._ensure_animation_timer()

    def _ensure_animation_timer(self) -> None:
        if self._anim_timer_running or not self._hwnd:
            return
        # Two sources drive the tick, because neither alone is enough. The event
        # loop's own deadline (see run_event_loop) is the reliable one: WM_TIMER
        # is the *lowest-priority* message on Windows — GetMessageW/PeekMessageW
        # hand back input and WM_PAINT first and only report a timer when the
        # queue has nothing else, so held-down key autorepeat (each repeat
        # re-rendering and invalidating) starves it indefinitely and an animated
        # background freezes for as long as the key is held. macOS has no such
        # ordering: its NSTimer is serviced by the run loop alongside key events.
        # The WM_TIMER is still worth keeping as the second source: while a
        # native modal loop is pumping messages (a tracked popup menu, a drag),
        # our loop is not running and the timer is all that keeps ticking.
        self._anim_next_tick = time.monotonic()
        native.user32.SetTimer(self._hwnd, _TIMER_ID, 16, None)  # ~60fps
        self._anim_timer_running = True

    def _pump_animation_tick(self) -> None:
        """Run one animation tick if the frame deadline has passed. The single
        entry point for both tick sources, so a frame is produced at most once
        per _ANIM_FRAME_SECONDS however many of them fire."""
        if not self._anim_timer_running:
            return
        now = time.monotonic()
        if now < self._anim_next_tick:
            return
        # Advance from the deadline, not from `now`, so a tick that ran a little
        # late doesn't push the whole schedule out behind it — but never to a
        # deadline already past, or a slow frame would make every pump fire
        # immediately and spin the loop instead of pacing it.
        self._anim_next_tick += _ANIM_FRAME_SECONDS
        if self._anim_next_tick <= now:
            self._anim_next_tick = now + _ANIM_FRAME_SECONDS
        self._on_animation_tick()

    def _animation_wait_ms(self) -> int:
        """How long the event loop may block waiting for a message: until the
        next animation frame is due, or indefinitely with nothing animating."""
        if not self._anim_timer_running:
            return native.INFINITE
        remaining = self._anim_next_tick - time.monotonic()
        return max(0, int(remaining * 1000.0))

    def input_pending(self) -> bool:
        """A key or mouse-button / wheel message waits in this thread's queue.
        PeekMessage without removing, over both ranges, so a posted key (what a
        test or an IME sends) counts as well as one from the keyboard. Pointer
        moves are left out: a moving mouse would otherwise starve the frame."""
        if self._repeats_left:
            return True
        msg = wintypes.MSG()
        peek = native.user32.PeekMessageW
        flags = native.PM_NOREMOVE | _PM_NOYIELD
        if peek(ctypes.byref(msg), None, _WM_KEYFIRST, _WM_KEYLAST, flags):
            return True
        return bool(peek(ctypes.byref(msg), None, _WM_LBUTTONDOWN, _WM_MOUSELAST, flags))

    def call_later(self, delay_seconds: float, callback: Callable[[], None]) -> Callable[[], None]:
        """One-shot WM_TIMER on this window — a real OS timer instead of the
        base class's animation-tick fallback (which would keep the 60fps tick
        alive for the whole wait). UI-thread-only, enforced — a worker-thread
        call would happen to work here (window timers fire on the window's
        thread), but the same mistake silently never fires on macOS, so it
        fails identically everywhere instead."""
        self._assert_ui_thread("call_later")
        if not self._hwnd:
            # Before open() there is no window to attach a timer to; the
            # animation-tick fallback still honors the contract.
            return super().call_later(delay_seconds, callback)
        timer_id = self._later_timer_next_id
        self._later_timer_next_id += 1
        if delay_seconds <= 0:
            # "As soon as the input waiting is handled": the event loop runs it
            # once none waits. A timer would take 10-16 ms (USER_TIMER_MINIMUM,
            # and WM_TIMER only when nothing else is queued) - the time a frame
            # Panel put off behind a key's release waited for it (xefm#1034).
            # The timer stays as a fallback for a modal loop of Windows' own,
            # which runs no loop of ours.
            self._soon.append((timer_id, self._watch_callback(callback)))
            if not self._soon_timer_armed:
                self._soon_timer_armed = True
                native.user32.SetTimer(self._hwnd, _SOON_TIMER_ID, _SOON_TIMER_MS, None)

            def cancel_soon() -> None:
                self._assert_ui_thread("cancel (from call_later)")
                self._soon = [(i, c) for i, c in self._soon if i != timer_id]

            return cancel_soon
        self._later_timers[timer_id] = self._watch_callback(callback)
        # USER_TIMER_MINIMUM is 10 ms; SetTimer clamps shorter delays itself.
        native.user32.SetTimer(self._hwnd, timer_id, max(1, int(delay_seconds * 1000)), None)

        def cancel() -> None:
            self._assert_ui_thread("cancel (from call_later)")
            if self._later_timers.pop(timer_id, None) is not None and self._hwnd:
                native.user32.KillTimer(self._hwnd, timer_id)

        return cancel

    def _run_soon(self) -> None:
        """Run the call_later(0) calls queued so far; those they queue wait for
        the next turn of the loop."""
        calls, self._soon = self._soon, []
        if self._soon_timer_armed and self._hwnd:
            native.user32.KillTimer(self._hwnd, _SOON_TIMER_ID)
        self._soon_timer_armed = False
        for _timer_id, callback in calls:
            callback()

    def _on_animation_tick(self) -> None:
        now = time.monotonic()
        finished = [a for a in self._animations.values() if a.done(now)]
        self._animations = {k: a for k, a in self._animations.items() if not a.done(now)}
        # Fault-isolated: a raising callback is logged and dropped rather than
        # aborting the frame and re-raising forever from the WM_TIMER handler.
        self._tick_callbacks = _run_tick_callbacks(self._tick_callbacks)
        # Fire each finished transition's completion hook (a drawer slide-out pops
        # its layer) before the redraw, so the hook's re-render rebuilds the
        # display list without the popped layer — no one-frame flash back at rest.
        for anim in finished:
            on_complete = anim.hints.get("on_complete")
            if on_complete is not None:
                on_complete()
        # Repaint if anything on-screen actually changed this tick. The CRT roll
        # keeps its ticker registered through the multi-second gap between sweeps
        # (polling for the next one) but only *animates* while a band is on screen;
        # skipping the redraw in that gap keeps an idle CRT theme from repainting
        # the whole composite at 60fps. Every other tick source (fades, cursor
        # blink, busy spinner, splitter hover) still forces a redraw as before.
        other_ticks = [cb for cb in self._tick_callbacks if cb is not self._crt_roll_tick]
        needs_redraw = (
            bool(self._animations) or bool(finished) or bool(other_ticks)
            or self._roll_active() or self._roll_needs_clear
        )
        self._roll_needs_clear = False
        if needs_redraw and not finished and now - self._last_frame_at < _TICK_FRAME_GAP_S:
            # A frame (most often the UI's own) started just now: the next tick
            # draws, unless a frame starts again before it (_TICK_FRAME_GAP_S).
            needs_redraw = False
        if needs_redraw and self._hwnd:
            native.user32.InvalidateRect(self._hwnd, None, False)
        if not self._animations and not self._tick_callbacks and self._hwnd:
            native.user32.KillTimer(self._hwnd, _TIMER_ID)
            self._anim_timer_running = False

    # --- present / pixel rendering ---------------------------------------------

    def present(self) -> None:
        self._front = self._back
        self._back = []
        if self._stats is not None and self._active_win is None:
            self._stats.ui_end(self._front)
        # The UI bitmap holds the MAIN window's display list only; a secondary
        # window renders its list inline (see _render_window), so presenting
        # one must not mark the main window's layer stale. A render thread may
        # be drawing the layer right now; it sees for itself that the layer
        # holds an older list (_acquire_ui_cache).
        if self._active_win is None and self._render_thread is None:
            self._invalidate_ui_cache(keep_pixels=True)  # a new display list to draw
        hwnd = self._target_hwnd()
        if hwnd:
            native.user32.InvalidateRect(hwnd, None, False)

    # --- pointer shape -------------------------------------------------------

    # CSS/X cursor name -> system cursor. Names Windows has no cursor for fall
    # through to the arrow. It has no open/closed hand either: "grab" takes the
    # link hand and "grabbing" the four-way move arrow.
    _CURSORS = {
        "text": native.IDC_IBEAM,
        "vertical-text": native.IDC_IBEAM,
        "pointer": native.IDC_HAND,
        "crosshair": native.IDC_CROSS,
        "not-allowed": native.IDC_NO,
        "no-drop": native.IDC_NO,
        "grab": native.IDC_HAND,
        "grabbing": native.IDC_SIZEALL,
        "move": native.IDC_SIZEALL,
        "all-scroll": native.IDC_SIZEALL,
        "wait": native.IDC_WAIT,
        "progress": native.IDC_APPSTARTING,
        "help": native.IDC_HELP,
        "col-resize": native.IDC_SIZEWE,
        "ew-resize": native.IDC_SIZEWE,
        "e-resize": native.IDC_SIZEWE,
        "w-resize": native.IDC_SIZEWE,
        "row-resize": native.IDC_SIZENS,
        "ns-resize": native.IDC_SIZENS,
        "n-resize": native.IDC_SIZENS,
        "s-resize": native.IDC_SIZENS,
        "nwse-resize": native.IDC_SIZENWSE,
        "nw-resize": native.IDC_SIZENWSE,
        "se-resize": native.IDC_SIZENWSE,
        "nesw-resize": native.IDC_SIZENESW,
        "ne-resize": native.IDC_SIZENESW,
        "sw-resize": native.IDC_SIZENESW,
    }

    def _load_cursor(self, shape: str | None) -> int | None:
        idc = self._CURSORS.get(shape, native.IDC_ARROW)
        return native.user32.LoadCursorW(None, ctypes.c_void_p(idc))

    def set_pointer_shape(self, shape: str | None) -> None:
        """Set the OS pointer under the mouse. ``shape`` is a CSS/X cursor name
        resolved via ``_CURSORS``; ``None`` or an unknown name is the arrow.

        Recorded against the window being rendered, since each window's Panel
        pushes its own shape every frame, and applied now only when the pointer
        is in that window: the pointer may be still, and then no WM_SETCURSOR
        comes to apply it. Otherwise _on_set_cursor applies it on arrival."""
        window = self._active_win
        if window is not None and window.closed:
            return  # a frame drawn after its close: nothing would drop the record
        if shape == self._pointer_cursors.get(window, (None, None))[0]:
            return
        cursor = self._load_cursor(shape)
        self._pointer_cursors[window] = (shape, cursor)
        if self._cursor_hwnd and self._cursor_hwnd == self._target_hwnd():
            native.user32.SetCursor(cursor)

    def _on_set_cursor(self, handle: "WinWindowHandle | None", hwnd: int,
                       wparam: int, lparam: int) -> bool:
        """WM_SETCURSOR, sent on every mouse move that is not captured. True
        when the shape was applied; False leaves it to DefWindowProc, which
        has the resize arrows for the window's own border."""
        if wparam != hwnd or native.loword(lparam) != native.HTCLIENT:
            if self._cursor_hwnd == hwnd:
                self._cursor_hwnd = 0
            return False
        self._cursor_hwnd = hwnd
        cursor = self._pointer_cursors.get(handle, (None, None))[1]
        native.user32.SetCursor(cursor or self._load_cursor(None))
        return True

    @_holds_render_lock
    def set_post_effect(self, effect: Any | None) -> None:
        """Composite a CRT / phosphor effect over the whole window, or clear it
        with ``None`` (see ``puikit.posteffect.PostEffect``).

        The frame — with the ``scanline`` / ``vignette`` / ``roll`` overlays
        painted into it (``_render_crt_overlays``) — is captured into an
        ID2D1CommandList (``_render``) and run through a persistent
        Direct2D-effects graph before it reaches the swap chain: ``tint`` and
        ``glow`` become ColorMatrix stages and ``bloom`` a GaussianBlur added back
        additively, so the color stages brighten and the bloom softens the
        overlays too (the macOS render-pass-then-Core-Image ordering; painting the
        overlays *after* the chain instead read far too dark). Cheap to toggle:
        the app calls this once when a theme recommends an effect. The chain is
        rebuilt here (and on device loss) and re-used every frame.

        ``drop_shadow`` is the exception: it is *not* a full-frame composite (a
        rect's rectangular shadow would read as ugly boxes behind the text) but a
        blurred copy of the text alone under the text (see ``_shadow_run``), matching
        MacOSBackend's text-scoped NSShadow.
        An effect that asks only for it therefore skips the capture pass entirely
        (see ``_build_crt_chain``)."""
        self._post_effect = None if (effect is None or effect.is_noop) else effect
        self._drop_shadow = (
            None if self._post_effect is None
            else _drop_shadow_params(self._post_effect.drop_shadow)
        )
        self._build_crt_chain()
        self._sync_roll()
        if self._drop_shadow is None:
            self._release_text_buffer()   # no shadow, no window-sized bitmap
        # The UI bitmap holds the old shadow.
        self._invalidate_ui_cache()
        if self._hwnd:
            native.user32.InvalidateRect(self._hwnd, None, False)

    # --- background behind the UI (set_background) ---------------------------

    def set_clear_color(self, color: Any | None) -> None:
        # Set by the Panel on every render; a change repaints with that frame.
        # The render lock only for a change: taken on every render, it made the
        # UI thread wait out the render thread's frame on each one (xefm#1034:
        # 4 s of a 20 s scroll).
        if self._active_win is not None and self._active_win.closed:
            return  # a frame drawn after its close: nothing would drop the record
        value = tuple(color[:3]) if color else None
        if self._clear_colors.get(self._active_win, _NO_CLEAR) == value:
            return
        with self._exclusive():
            self._clear_colors[self._active_win] = value

    def set_background(self, background: Any | None) -> None:
        """Set the background behind the display list (see ``Backend.set_background``):
        a ``Shader`` (GPU), a ``Wallpaper`` (static image), or ``None`` (solid).
        A shader registers a per-frame tick; a wallpaper draws once per frame.
        Idempotent to re-set (a theme
        switch); survives resizes — the background re-fits to the live client area."""
        self._background = None if (background is None or background.is_noop) else background
        # A GLSL-only Shader runs as a render graph where the compiler is here.
        self._background = _shader_graph.as_scene(self._background, "hlsl")
        if isinstance(self._background, _SCENES):
            # A new background starts from the beginning of its own clock at full
            # rate and fully present — a theme switch is itself user activity, so it
            # should not arrive mid-coast or half faded out.
            self._bg_motion.scene_set()
            self._bg_scale.reset()          # measured again, faded in (_render_scale)
            self._ensure_background_ticker()
        self._sync_shader_layer()
        if self._hwnd:
            native.user32.InvalidateRect(self._hwnd, None, False)

    @_holds_render_lock
    def set_surface_opacity(self, opacity: float) -> None:
        """Opacity of UI surface fills so a background shows through (see the base
        ``Backend.set_surface_opacity``). Clamped 0..1 and read per fill by
        ``_ui_fill_alpha``; a lone repaint applies it (no tick — that's
        set_background's job)."""
        self._surface_opacity = 0.0 if opacity < 0.0 else 1.0 if opacity > 1.0 else float(opacity)
        self._invalidate_ui_cache()  # _ui_fill_alpha feeds every surface fill in the layer
        if self._hwnd:
            native.user32.InvalidateRect(self._hwnd, None, False)

    @property
    def has_wallpaper(self) -> bool:
        """True while any background (animation / shader / image) is set — a
        ``reveal_mode="transparent"`` pane then drops its fill regardless of the
        surface opacity (see ``Backend.has_wallpaper``)."""
        return self._background is not None

    def _bg_user_active(self, now: float) -> bool:
        """Whether the app is being *used*: our window is active AND input was
        recent. An animation the user cannot see is pure drain. Mirrors
        _roll_user_active."""
        return bool(self._window_active) and (now - self._last_input_time) < _BG_IDLE_TIMEOUT

    @property
    def _bg_dissolves(self) -> bool:
        """True when the active scene dissolves away on an idle park rather than
        freezing, and reduced motion is not overriding that. Picks which rate rule
        _background_tick follows (see MacOSBackend._bg_dissolves)."""
        background = self._background
        return (isinstance(background, _SCENES) and background.fades_when_idle
                and not self.reduced_motion)

    def _bg_target(self, now: float) -> float:
        """The rate a *freezing* scene heads toward: full while the app is in use,
        zero once it is not. Only consulted when the scene is not dissolving — the
        coast-down ramp is how a freeze arrives at the frame it will hold, and a
        dissolving scene has no such frame (see MacOSBackend._bg_target).

        Reduced motion targets zero through this same ramp whatever the scene says,
        so it decelerates to a stop and holds its last frame as a still backdrop
        (the two backends must agree)."""
        if self.reduced_motion:
            return 0.0
        return 1.0 if self._bg_user_active(now) else 0.0

    def _bg_fade_target(self, now: float) -> float:
        """How present the scene heads toward: full unless it declares
        ``idle="fade"`` and the app has gone idle, in which case zero — the scene
        then dissolves into its backdrop rather than freezing mid-motion. Reduced
        motion never fades (a dissolve is itself motion, and the user is still
        there); see the macOS backend's ``_bg_fade_target`` — the two must agree."""
        background = self._background
        if not isinstance(background, _SCENES) or not background.fades_when_idle:
            return 1.0
        if self.reduced_motion:
            return 1.0
        return 1.0 if self._bg_user_active(now) else 0.0

    @_holds_render_lock
    def _on_reduced_motion_changed(self) -> None:
        """Re-arm the ticker so the ramp (down or back up) runs now, and re-sync
        the roll band. Mirrors the macOS backend."""
        self._ensure_background_ticker()
        self._ensure_foreground_ticker()
        self._sync_roll()

    @property
    def _live_post_effect(self) -> Any | None:
        """The stored effect as it should be composited right now — stripped of
        its moving parts while reduced motion is on (see
        ``PostEffect.without_motion``). Mirrors the macOS backend."""
        effect = self._post_effect
        if effect is None or not self.reduced_motion:
            return effect
        return effect.without_motion()

    # The background's motion (clock, rate, fade, seeds, tick state) lives in
    # a SceneMotion (_scene_motion), shared with the macOS backend and with a
    # foreground; these names stay as they were for the code, tests and tools.
    _bg_clock = _motion_alias("clock")
    _bg_rate = _motion_alias("rate")
    _bg_fade = _motion_alias("fade")
    _bg_seeds = _motion_alias("seeds")
    _bg_running = _motion_alias("running")
    _bg_last_tick = _motion_alias("last_tick")

    def _ensure_background_ticker(self) -> None:
        """Re-arm the background tick if it parked while idle. Cheap to call on
        every input: returns immediately once running."""
        if self._bg_running or not isinstance(self._background, _SCENES):
            return
        self._bg_motion.arm(time.monotonic())
        self.request_animation_ticks(self._background_tick)

    def _background_tick(self) -> bool:
        """Frame callback for an animated background: ease the rate and the fade
        toward their targets, advance the scene's own clock by what was actually
        animated, and park (return False) once both have settled so the timer can
        stop — re-armed from _dispatch on the next input. Mirrors
        MacOSBackend._background_tick; the _on_animation_tick repaint is what
        actually redraws the shader, whose texture is produced in the render pass."""
        if not isinstance(self._background, _SCENES):
            self._bg_running = False
            return False
        now = time.monotonic()
        # Fade, rate and clock (SceneMotion.step; the reasons are written there).
        fade_target = self._bg_motion.step(now, self._background, self._bg_user_active(now),
                                           self.reduced_motion, _BG_RAMP_UP, _BG_RAMP_DOWN,
                                           fade_target=self._bg_fade_target(now))
        if self._bg_motion.settled(fade_target) and _params_settled(self._d3d_shader):
            # Fully coasted and fully resolved: drop the callback. The frame left on
            # screen is the settled one — the frozen scene, or the bare backdrop for
            # a scene that fades. _on_animation_tick skips its repaint on the tick a
            # callback retires, so ask for that last frame here or a faded-out scene
            # would park one frame short of gone.
            self._bg_motion.park()
            if self._hwnd:
                native.user32.InvalidateRect(self._hwnd, None, False)
            return False
        return True

    def _sync_shader_layer(self) -> None:
        """Attach or detach the D3D shader renderer to match the active background.
        Lazy: the renderer (and its D3D shaders) are created the first time a shader
        background is set, reusing the backend's own D3D device so the offscreen
        texture can be wrapped by the D2D context with no copy. A compile failure is
        reported and leaves the renderer with no pixel shader, so the frame shows
        the plain backdrop rather than a stale scene — at once for a graph that does
        not hold together, or when the background compile finishes."""
        shader = self._background if isinstance(self._background, _SCENES) else None
        if shader is None:
            return
        if not HAVE_D3D_SHADER or self._d3d_device is None:
            return
        kind = _renderer_kind(shader)
        if self._d3d_shader is not None and not isinstance(self._d3d_shader, kind):
            self._d3d_shader.close()
            self._d3d_shader = None
        if self._d3d_shader is None:
            self._d3d_shader = kind(self._d3d_device.addr)
            if not self._d3d_shader.available:
                self._d3d_shader = None
                return
            # A background compile finishes on its own thread; repaint so the
            # next frame adopts it (InvalidateRect is safe from any thread, and a
            # parked background has no tick of its own to notice).
            self._d3d_shader.on_ready = self._on_shader_ready
        # Not on this thread: fxc takes seconds over a ray-marched scene, and the
        # window would stop answering for them on every theme switch. The frame
        # shows the backdrop until the scene is ready (see D3DShaderBackground).
        if not self._d3d_shader.set_shader(shader, wait=False):
            self._log_shader_error()

    def _on_shader_ready(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            native.user32.InvalidateRect(hwnd, None, False)

    def _log_shader_error(self) -> None:
        err = self._d3d_shader.error if self._d3d_shader is not None else None
        sys.stderr.write(f"[puikit] background shader failed to compile: {err}\n")

    # --- CRT effect chain (color side: tint / glow / bloom) ------------------

    @staticmethod
    def _effect_needs_composite(effect: Any) -> bool:
        """Whether ``effect`` needs the effect graph — a colour stage (tint /
        glow / bloom) or a painted overlay (scanline / vignette / roll).
        ``drop_shadow`` alone does not (it's drawn inline in _render_text)."""
        return bool(
            effect.tint is not None or effect.glow or effect.bloom
            or effect.scanline or effect.vignette or effect.roll
        )

    def _build_crt_chain(self) -> None:
        """(Re)build the persistent Direct2D-effects graph for the active effect.
        Safe with no effect or no render target (both leave ``_crt`` None). The
        effect objects are device-bound, so this also runs after a device-loss
        recreate (see _create_render_resources).

        The colour - tint, glow, bloom - is macOS's Core Image filters' (xefm#1034),
        computed on the UI's pixels only, as AppKit's content filters do, and in
        linear light (the sRGB curve, as 256-entry tables: Direct2D has no
        sRGB-conversion effect) as Core Image does:

        - tint, CIColorMonochrome: the Rec. 709 luminance overlaid with the tint;
        - glow, CIColorControls: contrast about mid-grey, then saturation, then
          brightness added;
        - bloom, CIBloom: the larger of a pixel and the image blurred (sigma =
          radius) times the strength.

        The scanlines, vignette and roll lie over it all (_render_crt_overlays),
        as macOS's effect layer does."""
        self._release_crt_chain()
        effect = self._post_effect
        if effect is None or self._render_target is None:
            return
        # ``drop_shadow`` is painted inline per glyph (see _render_text), not
        # composited; an effect that asks *only* for it needs nothing here.
        if not self._effect_needs_composite(effect):
            return
        rt = self._render_target
        crt: dict[str, Any] = {"effects": [], "source": [], "graded": None, "halo": None, "vignette": None}
        # "graded": the UI with the colour; "halo": the bloom's part of it.
        self._crt = crt
        self._fx_gen = -1
        if not (effect.tint is not None or effect.glow > 0 or effect.bloom > 0):
            return  # overlays only: the UI is drawn as it is

        def make(clsid: Any, *inputs: Any) -> Any:
            eff = native.dc_create_effect(rt, clsid)
            crt["effects"].append(eff)
            try:   # linear values in 8 bits would band the darks
                native.effect_set_value_enum(eff, native.D2D1_PROPERTY_PRECISION,
                                             native.D2D1_BUFFER_PRECISION_16BPC_FLOAT)
            except OSError:
                pass
            for i, src in enumerate(inputs):
                if src is None:
                    crt["source"].append((eff, i))   # the UI image, set per use
                else:
                    out = native.effect_get_output(src)
                    native.effect_set_input(eff, i, out)
                    out.release()
            return eff

        def matrix(src: Any, m: Any, straight: bool = True, clamp: bool = False) -> Any:
            eff = make(native.CLSID_D2D1ColorMatrix, src)
            native.effect_set_value_matrix_5x4(eff, native.D2D1_COLORMATRIX_PROP_COLOR_MATRIX, m)
            native.effect_set_value_enum(
                eff, native.D2D1_COLORMATRIX_PROP_ALPHA_MODE,
                native.D2D1_COLORMATRIX_ALPHA_MODE_STRAIGHT if straight
                else native.D2D1_COLORMATRIX_ALPHA_MODE_PREMULTIPLIED)
            if clamp:
                native.effect_set_value_bool(eff, native.D2D1_COLORMATRIX_PROP_CLAMP_OUTPUT, True)
            return eff

        def transfer(src: Any, table: list) -> Any:
            eff = make(native.CLSID_D2D1TableTransfer, src)
            for prop in (native.D2D1_TABLETRANSFER_PROP_RED_TABLE,
                         native.D2D1_TABLETRANSFER_PROP_GREEN_TABLE,
                         native.D2D1_TABLETRANSFER_PROP_BLUE_TABLE):
                native.effect_set_value_floats(eff, prop, table)
            return eff

        # The UI's colour, opaque (its alpha comes back at the end) and linear.
        cur = transfer(matrix(None, _opaque_matrix(), straight=False), _SRGB_DECODE)
        if effect.tint is not None:
            luma = matrix(cur, _luma_matrix())
            flood = make(native.CLSID_D2D1Flood)
            native.effect_set_value_vector4(
                flood, native.D2D1_FLOOD_PROP_COLOR, (*_linear_tint(effect.tint), 1.0))
            cur = make(native.CLSID_D2D1Blend, luma, flood)   # dest luma, source tint
            native.effect_set_value_enum(cur, native.D2D1_BLEND_PROP_MODE, native.D2D1_BLEND_MODE_OVERLAY)
        if effect.glow > 0:
            cur = matrix(cur, _controls_matrix(*_glow_controls(effect.glow)), clamp=True)
        cur = make(native.CLSID_D2D1AlphaMask, cur, None)   # the UI's alpha back: premultiplied
        if effect.bloom > 0:
            blur = make(native.CLSID_D2D1GaussianBlur, cur)
            native.effect_set_value_float(
                blur, native.D2D1_GAUSSIANBLUR_PROP_STANDARD_DEVIATION,
                _bloom_radius(effect) * self._dpi_scale)
            halo = matrix(blur, _scale_matrix(effect.bloom))
            # The larger of the two: exact where the UI is opaque or bare (the
            # halo over the background), nearly so where it is translucent
            # (the blend's alpha is a union, not a maximum).
            cur = make(native.CLSID_D2D1Blend, cur, halo)
            native.effect_set_value_enum(cur, native.D2D1_BLEND_PROP_MODE, native.D2D1_BLEND_MODE_LIGHTEN)
            crt["halo"] = halo
        # The table transfer divides the alpha out and multiplies it back itself.
        crt["graded"] = transfer(cur, _SRGB_ENCODE)

    def _release_crt_chain(self) -> None:
        if self._crt is None:
            return
        for eff in self._crt["effects"]:
            eff.release()
        cached = self._crt.get("vignette")
        if cached is not None:
            cached[1].release()  # (key, brush)
        self._crt = None
        self._fx_gen = -1

    def _effect_ui(self, ui: Any) -> Any:
        """The UI image ``ui`` (the UI bitmap, or a command list of the display
        list) with the post effect's colour, in the effect bitmap: drawn again
        only when the UI was (a background tick reuses it). ``ui`` itself when
        the effect has no colour. Retargets the device context: call outside
        the frame's draw batch."""
        crt = self._crt
        if crt is None or crt["graded"] is None:
            return ui
        rt = self._render_target
        size = self._client_size_px()
        fresh = ui is self._ui_bitmap and self._fx_gen == self._ui_gen
        if self._fx_bitmap is None or self._fx_size != size:
            self._release_fx_bitmap()
            self._fx_bitmap = native.dc_create_target_bitmap(rt, *size)
            self._fx_size = size
            fresh = False
        if fresh:
            return self._fx_bitmap
        for eff, index in crt["source"]:
            native.effect_set_input(eff, index, ui)
        native.dc_set_target(rt, self._fx_bitmap)
        native.rt_begin_draw(rt)
        try:
            native.rt_clear(rt, native.D2D1_COLOR_F(0.0, 0.0, 0.0, 0.0))
            graded = native.effect_get_output(crt["graded"])
            native.dc_draw_image(rt, graded)
            graded.release()
        finally:
            hr = native.rt_end_draw(rt)
            native.dc_set_target(rt, self._target_bitmap)
            # The effects hold the image; let the bitmap go with the next one.
            empty = native.ComPtr(0)
            for eff, index in crt["source"]:
                native.effect_set_input(eff, index, empty)
        if (hr & 0xFFFFFFFF) == 0x8899000C:  # D2DERR_RECREATE_TARGET
            self._fx_gen = -1
            return ui
        self._fx_gen = self._ui_gen if ui is self._ui_bitmap else -1
        return self._fx_bitmap

    def _render_crt_overlays(self, now: float) -> None:
        """Paint the scanline / vignette / roll overlays over the composited frame
        on the swap-chain target. Drawn after the glow/bloom so the bloom (which
        blurs content only) can't wash the scanlines out."""
        effect = self._live_post_effect
        if effect.scanline > 0:
            self._render_scanlines(effect.scanline)
        if effect.vignette > 0:
            self._render_vignette(effect.vignette)
        if effect.roll > 0 and self._roll_active():
            self._render_roll_band(effect, now)

    # --- CRT effect (render-pass overlays: scanlines / vignette / roll) ------

    def _render_scanlines(self, strength: float) -> None:
        """Paint dark rows every scanline pitch over the whole window — the CRT
        scanline texture. ``strength`` (0..1) is used almost directly as the dark
        rows' opacity: on a near-black phosphor background a low opacity is
        invisible, so the line must genuinely dim the row for the banding to read.
        macOS draws the same as a layer of its own (_fx_scanlines)."""
        w, h = self._client_size_px()
        period = _SCANLINE_PERIOD * self._dpi_scale
        line_h = period / 2.0  # half dark, half light
        self._set_brush((0, 0, 0), min(strength, 0.7))
        y = 0.0
        while y < h:
            native.rt_fill_rectangle(self._render_target, native.D2D1_RECT_F(0.0, y, w, y + line_h), self._brush)
            y += period

    def _render_vignette(self, strength: float) -> None:
        """Darken the frame toward its edges with a radial falloff that fits the
        live window bounds (an aspect-correct ellipse, so a wide/short window
        doesn't porthole — the reason macOS draws its vignette by hand too).
        ``strength`` (0..1) is the corner darkness. The brush is cached on ``_crt``
        and only rebuilt when the size or strength changes."""
        w, h = self._client_size_px()
        if w <= 0 or h <= 0:
            return
        brush = self._vignette_brush(w, h, min(strength, 1.0))
        native.rt_fill_rectangle(self._render_target, native.D2D1_RECT_F(0.0, 0.0, float(w), float(h)), brush)

    def _vignette_brush(self, w: int, h: int, alpha: float) -> Any:
        key = (w, h, round(alpha, 3))
        cached = self._crt.get("vignette")
        if cached is not None and cached[0] == key:
            return cached[1]
        if cached is not None:
            cached[1].release()
        rt = self._render_target
        # Clear until _INNER of the half-extent, full corner darkness at _OUTER;
        # the brush's gradient position 1.0 sits at radii (w/2, h/2) * _OUTER, so
        # the falloff is an ellipse fitting the window and CLAMP darkens beyond it.
        stops = native.rt_create_gradient_stop_collection(rt, [
            (_VIGNETTE_INNER / _VIGNETTE_OUTER, native.D2D1_COLOR_F(0.0, 0.0, 0.0, 0.0)),
            (1.0, native.D2D1_COLOR_F(0.0, 0.0, 0.0, alpha)),
        ])
        brush = native.rt_create_radial_gradient_brush(
            rt, w / 2.0, h / 2.0, w / 2.0 * _VIGNETTE_OUTER, h / 2.0 * _VIGNETTE_OUTER, stops)
        stops.release()  # the brush holds its own reference to the stops
        self._crt["vignette"] = (key, brush)
        return brush

    def _render_roll_band(self, effect: Any, now: float) -> None:
        """Paint the rolling "vertical hold" band at its current sweep position: a
        smooth bright vertical gradient whose opacity follows the bottom-weighted
        ``_roll_falloff`` profile. Drawn source-over in a bright phosphor color so
        it lifts the frame where it sits. macOS draws the same as a layer (_fx_band)."""
        roll = self._crt_roll
        w, h = self._client_size_px()
        if w <= 0 or h <= 0:
            return
        progress = (now - roll["start"]) / max(roll["duration"], 1e-6)
        progress = 0.0 if progress < 0.0 else 1.0 if progress > 1.0 else progress
        band_h = _ROLL_BAND_H * self._dpi_scale
        top = _roll_band_top(progress, float(h), band_h)
        # Bright, phosphor-leaning color derived from the tint (or a neutral bright
        # default); a tinted effect keeps its band on-palette.
        r, g, b = (min(255, c + 110) / 255.0 for c in (effect.tint or (170, 255, 185))[:3])
        peak = effect.roll * 0.9
        rt = self._render_target
        stops = native.rt_create_gradient_stop_collection(rt, [
            (0.0, native.D2D1_COLOR_F(r, g, b, 0.0)),
            (_ROLL_PEAK, native.D2D1_COLOR_F(r, g, b, peak)),
            (1.0, native.D2D1_COLOR_F(r, g, b, 0.0)),
        ])
        brush = native.rt_create_linear_gradient_brush(
            rt, native.D2D1_POINT_2F(0.0, top), native.D2D1_POINT_2F(0.0, top + band_h), stops)
        native.rt_fill_rectangle(rt, native.D2D1_RECT_F(0.0, top, float(w), top + band_h), brush)
        brush.release()
        stops.release()

    # --- CRT effect (rolling-band animation) ---------------------------------

    def _sync_roll(self) -> None:
        """Start or stop the rolling-band animation to match the active effect.
        The ticker (see _crt_roll_tick) schedules rolls and drives the per-frame
        redraw while one sweeps; it parks itself when the app goes idle and is
        re-armed from _dispatch on the next input (see _ensure_roll_ticker)."""
        effect = self._live_post_effect  # no roll at all under reduced motion
        wants = effect is not None and effect.roll > 0
        if wants:
            if self._crt_roll is None:
                self._crt_roll = {"active": False, "start": 0.0, "duration": 0.0, "next": 0.0}
            self._ensure_roll_ticker()
        else:
            # The tick callback unregisters itself once _crt_roll is None; clearing
            # it also stops _render_crt_overlays from drawing the band.
            self._crt_roll = None

    def _ensure_roll_ticker(self) -> None:
        """Register the roll frame-callback if the effect wants a roll and it's not
        already running. Reschedules the next roll from now, so resuming after an
        idle stretch doesn't fire one instantly. Cheap to call on every input."""
        if self._crt_roll is None or self._crt_roll_tick in self._tick_callbacks:
            return
        self._crt_roll["next"] = time.monotonic() + random.uniform(*_ROLL_GAP)
        self.request_animation_ticks(self._crt_roll_tick)

    def _roll_user_active(self, now: float) -> bool:
        """Whether the app is actively in use: its window is active AND the last
        input was recent. Gates *starting* a roll, not finishing one."""
        return self._window_active and (now - self._last_input_time) < _ROLL_IDLE_TIMEOUT

    def _crt_roll_tick(self) -> bool:
        """Frame callback: advance an in-flight roll to completion, else start one
        only while the app is actively used. Returns False to unregister — when the
        effect no longer wants a roll, or when idle (to drop the timer; _dispatch
        re-arms on the next input). The per-frame redraw is driven by
        _on_animation_tick, which repaints while a roll is active."""
        roll = self._crt_roll
        if roll is None:
            return False
        now = time.monotonic()
        if roll["active"]:
            if now - roll["start"] >= roll["duration"]:
                roll["active"] = False
                roll["next"] = now + random.uniform(*_ROLL_GAP)
                self._roll_needs_clear = True  # force one clean frame without the band
            return True  # keep polling for the next roll while in use
        if not self._roll_user_active(now):
            return False  # park the ticker while idle/inactive; _dispatch re-arms
        if now >= roll["next"]:
            roll["active"] = True
            roll["start"] = now
            roll["duration"] = random.uniform(*_ROLL_DUR)
        return True

    def _roll_active(self) -> bool:
        return self._crt_roll is not None and self._crt_roll["active"]

    def _unit_rect(self, x: float, y: float, w_units: float, h_units: float) -> Any:
        return native.D2D1_RECT_F(
            x * self._base_w,
            y * self._base_h,
            (x + w_units) * self._base_w,
            (y + h_units) * self._base_h,
        )

    def _set_brush(self, color: tuple | None, alpha: float = 1.0) -> None:
        """Point ``_brush`` at the solid brush of ``color`` — every fill,
        stroke and text draw then uses it. Folds in the color's own alpha
        channel (an RGBA 4-tuple) and an explicit ``alpha`` multiplier. Group
        fade opacity is NOT folded here: a fading group opens a PushLayer whose
        opacity attenuates the whole finished group once at PopLayer time (see
        _begin_group_render); multiplying it into every brush too would apply it
        twice.

        A brush is made once per (colour, alpha) and kept (up to _BRUSH_CACHE):
        a file list switches colour a few hundred times a frame, and with one
        shared brush each switch was a SetColor - a COM call and a D2D1_COLOR_F
        built in Python (xefm#901: ~1.5 ms a frame in the ARM VM). An instance
        built without __init__ (tests) has no brush table and re-colours the
        one brush it was given."""
        if color is None:
            color = _DEFAULT_FG
        # Text runs come in long stretches of one colour: nothing to look up.
        key = (color, alpha)
        if key == self._brush_key:
            return
        self._brush_key = key
        brushes = self._brushes
        if brushes is not None:
            brush = brushes.get(key)
            if brush is None:
                brush = brushes[key] = native.rt_create_solid_color_brush(
                    self._render_target, _color_f(color, alpha))
            self._brush = brush
            return
        native.brush_set_color(self._brush, _color_f(color, alpha))

    def _drop_brushes(self) -> None:
        """Release the per-colour brushes and go back to the one made with
        the render target. Only between frames: the batch may still name them."""
        brushes = self._brushes
        if brushes:
            for brush in brushes.values():
                brush.release()
            brushes.clear()
        if self._brush_shared is not None:
            self._brush = self._brush_shared
        self._brush_key = None

    # --- display-list cache ---------------------------------------------------

    #: Class-level default so the cache is safe to invalidate on an instance that
    #: skipped __init__ (the unit tests build one via __new__ and set only the
    #: handful of attributes they exercise).
    _ui_cache: Any = None
    #: The (colour, alpha) _brush is the brush of; see _set_brush.
    _brush_key: Any = None
    #: The display list _ui_cache holds (see _acquire_ui_cache).
    _ui_cache_front: Any = None
    #: The list whose drawing the UI bitmap's pixels still are, and what they
    #: were drawn at - while both hold, an equal list draws nothing
    #: (_ui_unchanged). None once anything else made the pixels stale.
    _ui_pixels_front: Any = None
    _ui_pixels_key: Any = None
    #: The UI bitmap's bitmap and the client size it was made at.
    _ui_bitmap: Any = None
    _text_buffer: Any = None
    _text_buffer_rows = 2.0
    _shadow_plans: Any = None
    _ui_bitmap_size: Any = None
    #: Counts the UI bitmap's drawings: the effect bitmap (_fx_bitmap) holds
    #: the post effect's colour of drawing _fx_gen, redone once they differ.
    _ui_gen = 0
    _fx_bitmap: Any = None
    _fx_size: Any = None
    _fx_gen = -1
    #: Per-colour brushes, and the brush made with the render target.
    _brushes: Any = None
    _brush_shared: Any = None
    #: No frame pipeline unless __init__ decides on one (see _render_thread).
    _pipeline = False
    _render_thread: Any = None
    #: No frame stats unless PUIKIT_FPS asks (see _frame_stats).
    _stats: Any = None
    _gpu_timer: Any = None
    _gpu_timer_failed = False

    def _invalidate_ui_cache(self, shadows: bool = True, keep_pixels: bool = False) -> None:
        """Mark the UI bitmap stale, so the next frame draws the display list
        into it again. Called from every place its pixels would otherwise go
        stale (a new display list, a change to how it paints, the device
        context going away). The bitmap itself is kept and drawn over.

        The text shadow's run plans (their rects follow the fonts) go with
        it, except for ``shadows=False``: _acquire_ui_cache finding a layer of
        another list, none to keep during a transition, or a new size - a plan
        is kept by its list and needs nothing more.

        ``keep_pixels``: only the list changed (present, or a render thread
        finding a newer one) - the pixels are still the old list's drawing,
        and an equal list need not draw them again."""
        self._ui_cache = None
        self._ui_cache_front = None
        if not keep_pixels:
            self._ui_pixels_front = None
        if shadows:
            if self._shadow_plans:
                self._shadow_plans.clear()
            if self._text_buffer is not None:
                self._text_buffer.front = None
                self._text_buffer.forget()   # the glyphs may draw otherwise now

    def _acquire_ui_cache(self, now: float, front: list | None = None) -> Any:
        """The UI bitmap: an offscreen bitmap holding ``front`` drawn over
        transparency, drawn into first if it holds another list — or None when
        this frame must draw the display list straight into the frame.

        An animated background repaints the whole window on every tick, but the
        *display list* is unchanged between those ticks: only the background
        moved. Its pixels are kept, as macOS's layer-backed view keeps its
        backing store over the shader layer, so a background-only tick is one
        DrawImage (xefm#901: 12 ms -> 1.5 ms in the ARM VM at 2400x2000). A
        frame that changes the list draws it once, into the layer; that costs
        what drawing it into the frame did. (The layer used to be a recorded
        ID2D1CommandList; replaying one re-runs every text draw and blur in it,
        on every tick.)

        Text in the layer is grayscale-antialiased, as it is everywhere on this
        target (_create_render_resources): ClearType needs the pixels under a
        glyph, and the layer is transparent.

        Bypassed (and the layer marked stale) while any group transition is
        running: _begin_group_render reads ``now`` through self._animations,
        so the pass is time-dependent then.
        """
        if front is None:
            front = self._front
        if self._animations:
            self._invalidate_ui_cache(shadows=False)
            return None
        if self._ui_cache is not None:
            # Drawn from another list: present() marks the layer stale when it
            # swaps lists, except with a render thread, which may be drawing
            # it right then - there the list it was made from says it is stale.
            if self._ui_cache_front is front:
                return self._ui_cache
            self._invalidate_ui_cache(shadows=False, keep_pixels=True)
        rt = self._render_target
        size = self._client_size_px()
        if self._ui_bitmap is None or self._ui_bitmap_size != size:
            self._release_ui_bitmap()
            self._ui_bitmap = native.dc_create_target_bitmap(rt, *size)
            self._ui_bitmap_size = size
        layer = self._ui_bitmap
        key = (size, self._base_w, self._base_h, self._surface_opacity)
        if self._ui_unchanged(front, key):
            # The bitmap shows this list already (an equal one presented again).
            self._ui_cache = layer
            self._ui_cache_front = front
            self._ui_pixels_front = front
            return layer
        self._ui_pixels_front = None   # until this draw is done
        self._prepare_text_shadows(front)
        native.dc_set_target(rt, layer)
        self._frame_target = layer
        native.rt_begin_draw(rt)
        try:
            native.rt_set_antialias_mode(rt, native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE)
            native.rt_clear(rt, native.D2D1_COLOR_F(0.0, 0.0, 0.0, 0.0))
            self._render_display_list(now, front)
        finally:
            hr = native.rt_end_draw(rt)
            native.dc_set_target(rt, self._target_bitmap)
            self._frame_target = self._target_bitmap
        if (hr & 0xFFFFFFFF) == 0x8899000C:  # D2DERR_RECREATE_TARGET
            return None
        self._ui_cache = layer
        self._ui_cache_front = front
        self._ui_pixels_front, self._ui_pixels_key = front, key
        self._ui_gen += 1
        return layer

    def _ui_unchanged(self, front: list, key: tuple) -> bool:
        """Whether the UI bitmap shows ``front`` already: it holds the pixels
        of an equal list, drawn at the same size and scale."""
        old = self._ui_pixels_front
        return old is not None and key == self._ui_pixels_key and old == front

    def _release_ui_bitmap(self) -> None:
        self._invalidate_ui_cache(shadows=False)
        if self._ui_bitmap is not None:
            self._ui_bitmap.release()
            self._ui_bitmap = None
            self._ui_bitmap_size = None
        self._release_fx_bitmap()

    def _release_fx_bitmap(self) -> None:
        if self._fx_bitmap is not None:
            self._fx_bitmap.release()
            self._fx_bitmap = None
            self._fx_size = None
        self._fx_gen = -1

    @_holds_render_lock
    def _render(self) -> None:
        if self._render_target is None:
            return
        rt = self._render_target
        now = time.monotonic()
        self._last_frame_at = now
        started = time.perf_counter()
        if self._brushes is not None and len(self._brushes) > _BRUSH_CACHE:
            self._drop_brushes()  # an alpha that animated; between frames only
        gpu_ms = self._stats_begin_frame() if self._stats is not None else []
        # The list this frame draws, taken once: on the render thread the UI
        # thread presents the next one meanwhile (see _render_thread.py).
        front = self._front
        # A post effect's colour is the UI's alone (xefm#1034): the UI image goes
        # through the effect graph into a bitmap of its own (_effect_ui), drawn
        # over the background like the UI bitmap; its overlays lie over both.
        use_effect = self._post_effect is not None and self._crt is not None
        # A shader background renders on the shared D3D device into its own texture
        # *before* the D2D frame opens: D3D and D2D share this device's immediate
        # context, and issuing D3D draws between BeginDraw/EndDraw is illegal. The
        # texture is then wrapped as a D2D bitmap and drawn as the backdrop below.
        shader_tex = None
        if isinstance(self._background, _SCENES) and self._d3d_shader is not None:
            shader_tex = self._render_shader_texture(now)
        # The foreground likewise, before the batch opens; drawn last (_draw_frame,
        # or after the post effect's composite).
        self._fg_tex = None
        if self._foreground is not None and self._fg_d3d is not None:
            self._fg_tex = self._render_foreground_texture(now)
        # Both passes below (the UI bitmap and the frame itself) may draw shadows,
        # and neither may retarget the device context once its batch is open.
        self._prepare_shadows(front)
        if self._animations:
            # The list is drawn into the frame itself (_acquire_ui_cache is
            # bypassed); otherwise the UI bitmap fills the text buffer when it
            # draws, and a frame that only shows the bitmap (a background
            # tick) draws no text at all.
            self._prepare_text_shadows(front)
        # Draw (or reuse) the UI bitmap before the frame's own BeginDraw — drawing
        # it retargets the device context, which is illegal inside an open draw
        # batch. None means this frame runs the Python pass inline.
        ui_cl = self._acquire_ui_cache(now, front)
        ui_list = None
        if use_effect and self._crt["graded"] is not None:
            if ui_cl is None:
                # A transition draws the list into the frame: record it instead.
                ui_list = ui_cl = self._record_display_list(now, front)
            try:
                ui_cl = self._effect_ui(ui_cl)
            except OSError:
                ui_cl = None   # a lost device; the frame below finds it too
        self._frame_target = self._target_bitmap
        native.rt_begin_draw(rt)
        try:
            self._draw_frame(now, rt, ui_cl, shader_tex, front)
        except BaseException:
            # Close the batch, so the next frame can open one: a frame that
            # raises is dropped (_render_thread), and a batch left open fails
            # every BeginDraw after it - the window stops, or goes black.
            native.rt_end_draw(rt)
            raise
        hr = native.rt_end_draw(rt)
        device_lost = (hr & 0xFFFFFFFF) == 0x8899000C  # D2DERR_RECREATE_TARGET
        if ui_list is not None:
            ui_list.release()
        render_ms = (time.perf_counter() - started) * 1000.0
        if self._gpu_timer is not None:
            self._gpu_timer.end()
        present_ms = None
        if not device_lost:
            presented = time.perf_counter()
            present_hr = native.swapchain_present(self._swap_chain) & 0xFFFFFFFF
            present_ms = (time.perf_counter() - presented) * 1000.0
            device_lost = present_hr in (0x887A0005, 0x887A0007)  # DXGI_ERROR_DEVICE_REMOVED / _RESET
        if self._stats is not None:
            timer = self._gpu_timer
            note = ("(no timer)" if timer is None else
                    "(" + " ".join(f"{k} {v}" for k, v in sorted(timer.misses.items())) + ")")
            self._stats.frame(front, render_ms, gpu_ms, note, present_ms,
                              None if timer is None else timer.inflight, started)
        if device_lost:
            self._recreate_render_target()

    def _draw_frame(self, now: float, rt: Any, ui_cl: Any, shader_tex: Any, front: list) -> None:
        """The frame's draws, inside its open batch (_render)."""
        native.rt_set_antialias_mode(rt, native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE)
        # Clear to the background's backdrop when it names one, so the opacity-
        # dissolved surface fills (and bare gaps) fall back to that color instead of
        # the neutral dark default — matching MacOSBackend._render_into_view.
        # The theme's page, as the Panel set it for this window
        # (set_clear_color), else the neutral dark default.
        clear = self._clear_colors.get(self._active_win) or _DEFAULT_BG
        if self._background is not None and getattr(self._background, "backdrop", None) is not None:
            clear = self._background.backdrop
        native.rt_clear(rt, native.D2D1_COLOR_F(clear[0] / 255, clear[1] / 255, clear[2] / 255, 1.0))
        self._render_background(now, shader_tex)
        if ui_cl is not None:
            native.dc_draw_image(rt, ui_cl)
        else:
            self._render_display_list(now, front)
        # Back to front: background, UI, the post effect's overlays, foreground.
        if self._post_effect is not None and self._crt is not None:
            self._render_crt_overlays(now)
        self._render_foreground_layer()

    def _record_display_list(self, now: float, front: list) -> Any:
        """``front`` drawn into a command list over transparency: the UI image a
        post effect's colour reads while a transition keeps the UI bitmap out.
        Outside the frame's draw batch (it retargets the device context)."""
        rt = self._render_target
        cl = native.dc_create_command_list(rt)
        native.dc_set_target(rt, cl)
        self._frame_target = cl
        native.rt_begin_draw(rt)
        try:
            native.rt_set_antialias_mode(rt, native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE)
            self._render_display_list(now, front)
        finally:
            native.rt_end_draw(rt)
            native.command_list_close(cl)
            native.dc_set_target(rt, self._target_bitmap)
            self._frame_target = self._target_bitmap
        return cl

    def _stats_begin_frame(self) -> list[float]:
        """PUIKIT_FPS: read back the GPU times of earlier frames and open this
        frame's timestamps, before the shader background issues the frame's
        first D3D commands."""
        timer = self._gpu_timer
        if timer is None and self._d3d_device is not None and not self._gpu_timer_failed:
            try:
                timer = self._gpu_timer = _frame_stats.GpuTimer(native, self._d3d_device)
            except OSError as e:
                _frame_stats.logger.warning(f"frame stats: no GPU timer ({e})")
                self._gpu_timer_failed = True
        if timer is None:
            return []
        done = timer.collect()
        timer.begin()
        return done

    def _render_display_list(self, now: float, front: list | None = None) -> None:
        """:meth:`_render_display_list_inner`, with the frame's allowance for
        waiting on the image worker (see _image_loader.FRAME_WAIT) open."""
        self._image_wait_deadline = time.perf_counter() + _loader.FRAME_WAIT
        try:
            self._render_display_list_inner(now, self._front if front is None else front)
        finally:
            self._image_wait_deadline = None

    def _render_display_list_inner(self, now: float, front: list | None = None) -> None:
        """Rasterize the front display list to the current target (the swap-chain
        bitmap, or the frame command list when a CRT effect is active). Assumes an
        open BeginDraw and a cleared target."""
        rt = self._render_target
        self._transform_stack = [native.D2D1_MATRIX_3X2_F.identity()]
        group_stack: list[tuple] = []  # (group_state, reveal_exempt)
        # An overlay layer (modal dialog, viewer) marks its group opaque so its
        # surface fills occlude rather than dissolve under an active surface reveal;
        # count nesting so a widget's own groups inside the layer inherit it.
        self._reveal_exempt_depth = 0
        if front is None:
            front = self._front
        plan = self._text_shadow_plan(front) if self._drop_shadow is not None else None
        ordinal = 0
        for command in front:
            kind = command[0]
            if kind == "text":
                if plan is not None:
                    step = plan[ordinal]
                    ordinal += 1
                    if step:
                        self._shadow_run(front, ordinal - 1, *step)
                    continue
                self._render_text(*command[1:])
            elif kind == "box":
                self._render_box(*command[1:])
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
            elif kind == "scrollbar":
                self._render_scrollbar(*command[1:])
            elif kind == "image":
                self._render_image(*command[1:])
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
                native.rt_push_axis_aligned_clip(rt, self._unit_rect(*command[1:]))
            elif kind == "clip_pop":
                native.rt_pop_axis_aligned_clip(rt)

    @_holds_render_lock
    def _recreate_render_target(self) -> None:
        self._release_render_resources()
        self._create_render_resources()

    def _render_text(self, x: int, y: int, text: str, style: Style, glyphs_only: bool = False) -> None:
        """Draw one text command: its background, its glyphs, its rules.
        ``glyphs_only`` draws the glyphs and rules alone - how a run goes into
        the text buffer (_shadow_run)."""
        fg = style.fg or _DEFAULT_FG
        bg = style.bg
        a = int(style.attr)
        if a & _A_REVERSE:
            fg, bg = (bg or _DEFAULT_BG), (style.fg or _DEFAULT_FG)
        alpha = 0.55 if a & _A_DIM else 1.0
        underline = bool(a & _A_UNDERLINE)
        strike = bool(a & _A_STRIKE)

        # Only a proportional/sized font flows at its natural advance; a
        # grid-aligned font (font=None, or an unsized/unnamed monospace request)
        # tiles the base-unit grid, exactly as measure_text and the macOS
        # backend (grid_aligned / _is_grid_font) decide. Routing an explicit
        # Font(monospace=True) through the flow path here (as `font is not None`
        # did) let a wide CJK glyph land at 1.67 columns, so the mono block
        # rendered identically to the proportional one instead of grid-locked.
        if not grid_aligned(style.font):
            self._render_flow_text(x, y, text, style, fg, None if glyphs_only else bg,
                                   alpha, underline, strike)
            return

        text_format, cjk_format, line_dy, cjk_dy = self._grid_run_fonts(style.font, a)

        # Grid-locked text: locked to the base-unit grid without a call per
        # glyph - the macOS grid path's approach. A run of single-column glyphs
        # in the primary face is one cached text layout whose every character
        # is spaced out to exactly one column (see _grid_segment_layout), drawn
        # in one DrawTextLayout; a wide glyph, a CJK cell (the embedded CJK
        # face, nudged by cjk_dy onto the Latin baseline) or a run the face
        # does not advance evenly (a fallback glyph) is drawn alone in its cell.
        # No clip either way: clipping is the container's job (Panel pushes one
        # per widget slot), and a per-cell clip flat-cut descenders (g/j/p/q/y).
        # Where the run splits is kept between frames (_grid_plan).
        total, plan = self._grid_plan(text, cjk_format is not None)
        if bg is not None and not glyphs_only and not is_transparent(bg):
            # A text run's own background is a surface fill: it composites at
            # the surface opacity (see MacOSBackend._fill_text_bg).
            self._set_brush(bg, self._ui_fill_alpha())
            native.rt_fill_rectangle(self._render_target, self._unit_rect(x, y, total, 1), self._brush)

        self._set_brush(fg, alpha)
        self._draw_grid_plan(x, y, plan, text_format, cjk_format, line_dy, cjk_dy)
        self._render_text_rules(x, y, total, style, fg, alpha, underline, strike)

    def _grid_run_fonts(self, font: Any, a: int) -> tuple:
        """``(text_format, cjk_format, line_dy, cjk_dy)`` for a grid run in
        ``font`` with attributes ``a``, kept by the font's identity (see
        _font_by_identity).

        font=None uses the prebuilt base (mono/grid) formats; an explicit
        grid-aligned monospace Font resolves its own format so its weight/slant
        are honored (mirrors the macOS grid path). Both resolve to the same
        fixed-advance face, so the column grid stays exact either way.
        ``line_dy`` drops a grid face, a default face, onto the row's shared
        baseline (0 for a metrics-matched pair; docs/font_system.md §3.1);
        ``cjk_dy`` also moves a CJK cell onto the primary font's baseline
        (Noto CJK's ascent is taller)."""
        bits = a & _A_BOLD_ITALIC
        hit = self._font_by_identity("grid", font, bits)
        if hit is not None:
            return hit
        if font is None:
            weight = TextAttribute.BOLD if a & _A_BOLD else TextAttribute.NORMAL
            text_format = self._fonts[weight]
            cjk_format = self._cjk_fonts.get(weight) if self._cjk_fonts else None
        else:
            text_format = self._resolve_style_font_by_value(font, a)
            cjk_format = self._resolve_style_cjk_font_by_value(font, a) if self._cjk_available else None
        line_dy = self._line_ascent - self._font_line_metrics(text_format)[0]
        cjk_dy = line_dy + (self._cjk_baseline_dy(text_format, cjk_format)
                            if cjk_format is not None else 0.0)
        hit = (text_format, cjk_format, line_dy, cjk_dy)
        self._keep_font_by_identity("grid", font, bits, hit)
        return hit

    def _text_shadow_plan(self, front: list) -> list:
        """Per text command of ``front``, in order: ``(commands, rect)`` at the
        first command of a run (_text_shadow_runs), the run's commands and its
        rect in pixels, or 0 (inside a run, or a run clipped away whole). The
        rect is the run's cells padded by the shadow's reach (three sigmas,
        moved by its offset) and the glyphs' overhang, cut to the clip in force (a
        file name past its pane's edge would otherwise reach into the other
        pane) and to the window. Kept for the last few lists drawn."""
        hit = self._shadow_plans.get(id(front))
        if hit is not None and hit[0] is front:
            return hit[1]
        dx, dy, _peak, sigma = self._drop_shadow
        s = self._dpi_scale
        bw, bh = self._base_w, self._base_h
        # The shadow reaches three sigmas around the glyphs, moved by its
        # offset: further on the side it falls to than on the other.
        blur = 3 * sigma * s
        over = math.ceil(0.25 * bh)              # the glyphs' overhang
        left, right = math.ceil(max(0.0, blur - dx * s)) + 2, math.ceil(max(0.0, blur + dx * s)) + 2
        top, bottom = math.ceil(max(0.0, blur - dy * s)) + over, math.ceil(max(0.0, blur + dy * s)) + over
        texts = [command for command in front if command[0] == "text"]
        plan: list = [0] * len(texts)
        win_w, win_h = self._client_size_px()
        for first, count, clip in _text_shadow_runs(front):
            commands = tuple(texts[first:first + count])
            x0 = y0 = math.inf
            x1 = y1 = -math.inf
            for command in commands:
                x, y, text, style = command[1:5]
                x0, y0 = min(x0, x * bw), min(y0, y * bh)
                x1 = max(x1, (x + self._text_width(text, style)) * bw)
                # The run's own line, not one row: a heading's font is two
                # rows and more, and a slot of one row cut its glyphs at the
                # baseline (xefm's README title, its descenders gone).
                lines = self.measure_line_height(style) if style.font is not None else 1.0
                y1 = max(y1, (y + max(1.0, lines)) * bh)
            # Rounded first: a row at (0.88 + i) * 25 px is 22 px give or take
            # a float's last bit, and the same row must get the same rect
            # wherever it is drawn (its key, _run_key).
            rect = (math.floor(round(x0 - left, 6)), math.floor(round(y0 - top, 6)),
                    math.ceil(round(x1 + right, 6)), math.ceil(round(y1 + bottom, 6)))
            if clip is not None:
                rect = (max(rect[0], math.floor(round(clip[0] * bw, 6))),
                        max(rect[1], math.floor(round(clip[1] * bh, 6))),
                        min(rect[2], math.ceil(round(clip[2] * bw, 6))),
                        min(rect[3], math.ceil(round(clip[3] * bh, 6))))
            # And to the window: nothing past it shows, and so no run is wider
            # or taller than the window, the text buffer's width.
            rect = (max(rect[0], 0), max(rect[1], 0), min(rect[2], win_w), min(rect[3], win_h))
            if rect[0] < rect[2] and rect[1] < rect[3]:
                plan[first] = (commands, rect)
        if len(self._shadow_plans) >= 4:
            self._shadow_plans.clear()
        self._shadow_plans[id(front)] = (front, plan)
        return plan

    def _text_width(self, text: str, style: Style) -> float:
        """A text command's width in base units, as it draws."""
        if grid_aligned(style.font):
            return self._grid_plan(text, self._grid_run_fonts(style.font, int(style.attr))[1] is not None)[0]
        return self.measure_text(text, style)

    def _prepare_text_shadows(self, front: list) -> None:
        """Draw the first page of ``front``'s runs (the main window's list)
        into the text buffer before the frame opens a batch (_pack_text_page).
        _shadow_run then only reads them, and the frame's batch runs on its
        own: Direct2D flushes one context's batch whenever another context on
        the device draws, so drawing the runs as the frame reaches them cost a
        flush of each (about 7 ms a frame of a file list in the ARM VM,
        xefm#901).

        Kept while the list is: a background tick or a transition draws
        nothing here."""
        if self._drop_shadow is None or self._render_target is None or self._active_win is not None:
            return
        plan = self._text_shadow_plan(front)
        buffer = self._ensure_text_buffer()
        if buffer.front is front and buffer.start == 0:
            return
        if _SHADOW_CACHE and self._cache_text_runs(buffer, front, plan):
            return
        self._pack_text_page(buffer, front, plan, 0)

    def _run_key(self, step: tuple) -> tuple:
        """What a run's slot holds depends on: its slot's size, where its first
        glyph stands in it (to the fraction of a pixel, which the glyphs are
        drawn at), and its commands relative to the first - text and style,
        colour included (the frame draws the text itself out of the buffer).
        Not where on screen it is: a scrolled row finds its slot again."""
        commands, rect = step
        fx, fy = commands[0][1], commands[0][2]
        return (rect[2] - rect[0], rect[3] - rect[1],
                round(fx * self._base_w - rect[0], 6), round(fy * self._base_h - rect[1], 6),
                tuple((round(c[1] - fx, 6), round(c[2] - fy, 6), c[3], c[4]) for c in commands))

    def _cache_text_runs(self, buffer: "_TextBuffer", front: list, plan: list) -> bool:
        """Place ``front``'s runs in the buffer, drawing only those it does not
        hold from an earlier list - a key changes a row, a scroll brings one in
        - all in one new band at the head of the ring (_TextBuffer). The oldest
        bands in its way are dropped, and a run of theirs this list draws joins
        the band. Where this list's own runs crowd the ring (a band over half
        of it with runs it moved), the buffer grows once, to fit. False when
        even a buffer of only this list's runs cannot hold them: the caller
        pages them (_pack_text_page)."""
        cache = buffer.cache
        order: list = []                # (index, key) of each run
        steps: dict = {}                # key -> its first step
        for index, step in enumerate(plan):
            if step:
                key = self._run_key(step)
                order.append((index, key))
                if key not in steps:
                    steps[key] = step
        missing = [key for key in steps if key not in cache]
        if missing:
            width, height = buffer.size
            moved = False
            while True:
                layout, band_h = _pack_band(self._band_items(missing, steps), width)
                if (band_h > height or (moved and band_h > height // 2)) and self._grow_text_buffer(band_h):
                    return self._cache_text_runs(self._text_buffer, front, plan)
                if band_h > height:
                    buffer.forget()
                    return False
                wrap = buffer.head + band_h > height
                y0 = 0 if wrap else buffer.head
                if not buffer.bands:
                    break
                oldest = buffer.bands[0]
                in_way = ((wrap and oldest[0] >= buffer.head)
                          or (oldest[0] < y0 + band_h and y0 < oldest[0] + oldest[1]))
                if not in_way:
                    break
                buffer.bands.pop(0)
                for key in oldest[2]:
                    cache.pop(key, None)
                    if key in steps:
                        moved = True
                missing = [key for key in steps if key not in cache]
            self._draw_band(buffer, y0, band_h,
                            [(steps[key], x, y) for key, (x, y) in layout.items()])
            for key, (x, y) in layout.items():
                rect = steps[key][1]
                cache[key] = (x, y0 + y, min(rect[2] - rect[0], width), min(rect[3] - rect[1], height))
            buffer.bands.append([y0, band_h, set(layout)])
            buffer.head = y0 + band_h
        buffer.front, buffer.start = front, 0
        buffer.placed = {index: cache[key] for index, key in order}
        return True

    def _band_items(self, keys, steps: dict) -> list:
        """``(key, w, h)`` of the runs ``keys``, tallest first, for _pack_band."""
        items = []
        for key in keys:
            rect = steps[key][1]
            items.append((key, rect[2] - rect[0], rect[3] - rect[1]))
        items.sort(key=lambda item: -item[2])
        return items

    def _grow_text_buffer(self, need: int = 0) -> bool:
        """Make the text buffer taller, empty, in one step: twice as tall, or
        twice ``need``, if Direct2D's limit and the memory budget allow; the
        size is kept, as a multiple of the window's height, for the buffers
        made after it."""
        buffer = self._text_buffer
        if buffer is None:
            return False
        width, height = self._client_size_px()
        taller = min(max(2 * buffer.size[1], 2 * need), _SHADOW_BUFFER_MAX,
                     _SHADOW_BUFFER_BYTES // (4 * max(1, buffer.size[0])))
        if taller <= buffer.size[1] or height <= 0:
            return False
        self._text_buffer_rows = taller / height
        buffer.release()
        self._ensure_text_buffer()
        return True

    def _draw_band(self, buffer: "_TextBuffer", y0: int, band_h: int, runs: list) -> None:
        """Draw ``runs`` - ``(step, x, y)``, y from the band's top - into the
        band of ``final`` from ``y0``, ``band_h`` tall: their glyphs into the
        scratch bitmap, then into the band its blur, tinted and moved by the
        shadow's offset, and the glyphs over it. A run's rect is padded by the
        shadow's reach (_text_shadow_plan), so no shadow crosses into another
        slot. A band taller than the scratch bitmap goes in parts, a shelf
        never split (one blur a part)."""
        dc = buffer.dc
        identity = native.D2D1_MATRIX_3X2_F.identity()
        clear = native.D2D1_COLOR_F(0.0, 0.0, 0.0, 0.0)
        width = buffer.size[0]
        scratch_h = buffer.scratch_size[1]
        dx, dy, _peak, _sigma = self._drop_shadow
        ox, oy = dx * self._dpi_scale, dy * self._dpi_scale
        parts: list = []
        for run in sorted(runs, key=lambda r: (r[2], r[1])):
            bottom = run[2] + run[0][1][3] - run[0][1][1]
            if not parts or bottom - parts[-1][0] > scratch_h:
                parts.append([run[2], bottom, []])
            part = parts[-1]
            part[1] = max(part[1], bottom)
            part[2].append(run)
        for top, bottom, part in parts:
            bottom = min(bottom, band_h)
            native.dc_set_target(dc, buffer.scratch)
            native.rt_begin_draw(dc)
            native.rt_set_transform(dc, identity)
            # All of it: the blur reads past the part's edge.
            native.rt_clear(dc, clear)
            for (commands, rect), x, y in part:
                self._draw_run_into_buffer(buffer, commands, rect, x, y - top,
                                           min(rect[2] - rect[0], width), min(rect[3] - rect[1], scratch_h))
            native.rt_end_draw(dc)
            native.dc_set_target(dc, buffer.final)
            native.rt_begin_draw(dc)
            native.rt_set_transform(dc, identity)
            native.rt_push_axis_aligned_clip(dc, native.D2D1_RECT_F(0, y0 + top, width, y0 + bottom),
                                             native.D2D1_ANTIALIAS_MODE_ALIASED)
            native.rt_clear(dc, clear)
            native.rt_set_transform(dc, native.D2D1_MATRIX_3X2_F.translation(ox, y0 + top + oy))
            shadow = native.effect_get_output(buffer.tint)
            native.dc_draw_image(dc, shadow)
            shadow.release()
            native.rt_set_transform(dc, native.D2D1_MATRIX_3X2_F.translation(0, y0 + top))
            area = native.D2D1_RECT_F(0, 0, width, bottom - top)
            native.rt_draw_bitmap(dc, buffer.scratch, area, 1.0, area)
            native.rt_pop_axis_aligned_clip(dc)
            native.rt_end_draw(dc)

    def _pack_text_page(self, buffer: "_TextBuffer", front: list, plan: list, start: int,
                        first: bool = False) -> None:
        """Fill the buffer with a page of runs: those of ``plan`` from the
        ``start``-th text command on, as many as fit, packed tallest first in
        one band from the top (_draw_band); with ``first``, the run at
        ``start`` goes first, so it is on the page whatever else is. The runs
        kept are forgotten. All in the buffer's own context, whose batches end
        here, so its draws are queued before any draw of the frame that reads
        them."""
        buffer.front, buffer.start, buffer.placed = None, start, {}
        buffer.forget()
        width, height = buffer.size
        runs = sorted(((index, step) for index, step in enumerate(plan) if step and index >= start),
                      key=lambda item: item[1][1][1] - item[1][1][3])
        if first:
            runs.remove((start, plan[start]))
            runs.insert(0, (start, plan[start]))
        items = [(index, min(step[1][2] - step[1][0], width), min(step[1][3] - step[1][1], height))
                 for index, step in runs]
        layout, band_h = _pack_band(items, width, limit=height)
        self._draw_band(buffer, 0, band_h, [(plan[index], x, y) for index, (x, y) in layout.items()])
        sizes = {index: (w, h) for index, w, h in items}
        buffer.placed = {index: (x, y, *sizes[index]) for index, (x, y) in layout.items()}
        buffer.front = front

    def _draw_run_into_buffer(self, buffer: "_TextBuffer", commands: tuple, rect: tuple,
                              bx: int, by: int, w: int, h: int) -> None:
        """A run's glyphs and rules into its slot of the buffer, moved from
        the rect's corner to ``(bx, by)`` and cut to the slot, which is cleared
        first (it held a run of an earlier pass). The buffer's batch is open."""
        dc, rt = buffer.dc, self._render_target
        x0, y0 = rect[0], rect[1]
        native.rt_set_transform(dc, native.D2D1_MATRIX_3X2_F.translation(bx - x0, by - y0))
        native.rt_push_axis_aligned_clip(dc, native.D2D1_RECT_F(x0, y0, x0 + w, y0 + h))
        native.rt_clear(dc, native.D2D1_COLOR_F(0.0, 0.0, 0.0, 0.0))
        self._render_target = dc
        try:
            for command in commands:
                self._render_text(*command[1:5], glyphs_only=True)
        finally:
            self._render_target = rt
        native.rt_pop_axis_aligned_clip(dc)

    def _shadow_run(self, front: list, index: int, commands: tuple, rect: tuple) -> None:
        """Draw a run of text with its drop shadow, where its first command
        (the ``index``-th text command of ``front``) stands in the display list.

        macOS draws the shadow with the glyphs (an NSShadow attribute);
        Direct2D has no per-draw shadow. So the run is in the text buffer
        (_TextBuffer), drawn there before the frame (_prepare_text_shadows)
        with the runs new in this list, as one band (_draw_band): their glyphs
        blurred through a Gaussian blur and a ColorMatrix that keeps only alpha
        times the shadow's peak, drawn at the shadow's offset, and the glyphs
        over it - once a run, kept for the lists after it while the run stays
        the same (_cache_text_runs). Here the frame draws the run's
        own background and then the composite, one bitmap draw. The blur
        matches the NSShadow one, the text is drawn once, and all of it lands
        under the clip, transform and group opacity in force at the run, so
        the shadow keeps its place in the display list.

        Every run gets its blur, however many come before it: at a run the
        page does not hold (past a full buffer, or in a secondary window), the
        frame flushes its batch, queueing its reads of the page so far, and
        the buffer is filled again from that run on. A list that fits takes
        no flush; one that does not takes one a page, not one a run.

        Two earlier versions drew the text twice: a recorded silhouette per
        run, each through its own blur (over half of a scrolling frame), then
        an unblurred offset copy (xefm#901)."""
        rt = self._render_target
        x, y, text, style = commands[0][1:5]
        bg = _text_bg(style)
        if bg is not None:
            self._set_brush(bg, self._ui_fill_alpha())
            native.rt_fill_rectangle(rt, native.D2D1_RECT_F(
                x * self._base_w, y * self._base_h,
                (x + self._text_width(text, style)) * self._base_w, (y + 1) * self._base_h), self._brush)
        buffer = self._text_buffer
        slot = buffer.placed.get(index) if buffer is not None and buffer.front is front else None
        if slot is None:
            native.rt_flush(rt)                   # its reads of the page so far
            buffer = self._ensure_text_buffer()
            self._pack_text_page(buffer, front, self._text_shadow_plan(front), index, first=True)
            slot = buffer.placed[index]
        bx, by, w, h = slot
        x0, y0 = rect[0], rect[1]
        # The run's shadow and glyphs, composed in the buffer (_draw_band).
        native.rt_draw_bitmap(rt, buffer.final, native.D2D1_RECT_F(x0, y0, x0 + w, y0 + h), 1.0,
                              native.D2D1_RECT_F(bx, by, bx + w, by + h))

    def _ensure_text_buffer(self) -> "_TextBuffer":
        """The text buffer, at least the width of the window being drawn and
        ``_text_buffer_rows`` times its height (a run's rect never exceeds the
        window; the rest keeps runs of earlier lists, _cache_text_runs), made
        or grown on demand, its effects set for the current shadow and DPI."""
        buffer = self._text_buffer
        if buffer is None:
            buffer = self._text_buffer = _TextBuffer()
        width, height = self._client_size_px()
        window_h = height
        height = min(round(self._text_buffer_rows * height), _SHADOW_BUFFER_MAX)
        if (buffer.final is None or width > buffer.size[0] or height > buffer.size[1]
                or window_h > buffer.scratch_size[1]):
            width, height = max(width, buffer.size[0]), max(height, buffer.size[1])
            scratch_h = max(window_h, buffer.scratch_size[1])
            buffer.release()
            rt = self._render_target
            buffer.dc = native.d2d_device_create_context(self._d2d_device)
            native.rt_set_text_antialias_mode(buffer.dc, native.D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE)
            native.rt_set_antialias_mode(buffer.dc, native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE)
            buffer.final = native.dc_create_target_bitmap(rt, width, height)
            buffer.size = (width, height)
            buffer.scratch = native.dc_create_target_bitmap(rt, width, scratch_h)
            buffer.scratch_size = (width, scratch_h)
            native.dc_set_target(buffer.dc, buffer.final)
            # Effects of the buffer's context, which draws the shadows.
            buffer.blur = native.dc_create_effect(buffer.dc, native.CLSID_D2D1GaussianBlur)
            buffer.tint = native.dc_create_effect(buffer.dc, native.CLSID_D2D1ColorMatrix)
            native.effect_set_input(buffer.blur, 0, buffer.scratch)
            blurred = native.effect_get_output(buffer.blur)
            native.effect_set_input(buffer.tint, 0, blurred)
            blurred.release()
            buffer.front, buffer.placed = None, {}
        params = (self._drop_shadow, self._dpi_scale)
        if params != buffer.params:
            _dx, _dy, peak, sigma = self._drop_shadow
            native.effect_set_value_float(buffer.blur, native.D2D1_GAUSSIANBLUR_PROP_STANDARD_DEVIATION,
                                          max(0.01, sigma * self._dpi_scale))
            # Only alpha survives, as the shadow's: (0, 0, 0, a * peak).
            native.effect_set_value_matrix_5x4(buffer.tint, native.D2D1_COLORMATRIX_PROP_COLOR_MATRIX,
                                               native.D2D1_MATRIX_5X4_F(*([0.0] * 15 + [peak, 0.0, 0.0, 0.0, 0.0])))
            buffer.params = params
        return buffer

    def _release_text_buffer(self) -> None:
        if self._text_buffer is not None:
            self._text_buffer.release()
            self._text_buffer = None

    def _draw_grid_plan(self, x, y, plan, text_format, cjk_format, line_dy, cjk_dy) -> None:
        """Draw a grid run's plan (see _grid_plan) with the current brush."""
        rt, brush = self._render_target, self._brush
        bw = self._base_w
        top = y * self._base_h + line_dy
        for col, segment, cells in plan:
            if segment is not None:
                layout = self._grid_segment_layout(segment, text_format, len(cells))
                if layout is not None:
                    native.rt_draw_text_layout(rt, (x + col) * bw, top, layout, brush)
                    continue
            for glyph, width, cjk in cells:
                rect = self._unit_rect(x + col, y, width, 1)
                gfmt, gdy = (cjk_format, cjk_dy) if cjk else (text_format, line_dy)
                if gdy:
                    rect = native.D2D1_RECT_F(rect.left, rect.top + gdy, rect.right, rect.bottom + gdy)
                native.rt_draw_text(rt, glyph, gfmt, rect, brush)
                col += width

    def _render_text_rules(self, x, y, total, style, fg, alpha, underline, strike) -> None:
        """A grid run's underline and strikethrough, ``total`` columns long."""
        if underline or strike:
            full = self._unit_rect(x, y, total, 1)
            for ly, rule_fg in _rules(style, underline, strike,
                                      full.bottom - 2.0, (full.top + full.bottom) / 2.0):
                # A colored underline paints its own rule and hands the brush
                # back in the text color, so the strikethrough after it — and the
                # next run — still ink in fg.
                if rule_fg is not None:
                    self._set_brush(rule_fg, alpha)
                native.rt_draw_line(
                    self._render_target, native.D2D1_POINT_2F(full.left, ly), native.D2D1_POINT_2F(full.right, ly), self._brush
                )
                if rule_fg is not None:
                    self._set_brush(fg, alpha)

    def _grid_plan(self, text: str, cjk: bool) -> tuple[int, tuple]:
        """How grid text ``text`` splits into draws: ``(columns, plan)``, where
        each plan entry is ``(column, segment, cells)``. ``segment`` is the
        text of a batchable run (single-column glyphs in the primary face, for
        _grid_segment_layout) or None; ``cells`` is ``(glyph, width, cjk)`` per
        glyph, drawn one by one when there is no batch or the face refuses it.
        ``cjk`` says whether a CJK face is there to route CJK glyphs to.

        The walk - glyph_runs, display_width and is_cjk per glyph - was over a
        quarter of a file list's Direct2D pass, redone every frame for rows
        that had not changed (puikit#202). It depends only on the text and on
        ``cjk``, so it is kept on those; it holds no format or layout, so a
        font rebuild leaves it valid. Widths follow text.set_wide_chars, so
        the plans start over when the widened set changes. Bounded first-in,
        first-out."""
        plans = self._grid_plans
        if self._grid_plans_widened is not _text._widened:
            plans.clear()
            self._grid_plans_widened = _text._widened
        key = (text, cjk)
        plan = plans.get(key)
        if plan is not None:
            return plan
        runs = _glyph_runs(text)
        widths = [max(1, display_width(glyph)) for glyph in runs]
        to_cjk = [cjk and is_cjk(glyph[0]) for glyph in runs]
        entries = []
        col, i, n = 0, 0, len(runs)
        while i < n:
            if widths[i] == 1 and not to_cjk[i]:
                j = i + 1
                while j < n and widths[j] == 1 and not to_cjk[j]:
                    j += 1
                segment = "".join(runs[i:j])
            else:
                j, segment = i + 1, None
            entries.append((col, segment, tuple(zip(runs[i:j], widths[i:j], to_cjk[i:j]))))
            col += sum(widths[i:j])
            i = j
        plan = (col, tuple(entries))
        if len(plans) >= _GRID_LAYOUT_CACHE:
            del plans[next(iter(plans))]
        plans[key] = plan
        return plan

    def _grid_segment_layout(self, segment: str, text_format: Any, glyphs: int) -> Any:
        """A cached text layout of ``segment`` (``glyphs`` single-column glyphs)
        in ``text_format`` whose characters each advance exactly one base unit,
        or None when the face does not advance them evenly (draw them one by
        one instead).

        The base unit is the face's advance rounded *up*, so the run drawn as
        one string would drift left a fraction of a pixel a glyph; trailing
        character spacing of (base unit - advance) cancels that exactly — the
        NSKern the macOS grid path adds for the same reason. The layout is kept,
        keyed by the text and its format, so a repaint draws a row it has drawn
        before in one call with nothing to build; only a run with a glyph from
        another face (its advance differs) is refused, as macOS refuses it."""
        key = (segment, text_format.addr)
        cache = self._grid_layouts
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        layout = None
        try:
            built = native.dwrite_create_text_layout(self._dwrite_factory, segment, text_format)
            widths = native.text_layout_cluster_widths(built, glyphs)
            if (widths is not None and len(widths) == glyphs
                    and max(widths) - min(widths) < 1e-3):
                trailing = self._base_w - widths[0]
                if abs(trailing) > 1e-4:
                    spaced = native.com_query_interface(built, native.IID_IDWriteTextLayout1)
                    try:
                        native.text_layout_set_character_spacing(
                            spaced, 0.0, trailing, 0, native.utf16_units(segment))
                    finally:
                        spaced.release()
                layout = built
            else:
                built.release()
        except OSError:
            layout = None
        cache[key] = layout
        while len(cache) > _GRID_LAYOUT_CACHE:
            _key, old = cache.popitem(last=False)
            if old is not None:
                old.release()
        return layout

    def _drop_text_layouts(self) -> None:
        """Release the grid and flow layouts kept between frames: both are
        keyed by text formats, which the callers release next."""
        for layout in self._grid_layouts.values():
            if layout is not None:
                layout.release()
        self._grid_layouts.clear()
        for layout, _baseline in self._flow_layouts.values():
            layout.release()
        self._flow_layouts.clear()

    def _render_flow_text(
        self, x: int, y: int, text: str, style: Style, fg: tuple, bg: tuple | None, alpha: float, underline: bool, strike: bool = False,
    ) -> None:
        """Render with a real per-Style font: one DrawTextLayout call at the
        run's natural advances (no per-glyph grid placement) — proportional and
        sized text flow continuously; the pane clip trims the overflow. The
        GUI "no text grid" path (docs/font_system.md §9). CJK ranges are
        overridden onto the bundled face inside the one layout, so DirectWrite
        shapes fallback + baseline in a single pass (like the browser / Core
        Text) — no per-segment loop, no manual baseline nudge."""
        origin_x = x * self._base_w
        origin_y = y * self._base_h
        # The run's width and line height only serve its background and its
        # rules; most runs have neither, and both are lookups keyed by the
        # Style, which hashes in Python.
        ruled = underline or strike
        filled = bg is not None and not is_transparent(bg)
        width = self.measure_text(text, style) * self._base_w if filled or ruled else 0.0
        if filled:
            # A text run's own background is a surface fill: it composites at
            # the surface opacity (see MacOSBackend._fill_text_bg).
            self._set_brush(bg, self._ui_fill_alpha())
            # Exactly one row (_base_h), not the font's own natural line
            # height (line_h, used below only for underline/strike position):
            # a UI font's measured line height can exceed one row's pitch
            # (confirmed live: ~40px vs. a 36px row at one real font/size),
            # and consecutive same-styled rows (e.g. a ListView) draw their
            # backgrounds in top-to-bottom order, so a taller-than-row-pitch
            # fill here bleeds into the next row and gets erased by *its*
            # background fill in turn -- reading as the row above having its
            # text (most visibly descenders: g/j/p/q/y) cut off. Matches
            # MacOSBackend._render_flow_text's NSRectFill, which always fills
            # exactly self._base_h for the same reason.
            native.rt_fill_rectangle(
                self._render_target, native.D2D1_RECT_F(origin_x, origin_y, origin_x + width, origin_y + self._base_h), self._brush
            )
        # One shaped layout for the whole run (primary format + per-range CJK
        # overrides); its own NO_WRAP single line is bounded by the outer pane
        # clip, so it only needs to avoid wrapping.
        layout, line_baseline = self._flow_layout(text, style)
        row_top = origin_y
        # Re-anchor to where the baseline belongs (_baseline_px): a CJK range or
        # a fallback glyph would otherwise lower the line's baseline (DirectWrite
        # uses the tallest run's), dropping the whole run below a run of the
        # primary font alone, like an adjacent column; and a default face sits on
        # the row's shared baseline, not its own.
        origin_y -= self._flow_baseline_fix(line_baseline, style)
        self._set_brush(fg, alpha)
        native.rt_draw_text_layout(self._render_target, origin_x, origin_y, layout, self._brush)
        if not ruled:
            return
        line_h = self._base_h * self.measure_line_height(style)
        # A default face's rules belong to the row (its line box is the unit),
        # wherever the baseline put its glyphs.
        rule_top = row_top if default_face(style.font) else origin_y
        for ly, rule_fg in _rules(style, underline, strike,
                                  rule_top + line_h - 2.0, rule_top + line_h / 2.0):
            if rule_fg is not None:
                self._set_brush(rule_fg, alpha)
            native.rt_draw_line(
                self._render_target,
                native.D2D1_POINT_2F(origin_x, ly),
                native.D2D1_POINT_2F(origin_x + width, ly),
                self._brush,
            )
            if rule_fg is not None:
                self._set_brush(fg, alpha)

    def _render_box(self, x: int, y: int, w: int, h: int, style: Style, hints: dict[str, Any]) -> None:
        rect = self._unit_rect(x, y, w, h)
        if hints.get("fill"):
            self._set_brush(style.bg or _DEFAULT_BG)
            native.rt_fill_rectangle(self._render_target, rect, self._brush)
        # Inset by half the line width so the 1px stroke lands on the pixel grid.
        inset = native.D2D1_RECT_F(rect.left + 0.5, rect.top + 0.5, rect.right - 0.5, rect.bottom - 0.5)
        self._set_brush(style.fg or _DEFAULT_FG)
        native.rt_draw_rectangle(self._render_target, inset, self._brush, 1.0)

    def _render_fill(self, x: float, y: float, w: float, h: float, style: Style,
                     opacity: float | None = None) -> None:
        # UI surface fills composite at the surface opacity so a background shows
        # through; a reveal-exempt (opaque overlay) group stays opaque. Text,
        # strokes and framed boxes are unaffected, so the UI stays legible. See
        # MacOSBackend._render_fill / _ui_fill_alpha.
        alpha = self._ui_fill_alpha()
        if opacity is not None:
            alpha = max(alpha, min(1.0, opacity))  # a mark keeps its own floor
        self._set_brush(style.bg or _DEFAULT_BG, alpha)
        native.rt_fill_rectangle(self._render_target, self._unit_rect(x, y, w, h), self._brush)

    def _ui_fill_alpha(self) -> float:
        """Opacity for UI *surface* fills: the surface opacity (set_surface_opacity),
        or 1.0 inside a reveal-exempt overlay group so it occludes the base instead
        of dissolving it into view (mirrors MacOSBackend._ui_fill_alpha)."""
        if self._reveal_exempt_depth > 0:
            return 1.0
        return self._surface_opacity

    # --- background rendering (drawn under the display list) ------------------

    def _render_background(self, now: float, shader_tex: Any) -> None:
        """Draw the active background into the frame, under the display list, so
        every widget paints over it. Dispatch on the kind; the backdrop clear in
        _render already painted, so each kind only adds its own content."""
        bg = self._background
        if isinstance(bg, Wallpaper):
            self._render_wallpaper(bg)
        elif isinstance(bg, _SCENES):
            self._render_shader_backdrop(shader_tex)

    def _render_wallpaper(self, bg: Any) -> None:
        """Draw the wallpaper image under the display list, scaled into the live
        client area per its ``fit``. The decoded bitmap is cached by path (via
        _get_image); a path that fails to load draws nothing (the backdrop clear
        already painted), so a bad path degrades gracefully."""
        cached = self._get_image(os.path.expanduser(bg.image))
        if cached is None:
            return
        bitmap, iw, ih = cached
        cw, ch = self._client_size_px()
        dx, dy, dw, dh = _wallpaper_dest(float(cw), float(ch), float(iw), float(ih), bg.fit)
        dest = native.D2D1_RECT_F(dx, dy, dx + dw, dy + dh)
        native.rt_draw_bitmap(self._render_target, bitmap, dest, bg.opacity, None)

    def _render_shader_texture(self, now: float) -> Any:
        """Render the shader background for this frame at the fraction of its
        scale measured for this machine (_render_scale): the texture and the
        targets keep the scene's own scale, and the frame draws into their
        top-left part, so the fraction changes without steps or rebuilds.
        Returns the texture (None: the bare backdrop); self._bg_opacity is how
        much of it to show and the D3D object's ``drawn`` the part to show."""
        return self._render_scene_texture(now, self._d3d_shader, self._background,
                                          self._bg_scale, self._bg_motion, "_bg", "background")

    def _render_foreground_texture(self, now: float) -> Any:
        """The foreground's frame (as the background's), into its own texture
        cleared to transparent; self._fg_opacity is how much of it to show."""
        return self._render_scene_texture(now, self._fg_d3d, self._foreground,
                                          self._fg_scale, self._fg_motion, "_fg", "foreground")

    def _render_scene_texture(self, now: float, d3d: Any, scene: Any, cal: Any,
                              motion: Any, slot: str, what: str) -> Any:
        """One scene's frame: measure it when it or the settled size is new, and
        render it at the fraction measured. ``slot`` names its size and opacity
        attributes (``_bg`` / ``_fg``)."""
        cw, ch = self._client_size_px()
        base = scene.render_scale(self._dpi_scale)
        size = (cw, ch, self._dpi_scale)
        if size != getattr(self, slot + "_size_seen"):
            setattr(self, slot + "_size_seen", size)
            setattr(self, slot + "_size_since", now)
        if now - getattr(self, slot + "_size_since") >= _BG_SCALE_SETTLE and d3d.settled:
            # A new scene fades in as it is measured; a new size keeps showing.
            cal.begin((id(scene), size), fade_in=cal.pending or cal.key[0] != id(scene), now=now,
                      adaptive=getattr(scene, "adaptive_scale", True))
        setattr(self, slot + "_opacity", cal.opacity(now))
        if cal.pending:
            return None                    # not measurable yet: nothing of it
        fraction = cal.fraction(now)
        w, h = max(1, int(cw * base)), max(1, int(ch * base))
        args = (w, h, motion.clock, _smoothstep(motion.fade))
        kwargs = dict(seed=motion.seeds.seed, seed_prev=motion.seeds.prev,
                      seed_mix=motion.seeds.mix, pixel_scale=self._dpi_scale * base * fraction,
                      fraction=fraction)
        rate = float(getattr(scene, "frame_rate", 0.0) or 0.0) or 60.0
        if not cal.measuring:
            return d3d.render_to_texture(*args, **kwargs)
        decided = False
        if d3d.gpu_times is not False:
            # GPU times read back frames later: nothing waits for the GPU.
            tex = d3d.gpu_timed_render(*args, tag=fraction, **kwargs)
            times = d3d.take_gpu_times()
            if d3d.gpu_times is False:
                # This device gives none (a VMware guest): measure again,
                # timing each frame to the GPU's end instead.
                cal.restart()
            else:
                for f, ms in times:
                    decided = cal.record(ms, rate, now, fraction=f) or decided
                if not times:
                    decided = cal.record(None, rate, now)
        else:
            # Timed to the GPU's end, waiting for it - on the render thread
            # where there is one, else on this one (a build with the GIL).
            tex, ms = d3d.timed_render(*args, **kwargs)
            decided = cal.record(ms, rate, now)
        if decided:
            a, b = cal.model or (0.0, 0.0)
            _logger.debug("%s scale %.2f of %.2f (%.1f + %.1f f^2 ms a frame, %.1f ms allowed)",
                         what, cal.factor, base, a, b, cal.allowed)
        return tex

    def _render_shader_backdrop(self, shader_tex: Any) -> None:
        """Composite the shader's rendered texture as the frame's backdrop. The
        texture was rendered on the shared D3D device in _render (before the D2D
        frame opened); here it is wrapped as a D2D bitmap and stretched over the
        whole client area (the shader may render below native resolution per its
        ``resolution_scale`` — D2D's linear filter upscales it)."""
        if shader_tex is None:
            return
        bitmap = native.dc_wrap_texture_as_bitmap(self._render_target, shader_tex.addr)
        if bitmap is None:
            return
        try:
            cw, ch = self._client_size_px()
            dest = native.D2D1_RECT_F(0.0, 0.0, float(cw), float(ch))
            # Only the part the frame drew (render_to_texture's fraction),
            # stretched; below 1 while a new background fades in (_render_scale).
            dw, dh = self._d3d_shader.drawn
            # Half a pixel in from the far edges: the linear filter would blend
            # in the texel past them, which this frame did not draw.
            source = (native.D2D1_RECT_F(0.0, 0.0, max(0.5, dw - 0.5), max(0.5, dh - 0.5))
                      if dw > 0 and dh > 0 else None)
            native.rt_draw_bitmap(self._render_target, bitmap, dest, self._bg_opacity, source)
        finally:
            bitmap.release()

    # --- the foreground: a scene over everything ---------------------------------

    def _render_foreground_layer(self) -> None:
        """Composite this frame's foreground texture over what is drawn so far,
        premultiplied, only the part the frame drew, stretched over the window."""
        tex = self._fg_tex
        if tex is None or self._fg_d3d is None:
            return
        bitmap = native.dc_wrap_texture_as_bitmap(self._render_target, tex.addr, premultiplied=True)
        if bitmap is None:
            return
        try:
            cw, ch = self._client_size_px()
            dest = native.D2D1_RECT_F(0.0, 0.0, float(cw), float(ch))
            dw, dh = self._fg_d3d.drawn
            source = (native.D2D1_RECT_F(0.0, 0.0, max(0.5, dw - 0.5), max(0.5, dh - 0.5))
                      if dw > 0 and dh > 0 else None)
            native.rt_draw_bitmap(self._render_target, bitmap, dest, self._fg_opacity, source)
        finally:
            bitmap.release()

    @_holds_render_lock
    def set_foreground(self, scene: Any | None) -> None:
        """See ``Backend.set_foreground``."""
        scene = scene if isinstance(scene, _SCENES) and not scene.is_noop else None
        scene = _shader_graph.as_scene(scene, "hlsl")
        self._foreground = scene
        if scene is not None:
            self._fg_motion.scene_set()
            self._fg_scale.reset()
        self._sync_foreground_renderer()
        self._ensure_foreground_ticker()
        if self._hwnd:
            native.user32.InvalidateRect(self._hwnd, None, False)

    @_holds_render_lock
    def set_scene_params(self, layer: str, transition: "float | None" = None,
                         **values: Any) -> None:
        """See ``Backend.set_scene_params``: the running graph scene's
        parameters change, and a parked scene wakes until they settle."""
        if layer not in ("background", "foreground"):
            raise ValueError(f"layer is background or foreground, not {layer!r}")
        bg = layer == "background"
        scene = self._background if bg else self._foreground
        if not isinstance(scene, Scene):
            return
        if scene.graph is None:
            raise ValueError(f"the {layer} scene is a draw, which has no parameters")
        renderer = self._d3d_shader if bg else self._fg_d3d
        state = getattr(renderer, "params", None)
        if state is None:
            return
        state.set(values, transition)
        if self.reduced_motion:
            state.jump()
        if bg:
            self._ensure_background_ticker()
        else:
            self._ensure_foreground_ticker()
        if self._hwnd:
            native.user32.InvalidateRect(self._hwnd, None, False)

    @_holds_render_lock
    def set_scene_budget(self, background: float = 0.25, foreground: float = 0.25) -> None:
        """See ``Backend.set_scene_budget``."""
        self._bg_scale.set_budget(background)
        self._fg_scale.set_budget(foreground)

    def _sync_foreground_renderer(self) -> None:
        """Make (or drop) the foreground's renderer on the backend's D3D device,
        cleared to transparent; compiled off this thread, as the background's."""
        scene = self._foreground
        if scene is None:
            if self._fg_d3d is not None:
                self._fg_d3d.close()
                self._fg_d3d = None
            return
        if not HAVE_D3D_SHADER or self._d3d_device is None:
            return
        kind = _renderer_kind(scene)
        if self._fg_d3d is not None and not isinstance(self._fg_d3d, kind):
            self._fg_d3d.close()
            self._fg_d3d = None
        if self._fg_d3d is None:
            self._fg_d3d = kind(self._d3d_device.addr)
            if not self._fg_d3d.available:
                self._fg_d3d = None
                return
            self._fg_d3d.transparent = True
            self._fg_d3d.on_ready = self._on_shader_ready
        if not self._fg_d3d.set_shader(scene, wait=False):
            sys.stderr.write(f"[puikit] foreground shader failed to compile: {self._fg_d3d.error}\n")

    def _ensure_foreground_ticker(self) -> None:
        if self._fg_motion.running or self._foreground is None:
            return
        self._fg_motion.arm(time.monotonic())
        self.request_animation_ticks(self._foreground_tick)

    def _foreground_tick(self) -> bool:
        """Ease and advance the foreground's motion (the frame the tick asks for
        renders it), and park once settled - as _background_tick."""
        scene = self._foreground
        if scene is None:
            self._fg_motion.running = False
            return False
        now = time.monotonic()
        motion = self._fg_motion
        fade_target = motion.step(now, scene, self._bg_user_active(now), self.reduced_motion,
                                  _BG_RAMP_UP, _BG_RAMP_DOWN)
        if motion.settled(fade_target) and _params_settled(self._fg_d3d):
            motion.park()
            if self._hwnd:
                native.user32.InvalidateRect(self._hwnd, None, False)
            return False
        return True

    def _render_round_rect(
        self, x: float, y: float, w: float, h: float, radius: float | None, style: Style, hints: dict[str, Any]
    ) -> None:
        # `hints["corners"]` (per-corner rounding) is not honored — D2D's
        # built-in rounded rect is uniform-radius only; see CLAUDE.md.
        rect = self._unit_rect(x, y, w, h)
        rw, rh = rect.right - rect.left, rect.bottom - rect.top
        r = radius if radius is not None else min(rw, rh) / 2.0
        r = max(0.0, min(r, rw / 2.0, rh / 2.0))
        if hints.get("fill") and style.bg is not None:
            self._set_brush(style.bg)
            native.rt_fill_rounded_rectangle(self._render_target, native.D2D1_ROUNDED_RECT(rect, r, r), self._brush)
        if style.fg is not None:
            line = float(hints.get("line_width", 1.0))
            inset = native.D2D1_RECT_F(
                rect.left + line / 2.0, rect.top + line / 2.0, rect.right - line / 2.0, rect.bottom - line / 2.0
            )
            ir = max(0.0, min(r, (inset.right - inset.left) / 2.0, (inset.bottom - inset.top) / 2.0))
            self._set_brush(style.fg)
            native.rt_draw_rounded_rectangle(self._render_target, native.D2D1_ROUNDED_RECT(inset, ir, ir), self._brush, line)

    def _render_check(self, x: float, y: float, w: float, h: float, style: Style) -> None:
        rect = self._unit_rect(x, y, w, h)
        ox, oy = rect.left, rect.top
        pw, ph = rect.right - rect.left, rect.bottom - rect.top
        line_width = max(1.4, ph * 0.13)
        self._set_brush(style.fg or _DEFAULT_FG)
        p0 = native.D2D1_POINT_2F(ox + pw * 0.24, oy + ph * 0.52)
        p1 = native.D2D1_POINT_2F(ox + pw * 0.42, oy + ph * 0.70)
        p2 = native.D2D1_POINT_2F(ox + pw * 0.78, oy + ph * 0.30)
        native.rt_draw_line(self._render_target, p0, p1, self._brush, line_width)
        native.rt_draw_line(self._render_target, p1, p2, self._brush, line_width)

    def _render_chevron(
        self, x: float, y: float, w: float, h: float, expanded: bool, style: Style
    ) -> None:
        rect = self._unit_rect(x, y, w, h)
        cx = (rect.left + rect.right) / 2.0
        cy = (rect.top + rect.bottom) / 2.0
        # Both arms run at 45° from the apex (equal x/y reach), so the two arms
        # meet at exactly 90°. `k` is the short half-extent, sized to fill the box
        # (capped by the smaller of width/height); the mark keeps the same size
        # when it rotates open, pivoting about the center. y increases downward.
        k = min(rect.right - rect.left, rect.bottom - rect.top) * 0.24
        line_width = max(1.4, k * 0.5)
        self._set_brush(style.fg or _DEFAULT_FG)
        if expanded:   # ⌄ apex at bottom-center, arms up-left / up-right
            p0 = native.D2D1_POINT_2F(cx - 2 * k, cy - k)
            p1 = native.D2D1_POINT_2F(cx,         cy + k)
            p2 = native.D2D1_POINT_2F(cx + 2 * k, cy - k)
        else:          # › apex at right-center, arms up-left / down-left
            p0 = native.D2D1_POINT_2F(cx - k, cy - 2 * k)
            p1 = native.D2D1_POINT_2F(cx + k, cy)
            p2 = native.D2D1_POINT_2F(cx - k, cy + 2 * k)
        native.rt_draw_line(self._render_target, p0, p1, self._brush, line_width)
        native.rt_draw_line(self._render_target, p1, p2, self._brush, line_width)

    def _render_polyline(self, x: float, y: float, points: Any, style: Style,
                         width: float) -> None:
        # A segment at a time, as the check and the chevron: the joints are
        # not rounded, which does not show at the widths a graph is drawn in.
        bw, bh = self._base_w, self._base_h
        self._set_brush(style.fg or _DEFAULT_FG)
        last = native.D2D1_POINT_2F((x + points[0]) * bw, (y + points[1]) * bh)
        for i in range(2, len(points), 2):
            point = native.D2D1_POINT_2F((x + points[i]) * bw, (y + points[i + 1]) * bh)
            native.rt_draw_line(self._render_target, last, point, self._brush, width)
            last = point

    def _render_dim(self, x: int, y: int, w: int, h: int) -> None:
        self._set_brush((0, 0, 0), 0.45)
        native.rt_fill_rectangle(self._render_target, self._unit_rect(x, y, w, h), self._brush)

    def _shadow_key(self, x: int, y: int, w: int, h: int, radius, corners, bg) -> tuple:
        """Identity of a shadow caster — everything its recorded silhouette
        depends on. ``bg`` is excluded: it colors the re-fill drawn *after* the
        blur, not the caster."""
        return (x, y, w, h, radius)

    def _prepare_shadows(self, front: list | None = None) -> None:
        """Record each shadow's caster silhouette into a command list, ready for
        :meth:`_render_shadow` to blur without touching the device context.

        Called once per frame *before* any BeginDraw, for the same reason
        _acquire_ui_cache draws the UI bitmap there: retargeting the device context is illegal
        inside an open draw batch. The shadow path used to split the frame's batch
        instead — EndDraw, retarget, record, retarget back, BeginDraw — which held
        as long as a shadow was drawn at rest, and broke the moment one was drawn
        inside a *transition*: a fading group has an unbalanced rt_push_layer open
        (see _begin_group_render), so the interposed EndDraw put the context into
        an error state. The backend then read that as device loss and rebuilt the
        whole D3D device — ~280ms, on the first frame of every modal that opens
        with a shadow, which is exactly the frame the user is waiting on.

        The caster is recorded in *untransformed* space and the blurred output is
        drawn under whatever transform is live, so a shadow now scales with the box
        during a scale transition instead of having the transform applied twice.

        Casters are cached by geometry across frames and rebuilt only as the
        display list changes; one the list no longer draws is dropped here.
        """
        if self._render_target is None:
            return
        if front is None:
            front = self._front
        needed = {self._shadow_key(*cmd[1:]) for cmd in front if cmd[0] == "shadow"}
        for key in [k for k in self._shadow_casters if k not in needed]:
            self._shadow_casters.pop(key).release()
        for key in needed:
            if key not in self._shadow_casters:
                self._shadow_casters[key] = self._record_shadow_caster(*key)

    def _record_shadow_caster(self, x: int, y: int, w: int, h: int, radius: float | None):
        """The caster silhouette (shifted down by _SHADOW_Y_OFFSET, in the
        shadow's own color/alpha) as a closed command list. No batch may be open."""
        rt = self._render_target
        rect = self._unit_rect(x, y, w, h)
        shadow_rect = native.D2D1_RECT_F(
            rect.left, rect.top + _SHADOW_Y_OFFSET, rect.right, rect.bottom + _SHADOW_Y_OFFSET)
        cmd_list = native.dc_create_command_list(rt)
        native.dc_set_target(rt, cmd_list)
        native.rt_begin_draw(rt)
        # Recorded in untransformed space; the group's transform is applied once,
        # when the blurred output is drawn.
        native.rt_set_transform(rt, native.D2D1_MATRIX_3X2_F.identity())
        self._set_brush((0, 0, 0), _SHADOW_ALPHA)
        if radius:
            r = max(0.0, min(radius, (shadow_rect.right - shadow_rect.left) / 2.0,
                             (shadow_rect.bottom - shadow_rect.top) / 2.0))
            native.rt_fill_rounded_rectangle(rt, native.D2D1_ROUNDED_RECT(shadow_rect, r, r), self._brush)
        else:
            native.rt_fill_rectangle(rt, shadow_rect, self._brush)
        native.rt_end_draw(rt)
        native.command_list_close(cmd_list)
        native.dc_set_target(rt, self._target_bitmap)
        return cmd_list

    def _render_shadow(
        self, x: int, y: int, w: int, h: int, radius: float | None = None,
        corners: tuple[str, ...] | None = None, bg: tuple[int, ...] | None = None,
    ) -> None:
        # A real blurred drop shadow via ID2D1Effect (Gaussian Blur), not the old
        # concentric-hard-rect approximation. The caster was recorded before the
        # frame opened (see _prepare_shadows); all that happens inside the batch is
        # blurring it and drawing the result, so the frame's layer/transform stack
        # is left exactly as it was found. `corners` (a rounded panel's subset of
        # rounded corners) is not honored; the shadow always uses a uniform radius.
        rt = self._render_target
        rect = self._unit_rect(x, y, w, h)
        cmd_list = self._shadow_casters.get(self._shadow_key(x, y, w, h, radius, corners, bg))
        if cmd_list is not None:
            native.effect_set_input(self._shadow_effect, 0, cmd_list)
            output_image = native.effect_get_output(self._shadow_effect)
            native.dc_draw_image(rt, output_image)
            output_image.release()
        # Re-fill the layer's own silhouette with its surface color so the shadow
        # only shows around its edges, not through translucent content. Use the
        # layer's ``bg`` (not the window-dark default) so a sub-unit sliver left
        # exposed by whole-unit content does not read as a hard dark fringe.
        self._set_brush(bg if bg is not None else _DEFAULT_BG)
        if radius:
            r = max(0.0, min(radius, (rect.right - rect.left) / 2.0, (rect.bottom - rect.top) / 2.0))
            native.rt_fill_rounded_rectangle(rt, native.D2D1_ROUNDED_RECT(rect, r, r), self._brush)
        else:
            native.rt_fill_rectangle(rt, rect, self._brush)

    def _render_scrollbar(self, x: int, y: int, h: int, pos: float, ratio: float,
                          style: Style, orientation: str = "vertical") -> None:
        if orientation == "horizontal":
            # Match the vertical bar's px thickness (one base-unit *width*); a full
            # base-unit row would be base_h tall — too thick. Centered in the row.
            thick = self._base_w
            top = y * self._base_h + (self._base_h - thick) / 2.0
            left = x * self._base_w
            track_w = h * self._base_w
            self._set_brush(style.bg or (60, 60, 60))
            native.rt_fill_rectangle(
                self._render_target, native.D2D1_RECT_F(left, top, left + track_w, top + thick), self._brush)
            thumb_w = max(2.0, track_w * ratio)
            thumb_x = left + (track_w - thumb_w) * pos
            self._set_brush(style.fg or (150, 150, 150))
            native.rt_fill_rectangle(
                self._render_target, native.D2D1_RECT_F(thumb_x, top, thumb_x + thumb_w, top + thick), self._brush)
            return
        track = self._unit_rect(x, y, 1, h)
        self._set_brush(style.bg or (60, 60, 60))
        native.rt_fill_rectangle(self._render_target, track, self._brush)
        # Pixel-level thumb: exact device-pixel size/position (not snapped to
        # whole base units), so the scroll position is exact.
        track_h = track.bottom - track.top
        thumb_h = max(2.0, track_h * ratio)
        thumb_y = track.top + (track_h - thumb_h) * pos
        self._set_brush(style.fg or (150, 150, 150))
        native.rt_fill_rectangle(
            self._render_target, native.D2D1_RECT_F(track.left, thumb_y, track.right, thumb_y + thumb_h), self._brush
        )

    def _factory(self) -> Any:
        """The WIC factory, created on first use. Nothing but images needs it,
        so a session that shows none never pays for it."""
        if self._wic_factory is None:
            self._wic_factory = native.create_wic_factory()
        return self._wic_factory

    def _get_image(self, source: Any, x: int = 0, y: int = 0,
                   hints: dict[str, Any] | None = None) -> Any:
        """The cached :class:`~puikit.backends._image_loader.Decoded` for
        ``source`` — ``image`` is ``(ID2D1Bitmap, width, height)`` of the bitmap,
        ``size`` the source's own upright size — or ``None`` when it cannot be
        decoded *or is still being decoded* (xefm#732). A failed decode is
        cached as ``None`` too, so a missing or corrupt source is retried at
        most once rather than every frame.

        A :class:`~puikit.image.RasterImage` skips WIC entirely: its pixels are
        already decoded, and the half of this path that turns a buffer into an
        ID2D1Bitmap is the same either way (see
        ``native.rt_create_bitmap_from_raster``).

        A file is never read on this thread. The worker reads, decodes, scales
        to what the draw at ``x, y`` with ``hints`` shows, and premultiplies;
        this thread only copies the result into an ID2D1Bitmap. The frame waits
        for it out of a small allowance, enough for a small picture; otherwise
        nothing is drawn for it until it arrives and the window repaints."""
        key = source_key(source)
        cached = self._image_cache.get(key)
        if cached is not MISS:
            return cached
        if is_raster(source):
            entry = None
            bitmap = native.rt_create_bitmap_from_raster(self._render_target, source)
            if bitmap is not None:
                w, h = source.width, source.height
                entry = _loader.Decoded((bitmap, w, h), nbytes=w * h * 4, size=(w, h))
            self._image_cache.put(key, entry, 0 if entry is None else entry.nbytes,
                                  owner=source)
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
        side to decode it at, called on the worker once the size is known. It
        fills the box ``hints`` give, or is 0 (full size) when they give none,
        since the box then follows the image's own size. Pure geometry over
        values taken here, so it is safe on the worker."""
        if "w" not in hints or "h" not in hints:
            return 0
        target = self._unit_rect(x, y, hints["w"], hints["h"])
        fit, src = hints.get("fit", "fill"), hints.get("src")

        def side(iw: int, ih: int) -> int:
            dest, source_rect = self._fit_image_rects(fit, target, iw, ih, src)
            return self._needed_side(dest, source_rect, iw, ih)
        return side

    @staticmethod
    def _needed_side(dest: Any, source_rect: Any, iw: float, ih: float) -> int:
        """Pixels the image's long side needs for ``source_rect`` of it (None:
        all of it) to fill ``dest``. The render target is in device pixels, so
        there is no backing scale to apply here."""
        if source_rect is None:
            sw, sh = iw, ih
        else:
            sw = source_rect.right - source_rect.left
            sh = source_rect.bottom - source_rect.top
        return _loader.needed_side(dest.right - dest.left, dest.bottom - dest.top,
                                   sw, sh, iw, ih, 1.0)

    def _request_image(self, source: Any, side: Any) -> None:
        """Queue a decode of ``source`` at ``side`` pixels on its long side,
        unless one for it is already under way."""
        key = source_key(source)
        if key in self._image_jobs:
            return
        self._image_jobs.add(key)
        if self._image_loader is None:
            self._image_loader = _loader.ImageLoader(
                self._image_decoded, self._post_image_result, _decode_image_file)
        self._image_loader.submit(key, source, side)

    def _post_image_result(self, fn: Callable[..., None], *args: Any) -> None:
        self.call_on_main_thread(lambda: fn(*args))

    @_holds_render_lock
    def _image_decoded(self, key: Any, result: Any) -> None:
        """A worker's result, on the UI thread: copy it into an ID2D1Bitmap,
        cache it and repaint. Without a render target (lost, or not yet made)
        nothing is cached, and the next draw that wants it asks again."""
        self._image_jobs.discard(key)
        if result is _loader.DROPPED:
            return
        if result is None:
            self._image_cache.put(key, None, 0)
        else:
            if self._render_target is None:
                return
            data, w, h, full_w, full_h, *vector = result
            # A vector (an SVG) has no resolution of its own: a zoom or a high
            # DPI may ask for more pixels than its CSS size, up to resvg's limit.
            full = _resvg.MAX_SIDE if vector and vector[0] else max(full_w, full_h)
            bitmap = native.rt_create_bitmap_from_premultiplied(
                self._render_target, data, w, h)
            entry = None
            if bitmap is not None:
                entry = _loader.Decoded((bitmap, w, h), pixels=max(w, h),
                                        full=full, nbytes=w * h * 4,
                                        size=(full_w, full_h))
            self._image_cache.put(key, entry, 0 if entry is None else entry.nbytes)
        if self._image_wait_deadline is not None:
            return   # delivered to the frame being drawn, which draws it
        # The main window's UI bitmap drew the picture as missing;
        # every window repaints, since which of them shows it is in their lists.
        self._invalidate_ui_cache()
        for hwnd in [self._hwnd] + [h.hwnd for h in self._secondary_windows]:
            if hwnd:
                native.user32.InvalidateRect(hwnd, None, False)

    def _wake_image_cache(self) -> None:
        # Not call_on_main_thread: this can run inside a collection on any
        # thread, including one already holding that method's lock.
        if self._hwnd:
            native.user32.PostMessageW(self._hwnd, _WM_CALL_ON_MAIN_THREAD, 0, 0)

    def image_size(self, source: Any) -> tuple[int, int] | None:
        """The image's pixel size, read through WIC.

        The base class parses the file header itself and knows four formats; WIC
        knows whatever decoders this machine has installed, which is the set this
        backend can actually draw. Keeping the two answers together matters
        because an application reads "no size" as "I cannot show this": with the
        header parse alone a WebP or a HEIC the machine can display perfectly
        well would be reported unknown."""
        if is_raster(source):
            return source.size
        if _resvg.is_svg(source):
            return _resvg.size(source)
        try:
            size = native.wic_image_size(self._factory(), str(source))
        except Exception:
            size = None
        return size if size is not None else super().image_size(source)

    def image_formats(self) -> frozenset[str]:
        """The extensions the installed WIC decoders read.

        Enumerated, not listed: on Windows the codec set is something the user
        installs. HEIF, AVIF and camera RAW all arrive as Microsoft Store
        extensions, so the same build of this backend genuinely answers
        differently on two machines — and an application choosing between
        handing over a path and decoding the file itself needs *this* machine's
        answer."""
        if self._formats_cache is None:
            try:
                self._formats_cache = native.wic_decoder_extensions(self._factory())
            except Exception:
                self._formats_cache = frozenset()
            if _resvg.available():
                self._formats_cache |= _resvg.SUFFIXES
        return self._formats_cache

    def _render_image(self, x: int, y: int, source: Any, hints: dict[str, Any]) -> None:
        entry = self._get_image(source, x, y, hints)
        if entry is None:
            return   # not decodable, or still decoding on the worker
        (bitmap, bw, bh), (iw, ih) = entry.image, entry.size
        w_units = hints.get("w", max(1, round(iw / self._base_w)))
        h_units = hints.get("h", max(1, round(ih / self._base_h)))
        target = self._unit_rect(x, y, w_units, h_units)
        dest, source_rect = self._fit_image_rects(
            hints.get("fit", "fill"), target, iw, ih, hints.get("src")
        )
        if entry.full:
            # A zoom that needs more pixels than the bitmap has, or a zoom-out
            # that needs far fewer, asks the worker for another size; this one
            # is drawn until it arrives.
            need = self._needed_side(dest, source_rect, iw, ih)
            if _loader.wants_redecode(entry, need):
                self._request_image(source, need)
        if source_rect is not None and (bw, bh) != (iw, ih):
            # The fit worked in the source's own pixels; the bitmap holds fewer.
            sx, sy = bw / iw, bh / ih
            source_rect = native.D2D1_RECT_F(
                source_rect.left * sx, source_rect.top * sy,
                source_rect.right * sx, source_rect.bottom * sy)
        opacity = float(hints.get("alpha", 1.0))
        native.rt_draw_bitmap(self._render_target, bitmap, dest, opacity, source_rect)

    def _fit_image_rects(
        self, fit: str, target: Any, iw: int, ih: int, src=None
    ) -> tuple[Any, Any | None]:
        """Destination and source rects for an object-fit, mirroring
        MacOSBackend._fit_rects: CONTAIN letterboxes the destination (source
        is the whole image — None, D2D's "use it all" convention); COVER
        crops the source to the target's aspect; FILL stretches the whole
        image across the whole target (the source crop puikit.image computes
        for the aspect-locked fits is already baked into ``target``, so they
        draw the same as FILL here).

        An explicit ``src`` crop — normalized ``(x, y, w, h)`` fractions, from
        the ``src`` hint (see ``puikit.image.zoom_window``) — replaces the source
        the fit would derive, so a pan/zoom viewer can roam a magnified image
        without re-encoding it. The fractions are scaled by the image's pixel
        size here; unlike Cocoa, D2D's source rect is already top-left origin
        pixels, so the crop maps across unflipped."""
        from ..image import CONTAIN, COVER, contain_box, cover_source

        tw, th = target.right - target.left, target.bottom - target.top
        source = None
        if src is not None:
            fx, fy, fw, fh = src
            source = native.D2D1_RECT_F(
                fx * iw, fy * ih, (fx + fw) * iw, (fy + fh) * ih
            )
        if fit == CONTAIN:
            ox, oy, bw, bh = contain_box(tw, th, iw, ih)
            dest = native.D2D1_RECT_F(target.left + ox, target.top + oy, target.left + ox + bw, target.top + oy + bh)
            return dest, source
        if fit == COVER:
            if source is not None:
                return target, source
            sx, sy, sw, sh = cover_source(iw, ih, tw, th)
            return target, native.D2D1_RECT_F(sx, sy, sx + sw, sy + sh)
        return target, source  # FILL

    # --- animation rendering (transform/opacity per group) ---------------------

    def _begin_group_render(self, key: int, rect: Any, now: float) -> tuple:
        """Set up the group's transition effect (fade alpha or a transform).
        Returns state for _end_group_render. Transform nesting is shallow in
        practice (one animated widget at a time), so a nested group simply
        overrides its parent's transform for its own extent rather than
        composing matrices — adequate for the fade/slide/scale/highlight
        transitions this drives, see CLAUDE.md for the macOS equivalent."""
        animation = self._animations.get(key)
        self._transform_stack.append(self._transform_stack[-1])
        if animation is None:
            return (None, rect, None)
        eased = animation.eased(now)
        if animation.hints.get("out") and animation.kind in ("fade", "scale"):
            # Played backwards: from rest to the transition's from-state (a layer
            # fading away, the base zooming up as it fades) - see Panel.animate.
            # Matches the macOS backend.
            eased = 1.0 - eased
        if animation.kind == "fade":
            # Offscreen compositing (the Direct2D analog of macOS's
            # CGContextBeginTransparencyLayer + CGContextSetAlpha): render the
            # whole group into an implicit offscreen layer and composite it back
            # at the group opacity `eased` *once*, on PopLayer. This resolves
            # overlapping/translucent content (panel fill under text, drop
            # shadow) before opacity is applied, so nothing double-attenuates —
            # unlike folding `eased` into every brush. Images inside the group
            # fade for free too, since they draw into the layer. See
            # docs/animation.md.
            params = native.D2D1_LAYER_PARAMETERS(
                # Bound the layer to the widget rect (in the current, untransformed
                # space — fade sets no transform) rather than InfiniteRect, which
                # would force a full-target intermediate allocation.
                contentBounds=(
                    self._unit_rect(rect.x, rect.y, rect.w, rect.h)
                    if rect is not None else native.infinite_rect()
                ),
                geometricMask=None,
                maskAntialiasMode=native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE,
                maskTransform=native.D2D1_MATRIX_3X2_F.identity(),
                opacity=eased,
                opacityBrush=None,
                layerOptions=native.D2D1_LAYER_OPTIONS_NONE,
            )
            native.rt_push_layer(self._render_target, params, None)  # NULL layer: DC-managed
            return (animation, rect, "layer")
        if animation.kind == "slide" and rect is not None:
            # Position: linear (constant velocity), matching the Panel's geometry
            # transitions, so a slide reads the same on GUI and TUI. Slide in
            # decays the offset to zero (1 - p); slide out ("out") grows it from
            # zero (a drawer sliding back off its edge to close).
            lin = animation.progress(now)
            slide_p = lin if animation.hints.get("out") else (1.0 - lin)
            dx = animation.hints.get("from_dx", 0.0) * self._base_w * slide_p
            dy = animation.hints.get("from_dy", 2.0) * self._base_h * slide_p
            m = native.D2D1_MATRIX_3X2_F.translation(dx, dy)
            self._transform_stack[-1] = m
            native.rt_set_transform(self._render_target, m)
            return (animation, rect, "transform")
        if animation.kind == "scale" and rect is not None:
            from_scale = animation.hints.get("from_scale", 0.7)
            scale = from_scale + (1.0 - from_scale) * eased
            cx = (rect.x + rect.w / 2.0) * self._base_w
            cy = (rect.y + rect.h / 2.0) * self._base_h
            # A scale may opt into fading in as it grows ("fade": True) — the
            # "materialize" look a modal wants. It needs the same offscreen layer
            # a plain fade does, for the same reason (composite the group once at
            # the group opacity, rather than double-blending overlapping fills).
            # Matches the macOS backend's scale branch; the two must stay in step.
            fade = bool(animation.hints.get("fade", False))
            if fade:
                params = native.D2D1_LAYER_PARAMETERS(
                    # Pushed BEFORE the transform, so these bounds are in
                    # untransformed space — the plain widget rect. That is the
                    # right bound for a grow-into-place scale (from_scale < 1),
                    # where the content is inset toward the center and always
                    # inside the rect. A from_scale ABOVE 1 is clipped to the
                    # rect: right for ``Panel.base`` (the window itself, zooming
                    # up as a layer arrives from behind it), but a smaller widget
                    # shrinking into place would need these bounds widened by
                    # from_scale first.
                    contentBounds=self._unit_rect(rect.x, rect.y, rect.w, rect.h),
                    geometricMask=None,
                    maskAntialiasMode=native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE,
                    maskTransform=native.D2D1_MATRIX_3X2_F.identity(),
                    opacity=eased,
                    opacityBrush=None,
                    layerOptions=native.D2D1_LAYER_OPTIONS_NONE,
                )
                native.rt_push_layer(self._render_target, params, None)
            m = native.D2D1_MATRIX_3X2_F.scale_about(scale, scale, cx, cy)
            self._transform_stack[-1] = m
            native.rt_set_transform(self._render_target, m)
            return (animation, rect, "layer+transform" if fade else "transform")
        # "highlight" draws its color overlay at group end; unknown kinds no-op.
        return (animation, rect, None)

    def _end_group_render(self, state: tuple, now: float) -> None:
        # marker ∈ {None, "transform", "layer", "layer+transform"}
        animation, rect, marker = state
        self._transform_stack.pop()
        if marker == "layer+transform":
            # A fading scale: undo in the reverse order it was set up — restore
            # the transform first, then composite the layer back at its opacity,
            # so the pop happens in the same space the push did.
            native.rt_set_transform(self._render_target, self._transform_stack[-1])
            native.rt_pop_layer(self._render_target)
        elif marker == "layer":
            # Composite the fade group's offscreen layer back at its opacity.
            native.rt_pop_layer(self._render_target)
        elif marker == "transform":
            native.rt_set_transform(self._render_target, self._transform_stack[-1])
        if animation is not None and animation.kind == "highlight" and rect is not None:
            strength = animation.hints.get("strength", 0.45)
            color = animation.hints.get("color", (229, 229, 16))
            alpha = strength * (1.0 - animation.eased(now))
            if alpha > 0:
                self._set_brush(color, alpha)
                native.rt_fill_rectangle(self._render_target, self._unit_rect(rect.x, rect.y, rect.w, rect.h), self._brush)

    # --- text input / IME (see _win32_ime.py) ---------------------------------

    # All three act on _target_hwnd(), not on the main window: a Panel bound to
    # a secondary window renders inside _window_scope(that window), and these
    # are called from that render (Panel._sync_text_input on a focus change,
    # request_text_input from a focused field's draw). Addressing self._hwnd
    # here would enable the IME on the main window while the user is typing in
    # a popup's field — the popup's own context stays detached, so composition
    # never engages there (the chooser filter box typing ASCII only).
    def begin_text_input(self) -> None:
        """A text widget took focus: re-attach that window's IME context so
        composition can engage (mirrors MacOSBackend.begin_text_input)."""
        hwnd = self._target_hwnd()
        self._text_input_active = True
        self._text_input_hwnd = hwnd
        if hwnd:
            _win32_ime.enable_ime(hwnd, self._target_himc())

    def end_text_input(self) -> None:
        """Focus left the text widget: detach the IME context again (plain
        command keys must not be swallowed into composition) and cancel any
        in-progress composition so it can't leak into the next field."""
        hwnd = self._target_hwnd()
        self._text_input_active = False
        self._text_input_hwnd = 0
        if hwnd:
            self._cancelling += 1
            try:
                _win32_ime.cancel_composition(hwnd)
            finally:
                self._cancelling -= 1
            _win32_ime.disable_ime(hwnd)

    def request_text_input(self, x: int, y: int, hints: dict[str, Any] | None = None) -> None:
        self._input_caret = (float(x), float(y))
        hwnd = self._target_hwnd()
        if self._text_input_active and hwnd:
            _win32_ime.set_composition_position(hwnd, int(x * self._base_w), int(y * self._base_h))

    # --- clipboard -----------------------------------------------------------

    def get_clipboard(self) -> str:
        return native.get_clipboard_text(self._hwnd)

    def set_clipboard(self, text: str) -> None:
        native.set_clipboard_text(self._hwnd, text)

    # --- file clipboard (capability "clipboard_files") ---------------------------

    def set_clipboard_files(self, paths: list[str], cut: bool = False) -> bool:
        return native.set_clipboard_files(self._hwnd, paths, cut)

    def get_clipboard_files(self):
        from ..clipboard import ClipboardFiles
        found = native.get_clipboard_files(self._hwnd)
        if not found:
            return None
        paths, cut = found
        return ClipboardFiles(tuple(paths), cut)

    def clipboard_change_count(self) -> int | None:
        return native.clipboard_sequence()

    def open_url(self, url: str) -> bool:
        return native.shell_open(url)

    # --- share sheet (capability "os_share") ----------------------------------

    def share_files(self, paths: list[str], anchor: Any = None) -> bool:
        """Show the Windows share sheet for ``paths`` over the window in front
        (DataTransferManager, _win32_share.py). Windows places the sheet
        itself, so ``anchor`` is not used."""
        from . import _win32_share

        return _win32_share.share([str(p) for p in paths], self._target_hwnd())

    # --- drag source (capability "os_drag_drop") ------------------------------

    def begin_file_drag(
        self,
        paths: list[str],
        event: Event | None = None,
        operations: tuple[str, ...] = ("copy",),
        on_complete: Callable[[str], None] | None = None,
    ) -> bool:
        """Begin a native OLE drag session exporting ``paths`` as real files
        (CF_HDROP, via a hand-built IDataObject — see _win32_dragdrop.py).

        Must be called synchronously from within the WM_MOUSEMOVE handling of
        an active left-button drag (the mouse button still down, as Panel's
        drag-threshold logic does): DoDragDrop blocks, pumping the window's own
        message loop internally, and returns once the button is released or
        Escape cancels it."""
        data_object = _win32_dragdrop.create_file_data_object([str(p) for p in paths])
        if data_object is None:
            return False
        # DoDragDrop manages mouse capture itself to hit-test which window is
        # under the cursor as it moves outside our own window/process. This is
        # called from the MOUSE_DRAG handler while the button is still down,
        # so our own _on_mouse_down capture (see native.user32.SetCapture
        # there) is still held — leaving it in place breaks DoDragDrop's
        # cross-window hit-testing, so drops onto foreign windows (e.g.
        # Explorer) always show the "no drop" cursor even though same-process
        # drops still work. Release it first, matching the well-known OLE
        # requirement (see Raymond Chen, "Why do I need to call ReleaseCapture
        # before starting a drag operation?").
        native.user32.ReleaseCapture()
        _win32_dragdrop.ensure_ole_initialized()
        # DoDragDrop blocks with its own message pump for the whole drag — the
        # user's gesture, so the stall detector's clock stops for it.
        with self._watchdog_paused():
            op = _win32_dragdrop.do_drag_drop(data_object, operations)
        if on_complete is not None:
            on_complete(op)
        return True

    # --- native menus --------------------------------------------------------

    def set_menu_bar(self, menu: Any, is_active: Any | None = None) -> None:
        from . import _win32_menu

        if self._menu_responder is None:
            self._menu_responder = _win32_menu.MenuResponder()
        if self._menu_bar_hmenu:
            _win32_menu.destroy_menu_recursive(self._menu_bar_hmenu)
            self._menu_bar_hmenu = 0
        if menu is None:
            native.user32.SetMenu(self._hwnd, None)
            return
        self._menu_bar_hmenu = _win32_menu.build_menu_bar(
            menu, self._menu_responder, is_active)
        native.user32.SetMenu(self._hwnd, self._menu_bar_hmenu)

    def set_tray(self, title: str | None = None, menu: Any = None,
                 tooltip: str | None = None, image: str | None = None,
                 badge: tuple[int, int, int] | None = None,
                 on_click=None, on_menu=None) -> None:
        """System tray icon (Shell_NotifyIconW). ``image`` is a path to a
        ``.ico``, loaded at the small-icon metric; without it (or when loading
        fails) the icon is the host exe's embedded icon (same as the window
        class). One named ``…Template.ico`` is a shape drawn in the taskbar's
        text colour, as a template image is on macOS. ``title`` is used as the tooltip fallback since a text glyph
        cannot be a tray icon on Windows. Left or right click opens ``menu``;
        with ``on_click``, a left click calls it and the right click opens
        ``menu``, after ``on_menu``, or calls it too when there is no menu. Passing neither ``title`` nor ``image``
        removes."""
        self._tray_on_click = on_click
        self._tray_on_menu = on_menu if on_click is not None else None
        data = native.NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(native.NOTIFYICONDATAW)
        data.hWnd = self._hwnd
        data.uID = _TRAY_ICON_ID
        if title is None and image is None:
            if self._tray_installed:
                native.shell32.Shell_NotifyIconW(native.NIM_DELETE, ctypes.byref(data))
                self._tray_installed = False
                self._tray_menu = None
            self._tray_on_click = None
            self._tray_busy = self._tray_blinking = False
            self._destroy_tray_icon()
            return
        self._tray_badge = badge
        self._tray_image = image
        shown, h_file_icon = self._tray_icon_now()
        data.uFlags = native.NIF_MESSAGE | native.NIF_ICON | native.NIF_TIP
        data.uCallbackMessage = _WM_TRAY_CALLBACK
        data.hIcon = shown
        data.szTip = (tooltip or title or "")[:127]
        native.shell32.Shell_NotifyIconW(
            native.NIM_MODIFY if self._tray_installed else native.NIM_ADD,
            ctypes.byref(data))
        # The shell copies the icon on NIM_ADD/NIM_MODIFY, so the previously
        # loaded handle (if any) can be released only now, after it stopped
        # being the displayed one.
        self._destroy_tray_icon()
        self._tray_hicon = h_file_icon
        self._tray_installed = True
        self._tray_menu = menu
        self._keep_tray_moving()

    def _tray_icon_now(self) -> tuple[int, int]:
        """The icon to show now and the handle of it that is ours to destroy
        (0 for the app's own): the image, with the badge's backing as strong
        and the busy bar's stroke as far along as this moment says."""
        image = self._tray_image
        h_file_icon = _load_icon_file(image) if image is not None else 0
        h_icon, h_icon_sm = _load_app_icons()
        base = h_file_icon or h_icon_sm or h_icon
        badge = self._tray_badge
        # "…Template" names a shape to draw in the taskbar's ink, as macOS
        # does for a status item's template image.
        template = bool(h_file_icon) and os.path.splitext(
            os.path.basename(image))[0].endswith("Template")
        if badge is None and not self._tray_busy and not template:
            return base, h_file_icon
        now = time.monotonic()
        opacity = _tray_motion.pulse_at(now) if self._tray_blinking else 1.0
        busy_at = _tray_motion.sweep_at(now) if self._tray_busy else None
        # A new icon with it drawn in, owned like a loaded file icon.
        drawn = _tray_icon(base, badge, opacity, busy_at, template)
        if not drawn:
            return base, h_file_icon
        if h_file_icon:
            native.user32.DestroyIcon.argtypes = (ctypes.c_void_p,)
            native.user32.DestroyIcon(ctypes.c_void_p(h_file_icon))
        return drawn, drawn

    def _redraw_tray_icon(self) -> None:
        """The icon alone again (NIM_MODIFY with NIF_ICON), as it is now."""
        if not self._tray_installed:
            return
        shown, owned = self._tray_icon_now()
        data = native.NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(native.NOTIFYICONDATAW)
        data.hWnd = self._hwnd
        data.uID = _TRAY_ICON_ID
        data.uFlags = native.NIF_ICON
        data.hIcon = shown
        native.shell32.Shell_NotifyIconW(native.NIM_MODIFY, ctypes.byref(data))
        # Released only now that the shell holds its copy of the new one.
        self._destroy_tray_icon()
        self._tray_hicon = owned

    def _keep_tray_moving(self) -> None:
        """Draw the icon again FPS times a second while the badge pulses or
        the bar is busy: the notification area has no animation of its own."""
        moving = self._tray_installed and (
            self._tray_busy or (self._tray_blinking and self._tray_badge is not None))
        if not moving or self._tray_moving or not self._hwnd:
            return
        self._tray_moving = True

        def tick():
            self._tray_moving = False
            if not self._tray_installed or not (
                    self._tray_busy or (self._tray_blinking and self._tray_badge is not None)):
                return
            self._redraw_tray_icon()
            self._keep_tray_moving()

        self.call_later(1 / _tray_motion.FPS, tick)

    def set_tray_blinking(self, blinking: bool) -> None:
        if bool(blinking) == self._tray_blinking:
            return
        self._tray_blinking = bool(blinking)
        self._redraw_tray_icon()
        self._keep_tray_moving()

    def set_tray_busy(self, busy: bool) -> None:
        if bool(busy) == self._tray_busy:
            return
        self._tray_busy = bool(busy)
        self._redraw_tray_icon()
        self._keep_tray_moving()

    def post_notification(self, title: str, text: str = "", on_click=None) -> bool:
        """The tray icon's info balloon (NIF_INFO), which Windows 10 and later
        show as a toast. It belongs to the icon, so with no icon there is
        nothing to post from. An empty szInfo would remove a balloon rather
        than show one, so the title stands in for missing text.

        A click arrives as the icon's callback message, naming no notification:
        only the latest one's on_click can be run."""
        if not self._tray_installed:
            return False
        self._notification_click = on_click
        data = native.NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(native.NOTIFYICONDATAW)
        data.hWnd = self._hwnd
        data.uID = _TRAY_ICON_ID
        data.uFlags = native.NIF_INFO
        data.szInfoTitle = title[:63]
        data.szInfo = (text or title or " ")[:255]
        data.dwInfoFlags = native.NIIF_INFO
        return bool(native.shell32.Shell_NotifyIconW(
            native.NIM_MODIFY, ctypes.byref(data)))

    def tray_frame_px(self):
        """Shell_NotifyIconGetRect, in virtual-screen pixels. An icon in the
        overflow area, while that is closed, has no place on any screen and
        gives None, as does a failure."""
        if not self._tray_installed:
            return None
        ident = native.NOTIFYICONIDENTIFIER()
        ident.cbSize = ctypes.sizeof(native.NOTIFYICONIDENTIFIER)
        ident.hWnd = self._hwnd
        ident.uID = _TRAY_ICON_ID
        rect = wintypes.RECT()
        if native.shell32.Shell_NotifyIconGetRect(ctypes.byref(ident), ctypes.byref(rect)) != 0:
            return None
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width <= 0 or height <= 0:
            return None
        frame = (float(rect.left), float(rect.top), float(width), float(height))
        cx, cy = frame[0] + width / 2, frame[1] + height / 2
        if not any(x <= cx < x + w and y <= cy < y + h
                   for (x, y, w, h), _ in self.screen_frames()):
            return None
        return frame

    def set_tray_image(self, image: str | None) -> None:
        """Swap the icon alone (NIM_MODIFY with NIF_ICON): the menu and the
        tooltip stay as set_tray left them. The badge and the busy bar are
        part of the icon's pixels here, so they are drawn onto the new image
        too."""
        if not self._tray_installed:
            return
        self._tray_image = image
        self._redraw_tray_icon()

    def _destroy_tray_icon(self) -> None:
        if self._tray_hicon:
            u = native.user32
            u.DestroyIcon.argtypes = (ctypes.c_void_p,)
            u.DestroyIcon(ctypes.c_void_p(self._tray_hicon))
            self._tray_hicon = 0

    def _show_main_window(self) -> None:
        if self._hwnd:
            native.user32.ShowWindow(self._hwnd, native.SW_SHOW)
            native.user32.SetForegroundWindow(self._hwnd)

    def _hide_main_window(self) -> None:
        if self._hwnd:
            # Same order as the WM_CLOSE "hide" path: capture the frame while
            # the window still has one (GetWindowRect keeps answering for a
            # hidden window, but saving now keeps the two paths identical).
            self._save_autosave_frame()
            native.user32.ShowWindow(self._hwnd, native.SW_HIDE)

    def _is_main_window_visible(self) -> bool:
        return bool(self._hwnd) and bool(native.user32.IsWindowVisible(self._hwnd))

    def _is_main_window_active(self) -> bool:
        if not self._hwnd:
            return False
        u = native.user32
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = ctypes.c_void_p
        return (u.GetForegroundWindow() or 0) == int(self._hwnd)

    def set_base_font(self, font: Font) -> None:
        self._assert_ui_thread("set_base_font")
        self._base_font = font
        if not self._hwnd:
            return  # open() derives the base unit from it
        self._rebuild_fonts()
        self._invalidate_ui_cache()
        w, h = self.size
        self._dispatch_main(Event(type=EventType.RESIZE, hints={"w": w, "h": h}))
        for handle in list(self._secondary_windows):
            if handle.on_event is not None:
                uw, uh = handle.size_units
                handle.on_event(Event(type=EventType.RESIZE,
                                      hints={"w": int(uw), "h": int(uh)}))
        native.user32.InvalidateRect(self._hwnd, None, False)

    def set_appearance(self, appearance: str | None) -> None:
        self._assert_ui_thread("set_appearance")
        self._appearance = appearance
        self._appearance_asked = True
        if self._hwnd:
            self._apply_appearance(self._hwnd)
        for handle in self._secondary_windows:
            self._apply_appearance(handle.hwnd)

    def effective_appearance(self) -> str | None:
        if self._appearance is not None:
            return self._appearance
        return "light" if _apps_use_light_theme() else "dark"

    def _apply_appearance(self, hwnd: int) -> None:
        """Bring a title bar in line with set_appearance; one the app never
        asked about stays as Windows made it."""
        if self._appearance_asked:
            native.set_title_bar_dark(hwnd, self.effective_appearance() == "dark")

    def pointer_position_px(self) -> tuple[float, float] | None:
        """The live pointer in virtual-screen pixels, which are already the
        portable top-left convention."""
        point = wintypes.POINT()
        if not native.user32.GetCursorPos(ctypes.byref(point)):
            return None
        return (float(point.x), float(point.y))

    def screen_frames(self) -> list:
        """[(frame, work_area)] per monitor, primary first, in portable
        screen coordinates - virtual-screen pixels are already top-left
        origin, the same space WindowHandle.frame_px()/move_to_px() use."""
        results = []

        def _cb(hmon, hdc, rect, lparam):
            info = native.MONITORINFO()
            info.cbSize = ctypes.sizeof(native.MONITORINFO)
            if native.user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                m, w = info.rcMonitor, info.rcWork
                entry = (((m.left, m.top, m.right - m.left, m.bottom - m.top),
                          (w.left, w.top, w.right - w.left, w.bottom - w.top)),
                         bool(info.dwFlags & native.MONITORINFOF_PRIMARY))
                results.append(entry)
            return True

        native.user32.EnumDisplayMonitors(None, None, native.MONITORENUMPROC(_cb), 0)
        results.sort(key=lambda e: not e[1])  # primary first
        return [frames for frames, _primary in results]

    # --- screen marks (capability "screen_markers") ------------------------

    def mark_screen(self, x, y, w=None, h=None, *, text="",
                    style=DEFAULT_STYLE, radius=None, fill=False,
                    line_width=1.0, max_width=None, timeout=None,
                    flash=False, above=None):
        """Draw a rectangle on the screen (Backend API).

        One layered, click-through popup per mark. WS_EX_LAYERED carries the
        per-pixel alpha, so the mark is see-through wherever it paints nothing;
        WS_EX_TRANSPARENT lets clicks, scrolls and hovers reach whatever it is
        pointing at; WS_EX_NOACTIVATE and WS_EX_TOOLWINDOW keep it out of the
        foreground and out of Alt-Tab. It is registered in no window map, so
        the shared window procedure hands its messages straight to
        DefWindowProcW — a layered window is painted by UpdateLayeredWindow
        and has no use for WM_PAINT.

        lazydocs: ignore
        """
        self._assert_ui_thread("mark_screen")
        if self._d2d_factory is None or not self._fonts:
            # The factory and the fonts arrive with open(); before that a mark
            # has nothing to draw with. Closed rather than raised: the base
            # contract is that a mark a backend cannot make costs the caller
            # nothing and needs no branch.
            return ScreenMarker()
        spec = self._mark_spec(text, style, radius, fill, line_width,
                               max_width, w)
        width, height = _screen_mark.size(spec, w, h)
        ex_style = (native.WS_EX_LAYERED | native.WS_EX_TRANSPARENT
                    | native.WS_EX_TOOLWINDOW | native.WS_EX_NOACTIVATE)
        if above is None:
            ex_style |= native.WS_EX_TOPMOST
        hwnd = native.user32.CreateWindowExW(
            ex_style, _CLASS_NAME, "", native.WS_POPUP,
            int(x), int(y), max(1, int(width)), max(1, int(height)),
            None, None, native.get_module_handle(), None,
        )
        if not hwnd:
            raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
        marker = WinScreenMarker(self, hwnd, spec, (x, y, width, height), above)
        self._markers.add(marker)
        self._draw_mark(marker)
        # SW_SHOWNA, never SW_SHOW: a mark points at what the user is working
        # in, so taking the effect's layer would defeat it.
        if above is None:
            native.user32.ShowWindow(hwnd, native.SW_SHOWNA)
        else:
            marker.restack()
        if flash:
            marker._start_flash()
        if timeout is not None:
            marker._cancel_timeout = self.call_later(timeout, marker.close)
        return marker

    def _mark_spec(self, text: str, style: Style, radius, fill: bool,
                   line_width: float, max_width, explicit_width) -> dict:
        """Everything a mark's frames need, resolved once.

        Wrapping happens here because it needs a width, and a width is exactly
        what a mark sized to its text does not have — unless the caller says
        `max_width`, which is what opting into wrapping means. An explicit `w`
        is a width too, so text wraps to that.
        """
        # style.font=None is the base font here as everywhere else, but drawn
        # through the flow path rather than the character grid: a mark is a
        # label, so it wants the face at its natural advances — and the CJK
        # fallback that comes with a flow layout. Naming the size is what takes
        # it off the grid (font.grid_aligned), and it is the base size, so the
        # face and its metrics are the app's own.
        if style.font is None:
            style = replace(style, font=Font(monospace=True,
                                             size=self._base_size_pt()))
        # measure == draw by construction: both go through the same flow
        # layout, in pixels (measure_text answers in base units).
        def measure(line: str) -> float:
            return self.measure_text(line, style) * self._base_w

        limit = explicit_width if explicit_width is not None else max_width
        return {
            "text": text,
            "style": style,
            "max_width": max_width,
            "wrapped_to": limit,
            "lines": _screen_mark.lines(text, measure, limit),
            "measure": measure,
            "line_height": self.measure_line_height(style) * self._base_h,
            "radius": 0.0 if radius is None else float(radius),
            "fill": bool(fill),
            "line_width": float(line_width),
            "fg": tuple(style.fg) if style.fg is not None else None,
            "bg": tuple(style.bg) if style.bg is not None else None,
        }

    def _mark_render_target(self) -> Any:
        """The one ID2D1DCRenderTarget every mark draws through.

        Not the backend's own device context: that one presents a DXGI swap
        chain, which a layered window cannot have. A DC render target renders
        into a GDI DC instead — which is exactly the DIB section
        UpdateLayeredWindow wants — and it needs no D3D device, so a mark
        survives a device-loss recreate untouched.
        """
        if self._mark_rt is None:
            self._mark_rt = native.create_dc_render_target(self._d2d_factory)
            self._mark_brush = native.rt_create_solid_color_brush(
                self._mark_rt, native.D2D1_COLOR_F(1, 1, 1, 1))
        return self._mark_rt

    def _release_mark_target(self) -> None:
        for attr in ("_mark_brush", "_mark_rt"):
            obj = getattr(self, attr, None)
            if obj is not None:
                obj.release()
                setattr(self, attr, None)

    @_holds_render_lock
    def _draw_mark(self, marker: WinScreenMarker) -> None:
        """Repaint one mark and hand the pixels to the compositor."""
        if marker.closed or self._d2d_factory is None:
            return
        x, y, w, h = marker._rect
        w_px, h_px = max(1, int(round(w))), max(1, int(round(h)))
        hdc = marker._surface_dc(w_px, h_px)
        rt = self._mark_render_target()
        native.dc_render_target_bind(rt, hdc, w_px, h_px)
        native.rt_begin_draw(rt)
        # Clear to fully transparent, not to a background: everything the mark
        # does not paint has to stay the application underneath.
        native.rt_clear(rt, native.D2D1_COLOR_F(0.0, 0.0, 0.0, 0.0))
        native.rt_set_antialias_mode(rt, native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE)
        # Grayscale, not ClearType: subpixel antialiasing needs to know the
        # pixels behind the glyph, and behind a mark is another application.
        native.rt_set_text_antialias_mode(
            rt, native.D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE)
        self._render_mark(marker._spec, w_px, h_px)
        hr = native.rt_end_draw(rt)
        if (hr & 0xFFFFFFFF) == 0x8899000C:  # D2DERR_RECREATE_TARGET
            # Drop it; the next frame builds a fresh one. Nothing is presented
            # from a target that asked to be recreated.
            self._release_mark_target()
            return
        native.update_layered_window(marker._hwnd, hdc, int(x), int(y),
                                     w_px, h_px)

    def _render_mark(self, spec: dict, width: int, height: int) -> None:
        """A mark's fill, outline and text, inside an open draw batch."""
        rt, brush = self._mark_rt, self._mark_brush
        line_width = spec["line_width"]
        inset = line_width / 2.0
        body = native.D2D1_RECT_F(inset, inset, max(inset, width - inset),
                                  max(inset, height - inset))
        radius = spec["radius"]
        rounded = (native.D2D1_ROUNDED_RECT(body, radius, radius)
                   if radius else None)
        if spec["fill"] and spec["bg"] is not None:
            self._set_mark_brush(spec["bg"])
            if rounded is not None:
                native.rt_fill_rounded_rectangle(rt, rounded, brush)
            else:
                native.rt_fill_rectangle(rt, body, brush)
        if spec["fg"] is not None and line_width > 0:
            self._set_mark_brush(spec["fg"])
            if rounded is not None:
                native.rt_draw_rounded_rectangle(rt, rounded, brush, line_width)
            else:
                native.rt_draw_rectangle(rt, body, brush, line_width)
        if not spec["lines"]:
            return
        style = spec["style"]
        self._set_mark_brush(spec["fg"] if spec["fg"] is not None else _DEFAULT_FG)
        y = _screen_mark.PADDING
        for line in spec["lines"]:
            # A layout belongs to no render target, so the mark's target draws
            # the kept one too.
            layout, line_baseline = self._flow_layout(line, style)
            # The same re-anchor _render_flow_text does: a CJK range or a
            # fallback glyph would otherwise take the line's baseline down.
            dy = self._flow_baseline_fix(line_baseline, style)
            native.rt_draw_text_layout(
                rt, _screen_mark.PADDING, y - dy, layout, brush)
            y += spec["line_height"]

    def _set_mark_brush(self, colour: tuple, alpha: float = 1.0) -> None:
        """SetColor on the mark target's own brush — _brush belongs to the
        device context, and a resource cannot cross render targets."""
        if len(colour) == 4:
            alpha *= colour[3] / 255.0
        r, g, b = colour[0], colour[1], colour[2]
        native.brush_set_color(
            self._mark_brush,
            native.D2D1_COLOR_F(r / 255, g / 255, b / 255, alpha))

    # --- multi-window (capability "multi_window") --------------------------

    PLATFORM_NAME = "windows"

    def create_window(self, width: int, height: int, title: str = "",
                      style: WindowStyle | None = None, *,
                      platform_options=None, start_hidden: bool = False) -> WinWindowHandle:
        """A real secondary HWND sharing this backend's D3D device, device
        context, fonts and base unit. Bind a Panel with
        Panel(backend, window=handle)."""
        self._assert_ui_thread("create_window")
        self._own_platform_options(platform_options, ())  # takes none yet
        if not self._hwnd or self._render_target is None:
            raise RuntimeError("open() the backend before create_window()")

        ws = style if style is not None else WindowStyle()
        ex_style, win_style = _window_style_flags(ws)
        w_px = int(width * self._base_w)
        h_px = int(height * self._base_h)
        hwnd = native.user32.CreateWindowExW(
            ex_style, _CLASS_NAME, title, win_style,
            160, 160, w_px, h_px, None, None, native.get_module_handle(), None,
        )
        if not hwnd:
            raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")

        handle = WinWindowHandle(self, hwnd, ws)
        # Registered before the first paint: WM_PAINT can arrive from inside
        # ShowWindow below, and _handle_message needs the handle to route it.
        _hwnd_backends[hwnd] = self
        self._hwnd_windows[hwnd] = handle
        self._secondary_windows.append(handle)
        self._apply_appearance(hwnd)
        # Mode-gate the new window the way open() gates the main one: a popup
        # opens in command mode, so a bare `j` in a chooser's list dispatches
        # as a command instead of being swallowed into composition by a CJK
        # input source. CreateWindowExW attaches the thread's default context,
        # which is what comes back here; the fallback covers an IMM32-less
        # session (ImmDisableIME), where the main window's handle is 0 too and
        # enable_ime then no-ops.
        handle.default_himc = _win32_ime.disable_ime(hwnd) or self._default_himc
        self._create_window_surface(handle)

        # CreateWindowExW's w/h include the non-client frame; correct the frame
        # so the *client* area is the requested base-unit size (same +16/+39
        # padding rationale as _apply_initial_frame).
        if not ws.frameless:
            native.user32.SetWindowPos(
                hwnd, None, 0, 0, w_px + 16, h_px + 39,
                native.SWP_NOZORDER | native.SWP_NOACTIVATE | native.SWP_NOMOVE)
        if not start_hidden:
            handle.show()
        return handle

    @_holds_render_lock
    def _create_window_surface(self, handle: WinWindowHandle) -> None:
        """Build (or rebuild) a secondary window's swap chain + target bitmap on
        the backend's current D3D device."""
        if self._render_target is None or handle.closed:
            return
        cw, ch = handle._client_size_px()
        handle.swap_chain = native.create_swapchain_for_hwnd(self._d3d_device, handle.hwnd, cw, ch)
        handle.target_bitmap = native.swapchain_bind_target(self._render_target, handle.swap_chain, cw, ch)
        # swapchain_bind_target leaves the device context pointed at the bitmap
        # it just bound; the main window's target must stay the DC's default so
        # an unscoped _render draws where it expects to.
        native.dc_set_target(self._render_target, self._target_bitmap)
        self._frame_target = self._target_bitmap

    def _release_window_surface(self, handle: WinWindowHandle) -> None:
        for attr in ("target_bitmap", "swap_chain"):
            obj = getattr(handle, attr)
            if obj is not None:
                obj.release()
                setattr(handle, attr, None)

    @_holds_render_lock
    def _forget_window(self, handle: WinWindowHandle) -> None:
        """Drop a secondary window's GPU surfaces and registrations. Called from
        WinWindowHandle.close() before the HWND is destroyed."""
        self._release_window_surface(handle)
        if handle.hwnd:
            if self._text_input_hwnd == handle.hwnd:
                # This window's field had text input engaged; its Panel dies
                # with it and will never call end_text_input, so release the
                # flag here or the next request_text_input would try to
                # position a composition on a destroyed HWND.
                self._text_input_active = False
                self._text_input_hwnd = 0
            if self._cursor_hwnd == handle.hwnd:
                self._cursor_hwnd = 0
            _hwnd_backends.pop(handle.hwnd, None)
            self._hwnd_windows.pop(handle.hwnd, None)
        if handle in self._secondary_windows:
            self._secondary_windows.remove(handle)
        # Keyed by the handle, a strong reference: left in place it keeps the
        # handle and the app's window object behind it alive (Keyhac #377).
        self._clear_colors.pop(handle, None)
        self._pointer_cursors.pop(handle, None)
        if self._active_win is handle:
            self._active_win = None

    @_holds_render_lock
    def _render_window(self, handle: WinWindowHandle) -> None:
        """Rasterize a secondary window's display list by retargeting the shared
        device context at its swap-chain bitmap.

        Deliberately the simple path: no CRT composite, no shader background and
        no UI bitmap — those stay main-window features (see
        docs/window_management.md), and a secondary window is a small popup
        whose list is cheap to replay inline.
        """
        rt = self._render_target
        if rt is None or handle.closed or handle.target_bitmap is None:
            return
        now = time.monotonic()
        # Shadow casters are recorded by retargeting the DC, which is illegal
        # inside an open draw batch — same ordering as _render.
        self._prepare_shadows()
        native.dc_set_target(rt, handle.target_bitmap)
        self._frame_target = handle.target_bitmap
        native.rt_begin_draw(rt)
        native.rt_set_antialias_mode(rt, native.D2D1_ANTIALIAS_MODE_PER_PRIMITIVE)
        native.rt_clear(rt, native.D2D1_COLOR_F(
            _DEFAULT_BG[0] / 255, _DEFAULT_BG[1] / 255, _DEFAULT_BG[2] / 255, 1.0))
        self._render_display_list(now)
        hr = native.rt_end_draw(rt)
        # Restore the main window's target before anything else can draw.
        native.dc_set_target(rt, self._target_bitmap)
        self._frame_target = self._target_bitmap
        device_lost = (hr & 0xFFFFFFFF) == 0x8899000C  # D2DERR_RECREATE_TARGET
        if not device_lost:
            present_hr = native.swapchain_present(handle.swap_chain) & 0xFFFFFFFF
            device_lost = present_hr in (0x887A0005, 0x887A0007)
        if device_lost:
            self._recreate_render_target()

    def close(self) -> None:
        self.set_tray(None)
        for handle in list(self._secondary_windows):
            handle.close()
        self._close_impl()

    def popup_menu(self, menu: Any, x: float, y: float, on_done: Callable[[], None] | None = None) -> None:
        from . import _win32_menu

        if self._menu_responder is None:
            self._menu_responder = _win32_menu.MenuResponder()
        hmenu = _win32_menu.build_popup_menu(menu, self._menu_responder)
        pt = wintypes.POINT(int(x * self._base_w), int(y * self._base_h))
        # The window it was asked for in, which may be a secondary one.
        hwnd = self._target_hwnd()
        native.user32.ClientToScreen(hwnd, ctypes.byref(pt))
        native.user32.SetForegroundWindow(hwnd)
        # Paint the frame the app rendered for this menu before the modal loop
        # starts, so what the menu is about (the row a right-click moved the
        # cursor to) is on screen while it is open — as on macOS.
        native.user32.UpdateWindow(hwnd)
        # TrackPopupMenu pumps its own message loop until the menu closes: time
        # the user spends reading a menu, not a stall to report.
        with self._watchdog_paused():
            native.user32.TrackPopupMenu(hmenu, native.TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
        # MS-documented workaround so the popup closes correctly if the user
        # clicks elsewhere instead of choosing an item.
        native.user32.PostMessageW(hwnd, 0, 0, 0)
        _win32_menu.destroy_menu_recursive(hmenu)
        if on_done is not None:
            on_done()

    # --- message handling -------------------------------------------------

    def _handle_secondary_message(self, handle: WinWindowHandle, hwnd: int,
                                  msg: int, wparam: int, lparam: int) -> int:
        """Window procedure for a secondary window. Runs inside
        _window_scope(handle), so everything it delegates to already reads and
        writes that window's state."""
        if msg == native.WM_PAINT:
            self._render_window(handle)
            native.user32.ValidateRect(hwnd, None)
            return 0
        if msg == native.WM_ERASEBKGND:
            return 1  # D2D repaints the full client area; skip the GDI erase
        if msg == native.WM_SIZE:
            cw, ch = native.loword(lparam), native.hiword(lparam)
            if self._render_target is not None and handle.swap_chain is not None and cw and ch:
                # The device context is the main window's too: hold off its
                # render thread, which may be mid-frame on it.
                with self._exclusive():
                    handle.target_bitmap = native.swapchain_resize(
                        self._render_target, handle.swap_chain, handle.target_bitmap, cw, ch)
                    # swapchain_resize leaves the DC bound to the resized bitmap.
                    native.dc_set_target(self._render_target, self._target_bitmap)
                    self._frame_target = self._target_bitmap
            sw, sh = self.size
            self._dispatch(Event(type=EventType.RESIZE, hints={"w": sw, "h": sh}))
            return 0
        if msg == native.WM_CLOSE:
            # Closing a secondary window never quits the app (only the main
            # window does); the app decides in on_close.
            handle._on_user_close()
            return 0
        if msg == native.WM_DESTROY:
            self._forget_window(handle)
            return 0
        if msg == native.WM_COMMAND:  # from a popup_menu in this window
            if self._menu_responder is not None:
                self._menu_responder.fire(native.loword(wparam))
            return 0
        if msg == native.WM_INITMENUPOPUP:
            if self._menu_responder is not None:
                self._menu_responder.revalidate(wparam)
            return 0
        if msg in (native.WM_LBUTTONDOWN, native.WM_RBUTTONDOWN, native.WM_MBUTTONDOWN):
            return self._on_mouse_down(msg, lparam)
        if msg in (native.WM_LBUTTONUP, native.WM_RBUTTONUP, native.WM_MBUTTONUP):
            return self._on_mouse_up(msg, lparam)
        if msg in (native.WM_XBUTTONDOWN, native.WM_XBUTTONUP):
            return self._on_xbutton(msg, wparam, lparam)
        if msg == native.WM_MOUSEMOVE:
            return self._on_mouse_move(wparam, lparam)
        if msg == native.WM_MOUSELEAVE:
            self._tracking_mouse = False
            if self._cursor_hwnd == hwnd:
                self._cursor_hwnd = 0
            self._dispatch(Event(type=EventType.MOUSE_MOVE, x=-1.0, y=-1.0))
            return 0
        if msg == native.WM_MOUSEWHEEL:
            return self._on_mouse_wheel(wparam, lparam)
        if msg in (native.WM_KEYDOWN, native.WM_SYSKEYDOWN):
            self._on_key_down(wparam, hwnd, lparam)
            if msg == native.WM_SYSKEYDOWN:
                return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
            return 0
        if msg == native.WM_CHAR:
            self._on_char(wparam, lparam)
            return 0
        result = self._handle_ime_message(hwnd, msg, wparam, lparam)
        if result is not None:
            return result
        return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _dispatch(self, event: Event) -> None:
        # What the IME says while end_text_input cancels its composition comes
        # from inside Panel.render, which called it: handled now, its render
        # would be a frame inside the frame, and the process ends (seen closing
        # Yorozu's palette mid-composition, crftwr/yorozu#3). It waits for the
        # frame, in the window it was for.
        if self._cancelling:
            window = self._active_win
            self.call_on_main_thread(lambda: self._dispatch_later(window, event))
            return
        # A scoped secondary window takes its own events (WindowHandle.on_event,
        # which a bound Panel installs); only the main window reaches the app's
        # run_event_loop handler.
        if self._active_win is not None:
            if self._active_win.on_event is not None:
                self._active_win.on_event(event)
            return
        return self._dispatch_main(event)

    def _dispatch_later(self, window, event: Event) -> None:
        if window is None:
            self._dispatch(event)
        elif not window._closed:
            with self._window_scope(window):
                self._dispatch(event)

    def _dispatch_main(self, event: Event) -> None:
        # Stamp activity and re-arm a parked roll ticker: a roll only starts while
        # the app is in use, and the ticker drops itself after an idle stretch, so
        # the next input has to wake it (see _crt_roll_tick / _ensure_roll_ticker).
        self._last_input_time = time.monotonic()
        if self._crt_roll is not None:
            self._ensure_roll_ticker()
        self._ensure_background_ticker()
        self._ensure_foreground_ticker()
        if self._handler is not None:
            self._handler(event)

    def _mouse_xy(self, lparam: int) -> tuple[float, float]:
        x = native.signed_word(native.loword(lparam))
        y = native.signed_word(native.hiword(lparam))
        return (x / self._base_w, y / self._base_h)

    def _on_key_down(self, wparam: int, hwnd: int | None = None, lparam: int = 0) -> None:
        vk = wparam & 0xFFFF
        mods = _key_modifiers()
        name = _VK_KEYS.get(vk)
        if name is not None:
            self._dispatch_repeats(Event(type=EventType.KEY, key=name, modifiers=mods), lparam)
            return
        # Ctrl/Alt+letter would otherwise arrive at WM_CHAR as an unreadable
        # control code (Ctrl+C -> 0x03); synthesize the shortcut form here and
        # let _on_char ignore the resulting control code.
        if ("ctrl" in mods or "alt" in mods) and (vk in _VK_LETTER_RANGE or vk in _VK_DIGIT_RANGE):
            if "ctrl" in mods and vk in _VK_LETTER_RANGE:
                # Before dispatching: the shortcut may open a modal whose loop
                # would otherwise deliver the queued char first.
                _discard_queued_char(hwnd, vk & 0x1F)
            ch = chr(vk).lower()
            for _ in range(_repeat_count(lparam)):
                self._dispatch(Event(type=EventType.KEY, key=ch, char=ch, modifiers=mods))
            return
        # Ctrl/Alt+punctuation: the queued char is a control code or nothing
        # (Ctrl+- is 0x1F, Ctrl+= types none), so report the glyph the key
        # types without them, as macOS reports Cmd+- (see _win32_keys).
        # Ctrl+` on the Japanese layout arrives as the IME's 半角/全角 key;
        # chord_vk reads it as the key it physically is.
        vk = chord_vk(vk, mods, lambda: _scan_vk(lparam))
        if vk in _VK_NOT_A_GLYPH or vk in _VK_LETTER_RANGE or vk in _VK_DIGIT_RANGE:
            return
        glyph = chord_glyph(mods, lambda strip: _typed_text(vk, lparam, strip))
        if glyph is None:
            return
        _discard_queued_chord_char(hwnd, glyph)
        for _ in range(_repeat_count(lparam)):
            self._dispatch(char_key_event(glyph, mods))

    def _dispatch_repeats(self, event: Event, lparam: int) -> None:
        """Dispatch ``event`` as many times as the message's repeat count. All
        but the last count as input still pending (see input_pending), so a
        folded burst renders once, after its last press, not once per press."""
        count = _repeat_count(lparam)
        for i in range(count):
            self._repeats_left = count - 1 - i
            self._dispatch(event)
        self._repeats_left = 0

    def _on_char(self, wparam: int, lparam: int = 0) -> None:
        code = wparam & 0xFFFF
        # WM_CHAR carries one UTF-16 code unit; a non-BMP character (emoji
        # above U+FFFF, some CJK) is delivered as a high surrogate followed by
        # a low one across two messages. chr() of a lone surrogate is not
        # isprintable(), so without combining them here the character would
        # silently vanish instead of typing.
        if 0xD800 <= code <= 0xDBFF:
            self._pending_high_surrogate = code
            return
        if 0xDC00 <= code <= 0xDFFF:
            high = self._pending_high_surrogate
            self._pending_high_surrogate = None
            if high is None:
                return  # an unpaired low surrogate: nothing sensible to combine with
            combined = 0x10000 + (high - 0xD800) * 0x400 + (code - 0xDC00)
            self._dispatch(char_key_event(chr(combined), _key_modifiers()))
            return
        self._pending_high_surrogate = None
        ch = chr(code)
        mods = _key_modifiers()
        # WM_CHAR carries Enter, Tab, Escape and Backspace as control codes.
        # Ctrl+Backspace comes as 0x7F (plain Backspace is 0x08); naming it
        # backspace lets the still-held Ctrl drive a word-delete backward.
        name = CONTROL_CHAR_KEYS.get(ch)
        if name is not None:
            for _ in range(_repeat_count(lparam)):
                self._dispatch(Event(type=EventType.KEY, key=name, modifiers=mods))
            return
        if code < 0x20:
            return  # other C0 controls (Ctrl+letter) already handled in _on_key_down
        if is_typed_char(ch):
            # Shared contract helper: names space, lowercases letters (keeping
            # Shift so Shift+A stays distinct from 'a'), and drops the redundant
            # Shift from a shifted glyph so Shift+1 reads as ('!', {}) like every
            # other backend — not ('!', {shift}). Ctrl/Alt survive.
            for _ in range(_repeat_count(lparam)):
                self._dispatch(char_key_event(ch, mods))

    def _handle_ime_message(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int | None:
        """The WM_IME_* branch of a window procedure, shared by the main and
        secondary paths — returns the result to send back, or None when `msg`
        is not an IME message and the caller should carry on.

        Both callers run scoped to their own window (`_handle_message` enters
        `_window_scope` before delegating), so `hwnd` here is that window and
        the IMM calls below address the context the user is actually typing
        into. Without this on the secondary path a popup's composition fell to
        DefWindowProc: the OS drew its own floating composition box and the
        widget never saw an IME_COMPOSITION event to render preedit inline."""
        if msg == _win32_ime.WM_IME_SETCONTEXT:
            # Clear ISC_SHOWUICOMPOSITIONWINDOW so the OS doesn't draw its own
            # floating composition box; the widget renders preedit inline
            # from the IME_COMPOSITION events _on_ime_composition dispatches.
            lparam = _win32_ime.strip_show_composition_window(lparam)
            return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        if msg == _win32_ime.WM_IME_STARTCOMPOSITION:
            cx, cy = self._input_caret
            _win32_ime.set_composition_position(hwnd, int(cx * self._base_w), int(cy * self._base_h))
            return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        if msg == _win32_ime.WM_IME_COMPOSITION:
            self._on_ime_composition(lparam)
            return 0
        if msg == _win32_ime.WM_IME_ENDCOMPOSITION:
            self._dispatch(Event(type=EventType.IME_COMPOSITION, hints={"preedit": "", "caret": 0}))
            return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        return None

    def _on_ime_composition(self, lparam: int) -> None:
        preedit, cursor, target_start, result_text = _win32_ime.read_composition(
            self._target_hwnd(), lparam)
        if preedit is not None:
            self._dispatch(
                Event(
                    type=EventType.IME_COMPOSITION,
                    hints={"preedit": preedit, "caret": cursor, "target_start": target_start},
                )
            )
        if result_text is not None:
            # A commit ends composition; clear any lingering preedit in the
            # widget, then deliver each committed character as a KEY event —
            # the same contract WM_CHAR uses (see _on_char) and the same thing
            # macOS's insertText: does — since Windows never synthesizes
            # WM_CHAR for this message itself (see _win32_ime's docstring).
            self._dispatch(Event(type=EventType.IME_COMPOSITION, hints={"preedit": "", "caret": 0}))
            mods = _key_modifiers()
            for ch in result_text:
                self._dispatch(char_key_event(ch, mods))

    def _query_file_drag(self, paths: list[str], point: tuple[int, int],
                         operation: str | None = None,
                         modifiers: frozenset = frozenset()) -> str | None:
        """The IDropTarget hover callback: ask the widget under the pointer what
        a drop there would do (FILE_DRAG_OVER), for the cursor's badge."""
        px, py = point
        query = Event(type=EventType.FILE_DRAG_OVER, x=px / self._base_w,
                      y=py / self._base_h, modifiers=modifiers,
                      hints={"paths": list(paths), "operation": operation})
        self._dispatch(query)
        return query.hints.get("effect")

    def _dispatch_file_drop(self, paths: list[str], point: tuple[int, int],
                            operation: str | None = None,
                            modifiers: frozenset = frozenset()) -> None:
        """The IDropTarget callback (_win32_dragdrop.register_drop_target):
        ``point`` is already client-area pixels; ``operation`` is what the
        held keys asked for (Explorer's rules), None for the default. Runs on
        this window's own UI thread — OLE delivers IDropTarget calls on the
        thread that registered it, same as every other message here."""
        px, py = point
        x, y = px / self._base_w, py / self._base_h
        self._dispatch(Event(type=EventType.FILE_DROP, x=x, y=y, modifiers=modifiers,
                             hints={"paths": paths, "operation": operation}))

    def _on_mouse_down(self, msg: int, lparam: int) -> int:
        button = _BUTTON_BY_MSG[msg]
        x, y = self._mouse_xy(lparam)
        # The window the press landed in, which is not always the main one:
        # this runs inside _window_scope for a secondary window's messages, so
        # capturing self._hwnd sent every subsequent move and the button-up to
        # the main window instead. A drag that leaves the window it started in
        # is exactly what a frameless window's own resize edge and drag handle
        # are - so on Windows they stopped dead the moment the pointer crossed
        # the border, while macOS, which routes a drag to the window that took
        # the mouse-down and has no capture to get wrong, was fine.
        native.user32.SetCapture(self._target_hwnd())
        mods = _key_modifiers()
        if button == "right":
            # Right-click acts on press (context menus), so it stays an atomic click.
            self._dispatch(Event(type=EventType.MOUSE_CLICK, x=x, y=y, button="right",
                                 modifiers=mods))
        else:
            self._dispatch(Event(type=EventType.MOUSE_DOWN, x=x, y=y, button=button,
                                 modifiers=mods))
        return 0

    def _on_xbutton(self, msg: int, wparam: int, lparam: int) -> int:
        """The side buttons: an atomic click on press, like the right button,
        since nothing drags with them. Windows wants TRUE back for these."""
        if msg == native.WM_XBUTTONDOWN:
            button = _XBUTTONS.get(native.hiword(wparam))
            if button is not None:
                x, y = self._mouse_xy(lparam)
                self._dispatch(Event(type=EventType.MOUSE_CLICK, x=x, y=y,
                                     button=button, modifiers=_key_modifiers()))
        return 1

    def _on_mouse_up(self, msg: int, lparam: int) -> int:
        button = _BUTTON_BY_MSG[msg]
        x, y = self._mouse_xy(lparam)
        native.user32.ReleaseCapture()
        self._dispatch(Event(type=EventType.MOUSE_UP, x=x, y=y, button=button,
                             modifiers=_key_modifiers()))
        return 0

    def _on_mouse_move(self, wparam: int, lparam: int) -> int:
        if not self._tracking_mouse:
            tme = native.TRACKMOUSEEVENT()
            tme.cbSize = ctypes.sizeof(native.TRACKMOUSEEVENT)
            tme.dwFlags = native.TME_LEAVE
            # Track the window being handled, for the reason SetCapture above
            # takes the same care: a secondary window asking the main one to
            # report the pointer leaving is asking the wrong window.
            tme.hwndTrack = self._target_hwnd()
            tme.dwHoverTime = 0
            native.user32.TrackMouseEvent(ctypes.byref(tme))
            self._tracking_mouse = True
        x, y = self._mouse_xy(lparam)
        if wparam & MK_LBUTTON:
            self._dispatch(Event(type=EventType.MOUSE_DRAG, x=x, y=y, button="left",
                                 modifiers=_key_modifiers()))
        else:
            self._dispatch(Event(type=EventType.MOUSE_MOVE, x=x, y=y))
        return 0

    def _on_mouse_wheel(self, wparam: int, lparam: int) -> int:
        delta = native.signed_word(native.hiword(wparam))
        if delta == 0:
            return 0
        # WM_MOUSEWHEEL reports the position in screen coordinates, unlike
        # every other mouse message.
        pt = wintypes.POINT(native.signed_word(native.loword(lparam)), native.signed_word(native.hiword(lparam)))
        native.user32.ScreenToClient(self._hwnd, ctypes.byref(pt))
        x, y = pt.x / self._base_w, pt.y / self._base_h
        scroll = 1 if delta > 0 else -1
        # A classic wheel always reports an exact multiple of WHEEL_DELTA, so
        # scroll_units == scroll for it (no behavior change); a Precision
        # Touchpad reports finer fractions of a notch for slow/gentle swipes,
        # which is what makes scrolling feel smooth instead of jumping a
        # whole row per message — same hint the macOS backend sends from
        # hasPreciseScrollingDeltas (see MacOSBackend.scrollWheel_).
        scroll_units = delta / WHEEL_DELTA
        self._dispatch(
            Event(type=EventType.MOUSE_SCROLL, x=x, y=y, scroll=scroll, hints={"scroll_units": scroll_units},
                  modifiers=_key_modifiers())
        )
        return 0

    def _handle_message(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        handle = self._hwnd_windows.get(hwnd)
        if msg == native.WM_SETCURSOR and self._on_set_cursor(handle, hwnd, wparam, lparam):
            return 1  # handled: DefWindowProc would put the class arrow back
        if handle is not None:
            # Scope the whole handler to that window: _front/_back, size and
            # _dispatch all follow _active_win, so the shared mouse/key/IME
            # paths below need no per-window variants.
            with self._window_scope(handle):
                return self._handle_secondary_message(handle, hwnd, msg, wparam, lparam)
        if msg == native.WM_PAINT:
            self._last_paint = time.monotonic()
            if self._render_thread is not None:
                # The frame pipeline (#901): the render thread replays the
                # presented list and presents it, while this thread goes back
                # to the queue and builds the next one.
                self._render_thread.request()
            else:
                self._render()
            native.user32.ValidateRect(hwnd, None)
            return 0
        if msg == native.WM_ERASEBKGND:
            return 1  # D2D always repaints the full client area; skip GDI erase
        if msg == native.WM_SIZE:
            cw, ch = native.loword(lparam), native.hiword(lparam)
            if self._render_target is not None and cw and ch:
                with self._exclusive():
                    self._invalidate_ui_cache()  # target bitmap is being replaced
                    self._target_bitmap = native.swapchain_resize(self._render_target, self._swap_chain, self._target_bitmap, cw, ch)
            sw, sh = self.size
            self._dispatch(Event(type=EventType.RESIZE, hints={"w": sw, "h": sh}))
            return 0
        if msg == native.WM_DPICHANGED:
            # The window moved to a monitor with a different scale (or the
            # user changed it). wParam's low word is the new DPI; lParam is a
            # RECT* with the suggested new window frame. Rescale the fonts and
            # accept the suggested frame — the resulting WM_SIZE resizes the
            # swap chain and re-resolves the layout at the new base unit.
            with self._exclusive():
                self._dpi_scale = native.loword(wparam) / 96.0
                self._rebuild_fonts()
                # The UI bitmap's glyphs and shadow offset are in pixels.
                self._invalidate_ui_cache()
            rect = ctypes.cast(lparam, ctypes.POINTER(wintypes.RECT)).contents
            native.user32.SetWindowPos(
                hwnd, None, rect.left, rect.top,
                rect.right - rect.left, rect.bottom - rect.top,
                native.SWP_NOZORDER | native.SWP_NOACTIVATE,
            )
            native.user32.InvalidateRect(hwnd, None, False)
            return 0
        if msg == native.WM_CLOSE:
            if self._main_window_close == "hide":
                # Tray-app lifecycle: the close button hides the window; the
                # app stays alive and show_main_window() re-shows it.
                self._save_autosave_frame()
                native.user32.ShowWindow(hwnd, native.SW_HIDE)
                return 0
            # The close button and Alt-F4 are requests to quit: the app's quit
            # handler, when it has one, decides and calls quit() itself
            # (Backend.set_quit_handler).
            if self._quit_request():
                return 0
            # DestroyWindow tears the window down synchronously (WM_DESTROY
            # fires before it returns), so the frame must be captured now —
            # by the time close() runs, GetWindowRect on this hwnd fails.
            self._save_autosave_frame()
            native.user32.DestroyWindow(hwnd)
            return 0
        if msg == native.WM_DESTROY:
            self._stop_render_thread()
            self.quit()
            return 0
        if msg == native.WM_TIMER:
            if wparam == _TIMER_ID:
                self._pump_animation_tick()
            elif wparam == _SOON_TIMER_ID:
                self._run_soon()
            else:
                # A call_later one-shot: fire exactly once, then kill.
                callback = self._later_timers.pop(wparam, None)
                if callback is not None:
                    native.user32.KillTimer(self._hwnd, wparam)
                    callback()
            return 0
        if msg == _WM_ACTIVATE:
            # Track focus so the CRT roll only fires while our window is active;
            # re-arm the parked ticker when we regain focus (e.g. Alt-Tab back).
            self._window_active = native.loword(wparam) != 0
            if self._window_active:
                self._last_input_time = time.monotonic()
                if self._crt_roll is not None:
                    self._ensure_roll_ticker()
                self._ensure_background_ticker()
                self._ensure_foreground_ticker()
            return 0
        if msg == _WM_CALL_ON_MAIN_THREAD:
            self._drain_main_thread_callbacks()
            if self._image_cache.has_dead():
                # Releases bitmaps a frame may be drawing. Only when there are
                # some: every callback posted to the UI thread (a terminal's
                # output) comes through here, and waiting out the render
                # thread's frame on each one held the UI thread (xefm#1034).
                with self._exclusive():
                    self._image_cache.drain()
            return 0
        if msg == _WM_TRAY_CALLBACK:
            if lparam == native.NIN_BALLOONUSERCLICK:
                on_click, self._notification_click = self._notification_click, None
                if on_click is not None:
                    on_click()
                return 0
            # A left click calls on_click when there is one, and so does a
            # right click when there is no menu; otherwise left or right
            # click on the tray icon opens the tray menu.
            if self._tray_on_click is not None and (
                    lparam == native.WM_LBUTTONUP
                    or (lparam == native.WM_RBUTTONUP and self._tray_menu is None)):
                try:
                    self._tray_on_click()
                except Exception:
                    logging.getLogger(__name__).exception("tray on_click failed")
                return 0
            if lparam in (native.WM_LBUTTONUP, native.WM_RBUTTONUP) \
                    and self._tray_menu is not None:
                if self._tray_on_menu is not None:
                    try:
                        self._tray_on_menu()
                    except Exception:
                        logging.getLogger(__name__).exception("tray on_menu failed")
                pt = wintypes.POINT()
                native.user32.GetCursorPos(ctypes.byref(pt))
                from . import _win32_menu
                if self._menu_responder is None:
                    self._menu_responder = _win32_menu.MenuResponder()
                hmenu = _win32_menu.build_popup_menu(self._tray_menu, self._menu_responder)
                native.user32.SetForegroundWindow(self._hwnd)
                native.user32.TrackPopupMenu(
                    hmenu, native.TPM_RIGHTBUTTON, pt.x, pt.y, 0, self._hwnd, None)
                native.user32.PostMessageW(self._hwnd, 0, 0, 0)
                _win32_menu.destroy_menu_recursive(hmenu)
            return 0
        if msg == native.WM_COMMAND:
            if self._menu_responder is not None:
                self._menu_responder.fire(native.loword(wparam))
            return 0
        if msg == native.WM_INITMENUPOPUP:
            if self._menu_responder is not None:
                self._menu_responder.revalidate(wparam)
            return 0
        if msg in (native.WM_LBUTTONDOWN, native.WM_RBUTTONDOWN, native.WM_MBUTTONDOWN):
            return self._on_mouse_down(msg, lparam)
        if msg in (native.WM_LBUTTONUP, native.WM_RBUTTONUP, native.WM_MBUTTONUP):
            return self._on_mouse_up(msg, lparam)
        if msg in (native.WM_XBUTTONDOWN, native.WM_XBUTTONUP):
            return self._on_xbutton(msg, wparam, lparam)
        if msg == native.WM_MOUSEMOVE:
            return self._on_mouse_move(wparam, lparam)
        if msg == native.WM_MOUSELEAVE:
            self._tracking_mouse = False
            if self._cursor_hwnd == hwnd:
                self._cursor_hwnd = 0
            self._dispatch(Event(type=EventType.MOUSE_MOVE, x=-1.0, y=-1.0))
            return 0
        if msg == native.WM_MOUSEWHEEL:
            return self._on_mouse_wheel(wparam, lparam)
        if msg in (native.WM_KEYDOWN, native.WM_SYSKEYDOWN):
            self._on_key_down(wparam, hwnd, lparam)
            if msg == native.WM_SYSKEYDOWN:
                return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
            return 0
        if msg == native.WM_CHAR:
            self._on_char(wparam, lparam)
            return 0
        result = self._handle_ime_message(hwnd, msg, wparam, lparam)
        if result is not None:
            return result
        return native.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # --- event loop ----------------------------------------------------------

    def run_event_loop(self, handler: EventHandler) -> None:
        """Peek-dispatch one message per turn, ticking animations on their own
        deadline rather than waiting for a WM_TIMER to make it through the queue.

        GetMessageW cannot express this: it blocks until a message arrives, and
        the timer message it would eventually deliver ranks below input and
        WM_PAINT (see _ensure_animation_timer). Bounding the wait by the frame
        deadline instead means a saturated queue — key autorepeat, each repeat
        dragging a repaint behind it — still yields a tick between dispatches,
        and an idle app still sleeps in the wait until something happens.
        """
        self._handler = self._watch_handler(handler)
        self._quit_requested = False
        msg = wintypes.MSG()
        while not self._quit_requested:
            self._pump_animation_tick()
            if not native.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, native.PM_REMOVE):
                if self._soon:
                    self._run_soon()
                    # What those calls queued in turn waits a moment, so a
                    # call that queues itself again cannot spin the loop.
                    wait = 1 if self._soon else 0
                    native.user32.MsgWaitForMultipleObjectsEx(
                        0, None, wait, native.QS_ALLINPUT, native.MWMO_INPUTAVAILABLE)
                    continue
                native.user32.MsgWaitForMultipleObjectsEx(
                    0, None, self._animation_wait_ms(),
                    native.QS_ALLINPUT, native.MWMO_INPUTAVAILABLE,
                )
                continue
            if msg.message == native.WM_QUIT:
                break
            native.user32.TranslateMessage(ctypes.byref(msg))
            native.user32.DispatchMessageW(ctypes.byref(msg))
            if self._soon and not self.input_pending():
                self._run_soon()
            self._paint_if_starved()
        self._handler = None

    def _paint_if_starved(self) -> None:
        """Paint now if the window has been waiting a frame or more for it.

        Windows synthesizes WM_PAINT only when the queue holds nothing else, so a
        steady stream of input — a mouse moving, a key held down, a drag —
        whose handlers each invalidate the window can keep the paint from ever
        arriving: the animation ticks on (the clock advances, the window is
        invalidated) but nothing reaches the screen, and the background looks
        stopped until the stream does. UpdateWindow sends the pending WM_PAINT
        straight to the window procedure, so the window paints at least once a
        frame however busy the queue is, and never more often than the queue
        would have let it anyway."""
        hwnd = self._hwnd
        if not hwnd or time.monotonic() - self._last_paint < _ANIM_FRAME_SECONDS:
            return
        if native.user32.GetUpdateRect(hwnd, None, False):
            native.user32.UpdateWindow(hwnd)

    def run_event_loop_iteration(self, handler: EventHandler, timeout_ms: int = 0) -> bool:
        if self._quit_requested:
            return False
        self._handler = self._watch_handler(handler)
        # An embedder driving the loop by hand gets the same deadline-driven
        # tick the built-in loop does.
        self._pump_animation_tick()
        msg = wintypes.MSG()
        if native.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, native.PM_REMOVE):
            native.user32.TranslateMessage(ctypes.byref(msg))
            native.user32.DispatchMessageW(ctypes.byref(msg))
            if self._soon and not self.input_pending():
                self._run_soon()
            self._paint_if_starved()
        elif self._soon:
            self._run_soon()
        elif timeout_ms > 0:
            # Never sleep past the next animation frame, or a hand-driven loop
            # would animate at the caller's poll rate instead of 60fps.
            budget = min(timeout_ms, 50, self._animation_wait_ms())
            if budget > 0:
                time.sleep(budget / 1000.0)
        self._handler = None
        return not self._quit_requested

    def quit(self) -> None:
        self._quit_requested = True
        native.user32.PostQuitMessage(0)

    def call_on_main_thread(self, callback: Callable[[], None]) -> None:
        # Queue the callback and post a message to wake GetMessageW/PeekMessageW
        # on the window-owning (UI) thread, which drains the queue from
        # _handle_message — the Windows analogue of macOS's performSelector-
        # OnMainThread / AppHelper.callAfter.
        with self._main_thread_lock:
            self._main_thread_callbacks.append(callback)
        if self._hwnd:
            native.user32.PostMessageW(self._hwnd, _WM_CALL_ON_MAIN_THREAD, 0, 0)

    def _drain_main_thread_callbacks(self) -> None:
        with self._main_thread_lock:
            callbacks, self._main_thread_callbacks = self._main_thread_callbacks, []
        for callback in callbacks:
            callback()
