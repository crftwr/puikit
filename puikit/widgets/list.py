"""A scrollable, selectable list.

By default each item is a string drawn as one row (the fast path). Pass a
``row_factory`` to make each row an arbitrary **widget** instead — an icon
beside a label, a checkbox, a composed Container, anything — so a list is not
limited to text. The factory turns one item into one Widget; the list owns
scrolling, selection, and the selection highlight, and routes mouse/activation
events into the row's widget (a checkbox in a row toggles on click). One
implementation runs on every backend: the row widgets declare intent and the
Panel layer resolves it, exactly as for top-level widgets.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from .._accessibility import LIST, Accessible, AccessiblePart
from ..backend import DEFAULT_STYLE, Style, TextAttribute
from ..event import Event, EventType
from ..panel import DrawContext, Rect
from ..text import elide, truncate_to_width
from ..color import _mix_rgb
from ._input import is_activate
from .base import SELECTION_OPACITY, Widget, draw_list_row, selected_row_style, tap_pitch


_NO_IDENTITY = object()  # set_items(key=): nothing was selected

class ListView(Widget):
    focusable = True
    # Rows that scroll past the top or bottom go on into the margin around the
    # list, and the scroll bar sits at its outer edge (DrawContext.bleed).
    bleeds = True

    def __init__(
        self,
        items: Sequence[Any],
        style: Style = DEFAULT_STYLE,
        on_select: Callable[[int, Any], None] | None = None,
        on_change: Callable[[int, Any], None] | None = None,
        row_factory: Callable[[Any], Widget] | None = None,
        row_height: float = 1,
        ellipsis: str = "",
        elide_where: str = "end",
        allow_no_selection: bool = False,
        hover: bool = True,
        fill_bleed: bool = False,
    ):
        # When row_factory is None, items are strings drawn one per row. With a
        # row_factory, items may be any value; row_factory(item) -> Widget gives
        # the row its appearance, and each row is row_height base units tall.
        self.items = list(items)
        # Text-row abbreviation. Default (empty ellipsis) is a pure end clip, as
        # before. Set ``ellipsis`` (e.g. "…") to mark elided content, and
        # ``elide_where`` ("end"/"start"/"middle") to choose which part to keep —
        # "middle" is ideal for paths/filenames, whose tail carries the meaning.
        self._ellipsis = ellipsis
        self._elide_where = elide_where
        self.style = style
        # Opt-in "nothing is selected" (``selected == -1``): a two-pane picker
        # whose text field owns the focus wants the list to show no highlight
        # at all, not the muted unfocused one. Off by default, so the clamp
        # every existing caller relies on is untouched.
        self.allow_no_selection = allow_no_selection
        self._selected = -1 if allow_no_selection else 0
        # backing store; the `selected` property scrolls
        # First visible item, measured in base units (== rows when each row is
        # one unit tall). Whole on whole-unit backends; fractional on backends
        # whose scroll events carry sub-unit deltas, which yields pixel-granular
        # scrolling.
        self.offset: float = 0
        self.on_select = on_select  # enter or mouse click
        self.on_change = on_change  # whenever the selection moves
        self.row_factory = row_factory
        # Row pitch in base units, set in draw() where the backend is known.
        # Text rows are one *line* tall (re-measured from the row font, since a
        # proportional GUI font's line box exceeds one base unit — a fixed 1.0
        # would clip descenders and pack rows too tightly). Widget rows are
        # sized to the row widget's own measured height (so a composed row with
        # proportional-font children reserves the room they need), floored at
        # ``row_height`` for a caller that wants taller rows. Seed at the floor
        # for any event that fires before the first draw.
        self._row_h_floor: float = float(row_height)
        self._measured_row_h: float | None = None  # widget-row height, measured lazily
        self._row_h: float = float(row_height) if row_factory is not None else 1.0
        self._line_h: float = 1.0  # a text row's line, centred in a taller (touch) row
        # Lazily built row widgets, parallel to items; only used with a factory.
        self._rows: list[Widget | None] = [None] * len(self.items)
        self._viewport_h = 1     # whole visible rows, used by paging keys
        self._view_h = 1.0       # exact viewport height in base units
        self._bleed_tb = (0.0, 0.0)  # margin above and below the rows draw into
        # The row under the pointer is tinted (theme.hover_bg), unless it is
        # the selected one, so a click's target shows before the click.
        self.hover = hover
        # True: a selected or hovered row's fill runs on into the margin on the
        # list's sides (DrawContext.bleed), edge to edge of the pane, while its
        # content stays where the margin puts it - the margin is then the room
        # inside the row. False: the fill spans the list's own rect, as before.
        self.fill_bleed = fill_bleed
        self._fill_sides = (0.0, 0.0)  # how far a row's fill runs past it, left and right
        self._hover = -1  # the row under the pointer at the last draw, or -1

    # --- selection -------------------------------------------------------------

    @property
    def selected(self) -> int:
        """Index of the selected row.

        Assigning clamps into range and scrolls the selection into view, the
        same as the widget's own key handling does — so a host that moves the
        selection programmatically (a chooser routing keys through its own
        text field, a filter re-pointing at the best match) never leaves the
        highlight off-screen (keyhac#27). Assigning the *current* value is a
        no-op that never touches the viewport: a redraw that re-asserts the
        selection must not yank back a viewport the user has deliberately
        wheel-scrolled away.

        ``-1`` means *nothing selected*, and is only accepted with
        ``allow_no_selection``; otherwise it clamps to 0 like any other
        out-of-range index.
        """
        return self._selected

    @selected.setter
    def selected(self, index: int) -> None:
        index = int(index)
        if self.allow_no_selection and index < 0:
            index = -1                      # nothing selected, drawn unhighlighted
        elif self.items:
            index = max(0, min(index, len(self.items) - 1))
        else:
            index = -1 if self.allow_no_selection else 0
        if index == self._selected:
            return
        self._selected = index
        if index >= 0:
            self._ensure_selected_visible()

    # --- item management -----------------------------------------------------

    def set_items(self, items: Sequence[Any], *,
                  key: Callable[[Any], Any] | None = None) -> None:
        """Replace the items, discarding cached row widgets so the factory
        rebuilds them. Use this instead of mutating ``items`` in place when a
        row_factory is set, so the cached widgets stay in sync.

        By default this is a new list to look at: the selection is clamped by
        index and the view goes back to the top.

        ``key`` is for the *same* list fetched again (a monitor, a process
        list, a log tail): called on an item, it returns that item's identity.
        The selection then follows the identity of the previously selected
        item to wherever it now sits, and the scroll offset is kept, so a
        refresh neither moves the cursor to a different item nor scrolls the
        view. When the selected item is gone, the selection is clamped by
        index as in the default, and the offset is still kept."""
        old_items = self.items
        previous = self.selected
        identity = _NO_IDENTITY
        if key is not None and 0 <= previous < len(old_items):
            identity = key(old_items[previous])
        self.items = list(items)
        self._rows = [None] * len(self.items)
        self._measured_row_h = None  # re-measure the (possibly new) row widget
        if key is not None:
            # Keep the offset; draw clamps it to the new length. Write the
            # selection directly: the setter would scroll it into view.
            index = previous
            if identity is not _NO_IDENTITY:
                for i, item in enumerate(self.items):
                    if key(item) == identity:
                        index = i
                        break
            if index < 0:
                pass
            elif self.items:
                index = max(0, min(index, len(self.items) - 1))
            else:
                index = -1 if self.allow_no_selection else 0
            self._selected = index
            return
        if self.selected < 0:
            pass                     # nothing was selected; nothing becomes selected
        elif self.items:
            self.selected = max(0, min(self.selected, len(self.items) - 1))
        else:
            self.selected = -1 if self.allow_no_selection else 0
        self.offset = 0

    def row_widget(self, index: int) -> Widget:
        """The (cached) widget for row ``index``, building it on first use."""
        while len(self._rows) <= index:
            self._rows.append(None)
        widget = self._rows[index]
        if widget is None:
            widget = self.row_factory(self.items[index])  # type: ignore[misc]
            self._rows[index] = widget
        return widget

    def _resolve_widget_row_h(self, ctx: DrawContext) -> float:
        """Row pitch for a widget-row list: the row widget's own measured
        height (so a composed row reserves the room its proportional-font
        children need), floored at the requested ``row_height``. Measured once
        against a real LayoutContext — every row is the same factory widget, so
        one measurement sets the uniform pitch; re-measured after set_items."""
        if self._measured_row_h is None and self.items:
            lc = ctx.layout_context()
            preferred = self.row_widget(0).measure(lc, "y", ctx.size_units[0]).preferred
            self._measured_row_h = max(preferred, self._row_h_floor)
        return self._measured_row_h if self._measured_row_h is not None else self._row_h_floor

    # --- drawing -------------------------------------------------------------

    def draw(self, ctx: DrawContext) -> None:
        # Row pitch: text rows are one line tall (re-measured, since a
        # proportional GUI font's line box exceeds one base unit); widget rows
        # are sized to the row widget's own measured height, floored at the
        # requested row_height. Both need the backend, so they are resolved here.
        if self.row_factory is None:
            self._line_h = ctx.line_height(self.style)
            self._row_h = tap_pitch(ctx, self._line_h)  # a finger picks a row
        else:
            self._row_h = tap_pitch(ctx, self._resolve_widget_row_h(ctx))
        # Use the exact (possibly fractional) extent so the last partial row
        # and the scroll bounds line up with the pane edge at pixel
        # granularity, not at whole base units.
        view_h = ctx.size_units[1]
        self._view_h = view_h
        self._viewport_h = max(1, int(view_h / self._row_h))
        if self.selected < 0:
            pass                     # nothing selected; drawing must not pick one
        elif self.items:
            self.selected = max(0, min(self.selected, len(self.items) - 1))
        else:
            self.selected = -1 if self.allow_no_selection else 0
        self._clamp_offset(view_h)

        content_h = len(self.items) * self._row_h
        show_bar = content_h > view_h
        # The bar stands at the outer edge of the margin on the right, if there
        # is one: the rows give up only what of it is left over them.
        bleed_l, bleed_t, bleed_r, bleed_b = ctx.bleed
        self._bleed_tb = (bleed_t, bleed_b)
        bar_over = max(0.0, 1.0 - bleed_r) if show_bar else 0.0
        inner_w = int(ctx.size_units[0] - bar_over)
        # Exact (fractional) text extent so a row background reaches the real pane
        # edge — up to the scrollbar's left edge, which is where the bar is drawn
        # below. ctx.width is truncated to whole base units and would leave a
        # sub-unit gap before the bar.
        fill_w = ctx.size_units[0] - bar_over
        if self.fill_bleed:
            right_end = ctx.size_units[0] + bleed_r - (1.0 if show_bar else 0.0)
            self._fill_sides = (bleed_l, max(0.0, right_end - fill_w))
        else:
            self._fill_sides = (0.0, 0.0)

        # A pointing hand over a selectable row (within the content, not the
        # scrollbar column), matching the click hit-test below. One intent;
        # resolved per backend.
        self._hover = -1
        pointer = ctx.pointer
        if pointer is not None and self.items:
            sx, sy, _sw, _sh = ctx.screen_rect
            lx, ly = pointer[0] - sx, pointer[1] - sy
            row_index = math.floor((self.offset + ly) / self._row_h)
            if (-bleed_l <= lx < fill_w and -bleed_t <= ly < view_h + bleed_b
                    and 0 <= row_index < len(self.items)):
                ctx.set_cursor("pointer")
                if self.hover:
                    self._hover = row_index

        if self.row_factory is None:
            self._draw_text_rows(ctx, view_h, inner_w, fill_w)
        else:
            self._draw_widget_rows(ctx, view_h, fill_w)

        if show_bar:
            ratio = view_h / content_h
            denominator = content_h - view_h
            pos = self.offset / denominator if denominator > 0 else 0.0
            # Position the bar from the exact (fractional) width so it stays
            # flush to the pane's right edge at pixel granularity; ctx.width is
            # truncated to whole base units and would snap the bar in character
            # steps, leaving a variable gap against the edge.
            ctx.draw_scrollbar(
                ctx.size_units[0] + bleed_r - 1, -bleed_t, view_h + bleed_t + bleed_b,
                max(0.0, min(1.0, pos)), ratio, self.style
            )

    def _draw_text_rows(
        self, ctx: DrawContext, view_h: float, text_w: int, fill_w: float
    ) -> None:
        # offset is in base units; the row pitch is one line (row_h, a taller
        # fraction than 1.0 for a proportional font). The first visible row may
        # start just above the top edge (top < 0), the pane clip trims it, and
        # one extra row is drawn past the bottom for the same reason.
        row_h = self._row_h
        # Measure by the row font's real rendered width, so a proportional GUI
        # font clips where it actually reaches the edge, not by column count. On
        # a grid backend measure_text returns the column width, so this is the
        # same result as the monospace path.
        measure = lambda t: ctx.measure_text(t, self.style)
        above, below = self._bleed_tb   # rows go on into the margin there
        index = max(0, math.floor((self.offset - above) / row_h))
        while index < len(self.items):
            top = index * row_h - self.offset
            if top >= view_h + below:
                break
            if index >= 0 and top + row_h > -above:
                # Truncate by display width, not character count: an item with a
                # wide glyph (CJK, emoji) is fewer characters than columns, so a
                # length-based clip would let the row overflow the pane by a
                # column. draw_list_row then spans the highlight to the full pane
                # width (a proportional row is narrower than its column count).
                if self._ellipsis:
                    clipped = elide(self.items[index], text_w, self._ellipsis,
                                    where=self._elide_where, measure=measure)
                else:
                    clipped = truncate_to_width(self.items[index], text_w, measure=measure)
                style = self.style
                if index == self.selected:
                    style = selected_row_style(
                        style, ctx.theme, ctx.focused, ctx.vector_shapes
                    )
                elif index == self._hover and ctx.theme is not None:
                    style = replace(style, bg=self._hover_bg(ctx))
                # A row taller than its line (a touch screen's) centres the text.
                dy = (row_h - self._line_h) / 2.0
                if style.bg is not None and not (style.attr & TextAttribute.REVERSE):
                    self._fill_past(ctx, top, row_h, fill_w, style.bg, SELECTION_OPACITY)
                if dy > 0:
                    if style.bg is not None:
                        ctx.fill_rect(0, top, fill_w, row_h, Style(bg=style.bg),
                                      opacity=SELECTION_OPACITY)
                    ctx.draw_text(0, top + dy, clipped, replace(style, bg=None))
                else:
                    draw_list_row(ctx, top, clipped, text_w, style, fill_w=fill_w, row_h=row_h)
            index += 1

    def _draw_widget_rows(self, ctx: DrawContext, view_h: float, inner_w: float) -> None:
        # inner_w is the exact (fractional) width up to the scrollbar, as a text
        # row's highlight uses: a row widget's selection fill and its own layout
        # reach the pane's real edge, not the last whole base unit before it.
        row_h = self._row_h
        # The first (possibly partial) visible row; one row may start above the
        # top edge, in the margin there or where the pane clip trims it.
        above, below = self._bleed_tb
        index = max(0, math.floor((self.offset - above) / row_h))
        while index < len(self.items):
            top = index * row_h - self.offset
            if top >= view_h + below:
                break
            if top + row_h > -above:
                selected = index == self.selected
                hints: dict[str, Any] = {"focused": selected}
                if selected:
                    bg = self._selection_bg(ctx)
                    if bg is not None:
                        hints["bg"] = bg
                        # The row's own colors were chosen for the pane, not
                        # for the selection fill: keep its text legible there.
                        hints["ink"] = True
                elif index == self._hover and ctx.theme is not None:
                    hints["bg"] = self._hover_bg(ctx)
                if "bg" in hints:
                    self._fill_past(ctx, top, row_h, inner_w, hints["bg"], None)
                ctx.draw_child(self.row_widget(index), 0, top, inner_w, row_h, hints=hints)
            index += 1

    def _fill_past(self, ctx: DrawContext, top: float, row_h: float, fill_w: float,
                   bg: tuple[int, int, int], opacity: float | None) -> None:
        """Run a row's fill on into the margin on either side (fill_bleed)."""
        left, right = self._fill_sides
        if left > 0:
            ctx.fill_rect(-left, top, left, row_h, Style(bg=bg), opacity=opacity)
        if right > 0:
            ctx.fill_rect(fill_w, top, right, row_h, Style(bg=bg), opacity=opacity)

    def _hover_bg(self, ctx: DrawContext) -> tuple[int, int, int]:
        """The hovered row's tint: halfway from the pane the list sits on (a
        navigation column has its own shade) to the inactive selection, so it
        reads on any surface and is always fainter than a selected row."""
        theme = ctx.theme
        under = self.style.bg or ctx.background
        if under is None:
            return theme.hover_bg
        return _mix_rgb(under, theme.selection_inactive_bg, 0.5)

    def _selection_bg(self, ctx: DrawContext) -> tuple[int, int, int] | None:
        """Background fill for the selected row of a widget list. The selection
        reads as *active* only while the list holds focus: focused, the loud
        accent selection fill; unfocused, the muted inactive fill — the louder
        cue marks focus (interaction_states.md §4b). Inner widgets inherit this
        as their pane background."""
        theme = ctx.theme
        if theme is None:
            return None
        return theme.selection_active_bg if ctx.focused else theme.selection_inactive_bg

    def _clamp_offset(self, viewport_h: float) -> None:
        self.offset = max(0, min(self.offset, max(0, len(self.items) * self._row_h - viewport_h)))

    def _ensure_selected_visible(self) -> None:
        # Writes _selected directly: the property setter calls this, so going
        # through the property here would recurse.
        if not self.items:
            self._selected = -1 if self.allow_no_selection else 0
            self.offset = 0
            return
        if self._selected < 0:
            return
        self._selected = max(0, min(self._selected, len(self.items) - 1))
        top = self._selected * self._row_h
        if top < self.offset:
            self.offset = top
        elif top + self._row_h > self.offset + self._view_h:
            self.offset = top + self._row_h - self._view_h
        self._clamp_offset(self._view_h)

    def scroll_by(self, amount: float) -> None:
        """Scroll the viewport without changing the selection. ``amount`` is in
        base units (== rows for a one-unit text row); fractional values give
        pixel-granular scrolling. Whole-unit backends only ever deliver
        whole-unit deltas, so their offset stays integral and rows keep landing
        on the grid."""
        self.offset += amount
        self._clamp_offset(self._view_h)

    # --- events ----------------------------------------------------------------

    def accessible(self) -> Accessible:
        first = int(self.offset / self._row_h)
        last = min(len(self.items), int((self.offset + self._view_h) / self._row_h) + 1)
        return Accessible(LIST, parts=[
            # The label is what is drawn: an item may be anything, and its row
            # a widget. The key has the item in it, so that another item put in
            # its place is another part.
            AccessiblePart(
                Rect(0.0, i * self._row_h - self.offset, float("inf"), self._row_h),
                selected=i == self._selected, current=i == self._selected,
                key=(i, item if isinstance(item, str) else id(item)),
            ) for i, item in enumerate(self.items[max(0, first):last], max(0, first))
        ])

    def handle_event(self, event: Event) -> bool:
        before = self.selected
        consumed = self._handle(event)
        if (consumed and self.selected != before and self.selected >= 0
                and self.on_change is not None):
            self.on_change(self.selected, self.items[self.selected])
        return consumed

    def _handle(self, event: Event) -> bool:
        if event.type is EventType.KEY:
            # Enter or space activates the selection (one definition of
            # "activate" for every control, every backend).
            if is_activate(event):
                self._activate(event)
                return True
            return self._handle_key(event.key)
        if event.type is EventType.MOUSE_CLICK:
            return self._handle_click(event)
        if event.type is EventType.MOUSE_SCROLL:
            # Scrolling moves the viewport only; the selection stays put. A
            # backend that scrolls by sub-unit amounts carries the precise
            # base unit delta in hints; otherwise one notch moves one row.
            amount = event.hints.get("scroll_units")
            if amount is None:
                amount = float(event.scroll)
            self.scroll_by(-amount)
            return True
        # Any other event (e.g. IME composition) goes to the selected row's
        # widget, so an editable cell can keep composing.
        if self.row_factory is not None and self.items and self.selected >= 0:
            return bool(self.row_widget(self.selected).handle_event(event))
        return False

    def _handle_click(self, event: Event) -> bool:
        # A row scrolled into the margin above the list is clicked at y < 0.
        index = math.floor((self.offset + (event.y or 0)) / self._row_h)
        if not (0 <= index < len(self.items)):
            return False
        self.selected = index
        if self.row_factory is not None:
            # Route the click into the row's widget so an inner control (a
            # checkbox, a button) reacts, then activate the row selection.
            top = index * self._row_h - self.offset
            self.row_widget(index).handle_event(event.translated(0, -top))
        self._select()
        return True

    def _handle_key(self, key: str | None) -> bool:
        if not self.items:
            return False
        # From "nothing selected", any forward move lands on the first row and
        # any backward move on the last, rather than counting from -1.
        if self.selected < 0:
            if key in ("down", "pagedown", "home"):
                self.selected = 0
            elif key in ("up", "pageup", "end"):
                self.selected = len(self.items) - 1
            else:
                return False
            self._ensure_selected_visible()
            return True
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
            self.selected = len(self.items) - 1
        else:
            return False
        self._ensure_selected_visible()
        return True

    def _activate(self, event: Event) -> None:
        # Activation routes into the selected row's widget first (space toggles
        # its checkbox), then fires the list's own on_select. With nothing
        # selected there is nothing to activate.
        if self.selected < 0:
            return
        if self.row_factory is not None and self.items:
            self.row_widget(self.selected).handle_event(event)
        self._select()

    def _select(self) -> None:
        if self.on_select is not None and self.items and self.selected >= 0:
            self.on_select(self.selected, self.items[self.selected])
