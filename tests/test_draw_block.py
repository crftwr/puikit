"""DrawContext.draw_block: a widget's recorded block drawn as its build would."""
from puikit import Panel, Style
from puikit.backends.memory_backend import MemoryBackend
from puikit.widgets import Widget

RED, BLUE = (200, 40, 40), (40, 40, 200)


class Recording(MemoryBackend):
    """Logs the drawing calls that reach it, expanded blocks included."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.calls = []
        self.blocks = 0

    def fill_rect(self, x, y, w, h, style=Style(), **kw):
        self.calls.append(("fill", x, y, w, h, style.bg))
        return super().fill_rect(x, y, w, h, style, **kw)

    def draw_text(self, x, y, text, style=Style()):
        self.calls.append(("text", x, y, text, style.fg))
        return super().draw_text(x, y, text, style)

    def draw_block(self, block, x, y):
        self.blocks += 1
        super().draw_block(block, x, y)


class Rows(Widget):
    """Draws its rows as blocks (or plainly), counting builds."""

    def __init__(self, rows, blocks=True, y0=0):
        super().__init__()
        self.rows, self.blocks, self.y0, self.builds = rows, blocks, y0, 0

    def draw(self, ctx):
        for i, (text, bg) in enumerate(self.rows):
            def build(b, text=text, bg=bg):
                self.builds += 1
                b.fill_rect(0, 0, 10, 1, Style(bg=bg))
                b.draw_text(1, 0, text, Style(fg=RED, bg=bg))
            y = self.y0 + i
            if self.blocks:
                ctx.draw_block((text, bg), 0, y, (10, 1), build)
            else:
                build(_At(ctx, 0, y))


class _At:
    def __init__(self, ctx, x, y):
        self.ctx, self.x, self.y = ctx, x, y

    def fill_rect(self, x, y, w, h, style=Style(), **kw):
        self.ctx.fill_rect(self.x + x, self.y + y, w, h, style, **kw)

    def draw_text(self, x, y, text, style=Style(), **kw):
        self.ctx.draw_text(self.x + x, self.y + y, text, style, **kw)


def _frame(rows, blocks, y0=0, frames=1):
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    w = Rows(rows, blocks, y0)
    panel.add(w, x=2, y=1, w=12, h=6)
    for _ in range(frames):
        backend.calls.clear()
        panel.render()
    return backend, w


ROWS = [("alpha", BLUE), ("beta", BLUE), ("alpha", BLUE)]


def test_a_block_draws_what_its_build_draws():
    plain, _ = _frame(ROWS, blocks=False)
    blocked, w = _frame(ROWS, blocks=True)
    assert blocked.calls == plain.calls
    assert w.builds == 2                       # "alpha" twice, recorded once


def _panel(rows, y0=0):
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    w = Rows(rows, True, y0)
    panel.add(w, x=2, y=1, w=12, h=6)
    panel.render()
    return backend, panel, w


def test_a_recorded_block_is_not_built_again_and_moves():
    backend, panel, w = _panel(ROWS)
    builds = w.builds
    w.y0 = 2                                   # every row moved down
    backend.calls.clear()
    panel.render()
    assert w.builds == builds
    plain, _ = _frame(ROWS, blocks=False, y0=2)
    assert backend.calls == plain.calls


def test_a_new_key_builds_again():
    backend, panel, w = _panel(ROWS)
    builds = w.builds
    w.rows = [("alpha", BLUE), ("gamma", RED)]
    panel.render()
    assert w.builds == builds + 1


def test_a_block_not_wholly_inside_is_built_every_time():
    backend, w = _frame([("alpha", BLUE)], blocks=True, y0=-1, frames=3)
    assert w.builds == 3 and backend.blocks == 0


def test_a_theme_change_drops_the_recorded_blocks():
    import copy
    backend, panel, w = _panel(ROWS)
    builds = w.builds
    panel.theme = copy.copy(panel.theme)             # a new theme object
    panel.render()
    assert w.builds == builds + 2


def test_replayed_fills_still_tell_auto_ink_what_is_under_the_text():
    seen = []

    class Probe(Rows):
        def draw(self, ctx):
            super().draw(ctx)
            seen.append(ctx._painted_under(1, 0, BLUE))
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    w = Probe(ROWS)
    panel.add(w, x=2, y=1, w=12, h=6)
    panel.render()
    panel.render()                             # the second frame replays
    assert seen == [True, True]


class Built(Widget):
    """A block drawn by ``body(b)``."""

    def __init__(self, body):
        super().__init__()
        self.body, self.builds = body, 0

    def draw(self, ctx):
        def build(b):
            self.builds += 1
            self.body(b)
        ctx.draw_block("k", 0, 0, (6, 3), build)


def _twice(body):
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    w = Built(body)
    panel.add(w, x=1, y=1, w=10, h=5)
    panel.render()
    first = list(backend.calls)
    backend.calls.clear()
    panel.render()
    return w, first, list(backend.calls)


def test_a_box_and_a_balanced_clip_are_replayed_moved():
    def body(b):
        b.fill_rect(0, 0, 4, 1, Style(bg=BLUE))
        b._ctx._backend.push_clip(1, 1, 3, 1)
        b.draw_box(0, 1, 4, 2, Style(fg=RED))
        b._ctx._backend.pop_clip()
        b.draw_text(0, 0, "ab", Style(fg=RED))
    w, first, second = _twice(body)
    assert w.builds == 1 and second == first


def test_an_animation_or_an_open_clip_is_drawn_in_order_and_built_each_time():
    def flash(b):
        b.fill_rect(0, 0, 4, 1, Style(bg=BLUE))
        b._ctx._backend.flash_rect(1, 1, 2, 1, RED)
        b.draw_text(0, 0, "ab", Style(fg=RED))

    def open_clip(b):
        b._ctx._backend.push_clip(0, 0, 3, 1)
        b.draw_text(0, 0, "ab", Style(fg=RED))
    for body in (flash, open_clip):
        w, first, second = _twice(body)
        assert w.builds == 2 and second == first
        assert first[0][0] == "fill" or body is open_clip


def test_the_memory_is_bounded(monkeypatch):
    import puikit.panel as pm
    monkeypatch.setattr(pm, "_BLOCK_MEMORY", 4)
    backend, panel, w = _panel([(f"r{i}", BLUE) for i in range(6)])
    assert len(w._puikit_blocks[2]) == 4


def test_blocks_belong_to_their_widget():
    # Another widget with the same key never finds the first one's block.
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    a, b = Rows([("alpha", BLUE)]), Rows([("alpha", BLUE)])
    panel.add(a, x=0, y=0, w=12, h=3)
    panel.add(b, x=0, y=4, w=12, h=3)
    panel.render()
    assert a.builds == 1 and b.builds == 1


def test_while_text_arrives_the_block_is_built_and_after_it_is_replayed():
    from puikit import textfx
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    panel.set_text_effect(textfx.TextEffect(kind="decode", duration_ms=1000))
    w = Rows([("alpha", BLUE)])
    panel.add(w, x=2, y=1, w=12, h=6)
    panel.render()                             # it appears: its text animates
    panel.render()
    assert w.builds == 2 and backend.blocks == 0
    panel._text_anims.clear()                  # the animation is over
    panel.render()
    panel.render()
    assert backend.blocks >= 1 and w.builds == 3


def test_the_check_finds_a_key_that_leaves_something_out(monkeypatch, caplog):
    import puikit.panel as pm
    monkeypatch.setattr(pm, "BLOCK_CHECK", 1)
    monkeypatch.setattr(pm, "_block_check_reported", set())

    class Forgetful(Widget):
        colour = BLUE

        def draw(self, ctx):
            # The colour is left out of the key.
            ctx.draw_block("row", 0, 0, (6, 1),
                           lambda b: b.fill_rect(0, 0, 6, 1, Style(bg=self.colour)))
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    w = Forgetful()
    panel.add(w, x=0, y=0, w=10, h=3)
    panel.render()
    w.colour = RED
    backend.calls.clear()
    with caplog.at_level("WARNING", logger="puikit.panel"):
        panel.render()
    assert "leaves out something" in caplog.text and "Forgetful" in caplog.text
    assert ("fill", 0, 0, 6, 1, RED) in backend.calls     # drawn right all the same


def test_the_check_is_quiet_for_a_good_key(monkeypatch, caplog):
    import puikit.panel as pm
    monkeypatch.setattr(pm, "BLOCK_CHECK", 1)
    monkeypatch.setattr(pm, "_block_check_reported", set())
    backend, panel, w = _panel(ROWS)
    with caplog.at_level("WARNING", logger="puikit.panel"):
        for _ in range(3):
            panel.render()
    assert "leaves out" not in caplog.text


def test_a_ground_fill_is_not_pushed_out_by_many_small_ones():
    # A terminal fills its ground, then a fill per row: hundreds of them.
    # Text far down is still known to sit on the ground (no second coat).
    seen = []

    class Ground(Widget):
        def draw(self, ctx):
            ctx.fill_rect(0, 0, 12, 6, Style(bg=BLUE))
            for i in range(400):
                ctx.fill_rect(0, (i % 6), 1, 1, Style(bg=RED))
            seen.append(ctx._painted_under(5, 5, BLUE))
    backend = Recording(width=20, height=8)
    panel = Panel(backend)
    panel.add(Ground(), x=0, y=0, w=12, h=6)
    panel.render()
    assert seen == [True]
