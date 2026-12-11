"""The VT output engine: a cell grid, a frame diff, and the escape sequences
that carry one to the other.

This is the half of a terminal backend that has nothing to do with any
particular operating system. It never opens a console, reads a key, or writes a
byte — a backend owns one of these, draws into it, and hands the string
``render()`` returns to whatever does the writing (``WriteConsoleW`` on Windows,
the tty on Unix). Keeping the split there is what lets the grid arithmetic be
tested without a terminal attached, which is most of why the curses backend's
equivalent logic is hard to test today.

The reason this exists rather than another curses backend is the cell model.
curses gives each character one buffer cell, so a full-width glyph occupies one
cell while the terminal advances two columns for it — and PDCurses then sends a
space after it, advancing a third. Layout budgeted two, so on Windows every
glyph after a CJK character sits one column further right than intended and text
is truncated against the wrong budget (puikit#89, xefm#283).

Here a glyph owns as many columns as it displays. A wide glyph is written into
its lead cell and its trail cell is marked ``_TRAIL``, which renders as nothing:
the terminal's own two-column advance carries the cursor across both. The grid
and the screen therefore agree on where every column is, by construction rather
than by correction.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Iterator

from ..text import display_width, glyph_runs, is_emoji_glyph, is_widened
from ._vt_color import is_block_element, reduce_pen

# The second cell of a wide glyph. It is owned by the lead cell to its left and
# is never drawn: the terminal advances two columns for the lead by itself.
# Distinct from a blank so that overwriting either half of a wide glyph can be
# detected and the surviving half cleaned up (see _break_wide_at).
_TRAIL = object()

# (glyph, fg, bg, attr, ul). A plain tuple rather than a dataclass: a frame
# compares thousands of these, and tuple equality is a single C-level call.
# ``ul`` is the underline color (Style.underline_color), carried per cell
# because the rule under a glyph can be a different color from the glyph.
Cell = tuple


def blank_cell(fg=None, bg=None, attr: int = 0, ul=None) -> Cell:
    return (" ", fg, bg, attr, ul)


def _blank_like(cell, fg=None, bg=None, attr: int = 0, ul=None) -> Cell:
    """A blank in ``cell``'s colours - the half of a wide glyph left when the
    other half is drawn over - or in the given ones when it has none."""
    if isinstance(cell, tuple):
        return (" ", cell[1], cell[2], cell[3], cell[4] if len(cell) > 4 else None)
    return blank_cell(fg, bg, attr, ul)


class VTGrid:
    """A screen-sized cell buffer that can emit the VT needed to turn the last
    frame it rendered into the current one.

    Coordinates are base units (character cells), origin top-left, matching the
    Backend surface. Nothing here is Windows-specific.
    """

    def __init__(self, width: int, height: int) -> None:
        self._w = max(1, int(width))
        self._h = max(1, int(height))
        self._buf: list[list[Cell]] = []
        self._prev: list[list[Cell]] = []
        self._clip_stack: list[tuple[int, int, int, int]] = []
        # Overlay watchers: see watch_rect. Empty on all but the frames that
        # draw an inline image, which is what keeps the cost of carrying them
        # off every other frame.
        self._watch: list[list] = []
        self._watch_y0 = self._watch_y1 = 0
        #: 24 sends truecolor; 256 or 16 sends palette indices (_vt_color).
        self.color_depth = 24
        self.reset()

    # --- geometry ------------------------------------------------------------

    @property
    def size(self) -> tuple[int, int]:
        return (self._w, self._h)

    def reset(self) -> None:
        """Drop both buffers and force the next render to paint every cell."""
        self._buf = [[blank_cell() for _ in range(self._w)] for _ in range(self._h)]
        # A previous frame of None never equals a real cell, so the first render
        # after a reset repaints everything — which is what a freshly opened or
        # just-resized screen needs.
        self._prev = [[None] * self._w for _ in range(self._h)]
        self._clip_stack.clear()
        self._drop_watches()

    def resize(self, width: int, height: int) -> bool:
        """Adopt a new size, repainting fully on the next render. Returns whether
        anything actually changed."""
        width, height = max(1, int(width)), max(1, int(height))
        if (width, height) == (self._w, self._h):
            return False
        self._w, self._h = width, height
        self.reset()
        return True

    # --- clipping ------------------------------------------------------------

    def push_clip(self, x: float, y: float, w: float, h: float) -> None:
        x0, y0 = round(x), round(y)
        x1, y1 = round(x + w), round(y + h)
        if self._clip_stack:
            px0, py0, px1, py1 = self._clip_stack[-1]
            x0, y0 = max(x0, px0), max(y0, py0)
            x1, y1 = min(x1, px1), min(y1, py1)
        self._clip_stack.append((x0, y0, x1, y1))

    def pop_clip(self) -> None:
        if self._clip_stack:
            self._clip_stack.pop()

    def current_clip(self) -> tuple[int, int, int, int] | None:
        """The active clip rect, or None when nothing is clipped. Exposed for
        content the grid does not own — an inline image is painted over the
        cells rather than into them, so the backend has to apply the clip to it
        by hand."""
        return self._clip_stack[-1] if self._clip_stack else None

    def _clip(self) -> tuple[int, int, int, int]:
        if self._clip_stack:
            x0, y0, x1, y1 = self._clip_stack[-1]
            return (max(0, x0), max(0, y0), min(self._w, x1), min(self._h, y1))
        return (0, 0, self._w, self._h)

    # --- drawing -------------------------------------------------------------

    def clear(self, fg=None, bg=None) -> None:
        """Blank every cell to the given background. The clip stack is dropped
        and so are the overlay watchers: a frame starts unclipped and with
        nothing drawn over anything."""
        self._clip_stack.clear()
        self._drop_watches()
        cell = blank_cell(fg, bg)
        for row in self._buf:
            for x in range(self._w):
                row[x] = cell

    def _break_wide_at(self, row: list[Cell], x: int, fg, bg, attr, ul=None) -> None:
        """Make column ``x`` safe to write into.

        Writing over half of a wide glyph would leave the other half stranded —
        a lead with nothing to advance across, or a trail with no glyph that owns
        it. The half left becomes a blank in the glyph's own colours, not the
        writer's: it is outside what is being drawn, so a popup's edge or a
        shadow over half of a wide glyph spread one cell past itself in its own
        colour (xefm#1019). This is the whole of the orphan handling; the curses
        backend needs a side table (``_wide_lead``) for the same job because its
        buffer cannot say which cells belong together.
        """
        if not 0 <= x < self._w:
            return
        if row[x] is _TRAIL:
            # x is the trail half; its lead sits immediately left.
            if x - 1 >= 0:
                row[x - 1] = _blank_like(row[x - 1], fg, bg, attr, ul)
        elif x + 1 < self._w and row[x + 1] is _TRAIL:
            # x is a lead half; the trail to its right loses its owner.
            row[x + 1] = _blank_like(row[x], fg, bg, attr, ul)

    def draw_text(self, x: float, y: float, text: str, fg=None, bg=None, attr: int = 0, ul=None) -> None:
        """Place ``text`` with its left edge at column ``x`` on row ``y``.

        Advances by DISPLAY WIDTH, not character count, so a wide glyph consumes
        the two columns it will actually occupy on screen.
        """
        x, y = round(x), round(y)
        if not 0 <= y < self._h:
            return
        cx0, cy0, cx1, cy1 = self._clip()
        if not cy0 <= y < cy1:
            return
        row = self._buf[y]
        col = x
        for glyph in glyph_runs(text):
            if glyph < " " or glyph == "\x7f":
                # A control character is no glyph: written to the terminal, a
                # tab moves the cursor over cells it leaves as they were (the
                # last frame's text showed through, the rest of the line ran
                # on past its place - xefm#1019) and an ESC starts a sequence.
                # It takes its one cell as a blank.
                glyph = " "
            w = display_width(glyph)
            if w <= 0:
                # A combining mark or zero-width joiner that glyph_runs did not
                # fold into its base; it owns no column of its own.
                continue
            if col >= cx1 or col >= self._w:
                break
            # A glyph straddling the right clip edge would spill a half-drawn
            # cell past it; stop rather than paint into the neighbour.
            if col + w > cx1:
                break
            if col >= cx0 and col >= 0:
                self._break_wide_at(row, col, fg, bg, attr, ul)
                if w == 2:
                    self._break_wide_at(row, col + 1, fg, bg, attr, ul)
                row[col] = (glyph, fg, bg, attr, ul)
                if w == 2 and col + 1 < self._w:
                    row[col + 1] = _TRAIL
            col += w
        # What the overlay watchers need: the span this run actually wrote. It
        # is read off the loop rather than tracked inside it — a run is
        # contiguous, so it starts at the first column not clipped away and ends
        # wherever the cursor stopped — which keeps the cost of watching out of
        # the hot loop entirely, and off every frame that draws no picture.
        if self._watch and self._watch_y0 <= y < self._watch_y1:
            lo = max(x, cx0, 0)
            if col > lo:
                self._mark(y, lo, col)

    def fill_rect(self, x: float, y: float, w: float, h: float, fg=None, bg=None,
                  attr: int = 0, ul=None) -> None:
        x, y, w, h = round(x), round(y), round(w), round(h)
        if w <= 0 or h <= 0:
            return
        run = " " * w
        for row in range(h):
            self.draw_text(x, y + row, run, fg, bg, attr, ul)

    def cell_at(self, x: int, y: int) -> Cell | None:
        """The cell at (x, y), or None outside the grid. ``_TRAIL`` means the
        column is the right half of the wide glyph to its left."""
        if 0 <= x < self._w and 0 <= y < self._h:
            return self._buf[y][x]
        return None

    def rect_is_dirty(self, x: int, y: int, w: int, h: int) -> bool:
        """Whether the next render will re-send any cell in this rect.

        Asked about an inline image's footprint: the pixels sit on top of the
        cells, so re-sending any of those cells as text paints over the picture.
        An unchanged placement would otherwise never be re-transmitted and the
        image would simply vanish — which is what happens to an ImageButton when
        a click restyles the cells beneath it.
        """
        for row in range(max(0, y), min(y + h, self._h)):
            cur, prev = self._buf[row], self._prev[row]
            for col in range(max(0, x), min(x + w, self._w)):
                if cur[col] != prev[col]:
                    return True
        return False

    def invalidate(self, x: int, y: int, w: int, h: int) -> None:
        """Force the cells in this rect to be re-sent by the next render, even if
        they did not change.

        Used to erase something painted over the grid out of band — an inline
        image — on a protocol with no delete verb: the covered cells are re-sent
        as text, which overwrites the pixels. The curses backend has to repaint
        the WHOLE screen for this (``redrawwin``), because its diff is ncurses'
        and it cannot mark a region; here the previous frame is ours to edit, so
        only the image's own footprint is paid for.
        """
        for row in range(max(0, y), min(y + h, self._h)):
            prev = self._prev[row]
            for col in range(max(0, x), min(x + w, self._w)):
                prev[col] = None

    def set_cell(self, x: int, y: int, cell: Cell) -> None:
        """Replace one cell outright, keeping whatever width relationship it
        already had. Used by effects that recolor what is already drawn (a modal
        scrim, a fade) rather than drawing over it — the grid is the authoritative
        record of what each cell shows, so they can read it back."""
        if 0 <= x < self._w and 0 <= y < self._h and self._buf[y][x] is not _TRAIL:
            self._buf[y][x] = cell

    def snapshot(self) -> list[str]:
        """The grid as text, one string per row, for tests and diagnostics. A
        wide glyph appears once, at its lead column, so a row's string is its
        glyph sequence rather than a column-aligned rendering."""
        out = []
        for row in self._buf:
            out.append("".join(c[0] for c in row if c is not _TRAIL))
        return out

    # --- overlay watching ----------------------------------------------------
    #
    # An inline image is painted OVER the grid, out of band, rather than into
    # it — so the grid is the only thing that can say what landed on top of it
    # afterwards. A watcher records exactly that: from the moment it is opened,
    # every cell written inside its rect is marked, and visible_rects reports
    # what is left. The backend then draws only those parts of the picture, and
    # a dialog opened over an image occludes it the same way it would on a
    # compositing backend — by being drawn later, not by carrying a z-order the
    # backend would have to be told about.
    #
    # Only draw_text marks. set_cell does not: it re-tints a cell that is
    # already there (a scrim, a fade) rather than putting new content in it, and
    # a terminal cannot tint pixels — so a dimmed modal leaves the picture
    # bright underneath instead of erasing it, which is the better of the two
    # approximations available.

    def _drop_watches(self) -> None:
        self._watch = []
        self._watch_y0 = self._watch_y1 = 0

    def watch_rect(self, x: int, y: int, w: int, h: int) -> int:
        """Start recording which cells are written inside this rect from here
        on, and return the token that reads the result back."""
        x, y, w, h = int(x), int(y), int(w), int(h)
        # Mask rows are allocated on the first mark, so a picture nothing is
        # drawn over costs one list entry and no per-row storage at all.
        self._watch.append([x, y, w, h, None])
        if len(self._watch) == 1:
            self._watch_y0, self._watch_y1 = y, y + h
        else:
            self._watch_y0 = min(self._watch_y0, y)
            self._watch_y1 = max(self._watch_y1, y + h)
        return len(self._watch) - 1

    def _mark(self, y: int, x0: int, x1: int) -> None:
        for watch in self._watch:
            wx, wy, ww, wh = watch[0], watch[1], watch[2], watch[3]
            if not wy <= y < wy + wh:
                continue
            c0, c1 = max(x0, wx), min(x1, wx + ww)
            if c0 >= c1:
                continue
            mask = watch[4]
            if mask is None:
                mask = watch[4] = [bytearray(ww) for _ in range(wh)]
            mask[y - wy][c0 - wx:c1 - wx] = b"\x01" * (c1 - c0)

    def visible_rects(self, token: int) -> list[tuple[int, int, int, int]]:
        """The watched rect minus every cell written since it was opened, as
        rectangles.

        Nothing drawn over it gives back the rect itself — the same single box
        the caller started with, so the untouched case costs nothing downstream
        either. A dialog in the middle gives four: the bands above and below it,
        and the columns either side.
        """
        if not 0 <= token < len(self._watch):
            return []
        x, y, w, h, mask = self._watch[token]
        if w <= 0 or h <= 0:
            return []
        if mask is None:
            return [(x, y, w, h)]
        # Per row, the runs of columns still showing; then rows whose runs are
        # identical merge into one band, which is what turns a hole in the
        # middle into four rectangles rather than one per row.
        rows: list[tuple[tuple[int, int], ...]] = []
        for r in range(h):
            bits = mask[r]
            runs: list[tuple[int, int]] = []
            col = 0
            while col < w:
                if bits[col]:
                    col += 1
                    continue
                start = col
                while col < w and not bits[col]:
                    col += 1
                runs.append((start, col))
            rows.append(tuple(runs))
        out: list[tuple[int, int, int, int]] = []
        top = 0
        while top < h:
            runs = rows[top]
            end = top + 1
            while end < h and rows[end] == runs:
                end += 1
            for c0, c1 in runs:
                out.append((x + c0, y + top, c1 - c0, end - top))
            top = end
        return out

    # --- output --------------------------------------------------------------

    def render(self) -> str:
        """The VT that turns the last rendered frame into the current one.

        Only changed spans are addressed, each with an absolute cursor position,
        so nothing that happens inside one span can shift another — the drift
        that forces the curses backend to defer emoji to a second pass cannot
        arise here.
        """
        parts: list[str] = []
        append = parts.append
        # One tuple comparison per cell, not three. Splitting the pen into three
        # locals to avoid the allocation was measurably SLOWER: every change then
        # rebuilds two tuples to hand to _sgr_delta anyway, and pays three
        # comparisons instead of one C-level tuple compare.
        pen = None  # a frame cannot assume what the terminal is already holding
        depth = self.color_depth
        reduce = None if depth == 24 else reduce_pen
        for y in range(self._h):
            cur, prev = self._buf[y], self._prev[y]
            if cur == prev:
                continue
            for x0, x1 in self._dirty_spans(cur, prev):
                append(f"\x1b[{y + 1};{x0 + 1}H")
                reanchor = False
                for x in range(x0, x1):
                    cell = cur[x]
                    if cell is _TRAIL:
                        # The lead already moved the cursor across this column.
                        continue
                    glyph, fg, bg, attr, ul = cell
                    if reanchor:
                        # Put the cursor back where WE believe it is, because the
                        # glyph just emitted is one whose width the terminal may
                        # not agree about (see below). Without this the
                        # disagreement propagates: every glyph after it lands a
                        # column off, and a later partial repaint — which does
                        # address absolutely — then overwrites a neighbour,
                        # doubling a character.
                        append(f"\x1b[{y + 1};{x + 1}H")
                        reanchor = False
                    if reduce is None:
                        style = (fg, bg, attr, ul)
                    else:
                        # Palette indices instead of RGB, compared as such, so
                        # two colors that land on one index cost no SGR. No
                        # underline color: the terminals that draw one (SGR 58)
                        # all show truecolor anyway.
                        fi, bi = reduce(fg, bg, depth, not is_block_element(glyph))
                        style = (fi, bi, attr, None)
                    if style != pen:
                        append(_sgr_delta(style, pen))
                        pen = style
                    if is_widened(glyph):
                        # Two columns here, one to a terminal (set_wide_chars):
                        # the font draws the glyph across both while the
                        # terminal moves on after one. Blank the second column
                        # first, then draw the glyph, so the spill lands on a
                        # space rather than on whatever stood there. In that
                        # order it also holds on a terminal set to count
                        # Ambiguous as wide: the glyph covers the blank itself.
                        append(f"\x1b[{y + 1};{x + 2}H \x1b[{y + 1};{x + 1}H")
                        append(glyph)
                        reanchor = True
                        continue
                    append(glyph)
                    # Emoji are the glyphs terminals disagree about. A base in
                    # the emoji planes is drawn two columns wide everywhere, but
                    # a legacy symbol promoted by a variation selector (U+2328
                    # KEYBOARD + U+FE0F) is two columns to this width model and
                    # one to several terminals, VS Code's among them. Rather than
                    # try to predict which table a terminal carries — the guess
                    # that cannot be won — the cursor is simply re-stated
                    # afterwards, so a wrong guess costs that one cell and
                    # nothing downstream. CJK is deliberately not re-anchored:
                    # every terminal counts it as two columns, so it cannot
                    # drift, and the escape would be pure overhead on the text
                    # that needs it least.
                    if is_emoji_glyph(glyph):
                        reanchor = True
        if parts:
            parts.append("\x1b[0m")
        return "".join(parts)

    def flip(self) -> None:
        """Adopt the current frame as the baseline for the next diff."""
        self._prev = [row[:] for row in self._buf]

    def _dirty_spans(self, cur: list[Cell], prev: list[Cell]) -> Iterator[tuple[int, int]]:
        """Half-open [start, end) column ranges that need re-sending.

        A span is widened to whole glyphs at both ends: starting on a trail cell
        would put the cursor mid-glyph, and ending on a lead would emit a glyph
        whose second column the terminal writes anyway.
        """
        x = 0
        w = self._w
        while x < w:
            if cur[x] == prev[x]:
                x += 1
                continue
            start = x
            # Never begin mid-glyph: step back onto the lead that owns this cell.
            if cur[start] is _TRAIL and start > 0:
                start -= 1
            end = x
            while end < w and cur[end] != prev[end]:
                end += 1
            # A wide glyph at the last changed column owns the column after it.
            if end < w and cur[end] is _TRAIL:
                end += 1
            yield (start, end)
            x = end


_ATTR_CODES: tuple[tuple[int, str], ...] = (
    (1, "1"),   # BOLD
    (2, "4"),   # UNDERLINE
    (4, "7"),   # REVERSE
    (8, "2"),   # DIM
    (16, "5"),  # BLINK
    (32, "3"),  # ITALIC
    (64, "9"),  # STRIKETHROUGH
)


@lru_cache(maxsize=8192)
def _color_code(color, layer: int) -> str:
    """The SGR parameter selecting ``color`` on ``layer`` (38 fg / 48 bg), or the
    terminal default (39 / 49) for None. An int is a palette index (0-15 as
    the ANSI codes, 16-255 as ``38;5;n``); an RGB tuple goes out as truecolor. Cached because an animated background
    revisits the same colors constantly and this would otherwise rebuild the
    same string thousands of times a frame."""
    if color is None:
        return "39" if layer == 38 else "49"
    if type(color) is int:
        # A palette index, from a reduced color depth (_vt_color.reduce_pen).
        if color < 8:
            return str((30 if layer == 38 else 40) + color)
        if color < 16:
            return str((90 if layer == 38 else 100) + color - 8)
        return f"{layer};5;{color}"
    return f"{layer};2;{color[0]};{color[1]};{color[2]}"


@lru_cache(maxsize=8192)
def _underline_code(color) -> str:
    """The SGR parameter coloring the underline rule.

    Written in the SUB-PARAMETER form — ``58:2::r:g:b``, one parameter with
    colon-separated parts — not ``58;2;r;g;b``: a terminal that PARSES
    sub-parameters and does not implement 58 discards the parameter whole, so
    the colon form costs the color and keeps the underline, while with semicolons
    that same terminal reads the leftovers as codes of their own and applies
    ``2`` (dim) plus three stray colors. The empty part after ``2`` is the
    color-space id ITU-T T.416 puts there, which every implementation leaves
    blank.

    That safety holds only where sub-parameters are parsed at all. A terminal
    that does not parse them may abandon the WHOLE sequence at the first colon —
    macOS Terminal.app does, losing the underline attribute and the colors sent
    with it (xefm#350) — which is why the caller sends this only to terminals
    known to IMPLEMENT colored underlines, a strictly smaller set than the ones
    that would merely tolerate the parameter: see
    ``vt_backend._supports_underline_color``.

    There is no counterpart for "back to the default rule color" (59) because
    nothing needs one: a pen carrying no underline color is established from a
    reset, which restores it along with everything else.
    """
    return f"58:2::{color[0]}:{color[1]}:{color[2]}"


@lru_cache(maxsize=8192)
def _sgr(fg, bg, attr: int, ul=None) -> str:
    """One SGR sequence establishing exactly this pen, built from a reset.

    Used whenever the previous pen is unknown or its ATTRIBUTES differ: clearing
    an attribute means modelling which of them each terminal clears together,
    and getting that wrong leaves stray bold or reverse smeared across a row.
    A reset is unambiguous everywhere.
    """
    codes = ["0"]
    for flag, code in _ATTR_CODES:
        if attr & flag:
            codes.append(code)
    if fg is not None:
        codes.append(_color_code(fg, 38))
    if bg is not None:
        codes.append(_color_code(bg, 48))
    # The reset this is built from already restored the default underline color,
    # so 59 is never worth emitting here — only an explicit color is.
    if ul is not None:
        codes.append(_underline_code(ul))
    return "\x1b[" + ";".join(codes) + "m"


def _sgr_delta(new: tuple, old: tuple | None) -> str:
    """Only what actually changed between two pens.

    A full reset per cell costs about 37 bytes, which is invisible on ordinary
    UI — long runs share a pen and emit nothing — and ruinous on a gradient or
    animated background, where every cell carries a distinct color and there are
    no runs at all. A 200x50 frame of those was 377KB, enough to stall the app
    at any animation rate. Emitting just the changed component roughly halves it,
    and colors go out as truecolor either way, so a theme still renders as
    authored rather than snapped to the ~220 palette entries curses is limited
    to.

    Attributes still force the full reset (see _sgr): they are the part a delta
    cannot express safely.
    """
    if old is None:
        return _sgr(*new)
    new_fg, new_bg, new_attr, new_ul = new
    old_fg, old_bg, old_attr, old_ul = old
    if new_attr != old_attr or new_ul != old_ul:
        # The underline color goes with the attributes rather than with fg/bg: it
        # is what a reset clears, and expressing its "off" state as a delta means
        # trusting every terminal's handling of 59 — exactly the per-terminal
        # modelling this function refuses to do.
        return _sgr(*new)
    # Spelled out per case rather than accumulated into a list and joined: this
    # runs once per changed cell, and on an animated background that is every
    # cell of every frame, where building and joining a two-element list costs
    # more than the branch does.
    if new_fg == old_fg:
        if new_bg == old_bg:
            return ""
        return "\x1b[" + _color_code(new_bg, 48) + "m"
    if new_bg == old_bg:
        return "\x1b[" + _color_code(new_fg, 38) + "m"
    return "\x1b[" + _color_code(new_fg, 38) + ";" + _color_code(new_bg, 48) + "m"
