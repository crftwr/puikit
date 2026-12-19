"""Widget base class.

Widgets draw through the DrawContext given by the Panel and never talk to a
backend directly, so one implementation runs on every backend.
"""

from __future__ import annotations

from typing import Any

from .._accessibility import Accessible
from ..backend import Style, TextAttribute
from ..event import Event
from ..layout import LayoutContext, SizeRequest
from ..panel import DrawContext
from ..text import display_width

# Height of a single-line control box (field, button) in base units on
# pixel backends: one text line plus a little vertical padding above and below
# (the text is centered). Whole-unit (TUI) backends use a single cell instead —
# a taller box there would spend extra rows and fall back to a box-drawing frame
# that overdraws the text. Controls report this via ``view_height`` so a host
# like ScrollView reserves the right room per backend.
CONTROL_HEIGHT = 1.5


def tap_pitch(ctx: Any, height: float) -> float:
    """``height`` - a row's or a control's own, in base units - raised to the
    least a finger can tap where the screen is touched (``ctx.tap_height``, a
    DrawContext or a LayoutContext; 0.0 elsewhere, which leaves it as is)."""
    return max(height, float(getattr(ctx, "tap_height", 0.0) or 0.0))


def control_height(ctx: Any) -> float:
    """A single-line control's height on pixels (field, button, menu item):
    :data:`CONTROL_HEIGHT`, or the tap height on a touch screen where that is
    taller. A character grid keeps one cell - the caller's branch, as
    before."""
    return tap_pitch(ctx, CONTROL_HEIGHT)


def selected_row_style(
    base: Style, theme: Any, focused: bool, vector: bool = False
) -> Style:
    """Style for the selected row of a list-like widget (ListView, TreeView).

    A selection reads as *active* only while the widget holds focus, and the
    **louder** cue always marks the focused state — never the reverse
    (interaction_states.md §4b/§6). The emphasis ordering is carried by the
    theme's two selection-fill colors, the same on every backend so a TUI list
    and a GUI list highlight the selected row with the same color:

    - focused, either: the accent selection fill (``selection_active_bg``),
      with the row's own text kept legible on it;
    - unfocused, either: the muted inactive fill (``selection_inactive_bg``),
      so a list whose focus moved away dims its selection like every other
      control dims its cue.

    Without the theme tokens in reach the highlight falls back to a reverse-video
    cue when focused and is dropped otherwise (better visible than lost). The
    ``vector`` argument is accepted for call-site compatibility but no longer
    changes the result — the highlight is a solid fill on every backend."""
    active = getattr(theme, "selection_active_bg", None) if theme is not None else None
    inactive = getattr(theme, "selection_inactive_bg", None) if theme is not None else None
    if active is None or inactive is None:
        if focused:
            return Style(base.fg, base.bg, base.attr | TextAttribute.REVERSE)
        return base
    if not focused:
        return Style(base.fg, inactive, base.attr)
    return Style(base.fg, active, base.attr)


#: Least opacity a list's selected-row fill keeps while the surfaces are
#: translucent over a background (``Backend.set_surface_opacity``). The selection
#: is a mark, not surface: at the surface opacity the scene shows through it as
#: much as through the rows around it, and on a scene in the selection's own hue
#: the selected row stopped standing out (XeFM's Sci-Fi and Cyber dialogs).
SELECTION_OPACITY = 0.95


