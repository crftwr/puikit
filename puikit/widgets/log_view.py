"""A virtualized log view: a scrollable, append-only stream of styled lines.

Where :class:`~puikit.widgets.list.ListView` is built around a *selected row*
and :class:`~puikit.widgets.text_block.TextBlock` re-wraps and re-measures its
whole text every draw, a log view is a third shape: a long, append-heavy stream
(tens of thousands of lines) that the user reads and copies but does not "select
a row" in. ``LogView`` is virtualized — it only ever touches the display rows
inside the viewport — so it stays cheap at 10k+ lines, while still offering the
three things a log needs:

- **per-line color** — each line carries its own ``Style`` (a warning line red,
  a debug line dim), drawn unchanged on every backend;
- **wrapping** — a long line folds to the pane width (``wrap="word"`` /
  ``"char"``). The fold is cached per logical line and rebuilt only when the
  width changes or new lines arrive, never per draw, so wrapping does not cost
  the virtualization;
- **selection + clipboard copy** — drag to highlight across rows (even rows
  scrolled off-screen), double-click to take a word and triple-click a whole
  display row (a following drag then extends by that same word/line unit),
  ``Cmd``/``Ctrl``+``A`` to select all, ``Cmd``/``Ctrl``+``C`` to copy. A
  wrapped line copies as the one line it is, not as the rows it shows as.

The selection is modeled over **global display rows** — the rows the widget
would paint after wrapping, numbered across the whole buffer — as ``(row,
glyph_index)`` positions, so the widget never materializes every row's glyphs up
front; a copy rejoins the rows of one logical line.

Navigation is pure scrolling (a log has no "current item"): arrows / page keys /
home / end move the viewport, and the view *follows the tail* — an append keeps
the newest line in view as long as the user is already at the bottom, and stops
following the moment they scroll up.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable
from dataclasses import replace

from ..backend import DEFAULT_STYLE, Style, TextAttribute
from ..event import Event, EventType
from ..font import Font, grid_aligned as _grid_aligned
from ..panel import DrawContext
from ..text import (
    attaches_to_base,
    char_width,
    display_width,
    glyph_runs,
    may_break_between,
    truncate_to_width,
    word_bounds,
    wrap_text,
)
from ..theme import DEFAULT_THEME
from ._input import EdgeAutoScroll, MultiClickTracker
from .base import Widget

_ZWJ = "‍"  # zero-width joiner: glues emoji into one combined glyph

# Keeps a position taken at the bottom of the viewport inside the last visible
# row rather than on the boundary of the next one.
_EDGE_INSET = 1e-3

# A line as stored: its text and the style it draws in.
LogLine = tuple[str, Style]

# The view's fixed-advance face. A log stream is column-aligned by nature, so it
# pins a monospace font regardless of the app-wide GUI default (which is the
# proportional UI font, docs/font_system.md §5). With no size/family it resolves
# to the same system monospace face as the base grid font, so it still tiles the
# base unit one glyph per column — keeping the O(n) column wrap fast path valid.
_LOG_FONT = Font(monospace=True)


def _as_mono(style: Style) -> Style:
    """A log line's style, with the view's monospace face filled in when it names
    no font, so log content stays column-aligned under the proportional default."""
    return style if style.font is not None else replace(style, font=_LOG_FONT)
# A selection position: a global display-row index and a glyph index within it
# (0..len, so a position past the last glyph is the row end). A repeated press
# escalates the selection: 1 = caret, 2 = word, 3 = line.
Pos = tuple[int, int]


def _col_to_index(glyphs: list[str], target_col: int) -> int:
    """Glyph index at display column ``target_col``, walking by glyph width so a
    wide (CJK) glyph counts as two columns — the same rule the renderer uses.

    A glyph is a whole run, not one character: a decomposed voiced kana (``テ``
    + U+3099, how macOS file names often arrive) or an emoji with its selector
    is two code points, so its width is ``display_width`` of the run —
    ``char_width`` takes a single character and raised on these (#783)."""
    idx, col = 0, 0
    while idx < len(glyphs) and col < target_col:
        col += display_width(glyphs[idx])
        idx += 1
    return idx


def _index_at_x(glyphs: list[str], target_x: float, measure) -> int:
    """Glyph index at horizontal offset ``target_x`` (base units): the
    measured-font counterpart of :func:`_col_to_index`, for rows whose style
    names a real font and therefore doesn't land one glyph per column.
    ``measure`` is applied to the growing prefix string so kerning is honored —
    the same rule as ``_selection._col_to_index``, which serves the static text
    widgets."""
    idx = 0
    while idx < len(glyphs) and measure("".join(glyphs[: idx + 1])) <= target_x:
        idx += 1
    return idx


def _glyphs_and_widths(text: str) -> tuple[list[str], list[int]]:
    """Split ``text`` into display glyphs and their column widths in a single
    pass, with an inline fast path for ASCII (one char = one column, no lookup).
    Equivalent to ``glyph_runs(text)`` paired with a per-glyph ``display_width``,
    but without a function call per character on the common ASCII run."""
    glyphs: list[str] = []
    widths: list[int] = []
    for ch in text:
        if ord(ch) < 128:
            glyphs.append(ch)
            widths.append(1)
        elif glyphs and (attaches_to_base(ch) or glyphs[-1].endswith(_ZWJ)):
            # A combining mark / variation selector / ZWJ-joined part attaches to
            # the previous glyph; recompute that glyph's width in context (an
            # emoji selector can promote its base from one column to two).
            glyphs[-1] += ch
            widths[-1] = display_width(glyphs[-1])
        else:
            glyphs.append(ch)
            widths.append(char_width(ch))
    return glyphs, widths


def _break_columns(glyphs: list[str], widths: list[int], width: int) -> list[str]:
    """Greedily pack glyph runs into segments each at most ``width`` columns,
    breaking strictly between glyphs. A glyph wider than ``width`` on its own
    gets its own segment rather than vanishing. ``widths`` is the per-glyph
    column width, precomputed once so this stays O(n)."""
    segs: list[str] = []
    cur: list[str] = []
    cw = 0
    for g, gw in zip(glyphs, widths):
        if cur and cw + gw > width:
            segs.append("".join(cur))
            cur, cw = [g], gw
        else:
            cur.append(g)
            cw += gw
    if cur:
        segs.append("".join(cur))
    return segs


def _wrap_ascii(text: str, width: int, word: bool) -> list[str]:
    """Wrap an all-ASCII line, where one character is exactly one column, so the
    work is plain string slicing with no glyph splitting or width lookups. This
    is the common case for logs and the cheapest path through wrapping."""
    if len(text) <= width:
        return [text]
    if not word:
        return [text[i : i + width] for i in range(0, len(text), width)] or [""]
    lines: list[str] = []
    cur = ""
    i, n = 0, len(text)
    while i < n:
        space = text[i].isspace()
        j = i
        while j < n and text[j].isspace() == space:
            j += 1
        tok = text[i:j]
        if len(cur) + len(tok) <= width:
            cur += tok
        elif space:
            if cur:
                lines.append(cur.rstrip())
                cur = ""
            # inter-word space at a wrap boundary: drop it
        else:
            if cur:
                lines.append(cur.rstrip())
                cur = ""
            if len(tok) <= width:
                cur = tok
            else:
                segs = [tok[k : k + width] for k in range(0, len(tok), width)]
                lines.extend(segs[:-1])
                cur = segs[-1]
        i = j
    if cur:
        lines.append(cur)
    return lines or [""]


def wrap_columns(text: str, width: int, *, word: bool = True) -> list[str]:
    """Column-based line wrap for grid (monospace) text — the same result as
    :func:`puikit.text.wrap_text` for ``font=None`` text, but O(n) per line
    instead of O(n²): it measures every glyph's column width once and tracks the
    running width, rather than re-measuring a growing substring on each token.
    This is what keeps a wrapped 10k-line log cheap to lay out."""
    if width <= 0:
        return [text]
    if text.isascii():
        return _wrap_ascii(text, width, word)
    glyphs, widths = _glyphs_and_widths(text)
    if sum(widths) <= width:
        return [text]
    if not word:
        return _break_columns(glyphs, widths, width) or [""]
    lines: list[str] = []
    cur: list[str] = []
    cur_w = 0
    i, n = 0, len(glyphs)
    while i < n:
        space = glyphs[i].isspace()
        j, tok_w = i + 1, widths[i]
        while j < n and glyphs[j].isspace() == space and (
                space or not may_break_between(glyphs[j - 1], glyphs[j])):
            tok_w += widths[j]
            j += 1
        if cur_w + tok_w <= width:
            cur.extend(glyphs[i:j])
            cur_w += tok_w
            i = j
            continue
        if cur:
            # The space run that pushed us over now ends the line; its trailing
            # whitespace would only be invisible padding, so strip it.
            lines.append("".join(cur).rstrip())
            cur, cur_w = [], 0
        if space:
            i = j  # inter-word space falls at a wrap boundary: drop it
            continue
        if tok_w <= width:
            cur = glyphs[i:j]
            cur_w = tok_w
        else:
            segs = _break_columns(glyphs[i:j], widths[i:j], width)
            lines.extend(segs[:-1])
            cur = glyph_runs(segs[-1])
            cur_w = display_width(segs[-1])
        i = j
    if cur:
        lines.append("".join(cur))
    return lines or [""]


class LogView(Widget):
    _accessible_text = "static"  # its own texts are only read
    focusable = True

    def __init__(
        self,
        lines: Iterable[str | LogLine] | None = None,
        style: Style = DEFAULT_STYLE,
        wrap: bool | str = False,
        selectable: bool = True,
        auto_scroll: bool = True,
        max_lines: int | None = None,
        *,
        padding_px: float = 0.0,
        padding_units: float = 0.0,
    ):
        # Each stored line is (text, style); a bare string takes the view's
        # default style. The style is for color/attributes, not a taller font:
        # the row pitch is uniform (taken from the view's base style) so the
        # virtualization math stays a simple multiply. The base style (and every
        # stored line) pins the monospace face so the stream stays column-aligned
        # even though GUI text defaults to a proportional font.
        self.style = _as_mono(style)
        # False: one display row per logical line (overflow clips at the edge).
        # True / "word": fold long lines on word boundaries; "char": anywhere.
        self.wrap = wrap
        # Opt-in mouse selection + clipboard copy. A selectable view is
        # focusable so the copy shortcut reaches it after a click.
        self.selectable = selectable
        # Keep the newest line in view while the viewport sits at the bottom.
        self.auto_scroll = auto_scroll
        # Optional ring-buffer cap: when the buffer outgrows this, the oldest
        # lines are dropped. Trimming is batched (see _trim) so streaming stays
        # amortized O(1) rather than O(n) per append.
        self.max_lines = max_lines
        # Content inset drawn on every side, so the log breathes rather than
        # butting the surrounding frame. ``padding_px`` is device pixels (a
        # sub-cell inset on a vector backend, collapsing to nothing on a grid);
        # ``padding_units`` is whole base units and applies everywhere. Mirrors
        # ``Label``'s padding / the layout's margin_px / margin_units split.
        self.padding_px = padding_px
        self.padding_units = padding_units

        self.lines: list[LogLine] = []
        # How many lines have been dropped off the front by _trim. A line's
        # position in ``self.lines`` shifts every time that happens, so
        # ``_dropped + position`` is the only identity that stays put for the
        # life of the stream — which is what the arriving-text effect needs to
        # tell a genuinely new line from an old one scrolled back into view
        # (see DrawContext.draw_text's anim_key).
        self._dropped = 0

        # Top of the viewport, in base units (== display rows when the row pitch
        # is one unit; fractional on backends that scroll by sub-unit deltas).
        self.offset: float = 0.0
        self._follow = auto_scroll  # currently pinned to the tail

        # Wrap cache, parallel to self.lines, valid only at self._wrap_width.
        # _row_starts[i] is the first global display row of logical line i;
        # _row_starts[-1] is the total display-row count. Both are None until a
        # draw builds them (and reset to None on any non-append edit).
        self._wrap_rows: list[list[LogLine]] | None = None
        self._wrap_width: float | None = None
        self._row_starts: list[int] = [0]
        self._total_rows = 0

        # Geometry remembered from the last draw, for event hit-testing.
        self._pitch = 1.0
        self._view_h = 1.0
        self._content_h = 0.0
        # Resolved padding (base units) from the last draw, so pointer hit-testing
        # subtracts the same inset the rows were drawn with.
        self._pad_x = 0.0
        self._pad_y = 0.0

        # Selection endpoints in global-display-row coordinates.
        self._sel_anchor: Pos | None = None
        self._sel_cursor: Pos | None = None
        # Multi-click state: how the current gesture selects (1 caret / 2 word /
        # 3 line) and, for word/line, the span the press fixed — a drag then
        # grows the selection by whole words/lines out from it. ``_sel_base`` is
        # None for a plain caret drag (character granularity).
        self._sel_granularity = 1
        self._sel_base: tuple[Pos, Pos] | None = None
        # Double/triple-click detector, keyed on the (row, glyph) press position.
        self._clicks: MultiClickTracker[Pos] = MultiClickTracker()
        # True between a press inside this view and its release: a drag only
        # extends the selection while it is set, so a press that began outside
        # (on empty space or another widget) and wandered in is ignored.
        self._pressed = False
        # Drag held past an edge: keeps scrolling the log under it so a selection
        # can run past one screenful. Remembers the drag's horizontal position
        # and which edge it left by, to place the selection's moving end on each
        # scrolled row.
        self._edge_scroll = EdgeAutoScroll(self._edge_scroll_step)
        self._drag_x = 0.0
        self._edge_dir = 0
        self._panel = None
        # Prefix-width measure for pointer hit-testing on rows whose style names
        # a real font; each draw replaces it with the context's font-aware one
        # (mirroring ``_selection._set_selection_rows``). The column-count
        # default keeps hit-testing sane before the first draw.
        self._measure = lambda text, style: float(display_width(text))

        # Last, not beside ``self.lines``: seeding a buffer that already overruns
        # ``max_lines`` trims on the way in, and trimming resets the selection
        # and the wrap cache — which have to exist by then.
        if lines is not None:
            self.extend(lines)

    # --- buffer management ---------------------------------------------------

    def append(self, text: str, style: Style | None = None) -> None:
        """Append one line. Cheap at any buffer size: the wrap cache extends
        incrementally and the viewport stays put unless it is following the
        tail."""
        self.lines.append((text, _as_mono(style) if style is not None else self.style))
        self._trim()

    def extend(self, lines: Iterable[str | LogLine]) -> None:
        for line in lines:
            if isinstance(line, tuple):
                text, style = line
                self.lines.append((text, _as_mono(style)))
            else:
                self.lines.append((line, self.style))
        self._trim()

    def clear(self) -> None:
        # Advance the identity counter past the discarded lines, so a line
        # appended after a clear can never reuse a key the arriving-text effect
        # has already retired (it would then be treated as old and not animate).
        self._dropped += len(self.lines)
        self.lines = []
        self.offset = 0.0
        self._follow = self.auto_scroll
        self._reset_selection()
        self._invalidate()

    def set_lines(self, lines: Iterable[str | LogLine]) -> None:
        self._dropped += len(self.lines)  # see clear()
        self.lines = []
        self._reset_selection()
        self.extend(lines)
        self.offset = 0.0
        self._follow = self.auto_scroll
        self._invalidate()

    def _trim(self) -> None:
        cap = self.max_lines
        if cap is None or len(self.lines) <= cap:
            return
        # Trim in chunks, not down to exactly cap each append: dropping from the
        # front shifts every index and invalidates the whole wrap cache, so we
        # pay that O(n) rebuild once per chunk rather than once per append.
        chunk = max(64, cap // 8)
        if len(self.lines) > cap + chunk:
            dropped = len(self.lines) - cap
            del self.lines[:dropped]
            self._dropped += dropped
            self._reset_selection()
            self._invalidate()

    def _invalidate(self) -> None:
        """Force a full wrap-cache rebuild on the next draw (indices shifted)."""
        self._wrap_rows = None
        self._wrap_width = None
        self._row_starts = [0]
        self._total_rows = 0

    # --- wrap layout (virtualized) -------------------------------------------

    def _wrap_line(self, text: str, style: Style, width: float, ctx: DrawContext) -> list[LogLine]:
        word = self.wrap != "char"
        if _grid_aligned(style.font):
            # Grid font (or the view's unsized monospace face): a base unit is one
            # column, so wrap in integer columns without touching the backend.
            # O(n) per line, the fast path that makes laying out a large wrapped
            # buffer affordable.
            segs = wrap_columns(text, int(width), word=word)
        else:
            # A real per-Style font is not column-aligned; measure it natively.
            segs = wrap_text(text, width, lambda t: ctx.measure_text(t, style), word=word)
        return [(s, style) for s in segs]

    def _ensure_layout(self, width: float, ctx: DrawContext) -> None:
        """Make the wrap cache and row-start index consistent with ``width``.

        A full rebuild happens only when the wrap width changes (resize) or the
        cache was invalidated (clear/trim/set_lines); a plain append wraps just
        the new lines and appends to the running totals."""
        if not self.wrap:
            self._total_rows = len(self.lines)
            return
        if self._wrap_rows is None or self._wrap_width != width:
            self._wrap_rows = []
            self._row_starts = [0]
            acc = 0
            for text, style in self.lines:
                rows = self._wrap_line(text, style, width, ctx)
                self._wrap_rows.append(rows)
                acc += len(rows)
                self._row_starts.append(acc)
            self._wrap_width = width
            self._total_rows = acc
        elif len(self._wrap_rows) < len(self.lines):
            acc = self._row_starts[-1]
            for i in range(len(self._wrap_rows), len(self.lines)):
                text, style = self.lines[i]
                rows = self._wrap_line(text, style, width, ctx)
                self._wrap_rows.append(rows)
                acc += len(rows)
                self._row_starts.append(acc)
            self._total_rows = acc

    def _row_key(self, index: int) -> int:
        """Stable identity of the *logical line* display row ``index`` belongs to,
        for the arriving-text effect (see ``DrawContext.draw_text``'s ``anim_key``).

        Keyed on the logical line rather than the display row for two reasons: a
        wrapped line's rows then share one key and reveal together as one line,
        and the key survives a re-wrap on resize, which renumbers display rows but
        not logical lines. ``_dropped`` absorbs buffer trimming, so this only ever
        increases over the widget's lifetime — the property the Panel relies on to
        tell a new line from an old one scrolled back into view.
        """
        if not self.wrap or not self._row_starts:
            return self._dropped + index
        return self._dropped + bisect.bisect_right(self._row_starts, index) - 1

    def _row_at(self, index: int) -> LogLine:
        """The (text, style) of global display row ``index``."""
        if not self.wrap:
            return self.lines[index]
        # _row_starts is sorted and strictly non-decreasing; find the logical
        # line whose run of display rows contains ``index``.
        li = bisect.bisect_right(self._row_starts, index) - 1
        sub = index - self._row_starts[li]
        return self._wrap_rows[li][sub]  # type: ignore[index]

    # --- drawing -------------------------------------------------------------

    def _padding(self, pixel: bool, base_w: float, base_h: float) -> tuple[float, float]:
        """The (x, y) content inset in base units: ``padding_units`` whole cells
        everywhere, plus ``padding_px`` as a sub-unit fraction on a pixel backend
        (it would cost whole cells on a grid, so it collapses there). Mirrors
        ``Label._padding`` / the layout's margin_px / margin_units split."""
        ox = oy = float(self.padding_units)
        if pixel and self.padding_px:
            ox += self.padding_px / base_w if base_w else 0.0
            oy += self.padding_px / base_h if base_h else 0.0
        return ox, oy

    def draw(self, ctx: DrawContext) -> None:
        self._panel = ctx.panel
        self._measure = ctx.measure_text
        bw, bh = ctx.base_size
        pad_x, pad_y = self._padding(ctx.vector_shapes, bw, bh)
        self._pad_x, self._pad_y = pad_x, pad_y
        pitch = ctx.line_height(self.style)
        # The content area is inset by the padding on every side.
        view_h = max(0.0, ctx.size_units[1] - 2 * pad_y)
        self._pitch = pitch
        self._view_h = view_h
        # Content width in whole columns (the log is monospace/column-based),
        # inset by the horizontal padding on both sides.
        avail = max(0, int(ctx.size_units[0] - 2 * pad_x))

        # The wrap width must depend only on ``avail``, never on whether the
        # scrollbar is showing: a width that flips with the bar's visibility
        # would rebuild the whole wrap cache the moment the bar appears (and
        # again if it disappears). When wrapping, reserve the gutter column
        # unconditionally so the cached layout is stable across the bar
        # toggling; an unused trailing column on a short log is invisible and
        # far cheaper than re-wrapping the buffer. Unwrapped rows carry no
        # cached layout, so their gutter can stay dynamic.
        if self.wrap:
            wrap_w = max(0, avail - 1)
            self._ensure_layout(wrap_w, ctx)
        else:
            self._ensure_layout(avail, ctx)

        content_h = self._total_rows * pitch
        self._content_h = content_h
        show_bar = content_h > view_h
        if self.wrap:
            inner_w = avail - 1 if show_bar else avail
        else:
            inner_w = avail - (1 if show_bar else 0)

        if self._follow:
            self.offset = max(0.0, content_h - view_h)
        self._clamp_offset()

        theme = ctx.theme or DEFAULT_THEME
        first = int(self.offset / pitch)
        frac = self.offset - first * pitch
        row = 0
        while True:
            index = first + row
            y = row * pitch - frac
            if y >= view_h or index >= self._total_rows:
                break
            if index >= 0:
                text, style = self._row_at(index)
                # Rows are drawn inset by the padding (x via _draw_row's self._pad_x).
                self._draw_row(ctx, index, text, y + pad_y, style, inner_w, theme)
            row += 1

        if show_bar:
            ratio = view_h / content_h
            denom = content_h - view_h
            pos = self.offset / denom if denom > 0 else 0.0
            # Flush to the right edge (fractional so the bar stays crisp at pixel
            # granularity), top inset by the vertical padding like the rows.
            ctx.draw_scrollbar(
                ctx.size_units[0] - 1, pad_y, view_h, max(0.0, min(1.0, pos)), ratio, self.style
            )

    def _draw_row(
        self, ctx: DrawContext, index: int, text: str, y: float, style: Style, width: int, theme
    ) -> None:
        if _grid_aligned(style.font):
            clipped = truncate_to_width(text, width)
        else:
            # A row styled with a real font doesn't land one glyph per column,
            # so it must clip by measured width — _wrap_line packed it by this
            # same measure, and a column clip would cut the tail off every full
            # row of a smaller-than-base font. The common case (a wrapped
            # segment that already fits) costs a single measure.
            measure = lambda t: ctx.measure_text(t, style)
            clipped = text
            if measure(text) > width:
                clipped = truncate_to_width(text, width, measure=measure)
        # A log stream is the case the default "animate when the widget appears"
        # trigger cannot serve: the view stays on screen for the life of the app
        # while its content keeps arriving. Naming each line's stable identity
        # lets the effect play on genuinely new lines only — not on the ones
        # already read, and not again when the user scrolls back over them.
        ctx.draw_text(self._pad_x, y, clipped, style, anim_key=self._row_key(index))
        if not self.selectable:
            return
        span = self._row_highlight_span(index)
        if span is None:
            return
        glyphs = glyph_runs(clipped)
        start, end = span
        end = min(end, len(glyphs))
        if start >= end:
            return
        x = self._pad_x + ctx.measure_text("".join(glyphs[:start]), style)
        seg = "".join(glyphs[start:end])
        # The highlight reads as active only while the view holds focus: a
        # legible blue when focused, a muted neutral when focus is elsewhere.
        sel_bg = theme.text_selection_bg if ctx.focused else theme.text_selection_inactive_bg
        sel = Style(fg=style.fg, bg=sel_bg, attr=style.attr, font=style.font)
        ctx.fill_mark(x, y, ctx.measure_text(seg, sel), 1.0, sel_bg)
        ctx.draw_text(x, y, seg, sel)

    # --- selection -----------------------------------------------------------

    def _reset_selection(self) -> None:
        self._sel_anchor = None
        self._sel_cursor = None
        self._sel_base = None
        self._sel_granularity = 1
        self._edge_scroll.stop()  # nothing left to drag the selection over
        # A buffer edit shifts row indices, so a stale press position must not
        # count toward a later double-click.
        self._clicks.reset()

    def _selection_range(self) -> tuple[Pos, Pos] | None:
        a, b = self._sel_anchor, self._sel_cursor
        if a is None or b is None or a == b:
            return None
        return (a, b) if a <= b else (b, a)

    def _row_highlight_span(self, index: int) -> tuple[int, int] | None:
        """Selected glyph range ``(start, end)`` within global display row
        ``index``, or None when the row holds no selection."""
        sel = self._selection_range()
        if sel is None:
            return None
        (r0, c0), (r1, c1) = sel
        if not r0 <= index <= r1:
            return None
        start = c0 if index == r0 else 0
        end = c1 if index == r1 else len(glyph_runs(self._row_at(index)[0]))
        return (start, end) if start < end else None

    def selection_text(self) -> str:
        """The selected text, one line per log line however many display rows
        it wrapped onto (empty when nothing is selected)."""
        sel = self._selection_range()
        if sel is None:
            return ""
        (r0, c0), (r1, c1) = sel
        parts: list[str] = []
        line, gaps = -1, []  # the wrapped line being joined, and its gaps
        for r in range(r0, min(r1, self._total_rows - 1) + 1):
            glyphs = glyph_runs(self._row_at(r)[0])
            start = c0 if r == r0 else 0
            end = c1 if r == r1 else len(glyphs)
            sub, gap = 0, ""
            if self.wrap:
                li = bisect.bisect_right(self._row_starts, r) - 1
                if li != line:
                    line, gaps = li, self._wrap_gaps(li)
                sub = r - self._row_starts[li]
                gap = gaps[sub]
            if r > r0 and not sub:
                parts.append("\n")
            if r > r0 or (not sub and not start):
                # An indent too wide for the view was dropped before row 0.
                parts.append(gap)
            parts.append("".join(glyphs[start:end]))
        return "".join(parts)

    def _wrap_gaps(self, li: int) -> list[str]:
        """What stood before each display row of logical line ``li``: the
        whitespace the wrap dropped there, "" where it dropped none. Read back
        from the line itself, so wrapping has nothing more to keep."""
        text = self.lines[li][0]
        gaps: list[str] = []
        end = 0
        for seg, _style in self._wrap_rows[li]:  # type: ignore[index]
            # Only whitespace is ever dropped, and no row after it starts with
            # any: the first place the row is found is where it was.
            at = text.find(seg, end)
            gaps.append(text[end:at])
            end = at + len(seg)
        return gaps

    def clear_selection(self) -> None:
        """Drop any active selection (and its highlight), leaving the buffer and
        scroll position untouched. Public counterpart to the internal reset, for
        a host that copies then cancels the selection."""
        self._reset_selection()

    def _pos_at(self, x: float, y: float) -> Pos:
        if self._total_rows == 0:
            return (0, 0)
        # Undo the draw-time padding so a click maps to the row/column drawn there.
        row = int((self.offset + max(0.0, y - self._pad_y)) / self._pitch)
        row = max(0, min(row, self._total_rows - 1))
        text, style = self._row_at(row)
        glyphs = glyph_runs(text)
        x_rel = max(0.0, x - self._pad_x)
        if _grid_aligned(style.font):
            return (row, _col_to_index(glyphs, int(x_rel)))
        # A row styled with a real font hit-tests by measured prefix width, the
        # same measurement its highlight is drawn with.
        return (row, _index_at_x(glyphs, x_rel, lambda t: self._measure(t, style)))

    def _word_span(self, pos: Pos) -> tuple[Pos, Pos]:
        """The (start, end) positions of the word under ``pos`` — the maximal
        run of one character class on that display row (:func:`~puikit.text.word_bounds`).
        A position on or past an empty row is its own zero-width span."""
        row, idx = pos
        if self._total_rows == 0:
            return (row, 0), (row, 0)
        glyphs = glyph_runs(self._row_at(row)[0])
        start, end = word_bounds(glyphs, idx)
        return (row, start), (row, end)

    def _line_span(self, pos: Pos) -> tuple[Pos, Pos]:
        """The (start, end) positions spanning the whole display row under
        ``pos`` — start of the row to just past its last glyph."""
        row = pos[0]
        if self._total_rows == 0:
            return (row, 0), (row, 0)
        glyphs = glyph_runs(self._row_at(row)[0])
        return (row, 0), (row, len(glyphs))

    def _select_all(self) -> None:
        if self._total_rows == 0:
            return
        last = self._total_rows - 1
        self._sel_anchor = (0, 0)
        self._sel_cursor = (last, len(glyph_runs(self._row_at(last)[0])))
        self._sel_base = None
        self._sel_granularity = 1

    def _copy_selection(self) -> bool:
        text = self.selection_text()
        if not text or self._panel is None:
            return False
        self._panel.set_clipboard(text)
        return True

    # --- scrolling -----------------------------------------------------------

    def _clamp_offset(self) -> None:
        self.offset = max(0.0, min(self.offset, max(0.0, self._content_h - self._view_h)))

    def scroll_by(self, amount: float) -> None:
        """Scroll the viewport by ``amount`` base units (positive = down).
        Reaching the bottom re-arms tail-following; scrolling up disarms it."""
        self.offset += amount
        self._clamp_offset()
        bottom = max(0.0, self._content_h - self._view_h)
        self._follow = self.auto_scroll and self.offset >= bottom - 1e-6

    # --- events --------------------------------------------------------------

    def handle_event(self, event: Event) -> bool:
        if event.type is EventType.KEY:
            return self._handle_key(event)
        if event.type is EventType.MOUSE_SCROLL:
            amount = event.hints.get("scroll_units")
            if amount is None:
                amount = float(event.scroll)
            self.scroll_by(-amount)
            return True
        if self.selectable and event.type in (
            EventType.MOUSE_DOWN, EventType.MOUSE_UP, EventType.MOUSE_DRAG
        ):
            return self._handle_mouse(event)
        return False

    def _handle_key(self, event: Event) -> bool:
        if self.selectable and event.modifiers & {"ctrl", "cmd"}:
            if event.key == "c":
                self._copy_selection()
                return True
            if event.key == "a":
                self._select_all()
                return True
        key = event.key
        if key == "up":
            self.scroll_by(-self._pitch)
        elif key == "down":
            self.scroll_by(self._pitch)
        elif key == "pageup":
            self.scroll_by(-self._view_h)
        elif key == "pagedown":
            self.scroll_by(self._view_h)
        elif key == "home":
            self.offset = 0.0
            self._follow = False
        elif key == "end":
            self.offset = max(0.0, self._content_h - self._view_h)
            self._follow = self.auto_scroll
        else:
            return False
        return True

    def _handle_mouse(self, event: Event) -> bool:
        if event.type is EventType.MOUSE_UP:
            self._pressed = False  # gesture ends; a later stray drag won't extend
            self._edge_scroll.stop()
            return False
        if event.type is EventType.MOUSE_DRAG:
            # A drag only counts as part of a selection the press began here; one
            # that wandered in from an outside press leaves the selection alone.
            if not self._pressed:
                return False
            self._clicks.note_drag()
            # A drag can be outside the view (the gesture is captured by it until
            # the release), so its endpoint goes through _drag_pos; a press is by
            # definition inside, and reads the pointer straight.
            self._extend_to(self._drag_pos(event.x or 0, self._pointer_y(event)))
            # Held past an edge, the drag also scrolls: without it the selection
            # could never grow beyond the rows already on screen.
            self._update_edge_scroll(event)
            return True
        pos = self._pos_at(event.x or 0, event.y or 0)
        # MOUSE_DOWN: a press escalates the selection granularity by how many
        # times it repeats in place (caret -> word -> line), then wraps back.
        self._pressed = True
        count = self._clicks.press(pos)
        self._sel_granularity = (count - 1) % 3 + 1
        if self._sel_granularity == 2:
            self._sel_base = self._word_span(pos)
            self._sel_anchor, self._sel_cursor = self._sel_base
        elif self._sel_granularity == 3:
            self._sel_base = self._line_span(pos)
            self._sel_anchor, self._sel_cursor = self._sel_base
        elif "shift" in event.modifiers and self._sel_anchor is not None:
            self._sel_base = None
            self._sel_cursor = pos  # shift+press extends from the existing anchor
        else:
            self._sel_base = None
            self._sel_anchor = pos  # a plain press starts a fresh selection here
            self._sel_cursor = pos
        return True

    # --- drag past the edge --------------------------------------------------

    def _pointer_y(self, event: Event) -> float:
        """The drag's true vertical position in this view's coordinates. The
        Panel pins a gesture dragged out of the window onto the nearest edge and
        hands back what it clamped away, so how far outside the pointer is
        survives the routing (see ``Event.hints``)."""
        y = event.hints.get("pointer_y")
        return float(y if y is not None else (event.y or 0.0))

    def _drag_pos(self, x: float, y: float) -> Pos:
        """Where a drag endpoint lands, with the pointer first pulled back into
        the visible band: a drag past the edge selects *to* the edge row and lets
        the auto-scroll bring further rows into view, rather than silently
        selecting ahead of what the user can see.

        Past an edge the row's *whole* text comes along — the end of the bottom
        row, the start of the top one — because a pointer below a row is past it
        in reading order, whatever column it sits over. That is what makes
        dragging down out of the view take whole lines, as it does in an editor
        or a browser."""
        top = self._pad_y
        bottom = top + self._view_h
        if top <= y <= bottom:
            return self._pos_at(x, y)
        if self._total_rows == 0:
            return (0, 0)
        if y < top:
            return (self._pos_at(x, top)[0], 0)
        row = self._pos_at(x, max(top, bottom - _EDGE_INSET))[0]
        return (row, len(glyph_runs(self._row_at(row)[0])))

    def _update_edge_scroll(self, event: Event) -> None:
        """Arm, re-aim or stop the auto-scroll from where this drag now sits."""
        y = self._pointer_y(event)
        top, bottom = self._pad_y, self._pad_y + self._view_h
        if y < top:
            direction, overshoot = -1, top - y
        elif y > bottom:
            direction, overshoot = 1, y - bottom
        else:
            direction, overshoot = 0, 0.0
        self._drag_x = event.x or 0.0
        self._edge_dir = direction
        self._edge_scroll.update(self._panel, direction, overshoot)

    def _edge_scroll_step(self, rows: float) -> bool:
        """One auto-scroll step of ``rows`` display rows (fractional, signed),
        taking the selection's moving end with it so the newly revealed rows join
        the selection. False once the buffer is against that end and the view no
        longer moves, which retires the timer."""
        before = self.offset
        self.scroll_by(rows * self._pitch)
        if self.offset == before:
            return False
        # One unit outside on the side the drag left by, so the endpoint lands on
        # the whole edge row the same way the drag events themselves do.
        edge_y = self._pad_y - 1.0 if self._edge_dir < 0 else self._pad_y + self._view_h + 1.0
        self._extend_to(self._drag_pos(self._drag_x, edge_y))
        return True

    def _extend_to(self, pos: Pos) -> None:
        """Move the drag end to ``pos``. At caret granularity the cursor lands
        exactly there; after a double/triple click the selection instead grows
        to the union of the fixed base span and the whole word/line at ``pos``,
        so the drag keeps whole-word/line edges. Only called mid-press, so the
        anchor is already seeded; the guard is pure belt-and-suspenders."""
        if self._sel_anchor is None:
            self._sel_anchor = pos
        if self._sel_base is None:
            self._sel_cursor = pos
            return
        b0, b1 = self._sel_base
        p0, p1 = self._word_span(pos) if self._sel_granularity == 2 else self._line_span(pos)
        # _selection_range sorts the endpoints, so the low/high assignment here
        # only needs to cover both spans, not track drag direction.
        self._sel_anchor = min(b0, p0)
        self._sel_cursor = max(b1, p1)
