"""Which rows of a display list drew differently from the last one: for the
pixel backends that keep their last frame's pixels (macOS's layer-backed view,
Windows's UI bitmap) and redraw only the rows a frame changed (xefm#1034).

A text or fill command belongs to the base-unit rows its rectangle covers;
every other command (clips, groups, images, shapes) to all of them. Where the
other commands are the same in both lists, in order, a row whose own commands
are the same, in order and in the same place among the others, is painted
exactly as before - replaying a band draws every command that touches it, in
list order, so a partial and a full repaint agree inside it.
"""

from __future__ import annotations

import math
import os

#: ``PUIKIT_FULL_REDRAW=1``: every frame repaints the whole view, for telling
#: whether a drawing fault comes from the partial redraw.
FULL_REDRAW = os.environ.get("PUIKIT_FULL_REDRAW") == "1"
#: ``PUIKIT_NO_MOVES=1``: a scroll draws its rows rather than moving their
#: pixels (changed_rows_moving), likewise for telling a fault's source.
NO_MOVES = os.environ.get("PUIKIT_NO_MOVES") == "1"


def bands_of(commands: list) -> "tuple[dict[int, list], list]":
    """A display list split into the text and fill commands of each row, in
    order, and every other command. Each row command is preceded by how many
    other commands came before it, so a row reads as changed when its
    commands moved across a clip or a group."""
    rows: dict[int, list] = {}
    rest: list = []
    floor, ceil = math.floor, math.ceil
    for command in commands:
        kind = command[0]
        if kind == "text":
            y = command[2]
            top, end = floor(y), ceil(y + 1)
        elif kind == "fill":
            y = command[2]
            top, end = floor(y), ceil(y + command[4])
        else:
            rest.append(command)
            continue
        at = len(rest)
        for r in range(top, end):
            band = rows.get(r)
            if band is None:
                rows[r] = [at, command]
            else:
                band.append(at)
                band.append(command)
    return rows, rest


#: ``(list, split)``: the last list changed_rows split. The next frame's
#: ``old`` is this frame's ``new``, so each list is split once. One slot,
#: swapped whole, so a reader on another thread never pairs a list with
#: another list's split.
_last: list = [(None, None)]


def _diff(old: list, new: list) -> "tuple[dict, dict, list[tuple[int, int]] | None]":
    """The two lists' rows and the merged changed rows, or None for them
    when the other commands differ."""
    last, split = _last[0]
    o_rows, o_rest = split if last is old else bands_of(old)
    split = bands_of(new)
    n_rows, n_rest = split
    _last[0] = (new, split)
    if o_rest != n_rest:
        return o_rows, n_rows, None
    dirty = sorted(r for r in o_rows.keys() | n_rows.keys() if o_rows.get(r) != n_rows.get(r))
    return o_rows, n_rows, _merge(dirty)


def _merge(rows: "list[int]") -> "list[tuple[int, int]]":
    bands: list[tuple[int, int]] = []
    for r in rows:
        if bands and bands[-1][1] == r:
            bands[-1] = (bands[-1][0], r + 1)
        else:
            bands.append((r, r + 1))
    return bands


def changed_rows(old: list, new: list) -> "list[tuple[int, int]] | None":
    """The rows (``[(first, end), ...]``, merged) where ``new`` may draw
    differently from ``old``, or None when the other commands differ and the
    whole view must be drawn."""
    return _diff(old, new)[2]


#: The fewest lines worth moving rather than drawing.
MIN_MOVE_LINES = 4


def _lines_of(commands: list) -> "tuple[dict[float, tuple], list]":
    """A display list's text and fill commands at most a row tall, grouped by
    their top (a line: a terminal's or a list's row, wherever its grid sits)
    with the top taken out, so a line drawn lower reads the same; and every
    taller text or fill (a pane's fill) as it is. Each with the count of other
    commands before it, as in bands_of."""
    lines: dict = {}
    tall: list = []
    at = 0
    for command in commands:
        kind = command[0]
        if kind == "text":
            h = 1.0
        elif kind == "fill":
            h = command[4]
        else:
            at += 1
            continue
        if h > 1.0:
            tall.append((at, command))
            continue
        y = round(command[2], 6)   # a grid's rows are origin + i * pitch, in floats
        line = lines.get(y)
        entry = (at, command[:2] + (0.0,) + command[3:])
        if line is None:
            lines[y] = [entry]
        else:
            line.append(entry)
    return {y: tuple(v) for y, v in lines.items()}, tall


