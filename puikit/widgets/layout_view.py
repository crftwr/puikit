"""A widget that hosts a declarative layout inside its own rectangle.

The same engine the Panel uses for the top-level layout (puikit.layout)
resolves the Split against this widget's DrawContext. Children therefore get
fractional base unit rects on pixel-layout backends and base unit-snapped rects on
TUI — exactly like a top-level layout, but nested within a page. Surface
roles and dividers work the same way; the capability decisions stay in the
DrawContext, so this widget never branches on the backend.
"""

from __future__ import annotations

from typing import Any

from ..event import Event, EventType, aimed_at_focus
from ..focus import FocusContainer, focus_on_click
from ..layout import SizeRequest
from ..panel import DrawContext, Rect, reach
from ._input import MouseCapture
from .base import Widget


def _widgets(layout: Any):
    """The widgets a layout places, those in its nested splits included."""
    for item in getattr(layout, "items", ()):
        if hasattr(item.content, "resolve"):
            yield from _widgets(item.content)
        else:
            yield item.content


class LayoutView(FocusContainer, Widget):
    _accessible_text = "static"  # its own texts are only read
    focusable = True
    # Passes the bleed it is given on to the children on its edges, and its own
    # margin to the children against it (see DrawContext.bleed).
    bleeds = True

    def __init__(
        self, layout: Any, margin_px: float = 0.0, margin_units: float = 0.0
    ):
        self.layout = layout
        # Inset the hosted layout from this widget's own rect, the same way
        # Panel.set_layout insets from the window frame: margin_px applies only
        # on pixel-layout backends, margin_units everywhere. The area behind
        # the margin is whatever filled this pane (its surface background), so
        # the inset reads as symmetric page padding without any edge bleed.
        self.margin_px = float(margin_px)
        self.margin_units = float(margin_units)
        # Resolved (widget, rect) pairs from the last draw, for event routing.
        self._placements: list[tuple[Any, Rect]] = []
        # Where each of them also takes clicks: its rect and the margin it
        # draws into, if it scrolls there (DrawContext.bleed).
        self._reach: list[tuple[Any, Rect]] = []
        self._focused: Any | None = None
        # The child a press went to: the rest of that gesture keeps reaching it
        # even once the pointer has left it (see MouseCapture).
        self._capture: MouseCapture[Any] = MouseCapture()

    def set_layout(self, layout: Any) -> None:
        """Replace the hosted layout. A widget that is in the new one too keeps
        the focus, and the drag that began in it (a page laid out again around
        its field, as Panel.set_layout keeps it); else (switching pages) focus
        is picked from the new tree on the next draw."""
        self.layout = layout
        self._placements = []
        self._reach = []
        widgets = list(_widgets(layout))
        # Kept here, not found again by the draw: a frame looks for a text field
        # with the focus before it draws, and finding none ends the IME's
        # composition.
        if not any(w is self._focused and getattr(w, "focusable", False) for w in widgets):
            self._focused = None
        if not any(w is self._capture._target for w in widgets):
            self._capture.release()

    def focus_children(self) -> list[Any]:
        # Resolved from the last draw; the hosted layout's focusable widgets in
        # placement order, so Tab descends from this host into the page's tree.
        return [w for w, _ in self._placements if getattr(w, "focusable", False)]

    def measure(self, ctx: Any, axis: str, available: float) -> SizeRequest:
        """Intrinsic size of the hosted layout plus this host's margins, so a
        LayoutView can be placed with ``size="content"`` (e.g. a button row
        inside a ScrollView sizes to the buttons' own height)."""
        fn = getattr(self.layout, "measure", None)
        if fn is None:
            return SizeRequest()
        mx, my = self._margins(ctx)
        pad = 2.0 * (mx if axis == "x" else my)
        req = fn(ctx, axis, max(0.0, available - pad))
        return SizeRequest(
            min=req.min + pad,
            preferred=req.preferred + pad,
            max=(req.max + pad if req.max is not None else None),
        )

    def _margins(self, lctx: Any) -> tuple[float, float]:
        if lctx.snap:
            m = float(round(self.margin_units))
            return (m, m)
        mx = my = self.margin_units
        if lctx.base_w > 0:
            mx = round(max(mx, self.margin_px / lctx.base_w) * lctx.base_w) / lctx.base_w
        if lctx.base_h > 0:
            my = round(max(my, self.margin_px / lctx.base_h) * lctx.base_h) / lctx.base_h
        return (mx, my)

    def draw(self, ctx: DrawContext) -> None:
        w, h = ctx.size_units
        lctx = ctx.layout_context()
        mx, my = self._margins(lctx)
        placements = self.layout.resolve(
            mx, my, max(0.0, w - 2 * mx), max(0.0, h - 2 * my), lctx
        )
        self._placements = [(widget, rect) for widget, rect, _ in placements]
        if self._focused is None:
            self._focused = next(
                (wdg for wdg, _ in self._placements if getattr(wdg, "focusable", False)),
                None,
            )
        # A child against an edge of the hosted area may draw into the margin
        # there (and past it, by what this view may itself draw past its rect).
        bl, bt, br, bb = ctx.bleed
        eps = 1e-6
        self._reach = []
        for widget, rect, hints in placements:
            child_hints = {**hints, "focused": widget is self._focused}
            edges = (mx + bl if rect.x <= mx + eps else 0.0,
                     my + bt if rect.y <= my + eps else 0.0,
                     mx + br if rect.x + rect.w >= w - mx - eps else 0.0,
                     my + bb if rect.y + rect.h >= h - my - eps else 0.0)
            drawn = ctx.draw_child(widget, rect.x, rect.y, rect.w, rect.h,
                                   hints=child_hints, bleed=edges)
            self._reach.append((widget, reach(rect, drawn)))
        for divider in lctx.dividers:
            ctx.draw_divider(divider)

    def handle_event(self, event: Event) -> bool:
        if event.type in (
            EventType.MOUSE_DOWN, EventType.MOUSE_UP,
            EventType.MOUSE_CLICK, EventType.MOUSE_DRAG, EventType.MOUSE_SCROLL,
            EventType.FILE_DROP, EventType.FILE_DRAG_OVER, EventType.CONTEXT_MENU,
        ) and not aimed_at_focus(event):
            # The drag and release belong to the child the press began in, not to
            # whatever the pointer has since crossed — the same capture rule the
            # Panel applies to its own slots.
            captured = self._capture.target(event)
            if captured is not None:
                for widget, rect in self._placements:
                    if widget is captured:
                        return self._deliver_captured(widget, rect, event)
            target = self._widget_at(event.x, event.y)
            if target is not None:
                widget, rect = target
                if event.type is EventType.MOUSE_DOWN:
                    focus_on_click(self, widget)
                    self._capture.press(widget)
                local = event.translated(-rect.x, -rect.y)
                return bool(widget.handle_event(local))
            if event.type is EventType.MOUSE_DOWN:
                self._capture.press(None)  # pressed on a margin / divider
            return False
        if self._focused is not None:
            return bool(self._focused.handle_event(event))
        return False

    def _widget_at(self, x, y) -> tuple[Any, Rect] | None:
        """The child under (x, y) and its rect: the one whose rect it is in,
        else one that scrolls into the margin where it is."""
        if x is None:
            return None
        for widget, rect in reversed(self._placements):
            if rect.contains(x, y):
                return widget, rect
        rects = dict((id(w), r) for w, r in self._placements)
        for widget, area in reversed(self._reach):
            if area.contains(x, y) and id(widget) in rects:
                return widget, rects[id(widget)]
        return None

    def _deliver_captured(self, widget: Any, rect: Rect, event: Event) -> bool:
        if event.type is EventType.MOUSE_CLICK and not (
            event.x is not None and rect.contains(event.x, event.y)
        ):
            # Released away from the child the press began in: a cancelled click,
            # not a click on whatever the pointer now happens to cover.
            return False
        return bool(widget.handle_event(event.translated(-rect.x, -rect.y)))
