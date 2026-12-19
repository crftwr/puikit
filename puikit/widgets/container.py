"""A widget that holds child widgets: the building block of widget trees.

Children draw through DrawContext.draw_child, which clips them to the
container (and every ancestor) and gives them their own animation group, so
a transition on the container cascades to all descendants. Events are
routed locally with the same rules the Panel uses: mouse events by hit
test, key events to the focused child.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..event import Event, EventType, aimed_at_focus
from ..focus import FocusContainer, focus_on_click
from ..panel import DrawContext, Rect
from ._input import MouseCapture
from .base import Widget


@dataclass
class _ChildSlot:
    widget: Any
    rect: Rect  # container-local base units
    hints: dict[str, Any] = field(default_factory=dict)


class Container(FocusContainer, Widget):
    _accessible_text = "static"  # its own texts are only read
    focusable = True

    def __init__(self):
        self._children: list[_ChildSlot] = []
        self._focused: Any | None = None
        # Container extent (base units) from the last draw; lets stretched slots
        # be hit-tested at the size they were actually drawn.
        self._size: tuple[float, float] = (0.0, 0.0)
        # The slot a press went to: the rest of that gesture keeps reaching it
        # even once the pointer has left it (see MouseCapture).
        self._capture: MouseCapture[_ChildSlot] = MouseCapture()

    # --- tree management -------------------------------------------------------

    def add(
        self, widget: Any, x: float, y: float, w: float, h: float,
        hints: dict[str, Any] | None = None,
    ) -> None:
        """Place a child at fixed base-unit coordinates. With hints={"stretch":
        True} the child instead fills the container from (x, y) to the far
        edge at draw time, so it tracks the container's own resizing (w/h are
        then ignored)."""
        self._children.append(_ChildSlot(widget, Rect(x, y, w, h), hints or {}))
        if self._focused is None and getattr(widget, "focusable", False):
            self._focused = widget

    def remove(self, widget: Any) -> None:
        self._children = [s for s in self._children if s.widget is not widget]
        if self._focused is widget:
            self._focused = None
        self._capture.release()

    def clear(self) -> None:
        self._children.clear()
        self._focused = None
        self._capture.release()

    def focus(self, widget: Any) -> None:
        self._focused = widget

    def focus_children(self) -> list[Any]:
        return [s.widget for s in self._children if getattr(s.widget, "focusable", False)]

    # --- drawing -----------------------------------------------------------------

    def _slot_rect(self, slot: _ChildSlot) -> Rect:
        if slot.hints.get("stretch"):
            cw, ch = self._size
            return Rect(slot.rect.x, slot.rect.y, cw - slot.rect.x, ch - slot.rect.y)
        return slot.rect

    def draw(self, ctx: DrawContext) -> None:
        self._size = ctx.size_units
        for slot in self._children:
            r = self._slot_rect(slot)
            # Tell draw_child which child is focused, so the focus cue only
            # lights up when this container itself is focused.
            hints = {**slot.hints, "focused": slot.widget is self._focused}
            ctx.draw_child(slot.widget, r.x, r.y, r.w, r.h, hints=hints)

    # --- events --------------------------------------------------------------------

    def handle_event(self, event: Event) -> bool:
        if event.type in (
            EventType.MOUSE_DOWN, EventType.MOUSE_UP,
            EventType.MOUSE_CLICK, EventType.MOUSE_DRAG, EventType.MOUSE_SCROLL,
            EventType.CONTEXT_MENU,
        ) and not aimed_at_focus(event):
            # The drag and release belong to the child the press began in, not to
            # whatever the pointer has since crossed — the same capture rule the
            # Panel applies to its own slots.
            captured = self._capture.target(event)
            if captured is not None and any(s is captured for s in self._children):
                return self._deliver_captured(captured, event)
            for slot in reversed(self._children):
                rect = self._slot_rect(slot)
                if event.x is not None and rect.contains(event.x, event.y):
                    # Focus descends on the press, so a click moves focus into
                    # the child immediately, not on release.
                    if event.type is EventType.MOUSE_DOWN:
                        focus_on_click(self, slot.widget)
                        self._capture.press(slot)
                    local = event.translated(-rect.x, -rect.y)
                    return bool(slot.widget.handle_event(local))
            if event.type is EventType.MOUSE_DOWN:
                self._capture.press(None)  # pressed on bare container space
            return False
        if self._focused is not None:
            for slot in self._children:
                if slot.widget is self._focused:
                    return bool(slot.widget.handle_event(event))
        return False

    def _deliver_captured(self, slot: _ChildSlot, event: Event) -> bool:
        rect = self._slot_rect(slot)
        if event.type is EventType.MOUSE_CLICK and not (
            event.x is not None and rect.contains(event.x, event.y)
        ):
            # Released away from the child the press began in: a cancelled click,
            # not a click on whatever the pointer now happens to cover.
            return False
        return bool(slot.widget.handle_event(event.translated(-rect.x, -rect.y)))