#: ``(list, lines)``: the last list _lines_of split, as _last.
_last_lines: list = [(None, None)]


def changed_rows_moving(old: list, new: list, view_rows: float, unit_px: float = 1.0
                        ) -> "tuple[list[tuple[int, int]] | None, list[tuple[float, float, float]]]":
    """changed_rows, for a backend that can move pixels: ``(bands, moves)``.

    When most rows changed because their lines moved up or down (a terminal
    or a list scrolled), ``moves`` holds ``(top, bottom, shift)`` in base
    units: what ``new`` draws in ``top..bottom`` is what ``old`` drew in
    ``top + shift .. bottom + shift``, so those pixels can be moved rather than
    drawn. A shift is taken only when it is whole pixels (``unit_px``: pixels
    per base unit). ``bands`` are then the rows still to draw: those that
    changed otherwise, and the rows at and around the block's edges, where a
    glyph's overhang or a shadow crosses from what did not move along.
    Without a move it is changed_rows' answer and ``moves`` is empty."""
    o_rows, n_rows, bands = _diff(old, new)
    if bands is None or not mostly(bands, view_rows) or FULL_REDRAW or NO_MOVES:
        return bands, []
    last, split = _last_lines[0]
    o_lines, o_tall = split if last is old else _lines_of(old)
    n_lines, n_tall = split = _lines_of(new)
    _last_lines[0] = (new, split)
    if o_tall != n_tall:
        return bands, []
    where: dict = {}
    for y, sig in o_lines.items():
        where.setdefault(sig, []).append(y)
    votes: dict = {}
    for y, sig in n_lines.items():
        if o_lines.get(y) != sig:
            for oy in where.get(sig, ()):
                d = round(oy - y, 6)
                votes[d] = votes.get(d, 0) + 1
    if not votes:
        return bands, []
    shift = round(max(votes, key=votes.get), 6)
    shift_px = shift * unit_px
    if abs(shift_px - round(shift_px)) > 1e-3:
        return bands, []
    # The longest run of consecutive lines of new that old drew shifted, with
    # old drawing nothing else in between.
    n_ys = sorted(n_lines)
    o_ys = sorted(o_lines)
    best: "tuple[int, int]" = (0, 0)
    start = None
    for i in range(len(n_ys) + 1):
        ok = i < len(n_ys) and o_lines.get(round(n_ys[i] + shift, 6)) == n_lines[n_ys[i]]
        if ok and start is not None:
            # nothing of old between the previous line's source and this one's
            lo, hi = round(n_ys[i - 1] + shift, 6), round(n_ys[i] + shift, 6)
            ok = not any(lo < oy < hi for oy in o_ys)
            if not ok:
                if i - start > best[1] - best[0]:
                    best = (start, i)
                start = i
                continue
        if ok and start is None:
            start = i
        elif not ok and start is not None:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    first, end = best
    if end - first < MIN_MOVE_LINES:
        return bands, []
    top = n_ys[first]
    bottom = n_ys[end - 1] + 1.0
    # A taller fill must cover the block and its source alike, or neither.
    lo, hi = min(top, top + shift), max(bottom, bottom + shift)
    for _at, command in n_tall:
        y0, y1 = command[2], command[2] + command[4]
        if not (y0 <= lo and y1 >= hi) and not (y1 <= lo or y0 >= hi):
            return bands, []
    # So must everything else drawn there (the same in both lists, or
    # _diff gave up): moved along, a badge, an image, a cursor or a shadow
    # that stays put would leave its copy a row off.
    if not all(_moves_alike(command, lo, hi, unit_px) for command in _last[0][1][1]):
        return bands, []
    floor, ceil = math.floor, math.ceil
    inner = range(floor(top) + 2, ceil(bottom) - 2)     # rows the move alone gets right
    redraw = {r for r in o_rows.keys() | n_rows.keys()
              if r not in inner and o_rows.get(r) != n_rows.get(r)}
    redraw |= {floor(top) - 1, floor(top), floor(top) + 1,
               ceil(bottom) - 2, ceil(bottom) - 1, ceil(bottom)}
    # Moving is worth it while it spares any rows: a frame that falls back to
    # drawing everything costs most when it is already slow (a drop shadow),
    # and the frames that pile up behind it then differ by more, and fall
    # back too.
    rows = math.ceil(view_rows)
    redraw = sorted(r for r in redraw if -1 <= r <= rows)
    if len(redraw) >= rows - 1:
        return bands, []
    return _merge(redraw), [(top, bottom, shift)]


