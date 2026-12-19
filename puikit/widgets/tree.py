"""A scrollable hierarchical tree of expandable nodes.

A ``TreeNode`` carries a label, optional children, and its expanded state. The
``TreeView`` flattens the currently-visible nodes (respecting each node's
``expanded`` flag), draws them indented by depth with an expander marker, and
behaves like ``ListView`` otherwise: a selection highlight, a scroll bar when
the rows overflow, and full keyboard navigation. Right/left expand and collapse
(or move into a child / out to the parent); enter activates a leaf or toggles a
branch; clicking the expander toggles a branch, clicking a row selects it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .._accessibility import TREE, Accessible, AccessiblePart
from ..backend import DEFAULT_STYLE, Style
from ..event import Event, EventType
from ..panel import DrawContext, Rect
from ..text import truncate_to_width
from ._input import is_activate
from .base import Widget, draw_list_row, selected_row_style

_INDENT = 2  # columns per depth level
_EXPANDED = "▾ "
_COLLAPSED = "▸ "
_LEAF = "  "
# GUI/vector disclosure chevron: reserved slot width + gap before the label, in
# base units. The chevron fills the slot; the gap gives the label breathing room.
# (The grid path keeps the ▸/▾ glyph inline instead of reserving this.)
_MARK_W = 1.1
_MARK_GAP = 0.4


@dataclass
class TreeNode:
    """One node in a tree: a label, optional children, an expanded flag, and an
    opaque ``data`` payload the app can attach (e.g. a file path)."""

    label: str
    children: list["TreeNode"] = field(default_factory=list)
    expanded: bool = False
    data: Any = None

    @property
    def is_leaf(self) -> bool:
        return not self.children


class TreeView(Widget):
    focusable = True

    def __init__(
        self,
        roots: Sequence[TreeNode],
        on_select: Callable[[TreeNode], None] | None = None,
        on_activate: Callable[[TreeNode], None] | None = None,
        style: Style = DEFAULT_STYLE,
    ):
        self.roots = list(roots)
        self.on_select = on_select      # selection moved
        self.on_activate = on_activate  # enter / double-purpose activate
        self.style = style
        self.selected = 0
        # First visible position in base units; the row pitch is one line
        # (row_h, a taller fraction than 1.0 for a proportional font), set from
        # the row font in draw().
        self.offset: float = 0.0
        self._row_h: float = 1.0
        self._viewport_h = 1
        self._view_h = 1.0

    # --- flattening -----------------------------------------------------------

    def _visible(self) -> list[tuple[TreeNode, int]]:
        """(node, depth) for every currently-visible node, in display order."""
        out: list[tuple[TreeNode, int]] = []

        def walk(nodes: list[TreeNode], depth: int) -> None:
            for node in nodes:
                out.append((node, depth))
                if node.expanded and node.children:
                    walk(node.children, depth + 1)

        walk(self.roots, 0)
        return out

    # --- drawing -------------------------------------------------------------

    def draw(self, ctx: DrawContext) -> None:
        view_h = ctx.size_units[1]
        self._view_h = view_h
        # Row pitch is one line of the row font (one base unit on a grid, a
        # taller fraction for a proportional font) so descenders are not clipped
        # and rows are not packed too tightly.
        row_h = self._row_h = ctx.line_height(self.style)
        self._viewport_h = max(1, int(view_h / row_h))
        rows = self._visible()
        if rows:
            self.selected = max(0, min(self.selected, len(rows) - 1))
        else:
            self.selected = 0
        self._clamp_offset(len(rows), view_h)

        content_h = len(rows) * row_h
        show_bar = content_h > view_h
        text_w = ctx.width - (1 if show_bar else 0)
        # Exact (fractional) extent so a row background reaches the real pane edge
        # — up to the scrollbar's left edge — instead of the whole-unit-truncated
        # ctx.width, which would leave a sub-unit gap before the bar.
        fill_w = ctx.size_units[0] - (1 if show_bar else 0)
        # A pointing hand over a row (within the content, not the scrollbar
        # column), matching the click hit-test. One intent; resolved per backend.
        pointer = ctx.pointer
        if pointer is not None and rows:
            sx, sy, _sw, _sh = ctx.screen_rect
            lx, ly = pointer[0] - sx, pointer[1] - sy
            row_index = int((self.offset + ly) / row_h)
            if 0 <= lx < fill_w and 0 <= ly < view_h and 0 <= row_index < len(rows):
                ctx.set_cursor("pointer")
        theme = ctx.theme
        # Clip by the row font's real width so a proportional GUI font fits at
        # the edge, not by column count; on a grid backend measure_text returns
        # the column width, so the monospace result is unchanged.
        measure = lambda t: ctx.measure_text(t, self.style)
        index = int(self.offset / row_h)
        while index < len(rows):
            top = index * row_h - self.offset
            if top >= view_h:
                break
            if index >= 0 and top + row_h > 0:
                node, depth = rows[index]
                marker = _LEAF if node.is_leaf else (_EXPANDED if node.expanded else _COLLAPSED)
                indent = depth * _INDENT
                # Vector: indent is a fixed base-unit origin (a layout distance),
                # so it no longer drifts with the proportional font's space width
                # and lines up with the base-unit expander hit region (_hit_node).
                # Grid: carry the indent as leading spaces from x=0 so a focused
                # row's reverse-video highlight still covers the indent cells.
                if ctx.vector_shapes:
                    # The label sits after a reserved chevron slot + gap; a
                    # branch's disclosure mark is stroked as a vector chevron in
                    # that slot below, so leaf/branch labels align on one fixed
                    # origin and the mark reads as UI chrome.
                    content, text_x = node.label, indent + _MARK_W + _MARK_GAP
                else:
                    content, text_x = " " * indent + marker + node.label, 0
                clipped = truncate_to_width(
                    content, max(1, text_w - int(text_x)), measure=measure
                )
                style = self.style
                if index == self.selected:
                    style = selected_row_style(
                        style, theme, ctx.focused, ctx.vector_shapes
                    )
                draw_list_row(ctx, top, clipped, text_w, style, text_x, fill_w, row_h=row_h)
                if ctx.vector_shapes and not node.is_leaf:
                    # A crisp › / ⌄ filling the marker slot, in the row's text
                    # color (matching the ▸/▾ glyph it replaces on the grid).
                    fg = style.fg or (theme.text if theme is not None else None)
                    ctx.draw_chevron(
                        indent, top, _MARK_W, row_h,
                        expanded=node.expanded, style=Style(fg=fg),
                    )
            index += 1

        if show_bar:
            ratio = view_h / content_h
            denom = content_h - view_h
            pos = self.offset / denom if denom > 0 else 0.0
            # Fractional width keeps the bar flush to the right edge at pixel
            # granularity; ctx.width is truncated to whole base units.
            ctx.draw_scrollbar(
                ctx.size_units[0] - 1, 0, view_h, max(0.0, min(1.0, pos)), ratio, self.style
            )

    def _clamp_offset(self, count: int, viewport_h: float) -> None:
        self.offset = max(0.0, min(self.offset, max(0.0, count * self._row_h - viewport_h)))

    def _ensure_visible(self) -> None:
        top = self.selected * self._row_h
        if top < self.offset:
            self.offset = top
        elif top + self._row_h > self.offset + self._view_h:
            self.offset = top + self._row_h - self._view_h

    # --- events --------------------------------------------------------------

    def accessible(self) -> Accessible:
        rows = self._visible()
        first = int(self.offset / self._row_h)
        last = min(len(rows), int((self.offset + self._view_h) / self._row_h) + 1)
        parts = []
        for i in range(max(0, first), last):
            node, _depth = rows[i]
            parts.append(AccessiblePart(
                Rect(0.0, i * self._row_h - self.offset, float("inf"), self._row_h),
                label=node.label, selected=i == self.selected, current=i == self.selected,
                value=None if node.is_leaf else "expanded" if node.expanded else "collapsed",
                key=(id(node), node.label),
            ))
        return Accessible(TREE, parts=parts)

    def handle_event(self, event: Event) -> bool:
        if event.type is EventType.KEY:
            # Enter or space activates the selected node (toggle a branch, fire
            # a leaf) — the same "activate" every other control honors.
            if is_activate(event):
                rows = self._visible()
                if rows:
                    self._activate(rows[self.selected][0])
                    return True
                return False
            return self._handle_key(event.key)
        if event.type is EventType.MOUSE_CLICK:
            return self._handle_click(event)
        if event.type is EventType.MOUSE_SCROLL:
            amount = event.hints.get("scroll_units")
            if amount is None:
                amount = float(event.scroll)
            self.offset -= amount
            self._clamp_offset(len(self._visible()), self._view_h)
            return True
        return False

    def _handle_key(self, key: str | None) -> bool:
        rows = self._visible()
        if not rows:
            return False
        before = self.selected
        node, _depth = rows[self.selected]
        if key == "up":
            self.selected -= 1
        elif key == "down":
            self.selected += 1
        elif key == "pageup":
            self.selected -= self._viewport_h
        elif key == "pagedown":
            self.selected += self._viewport_h
        elif key == "home":
            self.selected = 0
        elif key == "end":
            self.selected = len(rows) - 1
        elif key == "right":
            if not node.is_leaf and not node.expanded:
                node.expanded = True
            elif not node.is_leaf and node.expanded:
                self.selected += 1  # step into the first child
            self._finish_move(before)
            return True
        elif key == "left":
            if not node.is_leaf and node.expanded:
                node.expanded = False
            else:
                self._select_parent(rows)
            self._finish_move(before)
            return True
        else:
            return False
        self._finish_move(before)
        return True

    def _select_parent(self, rows: list[tuple[TreeNode, int]]) -> None:
        _node, depth = rows[self.selected]
        for i in range(self.selected - 1, -1, -1):
            if rows[i][1] < depth:
                self.selected = i
                return

    def _finish_move(self, before: int) -> None:
        rows = self._visible()
        self.selected = max(0, min(self.selected, max(0, len(rows) - 1)))
        self._ensure_visible()
        self._clamp_offset(len(rows), self._view_h)
        if self.selected != before and self.on_select is not None and rows:
            self.on_select(rows[self.selected][0])

    def _handle_click(self, event: Event) -> bool:
        rows = self._visible()
        index = int((self.offset + (event.y or 0)) / self._row_h)
        if not (0 <= index < len(rows)):
            return False
        before = self.selected
        node, depth = rows[index]
        self.selected = index
        # A click on the expander marker column toggles a branch.
        marker_col = depth * _INDENT
        if not node.is_leaf and event.x is not None and marker_col <= event.x < marker_col + _INDENT:
            node.expanded = not node.expanded
        self._finish_move(before)
        return True

    def _activate(self, node: TreeNode) -> None:
        if not node.is_leaf:
            node.expanded = not node.expanded
            self._clamp_offset(len(self._visible()), self._view_h)
        if self.on_activate is not None:
            self.on_activate(node)
