"""The fast row decode (one bulk read, cells grouped by their look) gives the
same runs as the cell-by-cell one, on mixed content and with a selection."""

import ctypes as C
import random

import pytest

from puikit import _ghostty as G

pytestmark = pytest.mark.skipif(G.load_error() is not None,
                                reason="libghostty-vt is not available")

COLS, ROWS = 100, 30


def _content(rng: random.Random) -> bytes:
    pieces = ["hello", "  x = 1", "日本語", "é", "👍🏽", "│", "  ", "def f():", "\t", "▀▄"]
    sgr = ["\x1b[1m", "\x1b[3m", "\x1b[4m", "\x1b[7m", "\x1b[9m", "\x1b[4:3m",
           "\x1b[58;5;9m", "\x1b[0m"]
    out = []
    for _ in range(ROWS * 2):
        line = []
        for _ in range(rng.randint(0, 14)):
            r = rng.random()
            if r < 0.15:
                line.append(rng.choice(sgr))
            elif r < 0.3:
                line.append(f"\x1b[38;5;{rng.randint(0, 255)}m")
            elif r < 0.4:
                line.append(f"\x1b[48;2;{rng.randint(0, 255)};{rng.randint(0, 255)};9m")
            elif r < 0.5:
                line.append(f"\x1b[48;5;{rng.randint(0, 255)}m\x1b[K")
            line.append(rng.choice(pieces))
        out.append("".join(line) + "\x1b[0m\r\n")
    return "".join(out).encode()


def _rows(t: G.Terminal):
    lib = t._lib
    lib.ghostty_render_state_update(t._rs, t._h)
    colors = G.RenderColors()
    colors.size = C.sizeof(G.RenderColors)
    lib.ghostty_render_state_get(t._rs, G.RS_DATA_COLORS, C.byref(colors))
    t._palette = colors.palette
    lib.ghostty_render_state_get(t._rs, G.RS_DATA_ROW_ITERATOR, C.byref(t._rows_it))
    while lib.ghostty_render_state_row_iterator_next(t._rows_it):
        yield t._build_row_fast(colors), t._build_row()


@pytest.mark.parametrize("selection", [None, "line", "rectangle"])
def test_the_fast_decode_matches_the_cell_by_cell_one(selection):
    rng = random.Random(1034)
    t = G.Terminal(COLS, ROWS, write_pty=lambda b: None)
    if t._layout is None:
        pytest.skip("this libghostty has no packed-cell layout")
    for trial in range(4):
        t.write(_content(rng))
        if selection:
            t.select(G.GESTURE_PRESS, 7.5, 4)
            t.select(G.GESTURE_DRAG, 41.5, 12, rectangle=selection == "rectangle")
            t.select(G.GESTURE_RELEASE, 41.5, 12)
        compared = 0
        for fast, ref in _rows(t):
            assert fast == ref
            compared += 1
        assert compared == ROWS
    if selection:
        assert t.has_selection()


def test_rows_found_again_by_their_cells_match_a_fresh_decode():
    """A scroll moves every row: each is found again by its cells
    (_build_row_fast's memo) and gives what decoding it again gives - also
    after the palette changes, which a palette background reads directly."""
    rng = random.Random(901)
    t = G.Terminal(COLS, ROWS, write_pty=lambda b: None)
    if t._layout is None:
        pytest.skip("this libghostty has no packed-cell layout")
    t.write(_content(rng))
    list(_rows(t))                                   # every row built once
    for step in range(6):
        t.write(b"\r\n" + _content(rng)[:200])      # scroll a little
        if step == 3:
            t.write(b"\x1b]4;1;rgb:12/34/56\x1b\\")   # palette entry 1 changes
            t.update()                               # the memo sees the new palette
        hits_before = len(t._row_memo)
        for fast, ref in _rows(t):
            assert fast == ref
        assert t._row_memo or hits_before == 0


# --- TerminalView replays a row's drawing ----------------------------------------

from puikit import PROFILE_GUI_DESKTOP, Panel                       # noqa: E402
from puikit.backends.memory_backend import MemoryBackend            # noqa: E402
from puikit.widgets.terminal_view import TerminalView               # noqa: E402


class _Recording(MemoryBackend):
    def clear(self):
        super().clear()
        self.calls = []

    def draw_text(self, x, y, text, style=None, **kw):
        self.calls.append(("text", round(x, 6), round(y, 6), text, style))
        return super().draw_text(x, y, text, style, **kw) if style else None

    def fill_rect(self, x, y, w, h, style=None, **kw):
        self.calls.append(("fill", round(x, 6), round(y, 6), round(w, 6), round(h, 6), style))


def test_a_row_drawn_as_a_block_draws_what_drawing_it_afresh_does():
    backend = _Recording(width=90, height=24, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = TerminalView(["true"])
    view._term = G.Terminal(88, 22, write_pty=lambda b: None)
    view._exited = False
    panel.add(view, x=0, y=0, w=90, h=24)
    rng = random.Random(5)
    view._term.write(_content(rng))
    panel.render()
    for _ in range(3):              # scroll: rows come back shifted
        view._term.write(b"\x1b[1;32mmore\x1b[0m \xe2\x94\x82 line\r\n" * 3)
        panel.render()
        replayed = list(backend.calls)
        view.__dict__.pop("_puikit_blocks", None)
        view._term._force_full()
        panel.render()
        assert backend.calls == replayed
