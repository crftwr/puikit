"""A vertically scrolling container for a stack of widgets.

Children are stacked top to bottom, each with its own height; when the stack
is taller than the viewport the view scrolls and a scroll bar appears on the
right. A child height may be a base-unit count, ``"auto"`` (the child is asked
for its current ``view_height`` every frame, e.g. a widget that grows inline),
or ``"content"`` (the child's preferred height is measured against the backend,
so a single-line control is one cell on a grid and a little taller on pixel
backends).

Scrolling reuses the same fractional-offset model as ListView, so a backend
that delivers sub-unit scroll deltas scrolls smoothly. Focus traversal is the
shared one (puikit.focus): Tab / Shift+Tab step through the focusable children
and, when they run off either end, let focus escape to the next pane instead of
wrapping; the newly focused child is scrolled into view, so the page is fully
keyboard navigable.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..backend import DEFAULT_STYLE, Style
from ..event import Event, EventType
from ..focus import FocusContainer, focus_on_click
from ..panel import DrawContext
from ._input import MouseCapture
from .base import Widget


class ScrollView(FocusContainer, Widget):
    _accessible_text = "static"  # its own texts are only read
    # What scrolls past the top or bottom goes on into the margin around it,
    # and the scroll bar sits at its outer edge (DrawContext.bleed).
    bleeds = True
    focusable = True
    # A scrollable view is a focus stop even with no focusable child: arrow /
    # page keys scroll it, so the keyboard must be able to reach it.
    focus_stop_when_empty = True

    def __init__(
        self,
        items: Sequence[tuple[Any, int | str]],
        gap: int = 1,
        style: Style = DEFAULT_STYLE,
    ):
        # Each item is (widget, height); height is a base-unit count, "auto"
        # to read the widget's own view_height() each frame, or "content" to
        # measure the widget's preferred height (backend-aware: 1 cell on a grid,
        # a little taller on pixel backends). "content" is resolved against the
        # backend at draw time and cached for the (context-free) event path.
        self._items = [(widget, height) for widget, height in items]
        self.gap = gap
        self.style = style
        self.offset: float = 0.0
        self._view_h: float = 1.0
        self._content_h: dict[int, float] = {}
        self._focused: Any | None = next(
            (w for w, _ in self._items if getattr(w, "focusable", False)), None
        )
        # The child a press went to: the rest of that gesture keeps reaching it
        # even after the pointer (or the scrolling content) has moved it out from
        # under the pointer (see MouseCapture).
        self._capture: MouseCapture[Any] = MouseCapture()

    # --- focus ----------------------------------------------------------------

    def focus_children(self) -> list[Any]:
        return [w for w, _ in self._items if getattr(w, "focusable", False)]

    def _focus_moved(self) -> None:
        # Keep whichever child now holds focus visible (the traversal may have
        # landed on one scrolled out of the viewport).
        if self._focused is not None:
            self._ensure_visible(self._focused)

    # --- geometry -------------------------------------------------------------

    def _child_height(self, widget: Any, height: int | str) -> float:
        # "auto"/"content" may be fractional (a control a little taller than one
        # line on pixel backends), so the stack and hit-testing carry floats.
        if height == "auto":
            fn = getattr(widget, "view_height", None)
            return float(fn()) if fn is not None else 1.0
        if height == "content":
            # Resolved at draw against the real backend; cached for events.
            return self._content_h.get(id(widget), 1.0)
        return float(height)

    def _measure_content(self, ctx: DrawContext) -> None:
        """Resolve every ``"content"`` child's height against this backend (its
        LayoutContext carries the pixel-vs-grid rule), so the first frame already
        reserves the right room — no settling on the next event."""
        lc = None
        for widget, height in self._items:
            if height != "content":
                continue
            if lc is None:
                lc = ctx.layout_context()
            preferred = widget.measure(lc, "y", ctx.size_units[0]).preferred
            self._content_h[id(widget)] = preferred if preferred > 0 else 1.0

    def _entries(self) -> tuple[list[tuple[Any, float, float]], float]:
        """(widget, top, height) for each child plus the total content height,
        all in base units. Recomputed on demand so a child whose height changes
        (an opening DropDown) reflows immediately."""
        entries: list[tuple[Any, float, float]] = []
        y = 0.0
        for widget, height in self._items:
            h = self._child_height(widget, height)
            entries.append((widget, y, h))
            y += h + self.gap
        total = max(0.0, y - self.gap) if self._items else 0.0
        return entries, total

    def _clamp(self, total: float) -> None:
        self.offset = max(0.0, min(self.offset, max(0.0, total - self._view_h)))

    # --- drawing -------------------------------------------------------------

    def draw(self, ctx: DrawContext) -> None:
        # Use the exact (fractional) extent, not ctx.width/height: on pixel-layout
        # backends those are truncated to whole base units, which would snap the
        # content width to characters instead of tracking the pane pixel by pixel.
        width, self._view_h = ctx.size_units
        self._measure_content(ctx)
        entries, total = self._entries()
        show_bar = total > self._view_h + 1e-9
        _, above, bar_r, below = ctx.bleed
        content_w = width - (max(0.0, 1.0 - bar_r) if show_bar else 0)
        self._clamp(total)

        for widget, top, h in entries:
            y = top - self.offset
            if y >= self._view_h + below or y + h <= -above:
                continue  # fully outside the viewport and the margin around it
            hints = {"focused": widget is self._focused}
            ctx.draw_child(widget, 0, y, content_w, h, hints=hints)

        if show_bar:
            ratio = self._view_h / total if total > 0 else 1.0
            denom = total - self._view_h
            pos = self.offset / denom if denom > 0 else 0.0
            ctx.draw_scrollbar(
                width + bar_r - 1, -above, self._view_h + above + below,
                max(0.0, min(1.0, pos)), ratio, self.style
            )

    # --- events --------------------------------------------------------------

    def handle_event(self, event: Event) -> bool:
        if event.type is EventType.MOUSE_SCROLL:
            amount = event.hints.get("scroll_units")
            if amount is None:
                amount = float(event.scroll)
            self.offset -= amount
            self._clamp(self._entries()[1])
            return True
        if event.type in (
            EventType.MOUSE_DOWN, EventType.MOUSE_UP,
            EventType.MOUSE_CLICK, EventType.MOUSE_DRAG, EventType.CONTEXT_MENU,
        ):
            return self._handle_mouse(event)
        if event.type is EventType.KEY:
            return self._handle_key(event)
        # Any other event (e.g. IME composition) goes to the focused child.
        if self._focused is not None:
            return bool(self._focused.handle_event(event))
        return False

    def _handle_mouse(self, event: Event) -> bool:
        if event.x is None:
            return False
        content_y = event.y + self.offset
        entries = self._entries()[0]
        # The drag and release belong to the child the press began in, not to
        # whatever the pointer has since crossed.
        captured = self._capture.target(event)
        if captured is not None:
            for widget, top, h in entries:
                if widget is captured:
                    if event.type is EventType.MOUSE_CLICK and not (
                        top <= content_y < top + h
                    ):
                        # Released away from the child the press began in: a
                        # cancelled click, not a click on its neighbor.
                        return False
                    return bool(widget.handle_event(event.translated(0, self.offset - top)))
        for widget, top, h in entries:
            if top <= content_y < top + h:
                # Focus descends on the press so a click focuses the child
                # immediately, not on release.
                if event.type is EventType.MOUSE_DOWN:
                    focus_on_click(self, widget)
                    self._capture.press(widget)
                local = event.translated(0, self.offset - top)
                return bool(widget.handle_event(local))
        if event.type is EventType.MOUSE_DOWN:
            self._capture.press(None)  # pressed on a gap between children
        return False

    def _handle_key(self, event: Event) -> bool:
        # Tab traversal is driven top-down by the Panel (puikit.focus), so it
        # never reaches here. The focused child gets first refusal on the rest;
        # if it acts, keep it in view (a radio that moved, a dropdown that
        # opened taller). Otherwise the keys scroll the viewport.
        if self._focused is not None and self._focused.handle_event(event):
            self._ensure_visible(self._focused)
            return True
        return self._scroll_key(event.key)

    def _ensure_visible(self, widget: Any) -> None:
        entries, total = self._entries()
        for candidate, top, h in entries:
            if candidate is widget:
                if top < self.offset:
                    self.offset = top
                elif top + h > self.offset + self._view_h:
                    self.offset = top + h - self._view_h
                self._clamp(total)
                return

    def _scroll_key(self, key: str | None) -> bool:
        entries, total = self._entries()
        if key in ("up", "down"):
            self.offset += -1 if key == "up" else 1
        elif key in ("pageup", "pagedown"):
            page = max(1, int(self._view_h))
            self.offset += -page if key == "pageup" else page
        elif key == "home":
            self.offset = 0.0
        elif key == "end":
            self.offset = max(0.0, total - self._view_h)
        else:
            return False
        self._clamp(total)
        return True