def draw_list_row(
    ctx: DrawContext,
    y: float,
    clipped: str,
    text_w: int,
    style: Style,
    x: float = 0.0,
    fill_w: float | None = None,
    row_h: float = 1.0,
) -> None:
    """Draw one full-width row of a list-like widget (ListView, TreeView).

    A row background must span the whole pane width, but a proportional font (the
    GUI default) is narrower than its column count, so the text's own background
    would fall short of the right edge — the gap behind a selection highlight in
    the screenshots. A solid-fill background is therefore painted as a full-width
    rect first; a reverse-video highlight (a focused selection on a grid) instead
    covers the row by padding the text to the column count, since a terminal has
    no separate fill to stretch.

    ``clipped`` is the row text already truncated to the columns it may occupy.
    ``x`` is its origin in base units: a TreeView passes a fixed per-depth indent
    here (on a vector strip) so the indent is a layout distance, not a count of
    proportional spaces whose width drifts with the font. The reverse-video grid
    path keeps ``x`` at zero and carries any indent as leading spaces, so the
    inverse still covers the whole row.

    ``fill_w`` is the background width in base units, defaulting to ``text_w``.
    Callers pass the *fractional* pane extent (up to a scrollbar's left edge) so
    the fill reaches the real edge, not the whole-unit-truncated ``ctx.width`` —
    otherwise the sub-unit remainder shows as a gap before the scrollbar.

    ``row_h`` is the row pitch in base units (the caller sizes text rows to the
    font's line height); the selection fill spans it so the highlight covers the
    whole row rather than a single base unit.

    The fill keeps ``SELECTION_OPACITY`` under a translucent surface, so a
    background scene does not wash the selection into the rows around it.

    A non-selected row draws no fill of its own: its ``bg`` is ``None``, which
    ``DrawContext`` draws transparently over the pane's already-painted surface
    on a compositing backend (so a taller font's descender is not clipped by a
    redundant fill, and a fade does not double-blend it), and inherits the pane
    colour opaquely on a character grid. A row pitch sized to the font's line
    height keeps rows from overlapping in the first place."""
    if fill_w is None:
        fill_w = text_w
    if style.bg is not None and not (style.attr & TextAttribute.REVERSE):
        ctx.fill_rect(0, y, fill_w, row_h, Style(bg=style.bg), opacity=SELECTION_OPACITY)
        ctx.draw_text(x, y, clipped, style)
    else:
        text = clipped + " " * (text_w - display_width(clipped))
        ctx.draw_text(x, y, text, style)


class Widget:
    #: Whether this widget can take keyboard focus.
    focusable = False

    #: Whether this widget edits text and wants the platform text-input system
    #: (IME / dead keys / layout). When it holds focus the Panel calls
    #: ``backend.begin_text_input()``; otherwise the backend delivers plain
    #: command KEY events (so single-letter bindings work under any input
    #: source). Only ``TextEdit``/``ComboBox`` set this True.
    wants_text_input = False

    #: Whether this widget, while it is the focused leaf, receives Tab and
    #: Shift+Tab as ordinary keys instead of the Panel walking focus with them.
    #: Only ``TerminalView`` sets it (prototype, xefm#900).
    captures_tab = False

    #: "static" for a widget that handles events but whose own texts are only
    #: read: they are not told as things to press (puikit/_accessibility.py).
    _accessible_text: str | None = None

    def accessible(self) -> Accessible | None:
        """What this widget is and the state it is in, for the OS's
        accessibility (@preview; docs/accessibility.md). None, the default, has
        it described by what it draws.

        Asked after a frame was drawn, and only when the OS wants to know, so
        answer from the state the last ``draw`` left."""
        return None

    def draw(self, ctx: DrawContext) -> None:
        """Draw the widget into its assigned rectangle."""

    def handle_event(self, event: Event) -> bool:
        """Handle an event in widget-local coordinates.

        Return True if the event was consumed."""
        return False

    def measure(self, ctx: LayoutContext, axis: str, available: float) -> SizeRequest:
        """Intrinsic size along ``axis`` ("x" = width, "y" = height), used
        when the layout places this widget with ``size="content"`` (or a
        ``min="content"`` floor, or cross-axis ``align``). ``available`` is
        the resolved extent on the other axis, in base units.

        Widgets that measure themselves from a font do so here via
        ``ctx.measure_text``; widgets with a backend-fixed extent read it off
        ``ctx``. The default has no opinion, so the item just fills its slot."""
        return SizeRequest()
