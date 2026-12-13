"""A widget's own fill over its whole rect is the background it draws on
(puikit#88): a bg=None style and a child drawn without a "bg" hint inherit it,
as they would a layer's "bg" hint."""
from puikit import Panel, Style
from puikit.backend import is_transparent
from puikit.backends.memory_backend import MemoryBackend
from puikit.capability import PROFILE_GUI_DESKTOP, PROFILE_TUI
from puikit.widgets import Widget

SURFACE = (40, 40, 48)
FACE = (225, 225, 230)
OTHER = (90, 20, 20)
DARK_TEXT = (60, 60, 60)


class Recording(MemoryBackend):
    """Logs every text run with the style it reached the backend in."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.texts = {}

    def draw_text(self, x, y, text, style=Style()):
        self.texts[text] = style
        return super().draw_text(x, y, text, style)


class Probe(Widget):
    """Draws ``paint(ctx)`` and notes the background it was given."""

    def __init__(self, paint):
        super().__init__()
        self.paint = paint
        self.given = "unset"

    def draw(self, ctx):
        self.given = ctx.background
        self.paint(ctx)


class Leaf(Widget):
    """A child that writes one run with no background of its own."""

    def __init__(self, text):
        super().__init__()
        self.text = text
        self.seen = "unset"

    def draw(self, ctx):
        self.seen = ctx.background
        ctx.draw_text(0, 0, self.text, Style(fg=(200, 200, 200)))


def _render(paint, caps=PROFILE_TUI, auto_ink=False, frames=1):
    backend = Recording(width=30, height=10, capabilities=caps)
    panel = Panel(backend)
    panel.auto_ink = auto_ink
    probe = Probe(paint)
    panel.push_layer(probe, hints={"x": 2, "y": 1, "w": 20, "h": 6})
    for _ in range(frames):
        backend.texts.clear()
        panel.render()
    return backend, probe


def _box(ctx, bg=SURFACE):
    ctx.draw_box(0, 0, *ctx.size_units, Style(bg=bg, fg=(120, 120, 120)),
                 hints={"fill": True})


def test_a_dialogs_whole_fill_is_the_background_its_text_inherits():
    def paint(ctx):
        _box(ctx)
        ctx.draw_text(1, 1, "label", Style(fg=(200, 200, 200)))
    backend, probe = _render(paint)
    assert probe.given is None              # a layer pushed with no "bg" hint
    assert backend.texts["label"].bg == SURFACE


def test_a_child_drawn_without_a_hint_inherits_it():
    leaf = Leaf("child")

    def paint(ctx):
        ctx.fill_rect(0, 0, *ctx.size_units, Style(bg=SURFACE))
        ctx.draw_child(leaf, 1, 2, 10, 1, hints={"focused": True})
    backend, _ = _render(paint)
    assert leaf.seen == SURFACE
    assert backend.texts["child"].bg == SURFACE


def test_a_partial_fill_is_not_a_surface():
    def paint(ctx):
        ctx.fill_rect(0, 0, ctx.size_units[0], 1, Style(bg=OTHER))   # a title bar
        ctx.draw_text(1, 3, "body", Style(fg=(200, 200, 200)))
    backend, probe = _render(paint)
    assert backend.texts["body"].bg == probe.given


def test_a_later_whole_fill_replaces_an_earlier_one():
    def paint(ctx):
        _box(ctx, OTHER)
        _box(ctx, SURFACE)
        ctx.draw_text(1, 1, "label", Style(fg=(200, 200, 200)))
    backend, _ = _render(paint)
    assert backend.texts["label"].bg == SURFACE


def test_a_translucent_whole_fill_is_not_a_surface():
    def paint(ctx):
        ctx.fill_rect(0, 0, *ctx.size_units, Style(bg=(*SURFACE, 128)))
        ctx.draw_text(1, 1, "label", Style(fg=(200, 200, 200)))
    backend, probe = _render(paint, caps=PROFILE_GUI_DESKTOP)
    assert backend.texts["label"].bg == probe.given


def test_on_a_compositing_backend_text_on_the_surface_draws_no_box():
    def paint(ctx):
        _box(ctx)
        ctx.draw_text(1, 1, "label", Style(fg=(200, 200, 200), bg=SURFACE))
    backend, _ = _render(paint, caps=PROFILE_GUI_DESKTOP)
    assert is_transparent(backend.texts["label"].bg)


def test_a_surface_drawn_in_a_block_is_taken_when_the_block_is_replayed():
    def paint(ctx):
        w, h = ctx.size_units

        def build(b):
            b.fill_rect(0, 0, w, h, Style(bg=SURFACE))
        ctx.draw_block("ground", 0, 0, (w, h), build)
        ctx.draw_text(1, 1, "label", Style(fg=(200, 200, 200)))
    backend, _ = _render(paint, frames=3)        # recorded once, replayed after
    assert backend.texts["label"].bg == SURFACE


def test_a_label_on_a_face_over_the_surface_is_judged_against_the_face():
    # The idiom for text on something the widget painted over its surface:
    # state the face's colour, so auto-ink reads the face, not the surface.
    def paint(ctx):
        ctx.fill_rect(0, 0, *ctx.size_units, Style(bg=SURFACE))
        ctx.round_rect(2, 1, 6, 2, Style(bg=FACE), hints={"fill": True})
        ctx.draw_text(3, 1.5, "key", Style(fg=DARK_TEXT, bg=FACE), over_fill=True)
    backend, _ = _render(paint, caps=PROFILE_GUI_DESKTOP, auto_ink=True)
    assert backend.texts["key"].fg == DARK_TEXT
