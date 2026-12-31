"""Panel / Layout / Layer management.

The Panel is the only API widgets talk to. It places widgets in base unit
coordinates, resolves backend capabilities, and contains all fallback
chains so widget code never branches on TUI/GUI.
"""

from __future__ import annotations

import logging
import math
import os
import time
from array import array
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .backend import Backend, Color, DEFAULT_STYLE, Style, TextAttribute, TRANSPARENT, is_transparent
from .capability import CapabilityProfile
from .color import LC_BODY, LC_LARGE, LC_MIN_NONTEXT, _mix_rgb, legible_ink
from . import _fatal
from . import easing as easing_mod
from .event import Event, EventType, aimed_at_focus
from .focus import FocusContainer, focus_on_click, move_focus
from .font import Font, FontMetrics, FontSlant, FontWeight, grid_aligned
from . import text as _text
from . import textfx
from .theme import Theme, theme_for

# Caret blink half-period (seconds); only matters on animation-capable backends.
_CARET_BLINK = 0.53

# App-wide default for text that names no font, on backends that can render
# variable-advance text: the proportional system UI font, so GUI widgets read
# native instead of fixed-width by default (docs/font_system.md §5). It carries
# no size/family, so it inherits the backend base size and is value-equal across
# uses (one cache key). Widgets that need column alignment (log streams, code,
# the font showcase) pin Font(monospace=True) to opt back into a fixed advance.
# The base unit is unaffected — it is grounded in the backend's monospaced
# base_font, which never reads a Style (docs/font_system.md §3).
_DEFAULT_UI_FONT = Font()


def fold_font(style: Style, caps: CapabilityProfile) -> Style:
    """The font half of the seam every Style crosses before the backend sees
    it (``DrawContext._resolve``), shared with measurement so text is measured
    in the face it is drawn in: a style naming no font takes the proportional
    UI font where the backend lays text out proportionally, and a font the
    backend cannot render folds down to bold/italic attributes
    (docs/font_system.md §6)."""
    attr = style.attr
    font = style.font
    if font is None and caps.supports("proportional_text"):
        # GUI default: text that names no font flows in the proportional UI
        # font rather than the monospaced base grid font, so widgets read
        # native by default. Widgets that need a fixed advance pin a
        # monospace Font and never reach here (docs/font_system.md §5).
        font = _DEFAULT_UI_FONT
    elif font is not None and not caps.supports("fonts"):
        if font.weight >= FontWeight.SEMI_BOLD:
            attr |= TextAttribute.BOLD
        if font.slant is FontSlant.ITALIC:
            attr |= TextAttribute.ITALIC
        font = None
    if (attr, font) == (style.attr, style.font):
        return style
    return replace(style, attr=attr, font=font)


def _layout_context(backend: Backend, caps: CapabilityProfile | None = None,
                    panel: "Panel | None" = None) -> "Any":
    """The LayoutContext for ``backend``: its base unit, the base-unit vs pixel
    rules, and its measurers behind the same font fold a draw applies. The one
    place one is built — the Panel's top-level layout, ``Panel.layout_context``
    and ``DrawContext.layout_context`` all come here, so a widget measures the
    same way wherever it is asked."""
    from .layout import LayoutContext

    caps = caps if caps is not None else backend.capabilities
    cw, ch = backend.base_size
    pw, ph = backend.base_pixel_size
    return LayoutContext(
        cw, ch,
        snap=not caps.supports("pixel_layout"),
        hairline=caps.supports("hairline"),
        native_menus=caps.supports("native_menus"),
        measure=backend.measure_text,
        line_height=backend.measure_line_height,
        metrics=backend.font_metrics,
        scrollbar_units=backend.scrollbar_units,
        image_size=backend.image_size,
        base_pixel_w=pw, base_pixel_h=ph,
        pixel_scale=backend.logical_pixel_scale,
        fold=lambda style: fold_font(style, caps),
        font_size=backend.measure_font_size,
        vector_shapes=caps.supports("vector_shapes"),
        images=caps.supports("images"),
        tap_height=_tap_height(backend, caps, panel),
    )


def _tap_height(backend: Backend, caps: CapabilityProfile, panel: "Panel | None" = None) -> float:
    """``backend.tap_height`` where the screen is touched and laid out in
    pixels; 0.0 elsewhere (a character grid keeps one cell per row) and in
    a window its app does not size for a finger (``Panel.tap_targets``)."""
    if not (caps.supports("touch") and caps.supports("pixel_layout")):
        return 0.0
    if panel is not None and not getattr(panel, "tap_targets", True):
        return 0.0
    return float(getattr(backend, "tap_height", 0.0) or 0.0)

# Checkbox / radio mark box side as a fraction of min(line_height, 2*advance).
# >1.0 makes the mark a touch larger than a single base-unit cell, so widgets
# that stack marks (RadioGroup) must reserve more than one row of pitch — see
# mark_box_units and RadioGroup's row pitch.
_MARK_FACTOR = 1.12


def mark_box_units(bw: int, bh: int) -> tuple[float, float, float]:
    """Geometry of a checkbox/radio mark box for a ``(bw, bh)`` base size:
    ``(side_px, width_units, height_units)``. The box is a pixel-square (square
    in device pixels even though a base unit cell is taller than it is wide), so
    its height in base units can exceed 1.0 — the single source of truth for how
    much vertical room a mark needs."""
    side = min(bh, bw * 2) * _MARK_FACTOR
    return side, (side / bw if bw else 1.0), (side / bh if bh else 1.0)

# How far inside the far edge a clamped edge click lands, so it stays within
# the content rect (whose right/bottom bound is exclusive) without losing
# sub-unit precision. A whole-cell widget floors this to the last cell.
_EDGE_EPS = 1e-3

# Text fallbacks used when a backend cannot draw real icons.
ICON_TEXT_FALLBACKS = {
    "folder": "📁",
    "file": "📄",
    "warning": "⚠",
    "error": "✖",
    "info": "ℹ",
    "check": "✔",
}


@dataclass(frozen=True)
class Rect:
    # Base-unit coordinates. Fractional values are produced by the layout system
    # on pixel_layout-capable backends; whole-unit backends only see integers.
    x: float
    y: float
    w: float
    h: float

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.x + self.w and self.y <= y < self.y + self.h


def _composite(color, base):
    """Flatten an RGBA color over an opaque base to an opaque RGB, for backends
    that cannot composite per pixel (TUI). A 3-tuple (already opaque) or None
    passes through; with no known base the alpha is simply dropped."""
    if color is None or len(color) < 4:
        return color
    r, g, b, a = color
    if base is None:
        return (r, g, b)
    f = a / 255.0
    return (
        round(r * f + base[0] * (1 - f)),
        round(g * f + base[1] * (1 - f)),
        round(b * f + base[2] * (1 - f)),
    )


#: Resolved styles kept per Panel (see DrawContext._resolve): far more than the
#: distinct styles a frame uses, few enough to forget a theme switched away from.
_STYLE_MEMO_MAX = 4096

#: How many of its own flat fills a draw context remembers for spotting text
#: drawn over them (DrawContext._painted_under); a viewer's bars and a page of
#: code rows fit, and a pathological widget only loses the automatic case.
_FILL_MEMORY = 256
#: Large fills (a quarter of the context or more) kept apart (_note_fill).
_BIG_FILL_MEMORY = 16
#: How far short of a context's edge a fill may stop and still count as
#: covering it (DrawContext._adopt_surface): float noise, not a margin.
_COVER_EPS = 1e-6
#: Blocks a Panel keeps recorded (DrawContext.draw_block), the least recently
#: drawn dropped first: a few screens of rows.
_BLOCK_MEMORY = 4096
#: Checking blocks' keys (PUIKIT_BLOCK_CHECK=N): every Nth time a recorded
#: block is drawn, its build runs again and what it draws is compared with the
#: recording; 0 (the default) never. A difference means the key leaves out
#: something the drawing depends on: it is logged once per widget class and
#: the block recorded afresh. For development - each check costs a build.
try:
    BLOCK_CHECK = max(0, int(os.environ.get("PUIKIT_BLOCK_CHECK", "0") or 0))
except ValueError:
    BLOCK_CHECK = 0
_block_check_reported: set = set()

#: Least opacity a *mark* -- a selection, a search hit -- keeps over a scene
#: (DrawContext.fill_mark). At the surface opacity the scene shows through a
#: mark as much as through the pane, and a selection over a bright patch came out
#: the colour of the unselected text beside it.
MARK_OPACITY = 0.95


def _intersect(a: Rect, b: Rect) -> Rect | None:
    x0, y0 = max(a.x, b.x), max(a.y, b.y)
    x1 = min(a.x + a.w, b.x + b.w)
    y1 = min(a.y + a.h, b.y + b.h)
    if x1 <= x0 or y1 <= y0:
        return None
    return Rect(x0, y0, x1 - x0, y1 - y0)


def _auto_ink_target(attr: TextAttribute) -> float:
    """The legibility floor auto-ink holds a text run to, read from its weight:
    dimmed text is deliberately de-emphasized (a low floor keeps it faint but not
    invisible), bold/large text needs less contrast to read than body, and
    everything else is body text."""
    if attr & TextAttribute.DIM:
        return LC_MIN_NONTEXT
    if attr & TextAttribute.BOLD:
        return LC_LARGE
    return LC_BODY


def _report_stale_block(widget: Any, key: Any, kept: "_Block", fresh: "_Block") -> None:
    """A recorded block whose build now draws something else (BLOCK_CHECK):
    say so once per widget class, with the first call that differs."""
    name = type(widget).__name__ if widget is not None else "Panel"
    if name in _block_check_reported:
        return
    _block_check_reported.add(name)
    first = next(((a, b) for a, b in zip(kept.ops, fresh.ops) if a != b),
                 (kept.ops[len(fresh.ops):len(fresh.ops) + 1] or None,
                  fresh.ops[len(kept.ops):len(kept.ops) + 1] or None))
    logging.getLogger(__name__).warning(
        "draw_block: a block of %s drew differently from its recording - its key %r "
        "leaves out something the drawing depends on (first difference: %r, now %r)",
        name, key, first[0], first[1])


def _widget_blocks(widget: Any, panel: "Panel") -> "dict | None":
    """``widget``'s recorded blocks (DrawContext.draw_block): kept on the
    widget, so they go with it and no other widget ever finds them, and
    started over when the Panel's stamp moved on (a theme, a size)."""
    holder = widget if widget is not None else panel
    store = getattr(holder, "__dict__", None)
    if store is None:
        return None
    kept = store.get("_puikit_blocks")
    if kept is None or kept[0] is not panel or kept[1] != panel._blocks_gen:
        kept = (panel, panel._blocks_gen, {})
        store["_puikit_blocks"] = kept
    return kept[2]


class _Block:
    """A recorded block (DrawContext.draw_block): the backend calls its build
    made, as ``(name, args, kwargs)`` with x and y from the block's top-left,
    its size, and the flat fills it painted (for auto-ink, from its top-left).
    A backend's ``draw_block`` may keep what it makes of one on it
    (``backend_data``), keyed as it likes."""

    __slots__ = ("ops", "size", "fills", "backend_data", "replayable", "surfaces")

    def __init__(self, ops: tuple, size: "tuple[float, float]", fills: tuple,
                 replayable: bool = True, surfaces: tuple = ()) -> None:
        self.ops = ops
        self.size = size
        self.fills = fills
        #: The fills its build offered as the context's surface
        #: (DrawContext._adopt_surface), as (x, y, w, h, bg) from its top-left:
        #: offered again when it is drawn as recorded, so the context ends up
        #: with the same background either way.
        self.surfaces = surfaces
        self.backend_data: dict = {}
        #: False when its build drew more than fills and text: those calls
        #: are kept as made (``raw``), and the block is drawn by its build.
        self.replayable = replayable

    def expand(self, backend: Any, x: float, y: float) -> None:
        """Draw it at (x, y) as the plain calls it was recorded from."""
        for name, args, kwargs in self.ops:
            if name.startswith(("raw:", "keep:")):
                getattr(backend, name.partition(":")[2])(*args, **kwargs)
            else:
                getattr(backend, name)(x + args[0], y + args[1], *args[2:], **kwargs)


def _polyline_cells(x: float, y: float, pts: "array") -> "dict[int, tuple[int, int]]":
    """The whole cells a line passes through: ``{column: (top row, bottom
    row)}`` (draw_polyline on a character grid)."""
    cells: "dict[int, tuple[int, int]]" = {}
    for i in range(0, len(pts) - 2, 2):
        x0, y0, x1, y1 = x + pts[i], y + pts[i + 1], x + pts[i + 2], y + pts[i + 3]
        if x0 > x1:
            x0, y0, x1, y1 = x1, y1, x0, y0
        first = math.floor(x0)
        # A line ending on a cell's left edge does not enter that cell.
        last = max(first, math.ceil(x1) - 1)
        slope = (y1 - y0) / (x1 - x0) if x1 > x0 else 0.0
        for col in range(first, last + 1):
            ya = y0 if col <= x0 else y0 + (col - x0) * slope
            yb = y1 if col + 1 >= x1 else y0 + (col + 1 - x0) * slope
            top, bottom = math.floor(min(ya, yb)), math.floor(max(ya, yb))
            old = cells.get(col)
            cells[col] = (top, bottom) if old is None else (min(old[0], top), max(old[1], bottom))
    return cells


class _BlockCapture:
    """Stands in for the backend while a block is recorded: the drawing calls
    a block may make are kept, from its top-left; anything else (measuring,
    attributes) is the real backend's."""

    def __init__(self, backend: Any, x: float, y: float) -> None:
        self._real = backend
        self._x, self._y = x, y
        self.ops: list = []

    def fill_rect(self, x, y, w, h, style=DEFAULT_STYLE, **kwargs) -> None:
        self.ops.append(("fill_rect", (x - self._x, y - self._y, w, h, style), kwargs))

    def draw_text(self, x, y, text, style=DEFAULT_STYLE) -> None:
        self.ops.append(("draw_text", (x - self._x, y - self._y, text, style), {}))

    #: Backend calls that draw at (x, y), their first two arguments: kept
    #: from the block's top-left, to be drawn moved.
    _MOVED = ("draw_", "fill_", "dim_", "push_clip")
    #: Calls kept as made, drawn where they fall.
    _AS_IS = ("pop_clip",)
    #: Calls a block may not replay - a group, an animation, a block in a
    #: block: drawn by the build, in order, as made, and the block not reused.
    _NOT_REPLAYED = ("begin_", "end_", "flash_", "draw_block")

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._real, name)
        if not callable(attr):
            return attr
        if name.startswith(self._NOT_REPLAYED):
            self.replayable = False

            def raw(*args, **kwargs):
                self.ops.append(("raw:" + name, args, kwargs))
            return raw
        if name in self._AS_IS:
            def as_is(*args, **kwargs):
                self.clips -= 1
                self.ops.append(("keep:" + name, args, kwargs))
            return as_is
        if name.startswith(self._MOVED):
            def moved(x, y, *args, **kwargs):
                if name == "push_clip":
                    self.clips += 1
                self.ops.append((name, (x - self._x, y - self._y, *args), kwargs))
            return moved
        return attr

    replayable = True
    clips = 0                                   # pushed and not yet popped


class _BlockPen:
    """What a block's build draws with: the context itself, from the block's
    top-left - a call that draws at (x, y), its first two arguments, moved by
    the block's position; anything else (measuring, the theme) the context's
    own."""

    __slots__ = ("_ctx", "_x", "_y")

    #: DrawContext calls that draw at (x, y), their first two arguments.
    _MOVED = ("draw_", "fill_")
    _MOVED_TOO = frozenset(("round_rect", "dim_rect"))

    def __init__(self, ctx: "DrawContext", x: float, y: float) -> None:
        self._ctx, self._x, self._y = ctx, x, y

    def fill_rect(self, x, y, w, h, style=DEFAULT_STYLE, **kwargs) -> None:
        self._ctx.fill_rect(self._x + x, self._y + y, w, h, style, **kwargs)

    def draw_text(self, x, y, text, style=DEFAULT_STYLE, **kwargs) -> None:
        self._ctx.draw_text(self._x + x, self._y + y, text, style, **kwargs)

    def measure_text(self, text, style=DEFAULT_STYLE) -> float:
        return self._ctx.measure_text(text, style)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._ctx, name)
        if callable(attr) and name != "draw_block" and (
                name.startswith(self._MOVED) or name in self._MOVED_TOO):
            ox, oy = self._x, self._y

            def moved(x, y, *args, **kwargs):
                return attr(ox + x, oy + y, *args, **kwargs)
            return moved
        return attr