#: Pixels a drawn shape's edge can reach past its rectangle (antialiasing),
#: and a drop shadow past its caster's (the backends blur about 8 px, 8 down).
_EDGE_PX = 1.0
_SHADOW_PX = 32.0


def _moves_alike(command: tuple, lo: float, hi: float, unit_px: float) -> bool:
    """Whether ``command``, not moving, draws the rows ``lo .. hi`` the same
    after they move up or down: it stays clear of them, or covers them top
    to bottom with what does not change down its length - a fill or a scrim,
    a frame whose top and bottom sides and corners lie outside, a clip whose
    top and bottom do. A whole-width move leaves what is beside it alone
    only when what is beside it is like that too."""
    kind = command[0]
    if kind in ("clip_pop", "group_begin", "group_end"):
        return True
    if kind == "clip_push":
        y0, y1 = command[2], command[2] + command[4]
        return y1 <= lo or y0 >= hi or (y0 <= lo and y1 >= hi)
    if kind in ("fill", "dim"):
        y0, y1 = command[2], command[2] + command[4]
        return y1 <= lo or y0 >= hi or (y0 <= lo and y1 >= hi)
    edge = _EDGE_PX / unit_px
    if kind in ("box", "round_rect"):
        y0, y1 = command[2], command[2] + command[4]
        hints = command[-1] if isinstance(command[-1], dict) else {}
        side = float(hints.get("line_width", 1.0))
        if kind == "round_rect":
            r = command[5]
            side += (command[4] * unit_px / 2.0) if r is None else r
        side = side / unit_px + edge
        return y1 + edge <= lo or y0 - edge >= hi or (y0 + side <= lo and y1 - side >= hi)
    if kind == "scrollbar":
        y0, y1 = command[2], command[2] + (1.0 if command[7] == "horizontal" else command[3])
    elif kind == "shadow":
        pad = _SHADOW_PX / unit_px
        y0, y1 = command[2] - pad, command[2] + command[4] + pad
    elif kind in ("check", "chevron"):
        y0, y1 = command[2], command[2] + command[4]
    elif kind == "image" and "h" in command[4]:
        y0, y1 = command[2], command[2] + command[4]["h"]
    else:
        return False    # an image of its own size, or a command not known here
    return y1 + edge <= lo or y0 - edge >= hi


#: Stands where pick() left commands out: draws nothing, but ends a run of
#: text as what it replaces did (the drop shadow groups consecutive text).
RUN_BREAK = ("run_break",)


def pick(commands: list, rows: "list[tuple[float, float]]") -> list:
    """The commands a pass drawing only ``rows`` draws (those skips() keeps),
    in order, with RUN_BREAK where any were left out, so text that was not
    consecutive does not become so."""
    out: list = []
    dropped = False
    for command in commands:
        if skips(command, rows):
            dropped = True
            continue
        if dropped:
            if out and out[-1] is not RUN_BREAK:
                out.append(RUN_BREAK)
            dropped = False
        out.append(command)
    return out


def mostly(bands: "list[tuple[int, int]]", rows: float) -> bool:
    """Whether ``bands`` cover most of a view ``rows`` high: drawing it all
    then costs less than clipping to them (a terminal's scroll changes every
    row)."""
    return sum(end - top for top, end in bands) > 0.75 * rows


def skips(command: tuple, rows: "list[tuple[float, float]]") -> bool:
    """Whether a pass drawing only ``rows`` (base units) leaves ``command``
    out: a text or fill command that touches none of them."""
    kind = command[0]
    if kind != "text" and kind != "fill":
        return False
    top = command[2]
    end = top + (1 if kind == "text" else command[4])
    for r0, r1 in rows:
        if top < r1 and end > r0:
            return False
    return True
