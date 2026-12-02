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


def changed_rows(old: list, new: list) -> "list[tuple[int, int]] | None":
    """The rows (``[(first, end), ...]``, merged) where ``new`` may draw
    differently from ``old``, or None when the other commands differ and the
    whole view must be drawn."""
    last, split = _last[0]
    o_rows, o_rest = split if last is old else bands_of(old)
    split = bands_of(new)
    n_rows, n_rest = split
    _last[0] = (new, split)
    if o_rest != n_rest:
        return None
    dirty = sorted(r for r in o_rows.keys() | n_rows.keys() if o_rows.get(r) != n_rows.get(r))
    bands: list[tuple[int, int]] = []
    for r in dirty:
        if bands and bands[-1][1] == r:
            bands[-1] = (bands[-1][0], r + 1)
        else:
            bands.append((r, r + 1))
    return bands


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