class DrawContext:
    """Drawing surface handed to a widget, translated to the widget's origin
    and clipped to its rectangle. Capability fallbacks live here."""

    def __init__(
        self,
        backend: Backend,
        rect: Rect,
        capabilities: CapabilityProfile,
        clip: Rect | None = None,
        panel: "Panel | None" = None,
        background: tuple[int, int, int] | None = None,
        focused: bool = False,
        hit_rect: Rect | None = None,
        widget: Any = None,
        text_variant: Any = None,
        translucent: bool = False,
        bleed: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0),
        ink: bool = False,
    ):
        self._backend = backend
        # Auto-ink for this subtree even where the Panel's auto_ink is off: a
        # list's selected row asks it (hints["ink"]), so a row widget's own
        # colors stay legible on the selection fill. Inherited by children.
        self._ink = ink
        self._rect = rect
        # How far past each edge (left, top, right, bottom; base units) this
        # widget may draw: the margin of the LayoutView around it, on the edges
        # it lies against. See ``bleed``.
        self._bleed = bleed
        self._caps = capabilities
        self._clip = clip if clip is not None else rect
        self._panel = panel
        self._background = background
        # The widget this context draws, so it can look up its own animated
        # state (a running color tween) without the app threading an identity.
        self._widget = widget
        # Arriving-text flavor for this subtree (puikit.textfx). A widget's own
        # ``text_effect`` wins; failing that it inherits its parent's, so a
        # viewer that delegates its body to a child widget still animates as one
        # thing. Resolved here rather than at each draw_text so the lookup is
        # once per widget, not once per string.
        self._text_variant = getattr(widget, "text_effect", None) or text_variant
        # The region pointer operations (hover, press) test against, so they
        # match exactly what the Panel routes clicks and focus to. Defaults to the
        # visible rect clipped to the parent; a caller may override it.
        self._hit_rect = hit_rect if hit_rect is not None else _intersect(self._rect, self._clip)
        # Whether this widget currently holds the focus, resolved down the
        # parent chain (a widget is focused only if every container above it is
        # focused too). Interactive widgets read it to draw a focus cue; the
        # Panel layer owns the resolution so widgets never touch focus state.
        self._focused = focused
        # Backend clips this context pushed itself (e.g. draw_border's
        # interior clip); the Panel pops them when the widget's draw returns.
        self._pushed_clips = 0
        # Whether this subtree's surface fills composite at the backend's surface
        # opacity -- the base layout and a cover layer do; a floating overlay
        # (dialog, menu) draws in an opaque group and does not. Auto-ink reads it
        # to judge text against the colour actually on screen (_ink_background).
        self._translucent = translucent
        # The flat fills this context has painted, as (x0, y0, x1, y1, color) in
        # its own units: a text run drawn over one of them with that same bg is
        # over_fill without the widget saying so (see draw_text).
        self._fills: list[tuple[float, float, float, float, Any]] = []
        self._big_fills: list[tuple[float, float, float, float, Any]] = []

    def _auto_ink(self) -> bool:
        """Whether text here is lifted to a legible floor: the Panel's
        auto_ink, or this subtree's own ask (see ``_ink``)."""
        return self._ink or bool(getattr(self._panel, "auto_ink", False))

    def _text_style(self, style: Style, ink: bool = True, over_fill: bool = False) -> Style:
        """Resolve a Style for drawing/measuring *text*: the shared `_resolve`
        seam, plus a theme-driven default foreground. A text run that names no
        color inherits the theme's text color, the same way it inherits the
        pane background — so a light theme (dark text on a light surface) reads
        instead of falling through to the backend's hardcoded near-white. Only
        the text path defaults the foreground: primitives whose `fg` carries a
        different meaning (a scrollbar thumb / box-line color, where `None`
        selects the backend's own default) keep using `_resolve` directly."""
        panel = self._panel
        memo = key = None
        if panel is not None:
            # Every input this method reads is in the key, so a hit is the
            # value it would compute; a row of a file list draws the same few
            # styles over and over, and each resolve built new Style objects.
            theme = panel.theme
            key = ("text", style, ink, over_fill, None if theme is None else theme.text,
                   self._auto_ink(), self._background, id(self._caps),
                   self._ink_veil())
            memo = getattr(panel, "_style_memo", None)
            hit = memo.get(key) if memo is not None else None
            if hit is not None:
                return hit
        resolved = self._text_style_uncached(style, ink, over_fill)
        if memo is not None:
            if len(memo) >= _STYLE_MEMO_MAX:
                memo.clear()
            memo[key] = resolved
        return resolved

    def _text_style_uncached(self, style: Style, ink: bool, over_fill: bool = False) -> Style:
        if style.fg is None and self._panel is not None and self._panel.theme is not None:
            style = replace(style, fg=self._panel.theme.text)
        resolved = self._resolve(style)
        # Opt-in auto-ink: with the final foreground and its opaque background both
        # known, lift the foreground to a weight-aware legibility floor. Floor-only
        # (a color that already reads is returned unchanged) and skipped when there
        # is no concrete background to contrast against — including a transparent
        # fill, where the glyphs land on whatever a widget painted underneath and
        # that widget owns the contrast (e.g. a cursor row that strokes an outline
        # over its own fill).
        if (ink and self._panel is not None and self._auto_ink()
                and resolved.fg is not None and resolved.bg is not None
                and not is_transparent(resolved.fg) and not is_transparent(resolved.bg)):
            inked = self._ink_for(resolved.fg, resolved.bg, _auto_ink_target(resolved.attr))
            if inked != resolved.fg:
                resolved = replace(resolved, fg=inked)
        # Don't repaint a background the pane already filled: on a compositing
        # backend, draw the glyphs over it transparently. Repainting it would
        # (1) double-blend under a fading layer — the pane's fill and this one
        # compound to 1-(1-a)^2 instead of a, so text backgrounds bloom to ~0.75
        # while the pane is at 0.5 — and (2), being one base-unit tall, clip a
        # taller font's descender under the next stacked element. Auto-ink above
        # already read the concrete bg for contrast, so nothing is lost. A grid
        # backend can't composite (each cell has one bg), so it keeps the fill.
        # REVERSE is excluded: it *swaps* fg/bg in the backend, so a transparent
        # bg would become a transparent foreground — invisible glyphs on the
        # reversed fill (the "Reverse label" showing as a blank rectangle).
        # The same goes for a fill the widget painted itself and says so
        # (``over_fill``).
        if (resolved.bg is not None and (resolved.bg == self._background or over_fill)
                and not is_transparent(resolved.bg)
                and not (resolved.attr & TextAttribute.REVERSE)
                and self._caps.supports("transparency")):
            resolved = replace(resolved, bg=TRANSPARENT)
        return resolved

    @property
    def surface_opacity(self) -> float:
        """How opaque this context's flat fills are over the scene behind them:
        the backend's surface opacity where they composite over a wallpaper,
        else ``1.0`` (no scene, a grid backend, or a floating overlay drawn in an
        opaque group). A widget that marks something on its surface -- a search
        hit -- reads it to make the mark firmer where the scene shows through
        and would otherwise swallow it."""
        veil = self._ink_veil()
        return 1.0 if veil is None else veil[0]

    def _note_fill(self, x0: float, y0: float, x1: float, y1: float, bg: Any) -> None:
        """Remember a flat fill for _painted_under. A large one - a quarter of
        the context or more: a page, a pane's ground - is kept apart, so the
        many small fills after it (a terminal's rows) never push it out: a row
        far down was else judged not on its ground, and its text drew a second
        coat of the ground's colour behind it on a translucent surface."""
        rect = self._rect
        if (x1 - x0) * (y1 - y0) * 4 >= rect.w * rect.h > 0:
            fills = self._big_fills
            if len(fills) >= _BIG_FILL_MEMORY:
                del fills[0]
        else:
            fills = self._fills
            if len(fills) >= _FILL_MEMORY:
                del fills[0]
        fills.append((x0, y0, x1, y1, bg))

    def _adopt_surface(self, x: float, y: float, w: float, h: float, bg: Any) -> None:
        """Take an opaque fill that covers this whole context as its background
        (puikit#88): a widget that paints its own surface -- a dialog's
        ``draw_box(0, 0, *ctx.size_units, ..., hints={"fill": True})`` -- has said
        what colour lies under everything it draws next, so a ``bg=None`` style
        and a child drawn without a "bg" hint inherit that colour, as they would
        a layer's "bg" hint. Without it a character grid painted such text on
        the terminal's default colour -- dark bands across the dialog -- while a
        compositing backend hid the bug by drawing the glyphs transparently.

        Only a fill of the whole context counts - a row highlight or a gauge
        never does - and a later whole fill replaces an earlier one, as it does
        on screen. A translucent fill is not a surface: what shows through it
        is not its colour."""
        if bg is None or (len(bg) == 4 and bg[3] < 255):
            return
        rect = self._rect
        if (x <= _COVER_EPS and y <= _COVER_EPS
                and x + w >= rect.w - _COVER_EPS and y + h >= rect.h - _COVER_EPS):
            self._background = (bg[0], bg[1], bg[2])

    def _painted_under(self, x: float, y: float, bg: Any) -> bool:
        """Whether a fill of ``bg`` this context painted lies under a text run
        starting at (x, y): a widget that fills a bar or a code row and then draws
        its text with the same bg (the common way to say "this text sits on
        that") need not also pass ``over_fill``."""
        cy = y + 0.5
        for fills in (self._fills, self._big_fills):
            for x0, y0, x1, y1, color in reversed(fills):
                if color == bg and x0 <= x < x1 and y0 <= cy < y1:
                    return True
        return False

    def _ink_veil(self) -> "tuple[float, Color] | None":
        """How a translucent surface fill is seen, for auto-ink: ``(opacity,
        behind)`` when this context's fills composite at a surface opacity below 1
        over a wallpaper, else ``None``. ``behind`` is the theme's page
        background, the backdrop a scene is drawn over and the best single-colour
        estimate of what shows through."""
        if not self._translucent or self._panel is None:
            return None
        backend = self._backend
        opacity = getattr(backend, "surface_opacity", 1.0)
        if opacity >= 1.0 or not getattr(backend, "has_wallpaper", False):
            return None
        if not self._caps.supports("transparency"):
            return None
        theme = self._panel.theme
        behind = theme.surface_bg("content") if theme is not None else None
        if behind is None:
            return None
        return (opacity, behind)

    def _ink_for(self, fg: Color, bg: Color, target: float) -> Color:
        """``fg`` inked for a run on the fill ``bg``: against the declared fill
        first, then -- where the fill is translucent over a scene -- floored again
        against the fill as seen, keeping the declared fill's polarity. The second
        pass only ever strengthens the first: the scene behind is estimated (the
        page background), and on a dark fill that estimate is darker than a bright
        patch of scene, so judging by it alone loosened light-on-dark text."""
        inked = legible_ink(fg, bg, target)
        seen = self._ink_background(bg)
        if seen != (bg[0], bg[1], bg[2]):
            inked = legible_ink(inked, seen, target, pole_from=bg)
        return inked

    def _ink_background(self, bg: Color) -> Color:
        """The background auto-ink judges a text run against: the declared fill,
        or -- where that fill is translucent over a scene -- the fill as it is
        seen, mixed toward what shows through by ``1 - opacity``. A white chrome
        bar at 0.6 over dark water reads as a light gray, and text inked for white
        came out faint on it. Only the judgement changes; the fill drawn is the
        declared colour."""
        veil = self._ink_veil()
        if veil is None:
            return bg
        opacity, behind = veil
        return _mix_rgb((bg[0], bg[1], bg[2]), behind, 1.0 - opacity)

    def _resolve(self, style: Style) -> Style:
        """The single seam every Style crosses before the backend sees it:
        styles without an explicit background inherit the pane's, and a font
        is folded down for backends that cannot render it (docs/font_system.md
        §6) — weight/slant become bold/italic attributes, the rest is dropped."""
        memo = getattr(self._panel, "_style_memo", None)
        if memo is None:
            return self._resolve_uncached(style)
        # A pure function of the style, the pane background and the capability
        # profile, so it is memoized on the Panel (see _text_style).
        key = ("resolve", style, self._background, id(self._caps))
        hit = memo.get(key)
        if hit is None:
            hit = self._resolve_uncached(style)
            if len(memo) >= _STYLE_MEMO_MAX:
                memo.clear()
            memo[key] = hit
        return hit

    def _resolve_uncached(self, style: Style) -> Style:
        bg = self._background if (self._background is not None and style.bg is None) else style.bg
        fg = style.fg
        folded = fold_font(style, self._caps)
        attr, font = folded.attr, folded.font
        if not self._caps.supports("transparency"):
            # No per-pixel compositing: flatten any RGBA color over the pane
            # background (bg over the pane, fg over the resolved bg) to the
            # opaque approximation the terminal can actually render.
            base = self._background
            bg = _composite(bg, base)
            fg = _composite(fg, bg or base)
        if (fg, bg, attr, font) == (style.fg, style.bg, style.attr, style.font):
            return style
        # replace() rather than Style(fg, bg, attr, font): every field this seam
        # does not touch (underline_color, and whatever is appended next) has to
        # survive it, and a positional rebuild silently drops them.
        return replace(style, fg=fg, bg=bg, attr=attr, font=font)

    @property
    def width(self) -> int:
        return int(self._rect.w)

    @property
    def height(self) -> int:
        return int(self._rect.h)

    @property
    def bleed(self) -> tuple[float, float, float, float]:
        """How far (left, top, right, bottom; base units) a widget may draw past
        its rect: the margin of the ``LayoutView`` it sits in, on the edges it
        lies against, and the margins further out on edges that line up.

        A margin places content, it does not clip it. A widget that scrolls
        (``bleeds = True``) lays its content out within its rect, but draws
        what scrolls past the rect's top or bottom on into the margin, and its
        scroll bar at the margin's outer edge, as a scrolled box's padding does
        on the web. Every other widget gets ``(0, 0, 0, 0)`` and is clipped to
        its rect as before."""
        return self._bleed

    @property
    def size_units(self) -> tuple[float, float]:
        """Exact extent in base units; fractional on pixel-aware backends."""
        return (self._rect.w, self._rect.h)

    @property
    def base_size(self) -> tuple[int, int]:
        """Pixel size of one base unit, as declared by the backend."""
        return self._backend.base_size

    @property
    def measure_epoch(self) -> int:
        """A number that changes whenever what this context measures may have
        changed: ``measure_text``, ``measure_line_height`` and
        ``font_metrics`` can answer differently once it moves, and cannot
        while it stays. It moves when the backend rebuilds its fonts (a new
        base font, the window moving to a monitor with another scale) and
        when ``puikit.text.set_wide_chars`` changes the widened set.

        A widget that keeps widths across frames keys them on it instead of
        guessing from probes, and measures again when it differs. The value
        read during a draw always belongs to the fonts that draw uses: the
        backend moves it on the UI thread before the redraw that follows a
        rebuild. Compare it for equality only; it says nothing on its own,
        and is 0 on a backend whose measures depend on the text alone."""
        return getattr(self._backend, "_measure_epoch", 0) + _text._measure_epoch

    @property
    def base_pixel_size(self) -> tuple[float, float]:
        """The *true physical* pixel size of one base unit, for aspect-sensitive
        math. Equals ``base_size`` on pixel backends; on a character grid
        ``base_size`` is ``(1, 1)`` but a cell is not square, so this reports the
        cell's real pixel dimensions. Read this (not ``base_size``) when the
        aspect ratio must be correct — e.g. fitting an image to the client area."""
        return self._backend.base_pixel_size

    @property
    def pixel_layout(self) -> bool:
        """True when the backend resolves layout at pixel granularity, so a
        widget that subdivides its own pane (a Splitter, a nested layout) may
        keep fractional base unit boundaries. False on a whole-unit backend
        (a character grid), where every boundary must snap to a whole base unit
        — a fractional pane origin/extent would round adjacent rows onto the
        same cell. Mirrors the Panel's own ``snap = not supports("pixel_layout")``
        rule so widgets resolve sub-layouts exactly as the top level does."""
        return self._caps.supports("pixel_layout")

    @property
    def vector_shapes(self) -> bool:
        """True when the backend renders true device pixels (rounded rects,
        hairlines, sub-unit insets). False on a character grid — including a grid
        handed a GUI profile for a test — where sub-unit padding and frame lines
        must collapse so content stays aligned to whole cells. Widgets read this
        only to drop pixel-only ornamentation; the visible-vs-grid drawing choice
        itself still lives in the Panel layer (round_rect, draw_*_mark)."""
        return self._caps.supports("vector_shapes")

    @property
    def tap_height(self) -> float:
        """The least height, in base units, of a part a finger taps (a row, a
        menu item, a button) - ``Backend.tap_height`` on a touch screen laid
        out in pixels, 0.0 everywhere else. Read it through
        ``widgets.base.control_height`` / ``tap_pitch``, which keep a widget's
        own height where it is taller."""
        return _tap_height(self._backend, self._caps, self._panel)

    @property
    def colored_underlines(self) -> bool:
        """True when an underline's rule can take a color of its own
        (``Style.underline_color``) rather than inking in ``fg``. True on the
        desktop GUI backends and in a terminal that is sent SGR 58; false under
        curses, on the web, and in a terminal whose SGR parser cannot be handed
        a sub-parameter safely.

        Read this the way ``images`` is read, and for the same reason — the
        fidelity reading of §5 in ``docs/rendering_system.md``: NOT to decide
        whether to underline — a style carrying a color it cannot have
        still draws its rule, in ``fg`` — but where the fallback should be
        something better than a colorless rule. A cursor cue that marks a row by
        ruling it in one accent has no cue left when every rule is the text
        color, and wants its other spelling instead.
        """
        return self._caps.supports("colored_underlines")

    def image_formats(self) -> frozenset[str]:
        """The file extensions this backend draws from a path — see
        :meth:`puikit.backend.Backend.image_formats`. Empty where the backend
        cannot draw images at all, so a caller that decodes its own pictures
        gets one consistent answer without branching on the capability first."""
        if not self._caps.supports("images"):
            return frozenset()
        return self._backend.image_formats()

    @property
    def images(self) -> bool:
        """True when the backend can draw real pixel images, so ``draw_image``
        renders a picture rather than falling back to the centered alt glyph.
        True on GUI backends and in a terminal that speaks an inline-image
        protocol (kitty / iTerm2 / sixel).

        Most widgets should NOT read this — ``ImageView`` states the intent and
        the Panel picks the fidelity. It exists for the case where the fallback
        should be something richer than one glyph: an image viewer, say, that
        would rather show a metadata card (format, dimensions, size) than a lone
        ``●`` when the terminal cannot show the picture itself."""
        return self._caps.supports("images")

    @property
    def animated(self) -> bool:
        """True when the backend drives per-frame animation ticks. A widget that
        drives its own motion (a busy spinner, a blinking caret) reads it to
        decide whether to register ticks via ``panel.request_animation_ticks``;
        on a still backend it just renders a single frame whenever the panel
        re-renders. This is broader than the ``animation`` capability (rich
        transitions): a TUI cannot composite a transition but its event loop can
        still wake on a timer, so ``animation_ticks`` alone is enough. The
        capability is resolved here, not by the widget."""
        return self._caps.supports("animation") or self._caps.supports("animation_ticks")

    @property
    def reduced_motion(self) -> bool:
        """True when the user has asked for decorative motion to be suppressed.

        Distinct from ``animated``, and both must be consulted: ``animated`` is
        what the backend *can* drive, this is what the user has asked it *not*
        to. A self-animating widget draws its **resting/final** frame when this
        is set — fully revealed text, a still spinner glyph — rather than
        freezing wherever it happened to be."""
        return self._panel.reduced_motion if self._panel is not None else False

    def animated_color(self, default: Any = None, key: Any = None) -> Any:
        """Current value of a color transition started on this widget via
        ``panel.animate(widget, hints={"transition": "color", ...})``, or
        ``default`` if none is running. The Panel interpolates between the
        ``from``/``to`` colors each frame and the widget draws with the result,
        so a row can settle from a highlight to its resting color the same way
        on TUI (palette-snapped per frame) and GUI — no branch on the backend.
        Pass ``key`` to read one of several colors animating on the widget."""
        if self._panel is None or self._widget is None:
            return default
        return self._panel.animated_color(self._widget, key=key, default=default)

    @property
    def native_menus(self) -> bool:
        """True when the backend owns an OS menu bar / context menus. A MenuBar
        widget reads it to know it should register the native bar and claim no
        in-window space, instead of rendering an in-window strip. The
        capability is resolved here, not by the widget."""
        return self._caps.supports("native_menus")

    @property
    def transparency(self) -> bool:
        """True when the backend composites per-pixel, so a translucent RGBA fill
        lays *over* what is already drawn instead of replacing it. A widget reads
        it to decide whether a translucent overlay (a hover wash, a scrim) is
        safe: on a character grid a fill writes opaque cells and would erase the
        text underneath, so such ornamentation is dropped there. The capability
        is resolved here, not by the widget."""
        return self._caps.supports("transparency")

    @property
    def wallpaper(self) -> bool:
        """True when something is drawn *behind* the UI for a surface to reveal (an
        animated scene / an image) and the backend can composite over it. A widget
        that paints its own full-surface page fill — a ``self_paint`` layer such as a
        full-window viewer — reads it to drop that fill, so the scene shows at *full*
        strength instead of being dimmed by one more surface. This is the self-painted
        counterpart of ``reveal_mode="transparent"`` on a Panel-filled slot (see
        ``Panel._wallpaper_transparent``), and is gated the same way: on the wallpaper
        *existing*, not on the surface opacity — so the page stays transparent even at
        ``opacity == 1``. False with no wallpaper and on a grid backend (nothing to
        show through), where the widget keeps filling opaquely."""
        return self._backend.has_wallpaper and self._caps.supports("transparency")

    @property
    def focused(self) -> bool:
        """True when this widget holds the keyboard focus. Interactive widgets
        use it to draw a focus cue (a reversed marker, a cursor); the value is
        resolved by the Panel/container chain, not by the widget."""
        return self._focused

    @property
    def hovered(self) -> bool:
        """True when the mouse pointer is over this widget's visible rect.
        Drives modern hover styling; resolved by pure geometry against the
        Panel's last pointer position, so widgets never track the mouse."""
        if self._panel is None:
            return False
        self._panel._note_pointer_region(self._hit_rect)
        if self._panel._pointer is None:
            return False
        px, py = self._panel._pointer
        return self._hit_rect is not None and self._hit_rect.contains(px, py)

    def hovered_in(self, w: float, h: float | None = None) -> bool:
        """True when the pointer is over the local sub-rect ``(0, 0, w, h)`` of
        this widget. A control that draws narrower than its slot (e.g. a checkbox
        or a field in a full-width ScrollView row) restricts its hover to the
        part it actually occupies, so the cue does not light up the empty space
        to its right. ``h`` defaults to the full widget height."""
        return self.pointer_in(0, 0, w, self._rect.h if h is None else h)

    def pointer_in(self, x: float, y: float, w: float, h: float) -> bool:
        """True when the pointer is over the local sub-rect ``(x, y, w, h)`` of
        this widget (and inside its clip). The general form of :meth:`hovered_in`
        for a cue that lives somewhere inside the widget — a splitter's grab
        zone, a gutter. Like every pointer read during draw it tells the Panel
        what this frame depends on: only the pointer crossing this sub-rect's
        edge needs a redraw (see :meth:`Panel.dispatch_event`)."""
        if self._panel is None:
            return False
        region = _intersect(Rect(self._rect.x + x, self._rect.y + y, w, h), self._clip)
        self._panel._note_pointer_region(region)
        p = self._panel._pointer
        return p is not None and region is not None and region.contains(p[0], p[1])

    @property
    def pointer(self) -> tuple[float, float] | None:
        """The pointer position in screen base units, or None — for a widget
        whose drawing follows the pointer *within* it (the hovered row of a
        list, the tab under it). Reading it marks this widget's whole visible
        rect as pointer-dependent: any move over it redraws. Prefer
        :attr:`hovered` / :meth:`pointer_in` when only "over or not" matters."""
        if self._panel is None:
            return None
        self._panel._note_pointer_region(self._hit_rect, follow=True)
        return self._panel._pointer

    def set_cursor(self, shape: str | None) -> None:
        """Ask for the mouse pointer shape over this widget, named with a CSS/X
        cursor name (``"text"``, ``"pointer"``, ``"not-allowed"``, ...). Call it
        during draw, usually gated on ``hovered`` (a text field requests
        ``"text"`` only while the pointer is over its editable area). One intent,
        resolved by the Panel: a capable backend sets a real OS cursor, others
        no-op. See ``Panel.request_pointer_shape``."""
        if self._panel is not None:
            self._panel.request_pointer_shape(shape)

    def request_pointer_motion(self, handler: Callable[[Event], bool],
                               region: tuple[float, float, float, float] | None = None) -> None:
        """Ask for bare pointer motion over this widget: while the pointer moves
        over its visible rect with no button held, ``handler`` gets the
        MOUSE_MOVE in widget-local coordinates and returns whether that wants
        a redraw. Call it during draw, every frame it applies. Hover styling
        needs none of this (``hovered`` is pure geometry); it is for a widget
        that passes motion on - a terminal reporting it to the program inside.
        Only the active modal layer's widgets (or the base's, with none open)
        receive it, the way every other event is routed. ``region`` (local
        x, y, w, h) widens or narrows where motion counts; by default it is the
        widget's visible rect."""
        if self._panel is None:
            return
        target = self._hit_rect
        if region is not None:
            # A region of the widget's choosing, in its local coordinates and
            # free to reach past its rect: a menu pulldown follows the pointer
            # over the bar it hangs from and over its parent popups.
            x, y, w, h = region
            target = Rect(self._rect.x + x, self._rect.y + y, w, h)
        self._panel._note_motion_target(target, (self._rect.x, self._rect.y), handler)

    @property
    def pressed(self) -> bool:
        """True while the active press both *began* inside this widget and the
        pointer is *still* over it — the held pressed state of an action control
        (a button, a tab title; docs/interaction_states.md §2). Read only by
        controls whose click is otherwise invisible; value/navigation controls
        ignore it. Resolved by geometry against the Panel's press anchor and
        current pointer, so the cue lights on press, clears if the pointer drags
        off (a cancel), and lights again if it returns — widgets never track the
        mouse button. Always False on a backend with no press/release events."""
        if self._panel is None:
            return False
        down = self._panel.press_down
        cur = self._panel._pointer
        self._panel._note_pointer_region(self._hit_rect)
        if down is None or cur is None or self._hit_rect is None:
            return False
        return (
            self._hit_rect.contains(down[0], down[1])
            and self._hit_rect.contains(cur[0], cur[1])
        )

    @property
    def caret_visible(self) -> bool:
        """Current on/off phase of the text caret blink. A field reads it when
        drawing its caret (via ``draw_caret``); the Panel owns the blink clock,
        so every blinking caret shares one phase. Always True on a still backend
        (a solid, non-blinking caret)."""
        return self._panel.caret_visible if self._panel is not None else True

    @property
    def panel(self) -> "Panel | None":
        """The owning Panel — the one API a widget talks to for layers
        (push_layer for a popup) and text input (request_text_input for IME).
        Captured by widgets during draw and used later in event handling."""
        return self._panel

    @property
    def screen_rect(self) -> tuple[float, float, float, float]:
        """This widget's absolute rect in base units (x, y, w, h). A widget
        uses it to position a popup layer under itself or to tell the backend
        where its text cursor is for the IME candidate window."""
        return (self._rect.x, self._rect.y, self._rect.w, self._rect.h)

    @property
    def theme(self) -> "Theme | None":
        return self._panel.theme if self._panel is not None else None

    @property
    def background(self) -> tuple[int, int, int] | None:
        """The pane background this context inherits (the resolved "bg" hint or
        surface-role color of the slot, else the parent's). A widget that paints
        its own colored fill reads it to pick a foreground that contrasts with
        whatever surface it landed on — so text stays legible under any theme,
        light or dark. An opaque fill the widget drew over its whole rect
        (``fill_rect``, or ``draw_box`` with the "fill" hint) becomes it from then
        on. ``None`` means no pane background was set (the backend default shows
        through)."""
        return self._background

    def ink(self, color: Color, *, on: Color | None = None, target: float = LC_BODY) -> Color:
        """Return ``color`` adjusted to stay legible on the surface it will paint
        on — ``on`` if given, else this pane's :attr:`background`. Floor-only: a
        color that already meets the APCA ``target`` (Lc) is returned unchanged,
        so a theme's designed hues are preserved wherever they already read and
        only lifted — hue kept, chroma spent minimally — where they would not.

        A widget that paints its own local fill (a selection tint, a highlight)
        passes that fill as ``on`` so its text contrasts against what is actually
        behind it, not the pane default. Pass ``target=LC_LARGE`` for large/bold
        chrome, ``LC_BODY`` for body text. See :func:`puikit.color.legible_ink`.
        """
        bg = on if on is not None else self._background
        if bg is None:
            return color  # no known background to contrast against; leave as-is
        return legible_ink(color, bg, target)

    def layout_context(self) -> "Any":
        """Build a LayoutContext matching this backend's capabilities, so a
        widget can resolve a nested puikit.layout Split against its own rect
        with the same base unit-vs-pixel rules the Panel uses for the top level,
        or measure a child the way it will draw. Capability resolution stays
        here, not in the widget."""
        return _layout_context(self._backend, self._caps, self._panel)

    def line_height(self, style: Style = DEFAULT_STYLE) -> float:
        """Row pitch of ``style``'s font in this pane's unit: one base unit for
        the grid font, more for a taller per-Style font. A stacked-text widget
        uses it to space its rows so a proportional/sized font does not overlap.
        The font is folded first, matching what draw_text will draw."""
        return self._backend.measure_line_height(self._resolve(style))

    def font_size(self, style: Style = DEFAULT_STYLE) -> float:
        """Resolved point size of ``style``'s font, in points. A widget derives a
        size relative to it (a heading scaled off the body) and keeps only the
        ratio — the absolute size stays the backend's. The font is folded first,
        matching what draw_text will draw, so a whole-unit backend reports the
        nominal base size and the same relative math runs everywhere."""
        return self._backend.measure_font_size(self._resolve(style))

    def font_metrics(self, style: Style = DEFAULT_STYLE) -> FontMetrics:
        """Ascent/descent of ``style``'s font in this pane's unit (base units).
        A widget that lays several fonts on one row sizes the row to
        ``max(ascent)+max(descent)`` and draws each run with ``draw_text_baseline``
        at ``row_top + max(ascent)`` so their baselines line up. The font is
        folded first, matching what draw_text will draw."""
        return self._backend.font_metrics(self._resolve(style))

    def measure_text(self, text: str, style: Style = DEFAULT_STYLE) -> float:
        """Displayed width of ``text`` in this pane's unit (base units;
        fractional on GUI), so a widget can center, right-align, or wrap
        proportional text against its pane size. Whole-unit backends count
        columns; the font is folded first, matching what draw_text will draw."""
        if style is DEFAULT_STYLE:
            # The common case - a file list measures every name, every frame,
            # in the default style - skips the two Style hashes of the general
            # path (the resolve memo here and the backend's own memo), which
            # were a tenth of a file list's Python pass on Windows (xefm#884).
            # Only a backend that counts its measure resets (_measure_epoch)
            # takes it: the width of default text follows the UI font, and the
            # count is how a font rebuild reaches this memo.
            memo = self._default_measures()
            if memo is not None:
                width = memo.get(text)
                if width is None:
                    width = self._backend.measure_text(text, self._resolve(style))
                    if len(memo) >= _STYLE_MEMO_MAX:
                        memo.clear()
                    memo[text] = width
                return width
        return self._backend.measure_text(text, self._resolve(style))

    def _default_measures(self) -> "dict[str, float] | None":
        """The Panel's memo of default-style widths, emptied when the backend's
        measures change; None when the backend does not count its resets or
        there is no Panel. (The default style has no font for the capability
        fold to change, and its background does not change its width.)"""
        panel = self._panel
        epoch = getattr(self._backend, "_measure_epoch", None)
        if panel is None or epoch is None:
            return None
        epoch += _text._measure_epoch   # measure_epoch, without the second getattr
        if getattr(panel, "_default_measure_stamp", None) != epoch:
            panel._default_measure_stamp = epoch
            panel._default_measure_memo = {}
        return panel._default_measure_memo

    def draw_text(self, x: float, y: float, text: str, style: Style = DEFAULT_STYLE,
                  *, ink: bool = True, anim_key: Any = None, over_fill: bool = False) -> None:
        # ``over_fill=True`` says the widget has already filled the run's
        # background with ``style.bg`` (a code block's row-wide panel, a table
        # band): auto-ink still reads that colour, but a compositing backend does
        # not paint it again behind the glyphs -- over a translucent surface the
        # second coat made the text's box denser than the rest of the fill.
        #
        # ``ink=False`` opts this run out of auto-ink (see Panel.auto_ink): the
        # color is drawn exactly as given, for text whose palette a widget owns
        # deliberately — syntax highlighting, a color legend — and does not want
        # normalized to a contrast floor.
        #
        # ``anim_key`` identifies this run's *content* to the arriving-text effect
        # (puikit.textfx), for a widget whose content arrives while the widget
        # itself stays on screen — a log stream. Almost no widget needs it: the
        # default trigger animates a widget's text when the widget appears, which
        # covers panes, dialogs and viewers. Pass a value that INCREASES
        # monotonically over the widget's lifetime and never repeats (an absolute
        # line number, not a row index — a row index shifts when the buffer is
        # trimmed, and old lines would animate again). See _text_key_start.
        # Gate on the exact (possibly fractional) extent and let the
        # backend's clip rect cut the overflow: a pane squeezed to 0.97
        # base units by pixel rounding must still render its row 0, clipped at
        # the pane edge, not drop it. y may be fractional and is allowed to
        # start within one unit above the pane (a row mid-scroll off the top,
        # e.g. ListView's smooth scroll): its visible part is clipped in. x may
        # be fractional too (a few pixels of sub-unit padding on a pixel backend);
        # the slice math is taken in whole cells so truncation stays grid-safe.
        # A widget that may draw into the margin around it (``bleed``) draws
        # its text there too.
        bleed_l, bleed_t, bleed_r, bleed_b = self._bleed
        if not -1 - bleed_t < y < self._rect.h + bleed_b:
            return
        if not over_fill and style.bg is not None and self._painted_under(x, y, style.bg):
            over_fill = True
        # Arriving-text effect (puikit.textfx). Applied here, at the single seam
        # every widget's text passes through, which is why a widget needs no code
        # to take part. Before the clip/slice below, so the effect transforms the
        # whole run rather than a truncated view of it.
        resolved = self._text_style(style, ink=ink, over_fill=over_fill)
        source = text
        grid = grid_aligned(resolved.font)
        if self._panel is not None:
            text = self._panel._text_transform(
                self._widget, text, anim_key, self._text_variant, grid=grid,
                row=math.floor(y))
        if resolved.font is not None:
            # Proportional / sized flow text: a character is not one base unit
            # wide, so slicing by ceil(width) columns would chop trailing glyphs
            # that still fit. Hand the whole run to the backend and let the pane
            # clip rect trim it at the exact pixel edge instead.
            if not grid and text is not source:
                # Mid-reveal on a proportional run. The effect handed back one
                # glyph per source character, so each is positioned by measuring
                # the REAL text rather than by where the drawn string puts it —
                # the only way a gap can hold its place when no glyph matches a
                # proportional character's advance.
                self._draw_measured(x, y, source, text, resolved)
                return
            if text:
                self._backend.draw_text(self._rect.x + x, self._rect.y + y, text, resolved)
            return
        if x < -bleed_l:
            text = text[int(math.ceil(-bleed_l - x)):]
            x = -bleed_l
        text = text[: max(0, math.ceil(self._rect.w + bleed_r - x))]
        if not text:
            return
        self._backend.draw_text(self._rect.x + x, self._rect.y + y, text, resolved)


    def _draw_measured(self, x: float, y: float, source: str, shown: str,
                       style: Style) -> None:
        """Draw an index-aligned reveal frame on a **proportional** run, placing
        every visible piece at the x its character will finally occupy.

        ``shown[i]`` is the glyph for ``source[i]``: the character itself, a
        substitution (a flash block, a scramble glyph), or ``textfx.HIDDEN`` for
        one not yet revealed. Runs of untouched characters are drawn together;
        every substitution is drawn alone, because its own advance differs from
        the character it stands in for and would otherwise shift the rest of its
        run. Hidden positions are simply not drawn — the gap needs no placeholder
        because nothing after it depends on the drawn string's width.

        Prefix widths are measured once per call and cached across frames: a
        reveal redraws the same string ~15 times, and measuring a growing prefix
        (which is how kerning is honored — see ``puikit.text.elide``) is the
        expensive part.
        """
        widths = self._panel._prefix_widths(source, style) if self._panel else None
        if widths is None:
            widths = [0.0]
            for i in range(1, len(source) + 1):
                widths.append(self._backend.measure_text(source[:i], style))
        bx, by = self._rect.x + x, self._rect.y + y
        i, n = 0, len(source)
        while i < n:
            ch = shown[i]
            if ch == textfx.HIDDEN:
                i += 1
                continue
            if ch == source[i]:
                j = i
                while j < n and shown[j] == source[j]:
                    j += 1
                self._backend.draw_text(bx + widths[i], by, source[i:j], style)
                i = j
            else:
                self._backend.draw_text(bx + widths[i], by, ch, style)
                i += 1

    def draw_text_baseline(self, x: float, baseline_y: float, text: str,
                           style: Style = DEFAULT_STYLE, *, ink: bool = True,
                           over_fill: bool = False) -> None:
        """Draw ``text`` with its baseline at ``baseline_y`` (this pane's unit)
        instead of positioning by the top of the line box. A widget that mixes
        fonts on one row reads each font's ``font_metrics``, sizes the row, and
        draws every run at the same baseline so they align. Whole-run, unsliced
        (the pane clip trims overflow) — the proportional/mixed-font path, not
        the grid path. ``ink`` and ``over_fill`` match ``draw_text``."""
        if not text:
            return
        resolved = self._text_style(style, ink=ink, over_fill=over_fill)
        self._backend.draw_text_baseline(
            self._rect.x + x, self._rect.y + baseline_y, text, resolved
        )

    def draw_box(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        """A box at (x, y, w, h); filled with ``style.bg`` under the "fill"
        hint. A filled box over the whole context is its background from then
        on (see :attr:`background`)."""
        self._backend.draw_box(
            self._rect.x + x, self._rect.y + y, w, h, self._resolve(style), hints
        )
        if hints and hints.get("fill"):
            self._adopt_surface(x, y, w, h, style.bg)

    def draw_border(
        self, style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None
    ) -> None:
        """Box around the widget's exact extent, framing it. Unlike draw_box
        with width/height (whole base units), this covers fractional edges on
        pixel-layout backends, so adjacent widgets meet without gaps.

        The frame owns its outline, so everything drawn afterwards on this
        context (text, children) is clipped to the interior: the box's stroke
        is one device pixel on pixel-layout backends and one base unit on whole-unit
        backends, and the content clip is inset by exactly that, at pixel
        granularity. Content can fill right up to the inner edge of the frame
        but never paints over the frame line itself."""
        self._backend.draw_box(
            self._rect.x, self._rect.y, self._rect.w, self._rect.h, self._resolve(style), hints
        )
        # Inset the content region by the stroke width: one device pixel on
        # pixel-layout backends, one whole base unit on whole-unit backends.
        if self._caps.supports("pixel_layout"):
            cw, ch = self._backend.base_size
            ix = 1.0 / cw if cw else 0.0
            iy = 1.0 / ch if ch else 0.0
        else:
            ix = iy = 1.0
        interior = Rect(
            self._rect.x + ix, self._rect.y + iy,
            max(0.0, self._rect.w - 2 * ix), max(0.0, self._rect.h - 2 * iy),
        )
        clip = _intersect(self._clip, interior)
        if clip is None:
            clip = Rect(interior.x, interior.y, 0.0, 0.0)
        self._backend.push_clip(clip.x, clip.y, clip.w, clip.h)
        self._clip = clip
        self._pushed_clips += 1

    def _close(self) -> None:
        """Pop any backend clips this context pushed (see draw_border).
        Called by the Panel once the widget's draw returns."""
        for _ in range(self._pushed_clips):
            self._backend.pop_clip()
        self._pushed_clips = 0

    def draw_scrollbar(
        self, x: int, y: int, h: int, pos: float, ratio: float,
        style: Style = DEFAULT_STYLE, orientation: str = "vertical",
        surface: tuple[int, int, int] | None = None,
    ) -> None:
        # Scrollbar colors are theme tokens, not the pane background: fill the
        # thumb (fg) and track (bg) from the theme when the caller leaves them
        # unset, and hand the backend the explicit colors. Routing through
        # _resolve instead would inject the pane background as the track — which,
        # now that the backend paints the track from style.bg, would make the
        # groove vanish into the surface. A caller may still override either.
        # ``orientation`` selects a vertical (default) or horizontal bar.
        theme = self._panel.theme if self._panel is not None else None
        fg = style.fg
        bg = style.bg
        if theme is not None:
            if fg is None:
                fg = getattr(theme, "scrollbar_thumb", None)
            if bg is None:
                bg = getattr(theme, "scrollbar_track", None)
        self._backend.draw_scrollbar(
            self._rect.x + x, self._rect.y + y, h, pos, ratio,
            Style(fg=fg, bg=bg, attr=style.attr), orientation, surface,
        )

    def draw_icon(
        self,
        x: int,
        y: int,
        icon_name: str,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        if self._caps.supports("icons"):
            self._backend.draw_icon(
                self._rect.x + x, self._rect.y + y, icon_name, self._resolve(style)
            )
            return
        hints = hints or {}
        fallback = hints.get("fallback_text") or ICON_TEXT_FALLBACKS.get(icon_name, "?")
        self.draw_text(x, y, fallback, style)

    def draw_image(
        self, x: int, y: int, source: Any, hints: dict[str, Any] | None = None
    ) -> None:
        """``source`` is a path the backend opens, or a
        :class:`~puikit.image.RasterImage` of pixels the caller already decoded.
        Both reach the fallback below identically — the alt glyph does not care
        where the picture would have come from."""
        if self._caps.supports("images"):
            self._backend.draw_image(self._rect.x + x, self._rect.y + y, source, hints)
            return
        # Fallback for backends without images (TUI): the picture is replaced
        # by a single glyph — the "alt" emoji — centered in the footprint, so
        # the image still reads as a mark on the grid. Without an explicit alt,
        # a neutral "●" stands in. The widget never branches on capability.
        from .text import display_width

        hints = hints or {}
        # The glyph lives on the whole-unit grid, so snap the (possibly
        # fractional) origin and extent to cells. A caller may pass a float
        # x/y (e.g. a centered icon).
        x, y = int(x), int(y)
        w = int(hints.get("w", self.width - x))
        h = int(hints.get("h", self.height - y))
        if w <= 0 or h <= 0:
            return
        glyph = hints.get("alt") or "●"
        gx = x + max(0, (w - display_width(glyph)) // 2)
        gy = y + h // 2
        self.draw_text(gx, gy, glyph)

    def draw_scene_view(self, view: Any, fallback: str = "", style: Style = DEFAULT_STYLE) -> bool:
        """Show ``view`` (a :class:`~puikit.widgets.SceneView`) over this whole
        widget: the backend draws it on the GPU in a surface of its own, under
        the UI, and leaves this rect of the UI transparent so it shows. Returns
        whether it is drawn; without the ``scene_view`` capability ``fallback``
        is written in the middle instead, and False comes back."""
        if self._caps.supports("scene_view"):
            r = self._rect
            self._backend.draw_scene_view(r.x, r.y, r.w, r.h, view)
            return True
        self.fill_rect(0, 0, self._rect.w, self._rect.h, style)
        if fallback:
            from .text import display_width
            x = max(0, (self.width - display_width(fallback)) // 2)
            self.draw_text(x, self.height // 2, fallback, style)
        return False

    def fill_rect(
        self, x: float, y: float, w: float, h: float, style: Style = DEFAULT_STYLE,
        *, opacity: float | None = None,
    ) -> None:
        """Fill a rect with ``style.bg``. ``opacity`` is the least opacity the fill
        keeps under translucent surfaces (see ``Backend.fill_rect``) — for a mark,
        such as a selection, that the background must not wash out. An opaque
        fill over the whole context is its background from then on (see
        :attr:`background`)."""
        # Named to the backend only while the surfaces are translucent: an opaque
        # surface paints every fill opaque anyway, and a backend written before
        # the keyword (a test double, another app's) keeps working.
        resolved_bg = style.bg
        if resolved_bg is not None and not is_transparent(resolved_bg) and w > 0 and h > 0:
            self._note_fill(x, y, x + w, y + h, resolved_bg)
        if opacity is None or getattr(self._backend, "surface_opacity", 1.0) >= 1.0:
            self._backend.fill_rect(
                self._rect.x + x, self._rect.y + y, w, h, self._resolve(style)
            )
        else:
            self._backend.fill_rect(
                self._rect.x + x, self._rect.y + y, w, h, self._resolve(style),
                opacity=opacity,
            )
        self._adopt_surface(x, y, w, h, resolved_bg)

    def draw_block(self, key: Any, x: float, y: float, size: "tuple[float, float]",
                   build: "Callable[[Any], None]") -> None:
        """Draw a *block*: what ``build`` draws, at (``x``, ``y``), recorded the
        first time and drawn as recorded after, for something a widget draws
        the same way again and again - a terminal's row, a list's row.

        ``build(b)`` draws the block through ``b``, which is this context with
        its coordinates from the block's top-left: every call that draws at
        (x, y) (``fill_rect``, ``draw_text``, ``round_rect``, ``draw_box``...)
        moved, anything else (measuring, the theme) as it is. A group, an
        animation or a clip left open make it a block built every time. ``size`` is the
        block's extent. ``key`` names its content: two calls with equal keys
        (from this widget, under the same theme and sizes) must draw the same
        thing, so everything the drawing depends on belongs in it (and it
        must be hashable; one that is not is built every time). Colours,
        styles, fonts and sizes may mix freely within a block.

        What is drawn is always what ``build`` would draw there; a backend
        decides how (its own ``draw_block``: replaying the calls, or something
        it kept of them), and a block it cannot do better with is drawn as
        plain calls. ``build`` runs every time while the block is not wholly
        inside this context, or while the arriving-text effect is running on
        the widget (both change what its runs draw as)."""
        w, h = size
        panel = self._panel
        rect = self._rect
        inside = 0.0 <= x and x + w <= rect.w + 1e-6 and 0.0 <= y and y + h <= rect.h + 1e-6
        if panel is None or not inside or not panel._text_unchanged(self._widget, self._text_variant):
            build(_BlockPen(self, x, y))
            return
        stamp = panel._block_stamp(self)
        if stamp != panel._blocks_stamp:
            panel._blocks_stamp = stamp
            panel._blocks_gen += 1
        blocks = _widget_blocks(self._widget, panel)
        if blocks is None:                     # nowhere to keep them (__slots__)
            build(_BlockPen(self, x, y))
            return
        full = (self._background, self._translucent, key)
        try:
            block = blocks.pop(full, None)
        except TypeError:                      # a key that cannot be one
            build(_BlockPen(self, x, y))
            return
        if block is not None and not block.replayable:
            blocks[full] = block
            build(_BlockPen(self, x, y))
            return
        recorded = block is None
        if recorded:
            block = self._record_block(x, y, w, h, build)
            if len(blocks) >= _BLOCK_MEMORY:
                del blocks[next(iter(blocks))]
        elif BLOCK_CHECK:
            panel._block_draws += 1
            if panel._block_draws % BLOCK_CHECK == 0:
                fresh = self._record_block(x, y, w, h, build)
                if fresh.ops != block.ops:
                    _report_stale_block(self._widget, key, block, fresh)
                    block = fresh
        blocks[full] = block                   # the most recently drawn last
        ax, ay = rect.x + x, rect.y + y
        draw = getattr(self._backend, "draw_block", None)
        if not block.replayable:
            block.expand(self._backend, ax, ay)   # its raw calls in their places
        elif draw is not None:
            draw(block, ax, ay)
        else:
            block.expand(self._backend, ax, ay)
        if recorded:
            return                             # its build noted its fills already
        for x0, y0, x1, y1, bg in block.fills:
            self._note_fill(x + x0, y + y0, x + x1, y + y1, bg)
        for sx, sy, sw, sh, bg in block.surfaces:
            self._adopt_surface(x + sx, y + sy, sw, sh, bg)

    def _record_block(self, x: float, y: float, w: float, h: float,
                      build: "Callable[[Any], None]") -> "_Block":
        """Run ``build`` here with the backend's drawing calls captured, from
        the block's top-left (draw_block)."""
        real = self._backend
        capture = _BlockCapture(real, self._rect.x + x, self._rect.y + y)
        noted: list = []
        offered: list = []
        note = self._note_fill
        adopt = self._adopt_surface
        self._note_fill = lambda *f: (noted.append(f), note(*f))
        self._adopt_surface = lambda *f: (offered.append(f), adopt(*f))
        self._backend = capture
        try:
            build(_BlockPen(self, x, y))
        finally:
            self._backend = real
            del self._note_fill
            del self._adopt_surface
        fills = tuple((x0 - x, y0 - y, x1 - x, y1 - y, bg) for x0, y0, x1, y1, bg in noted)
        surfaces = tuple((sx - x, sy - y, sw, sh, bg) for sx, sy, sw, sh, bg in offered)
        # A clip left pushed (or popping one from outside) would reach past it.
        replayable = capture.replayable and capture.clips == 0
        return _Block(tuple(capture.ops), (w, h), fills, replayable, surfaces)

    def fill_mark(self, x: float, y: float, w: float, h: float, color: Color) -> None:
        """Fill a *mark* -- a selection, a search hit -- behind text about to be
        drawn over it in ``color`` (which that text then need not paint again, see
        draw_text). Like ``fill_rect``, but over a scene the mark keeps
        :data:`MARK_OPACITY` instead of fading with the surfaces."""
        self.fill_rect(x, y, w, h, Style(bg=color),
                       opacity=MARK_OPACITY if self.surface_opacity < 1.0 else None)

    # --- modern control faces (vector on capable backends, grid otherwise) ----

    def round_rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        style: Style = DEFAULT_STYLE,
        radius: float | None = 4.0,
        hints: dict[str, Any] | None = None,
    ) -> None:
        """A rounded rectangle control face (button, field, mark box). On
        ``vector_shapes`` backends it draws real rounded corners; otherwise the
        rounding is dropped and the rect renders as a plain fill (hints
        ``fill``) and/or a box-drawing outline (``style.fg``), so a control
        reads correctly on a character grid too. ``radius`` is in device
        pixels; ``None`` means fully rounded (a circle/pill)."""
        style = self._resolve(style)
        hints = hints or {}
        if self._caps.supports("vector_shapes"):
            self._backend.draw_round_rect(
                self._rect.x + x, self._rect.y + y, w, h, radius, style, hints
            )
            return
        # Grid fallback: rounding is meaningless on whole cells.
        if hints.get("fill") and style.bg is not None:
            self._backend.fill_rect(self._rect.x + x, self._rect.y + y, w, h, Style(bg=style.bg))
        if style.fg is not None:
            iw, ih = round(w), round(h)
            if iw >= 2 and ih >= 2:
                self._backend.draw_box(
                    self._rect.x + x, self._rect.y + y, iw, ih, style, hints
                )

    def draw_hairline(
        self,
        x: float,
        y: float,
        length: float,
        *,
        vertical: bool = False,
        style: Style = DEFAULT_STYLE,
    ) -> None:
        """A thin separating line — the intent primitive for a rule, a column
        divider, or a menu / blockquote bar. This is where the visible-vs-grid
        choice is made, so a widget never branches on ``vector_shapes`` to pick
        it (mirroring :meth:`round_rect` and :meth:`draw_divider`):

        - ``vector_shapes`` backends stroke a **device-pixel-thin** ``fill_rect``;
        - grid backends draw the box-drawing run (``─`` / ``│``).

        The *across-axis* coordinate is the line's **centerline**; the *along-axis*
        coordinate is its start. So for a horizontal line ``x`` is the left end and
        ``y`` is the vertical center; for a vertical line ``y`` is the top and ``x``
        is the horizontal center. On a grid the glyph lands in the cell that
        centerline falls in (``int``), so passing ``cell + 0.5`` targets that cell.
        ``length`` is the extent in base units along the axis.

        The line color is ``style.fg`` (falling back to the theme divider color);
        pass a full ``Style`` to also set a cell background on the grid glyph.
        Callers wanting seamless multi-row vertical connection on a terminal pass
        an fg-only style so the glyphs sit on the default terminal background. For
        a *layout* Divider use :meth:`draw_divider`; this is the free-form
        companion for lines a widget positions itself."""
        color = style.fg
        if color is None:
            theme = self.theme
            color = theme.divider_color if theme is not None else (110, 110, 124)
        if self._caps.supports("vector_shapes"):
            bw, bh = self.base_size
            if vertical:
                lw = 1.0 / max(1, bw)
                self.fill_rect(x - lw / 2.0, y, lw, length, Style(bg=color))
            else:
                lh = 1.0 / max(1, bh)
                self.fill_rect(x, y - lh / 2.0, length, lh, Style(bg=color))
            return
        # Grid: the box-drawing run, in the cell the centerline falls in. Drawn
        # with ink=False — a divider is a structural line, not text; its color is
        # a deliberate subtle line color and must render exactly (and match the box
        # frame, which resolves without auto-ink), not be lifted to a text floor.
        n = max(1, int(round(length)))
        if vertical:
            # The along-axis start rounds as draw_text rounds a row, per row, so
            # a bar beside text that starts mid-cell lands on the text's rows
            # (int() put it a row above whenever y's fraction was >= .5).
            col = int(x)
            for row in range(n):
                self.draw_text(col, round(y + row), "│", style, ink=False)
        else:
            self.draw_text(x, int(y), "─" * n, style, ink=False)

    def draw_frame_divider(self, y: float, style: Style = DEFAULT_STYLE) -> None:
        """A horizontal rule spanning this context edge to edge that **connects
        into the surrounding box frame** — the separator under a dialog's title
        bar. Unlike :meth:`draw_hairline` (a free-floating rule a widget positions
        anywhere), this reaches both side borders and joins them, so it is the
        intent for splitting a framed surface into a header and a body. Like the
        other face primitives it owns the visible-vs-grid choice, so a widget never
        branches on ``vector_shapes`` to draw it:

        - a ``vector_shapes`` backend strokes a **device-pixel-thin** ``fill_rect``
          across the full width, meeting the frame's vertical strokes at both ends;
        - a grid backend draws the box-drawing run with left/right tee glyphs
          (``├`` … ``┤``) so the single-line frame stays continuous through the row.

        ``y`` is the row the rule sits in (grid) / its centerline (vector). The line
        color is ``style.fg`` (falling back to the theme popup-border / divider
        color); ``style.bg`` sets the surface behind the grid glyphs, which callers
        should pin to the dialog fill so the run doesn't sit on the layer's default
        (darker) background."""
        color = style.fg
        if color is None:
            theme = self.theme
            if theme is not None:
                color = getattr(theme, "popup_border", None) or theme.divider_color
            else:
                color = (110, 110, 124)
        if self.vector_shapes:
            _, bh = self.base_size
            lh = 1.0 / max(1, bh)
            wu = self.size_units[0]
            self.fill_rect(0.0, y - lh / 2.0, wu, lh, Style(bg=color))
            return
        # Grid: box-drawing run with tee ends so it fuses with the single-line
        # frame. Carry style.bg so the glyphs sit on the dialog surface, not the
        # layer's default fill (an fg-only style would paint a dark band on TUI).
        # ink=False: the rule is part of the frame — a structural line whose color
        # must match the box border exactly, not be lifted to a text contrast floor
        # (the box border resolves without auto-ink, so the rule must too).
        w = self.width
        if w < 2:
            return
        self.draw_text(0, int(y), "├" + "─" * (w - 2) + "┤", Style(fg=color, bg=style.bg), ink=False)

    def draw_focus_brackets(
        self,
        w: float,
        h: float,
        theme: "Theme",
        *,
        bg: tuple[int, int, int] | None = None,
        fg: tuple[int, int, int] | None = None,
    ) -> None:
        """Grid-only Outline-focus cue for a short whole-widget control
        (DropDown, ComboBox, TextEdit, a short text Button). The control reserves
        a padding column on each side, so a **bold** ``[`` and ``]`` are stamped
        there to frame the active field — the character-grid resolution of the
        accent focus ring vector backends draw (docs/interaction_states.md §6).

        A no-op on ``vector_shapes`` backends (they draw the real ring). The
        brackets sit on the control's vertically centered row; callers only
        invoke this where ``round_rect`` does *not* draw a box frame (a one-row
        field, or a text button under three rows), so the two cues never both
        fire. ``w`` is the *field* width in base units (not the whole slot), and
        ``bg`` is the field background so the brackets sit on the field, not a
        bare cell. ``fg`` is the bracket color and must **contrast that bg** — it
        defaults to the accent, but a control whose fill is *already* the accent
        (a primary button) passes a light color so the brackets never vanish
        accent-on-accent."""
        if self._caps.supports("vector_shapes"):
            return
        iw, ih = round(w), round(h)
        if iw < 2 or ih < 1:
            return
        ty = (ih - 1) // 2
        style = Style(fg=fg or theme.accent, bg=bg, attr=TextAttribute.BOLD)
        self.draw_text(0, ty, "[", style)
        self.draw_text(iw - 1, ty, "]", style)

    def draw_corner_brackets(
        self,
        w: float,
        h: float,
        style: Style = DEFAULT_STYLE,
        *,
        arm: float = 2.0,
        thickness: float = 1.0,
    ) -> None:
        """Mark a *region's* four corners with L-shaped brackets — the
        "tactical HUD" frame, as on a targeting reticle or a mission-select map.

        Distinct from :meth:`draw_focus_brackets`, which stamps ``[`` / ``]``
        around a one-row control: this frames a whole rectangular area (a pane, a
        viewport) by drawing only its corners, leaving the edges open. Open edges
        are the point — a full border boxes content in and costs a whole cell of
        width on a grid, while corners imply the frame at a quarter of the ink.

        ``arm`` is how far each leg runs from its corner, in base units;
        ``thickness`` is the stroke weight in device pixels on a vector backend
        (ignored on a grid, where a cell is the minimum).

        Resolved by capability, not backend:

        * ``vector_shapes`` — eight real strokes, sub-unit thin, so the frame is a
          hairline that does not disturb the layout.
        * character grid — one box-drawing glyph per corner (``┏ ┓ ┗ ┛``). A grid
          cannot draw a partial cell, so an arm of one cell *is* the corner glyph;
          longer arms extend it with line glyphs.

        Drawn *inside* the region's own rect, so it never bleeds into a
        neighbouring widget — a caller passes the size it was given.
        """
        if w < 2 or h < 2:
            return  # too small to read as a frame; drawing it would just be noise
        style = self._resolve(style)
        if self._caps.supports("vector_shapes"):
            bw, bh = self.base_size
            t = thickness / bh if bh else 0.02   # stroke weight in base units
            tw = thickness / bw if bw else 0.02
            # Legs are capped so at least one base unit of gap always survives
            # between opposite arms — an arm of half the span would let them meet
            # and close the frame into the solid border it exists to avoid.
            ah = min(arm, max(0.0, (w - 1.0) / 2.0))
            av = min(arm, max(0.0, (h - 1.0) / 2.0))
            fill = Style(bg=style.fg, fg=style.fg)
            for cx, cy, sx, sy in (
                (0.0, 0.0, 1.0, 1.0),            # top-left
                (w, 0.0, -1.0, 1.0),             # top-right
                (0.0, h, 1.0, -1.0),             # bottom-left
                (w, h, -1.0, -1.0),              # bottom-right
            ):
                hx = cx if sx > 0 else cx - ah
                self.fill_rect(hx, cy if sy > 0 else cy - t, ah, t, fill)
                vy = cy if sy > 0 else cy - av
                self.fill_rect(cx if sx > 0 else cx - tw, vy, tw, av, fill)
            return
        iw, ih = round(w), round(h)
        for x, y, glyph in (
            (0, 0, "┏"), (iw - 1, 0, "┓"), (0, ih - 1, "┗"), (iw - 1, ih - 1, "┛"),
        ):
            self.draw_text(x, y, glyph, style)
        # Extend the legs with line glyphs when the caller asked for a longer arm
        # than the corner cell itself. Clamped to half the span so opposite arms
        # can never meet and close the frame into a box.
        extra = int(arm) - 1
        if extra > 0:
            # ``(n - 3) // 2`` is the longest leg that still leaves a blank cell
            # between opposite arms: a leg reaching the midpoint would meet the
            # one coming back and close the frame into a solid border. (n - 2) // 2
            # is off by one at even sizes — the two arms end up adjacent, filling
            # the row edge to edge with no visible gap.
            for i in range(1, min(extra, (iw - 3) // 2) + 1):
                self.draw_text(i, 0, "━", style)
                self.draw_text(iw - 1 - i, 0, "━", style)
                self.draw_text(i, ih - 1, "━", style)
                self.draw_text(iw - 1 - i, ih - 1, "━", style)
            for i in range(1, min(extra, (ih - 3) // 2) + 1):
                self.draw_text(0, i, "┃", style)
                self.draw_text(0, ih - 1 - i, "┃", style)
                self.draw_text(iw - 1, i, "┃", style)
                self.draw_text(iw - 1, ih - 1 - i, "┃", style)

    def draw_check_mark(
        self, x: float, y: float, *, checked: bool, focused: bool, theme: "Theme",
        row_bg: tuple[int, int, int] | None = None, row_h: float = 1.0,
    ) -> None:
        """Draw a checkbox mark whose row band starts at (x, y), vertically
        centered in the ``row_h``-unit band. Vector backends get a rounded box —
        a neutral fill with a check when on; focus recolors the box border to the
        accent. Grid backends fall back to the ``[x]`` / ``[ ]`` text mark
        (reverse-video when focused). The caller reserves the same column slot
        either way, so the label aligns identically on every backend.

        Focus owns the border *color* (accent), "checked" owns the check glyph
        plus a neutral border emphasis when unfocused — one box, not a box plus a
        separate focus halo."""
        if not self._caps.supports("vector_shapes"):
            mark = "[x]" if checked else "[ ]"
            if focused:
                style = Style(fg=theme.button_text, bg=theme.accent)
            else:
                style = Style(fg=theme.text, bg=row_bg)
            self.draw_text(int(x), y, mark, style)
            return
        bx, by, w_u, h_u, side = self._mark_box(x, y, row_h)
        # Focus recolors the box border to the accent (no separate halo ring);
        # otherwise the border carries "checked" as a neutral emphasis.
        if focused:
            border = theme.accent
        else:
            border = theme.text if checked else theme.control_border
        self.round_rect(
            bx, by, w_u, h_u, Style(bg=theme.control_bg, fg=border),
            radius=max(2.0, side * 0.28), hints={"fill": True},
        )
        if checked:
            self._draw_check(bx, by, w_u, h_u, Style(fg=theme.text))

    def draw_radio_mark(
        self, x: float, y: float, *, selected: bool, focused: bool, theme: "Theme",
        row_bg: tuple[int, int, int] | None = None, row_h: float = 1.0,
    ) -> None:
        """Draw a radio mark whose row band starts at (x, y). Vector backends get
        a circle — with a filled neutral dot when selected — vertically centered
        in the ``row_h``-unit band; grid backends fall back to the ``(•)`` /
        ``( )`` text mark.

        Focus is shown by recoloring the *selected* circle to the accent (a radio
        is a group-level choice, and the selected circle is always present), not
        by a box around the group. On a grid the focused group reverses its
        selected mark."""
        if not self._caps.supports("vector_shapes"):
            mark = "(•)" if selected else "( )"
            if focused and selected:
                style = Style(fg=theme.button_text, bg=theme.accent)
            else:
                style = Style(fg=theme.text, bg=row_bg)
            self.draw_text(int(x), y, mark, style)
            return
        bx, by, w_u, h_u, side = self._mark_box(x, y, row_h)
        # Focus recolors the selected circle to the accent; otherwise neutral.
        if focused and selected:
            border = theme.accent
        else:
            border = theme.text if selected else theme.control_border
        self.round_rect(
            bx, by, w_u, h_u, Style(bg=theme.control_bg, fg=border),
            radius=None, hints={"fill": True},
        )
        if selected:
            dw, dh = w_u * 0.46, h_u * 0.46
            self.round_rect(
                bx + (w_u - dw) / 2.0, by + (h_u - dh) / 2.0, dw, dh,
                Style(bg=theme.text), radius=None, hints={"fill": True},
            )

    def draw_caret(
        self, x: float, y: float, *, height: float, theme: "Theme",
        glyph: str = " ", visible: bool = True, on: Color | None = None,
    ) -> None:
        """Draw a text caret whose top-left sits at (x, y), ``height`` base units
        tall. Vector backends get a thin vertical I-beam in the foreground color
        between glyphs (the ``theme.text`` color, not the accent — focus is
        carried by the field border, so the caret only marks the insertion point,
        docs/interaction_states.md §3). ``visible`` is the blink phase: when False
        the caret is not drawn this frame.

        Grid backends draw **nothing**: the backend already places the terminal's
        own hardware cursor at the focused field's caret (``request_text_input``,
        applied in ``present()``), so the native cursor — in the user's configured
        shape and blink — *is* the caret. Painting a reverse-video block over it
        would only fight the real cursor and ignore the user's terminal settings.

        ``on`` is the field's own fill. The caret is a fill, not a text run, so
        auto-ink never reaches it; given ``on``, it is inked the way the field's
        text is (floor-only, against the fill as seen), so a light theme text
        colour does not vanish into a light field the text itself was darkened
        for. It is a mark, not a surface: over a scene (translucent surfaces) it
        keeps :data:`MARK_OPACITY` - at the surface opacity a one-pixel line
        all but vanished (xefm#1019)."""
        if not visible:
            return
        if not self._caps.supports("vector_shapes"):
            # The terminal's own cursor is the caret: tell the backend the
            # colour that shows on this field, where it can set the cursor's
            # (OSC 12) - the terminal's own cursor colour vanished on a field
            # of its lightness (xefm#1019).
            set_color = getattr(self._backend, "set_caret_color", None)
            if set_color is not None:
                color = theme.text
                if on is not None and not is_transparent(on):
                    color = self._ink_for(color, on, LC_BODY)
                set_color(color)
            return
        if self._caps.supports("vector_shapes"):
            bw = self.base_size[0]
            w = 1.0 / bw if bw else 0.1  # ~one device pixel wide
            color = theme.text
            if on is not None and not is_transparent(on):
                color = self._ink_for(color, on, LC_BODY)
            self.fill_mark(x, y, w, height, color)

    def _mark_box(
        self, x: float, y: float, row_h: float = 1.0
    ) -> tuple[float, float, float, float, float]:
        """Geometry for a checkbox/radio mark box: a pixel-square, vertically
        centered in a ``row_h``-unit row band starting at ``y``, returned as
        (x, y, w, h) in base units plus the side length in device pixels. Square
        in pixels even though a base unit cell is taller than it is wide, so the
        box may be taller than one unit — callers that stack marks pass a
        ``row_h`` large enough to contain it (see RadioGroup). As a safety net the
        box is also capped to ``row_h`` so its rounded top/bottom are never
        clipped, even if a layout hands the widget a tighter row than it asked
        for."""
        bw, bh = self.base_size
        side, w_u, h_u = mark_box_units(bw, bh)
        max_side = row_h * bh * 0.96  # leave a hair of vertical margin
        if max_side > 0 and side > max_side:
            side = max_side
            w_u = side / bw if bw else 1.0
            h_u = side / bh if bh else 1.0
        return (x + 0.2, y + (row_h - h_u) / 2.0, w_u, h_u, side)

    def _draw_check(
        self, x: float, y: float, w: float, h: float, style: Style = DEFAULT_STYLE
    ) -> None:
        if self._caps.supports("vector_shapes"):
            self._backend.draw_check(
                self._rect.x + x, self._rect.y + y, w, h, self._resolve(style)
            )

    def draw_chevron(
        self, x: float, y: float, w: float, h: float, *,
        expanded: bool, style: Style = DEFAULT_STYLE,
    ) -> None:
        """Draw a disclosure chevron inscribed in the base-unit rect — a ``>``
        that rotates to ``⌄`` when ``expanded`` — stroked with ``style.fg``. The
        intent primitive for a tree / list expander mark:

        - a ``vector_shapes`` backend strokes crisp diagonals so the mark reads as
          UI chrome rather than a font character;
        - a grid backend draws **nothing** here — its caller keeps the ``▸``/``▾``
          glyph inline in the row's text so the mark truncates with the row's
          box-drawing connectors and lands on the cell grid.

        Vector-only, mirroring :meth:`draw_caret`: the caller reserves the same
        marker slot either way, so the label origin and the expander hit region
        are unchanged whichever path draws the mark."""
        if self._caps.supports("vector_shapes"):
            self._backend.draw_chevron(
                self._rect.x + x, self._rect.y + y, w, h, expanded, self._resolve(style)
            )

    def draw_polyline(
        self, x: float, y: float, points: "Iterable[float]", style: Style = DEFAULT_STYLE,
        *, width: float = 1.0,
    ) -> None:
        """Draw one open line through ``points``, stroked with ``style.fg``: a
        waveform, a graph, an envelope. ``points`` is flat - x0, y0, x1, y1,
        ... - in base units from (x, y); fewer than two points draw nothing.
        ``width`` is in device-independent pixels.

        - a ``vector_shapes`` backend strokes it as one path, however many
          points it has: far cheaper than a ``fill_rect`` a column;
        - a grid backend fills, in each column, the cells it passes through.

        A line that changes every frame is what it is made for. One that stays
        belongs in a :meth:`draw_block`, which keeps it from frame to frame."""
        pts = array("d", points)
        if len(pts) % 2:
            raise ValueError(f"points are x, y pairs: {len(pts)} numbers")
        if len(pts) < 4:
            return
        if self._caps.supports("vector_shapes"):
            self._backend.draw_polyline(
                self._rect.x + x, self._rect.y + y, pts, self._resolve(style), width)
            return
        if style.fg is None:
            return
        fill = Style(bg=style.fg)
        for col, (top, bottom) in _polyline_cells(x, y, pts).items():
            self.fill_rect(col, top, 1, bottom - top + 1, fill)

    def draw_divider(self, divider: "Any") -> None:
        """Render a layout Divider in this context's coordinates, mirroring
        the Panel's top-level divider drawing: a hairline on hairline-capable
        backends, box-drawing characters otherwise. The hairline/base unit choice
        is made here, so the hosting widget never branches on capability."""
        theme = self.theme
        color = theme.divider_color if theme is not None else (110, 110, 124)
        rect = divider.rect
        if self._caps.supports("hairline"):
            self.fill_rect(rect.x, rect.y, rect.w, rect.h, Style(bg=color))
            return
        # Box-drawing glyphs (│ / ─) must be drawn on the DEFAULT terminal
        # background (bg=None), so we go straight to the backend and skip the
        # pane-background inheritance that DrawContext.draw_text/_resolve would
        # apply. Terminals such as macOS Terminal.app render box-drawing
        # characters as seamless connected lines ONLY on the default background;
        # a custom cell background color forces the per-cell font glyph instead,
        # which leaves inter-line gaps where the terminal's line spacing shows
        # through. (Same character and attributes either way — only the cell
        # background decides whether the line connects.) This also matches the
        # Panel's top-level _draw_divider, which already draws on the default
        # background, so layout dividers and widget dividers render identically.
        style = Style(fg=color)
        ox, oy = self._rect.x, self._rect.y
        if divider.vertical:
            for row in range(int(rect.h)):
                self._backend.draw_text(int(ox + rect.x), int(oy + rect.y) + row, "│", style)
        else:
            self._backend.draw_text(int(ox + rect.x), int(oy + rect.y), "─" * int(rect.w), style)

    def draw_child(
        self,
        widget: Any,
        x: float,
        y: float,
        w: float,
        h: float,
        hints: dict[str, Any] | None = None,
        bleed: tuple[float, float, float, float] | None = None,
    ) -> tuple[float, float, float, float]:
        """Draw a child widget at (x, y, w, h) in this context's coordinates.

        The child is clipped to the intersection of its rect with all
        enclosing clips, and gets its own animation group, so a parent's
        transition cascades to children while children can also animate
        individually. A "bg" hint (or the theme color of a "surface" role)
        fills the child's pane; otherwise the parent's background is
        inherited.

        A child that declares ``bleeds = True`` may also draw past its rect
        (see :attr:`bleed`): by ``bleed`` if given (a ``LayoutView`` passes its
        margin), else by this context's own bleed on each edge the child lies
        against. Returns the child's bleed, so a container can route a click in
        it to the child."""
        hints = hints or {}
        rect = Rect(self._rect.x + x, self._rect.y + y, w, h)
        if self._panel is not None:
            rect = self._panel._interpolate_rect(widget, rect)
        if not getattr(widget, "bleeds", False):
            bleed = _NO_BLEED
        elif bleed is None:
            bleed = _edges_bleed(self._bleed, x, y, w, h, *self.size_units)
        outer = rect if bleed == _NO_BLEED else Rect(
            rect.x - bleed[0], rect.y - bleed[1],
            rect.w + bleed[0] + bleed[2], rect.h + bleed[1] + bleed[3])
        clip = _intersect(self._clip, outer)
        if clip is None:
            return bleed
        self._backend.begin_group(widget, rect)
        # The clip is set inside the group so GUI transforms carry it along.
        self._backend.push_clip(clip.x, clip.y, clip.w, clip.h)
        pane_bg = hints.get("bg")
        if pane_bg is None and "surface" in hints and self._panel is not None:
            pane_bg = self._panel.theme.surface_bg(hints["surface"])
        background = pane_bg if pane_bg is not None else self._background
        # Skip a redundant repaint: if the child's surface equals the background it
        # already sits on, filling it again is a no-op on an opaque frame — but under
        # an active background reveal it would dissolve the *same* surface twice, compounding
        # to 1-(1-a)^2 and dimming the animated scene more than a singly-filled
        # neighbour (a pane nested in a same-surface parent would show the wallpaper
        # thinner than the bare log beside it). A grid backend can't composite, so it
        # keeps the fill (each cell owns its bg). Mirrors the text-bg dedup in
        # _text_style.
        redundant = pane_bg == self._background and self._caps.supports("transparency")
        if pane_bg is not None and not redundant:
            self._backend.fill_rect(rect.x, rect.y, rect.w, rect.h, Style(bg=pane_bg))
        # A child is focused only if this context is focused and the parent
        # marked this child as its focused one (hints["focused"]).
        child_focused = self._focused and bool(hints.get("focused", False))
        child_ctx = DrawContext(
            self._backend, rect, self._caps,
            clip=clip, panel=self._panel, background=background,
            focused=child_focused, widget=widget,
            text_variant=self._text_variant,
            translucent=self._translucent,
            bleed=bleed,
            # Pointer work (hover, a row under the pointer) reaches the margin too.
            hit_rect=clip if bleed != _NO_BLEED else None,
            ink=self._ink or bool(hints.get("ink", False)),
        )
        widget.draw(child_ctx)
        child_ctx._close()
        self._backend.pop_clip()
        if self._panel is not None:
            self._panel._apply_group_effect(widget, rect)
        self._backend.end_group(widget)
        return bleed


_NO_BLEED = (0.0, 0.0, 0.0, 0.0)


def _edges_bleed(bleed, x, y, w, h, pw, ph, eps=1e-6):
    """A child's share of its parent's bleed: on each edge it lies against."""
    if bleed == _NO_BLEED:
        return _NO_BLEED
    left, top, right, bottom = bleed
    return (left if x <= eps else 0.0, top if y <= eps else 0.0,
            right if x + w >= pw - eps else 0.0, bottom if y + h >= ph - eps else 0.0)


def reach(rect: Rect, bleed: tuple[float, float, float, float]) -> Rect:
    """Where a child that may draw past its rect by ``bleed`` takes clicks."""
    if bleed == _NO_BLEED:
        return rect
    return Rect(rect.x - bleed[0], rect.y - bleed[1],
                rect.w + bleed[0] + bleed[2], rect.h + bleed[1] + bleed[3])


@dataclass
class _Slot:
    widget: Any
    rect: Rect
    hints: dict[str, Any] = field(default_factory=dict)
    z: int = 0
    # Optional geometry recompute for a size-anchored layer. A layer whose rect
    # is derived from the window size (an edge Drawer fills the cross-axis and
    # hugs an edge) passes a callable (sw, sh) -> Rect so its rect is refreshed
    # from the current backend size on every render, tracking window resizes;
    # plain centered/positioned layers leave it None and keep their fixed rect.
    reflow: Any | None = None
    # Whether this layer takes part in the modal event/focus stack. A normal layer
    # is interactive: the top-most interactive layer is the modal that owns events
    # and the focus leaf, and draws focused. A NON-interactive layer draws on top
    # (by its z) but is transparent to events and focus — e.g. a completion popup
    # that must sit above its dialog visually while the dialog keeps the keyboard.
    interactive: bool = True
    # The layer tree (layers only; the base's slots leave these alone). A layer
    # pushed with a parent is drawn above that parent and everything under it,
    # its z orders it among its siblings only, it is hidden with it and it goes
    # with it. ``seq`` keeps siblings of equal z in the order they were pushed.
    parent: "_Slot | None" = None
    children: list = field(default_factory=list)
    hidden: bool = False
    seq: int = 0
    # The window extent the rect was placed in (base units). A layer with no
    # reflow is placed again when the window's size changes (_refit_layer).
    sized_for: "tuple[float, float] | None" = None


class LayerGroup:
    """A node of the layer tree with nothing of its own to draw: what
    :meth:`Panel.push_layer_group` returns, to push layers under
    (``push_layer(..., parent=group)``) and to hide, show or remove together.
    An app groups the layers of one screen this way."""

    __slots__ = ("name",)

    def __init__(self, name: str = "") -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"LayerGroup({self.name!r})"


#: ``push_layer(parent=TOP_LEVEL)`` pushes at the top level of the layer tree
#: even while :meth:`Panel.set_default_layer_parent` names a group.
TOP_LEVEL = object()


# A non-compositing backend (a terminal) cannot draw a smooth transition, so the
# Panel plays every animation there as exactly TWO frames — one intermediate
# state, then the target — instead of a multi-frame crawl that, once snapped to
# the character grid, only ever reads as flicker (the "2-frame policy"). The
# frame budget below is what ``stepped`` animations consume: ``step`` 1 lands on
# 0.5 (intermediate), ``step`` 2 on 1.0 (target), after which the animation is
# done. Compositing backends ignore this and interpolate continuously by time.
_TUI_ANIM_STEPS = 2


def _anim_progress(anim: Any, now: float) -> float:
    """Progress 0..1 of an animation. A ``stepped`` (terminal) animation snaps
    to the 2-frame schedule; otherwise progress is continuous in wall-clock
    time. The animation channels share this so every kind steps in lockstep.

    An animation carrying an ``easing`` curve (see ``puikit.easing``) has it
    applied to the continuous case only. A stepped animation stays **linear on
    purpose**: its single intermediate frame exists to be visibly intermediate,
    and a sharp curve collapses it onto the target — ``ease_out_expo(0.5)`` is
    ``0.999``, which would turn the 2-frame beat into one abrupt jump. Channels
    with no ``easing`` attribute (the group fade/highlight effect, whose progress
    is only ever read as a ``< 1`` binary) are unaffected.
    """
    if anim.stepped:
        return min(1.0, anim.step / _TUI_ANIM_STEPS)
    if anim.duration <= 0:
        return 1.0
    p = min(1.0, max(0.0, (now - anim.start) / anim.duration))
    curve = getattr(anim, "easing", None)
    return p if curve is None else curve(p)


@dataclass
class _GeometryAnimation:
    """Layout-level (geometry) transition the Panel drives by interpolating the
    widget's rect each frame, so it animates on *any* backend whose event loop
    can wake on a timer. Three shapes, composable:

    - size grow: the rect grows from (from_w, from_h) to its assigned size and
      the widget re-draws at each intermediate size (a true size change).
    - slide: the rect starts offset by (from_dx, from_dy) base units and moves
      to its anchored position (a drawer sliding in from an edge).
    - scale: the rect shrinks toward its center by ``from_scale`` and grows back
      to full — the terminal's stand-in for the composited zoom, expressed as a
      real (cell-snapped) rect inset since a grid cannot sub-scale glyphs.

    The clip travels with the rect, so an off-edge / inset part is clipped
    exactly as a composited backend's transform would clip it. Motion is linear;
    a character grid snaps each frame to whole base units (see
    ``_interpolate_rect``), so the region steps by an integer number of cells —
    and on a terminal the whole thing is just two such steps (see the 2-frame
    policy above)."""

    start: float
    duration: float
    from_w: float | None
    from_h: float | None
    from_dx: float = 0.0
    from_dy: float = 0.0
    from_scale: float | None = None
    # A slide normally moves an off-edge offset *to* the rest position (slide in);
    # ``out`` reverses it — the rect starts at rest and travels *to* the offset
    # (a drawer sliding back off its edge to close). on_complete fires once, after
    # the target frame, so a close can pop its layer when the slide finishes.
    out: bool = False
    on_complete: Any | None = None
    stepped: bool = False
    step: int = 0
    # Timing curve for the continuous case (``puikit.easing``). ``None`` keeps
    # the historical constant-velocity motion, so an existing slide/size/scale
    # is unchanged unless it names a curve.
    easing: Any | None = None

    def progress(self, now: float) -> float:
        return _anim_progress(self, now)


@dataclass
class _ColorAnimation:
    """A color tween the Panel drives by interpolating between two RGB(A) colors;
    the animating widget reads the current value through
    ``DrawContext.animated_color`` and draws with it (a row settling from a
    highlight back to its resting color, a value pulsing on change).

    Needs no compositing — a terminal renders a different (palette-snapped) color
    per frame exactly like a GUI renders a different RGB — so it runs on any
    backend with ``animation_ticks``, as a 2-frame step on a terminal and a
    continuous tween on a compositing backend."""

    start: float
    duration: float
    from_color: tuple
    to_color: tuple
    stepped: bool = False
    step: int = 0
    # Usually left ``None`` (linear): an eased color tween spends most of its
    # duration near the target color, which reads as the wrong color rather than
    # as timing. Available for the case where a value should *flash* and settle.
    easing: Any | None = None

    def progress(self, now: float) -> float:
        return _anim_progress(self, now)

    def value_at(self, now: float) -> tuple:
        p = self.progress(now)
        return tuple(round(a + (b - a) * p) for a, b in zip(self.from_color, self.to_color))


@dataclass
class _EffectAnimation:
    """A group-level optical effect — ``fade`` or ``highlight`` — played on a
    non-compositing backend as part of the 2-frame policy. A terminal cannot
    composite alpha, so instead of interpolating opacity it shows ONE
    intermediate frame with a whole-cell stand-in over the widget's group (a
    fade reads as a dim pass, a highlight as a one-frame color flash) and then
    the clean target frame. Compositing backends never use this — there
    ``fade``/``highlight`` go to the backend's real alpha overlay.

    ``active`` is the binary the Panel needs: the effect is shown while the
    animation is on its intermediate frame (progress < 1) and gone on the target
    frame (progress == 1), after which the Panel drops it."""

    kind: str  # "fade" | "highlight"
    start: float
    duration: float
    hints: dict
    stepped: bool = False
    step: int = 0

    def progress(self, now: float) -> float:
        return _anim_progress(self, now)

    def active(self, now: float) -> bool:
        return self.progress(now) < 1.0


class _BaseLayout:
    """The key that stands for a Panel's base layout - every slot added with
    ``add`` plus the dividers, without the layers - as one widget for
    ``Panel.animate`` (see ``Panel.base``)."""

    def __repr__(self) -> str:
        return "<Panel.base>"


class Panel:
    """Owns widget layout, layers, focus, and event routing for one screen."""

    def __init__(self, backend: Backend, theme: Theme | None = None,
                 window: Any | None = None):
        self.backend = backend
        #: Whether this window's rows, menu items and controls are sized for a
        #: finger on a touch screen (``tap_height``). An app clears it on a
        #: window the user mostly looks at - the top screen of a two-screen
        #: handheld whose touch controls are on the bottom one - to keep its
        #: denser layout. Takes effect at the next layout.
        self.tap_targets: bool = True
        # Secondary-window binding (capability "multi_window"): when set, this
        # Panel renders into that WindowHandle and receives its events. None
        # (the default) binds to the backend's main window, exactly as before.
        self._window = window
        if window is not None and window.on_event is None:
            # Default event sink: dispatch + re-render, the canonical app loop
            # body. An app that set its own on_event before binding keeps it.
            window.on_event = self._on_window_event
        # The theme encodes the backend's region-separation strategy: GUI
        # themes separate surfaces with hairlines, TUI themes with
        # background contrast (a line would cost a whole base unit row/column).
        self.theme = theme if theme is not None else theme_for(backend.capabilities)
        # Opt-in legibility guarantee (off by default so existing apps render
        # byte-for-byte as before). When set, every text run is passed through
        # legible_ink against its own resolved background at draw time, with a
        # weight-aware target — so a widget states the color it *wants* and the
        # draw layer keeps it readable on any theme. See DrawContext._text_style
        # and docs/color_system.md.
        self.auto_ink: bool = False
        self._children: list[_Slot] = []
        # The layers that are shown, in drawing order (bottom first): the layer
        # tree flattened, hidden subtrees and group nodes left out. Everything
        # that draws or routes events reads this; _relayer() rebuilds it from
        # _layer_roots whenever the tree changes.
        self._layers: list[_Slot] = []
        self._layer_roots: list[_Slot] = []
        self._layer_seq = 0
        self._default_parent: Any = None
        self._dividers: list[Any] = []
        self._focused: Any | None = None
        # Tracks whether the backend's text-input system is currently engaged, so
        # focus changes toggle it only on a real transition (see _sync_text_input).
        self._text_input_on = False
        self._layout: Any | None = None
        self._size_anims: dict[Any, _GeometryAnimation] = {}
        # Widgets in a transition that moves or fades their whole layer (slide,
        # scale, fade), keyed to a token so a later transition on the same widget
        # outlives an earlier one's settle timer. A "cover" layer among them does
        # not hide what is beneath it until it settles (see render).
        self._moving: dict[Any, object] = {}
        #: The base layout as one animatable widget: ``panel.animate(panel.base,
        #: hints)`` zooms or fades the whole screen beneath the layers together
        #: (a full-window layer arriving from "behind" it). While it animates the
        #: base draws inside one group of the window's size; otherwise it draws
        #: as before, with no group around it.
        self.base = _BaseLayout()
        # Widgets whose fade / scale "out" has played to its end: they stay
        # undrawn (the end state of going out) until animated again, so a backend
        # drawing its last frame at rest cannot flash them back for a frame.
        self._gone: set[Any] = set()
        # Running color tweens keyed by (widget, key); the widget reads the
        # current value via DrawContext.animated_color (see _ColorAnimation).
        self._color_anims: dict[tuple[Any, Any], _ColorAnimation] = {}
        # --- text animation (see puikit.textfx) ---------------------------------
        # An arriving-text effect is theme-carried and applies inside draw_text,
        # so widgets take part without knowing it exists. Two pieces of state:
        # which widgets are mid-animation (id -> start time), and which were drawn
        # in the PREVIOUS frame, which is how "this widget just appeared" is
        # detected without diffing any strings.
        self._text_anims: dict[int, float] = {}
        self._text_drawn_prev: set[int] = set()
        self._text_drawn_now: set[int] = set()
        # What the recorded blocks (DrawContext.draw_block) were recorded under
        # (_block_stamp); a widget keeps its own, on itself (_widget_blocks).
        self._blocks_stamp: Any = None
        self._blocks_gen = 0
        self._block_draws = 0                   # for BLOCK_CHECK
        # Content-level trigger, for a widget whose content ARRIVES while it
        # stays on screen (a log stream). Such a widget passes a monotonically
        # increasing ``anim_key`` per string; the Panel remembers the highest it
        # has seen per widget (``_text_marks``) and animates anything above it.
        # A mark is one integer, not a set of every key ever drawn, which is what
        # keeps this bounded for a stream that runs for days. In-flight keys are
        # held separately and expire, so a key mid-animation is not mistaken for
        # already-seen on the next frame.
        self._text_marks: dict[int, Any] = {}
        self._text_key_anims: dict[int, dict[Any, float]] = {}
        # Per-frame count of strings each widget has drawn, for the stagger
        # cascade and the max_rows cap. Cleared at the top of every render.
        self._text_seq: dict[int, int] = {}
        # Per-widget {row -> ordinal in draw order} for this frame, so every
        # string on a row shares one cascade step. Cleared with _text_seq.
        self._text_row_ords: dict[int, dict[int, int]] = {}
        # Explicit override; None means "read the active theme" (the normal path).
        self._text_effect_override: Any = None
        # Cumulative prefix widths for strings mid-reveal on a proportional run,
        # keyed by (text, style). Measuring a *growing prefix* is how kerning is
        # honored (see puikit.text.elide), which makes it O(n) backend calls per
        # string — and a reveal redraws the same string every frame for its whole
        # duration. Cached here and cleared when nothing is animating, so it
        # holds only the handful of strings actually in flight.
        self._prefix_cache: dict[tuple, list[float]] = {}
        # Running group optical effects (fade/highlight) keyed by widget, played
        # as a one-frame stand-in on non-compositing backends (see
        # _EffectAnimation and _apply_group_effect).
        self._effect_anims: dict[Any, _EffectAnimation] = {}
        # The app menu bar model (puikit.menu.Menu), if one was installed: the
        # base surface's.
        self._menu_bar: Any | None = None
        # The bars layers own (set_menu_bar's ``owner``): (widget, menu) by
        # id(widget), and the bar handed to a native backend last.
        self._layer_menu_bars: dict[int, tuple[Any, Any]] = {}
        self._native_menu_bar: Any | None = None
        # Last known pointer position in screen base units, fed by every mouse
        # event. DrawContext.hovered reads it to resolve hover styling.
        self._pointer: tuple[float, float] | None = None
        # What the last frame's drawing read of the pointer (see
        # _note_pointer_region): a move that changes none of it needs no redraw.
        self._pointer_regions: list[tuple[Rect | None, bool]] = []
        # Widgets that asked, during the last frame, for bare pointer motion
        # (DrawContext.request_pointer_motion): (visible rect, local origin,
        # handler, the layer slot being drawn or None for the base).
        self._motion_targets: list = []
        self._drawing_layer: "_Slot | None" = None
        self._rendering = False
        # Frames put off while input waits in the backend's queue (see
        # _defer_for_input): when the last frame was drawn, whether one is owed,
        # and whether the timer that pays it is armed.
        self._last_frame_time = 0.0
        self._frame_owed = False
        self._owed_timer_armed = False
        self._paying_owed = False
        # DrawContext's memo of resolved styles (see DrawContext._resolve).
        self._style_memo: dict[tuple, Style] = {}
        # DrawContext.measure_text's memo of default-style widths, and the
        # backend measure epoch it was filled under (see _default_measures).
        self._default_measure_memo: dict[str, float] = {}
        self._default_measure_stamp: int | None = None
        # Pointer shape a widget requested during this frame's draw (the topmost
        # hovered widget wins, since it draws last). Collected each render and
        # pushed to the backend once at the end of the frame; None resets to the
        # default arrow. Only does anything on a "pointer_shape" backend.
        self._pointer_shape: str | None = None
        # Active left-button press, captured between MOUSE_DOWN and MOUSE_UP so
        # action controls can show a held pressed cue (DrawContext.pressed) and
        # so a release only fires a click over the widget the press began on.
        # _press_down is the screen base-unit point of the press; _press_slot is
        # the slot (child or layer) it landed in.
        self._press_down: tuple[float, float] | None = None
        self._press_slot: "_Slot | None" = None
        self._press_is_layer = False
        # Reference time the caret blink square wave is measured from; resetting
        # it (on a caret move/edit) restarts the cycle with the caret on, so it
        # never blinks out at the moment the user is looking for it.
        self._caret_phase0 = time.monotonic()

    # --- layout management ---------------------------------------------------

    def add(
        self, widget: Any, x: int, y: int, w: int, h: int, hints: dict[str, Any] | None = None
    ) -> None:
        self._children.append(_Slot(widget, Rect(x, y, w, h), hints or {}))
        if self._focused is None and getattr(widget, "focusable", False):
            self._focused = widget

    def remove(self, widget: Any) -> None:
        self._children = [s for s in self._children if s.widget is not widget]
        slot = self._find_layer(widget)
        if slot is not None:
            self._detach(slot)
            self._relayer()
        if self._focused is widget:
            self._focused = None

    def clear(self) -> None:
        self._children.clear()
        self._layers.clear()
        self._layer_roots.clear()
        self._default_parent = None
        self._dividers.clear()
        self._focused = None
        self._layout = None

    def set_layout(self, layout: Any) -> None:
        """Use a declarative layout (see puikit.layout) instead of manual
        add() calls. Rects are recomputed from the backend size on every
        render, so the layout follows window resizes.

        The layout fills the whole window frame. For padding around a region,
        inset it at the widget level — a ``LayoutView`` carries its own margin,
        or a widget can pad its own content in ``draw``."""
        self._layout = layout
        self._apply_layout()

    def _apply_layout(self) -> None:
        # size_units is exact (fractional on pixel-layout backends), so the
        # layout tracks window resizes pixel by pixel, not base unit by base unit.
        sw, sh = self.backend.size_units
        ctx = self.layout_context()
        placements = self._layout.resolve(0.0, 0.0, sw, sh, ctx)
        self._dividers = list(ctx.dividers)
        focused = self._focused
        self._children = [
            _Slot(w, rect, hints) for w, rect, hints in placements
        ]
        widgets = [slot.widget for slot in self._children]
        if focused not in widgets:
            focused = next(
                (w for w in widgets if getattr(w, "focusable", False)), None
            )
        self._focused = focused

    # --- layer management ------------------------------------------------------

    def push_layer(
        self,
        widget: Any,
        z: int = 0,
        hints: dict[str, Any] | None = None,
        reflow: Any | None = None,
        interactive: bool = True,
        parent: Any = None,
    ) -> None:
        """Push ``widget`` as a layer over the base.

        Layers form a tree. ``parent`` is a layer already pushed (its widget, or
        a :class:`LayerGroup`): the new layer is drawn above it and everything
        under it, ``z`` orders it among the parent's other children only (equal
        z: the later one on top), it is hidden when the parent is
        (:meth:`set_layer_hidden`) and removed with it. ``parent=None`` pushes
        under the default parent (:meth:`set_default_layer_parent`), which is
        the top level unless the app named a group; :data:`TOP_LEVEL` pushes at
        the top level regardless. At the top level ``z`` orders the layer among
        every other top-level one, as a flat stack of layers always has.

        A layer floats over what is beneath, its surfaces opaque under a
        background reveal. ``hints["cover"]`` makes it replace everything
        beneath instead (a full-window viewer), and its surfaces dissolve as
        the base layout's do; ``hints["translucent"]`` makes them dissolve
        without replacing anything - a layer that is part of the screen under
        it, such as an app's chrome drawn over a cover layer's content."""
        hints = hints or {}
        if parent is None:
            parent = self._default_parent
        if parent is TOP_LEVEL:
            parent = None
        parent_slot = None
        if parent is not None:
            parent_slot = self._find_layer(parent)
            if parent_slot is None:
                raise ValueError(f"push_layer: parent {parent!r} is not a layer")
        rect = self._layer_rect(hints)
        self._layer_seq += 1
        slot = _Slot(widget, rect, hints, z, reflow=reflow, interactive=interactive,
                     parent=parent_slot, seq=self._layer_seq, sized_for=self._layer_extent())
        (parent_slot.children if parent_slot is not None else self._layer_roots).append(slot)
        self._relayer()

    def push_layer_group(self, z: int = 0, parent: Any = None,
                         name: str = "") -> LayerGroup:
        """A new :class:`LayerGroup` node in the layer tree, placed like a
        layer (``z``, ``parent``: see :meth:`push_layer`). It draws nothing;
        push layers under it, and hide, show or remove them together through
        it."""
        group = LayerGroup(name)
        self.push_layer(group, z=z, parent=parent, interactive=False)
        return group

    def pop_layer(self) -> Any | None:
        """Remove the topmost layer that is shown, with whatever is under it in
        the tree; return its widget."""
        if not self._layers:
            return None
        slot = self._layers[-1]
        self._forget_gone(len(self._layers) - 1)
        self._detach(slot)
        self._relayer()
        return slot.widget

    def remove_layer(self, widget: Any) -> bool:
        """Remove the layer holding ``widget`` (or a :class:`LayerGroup`),
        wherever it sits in the tree, shown or hidden, together with the layers
        under it; return whether one was removed.

        ``pop_layer`` removes whatever is topmost — right for a caller that
        knows it is on top, wrong for one that may have been covered since it
        was pushed. A dialog closing *itself* should use this: a progress
        dialog torn down while its own confirm box was still open above it
        used to skip the pop and stay on screen forever (xefm#333)."""
        slot = self._find_layer(widget)
        if slot is None:
            return False
        index = next((i for i, s in enumerate(self._layers) if s is slot), None)
        if index is None:
            # A group node, or a hidden layer: forget it as at its place.
            shown = [i for i, s in enumerate(self._layers) if self._descends(s, slot)]
            index = shown[0] if shown else None
        if index is not None:
            self._forget_gone(index)
        self._detach(slot)
        self._relayer()
        return True

    def set_layer_hidden(self, widget: Any, hidden: bool) -> None:
        """Hide or show the layer holding ``widget`` (or a :class:`LayerGroup`)
        and everything under it. A hidden layer stays where it is in the tree
        and keeps its state; it is not drawn, takes no input and is not the
        modal. Removing it while hidden works as for any layer."""
        slot = self._find_layer(widget)
        if slot is None:
            raise ValueError(f"set_layer_hidden: {widget!r} is not a layer")
        if slot.hidden == bool(hidden):
            return
        if hidden:
            # Leaving the screen as a removal would: what went out for it
            # comes back (see _forget_gone).
            shown = [i for i, s in enumerate(self._layers) if self._descends(s, slot)]
            if shown:
                self._forget_gone(shown[0])
            if self._press_slot is not None and self._descends(self._press_slot, slot):
                self._press_slot = None
        else:
            # Coming back: a layer that faded out on its way into hiding is
            # drawn again, unless a transition plays it in.
            for s in self._walk([slot]):
                self._gone.discard(s.widget)
        slot.hidden = bool(hidden)
        self._relayer()

    def set_default_layer_parent(self, parent: Any) -> None:
        """Where ``push_layer(parent=None)`` puts a layer from now on: under
        ``parent`` (a layer's widget or a :class:`LayerGroup`), or at the top
        level for None. An app that keeps several screens, each a group, names
        the one shown, so dialogs and popups opened by code that knows nothing
        of screens land on it."""
        if parent is not None and parent is not TOP_LEVEL and self._find_layer(parent) is None:
            raise ValueError(f"set_default_layer_parent: {parent!r} is not a layer")
        self._default_parent = None if parent is TOP_LEVEL else parent

    @property
    def default_layer_parent(self) -> Any:
        """What :meth:`set_default_layer_parent` named, or None."""
        return self._default_parent

    def has_layer(self, widget: Any) -> bool:
        """Whether ``widget`` (or a :class:`LayerGroup`) is in the layer tree,
        shown or not."""
        return self._find_layer(widget) is not None

    def is_layer_shown(self, widget: Any) -> bool:
        """Whether ``widget``'s layer is in the tree with neither it nor any
        layer above it in the tree hidden."""
        slot = self._find_layer(widget)
        if slot is None:
            return False
        while slot is not None:
            if slot.hidden:
                return False
            slot = slot.parent
        return True

    def layer_parent(self, widget: Any) -> Any:
        """The widget (or :class:`LayerGroup`) ``widget``'s layer was pushed
        under, or None at the top level or when it is not a layer."""
        slot = self._find_layer(widget)
        return slot.parent.widget if slot is not None and slot.parent is not None else None

    def layer_children(self, widget: Any = None) -> list[Any]:
        """The layers pushed directly under ``widget`` (the top level for
        None), hidden ones too, bottom first."""
        if widget is None:
            slots = self._layer_roots
        else:
            slot = self._find_layer(widget)
            slots = slot.children if slot is not None else []
        return [s.widget for s in sorted(slots, key=lambda s: (s.z, s.seq))]

    def shown_layers(self, under: Any = None) -> list[Any]:
        """The layers that are shown, bottom first (what draws, in the order it
        draws), group nodes left out; only those under ``under`` when given."""
        if under is None:
            return [s.widget for s in self._layers]
        top = self._find_layer(under)
        if top is None:
            return []
        return [s.widget for s in self._layers if s is not top and self._descends(s, top)]

    def top_layer(self, under: Any = None) -> Any:
        """The topmost shown layer (under ``under`` when given), or None."""
        layers = self.shown_layers(under)
        return layers[-1] if layers else None

    # The tree's bookkeeping.

    def _walk(self, slots: list) -> Any:
        for slot in slots:
            yield slot
            yield from self._walk(slot.children)

    def _find_layer(self, widget: Any) -> "_Slot | None":
        return next((s for s in self._walk(self._layer_roots) if s.widget is widget), None)

    @staticmethod
    def _descends(slot: "_Slot", ancestor: "_Slot") -> bool:
        while slot is not None:
            if slot is ancestor:
                return True
            slot = slot.parent
        return False

    def _detach(self, slot: "_Slot") -> None:
        siblings = slot.parent.children if slot.parent is not None else self._layer_roots
        if slot in siblings:
            siblings.remove(slot)
        if self._default_parent is not None:
            default = self._find_layer(self._default_parent)
            if default is None or self._descends(default, slot):
                self._default_parent = None
        if self._press_slot is not None and self._descends(self._press_slot, slot):
            self._press_slot = None
        gone = [s.widget for s in self._walk([slot])]
        for w in gone:
            self._gone.discard(w)

    def _relayer(self) -> None:
        """Flatten the tree into _layers: shown layers in drawing order."""
        out: list[_Slot] = []

        def visit(slots: list) -> None:
            for slot in sorted(slots, key=lambda s: (s.z, s.seq)):
                if slot.hidden:
                    continue
                if not isinstance(slot.widget, LayerGroup):
                    out.append(slot)
                visit(slot.children)

        visit(self._layer_roots)
        self._layers = out

    def _top_interactive_slot(self) -> "_Slot | None":
        """The top-most layer that participates in the modal event/focus stack —
        the active modal. A non-interactive overlay (e.g. a completion popup) sits
        above it visually but is skipped here, so events and the focus leaf stay
        with the modal beneath it."""
        for slot in reversed(self._layers):
            if slot.interactive:
                return slot
        return None

    @property
    def has_layers(self) -> bool:
        """True while any overlay layer (dialog, message box, menu popup) is
        open. The topmost layer is modal — it owns events — so an app whose own
        key handling is outside ``dispatch_event`` can consult this to defer to
        the active layer instead of acting on the key itself."""
        return bool(self._layers)

    def layout_context(self) -> "Any":
        """A LayoutContext for this Panel's backend — what the top-level layout
        resolves with and what a draw's ``ctx.layout_context()`` returns — for
        measuring outside a draw: sizing a layer to its content before
        ``push_layer``, say, through the content's own ``measure``."""
        return _layout_context(self.backend, panel=self)

    @property
    def tap_height(self) -> float:
        """The least height of a part a finger taps, in base units, for sizing
        outside a draw (a popup before it is pushed): ``DrawContext.tap_height``
        as this Panel's backend has it."""
        return _tap_height(self.backend, self.backend.capabilities, self)

    def _layer_rect(self, hints: dict[str, Any]) -> Rect:
        # Center within the backend's exact (fractional) base unit extent, dividing
        # by 2 — not integer // on whole base units: a layer must center at device-
        # pixel precision on GUI, not snap to a whole base unit. Whole-unit backends
        # round at draw time. (Layout-unit base units everywhere; never a pixel.)
        # A Panel bound to a secondary window centers in that window: a layer
        # pushed from outside its render (a message box) would otherwise read
        # the main window's extent.
        sw, sh = self._layer_extent()
        w = hints.get("w", sw)
        h = hints.get("h", sh)
        x = hints.get("x", (sw - w) / 2)
        y = hints.get("y", (sh - h) / 2)
        return self._snap_layer_rect(x, y, w, h)

    def _layer_extent(self) -> "tuple[float, float]":
        """The extent layers are placed in: this Panel's window's."""
        return self.size_units

    @property
    def size_units(self) -> "tuple[float, float]":
        """The exact extent, in base units, of the window this Panel draws in
        - the main window's for a Panel bound to none, the secondary window's
        for one bound to it.

        ``backend.size_units`` answers for the window the backend is scoped
        to, which is whichever window's event handler is running: code that
        sizes a dialog for this Panel from another window's handler (a menu
        on a second screen opening a dialog on the first) read the other
        window's size there. This answers for this Panel's own window
        wherever it is asked from."""
        with self.backend._window_scope(self._window):
            sw, sh = self.backend.size_units
        if self._window is not None:
            ww, wh = self._window.size_units
            if ww > 0 and wh > 0:
                sw, sh = ww, wh
        return sw, sh

    def _refit_layer(self, slot: _Slot) -> None:
        """Place a layer again after the window changed size: a layer that
        fills an axis (no ``w`` / ``h`` hint) fills it again; one sized on it
        keeps its size - which its widget may have changed since
        (``slot.rect``) - cut to the window; a centered one is centered again,
        a positioned one kept where it was, moved in so it stays inside. A
        window that shrinks under an open dialog (a docked panel growing, a
        soft keyboard, the user's resize) then leaves it whole and in view."""
        sw, sh = self._layer_extent()
        hints, r = slot.hints, slot.rect
        w = min(r.w, sw) if "w" in hints else sw
        h = min(r.h, sh) if "h" in hints else sh
        x = min(max(r.x, 0.0), max(0.0, sw - w)) if "x" in hints else (sw - w) / 2
        y = min(max(r.y, 0.0), max(0.0, sh - h)) if "y" in hints else (sh - h) / 2
        slot.rect = self._snap_layer_rect(x, y, w, h)
        slot.sized_for = (sw, sh)

    def _snap_layer_rect(self, x: float, y: float, w: float, h: float) -> Rect:
        if not self.backend.capabilities.supports("pixel_layout"):
            # Whole-unit backends snap the layer to the base unit grid. A
            # fractional origin (e.g. centering an odd-height box) would otherwise
            # land the layer on a half row, and a clipped child one base unit tall
            # would see its clip round to a degenerate range and vanish. Pixel
            # backends keep device-precise centering.
            x, y, w, h = (round(v) for v in (x, y, w, h))
        return Rect(x, y, w, h)

    # --- focus ----------------------------------------------------------------

    def focus(self, widget: Any) -> None:
        self._focused = widget

    @property
    def focused(self) -> Any | None:
        return self._focused

    # The Panel is the focus-traversal root. It exposes the same duck-typed
    # interface every container does (puikit.focus), so one walk crosses the
    # whole tree; only the root wraps, so focus cycles instead of escaping the
    # window.

    def focus_children(self) -> list[Any]:
        return [s.widget for s in self._children if getattr(s.widget, "focusable", False)]

    def get_focused(self) -> Any | None:
        return self._focused

    def set_focused(self, widget: Any) -> None:
        self._focused = widget

    def _focus_moved(self) -> None:
        """Top-level panes do not scroll, so the root has nothing to do when
        focus moves."""

    def focus_tab(self, direction: int) -> bool:
        """Advance focus to the next (direction > 0) or previous (< 0) focusable
        in the whole tree, wrapping at the ends."""
        return move_focus(self, direction, wrap=True)

    @property
    def images(self) -> bool:
        """True when this Panel's backend draws real pixel images — the same
        question ``DrawContext.images`` answers, asked before there is a draw.

        An application that decodes its own pictures needs it there: deciding
        whether to spend a decode belongs where the file is opened, and spending
        one for a backend that is going to stamp an alt glyph over it is pure
        waste."""
        return self.backend.capabilities.supports("images")

    def image_formats(self) -> frozenset[str]:
        """The file extensions this Panel's backend draws from a path — see
        :meth:`puikit.backend.Backend.image_formats`, and ``DrawContext`` for the
        same question asked from inside a draw.

        Here as well as there because the answer decides *how a picture is
        loaded*, which an application settles when it opens a file, long before
        anything is drawn — and asking it should not mean reaching past the Panel
        for the backend and repeating the capability check it already makes."""
        if not self.backend.capabilities.supports("images"):
            return frozenset()
        return self.backend.image_formats()

    @property
    def pointer(self) -> tuple[float, float] | None:
        """Last pointer position in screen base units, or None. Read during a
        draw, it makes any pointer move redraw (the Panel cannot tell what the
        reader did with it); a widget should read ``ctx.pointer``, ``ctx.hovered``
        or ``ctx.pointer_in`` instead, which say how much of it matters."""
        if self._rendering:
            self._pointer_regions.append((None, True))
        return self._pointer

    def _note_pointer_region(self, region: "Rect | None", follow: bool = False) -> None:
        """Record, during a draw, that the frame depends on whether the pointer is
        inside ``region`` — or, with ``follow``, on where it is inside it. A
        widget with no visible region (``None``) depends on nothing."""
        if self._rendering and region is not None:
            self._pointer_regions.append((region, follow))

    def _note_motion_target(self, region: "Rect | None", origin: tuple[float, float],
                            handler: Any) -> None:
        if self._rendering and region is not None:
            self._motion_targets.append((region, origin, handler, self._drawing_layer))

    def _deliver_motion(self, event: Event) -> bool:
        """Hand bare pointer motion to the widget under the pointer that asked
        for it in the last frame, in its local coordinates - one in the active
        modal layer, or in the base when none is open. Returns the handler's
        answer (whether it wants a redraw)."""
        if event.x is None or event.y is None:
            return False
        top = self._top_interactive_slot()
        for region, (ox, oy), handler, layer in reversed(self._motion_targets):
            if layer is top and region.contains(event.x, event.y):
                return bool(handler(event.translated(-ox, -oy)))
        return False

    def _pointer_move_matters(self, old: "tuple[float, float] | None",
                              new: "tuple[float, float] | None") -> bool:
        """True when moving the pointer from ``old`` to ``new`` changes what the
        last frame drew from it: it crossed the edge of a region a widget tested,
        or moved within one a widget follows."""
        for region, follow in self._pointer_regions:
            if region is None:
                return True
            was = old is not None and region.contains(old[0], old[1])
            now = new is not None and region.contains(new[0], new[1])
            if was != now or (follow and (was or now) and old != new):
                return True
        return False

    @property
    def press_down(self) -> tuple[float, float] | None:
        """Screen base-unit point where the active left press began, or None.
        DrawContext.pressed pairs it with the current pointer."""
        return self._press_down

    @property
    def caret_visible(self) -> bool:
        """Current blink phase shared by every text caret. Solid (always True)
        on a still backend; a ~``_CARET_BLINK`` second square wave on a backend
        that drives animation ticks (a terminal's timer-woken event loop counts,
        the same one the caret registers its blink tick against), measured from
        the last blink reset so the caret shows immediately after a move."""
        caps = self.backend.capabilities
        if not (caps.supports("animation") or caps.supports("animation_ticks")):
            return True
        # Steady in a window that is hidden or not taking keys: the blink tick
        # re-renders only when this phase flips, so a field left focused in a
        # hidden window would otherwise redraw it twice a second forever.
        if not self._window_active():
            return True
        return int((time.monotonic() - self._caret_phase0) / _CARET_BLINK) % 2 == 0

    def _window_active(self) -> bool:
        if self._window is not None:
            return self._window.is_active()
        return self.backend.main_window.is_active()

    def reset_caret_blink(self) -> None:
        """Restart the caret blink cycle with the caret on. A field calls this
        whenever the caret moves or the text changes, so the caret is always
        visible at the spot the user just acted on."""
        self._caret_phase0 = time.monotonic()

    # --- rendering --------------------------------------------------------------

    @property
    def window_closed(self) -> bool:
        """Whether this panel's secondary window has been closed. Closing a
        window tells nothing inside its panel: focus stays where it was."""
        return self._window is not None and self._window.closed

    def focused_leaf(self) -> Any | None:
        """The deepest focused widget — descending through focused containers to
        the leaf that actually holds focus (e.g. a ``TextEdit`` nested in a
        ScrollView), or None. The Panel's ``_focused`` is only the focused
        top-level slot; text-input gating needs the leaf.

        When an overlay layer is open it is modal — it owns events
        (``dispatch_event`` routes to the top layer) — so it owns the focus leaf
        too: descend from the top layer's widget, not the (page) ``_focused``.
        This is what lets a ``TextEdit`` inside a modal dialog / drawer engage
        the IME, and it survives ``_apply_layout`` (which only manages page
        focus) because it reads the layer, not ``_focused``. A non-interactive
        overlay above the modal is skipped, so the leaf stays in the modal."""
        top = self._top_interactive_slot()
        w = top.widget if top is not None else self._focused
        while isinstance(w, FocusContainer):
            nxt = w.get_focused()
            if nxt is None:
                break
            w = nxt
        return w

    def _sync_text_input(self) -> None:
        """Engage or release the backend's text-input system to match focus:
        active iff the focused leaf widget declares ``wants_text_input``. Called
        every render; idempotent, so it touches the backend only on a real
        transition (a text field gaining or losing focus)."""
        want = bool(getattr(self.focused_leaf(), "wants_text_input", False))
        if want == self._text_input_on:
            return
        self._text_input_on = want
        if want:
            self.backend.begin_text_input()
        else:
            self.backend.end_text_input()

    def _on_window_event(self, event: Event) -> None:
        """Default event sink for a bound secondary window."""
        if self.dispatch_event(event) or event.type is not EventType.MOUSE_MOVE:
            self.render()

    #: A guard, not a pace: the longest a frame is put off while input keeps
    #: arriving faster than it is handled, so even then the pane is not frozen.
    DEFER_MAX_SECONDS = 0.1

    def render(self) -> None:
        if self._rendering:
            # A frame inside a frame: its clear() would drop what the outer one
            # had drawn - clips it pushed among it - and the outer one's pops
            # would land on the next frame, where macOS aborted the process
            # with nothing to say where (SIGTRAP).
            _fatal.fatal(
                "Panel.render() was called while the panel was drawing a frame "
                "(from a widget's draw(), or something draw() called).",
                "The frame being drawn already shows what draw() changed, so "
                "draw() needs no render; outside draw(), call it after the frame "
                "(panel.call_later(0, panel.render)).")
        if self._defer_for_input():
            return
        self._frame_owed = False
        # Always scope, the main window (None) included: a main-window Panel
        # rendered from inside a secondary window's event handler (a button on
        # one window updating another) must draw into the main window, not
        # into the window whose dispatch is still on the stack.
        with self.backend._window_scope(self._window):
            self._render_impl()
        self._last_frame_time = time.monotonic()

    def _defer_for_input(self) -> bool:
        """Put this frame off when more input is already waiting.

        Nothing here waits: the events already queued are handled first (each
        is cheap), then one frame shows them all, at once. An app renders after
        every event, and a frame can cost more than the gap between two key
        repeats; drawing each one let the queue grow for as long as the key was
        held, and on release the backlog played out - the cursor kept moving
        after the key was up. Every event is still handled (no key is lost);
        only the frames between them are skipped. The frame owed is drawn once
        the queue is empty - a zero-delay timer, which the backends deliver
        only after pending input. DEFER_MAX_SECONDS only guards against input
        that arrives faster than it is handled, which would otherwise keep the
        queue from ever emptying. The first event after a pause always renders
        at once (xefm#1034)."""
        if self._window is not None or self._rendering or self._paying_owed:
            return False
        if time.monotonic() - self._last_frame_time >= self.DEFER_MAX_SECONDS:
            return False
        if not self.backend.input_pending():
            return False
        self._frame_owed = True
        if not self._owed_timer_armed:
            self._owed_timer_armed = True
            self.backend.call_later(0.0, self._pay_owed_frame)
        return True

    def _pay_owed_frame(self) -> None:
        """Draw the frame put off. Not put off again: this timer runs after
        the input that was waiting, and input still waiting now is input the
        backend has not handed over yet (macOS can hold a posted event back
        for a display refresh) - deferring again would only re-arm this timer
        in a busy loop until it does."""
        self._owed_timer_armed = False
        if self._frame_owed:
            # Through render(), which an app may wrap (XeFM's control panel
            # follows the main window's frames that way).
            self._paying_owed = True
            try:
                self.render()
            finally:
                self._paying_owed = False

    def _render_impl(self) -> None:
        # What shows where nothing is drawn is the theme's page, not the
        # backend's dark default: a crossfade lets it through, and on a light
        # theme a dark one read as the screen dimming.
        theme = self.theme
        self.backend.set_clear_color(theme.surface_bg("content") if theme is not None else None)
        self._pointer_regions = []
        self._motion_targets = []
        self._drawing_layer = None
        self._rendering = True
        try:
            self._render_frame()
        finally:
            self._rendering = False

    def _render_frame(self) -> None:
        self._sync_text_input()
        self._sync_menu_bar()
        self._text_frame_reset()
        if self._layout is not None:
            self._apply_layout()
        self.backend.clear()
        # Reset the per-frame cursor request; widgets re-declare it via
        # request_pointer_shape while drawing, topmost (last) wins.
        self._pointer_shape = None
        # A widget's draw() can have the side effect of resizing the window —
        # notably MenuBar installing a native OS menu bar the first time it
        # draws (WindowsBackend.set_menu_bar -> SetMenu), which synchronously
        # shrinks the client area to make room for it. That first draw pass
        # already laid out every widget against the taller, menu-less size, so
        # once the menu lands, the bottom-most fixed item (e.g. the status
        # bar) overflows past the new client edge and is clipped — until the
        # next render() recomputes against the corrected size. Detect the
        # change here and redo layout + drawing once against the corrected
        # size, so the first frame is already right (MenuBar only installs
        # once, so this can only recurse one level deep).
        # A "cover" layer (a full-window modal viewer) replaces everything beneath
        # it — the base UI *and* any lower layers — rather than floating over it. So
        # skip the base children/dividers and start the layer pass at the top-most
        # cover layer: a full-window viewer opened from another (a file diff from
        # the directory diff) then fully replaces it instead of dissolving to reveal
        # the one underneath. The cover layer and whatever floats above it (e.g. a
        # help overlay) draw; the cover layer itself dissolves to the animated
        # background (see _render_layer) — the wallpaper shows through it just as it
        # does through the file manager. A partial overlay (dialog / menu) carries
        # no such hint, so the base still draws around it.
        # A cover layer moving while the screen beneath it animates too (the app
        # crossing the two: a viewer fading in as what it covers fades away) lets
        # that screen draw until it settles. "The screen beneath" is the next
        # cover down, or the base when there is none (see beneath()). A cover
        # moving on its own still replaces everything beneath from its first
        # frame, as it always has.
        cover_ix = -1
        covers = [i for i, s in enumerate(self._layers) if s.hints.get("cover")]
        for pos in range(len(covers) - 1, -1, -1):
            widget = self._layers[covers[pos]].widget
            below = self._layers[covers[pos - 1]].widget if pos > 0 else self.base
            if self._layer_moving(widget) and self._animating(below):
                continue
            cover_ix = covers[pos]
            break
        size_before = self.backend.size_units
        if cover_ix < 0 and not self._is_gone(self.base):
            base_group = self.base in self._moving or self.base in self._effect_anims
            if base_group:
                sw, sh = self.backend.size_units
                base_rect = Rect(0, 0, sw, sh)
                self.backend.begin_group(self.base, base_rect)
            for slot in self._children:
                self._draw_slot(slot)
            if self._layout is not None and self.backend.size_units != size_before:
                self._apply_layout()
                self.backend.clear()
                self._pointer_shape = None
                if base_group:
                    # clear() dropped the group marker with everything else.
                    self.backend.begin_group(self.base, base_rect)
                for slot in self._children:
                    self._draw_slot(slot)
            for divider in self._dividers:
                self._draw_divider(divider)
            if base_group:
                self._apply_group_effect(self.base, base_rect)
                self.backend.end_group(self.base)
        for i in range(max(cover_ix, 0), len(self._layers)):
            slot = self._layers[i]
            if self._is_gone(slot.widget):
                continue
            # The topmost layer is modal — it owns events exclusively (see
            # dispatch_event), so it must own the pointer shape too. Discard any
            # cursor a widget *beneath* it requested right before it draws, so a
            # resize/text cursor can't leak out from under the modal (including
            # the area a non-fullscreen dialog does not cover). Only the modal's
            # own request, gated on its hover, then survives.
            if i == len(self._layers) - 1:
                self._pointer_shape = None
            self._drawing_layer = slot
            self._render_layer(slot)
            self._drawing_layer = None
        # Push the resolved shape to the backend once per frame. Gated on the
        # capability so the intent is a silent no-op everywhere else.
        if self.backend.capabilities.supports("pointer_shape"):
            self.backend.set_pointer_shape(self._pointer_shape)
        self.backend._note_panel(self)
        self.backend.present()

    def _pane_background(self, hints: dict[str, Any]) -> tuple[int, int, int] | None:
        """Pane background: explicit "bg" hint, else the theme color of the
        "surface" role. Roles let each backend pick its own separation
        strategy (TUI: contrasting backgrounds; GUI: shared background plus
        hairlines)."""
        background = hints.get("bg")
        if background is None and "surface" in hints:
            background = self.theme.surface_bg(hints["surface"])
        return background

    def _draw_divider(self, divider: Any) -> None:
        rect = divider.rect
        if self.backend.capabilities.supports("hairline"):
            self.backend.fill_rect(
                rect.x, rect.y, rect.w, rect.h, Style(bg=self.theme.divider_color)
            )
            return
        # Whole-unit backends only ever get "strong" dividers (one whole
        # base unit); render them with box-drawing characters.
        style = Style(fg=self.theme.divider_color)
        if divider.vertical:
            for row in range(int(rect.h)):
                self.backend.draw_text(rect.x, rect.y + row, "│", style)
        else:
            self.backend.draw_text(rect.x, rect.y, "─" * int(rect.w), style)

    def _wallpaper_transparent(self, hints: dict[str, Any]) -> bool:
        """A slot hinted ``reveal_mode="transparent"`` skips its background fill
        entirely while a wallpaper is present on a compositing backend, so it shows
        at *full* strength (not merely dissolved like the reveal-applied chrome).
        Gated on the wallpaper *existing*, not on the reveal amount — so the pane
        stays transparent even at ``reveal == 0`` (that value only governs the
        reveal-applied chrome). Off with no wallpaper (a plain theme keeps its opaque
        surface) and on a grid backend (nothing to show through). The resolved bg is
        still handed to the child context for inheritance / auto-ink.

        This covers the fill the *Panel* paints. A widget that paints its own page
        fill (a ``self_paint`` layer) asks ``DrawContext.wallpaper`` instead — same
        gating, same effect, decided in the widget."""
        return (
            hints.get("reveal_mode") == "transparent"
            and self.backend.has_wallpaper
            and self.backend.capabilities.supports("transparency")
        )

    def _draw_slot(self, slot: _Slot) -> None:
        # Group markers let the backend apply per-widget effects (e.g. the
        # alpha or transform of a running transition) to exactly these
        # commands; the rect gives transforms their pivot.
        rect = self._interpolate_rect(slot.widget, slot.rect)
        self.backend.begin_group(slot.widget, rect)
        background = self._pane_background(slot.hints)
        if background is not None and not self._wallpaper_transparent(slot.hints):
            # Drawn before the content clip is applied, across the widget's rect.
            self.backend.fill_rect(rect.x, rect.y, rect.w, rect.h, Style(bg=background))
        self.backend.push_clip(rect.x, rect.y, rect.w, rect.h)
        slot_ctx = DrawContext(
            self.backend, rect, self.backend.capabilities,
            panel=self, background=background,
            focused=slot.widget is self._focused,
            widget=slot.widget,
            translucent=True,     # the base layout composites at the surface opacity
        )
        slot.widget.draw(slot_ctx)
        slot_ctx._close()
        self.backend.pop_clip()
        # A stepped fade/highlight paints its one-frame stand-in over the whole
        # group, after its content (and children) are down.
        self._apply_group_effect(slot.widget, rect)
        self.backend.end_group(slot.widget)

    def _render_layer(self, slot: _Slot) -> None:
        if slot.reflow is not None:
            # A size-anchored layer (an edge Drawer) recomputes its rect from the
            # current backend size, so it follows window resizes instead of
            # staying frozen at the geometry it was pushed with.
            # Snapped as a placed layer is: a centered reflow lands on a half
            # cell when the window is an odd number of cells, and the glyphs
            # drawn from that origin then round each their own way - one
            # overwrites its neighbour, the next leaves a gap.
            sw, sh = self.backend.size_units
            r = slot.reflow(sw, sh)
            slot.rect = self._snap_layer_rect(r.x, r.y, r.w, r.h)
        elif slot.sized_for is not None and slot.sized_for != self._layer_extent():
            self._refit_layer(slot)
        if slot.hints.get("dim_below"):
            # Every backend implements dim_rect; TUI approximates with dim
            # attributes, GUI draws a translucent overlay. Dim the exact
            # (fractional) extent so the last partial base unit is covered too.
            sw, sh = self.backend.size_units
            # The whole-cell scrim must follow the theme polarity: a light theme
            # dims to a gray veil with dark text, not a fixed near-black bar with
            # gray text. ``per_cell`` asks a TUI backend to composite that veil
            # over each cell's own color so the page shows through faintly (the
            # stand-in for the GUI translucent overlay); GUI backends ignore both
            # hints and composite a real overlay.
            self.backend.dim_rect(0, 0, sw, sh, scrim=self.theme.dim_scrim(), per_cell=True)
        rect = self._interpolate_rect(slot.widget, slot.rect)
        # A floating overlay (dialog / menu) occludes the base UI: mark its group
        # opaque so its surface fills stay solid under an active background reveal
        # instead of dissolving to show the file manager behind it. A "cover" layer
        # is different — it replaces the base entirely (the base is not drawn, see
        # render), so it dissolves like the file manager did and the wallpaper shows
        # through it. Hence: opaque unless it is a cover layer. A "translucent"
        # layer is part of the screen under it rather than floating over it (an
        # app's chrome drawn over a cover layer's content): it dissolves too,
        # without replacing what is beneath.
        see_through = bool(slot.hints.get("cover") or slot.hints.get("translucent"))
        self.backend.begin_group(slot.widget, rect, opaque=not see_through)
        # The shadow blurs beyond the rect, so it is drawn before clipping. A
        # layer that paints a rounded face (e.g. a Drawer) passes "radius" /
        # "corners" hints so the shadow silhouette matches the rounding.
        if slot.hints.get("shadow"):
            if self.backend.capabilities.supports("shadow"):
                # The caster silhouette must be filled with the layer's own
                # surface color so any sub-unit sliver of it left uncovered by
                # the layer's whole-unit content fill blends in, rather than
                # showing the backend's window-dark default as a hard fringe. A
                # bare shadowed modal carries no surface hint, so fall back to
                # the popup surface (what such modals paint).
                caster_bg = self._pane_background(slot.hints) or self.theme.popup_bg
                self.backend.draw_shadow(
                    rect.x, rect.y, rect.w, rect.h,
                    slot.hints.get("radius"), slot.hints.get("corners"),
                    caster_bg,
                )
            else:
                # No real compositing: the backend darkens a one-cell halo around
                # the layer instead (TUI stand-in). Pass the page background so the
                # halo stays continuous over any unpainted cell.
                self.backend.shadow_rect(
                    rect.x, rect.y, rect.w, rect.h,
                    self.theme.surface_bg("content"),
                )
        self.backend.push_clip(rect.x, rect.y, rect.w, rect.h)
        background = self._pane_background(slot.hints)
        # A "self_paint" layer (e.g. a Drawer with a rounded face) paints its
        # own background, so the Panel skips the square fill but still hands the
        # resolved color down for content inheritance — otherwise the square
        # fill would show under/around the rounded corners.
        if background is not None and not slot.hints.get("self_paint"):
            self.backend.fill_rect(rect.x, rect.y, rect.w, rect.h, Style(bg=background))
        layer_ctx = DrawContext(
            self.backend, rect, self.backend.capabilities,
            panel=self, background=background,
            # The top-most INTERACTIVE layer is the active modal, so it holds the
            # focus; a non-interactive overlay above it draws unfocused and leaves
            # the modal beneath drawing focused (its text field keeps the caret/IME).
            focused=slot is self._top_interactive_slot(),
            widget=slot.widget,
            # Opaque group unless a cover or translucent layer (see begin_group above).
            translucent=see_through,
        )
        slot.widget.draw(layer_ctx)
        layer_ctx._close()
        self.backend.pop_clip()
        self._apply_group_effect(slot.widget, rect)
        self.backend.end_group(slot.widget)

    # --- animation ----------------------------------------------------------------

    def animate(self, widget: Any, hints: dict[str, Any] | None = None) -> bool:
        # The transition's *kind* and the backend's capability together decide
        # who realizes it — resolution lives here in the Panel, never in the app.
        #
        # A COMPOSITING backend ("animation": GUI) renders every transition the
        # smooth way: it owns the optical ones (fade/scale/highlight, real alpha
        # and sub-unit transforms) and the slide transform; the Panel owns size
        # (a true re-measure) and the color tween.
        #
        # A STEPPED backend ("animation_ticks" but not "animation": a terminal)
        # cannot draw a smooth transition, so the Panel plays EVERY kind itself
        # as exactly two frames — an intermediate state then the target (the
        # 2-frame policy) — using whole-cell stand-ins:
        #   - slide / size    -> rect interpolation (a 2-step move / grow)
        #   - scale           -> rect inset (shrink-to-center, then full)
        #   - color           -> color interpolation (read via animated_color)
        #   - fade / highlight -> a one-frame group effect (a dim / color flash)
        # so no animation type is left out and none crawls.
        #
        # A STILL backend (neither capability) applies the change immediately.
        #
        # Returns whether a transition was scheduled: False on a still backend, so
        # a caller that must act *after* a transition (a drawer popping its layer
        # once it has slid out, via an ``on_complete`` hint) can fall back to doing
        # it at once when nothing will animate.
        hints = hints or {}
        # Any transition, even one that will not play, starts from rest: a
        # widget that went out (see _transition_done) is drawn again.
        self._gone.discard(widget)
        caps = self.backend.capabilities
        transition = hints.get("transition")
        smooth = caps.supports("animation")
        stepped = caps.supports("animation_ticks") and not smooth
        if not (smooth or stepped):
            return False  # still backend: the target state shows on next render
        if self.reduced_motion:
            # Same contract as a still backend: the target state is already what
            # the next render draws, and returning False makes an ``on_complete``
            # caller (a drawer popping its layer once closed) do its follow-up at
            # once rather than wait on a transition that will never tick.
            return False

        if transition in ("slide", "scale", "fade"):
            # The transition's own completion ends its motion - whoever plays
            # it says when it is done, so nothing is drawn at rest while it is
            # still on screen (a timer racing the backend's last frames let a
            # fading cover hide the screen beneath it for a frame). Going out
            # (fade / scale) ends with the widget gone, not back at rest; both
            # happen before the caller's own hook runs.
            token = self._mark_moving(widget, hints.get("duration_ms", 200) / 1000.0)
            out = transition in ("fade", "scale") and bool(hints.get("out"))
            hints = {**hints, "on_complete": self._transition_done(
                widget, token, out, hints.get("on_complete"))}
        if transition == "color":
            self._start_color_animation(widget, hints, stepped)
        elif transition == "size":
            # Always a Panel-owned re-measure (the widget redraws at each size).
            self._start_geometry_animation(widget, hints, stepped)
        elif transition == "slide":
            if smooth:
                self.backend.animate(widget, hints)  # GPU sub-unit transform
            else:
                self._start_geometry_animation(widget, hints, stepped)
        elif transition == "scale":
            if smooth:
                self.backend.animate(widget, hints)  # composited zoom
            else:
                self._start_geometry_animation(widget, hints, stepped)  # rect inset
        elif transition in ("fade", "highlight"):
            if smooth:
                self.backend.animate(widget, hints)  # real alpha overlay
            else:
                self._start_effect_animation(widget, hints, stepped)
        elif smooth:
            self.backend.animate(widget, hints)
        return True

    # --- text animation -------------------------------------------------------

    @property
    def text_effect(self) -> Any:
        """The active arriving-text effect (see :mod:`puikit.textfx`), or ``None``.

        Read from the **theme** (``theme.extras['text_effect']``) unless an app
        has set one explicitly, so turning the effect on is a theme data change
        and no app code ever branches on which theme is active. ``None`` under
        reduced motion, which is what makes every widget honor that setting
        without a line of its own."""
        if self.backend.reduced_motion:
            return None
        if self._text_effect_override is not None:
            return textfx.coerce(self._text_effect_override)
        theme = self.theme
        extras = getattr(theme, "extras", None) if theme is not None else None
        return textfx.coerce(extras.get("text_effect")) if extras else None

    def set_text_effect(self, effect: Any) -> None:
        """Force an arriving-text effect regardless of theme (a name, a params
        dict, a ``TextEffect``, or ``None`` to go back to reading the theme)."""
        self._text_effect_override = effect

    def animate_text(self, widget: Any) -> bool:
        """Replay the arriving-text effect over ``widget`` now.

        The escape hatch beside the automatic trigger. Text animates on its own
        when a widget *appears*; a widget that stays on screen while its content
        is wholly replaced — a file pane changing directory, a viewer loading a
        new file — calls this to say so. One call per widget, not per string.

        Returns whether anything was scheduled: ``False`` when no effect is
        active (no theme opted in, or reduced motion), so a caller can tell.
        """
        if self.text_effect is None:
            return False
        self._text_anims[id(widget)] = time.monotonic()
        self.backend.request_animation_ticks(self._animation_tick)
        return True

    def _prefix_widths(self, text: str, style: Style) -> list[float]:
        """Cumulative measured width of every prefix of ``text`` in ``style``:
        ``widths[i]`` is where character ``i`` starts. Used to position a reveal
        on a proportional run (see ``DrawContext._draw_measured``)."""
        key = (text, style)
        widths = self._prefix_cache.get(key)
        if widths is None:
            widths = [0.0]
            for i in range(1, len(text) + 1):
                widths.append(self.backend.measure_text(text[:i], style))
            self._prefix_cache[key] = widths
        return widths

    def _text_frame_reset(self) -> None:
        """Start-of-frame bookkeeping: this frame's drawn set becomes next
        frame's 'was drawn before', and the per-widget string counters clear."""
        self._text_drawn_prev = self._text_drawn_now
        self._text_drawn_now = set()
        self._text_seq.clear()
        self._text_row_ords.clear()

    def _text_unchanged(self, widget: Any, variant: Any = None) -> bool:
        """Whether every run ``widget`` draws this frame comes out of
        :meth:`_text_transform` as it went in - no arriving-text effect running
        on it - so a recorded block of its text may be drawn as recorded. Notes
        the widget as drawn, as a run through _text_transform would."""
        effect = self.text_effect
        if effect is None or widget is None:
            return True
        animates = getattr(widget, "animates_text", None)
        if animates is None:
            animates = not getattr(widget, "wants_text_input", False)
        if not animates:
            return True
        if variant is not None and textfx.merge(effect, variant) is None:
            return True
        wid = id(widget)
        self._text_drawn_now.add(wid)
        return wid not in self._text_anims and wid in self._text_drawn_prev

    def _block_stamp(self, ctx: "DrawContext") -> Any:
        """What a recorded block's resolved drawing depends on beyond its key:
        the theme, measuring, the unit size, the surfaces' opacity."""
        backend = self.backend
        return (id(self.theme), _text._measure_epoch, backend.base_pixel_size,
                getattr(backend, "surface_opacity", 1.0))

    def _text_transform(self, widget: Any, text: str, anim_key: Any = None,
                        variant: Any = None, grid: bool = True,
                        row: int = 0) -> str:
        """``text`` as the running arriving-text effect would draw it, or
        unchanged. Called from ``DrawContext.draw_text`` for every run.

        This is the whole per-widget cost of the text animation system: nothing.
        A widget draws its string normally and the effect is applied here.

        ``anim_key`` opts a widget into the finer, *content-level* trigger — see
        ``_text_key_start``. Widgets that pass nothing (almost all of them) get
        the plain appear trigger.
        """
        effect = self.text_effect
        if effect is None or not text or widget is None:
            return text
        animates = getattr(widget, "animates_text", None)
        if animates is None:
            # A widget that engages the text-input system is showing *editable*
            # content: a value the user is about to change, under a caret, that
            # they may be mid-way through typing. Scrambling or withholding it is
            # wrong in a way no theme should be able to ask for, so text input
            # implies no text animation — and any future input widget inherits
            # that without having to know this system exists. An explicit
            # ``animates_text = True`` still wins.
            animates = not getattr(widget, "wants_text_input", False)
        if not animates:
            return text  # opted out (a text field, a live counter)
        # A widget may vary the *flavor* — a text viewer materializing a
        # screenful rather than typing it out — while the theme keeps authority
        # over whether text animates at all and over the timing. Reached only
        # because ``effect`` above is non-None, so a widget preference can never
        # animate anything a theme left off. Resolved (including inheritance from
        # an ancestor) by the DrawContext; see its ``_text_variant``.
        if variant is not None:
            effect = textfx.merge(effect, variant)
            if effect is None:
                return text
        wid = id(widget)
        self._text_drawn_now.add(wid)
        staggered = True
        if anim_key is not None:
            start = self._text_key_start(wid, anim_key)
            # Each key carries its own clock (it started when that content
            # arrived), so a positional stagger would be wrong here: a lone new
            # log line at the bottom of a screen would be delayed by one stagger
            # step per row above it.
            staggered = False
        else:
            start = self._text_anims.get(wid)
            if start is None:
                # Not animating. Trigger on APPEARANCE: a widget absent from the
                # previous frame has just arrived, so its text animates in. A
                # widget already on screen does NOT retrigger — which is what
                # keeps scrolling a list, or a status bar counting up, from
                # re-animating every frame. Content that changes in place
                # announces itself through ``animate_text``.
                if wid in self._text_drawn_prev:
                    return text
                start = time.monotonic()
                self._text_anims[wid] = start
                self.backend.request_animation_ticks(self._animation_tick)
        if start is None:
            return text
        # Two counters, because they answer different questions. The ROW ordinal
        # paces the cascade and bounds it: strings sharing a row are one visual
        # unit, so they step together and cost one row against the cap. Keying
        # either on the string count instead makes the answer depend on how many
        # draw calls a widget happens to spend per row — a file pane spends about
        # one, a syntax-highlighted viewer about nine — so the same cap covered a
        # whole pane but only five lines of a viewer. The STRING index is kept
        # only to decorrelate noise between strings that share a row.
        row_ord = self._text_row_ordinal(wid, row)
        seq = self._text_seq.get(wid, 0)
        self._text_seq[wid] = seq + 1
        if effect.max_rows and row_ord >= effect.max_rows:
            # Past the cascade cap: draw complete rather than queueing an
            # animation the user would wait seconds to see finish.
            return text
        fn = effect.fn
        if fn is None:
            return text
        stagger = effect.stagger_ms if staggered else 0
        elapsed = (time.monotonic() - start) * 1000.0 - row_ord * stagger
        if elapsed < 0:
            elapsed = 0.0 if stagger else elapsed
        p = elapsed / max(1, effect.duration_ms)
        p = 0.0 if p < 0.0 else 1.0 if p > 1.0 else p
        p = easing_mod.resolve(effect.easing, default=easing_mod.linear)(p)
        # Decorrelate each string's noise by folding its position within the
        # widget into the churn counter. Without this, two rows of the same
        # length scramble to the *identical* junk on the same frame — a pane of
        # equal-width rows then reads as a repeating pattern rather than as data.
        # Offsetting rather than reseeding keeps the churn rate intact, since
        # frame still advances at scramble_fps.
        frame = int(time.monotonic() * effect.scramble_fps) + seq * 7919
        # ``grid`` is injected rather than themed: whether a run is column-aligned
        # is a property of the font it draws with, which only this layer knows.
        # A kind that substitutes glyphs must degrade on a proportional run — see
        # textfx._render_reveal.
        return fn(text, p, frame, {**effect.params, "grid": grid})

    def _text_key_start(self, wid: int, key: Any) -> float | None:
        """Start time for a content-keyed string, or ``None`` if it should not
        animate.

        The trigger for content that *arrives* while its widget stays on screen —
        a log line appended to a running stream. The plain appear trigger cannot
        see this (the widget never left), and ``animate_text`` is too coarse (it
        would re-animate every visible line, not the new one).

        Keys must increase monotonically over the widget's lifetime. That is what
        lets "new" be a single comparison against a high-water mark instead of a
        set of every key ever drawn — so a log running for days costs one integer,
        and a line scrolled back into view is correctly recognized as old rather
        than re-animating.
        """
        in_flight = self._text_key_anims.get(wid)
        start = in_flight.get(key) if in_flight is not None else None
        if start is not None:
            return start  # mid-animation; keep its own clock
        mark = self._text_marks.get(wid)
        try:
            already_seen = mark is not None and key <= mark
        except TypeError:
            already_seen = False  # non-orderable keys: treat every new one as new
        if already_seen:
            return None
        # Created only on a real start, never merely on being drawn, so a settled
        # widget leaves no empty entry behind and "is anything arriving?" stays a
        # plain truth test on this map.
        start = time.monotonic()
        self._text_key_anims.setdefault(wid, {})[key] = start
        self._text_marks[wid] = key
        self.backend.request_animation_ticks(self._animation_tick)
        return start


    def _text_row_ordinal(self, wid: int, row: int) -> int:
        """This row's position in the widget's draw order for this frame.

        Rows are numbered as they are first drawn rather than by their ``y``, so
        a scrolled pane cascades from its top visible row and a widget drawing
        out of order still gets a monotonic sequence."""
        ords = self._text_row_ords.setdefault(wid, {})
        ordinal = ords.get(row)
        if ordinal is None:
            ordinal = len(ords)
            ords[row] = ordinal
        return ordinal

    def _text_anims_done(self, now: float) -> None:
        """Drop widgets whose text has fully arrived. A widget's animation ends
        once its longest-staggered string has run its course."""
        effect = self.text_effect
        if effect is None:
            self._text_anims.clear()
            self._text_key_anims.clear()
            return
        for wid in [w for w, start in self._text_anims.items()
                    if (now - start) * 1000.0 >= effect.duration_ms
                    + effect.stagger_ms * max(1, self._text_seq.get(w, 1))]:
            del self._text_anims[wid]
        # Content-keyed strings each carry their own clock, so they expire
        # individually. Dropping them is what bounds this map: only strings still
        # arriving are held, never the whole history the mark stands for.
        for wid, in_flight in list(self._text_key_anims.items()):
            for key in [k for k, start in in_flight.items()
                        if (now - start) * 1000.0 >= effect.duration_ms]:
                del in_flight[key]
            if not in_flight:
                del self._text_key_anims[wid]

    @property
    def reduced_motion(self) -> bool:
        """Whether decorative motion is suppressed (see
        ``Backend.set_reduced_motion``). A self-animating widget reads this and
        draws its resting frame instead of a moving one; transitions started
        through ``animate`` are already resolved to their target for it."""
        return self.backend.reduced_motion

    def set_reduced_motion(self, enabled: bool) -> None:
        """Suppress or restore decorative motion app-wide. Stored on the backend
        (which owns background/post-effect motion) and read back through
        ``Panel.reduced_motion``, so an app has one place to set it and widgets
        one place to read it."""
        self.backend.set_reduced_motion(enabled)

    def request_animation_ticks(self, callback: Any) -> bool:
        """Register a per-frame tick ``callback`` for a widget that animates
        itself (a busy spinner). Gated on the ``animation`` capability: on a
        still backend nothing is registered — the widget simply renders one
        frame on each ordinary render — so the widget never branches on the
        backend. The callback returns False to unregister. Returns whether
        ticking started."""
        caps = self.backend.capabilities
        if not (caps.supports("animation") or caps.supports("animation_ticks")):
            return False
        self.backend.request_animation_ticks(callback)
        return True

    @property
    def dispatches_to_main_thread(self) -> bool:
        """True when ``call_on_main_thread`` is available — i.e. the backend runs
        a native loop on a UI thread that worker threads can hand work back to.
        An app reads this to choose an event-driven design (wake the UI thread on
        each producer) over a polling animation tick that drains queues on a
        timer. False on single-threaded poll-loop backends, which drain their own
        producers each iteration."""
        return self.backend.capabilities.supports("main_thread_dispatch")

    def call_on_main_thread(self, callback: Any) -> bool:
        """Schedule ``callback`` on the UI thread from any thread, waking the
        loop. Returns False (a no-op) when the backend can't dispatch, so callers
        that only take this path under ``dispatches_to_main_thread`` stay simple."""
        if not self.backend.capabilities.supports("main_thread_dispatch"):
            return False
        self.backend.call_on_main_thread(callback)
        return True

    def call_later(self, delay_seconds: float, callback: Any) -> Any:
        """Schedule ``callback`` once on the UI thread after ``delay_seconds``;
        returns a zero-argument cancel function. Available on every backend (a
        native one-shot timer where the backend has one, the animation tick
        otherwise), so apps need no capability check. UI-thread-only, and
        enforced: once the backend is open, calling this (or the cancel) from
        another thread raises RuntimeError — from a worker thread, hand it
        over with ``call_on_main_thread(lambda: panel.call_later(...))``."""
        return self.backend.call_later(delay_seconds, callback)

    def _forget_gone(self, index: int) -> None:
        """The layer at ``index`` is leaving: forget that it went out, and bring
        back everything beneath it that went out for it and that nothing has
        brought back (a close that played no transition)."""
        self._gone.discard(self.base)
        for slot in self._layers[:index + 1]:
            self._gone.discard(slot.widget)

    def _is_gone(self, widget: Any) -> bool:
        """Whether ``widget`` has gone out (see _transition_done). On a stepped backend
        the frame at the end of a fade "out" is already its gone frame: the
        2-frame policy's target is the end state, which for going out is absent."""
        if widget in self._gone:
            return True
        eff = self._effect_anims.get(widget)
        return (eff is not None and bool(eff.hints.get("out"))
                and not eff.active(time.monotonic()))

    def _transition_done(self, widget: Any, token: object, out: bool,
                         then: Any) -> Callable[[], None]:
        """The completion hook a moving transition is played with: it ends the
        motion (unless a later transition on the widget owns it now), leaves a
        widget that went out gone, runs the caller's hook, and renders the
        widget at rest - a cover layer replacing what is beneath it again."""
        def done() -> None:
            if self._moving.get(widget) is token:
                del self._moving[widget]
            if out:
                self._gone.add(widget)
            if then is not None:
                then()
            # Drawn now, never put off for waiting input (_defer_for_input):
            # the backend repaints right after this hook, and with the
            # transition over it would draw the last frame's widget at rest -
            # a layer that faded out (or the screen a viewer covered) back at
            # full strength for a frame. The key-up of the Esc or Enter that
            # started a short fade arrives about when it ends, so that
            # happened on about every other open or close.
            self._render_not_deferred()
        return done

    def _render_not_deferred(self) -> None:
        """``render()`` without :meth:`_defer_for_input`: for a frame the
        screen must show before the backend paints again."""
        held = self._paying_owed
        self._paying_owed = True
        try:
            self.render()
        finally:
            self._paying_owed = held

    #: How long past its length a transition may run before the Panel stops
    #: waiting for its completion and treats it as settled: only a backend that
    #: never reports one (or a transition replaced before it ended) needs it.
    _SETTLE_GRACE = 0.5

    def _mark_moving(self, widget: Any, duration: float) -> object:
        """Note that ``widget``'s layer is in motion, until its completion hook
        (see _transition_done) says otherwise; return the token that hook
        checks. A fallback timer settles it well after ``duration`` should the
        hook never come."""
        token = object()
        self._moving[widget] = token

        def settle() -> None:
            if self._moving.get(widget) is not token:
                return  # completed already, or a later transition owns it
            del self._moving[widget]
            if widget is self.base or any(s.widget is widget for s in self._layers):
                self.render()

        self.call_later(duration + self._SETTLE_GRACE, settle)
        return token

    def _animating(self, widget: Any) -> bool:
        """Whether ``widget`` (a layer, or ``panel.base``) is mid-transition, on
        either playback path."""
        return (widget in self._moving or widget in self._size_anims
                or widget in self._effect_anims)

    def beneath(self, widget: Any) -> list[Any]:
        """What the cover layer ``widget`` covers - what was on screen before it
        came up and comes back when it leaves - bottom first: the next cover
        layer down, or ``panel.base`` when there is none, then every layer
        between it and ``widget``. An app crossing a full-window layer with the
        screen it replaces animates these together; a ``widget`` not in the
        stack is taken as about to be pushed on top."""
        idx = next((i for i, s in enumerate(self._layers) if s.widget is widget),
                   len(self._layers))
        lower = [i for i in range(idx) if self._layers[i].hints.get("cover")]
        if lower:
            return [s.widget for s in self._layers[lower[-1]:idx]]
        return [self.base] + [s.widget for s in self._layers[:idx]]

    def _layer_moving(self, widget: Any) -> bool:
        """Whether ``widget``'s layer is mid-transition (see _mark_moving): a
        Panel-driven geometry step on a terminal, or a composited one on GUI."""
        return widget in self._moving or widget in self._size_anims

    def _start_geometry_animation(
        self, widget: Any, hints: dict[str, Any], stepped: bool
    ) -> None:
        # Works for any widget in the tree: the target rect is whatever the
        # widget is given at draw time (Panel slot, layer, or Container child).
        # A given call carries one shape — slide offset, size, or scale — and
        # the unused fields stay no-ops, so one mechanism covers all three.
        self._size_anims[widget] = _GeometryAnimation(
            start=time.monotonic(),
            duration=hints.get("duration_ms", 200) / 1000.0,
            from_w=float(hints["from_w"]) if "from_w" in hints else None,
            from_h=float(hints["from_h"]) if "from_h" in hints else None,
            from_dx=float(hints.get("from_dx", 0.0)),
            from_dy=float(hints.get("from_dy", 0.0)),
            from_scale=float(hints["from_scale"]) if "from_scale" in hints else None,
            out=bool(hints.get("out", False)),
            on_complete=hints.get("on_complete"),
            stepped=stepped,
            easing=easing_mod.resolve(hints["easing"], default=easing_mod.linear)
            if "easing" in hints else None,
        )
        self.backend.request_animation_ticks(self._animation_tick)

    def _start_color_animation(
        self, widget: Any, hints: dict[str, Any], stepped: bool
    ) -> None:
        # Keyed by (widget, key) so one widget can tween several colors at once
        # (e.g. its foreground and background independently).
        key = (widget, hints.get("key"))
        self._color_anims[key] = _ColorAnimation(
            start=time.monotonic(),
            duration=hints.get("duration_ms", 200) / 1000.0,
            from_color=tuple(hints["from"]),
            to_color=tuple(hints["to"]),
            stepped=stepped,
            easing=easing_mod.resolve(hints["easing"], default=easing_mod.linear)
            if "easing" in hints else None,
        )
        self.backend.request_animation_ticks(self._animation_tick)

    def _start_effect_animation(
        self, widget: Any, hints: dict[str, Any], stepped: bool
    ) -> None:
        # A group optical effect (fade/highlight) the Panel paints as a one-frame
        # stand-in over the widget's whole group; only reached on a stepped
        # backend (a compositing backend renders these itself).
        self._effect_anims[widget] = _EffectAnimation(
            kind=hints["transition"],
            start=time.monotonic(),
            duration=hints.get("duration_ms", 200) / 1000.0,
            hints=hints,
            stepped=stepped,
        )
        self.backend.request_animation_ticks(self._animation_tick)

    def animated_color(
        self, widget: Any, key: Any = None, default: Any = None
    ) -> Any:
        """Current value of a color transition started on ``widget`` (see
        ``DrawContext.animated_color``), or ``default`` when none is running."""
        anim = self._color_anims.get((widget, key))
        if anim is None:
            return default
        return anim.value_at(time.monotonic())

    def _apply_group_effect(self, widget: Any, rect: Rect) -> None:
        """Paint a running fade/highlight effect over a freshly-drawn group as a
        single intermediate frame (the 2-frame policy's stand-in for a composited
        overlay). On the target frame the effect is inactive, so nothing is drawn
        and the group reads clean; then the tick drops it."""
        eff = self._effect_anims.get(widget)
        if eff is None or not eff.active(time.monotonic()):
            return
        if eff.kind == "fade":
            # No alpha on a terminal: a fade reads as one dim pass over the
            # group. Unlike the modal dim_below veil (a fixed dark scrim), a fade
            # is opacity — each cell sinks toward its OWN background (fade=True),
            # so the intermediate frame follows the actual grid cells (a popup
            # surface stays popup-colored) instead of collapsing every surface to
            # one pair. The theme scrim is still passed as the polarity-correct
            # fallback for any untouched cell.
            self.backend.dim_rect(
                rect.x, rect.y, rect.w, rect.h, scrim=self.theme.fade_scrim(), fade=True
            )
        else:  # highlight
            color = eff.hints.get("color") or self.theme.accent
            self.backend.flash_rect(rect.x, rect.y, rect.w, rect.h, color)

    def _animation_tick(self) -> bool:
        now = time.monotonic()
        # Advance the stepped (terminal) animations one frame; compositing
        # animations are time-driven and ignore the step counter.
        for anim in (
            *self._size_anims.values(),
            *self._color_anims.values(),
            *self._effect_anims.values(),
        ):
            if anim.stepped:
                anim.step += 1
        self.render()  # renders the new frame (intermediate, then target)
        # Drop the finished ones AFTER they have rendered their target frame, so
        # the steady state (assigned rect, resting color, no effect) persists.
        finished = [
            (w, a) for w, a in self._size_anims.items() if a.progress(now) >= 1.0
        ]
        for w, _a in finished:
            del self._size_anims[w]
        # A cover layer that just came to rest drew its last frame over the UI
        # beneath (see _layer_moving); draw it once more, replacing that UI.
        settled = {w for w, _a in finished if w not in self._moving}
        if any(s.widget in settled and s.hints.get("cover") for s in self._layers):
            self.render()
        # Fire each geometry animation's completion hook last — a slide-out close
        # pops its layer here, having already rendered its final (off-edge) frame,
        # then re-renders the page without it.
        for _w, a in finished:
            if a.on_complete is not None:
                a.on_complete()
        for k in [k for k, a in self._color_anims.items() if a.progress(now) >= 1.0]:
            del self._color_anims[k]
        done_effects = [(w, a) for w, a in self._effect_anims.items()
                        if a.progress(now) >= 1.0]
        for w, _a in done_effects:
            del self._effect_anims[w]
        # A fade-out close (a layer leaving) removes it here, as a slide-out does.
        for _w, a in done_effects:
            on_complete = a.hints.get("on_complete")
            if on_complete is not None:
                on_complete()
        self._text_anims_done(now)
        if not (self._text_anims or self._text_key_anims):
            self._prefix_cache.clear()  # nothing in flight: drop the measurements
        return bool(self._size_anims or self._color_anims or self._effect_anims
                    or self._text_anims or self._text_key_anims)

    def _interpolate_rect(self, widget: Any, rect: Rect) -> Rect:
        """The widget's rect with any running geometry transition applied: a
        slide offset that decays to zero, a size that grows to its final extent,
        and/or a scale inset that opens to full. The interpolated rect drives
        both the content draw and its clip, so an off-edge / inset part is
        clipped to the screen exactly as a transform would clip it.

        Motion is linear. On a character grid (no ``pixel_layout``) the result
        is snapped to whole base units, so each frame advances by an integer
        number of cells — and on a terminal there are only two such frames."""
        anim = self._size_anims.get(widget)
        if anim is None:
            return rect
        p = anim.progress(time.monotonic())
        x, y = rect.x, rect.y
        from_w = anim.from_w if anim.from_w is not None else rect.w
        from_h = anim.from_h if anim.from_h is not None else rect.h
        w = from_w + (rect.w - from_w) * p
        h = from_h + (rect.h - from_h) * p
        if anim.from_scale is not None:
            # Scale toward the rect center: shrink to from_scale, grow to full.
            s = anim.from_scale + (1.0 - anim.from_scale) * p
            w, h = rect.w * s, rect.h * s
            x += (rect.w - w) / 2.0
            y += (rect.h - h) / 2.0
        # Slide in decays the offset to zero (1 - p); slide out grows it (p).
        slide_p = p if anim.out else (1.0 - p)
        x += anim.from_dx * slide_p
        y += anim.from_dy * slide_p
        result = Rect(x, y, w, h)
        if not self.backend.capabilities.supports("pixel_layout"):
            result = Rect(
                round(result.x), round(result.y), round(result.w), round(result.h)
            )
        return result

    # --- text input -----------------------------------------------------------------

    def request_text_input(self, x: float, y: float, hints: dict[str, Any] | None = None) -> None:
        request = getattr(self.backend, "request_text_input", None)
        if request is not None:
            request(x, y, hints or {})

    # --- pointer shape --------------------------------------------------------

    def request_pointer_shape(self, shape: str | None) -> None:
        """A widget asks for the mouse pointer shape over it, named with a CSS/X
        cursor name (``"text"``, ``"pointer"``, ``"not-allowed"``, ...). Called
        during draw, typically gated on ``ctx.hovered``; the last (topmost) call
        in a frame wins and is applied to the backend at the end of render().

        One intent, every backend: a ``pointer_shape`` backend sets a real OS
        cursor (or asks the terminal via OSC 22); others no-op. The widget never
        branches on the capability."""
        self._pointer_shape = shape

    # --- clipboard ------------------------------------------------------------

    def get_clipboard(self) -> str:
        """Plain-text clipboard contents, delegated to the backend (a real OS
        clipboard where available, a process-local buffer otherwise). Widgets
        call this for paste without knowing which backend they run on."""
        return self.backend.get_clipboard()

    def set_clipboard(self, text: str) -> None:
        """Replace the plain-text clipboard contents. See ``get_clipboard``."""
        self.backend.set_clipboard(text)

    def set_clipboard_rich(
        self, text: str, *, html: str | None = None, rtf: str | None = None
    ) -> None:
        """Replace the clipboard with plain ``text`` plus optional ``html`` /
        ``rtf`` representations, so a rich editor pastes the formatting while a
        plain target still gets ``text``. Delegated to the backend; where the
        backend lacks ``clipboard_rich`` the rich reps are dropped and the plain
        text is written, so the widget never branches (see
        ``Backend.set_clipboard_rich``)."""
        self.backend.set_clipboard_rich(text, html=html, rtf=rtf)

    # --- file clipboard -------------------------------------------------------

    def set_clipboard_files(self, paths: Any, *, cut: bool = False) -> bool:
        """Put files on the OS clipboard so Finder / Explorer (or any app) can
        paste them; ``cut`` asks for a move where the platform supports it.
        Returns True if they reached the OS clipboard. On a backend without
        ``clipboard_files`` (a terminal, Linux) this returns False and changes
        nothing — the app keeps its own file clipboard, and never branches."""
        return bool(self.backend.set_clipboard_files([str(p) for p in paths], cut))

    def get_clipboard_files(self) -> Any:
        """The files on the OS clipboard as a
        :class:`~puikit.clipboard.ClipboardFiles`, or None (none there, or no
        OS file clipboard on this backend)."""
        return self.backend.get_clipboard_files()

    def clipboard_change_count(self) -> int | None:
        """Changes whenever anything writes the OS clipboard; compare it with
        the value just after your own write to know whether another
        application has replaced it. None without an OS file clipboard."""
        return self.backend.clipboard_change_count()

    # --- open a URL -----------------------------------------------------------

    def open_url(self, url: str) -> bool:
        """Open ``url`` (a clicked hyperlink) in the OS handler. One intent,
        resolved per backend: ``os_open`` backends launch the default handler
        (a browser, the file's app); others — notably TUI — fall back to copying
        the URL to the clipboard. Returns True if a handler was launched, False
        if the clipboard fallback was used. The caller never branches."""
        return self.backend.open_url(url)

    # --- share files ----------------------------------------------------------

    def share_files(
        self, paths: Any, anchor: tuple[float, float, float, float] | None = None
    ) -> bool:
        """Offer ``paths`` to other apps through the OS share sheet (capability
        ``os_share``): the user picks where they go. ``anchor`` is the base-unit
        rect ``(x, y, w, h)`` of what is being shared - a row - for a sheet
        that is a popover to point at; None centres it. Returns True when a
        sheet was shown, False without the capability (every terminal backend)
        or when the platform refused; there is no fallback, so an app offers
        the command only where ``os_share`` is supported.

        @preview (docs/drag_drop.md)."""
        paths = [str(p) for p in paths]
        if not paths or not self.backend.capabilities.supports("os_share"):
            return False
        return bool(self.backend.share_files(paths, anchor))

    # --- drag source ----------------------------------------------------------

    def begin_file_drag(
        self,
        paths: Any,
        event: Event | None = None,
        operations: tuple[str, ...] = ("copy",),
        on_complete: Any | None = None,
    ) -> bool:
        """Export ``paths`` (file paths) as an OS drag, so the user can drop
        them onto another app. One intent, resolved per backend: ``os_drag_drop``
        backends start a native drag session (macOS NSDraggingSource); others —
        notably TUI, where the terminal owns the window and no app can be a drag
        source — fall back to copying the paths to the clipboard so the user can
        paste them into the target. The caller (a file list's drag handler)
        never branches.

        ``operations`` is the offered set (``"copy"`` / ``"move"`` / ``"link"``);
        the destination chooses one. PuiKit never deletes files — for a ``move``
        the app does it, prompted by ``on_complete(op)`` once the session ends
        (``op`` is the chosen operation, or ``"none"`` if cancelled). The
        clipboard fallback is copy semantics, so it reports ``"copy"``.

        Returns True if a real drag session began, False if the clipboard
        fallback was used. ``event`` is the originating MOUSE_DRAG event; a
        native session must start from it."""
        paths = [str(p) for p in paths]
        if self.backend.capabilities.supports("os_drag_drop"):
            return self.backend.begin_file_drag(paths, event, operations, on_complete)
        self.backend.set_clipboard("\n".join(paths))
        if on_complete is not None:
            on_complete("copy")
        return False

    # --- quitting ---------------------------------------------------------------

    def set_quit_handler(self, handler: Callable[[], None] | None,
                         shortcut: str | None = None) -> None:
        """Ask ``handler`` when the platform asks the app to quit — the macOS
        application menu's Quit or the Dock's, the main window's close button
        — instead of quitting at once; the app calls ``backend.quit()`` itself
        once it decides to. ``shortcut`` is what the macOS Quit item shows
        (display-only, as every menu shortcut is: the key reaches the app's
        keymap). On a backend with no such requests it is only recorded, so
        the app never branches on the platform. See
        :meth:`Backend.set_quit_handler`."""
        self.backend.set_quit_handler(handler, shortcut)

    def set_background_handler(self, handler: Callable[[], None] | None) -> None:
        """Call ``handler`` when the app goes to the background on a platform
        that may end it there without a quit request (Android): the place to
        save state. Only recorded on a backend that always asks before
        quitting, so the app never branches on the platform. See
        :meth:`Backend.set_background_handler`."""
        self.backend.set_background_handler(handler)

    # --- menus ----------------------------------------------------------------

    def set_menu_bar(self, menu: Any | None, owner: Any = None) -> None:
        """Install an app menu bar from a puikit.menu.Menu (its items each
        carry a submenu). On ``native_menus`` backends this becomes the real
        OS menu bar at the top of the screen; on others it is a no-op here —
        the app places a MenuBar widget that renders the bar in-window. The
        MenuBar widget calls this itself once it knows the backend, so the app
        never branches on the capability.

        Without ``owner`` it is the base surface's bar. With ``owner`` - a
        layer's widget - it is that layer's: the bar shown while the layer is
        the topmost one owning a bar, and active while it is the top
        interactive layer (:meth:`_menu_bar_active`). A layer that is another
        screen of the app rather than a modal over it registers the bar it
        shows (the base's own menu, or one of its own); ``menu=None`` takes a
        layer's bar back, and a layer that goes takes its bar with it.

        The bar is handed over with :meth:`_menu_bar_active`, so an OS bar
        follows the layer stack instead of standing outside it."""
        if owner is None:
            self._menu_bar = menu
        elif menu is None:
            self._layer_menu_bars.pop(id(owner), None)
        else:
            self._layer_menu_bars[id(owner)] = (owner, menu)
        self._sync_menu_bar(force=owner is None)

    def _menu_bar_owner(self) -> tuple[Any, Any]:
        """``(owner, menu)`` of the bar to show: the topmost shown layer that
        owns one, else the base surface's (owner None). A bar whose layer has
        gone is forgotten here."""
        bars = self._layer_menu_bars
        if bars:
            for key, (widget, _menu) in list(bars.items()):
                if self._find_layer(widget) is None:
                    del bars[key]
            for slot in reversed(self._layers):
                found = bars.get(id(slot.widget))
                if found is not None and found[0] is slot.widget:
                    return found
        return None, self._menu_bar

    def _sync_menu_bar(self, force: bool = False) -> None:
        """Hand a native backend the bar to show when that changed: a layer
        owning one came, went, or was hidden (each render asks)."""
        if not self.backend.capabilities.supports("native_menus"):
            return
        _owner, menu = self._menu_bar_owner()
        if menu is self._native_menu_bar and not force:
            return
        self._native_menu_bar = menu
        self.backend.set_menu_bar(menu, is_active=self._menu_bar_active)

    def _menu_bar_active(self) -> bool:
        """Whether the installed menu bar is the active surface's — asked by a
        native backend each time one of its menus opens, and again before an
        item fires.

        An OS menu bar lives outside the layer stack: a click on it never
        passes through :meth:`dispatch_event`, so a modal layer could own the
        keyboard while every menu item went on driving the surface underneath
        it (xefm#388). The in-window MenuBar has no such hole — the top
        interactive layer takes events exclusively, so both the activation key
        and a click on the strip are swallowed by the open surface. This is
        what makes the two agree.

        The question is whose bar is installed rather than whether a layer
        exists: the base surface's bar is active while no layer is up, a
        layer's (``set_menu_bar(menu, owner=...)``) while that layer is the top
        interactive one. A dialog over either greys it.
        """
        slot = self._top_interactive_slot()
        owner, _menu = self._menu_bar_owner()
        if slot is None:
            return owner is None
        return owner is slot.widget

    def popup_menu(
        self, menu: Any, x: float, y: float, on_done: Any | None = None,
        bar: Any | None = None, top: float | None = None,
    ) -> None:
        """Open ``menu`` as a context menu with its top-left near base-unit
        (x, y). Native backends hand it to the OS; others push a widget-rendered
        popup layer. One intent, resolved per backend — the caller (a widget's
        right-click handler) never branches.

        ``bar`` is set only when this popup is a MenuBar pulldown: the popup
        walks that bar on ←/→ and Alt+letter. A bar pulldown only ever takes
        the widget path, so the native branch ignores it.

        ``top`` is the highest the popup and its submenus may sit: a menu
        hanging from a row of menu buttons passes the row's bottom edge, so a
        long menu scrolls below the row rather than moving up over it. A bar
        pulldown defaults to ``y`` (the bar's bottom edge), anything else to
        the window's top. The native branch ignores it."""
        if self.backend.capabilities.supports("native_menus"):
            self.backend.popup_menu(menu, x, y, on_done)
            return
        from .widgets.menu import MenuPopup, fit_popup, popup_geometry, separator_height

        vector = self.backend.capabilities.supports("vector_shapes")
        w, h, row_h = popup_geometry(menu, self.backend.measure_text, vector,
                                     tap=self.tap_height)
        # A bar pulldown hangs from the bar's bottom edge (y) and never rises
        # over the bar: a long menu scrolls below it instead.
        if top is None:
            top = y if bar is not None else 0.0
        popup = MenuPopup(menu, row_h=row_h, bar=bar, top=top,
                          sep_h=separator_height(row_h, vector))

        def close() -> None:
            # Pop only if our popup is still the top layer (a submenu it opened
            # pops itself first).
            if self._layers and self._layers[-1].widget is popup:
                self.pop_layer()
            if on_done is not None:
                on_done()

        popup.on_close = close
        # Keep the popup on-screen: nudge it left/up if it would overflow, and
        # cut a list taller than the window to a scrolling one.
        x, y, w, h = fit_popup(
            x, y, w, h, row_h, self.backend.size_units, self.backend.scrollbar_units,
            top=top)
        # Above whatever is on top: a popup opened from a modal dialog (a
        # chip's values, a field's history) must not open beneath it, where
        # it could neither be seen nor closed. 60 stays the floor, so a menu
        # opened over the main window sits where it always has.
        top_z = max((slot.z for slot in self._layers), default=0)
        self.push_layer(
            popup, z=max(60, top_z + 1),
            hints={"shadow": True, "x": x, "y": y, "w": w, "h": h},
        )

    # --- event routing ----------------------------------------------------------------

    def dispatch_event(self, event: Event) -> bool:
        """Route an event to widgets. Returns True if it was consumed — and, for
        a ``MOUSE_MOVE`` (which no widget receives), True when the move changes
        a hover cue or cursor the last frame drew, so the caller re-renders only
        then."""
        # Size-dependent handling (layer placement, hit testing helpers) must
        # see the bound window's geometry - the main window's (None) included,
        # even when another window's handler is the one dispatching.
        with self.backend._window_scope(self._window):
            handled = self._dispatch_event_impl(event)
            if handled and event.type is EventType.CONTEXT_MENU:
                # A long press that opened something says so under the
                # finger; one that met nothing stays silent.
                self.backend.touch_feedback()
            return handled

    def _dispatch_event_impl(self, event: Event) -> bool:
        # Track the pointer for hover/press styling on any positioned mouse event.
        before = self._pointer
        if event.x is not None and event.type in (
            EventType.MOUSE_CLICK, EventType.MOUSE_DOWN, EventType.MOUSE_UP,
            EventType.MOUSE_DRAG, EventType.MOUSE_MOVE, EventType.MOUSE_SCROLL,
            EventType.FILE_DROP, EventType.CONTEXT_MENU,
        ):
            self._pointer = (event.x, event.y)
        # Plain hover movement updates the pointer but is not delivered to a
        # widget. It returns whether the move changes what the last frame drew
        # from the pointer — a hover cue, a cursor shape — so the caller
        # re-renders only then: redrawing a whole window for every mouse move
        # that crosses nothing starves the frame of time on a slow machine.
        if event.type is EventType.MOUSE_MOVE:
            delivered = self._deliver_motion(event)
            return self._pointer_move_matters(before, self._pointer) or delivered

        # The topmost INTERACTIVE layer gets events exclusively (modal behavior);
        # it owns its own focus traversal (e.g. a dialog cycles its buttons), so
        # Tab is routed in, not intercepted here. A non-interactive overlay above
        # it (a completion popup) is transparent to events — they pass to the modal
        # beneath, which drives the overlay itself.
        slot = self._top_interactive_slot()
        if slot is not None:
            return self._route_mouse(slot, event, clamp=False, is_layer=True)

        # Tab / Shift+Tab walk the whole focus tree from the root, crossing
        # container boundaries and wrapping at the ends — one mechanism instead
        # of each container cycling on its own.
        # A focused leaf that declares ``captures_tab`` (a terminal, where Tab is
        # completion) takes Tab itself; focus then leaves it by mouse or by a
        # key the app reserves (prototype, xefm#900).
        if event.type is EventType.KEY and event.key == "tab" and not getattr(
            self.focused_leaf(), "captures_tab", False
        ):
            return self.focus_tab(-1 if "shift" in event.modifiers else 1)

        if event.type in (
            EventType.MOUSE_CLICK, EventType.MOUSE_DOWN, EventType.MOUSE_UP,
            EventType.MOUSE_DRAG, EventType.MOUSE_SCROLL, EventType.FILE_DROP,
            EventType.FILE_DRAG_OVER, EventType.CONTEXT_MENU,
        ) and not aimed_at_focus(event):
            # A drag/release belongs to the slot the press began on, so a gesture
            # that wanders off its origin (a button drag-off, a selection drag
            # past the pane edge) still reaches the right widget.
            if event.type in (EventType.MOUSE_UP, EventType.MOUSE_DRAG) and self._press_slot is not None:
                return self._route_mouse(self._press_slot, event, clamp=True, is_layer=self._press_is_layer)
            for slot in reversed(self._children):
                hit = slot.rect
                if event.x is not None and hit.contains(event.x, event.y):
                    return self._route_mouse(slot, event, clamp=True, is_layer=False)
            return False

        if self._focused is not None:
            for slot in self._children:
                if slot.widget is self._focused:
                    return self._deliver(slot, event)
        return False

    def _route_mouse(
        self, slot: "_Slot", event: Event, *, clamp: bool, is_layer: bool
    ) -> bool:
        """Route a positioned mouse event to ``slot``, owning the press→click
        gesture: a left MOUSE_DOWN is captured (and focuses the slot), and the
        matching MOUSE_UP synthesizes a MOUSE_CLICK only when the release lands
        back over the press slot — a release elsewhere cancels. An atomic
        MOUSE_CLICK (backends without down/up, or the right button) passes
        straight through."""
        if event.type is EventType.MOUSE_DOWN:
            self._press_down = (event.x, event.y) if event.x is not None else None
            self._press_slot = slot
            self._press_is_layer = is_layer
            if not is_layer:
                focus_on_click(self, slot.widget)
            self._deliver(slot, event, clamp=clamp)
            # A press always reports handled: it may have moved focus or armed a
            # pressed cue, so the host must re-render even if the widget itself
            # ignored the down (most widgets act on the synthesized click).
            return True
        if event.type is EventType.MOUSE_DRAG:
            handled = self._deliver(slot, event, clamp=clamp)
            # While a press is captured, the held pressed cue tracks the pointer
            # (and clears on drag-off), so the frame needs a redraw regardless.
            return handled or self._press_down is not None
        if event.type is EventType.MOUSE_UP:
            # A release completes a press only if one was captured. Windows
            # reports the right button's release although its press came as
            # an atomic MOUSE_CLICK; made a click too, it was a second
            # right-click (a terminal pasted twice).
            pressed = self._press_slot is not None
            self._press_down = None
            self._press_slot = None
            self._press_is_layer = False
            self._deliver(slot, event, clamp=clamp)
            # Fire the click only if the pointer is still over the press slot (a
            # modal layer always owns it); otherwise the gesture was cancelled.
            # A release the backend flags as a cancel (a touch that turned into
            # a scroll or a long press) is never a click, a layer's included:
            # its point is off the window, and a modal read it as a click
            # outside and closed (a dialog scrolled by finger, a menu held).
            over = (pressed and not event.hints.get("cancel")
                    and (is_layer or self._over_slot(slot, event)))
            if over:
                click = replace(event, type=EventType.MOUSE_CLICK)
                self._deliver(slot, click, clamp=clamp)
            # A release ends a captured press; re-render to settle the cue / show
            # the click result.
            return True
        if event.type is EventType.CONTEXT_MENU:
            # Focus follows only a long press something took: one that met
            # nothing changes nothing.
            handled = self._deliver(slot, event, clamp=clamp)
            if handled and not is_layer:
                focus_on_click(self, slot.widget)
            return handled
        if event.type is EventType.MOUSE_CLICK and not is_layer:
            focus_on_click(self, slot.widget)
        return self._deliver(slot, event, clamp=clamp)

    def _over_slot(self, slot: "_Slot", event: Event) -> bool:
        if event.x is None:
            return False
        return slot.rect.contains(event.x, event.y)

    def _deliver(self, slot: _Slot, event: Event, clamp: bool = False) -> bool:
        local = event.translated(-slot.rect.x, -slot.rect.y)
        if clamp and local.x is not None:
            # Margin clicks land outside the content rect; pull them just inside
            # the nearest edge so the widget acts on a coordinate it actually
            # drew. In-bounds clicks are left untouched (no quantizing to whole
            # cells), so routing keeps the same sub-unit precision the hover /
            # press cue reads from the raw pointer.
            x = min(max(local.x, 0.0), max(0.0, slot.rect.w - _EDGE_EPS))
            y = min(max(local.y, 0.0), max(0.0, slot.rect.h - _EDGE_EPS))
            if (x, y) != (local.x, local.y):
                # Keep the pre-clamp position alongside it: a widget that acts on
                # *how far outside* itself the pointer is (a selection drag past
                # the edge, which scrolls faster the further out it goes) cannot
                # recover that from a coordinate pinned to its own edge. Everyone
                # else keeps reading the in-bounds x/y and never looks.
                hints = {**local.hints, "pointer_x": local.x, "pointer_y": local.y}
                local = replace(local, x=x, y=y, hints=hints)
        return bool(slot.widget.handle_event(local))
