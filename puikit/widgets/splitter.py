"""A two-pane splitter with a draggable divider.

The splitter hosts two child widgets and a handle between them; dragging the
handle re-apportions the space (a fraction of the first pane). It is the
interactive form of a layout divider — where ``divider="strong"`` declares a
*fixed* separation, the splitter lets the user move it — and the canonical
dual-pane resize a file manager needs.

The handle is a sharp hairline (a device pixel or two) on a vector backend and a
single grabbable cell on a character grid, where a sub-unit line can neither be
drawn nor hit. A wider invisible grab margin keeps the thin line easy to grab.
Drag is the interaction this widget exists to exercise: it
reads ``MOUSE_DRAG`` and updates the fraction, clamped so neither pane shrinks
below its minimum. Children keep their own focus and events — Tab descends into
them, clicks route to the pane under the pointer — so the splitter is a focus
container like ``Container``, not a leaf that swallows input.
"""

from __future__ import annotations

import math
from typing import Any

from ..backend import Style
from ..event import Event, EventType, aimed_at_focus
from ..focus import FocusContainer, focus_on_click
from ..panel import DrawContext, Rect, reach
from ..theme import DEFAULT_THEME
from ._input import MouseCapture
from .base import Widget
from .dragbar import DragBar

# Handle thickness. A character grid cannot draw or hit a sub-unit line, so the
# handle is a whole grabbable cell there; a vector backend draws a sharp hairline
# (a device pixel or two) instead. The _GRAB_* margins widen the invisible grab
# region on each side so the thin line stays easy to grab.
_HANDLE_UNITS = 1.0   # grid: one whole cell
_HANDLE_PX = 1.0      # vector: device pixels of visible line at rest
_HANDLE_HOVER_PX = 3.0  # vector: thicker accent line while hovered / dragging
#: How far (base units) a press on a grab band may wander and still be a click
#: on the child under it rather than a resize.
_BAND_CLICK_SLOP = 0.5

# Extra grab/hover margin on each side of the handle. On a grid the cell itself
# is the target, so a whole-unit margin keeps it easy to hit; on a vector backend
# the margin is a few device pixels — close to the visible line, not a full base
# unit (~8px) that would feel far too wide for a hairline.
_GRAB_UNITS = 1.0     # grid: one cell each side
_GRAB_PX = 2.0        # vector: device pixels each side (symmetric about the line)


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, v))


