"""changed_rows_moving: a scrolled list moves its pixels instead of drawing
every row again (xefm#1034)."""

from puikit.backends import _dirty_rows as dr

ROWS = 20


def _text(y, s, x=0.0):
    return ("text", x, y, s, None)


def _fill(y, h, x=0.0, w=80.0):
    return ("fill", x, y, w, h, (0, 0, 0))


def _lines(start, rows=ROWS, oy=0.0):
    return [_text(oy + r, f"line {start + r}") for r in range(rows)]


def setup_function():
    dr._last[0] = (None, None)


def _redrawn(bands):
    return {r for a, b in bands for r in range(a, b)}


def test_a_scroll_by_one_moves_the_rest_and_draws_the_new_line():
    bands, moves = dr.changed_rows_moving(_lines(0), _lines(1), ROWS)
    assert moves == [(0.0, ROWS - 1.0, 1.0)]
    assert ROWS - 1 in _redrawn(bands)              # the new line
    assert len(_redrawn(bands)) < ROWS / 2


def test_a_scroll_up_shifts_the_other_way():
    _bands, moves = dr.changed_rows_moving(_lines(5), _lines(3), ROWS)
    assert moves == [(2.0, float(ROWS), -2.0)]


def test_a_grid_off_the_rows_still_moves():
    # A full-screen terminal is centred: its lines sit between base rows.
    _bands, moves = dr.changed_rows_moving(_lines(0, oy=0.4), _lines(1, oy=0.4), ROWS + 1)
    assert moves == [(0.4, ROWS - 1 + 0.4, 1.0)]


def test_a_shift_of_part_of_a_pixel_is_not_moved():
    _bands, moves = dr.changed_rows_moving(_lines(0), _lines(1), ROWS, unit_px=15.5)
    assert moves == []


def test_a_fill_covering_both_alike_does_not_stop_the_move():
    pane = _fill(0.0, float(ROWS))
    _bands, moves = dr.changed_rows_moving([pane] + _lines(0), [pane] + _lines(1), ROWS)
    assert moves == [(0.0, ROWS - 1.0, 1.0)]


def test_a_fill_across_the_block_edge_stops_it():
    box = _fill(8.0, 4.0, x=10.0, w=5.0)            # a box that stays put
    bands, moves = dr.changed_rows_moving(_lines(0) + [box], _lines(1) + [box], ROWS)
    assert moves == []


def test_unrelated_changes_draw_as_before():
    old = _lines(0)
    new = [_text(float(r), f"other {r}") for r in range(ROWS)]
    bands, moves = dr.changed_rows_moving(old, new, ROWS)
    assert moves == []


def test_a_small_change_never_moves():
    old = _lines(0)
    new = list(old)
    new[3] = _text(3.0, "edited")
    bands, moves = dr.changed_rows_moving(old, new, ROWS)
    assert moves == [] and bands == [(3, 4)]


def test_pick_keeps_text_that_was_apart_apart():
    a, far, b = _text(1.0, "a"), _fill(9.0, 1.0), _text(1.0, "b")
    assert dr.pick([a, far, b], [(0.0, 3.0)]) == [a, dr.RUN_BREAK, b]
    assert dr.pick([a, b], [(0.0, 3.0)]) == [a, b]


# What else is drawn where the block and its source are: the same in both
# lists, so it does not move, and a move must leave it as it is.

def _moved_with(extra):
    return dr.changed_rows_moving(_lines(0) + extra, _lines(1) + extra, ROWS, unit_px=19.0)[1]


def test_a_badge_over_the_lines_stops_the_move():
    assert _moved_with([("round_rect", 10, 8, 10, 2, None, None, {"fill": True})]) == []


def test_an_image_over_the_lines_stops_the_move():
    assert _moved_with([("image", 10, 8, "icon", {"w": 2, "h": 1})]) == []
    assert _moved_with([("image", 10, 8, "icon", {})]) == []     # its size unknown here


def test_a_shadow_reaching_the_lines_stops_the_move():
    assert _moved_with([("shadow", 10, -3, 10, 2, None, None, None)]) == []


def test_a_clip_ending_among_the_lines_stops_the_move():
    assert _moved_with([("clip_push", 0, 0, 80, 10.5), ("clip_pop",)]) == []


def test_a_frame_whose_sides_run_past_the_lines_lets_it_move():
    assert _moved_with([("box", 0, -1, 80, ROWS + 2, None, {})]) != []


def test_a_frame_drawn_across_the_lines_stops_the_move():
    assert _moved_with([("box", 0, 5, 80, 4, None, {})]) == []


def test_a_scrim_or_clip_covering_every_line_lets_it_move():
    assert _moved_with([("dim", 0, -1, 80, ROWS + 2)]) != []
    assert _moved_with([("clip_push", 0, -1, 80, ROWS + 2), ("clip_pop",)]) != []


def test_what_stands_clear_of_the_lines_lets_it_move():
    assert _moved_with([("image", 10, ROWS + 3, "icon", {"w": 2, "h": 1}),
                        ("scrollbar", 79, ROWS + 3, 5, 0.0, 0.5, None, "horizontal")]) != []