class Splitter(FocusContainer, Widget):
    focusable = True
    # Its panes on its edges may draw into the margin around it (DrawContext.bleed).
    bleeds = True

    def __init__(
        self,
        first: Any,
        second: Any,
        orientation: str = "horizontal",
        fraction: float = 0.5,
        min_first: float = 4.0,
        min_second: float = 4.0,
        flat: bool = False,
        grab_first: float = 0.0,
        grab_second: float = 0.0,
        keep: str | None = None,
    ):
        self.first = first
        self.second = second
        # "horizontal" -> panes side by side, a vertical handle between them;
        # "vertical"   -> panes stacked, a horizontal handle.
        self._horizontal = orientation in ("horizontal", "h")
        # flat: on a character grid, give the handle no footprint so the boundary
        # consumes no cell — the adjacent widgets abut and one of them (e.g. a
        # pane footer) reads as the divider. The drag still works through the
        # grab margin straddling the boundary. The vector hairline is unchanged.
        self._flat = flat
        # Grab/hover reach (base units) on the first / second side. When an
        # adjacent bar *is* the visible divider (a flat splitter with a pane
        # footer above it), pass that bar's thickness here so its whole height is
        # grabbable — not just the hairline at its edge. Declaring either side
        # replaces the symmetric default margin on *both*: the grab zone becomes
        # exactly the band(s) ``_brighten_bands`` lights up, so what reacts to the
        # pointer is what the pointer can grab, and a side left at 0.0 reaches no
        # further than the handle — its neighbor keeps the clicks on its own edge.
        # Leave both at 0.0 for the plain symmetric hairline margin.
        self._grab_first = grab_first
        self._grab_second = grab_second
        self.fraction = fraction
        # ``keep="first"`` (or ``"second"``): when the splitter is resized, that
        # pane keeps its length and the other takes the change, as a sidebar
        # does when its window is widened. The length is the one the fraction
        # gave at the first draw, then whatever a drag (or a new ``fraction``)
        # sets. None: both panes grow and shrink in proportion, as before.
        self.keep = keep
        self._kept: float | None = None           # the kept pane's length
        self._kept_fraction: float | None = None  # the fraction that length gave
        self.min_first = min_first
        self.min_second = min_second
        self._focused: Any | None = next(
            (c for c in (first, second) if self._is_focusable(c)), None
        )
        self._size: tuple[float, float] = (0.0, 0.0)
        self._first_rect = Rect(0, 0, 0, 0)
        self._second_rect = Rect(0, 0, 0, 0)
        self._handle_rect = Rect(0, 0, 0, 0)
        self._along = (0.0, 0.0)  # the divider's extent along its length, with the bleed
        # Where each pane also takes clicks: the margin it draws into, if any.
        self._first_reach = self._first_rect
        self._second_reach = self._second_rect
        self._handle = _HANDLE_UNITS  # thickness in base units; set per draw
        self._grab = _GRAB_UNITS      # grab margin in base units; set per draw
        self._snap = False            # whole-unit backend? set per draw
        # Shared drag/hover mechanics: offset-preserving drag (so grabbing a thick
        # ``grab_*`` band doesn't snap the boundary under the pointer), hover dwell,
        # and the neutral band brighten. See ``DragBar``.
        self._drag = DragBar()
        #: A press on a grab band that lies over a child (``grab_first`` /
        #: ``grab_second``): where it began, and whether the pointer has since
        #: moved far enough to be a resize. A band press that never moved is a
        #: click on that child.
        self._band_press: tuple[float, float] | None = None
        self._band_moved = False
        # Which pane a press went to: the rest of that gesture keeps reaching it
        # even once the pointer has crossed into the other pane or left the
        # splitter entirely (see MouseCapture). Stores "first"/"second" rather
        # than a rect, since the panes move as the fraction changes.
        self._capture: MouseCapture[str] = MouseCapture()

    @staticmethod
    def _is_focusable(child: Any) -> bool:
        return getattr(child, "focusable", False) or isinstance(child, FocusContainer)

    # --- geometry ------------------------------------------------------------

    def _first_extent(self, avail: float) -> float:
        """First-pane length (excluding the handle) for the current fraction,
        clamped so neither pane drops below its minimum. On a whole-unit backend
        the extent is snapped to a whole base unit: a fractional pane origin or
        height would make the child's rows round onto the same cell (every other
        row drawn doubled), so a character grid must keep boundaries integral."""
        extent = avail * self.fraction
        if self._snap:
            # Round half *up*, not Python's banker's round(): a drag derives the
            # fraction from the pointer cell as (pos - handle/2)/avail, so the
            # extent lands on a half-integer (pos - 0.5) for every integer cell.
            # round() would then snap successive cells to 4, 6, 6, 8 — stepping
            # by two and stalling; floor(x + 0.5) tracks the pointer one cell at
            # a time.
            extent = math.floor(extent + 0.5)
        hi = max(0.0, avail - self.min_second)
        return max(0.0, min(max(extent, self.min_first), hi))

    def _keep_length(self, avail: float) -> None:
        """Turn the kept pane's length into the fraction for ``avail``. A drag
        or a caller setting ``fraction`` changes the length kept."""
        if avail <= 0:
            return
        if self._kept is None or self.fraction != self._kept_fraction:
            share = self.fraction if self.keep == "first" else 1.0 - self.fraction
            self._kept = share * avail
        share = min(1.0, self._kept / avail)
        self.fraction = share if self.keep == "first" else 1.0 - share
        self._kept_fraction = self.fraction

    def _layout(self, wu: float, hu: float) -> tuple[Rect, Rect, Rect]:
        hw = self._handle
        if self._horizontal:
            avail = max(0.0, wu - hw)
            fw = self._first_extent(avail)
            first = Rect(0, 0, fw, hu)
            handle = Rect(fw, 0, hw, hu)
            second = Rect(fw + hw, 0, max(0.0, wu - fw - hw), hu)
        else:
            avail = max(0.0, hu - hw)
            fh = self._first_extent(avail)
            first = Rect(0, 0, wu, fh)
            handle = Rect(0, fh, wu, hw)
            second = Rect(0, fh + hw, wu, max(0.0, hu - fh - hw))
        return first, handle, second

    # --- drawing -------------------------------------------------------------

    def draw(self, ctx: DrawContext) -> None:
        self._size = ctx.size_units
        self._snap = not ctx.pixel_layout
        self._handle = self._handle_thickness(ctx)
        self._grab = self._grab_margin(ctx)
        wu, hu = ctx.size_units
        if self.keep in ("first", "second"):
            self._keep_length(max(0.0, (wu if self._horizontal else hu) - self._handle))
        first, handle, second = self._layout(wu, hu)
        self._first_rect, self._handle_rect, self._second_rect = first, handle, second
        # The divider runs on into the margin where the panes do, so it meets
        # the lines and edges around the splitter rather than stopping short.
        bl, bt, br, bb = ctx.bleed
        self._along = (-bt, hu + bb) if self._horizontal else (-bl, wu + br)
        handle = (Rect(handle.x, -bt, handle.w, hu + bt + bb) if self._horizontal
                  else Rect(-bl, handle.y, wu + bl + br, handle.h))
        self._first_reach = reach(first, ctx.draw_child(
            self.first, first.x, first.y, first.w, first.h,
            hints={"focused": self.first is self._focused},
        ))
        self._second_reach = reach(second, ctx.draw_child(
            self.second, second.x, second.y, second.w, second.h,
            hints={"focused": self.second is self._focused},
        ))
        hovered = self._is_hovered(ctx)
        # Resize affordance: a horizontal splitter (side-by-side panes, vertical
        # handle) drags left/right; a vertical one drags up/down. Requested
        # while hovering the grab zone or mid-drag (so the cursor holds even if
        # the pointer slips off the thin line). The cursor is immediate on hover
        # — only the *feedback* change dwells (see DragBar.hover_active). Issued
        # after the panes draw, so it wins over a child's cursor only inside the
        # grab zone.
        if hovered or self._drag.dragging:
            ctx.set_cursor("col-resize" if self._horizontal else "row-resize")
        active = self._drag.dragging or self._drag.hover_active(ctx, hovered)
        if self._has_band():
            # An adjacent bar reads as the divider: the active feedback is a
            # neutral brighten over that whole band, and the hairline stays at its
            # resting color (drawn active=False). Both overlay the panes.
            self._draw_handle(ctx, handle, active=False)
            self._brighten_bands(ctx, handle, active)
        else:
            # A plain splitter: the hairline itself thickens to accent when active.
            self._draw_handle(ctx, handle, active)

    def _has_band(self) -> bool:
        """True when an extended grab margin makes an adjacent bar the divider, so
        hover feedback is a band brighten rather than an accent hairline."""
        return self._grab_first > 0.0 or self._grab_second > 0.0

    def _brighten_bands(self, ctx: DrawContext, handle: Rect, active: bool) -> None:
        """Brighten the extended grab band(s) — the visible bar(s) the divider
        rides on — while active. Each ``grab_*`` is the bar's thickness (the host
        sets it so), so the wash covers exactly the bar and no more."""
        lo, hi = self._along
        if self._grab_first > 0.0:
            if self._horizontal:
                self._drag.draw_highlight(
                    ctx, handle.x - self._grab_first, lo, self._grab_first, hi - lo, active)
            else:
                self._drag.draw_highlight(
                    ctx, lo, handle.y - self._grab_first, hi - lo, self._grab_first, active)
        if self._grab_second > 0.0:
            if self._horizontal:
                self._drag.draw_highlight(
                    ctx, handle.x + handle.w, lo, self._grab_second, hi - lo, active)
            else:
                self._drag.draw_highlight(
                    ctx, lo, handle.y + handle.h, hi - lo, self._grab_second, active)

    def _handle_thickness(self, ctx: DrawContext) -> float:
        """Handle thickness in base units: a whole cell on a character grid (a
        sub-unit line can be neither drawn nor hit there), a sharp hairline of a
        few device pixels on a vector backend. A flat splitter draws no cell on
        the grid (zero footprint); the grab margin still makes it draggable."""
        if not ctx.vector_shapes:
            return 0.0 if self._flat else _HANDLE_UNITS
        px = ctx.base_size[0] if self._horizontal else ctx.base_size[1]
        return _HANDLE_PX / max(1, px)

    def _grab_margin(self, ctx: DrawContext) -> float:
        """Grab/hover margin per side in base units: a whole cell on a grid, a few
        device pixels on a vector backend (so the hit zone hugs the hairline)."""
        if not ctx.vector_shapes:
            return _GRAB_UNITS
        px = ctx.base_size[0] if self._horizontal else ctx.base_size[1]
        return _GRAB_PX / max(1, px)

    def _is_hovered(self, ctx: DrawContext) -> bool:
        """True when the pointer is within the handle's grab zone, so the divider
        can light up before the drag — the same zone a press grabs (see
        _near_handle), asked as a sub-rect so only the pointer crossing it
        redraws, not every move over the panes the splitter holds."""
        h = self._handle_rect
        if self._has_band():
            g1, g2 = self._grab_first, self._grab_second
        else:
            g1 = g2 = self._grab
        lo, hi = self._along
        if self._horizontal:
            return ctx.pointer_in(h.x - g1, lo, h.w + g1 + g2, hi - lo)
        return ctx.pointer_in(lo, h.y - g1, hi - lo, h.h + g1 + g2)

    def _draw_handle(self, ctx: DrawContext, handle: Rect, active: bool) -> None:
        # The divider line is the whole affordance (no grip mark). At rest it is a
        # hairline in the border color; when active (dragging, or hover held past
        # the dwell delay) it thickens into an accent line so it reads as
        # draggable. The thicker line is *centered* on the thin handle and
        # overlays the panes, so the layout footprint — and the pane positions —
        # never shift on hover. On a grid the thickness stays one cell (sub-cell
        # lines do not exist); only the color changes.
        theme = ctx.theme or DEFAULT_THEME
        color = theme.accent if active else theme.control_border
        if ctx.vector_shapes and active:
            px = ctx.base_size[0] if self._horizontal else ctx.base_size[1]
            thick = _HANDLE_HOVER_PX / max(1, px)
        else:
            thick = handle.w if self._horizontal else handle.h
        if self._horizontal:
            cx = handle.x + handle.w / 2
            ctx.fill_rect(cx - thick / 2, handle.y, thick, handle.h, Style(bg=color))
        else:
            cy = handle.y + handle.h / 2
            ctx.fill_rect(handle.x, cy - thick / 2, handle.w, thick, Style(bg=color))

    # --- focus ---------------------------------------------------------------

    def focus(self, widget: Any) -> None:
        self._focused = widget

    def focus_children(self) -> list[Any]:
        return [c for c in (self.first, self.second) if self._is_focusable(c)]

    # --- events --------------------------------------------------------------

    def handle_event(self, event: Event) -> bool:
        if event.type in (
            EventType.MOUSE_DOWN, EventType.MOUSE_UP,
            EventType.MOUSE_CLICK, EventType.MOUSE_DRAG, EventType.MOUSE_SCROLL,
            EventType.FILE_DROP, EventType.FILE_DRAG_OVER, EventType.CONTEXT_MENU,
        ) and not aimed_at_focus(event):
            return self._handle_mouse(event)
        # Key events go to the focused child (Tab traversal is the Panel's job).
        if self._focused is not None:
            return bool(self._focused.handle_event(event))
        return False

    def _handle_mouse(self, event: Event) -> bool:
        x, y = event.x, event.y
        on_handle = self._near_handle(x, y)
        # A drag grabs the handle only if it began on it: once a gesture is
        # captured by a pane (a text selection under way), sweeping across the
        # grab margin must not hijack it into moving the divider.
        if event.type is EventType.MOUSE_DRAG and (
            self._drag.dragging
            or (on_handle and self._capture.target(event) is None)
        ):
            if not self._drag.dragging:
                self._begin_drag(x, y)
            if self._band_press is not None and x is not None and (
                    abs(x - self._band_press[0]) + abs(y - self._band_press[1])
                    >= _BAND_CLICK_SLOP):
                self._band_moved = True
            self._drag_to(x, y)
            return True
        if event.type is EventType.MOUSE_CLICK and self._band_moved:
            # The press on the band became a resize: its release is no click.
            self._band_press = None
            self._band_moved = False
            return True
        if event.type is EventType.MOUSE_DOWN:
            self._band_press = None
            self._band_moved = False
            if on_handle:
                self._begin_drag(x, y)
                self._drag_to(x, y)
                # A grab band lies over a child (a footer that reads as the
                # divider): the press is that child's too, so the containers
                # inside it see where this gesture began — without it, a
                # container still holding an earlier press elsewhere sends the
                # release and the click there — and a press that never moves is
                # a click on the child.
                for name, child, rect in (
                    ("first", self.first, self._first_rect),
                    ("second", self.second, self._second_rect),
                ):
                    if x is not None and rect.contains(x, y):
                        self._band_press = (x, y)
                        self._capture.press(name)
                        child.handle_event(event.translated(-rect.x, -rect.y))
                        break
                else:
                    self._capture.press(None)
                return True
            self._drag.end()  # a press elsewhere ends any drag
        if event.type is EventType.MOUSE_UP:
            self._drag.end()
        # A drag or release continues the gesture in the pane it began in — a
        # selection dragged out of the log into the pane above it must keep
        # reaching the log, not start acting on its neighbor.
        captured = self._capture.target(event)
        if captured is not None:
            child, rect = (
                (self.first, self._first_rect) if captured == "first"
                else (self.second, self._second_rect)
            )
            if event.type is EventType.MOUSE_CLICK and not (
                x is not None and rect.contains(x, y)
            ):
                # Released away from the pane the press began in: a cancelled
                # click, not a click on the other pane.
                return False
            return bool(child.handle_event(event.translated(-rect.x, -rect.y)))
        panes = (("first", self.first, self._first_rect, self._first_reach),
                 ("second", self.second, self._second_rect, self._second_reach))
        # In a pane's rect, else in the margin it draws into.
        for name, child, rect, area in (*((n, c, r, r) for n, c, r, _ in panes), *panes):
            if x is not None and area.contains(x, y):
                if event.type is EventType.MOUSE_DOWN:
                    focus_on_click(self, child)
                    self._capture.press(name)
                local = event.translated(-rect.x, -rect.y)
                return bool(child.handle_event(local))
        if event.type is EventType.MOUSE_DOWN:
            self._capture.press(None)  # pressed on the handle / grab margin
        return False

    def _near_handle(self, x: float | None, y: float | None) -> bool:
        # A grab margin on each side of the handle so it is easy to grab even
        # where the visible line is a hairline (vector) or a single cell. With no
        # band the margin is the symmetric default; a ``grab_*`` band names the
        # adjacent bar that reads as the divider, and then the zone is exactly the
        # declared band(s) — a side left at 0.0 keeps none of the default reach,
        # so the widget there is not robbed of its edge.
        #
        # The zone is half-open at its trailing edge, like ``Rect.contains``: a
        # character grid reports the *index* of the cell the pointer is in, so an
        # inclusive bound would hand the zone one whole cell more than the margin
        # asks for.
        if x is None or y is None:
            return False
        h = self._handle_rect
        if self._has_band():
            g1, g2 = self._grab_first, self._grab_second
        else:
            g1 = g2 = self._grab
        if self._horizontal:
            return h.x - g1 <= x < h.x + h.w + g2
        return h.y - g1 <= y < h.y + h.h + g2

    def _begin_drag(self, x: float | None, y: float | None) -> None:
        """Arm the drag, handing the DragBar the pointer and the current divider
        position so it preserves the grab offset (no jump when a thick band is
        grabbed off the boundary). ``divider`` is the inverse of ``_drag_to``'s
        map, so the fraction is unchanged on grab."""
        wu, hu = self._size
        hw = self._handle
        if self._horizontal:
            avail = max(1e-6, wu - hw)
            pos = x
        else:
            avail = max(1e-6, hu - hw)
            pos = y
        self._drag.begin(pos, self.fraction * avail + hw / 2)

    def _drag_to(self, x: float | None, y: float | None) -> None:
        wu, hu = self._size
        hw = self._handle
        if self._horizontal and x is not None:
            avail = max(1e-6, wu - hw)
            pos = self._drag.position_for(x)
            self.fraction = _clamp01((pos - hw / 2) / avail)
        elif not self._horizontal and y is not None:
            avail = max(1e-6, hu - hw)
            pos = self._drag.position_for(y)
            self.fraction = _clamp01((pos - hw / 2) / avail)
