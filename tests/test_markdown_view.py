"""MarkdownView tests run identically against the TUI and GUI capability profiles."""

import os
import struct
from dataclasses import replace

import pytest

from puikit import CapabilityProfile, Event, EventType, Panel, PROFILE_GUI_DESKTOP, PROFILE_TUI, Style, TextAttribute
from puikit.backends.memory_backend import MemoryBackend
from puikit.widgets import MarkdownView, _input
from puikit.widgets.markdown_view import (
    DEFAULT_CODE_FONT,
    DEFAULT_HEADING_SCALES,
    DEFAULT_TEXT_FONT,
    _CellImage,
    _block_style,
    _parse_inline,
    _search_bg,
    _split_table_row,
    parse_markdown,
)
from puikit.theme import DEFAULT_THEME, lift

# A table lifts its header/zebra bands off the surface the view actually sits on
# (self.style.bg); a default-styled view has no bg, so it falls back to the
# canonical content shade. These are the bands the tests below expect.
_TABLE_SURFACE = (30, 30, 38)
_HEADER_BG = lift(_TABLE_SURFACE, 0.12)
_STRIPE_BG = lift(_TABLE_SURFACE, 0.08)


class SizedBackend(MemoryBackend):
    """A grid backend that, unlike the plain MemoryBackend, reports a font's
    point size through its metrics (base = 14pt = one base unit), so tests can
    exercise the sized-heading / variable-row-height path off-screen."""

    def measure_line_height(self, style=Style()):
        font = style.font
        if font is None or font.size is None:
            return 1.0
        return font.size / 14.0

    def measure_text(self, text, style=Style()):
        font = style.font
        scale = font.size / 14.0 if (font and font.size) else 1.0
        return len(text) * scale


def _png_bytes(w: int, h: int) -> bytes:
    """A minimal PNG header (signature + IHDR width/height) — enough for
    puikit.image.image_size to read the dimensions, no pixel data needed."""
    return (
        b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
        + struct.pack(">II", w, h) + b"\x00\x00\x00\x00"
    )


@pytest.fixture(params=[PROFILE_TUI, PROFILE_GUI_DESKTOP], ids=["tui", "gui"])
def backend(request):
    return MemoryBackend(width=24, height=8, capabilities=request.param)


# --- parsing (backend-independent) -------------------------------------------


def test_parse_inline_emphasis_and_code():
    runs = _parse_inline("a **b** and `c` and *d*")
    flat = {text: roles for text, roles, _ in runs}
    assert "b" in flat and "bold" in flat["b"]
    assert "c" in flat and "code" in flat["c"]
    assert "d" in flat and "italic" in flat["d"]


def test_parse_inline_nested_emphasis():
    runs = _parse_inline("**bold _and italic_**")
    bold_italic = [text for text, roles, _ in runs if {"bold", "italic"} <= roles]
    assert "and italic" in bold_italic


def test_an_underscore_inside_a_word_is_not_emphasis():
    # CommonMark: an intraword "_" neither opens nor closes, so a file name
    # does not turn the rest of the paragraph italic.
    runs = _parse_inline("read xefm/agent_skills.py first\n_A, B_")
    assert [(t, set(r)) for t, r, _h in runs] == [
        ("read xefm/agent_skills.py first\n", set()), ("A, B", {"italic"})]
    assert all("italic" not in r for _t, r, _h in _parse_inline("snake_case_name here"))
    # An opener needs a non-space after it, a closer a non-space before it.
    assert all("italic" not in r for _t, r, _h in _parse_inline("a * b * c"))
    assert [t for t, r, _h in _parse_inline("an _italic_ word") if "italic" in r] == ["italic"]
    assert [t for t, r, _h in _parse_inline("foo*bar*baz") if "italic" in r] == ["bar"]


def test_parse_inline_link_keeps_text_and_href():
    runs = _parse_inline("see [the docs](http://x) now")
    link = [(text, href) for text, roles, href in runs if "link" in roles]
    assert link == [("the docs", "http://x")]
    # The URL is the href, not part of the displayed text.
    assert all("http" not in text for text, _, _ in runs)


def test_parse_inline_escape():
    runs = _parse_inline(r"not \*bold\* here")
    assert "".join(text for text, _, _ in runs) == "not *bold* here"
    assert all("bold" not in roles for _, roles, _ in runs)


def test_a_backslash_before_anything_but_punctuation_stays():
    # CommonMark escapes ASCII punctuation alone: a Windows path in an agent's
    # reply read "C:Userscraftprojectsxefm" (#309).
    def shown(src):
        return "".join(text for text, _, _ in _parse_inline(src))

    assert shown(r"C:\Users\craft\projects\xefm here") == r"C:\Users\craft\projects\xefm here"
    assert shown(r"a \* b \_ c \U d \日") == r"a * b _ c \U d \日"
    assert shown(r"C:\\Users \[x\] \`") == r"C:\Users [x] `"
    assert shown("end \\") == "end \\"
    link = _parse_inline(r"see [C:\Users\craft](file:///C:/Users/craft) now")
    assert [(t, h) for t, roles, h in link if "link" in roles] == [
        (r"C:\Users\craft", "file:///C:/Users/craft")]
    assert _table_key_cell(r"C:\Users") == [(r"C:\Users", frozenset())]


def test_parse_blocks():
    sems = parse_markdown(
        "# Title\n\npara line\n\n- item one\n- item two\n\n> quoted\n\n---\n"
    )
    kinds = [s.block for s in sems]
    assert "heading" in kinds
    assert kinds.count("list") == 2
    # A block quote is now a regular block carrying a quote depth (not its own
    # block kind), so nested quotes / lists-in-quotes reflow through one parser.
    assert any(s.quote_depth > 0 for s in sems)
    assert "rule" in kinds


def test_parse_fenced_code_is_literal():
    sems = parse_markdown("```\n**not bold**\n```\n")
    code = [s for s in sems if s.block == "code"]
    assert len(code) == 1
    text, roles, _ = code[0].runs[0]
    assert text == "**not bold**"
    assert "bold" not in roles  # fenced code is not inline-parsed


# --- rendering ----------------------------------------------------------------


def test_renders_heading_text(backend):
    panel = Panel(backend)
    panel.add(MarkdownView("# Hello\n\nworld"), x=0, y=0, w=24, h=8)
    panel.render()
    lines = backend.snapshot()
    assert lines[0].startswith("Hello")
    assert "world" in "".join(lines)


def test_heading_is_bold(backend):
    panel = Panel(backend)
    panel.add(MarkdownView("# Hi"), x=0, y=0, w=24, h=8)
    panel.render()
    assert backend.style_at(0, 0).attr & TextAttribute.BOLD


def test_bullet_marker_rendered(backend):
    panel = Panel(backend)
    panel.add(MarkdownView("- one\n- two"), x=0, y=0, w=24, h=8)
    panel.render()
    assert "•" in backend.snapshot()[0]


def test_list_is_indented_like_github():
    # Each level pads its text _LIST_INDENT in from its parent's, the marker
    # hanging right-aligned before the text; a wrapped line hangs under it.
    b = MemoryBackend(width=24, height=8, capabilities=PROFILE_TUI)
    panel = Panel(b)
    src = "- one two three four five six\n  - nested\n1. first"
    panel.add(MarkdownView(src), x=0, y=0, w=24, h=8)
    panel.render()
    lines = b.snapshot()
    assert lines[0].startswith(" • one")
    assert lines[1].startswith("   ") and lines[1][3] != " "
    assert lines[2].startswith("    • nested")
    assert lines[3].startswith("1. first")


def test_long_paragraph_wraps(backend):
    panel = Panel(backend)
    view = MarkdownView("word " * 20)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    # A 100-char paragraph folds well past the 24-col pane.
    assert len(view._rows) > 1
    assert backend.snapshot()[1].strip().startswith("word")


def test_scroll_moves_viewport(backend):
    panel = Panel(backend)
    view = MarkdownView("\n".join(f"line{i}" for i in range(40)))
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    assert backend.snapshot()[0].startswith("line0")
    panel.dispatch_event(Event(type=EventType.KEY, key="end"))
    panel.render()
    assert "line39" in "".join(backend.snapshot())
    assert not backend.snapshot()[0].startswith("line0")


def test_scrollbar_when_overflowing(backend):
    panel = Panel(backend)
    view = MarkdownView("\n".join(f"line{i}" for i in range(40)))
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    # The last column carries the bar; content reserves the gutter, so nothing
    # is drawn past it.
    assert view._wrap_width == 23


_SIZED_DOC = (
    "# Title\n\n"
    "a paragraph long enough to wrap at this width\n\n"
    "| A | B |\n|---|--:|\n| one | 1 |\n| two | 2 |\n"
)


@pytest.mark.parametrize("make", [
    lambda: MemoryBackend(width=24, height=40, capabilities=PROFILE_TUI),
    lambda: MemoryBackend(width=24, height=40, capabilities=PROFILE_GUI_DESKTOP),
    lambda: _VectorBackend(width=24, height=40),
], ids=["tui", "gui", "vector"])
def test_measure_is_the_height_draw_lays_out(make):
    """Measured before any draw, the height is exactly what the view then lays
    out at that width — so a view sized to it shows everything, no scrollbar."""
    from puikit.layout import SizeRequest

    backend = make()
    panel = Panel(backend)
    view = MarkdownView(_SIZED_DOC)
    req = view.measure(panel.layout_context(), "y", 24.0)
    h = req.preferred
    assert h > 6  # heading, wrapped paragraph and the table all count
    assert req.max == h and 0 < req.min <= h
    assert view.measure(panel.layout_context(), "x", 8.0) == SizeRequest()
    panel.add(view, x=0, y=0, w=24, h=h)
    panel.render()
    assert view._wrap_width == 24  # no gutter reserved for a scrollbar
    assert view._row_tops[-1] == pytest.approx(h)


@pytest.mark.parametrize("profile", [PROFILE_TUI, PROFILE_GUI_DESKTOP], ids=["tui", "gui"])
def test_measure_sizes_a_content_item_in_a_split(profile):
    from puikit import Item, VSplit
    from puikit.widgets import Label

    panel = Panel(MemoryBackend(width=24, height=40, capabilities=profile))
    view = MarkdownView(_SIZED_DOC)
    panel.set_layout(VSplit(Item(view, size="content"), Item(Label(""), weight=1)))
    panel.render()
    assert view._row_tops[-1] == pytest.approx(view._view_h)


def test_measure_leaves_the_view_on_screen_alone(backend):
    panel = Panel(backend)
    view = MarkdownView(_SIZED_DOC)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    rows, tops, width = view._rows, list(view._row_tops), view._wrap_width
    narrow = view.measure(panel.layout_context(), "y", 12.0).preferred
    assert narrow > tops[-1]  # narrower wraps taller
    assert view._rows is rows and view._row_tops == tops
    assert view._wrap_width == width


def test_empty_source_is_safe(backend):
    panel = Panel(backend)
    panel.add(MarkdownView(""), x=0, y=0, w=24, h=8)
    panel.render()  # must not raise


def test_prose_is_proportional_and_code_is_mono():
    # On a fonts-capable backend the styles reach the backend with their fonts
    # intact, so prose carries the proportional face and code the monospace one.
    backend = MemoryBackend(width=40, height=10, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    panel.add(MarkdownView("text and `code` here"), x=0, y=0, w=40, h=10)
    panel.render()
    snap = backend.snapshot()[0]
    body = backend.style_at(0, 0).font
    code = backend.style_at(snap.index("code"), 0).font
    assert body is not None and not body.monospace
    assert code is not None and code.monospace


def test_fenced_code_block_is_mono():
    backend = MemoryBackend(width=40, height=10, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    panel.add(MarkdownView("```\nmono\n```"), x=0, y=0, w=40, h=10)
    panel.render()
    for y, row in enumerate(backend.snapshot()):
        # A code block carries a one-column inner pad, so the text starts at col 1.
        if "mono" in row:
            assert backend.style_at(row.index("m"), y).font.monospace
            return
    raise AssertionError("code block not rendered")


def test_code_block_has_continuous_background(backend):
    panel = Panel(backend)
    panel.add(MarkdownView("```\nab\n```"), x=0, y=0, w=20, h=8)
    panel.render()
    fill = DEFAULT_THEME.control_bg
    row = next(y for y, r in enumerate(backend.snapshot()) if "ab" in r)
    # The fill spans the whole block width — the leading pad column and the
    # empty space past the text both carry the code background, not just glyphs.
    assert backend.style_at(0, row).bg == fill
    assert backend.style_at(15, row).bg == fill


def test_code_block_language_is_captured():
    sems = parse_markdown("```python\nx = 1\n```\n")
    code = [s for s in sems if s.block == "code"]
    assert len(code) == 1 and code[0].data == "python"


def test_syntax_highlighting_colors_a_keyword(backend):
    from puikit.widgets.markdown_view import _PYGMENTS, _SYNTAX

    if not _PYGMENTS:
        pytest.skip("Pygments not installed")
    panel = Panel(backend)
    panel.add(MarkdownView("```python\ndef f(): return 1\n```\n"), x=0, y=0, w=40, h=8)
    panel.render()
    row = next(y for y, r in enumerate(backend.snapshot()) if "def" in r)
    col = backend.snapshot()[row].index("def")
    assert backend.style_at(col, row).fg == _SYNTAX["keyword"]


def test_code_block_keeps_its_leading_blank_line(backend):
    """A code block opening with a blank line renders its lines where they were
    written. Pygments strips the blank lines off its input by default, which used
    to shift every row of such a block up by one — the block's last line falling
    off the bottom and each row carrying the text of the line below it."""
    panel = Panel(backend)
    panel.add(MarkdownView("```python\n\nx = 1\ny = 2\n```\n"), x=0, y=0, w=40, h=8)
    panel.render()
    rows = backend.snapshot()
    code = [y for y in range(len(rows)) if backend.style_at(0, y).bg == DEFAULT_THEME.control_bg]
    assert [rows[y].strip() for y in code] == ["", "x = 1", "y = 2"]


def test_unknown_language_falls_back_to_flat_code_color(backend):
    from puikit.widgets.markdown_view import _CODE_FG

    panel = Panel(backend)
    panel.add(MarkdownView("```\nplain text\n```\n"), x=0, y=0, w=40, h=8)
    panel.render()
    row = next(y for y, r in enumerate(backend.snapshot()) if "plain" in r)
    col = backend.snapshot()[row].index("plain")
    # No language tag → the whole block keeps the one flat code color.
    assert backend.style_at(col, row).fg == _CODE_FG


def test_heading_levels_carry_descending_sizes():
    # Sizes are body_size x the per-level scale; pass the body size (14) the
    # backends resolve so the absolute points come out relative to it.
    sizes = [
        _block_style(
            "heading", lvl, Style(), DEFAULT_THEME,
            DEFAULT_TEXT_FONT, DEFAULT_CODE_FONT, DEFAULT_HEADING_SCALES, 14.0,
        ).font.size
        for lvl in range(1, 7)
    ]
    assert sizes == sorted(sizes, reverse=True)  # # bigger than ## bigger than …
    assert sizes[0] > 14.0  # h1 is larger than the body


def test_headings_scale_with_a_larger_body_face():
    # A document with a larger body face scales its headings with it: an h1 stays
    # the level-1 multiple of whatever body size is passed.
    head = _block_style(
        "heading", 1, Style(), DEFAULT_THEME,
        DEFAULT_TEXT_FONT, DEFAULT_CODE_FONT, DEFAULT_HEADING_SCALES, 20.0,
    )
    assert head.font.size == 20.0 * DEFAULT_HEADING_SCALES[1]


def test_sized_heading_makes_a_taller_row():
    # On a backend that honors point sizes, an h1 row is taller than a body row,
    # and the cumulative tops reflect the varied heights (not a flat multiply).
    backend = SizedBackend(width=40, height=30, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView("# Big\n\nbody")
    panel.add(view, x=0, y=0, w=40, h=30)
    panel.render()
    heading_h = view._rows[0].height
    body_h = view._rows[-1].height
    assert heading_h > body_h == 1.0
    assert heading_h == DEFAULT_HEADING_SCALES[1]  # body 14pt x scale, over 14pt unit
    # tops are the running sum of heights.
    assert view._row_tops[1] == heading_h


def test_rows_stay_uniform_height_on_terminal(backend):
    # Without font metrics every row is one base unit tall, so the document
    # paginates exactly as it did before sizes existed.
    if backend.capabilities.supports("fonts"):
        pytest.skip("covered by the sized GUI test")
    panel = Panel(backend)
    view = MarkdownView("# H1\n\n## H2\n\nbody")
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    assert all(r.height == 1.0 for r in view._rows)


def test_fonts_fold_to_attrs_on_terminal(backend):
    # Under the TUI profile the Panel folds fonts away; the document still reads
    # (bold heading survives as an attribute) and stays column-aligned.
    if backend.capabilities.supports("fonts"):
        pytest.skip("GUI profile keeps fonts")
    panel = Panel(backend)
    panel.add(MarkdownView("# Hi\n\nbody"), x=0, y=0, w=24, h=8)
    panel.render()
    assert backend.style_at(0, 0).font is None
    assert backend.style_at(0, 0).attr & TextAttribute.BOLD


# --- headings: no underline, body color --------------------------------------


def test_heading_has_no_underline_and_body_color():
    body = _block_style(
        "para", 0, Style(), DEFAULT_THEME,
        DEFAULT_TEXT_FONT, DEFAULT_CODE_FONT, DEFAULT_HEADING_SCALES, 14.0,
    )
    head = _block_style(
        "heading", 1, Style(), DEFAULT_THEME,
        DEFAULT_TEXT_FONT, DEFAULT_CODE_FONT, DEFAULT_HEADING_SCALES, 14.0,
    )
    assert not head.attr & TextAttribute.UNDERLINE
    assert head.fg == body.fg  # same color as regular text
    assert head.attr & TextAttribute.BOLD


# --- images ------------------------------------------------------------------


def test_image_block_parsed():
    sems = parse_markdown("![a cat](cat.png)")
    assert len(sems) == 1
    assert sems[0].block == "image"
    assert sems[0].data == "cat.png"
    assert sems[0].runs[0][0] == "a cat"  # alt text


def test_image_reserves_aspect_height(tmp_path):
    # A 2:1 PNG sized to a 20-unit-wide pane (square base unit) reserves ~10 rows.
    png = tmp_path / "wide.png"
    png.write_bytes(_png_bytes(40, 20))
    backend = MemoryBackend(width=20, height=40, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView(f"![w]({png})")
    panel.add(view, x=0, y=0, w=20, h=40)
    panel.render()
    assert len(view._rows) == 1
    row = view._rows[0]
    assert row.image is not None
    assert abs(row.height - 10.0) < 0.01


class _TallCellBackend(MemoryBackend):
    """A character grid whose cell is 8x16 pixels, as a real terminal's is:
    base_size stays (1, 1), the cell is the layout unit."""

    @property
    def base_pixel_size(self):
        return (8.0, 16.0)


def _tui_image_row(tmp_path, view_h=40, w=20, px=(400, 200), images=True):
    from puikit.capability import CapabilityProfile

    png = tmp_path / "pic.png"
    png.write_bytes(_png_bytes(*px))
    caps = CapabilityProfile({**PROFILE_TUI, "images": images})
    panel = Panel(_TallCellBackend(width=w, height=view_h, capabilities=caps))
    view = MarkdownView(f"![w]({png})")
    panel.add(view, x=0, y=0, w=w, h=view_h)
    panel.render()
    return view._rows[0]


def test_a_terminal_image_keeps_its_aspect_in_tall_cells(tmp_path):
    # 400x200 shrunk to 20 cells of 8 px = 160 px wide -> 80 px = 5 rows of 16.
    row = _tui_image_row(tmp_path)
    assert row.image[2:] == (20, pytest.approx(5.0))


def test_the_terminal_height_does_not_size_an_image(tmp_path):
    # Taller than the view: not shrunk to it; the document scrolls (and the
    # scrollbar it now needs takes one column of the width).
    assert _tui_image_row(tmp_path, view_h=3).image[2:] == (19, pytest.approx(4.75))


def test_a_small_image_is_not_enlarged(tmp_path):
    # 40x20 px is 5 cells of 8 px wide, 20 px = 1.25 rows of 16 tall.
    row = _tui_image_row(tmp_path, px=(40, 20))
    assert row.image[2:] == (pytest.approx(5.0), pytest.approx(1.25))


class _RetinaCellBackend(_TallCellBackend):
    """A terminal on a 2x display: it reports its cell in device pixels."""

    @property
    def base_pixel_size(self):
        return (16.0, 32.0)


def test_a_screenshot_is_as_wide_on_a_retina_terminal(tmp_path):
    # 1280 px at one logical px each: 160 cells of 8 logical px, wider than the
    # 120-column view, so full width - not the 80 cells device pixels give.
    from puikit.capability import CapabilityProfile

    png = tmp_path / "shot.png"
    png.write_bytes(_png_bytes(1280, 640))
    caps = CapabilityProfile({**PROFILE_TUI, "images": True})
    panel = Panel(_RetinaCellBackend(width=120, height=200, capabilities=caps))
    view = MarkdownView(f"![s]({png})")
    panel.add(view, x=0, y=0, w=120, h=200)
    panel.render()
    assert view._rows[0].image[2] == 120


class _DevicePixelBackend(MemoryBackend):
    """A GUI whose base unit is in device pixels at 150%, as Windows' is: a
    10x20 px unit, 1.5 of them to a logical pixel."""

    @property
    def base_size(self):
        return (10, 20)

    @property
    def logical_pixel_scale(self):
        return 1.5


def test_an_image_is_as_big_at_150_percent_as_at_100(tmp_path):
    # 40x20 logical px is 60x30 device px: 6 units of 10 px wide, 1.5 rows of
    # 20 tall - not the 4 units one device px a pixel gives (xefm's README
    # badges, two thirds of their macOS size on Windows).
    png = tmp_path / "badge.png"
    png.write_bytes(_png_bytes(40, 20))
    panel = Panel(_DevicePixelBackend(width=20, height=40, capabilities=PROFILE_GUI_DESKTOP))
    view = MarkdownView(f"![b]({png})")
    panel.add(view, x=0, y=0, w=20, h=40)
    panel.render()
    assert view._rows[0].image[2:] == (pytest.approx(6.0), pytest.approx(1.5))


def test_without_pictures_an_image_takes_one_line(tmp_path):
    row = _tui_image_row(tmp_path, images=False)
    assert row.height == 1.0


def test_image_alt_glyph_on_terminal(tmp_path):
    png = tmp_path / "img.png"
    png.write_bytes(_png_bytes(10, 10))
    backend = MemoryBackend(width=20, height=20, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(MarkdownView(f"![icon]({png})"), x=0, y=0, w=20, h=20)
    panel.render()  # TUI has no images: the Panel draws the alt glyph, no raise


# --- image path resolution (base_dir) -----------------------------------------


def test_image_relative_path_resolves_against_base_dir(tmp_path):
    (tmp_path / "docs" / "images").mkdir(parents=True)
    png = tmp_path / "docs" / "images" / "shot.png"
    png.write_bytes(_png_bytes(40, 20))
    backend = MemoryBackend(width=20, height=40, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView("![w](docs/images/shot.png)", base_dir=str(tmp_path))
    panel.add(view, x=0, y=0, w=20, h=40)
    panel.render()
    row = view._rows[0]
    assert row.image is not None
    # Compared through normpath: os.path.join keeps the separators the markdown
    # wrote, so on Windows the resolved path is "C:\...\docs/images/shot.png" —
    # the same file, spelled with the slashes the document used.
    assert os.path.normpath(row.image[0]) == str(png)
    # The aspect height proves the resolved file was really measured.
    assert abs(row.height - 10.0) < 0.01
    assert [os.path.normpath(c[2]) for c in backend.image_calls] == [str(png)]


def test_image_absolute_path_ignores_base_dir(tmp_path):
    png = tmp_path / "abs.png"
    png.write_bytes(_png_bytes(40, 20))
    backend = MemoryBackend(width=20, height=40, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView(f"![w]({png})", base_dir="/nowhere/else")
    panel.add(view, x=0, y=0, w=20, h=40)
    panel.render()
    assert view._rows[0].image[0] == str(png)


def test_from_file_defaults_base_dir_to_documents_directory(tmp_path):
    (tmp_path / "img.png").write_bytes(_png_bytes(40, 20))
    md = tmp_path / "doc.md"
    md.write_text("![w](img.png)\n", encoding="utf-8")
    view = MarkdownView.from_file(str(md))
    assert view.base_dir == str(tmp_path)
    backend = MemoryBackend(width=20, height=40, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=20, h=40)
    panel.render()
    assert [c[2] for c in backend.image_calls] == [str(tmp_path / "img.png")]


# --- images in table cells ----------------------------------------------------


_IMAGE_TABLE = (
    "| left | right |\n"
    "| --- | --- |\n"
    "| ![one](a.png) | ![two](b.png) |\n"
)


def test_table_cell_images_render(tmp_path):
    # The README screenshot shape: every body cell is exactly one image.
    (tmp_path / "a.png").write_bytes(_png_bytes(400, 200))
    (tmp_path / "b.png").write_bytes(_png_bytes(400, 200))
    backend = MemoryBackend(width=40, height=60, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView(_IMAGE_TABLE, base_dir=str(tmp_path))
    panel.add(view, x=0, y=0, w=40, h=60)
    panel.render()
    drawn = sorted(c[2] for c in backend.image_calls)
    assert drawn == [str(tmp_path / "a.png"), str(tmp_path / "b.png")]
    # The image row reserves the images' aspect height, not one text line.
    img_rows = [r for r in (view._rows or []) if r.table and r.table.images]
    assert len(img_rows) == 1
    assert img_rows[0].height > 2.0


def test_table_cell_image_scales_into_its_column(tmp_path):
    # A 400px-wide image in a ~17-unit column must be drawn at the column
    # width, height following the 2:1 aspect — never at natural size.
    (tmp_path / "a.png").write_bytes(_png_bytes(400, 200))
    (tmp_path / "b.png").write_bytes(_png_bytes(400, 200))
    backend = MemoryBackend(width=40, height=60, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView(_IMAGE_TABLE, base_dir=str(tmp_path))
    panel.add(view, x=0, y=0, w=40, h=60)
    panel.render()
    for _x, _y, _path, hints in backend.image_calls:
        assert hints["w"] < 20.0
        assert abs(hints["h"] - hints["w"] / 2.0) < 0.5


def test_table_cell_image_mixed_with_text_stays_text(tmp_path):
    (tmp_path / "a.png").write_bytes(_png_bytes(40, 20))
    src = "| c |\n| --- |\n| see ![one](a.png) here |\n"
    backend = MemoryBackend(width=40, height=20, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    panel.add(MarkdownView(src, base_dir=str(tmp_path)), x=0, y=0, w=40, h=20)
    panel.render()
    assert backend.image_calls == []  # an image inline within text never draws


def test_table_cell_image_missing_file_falls_back_to_alt_text(tmp_path):
    src = "| c |\n| --- |\n| ![a chart](gone.png) |\n"
    backend = MemoryBackend(width=40, height=20, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView(src, base_dir=str(tmp_path))
    panel.add(view, x=0, y=0, w=40, h=20)
    panel.render()
    assert backend.image_calls == []
    body = [r for r in view._rows if r.table and not r.table.hline][-1]
    cell_text = "".join(
        t for _x, _w, _a, lines in body.table.cells for line in lines for t, _s, _h in line
    )
    assert cell_text == "a chart"


# --- remote (http/https) images -----------------------------------------------


def test_remote_image_alt_while_loading_then_swaps_in(tmp_path, monkeypatch):
    from puikit import _remote_image

    png = tmp_path / "r.png"
    png.write_bytes(_png_bytes(40, 20))
    url = "https://example.test/r.png"
    state = {"ready": False, "on_done": None}

    def fake_get(u, on_done=None):
        assert u == url
        state["on_done"] = on_done
        return str(png) if state["ready"] else None

    monkeypatch.setattr(_remote_image, "get", fake_get)
    backend = MemoryBackend(width=20, height=40, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    view = MarkdownView(f"![loading cat]({url})")
    panel.add(view, x=0, y=0, w=20, h=40)
    panel.render()

    # While the fetch is in flight: the alt text renders as a plain line and
    # the view rides the animation tick (TUI has no main-thread dispatch).
    row = view._rows[0]
    assert row.image is None
    assert "loading cat" in "".join(t for t, _s, _h in row.spans)
    assert view._remote_pending
    assert backend.tick_callbacks

    # The download lands (worker-thread side), the tick drains it: the alt
    # line becomes the real image at its aspect height.
    state["ready"] = True
    state["on_done"](url)
    assert view._remote_dirty
    backend.run_animation_ticks()
    row = view._rows[0]
    assert row.image is not None and row.image[0] == str(png)
    assert not view._remote_ticking
    assert backend.tick_callbacks == []


def test_remote_image_settled_download_caught_by_natural_repaint(tmp_path, monkeypatch):
    # Without a tick in between, an ordinary render after the download settles
    # must also pick it up (the draw-start drain).
    from puikit import _remote_image

    png = tmp_path / "r.png"
    png.write_bytes(_png_bytes(40, 20))
    url = "https://example.test/r2.png"
    state = {"ready": False}

    def fake_get(u, on_done=None):
        return str(png) if state["ready"] else None

    monkeypatch.setattr(_remote_image, "get", fake_get)
    backend = MemoryBackend(width=20, height=40, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    view = MarkdownView(f"![w]({url})")
    panel.add(view, x=0, y=0, w=20, h=40)
    panel.render()
    assert view._rows[0].image is None

    state["ready"] = True
    view._remote_dirty = True  # what _on_remote_done sets from the worker
    panel.render()
    assert view._rows[0].image is not None and view._rows[0].image[0] == str(png)


# --- hyperlinks --------------------------------------------------------------


def test_click_link_opens_url():
    opened = []

    class OpeningBackend(MemoryBackend):
        def open_url(self, url):
            opened.append(url)
            return True

    backend = OpeningBackend(width=40, height=8, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView("see [docs](http://x) here")
    panel.add(view, x=0, y=0, w=40, h=8)
    panel.render()
    # Click on the word "docs" (starts at column 4).
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=5, y=0))
    assert opened == ["http://x"]


def test_link_hover_requests_pointer_cursor():
    shapes = []

    class CursorBackend(MemoryBackend):
        def set_pointer_shape(self, shape):
            shapes.append(shape)

    caps = CapabilityProfile({**PROFILE_GUI_DESKTOP, "pointer_shape": True})
    backend = CursorBackend(width=40, height=8, capabilities=caps)
    panel = Panel(backend)
    view = MarkdownView("see [docs](http://x) here")
    panel.add(view, x=0, y=0, w=40, h=8)
    panel.render()

    # Over plain text ("see"): no link cursor this frame.
    panel.dispatch_event(Event(type=EventType.MOUSE_MOVE, x=0.0, y=0.0))
    panel.render()
    assert shapes[-1] is None

    # Over the link word "docs" (starts at column 4): a pointing hand.
    panel.dispatch_event(Event(type=EventType.MOUSE_MOVE, x=5.0, y=0.0))
    panel.render()
    assert shapes[-1] == "pointer"


def test_click_outside_link_does_nothing():
    opened = []

    class OpeningBackend(MemoryBackend):
        def open_url(self, url):
            opened.append(url)
            return True

    backend = OpeningBackend(width=40, height=8, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView("see [docs](http://x) here")
    panel.add(view, x=0, y=0, w=40, h=8)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=0, y=0))  # on "see"
    assert opened == []


def test_link_falls_back_to_clipboard_without_os_open(backend):
    if backend.capabilities.supports("os_open"):
        pytest.skip("covered by the GUI open test")
    panel = Panel(backend)
    view = MarkdownView("[docs](http://x)")
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=0))
    assert panel.get_clipboard() == "http://x"


_LINE_DOC = "> quoted line\n\n---\n"


class _VectorBackend(MemoryBackend):
    """Memory backend that keeps ``vector_shapes`` on (the base MemoryBackend
    forces it off, being a character grid) so a widget's vector-stroke path can
    be exercised off-screen. A distinct base-unit size makes strokes sub-unit."""

    def __init__(self, **kw):
        super().__init__(capabilities=PROFILE_GUI_DESKTOP, **kw)

    @property
    def capabilities(self):
        return self._capabilities  # unmodified: vector_shapes stays True

    @property
    def base_size(self):
        return (8, 16)


def test_rule_and_quote_are_hairlines_not_glyphs_on_gui():
    # The horizontal rule (─) and the blockquote bar (│) must reach a vector
    # backend as real strokes, never box-drawing characters.
    backend = _VectorBackend(width=20, height=8)
    texts: list[str] = []
    fills: list[tuple] = []
    orig_text, orig_fill = backend.draw_text, backend.fill_rect

    def text_spy(x, y, text, style=None):
        texts.append(text)
        return orig_text(x, y, text) if style is None else orig_text(x, y, text, style)

    def fill_spy(x, y, w, h, style=None):
        fills.append((x, y, w, h))
        return orig_fill(x, y, w, h) if style is None else orig_fill(x, y, w, h, style)

    backend.draw_text, backend.fill_rect = text_spy, fill_spy
    panel = Panel(backend)
    panel.add(MarkdownView(_LINE_DOC), x=0, y=0, w=20, h=8)
    panel.render()
    joined = "".join(texts)
    assert "─" not in joined and "│" not in joined  # no box glyphs on GUI
    # Both structural lines are thinner than a base unit (device-pixel strokes).
    assert any(0 < h < 1.0 or 0 < w < 1.0 for _, _, w, h in fills)


def test_rule_and_quote_are_glyphs_on_tui():
    backend = MemoryBackend(width=20, height=8, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(MarkdownView(_LINE_DOC), x=0, y=0, w=20, h=8)
    panel.render()
    joined = "".join(backend.snapshot())
    assert "─" in joined and "│" in joined  # grid keeps the box glyphs


# --- GitHub-flavored extensions ----------------------------------------------


def _roles(runs, needle):
    for text, roles, href in runs:
        if needle in text:
            return roles, href
    raise AssertionError(f"no run containing {needle!r}")


def test_parse_strikethrough():
    roles, _ = _roles(_parse_inline("keep ~~drop~~ keep"), "drop")
    assert "strike" in roles


def test_strikethrough_renders_attribute(backend):
    panel = Panel(backend)
    panel.add(MarkdownView("~~x~~"), x=0, y=0, w=24, h=8)
    panel.render()
    assert backend.style_at(0, 0).attr & TextAttribute.STRIKETHROUGH


def test_single_tilde_is_literal():
    roles, _ = _roles(_parse_inline("a ~b~ c"), "~b~")
    assert "strike" not in roles


def test_angle_autolink_and_bare_url():
    runs = _parse_inline("see <https://a.test> and http://b.test now")
    assert _roles(runs, "https://a.test") == (frozenset({"link"}), "https://a.test")
    assert _roles(runs, "http://b.test") == (frozenset({"link"}), "http://b.test")


def test_bare_url_trailing_punctuation_trimmed():
    # The sentence period is not part of the link.
    roles, href = _roles(_parse_inline("go to https://a.test. ok"), "https://a.test")
    assert href == "https://a.test" and "link" in roles


def test_email_autolink_gets_mailto():
    _, href = _roles(_parse_inline("mail <me@x.test> please"), "me@x.test")
    assert href == "mailto:me@x.test"


def test_reference_link_resolves_and_def_is_hidden():
    sems = parse_markdown("see [the docs][d] now\n\n[d]: https://ref.test\n")
    para = next(s for s in sems if s.block == "para")
    _, href = _roles(para.runs, "the docs")
    assert href == "https://ref.test"
    # The definition line itself renders nothing.
    assert not any("ref.test" in t for s in sems for t, _, _ in s.runs)


def test_shortcut_reference_link():
    sems = parse_markdown("[Puikit] rocks\n\n[puikit]: https://p.test\n")
    para = next(s for s in sems if s.block == "para")
    _, href = _roles(para.runs, "Puikit")
    assert href == "https://p.test"


def test_setext_headings():
    sems = parse_markdown("Big\n===\n\nSmall\n---\n")
    heads = [(s.block, s.level) for s in sems if s.block == "heading"]
    assert heads == [("heading", 1), ("heading", 2)]


def test_setext_dash_beats_horizontal_rule():
    # A '---' directly under paragraph text is a heading underline, not a rule.
    sems = parse_markdown("Title\n---\n")
    assert sems[0].block == "heading" and sems[0].level == 2
    assert all(s.block != "rule" for s in sems)


def test_bare_dashes_stay_a_rule():
    sems = parse_markdown("para\n\n---\n")
    assert any(s.block == "rule" for s in sems)


def test_task_list_items():
    sems = [s for s in parse_markdown("- [ ] todo\n- [x] done\n") if s.block == "list"]
    assert [s.checked for s in sems] == [False, True]
    assert sems[0].prefix.endswith("☐ ") and sems[1].prefix.endswith("☑ ")
    # The checkbox marker is stripped from the item text.
    assert sems[0].runs[0][0] == "todo"


def test_task_checkbox_renders(backend):
    panel = Panel(backend)
    panel.add(MarkdownView("- [x] done"), x=0, y=0, w=24, h=8)
    panel.render()
    assert "☑" in backend.snapshot()[0]


def test_hard_line_break_splits_a_row(backend):
    # Without the break these fit on one row; the two trailing spaces force two.
    panel = Panel(backend)
    panel.add(MarkdownView("alpha  \nbeta"), x=0, y=0, w=24, h=8)
    panel.render()
    snap = backend.snapshot()
    assert snap[0].startswith("alpha") and snap[1].startswith("beta")


def test_backslash_hard_break():
    sems = parse_markdown("alpha\\\nbeta\n")
    # The break becomes a literal newline in the flowed run; the '\' is dropped.
    assert sems[0].runs[0][0] == "alpha\nbeta"


def test_nested_blockquote_depth():
    sems = parse_markdown("> outer\n> > inner\n")
    depths = [s.quote_depth for s in sems if s.runs]
    assert depths == [1, 2]


def test_blockquote_multiline_reflows():
    sems = parse_markdown("> one\n> two\n")
    quoted = [s for s in sems if s.quote_depth]
    assert len(quoted) == 1  # two source lines flow into one paragraph
    assert quoted[0].runs[0][0] == "one two"


def test_table_parses_alignment():
    sems = parse_markdown("| L | C | R |\n| :- | :-: | -: |\n| a | b | c |\n")
    tbl = next(s.table for s in sems if s.block == "table")
    assert tbl.aligns == ["left", "center", "right"]
    assert len(tbl.rows) == 1 and len(tbl.header) == 3


def _table_key_cell(cell: str):
    """The first cell of a one-row table, as ``(text, roles)`` pairs."""
    src = f"| Key(s) | Action |\n| --- | --- |\n| {cell} | Go to the root |\n"
    tbl = next(s.table for s in parse_markdown(src) if s.block == "table")
    return [(text, roles) for text, roles, _ in tbl.rows[-1][0]]


def test_table_row_resolves_only_the_pipe_escape():
    # GFM singles out "\|" because it is the only way a pipe reaches a cell.
    # Every other backslash is the inline parser's, and consuming it here ate
    # the character behind it too.
    assert _split_table_row(r"| a \| b | c |") == ["a | b", "c"]
    assert _split_table_row(r"| `\` | c |") == [r"`\`", "c"]
    assert _split_table_row(r"| C:\Users | c |") == [r"C:\Users", "c"]


def test_table_code_span_keeps_a_literal_backslash():
    # A key bound to backslash is a real case (xefm's "go to root"); it used to
    # render as an empty code span, the backslash and its closing backtick both
    # swallowed before the inline parser ever saw them.
    assert _table_key_cell(r"`\`") == [("\\", frozenset({"code"}))]
    assert _table_key_cell(r"`C:\Users`") == [(r"C:\Users", frozenset({"code"}))]


def test_table_cell_still_takes_an_escaped_pipe():
    assert _table_key_cell(r"`\|`") == [("|", frozenset({"code"}))]


def test_table_renders_cells_and_borders(backend):
    panel = Panel(backend)
    doc = "| Name | Age |\n| :-- | --: |\n| Bob | 30 |\n"
    panel.add(MarkdownView(doc), x=0, y=0, w=30, h=10)
    panel.render()
    joined = "".join(backend.snapshot())
    assert all(cell in joined for cell in ("Name", "Age", "Bob", "30"))
    assert "─" in joined and "│" in joined  # boxed grid


def test_table_uses_box_drawing_junctions_on_tui():
    backend = MemoryBackend(width=24, height=10, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(MarkdownView("| A | B |\n|-|-|\n| 1 | 2 |\n"), x=0, y=0, w=24, h=10)
    panel.render()
    joined = "".join(backend.snapshot())
    # A connected grid: real corners, tees, and a cross where the bars meet.
    assert "┌" in joined and "┐" in joined  # top corners
    assert "└" in joined and "┘" in joined  # bottom corners
    assert "┼" in joined  # the header/body separator crossing a column bar


def test_table_borders_are_strokes_not_glyphs_on_gui():
    # On a vector backend the whole frame is device-thin strokes; no box glyphs.
    backend = _VectorBackend(width=30, height=16)
    texts: list[str] = []
    fills: list[tuple] = []
    orig_text, orig_fill = backend.draw_text, backend.fill_rect

    def text_spy(x, y, text, style=None):
        texts.append(text)
        return orig_text(x, y, text) if style is None else orig_text(x, y, text, style)

    def fill_spy(x, y, w, h, style=None):
        fills.append((x, y, w, h))
        return orig_fill(x, y, w, h) if style is None else orig_fill(x, y, w, h, style)

    backend.draw_text, backend.fill_rect = text_spy, fill_spy
    panel = Panel(backend)
    panel.add(MarkdownView("| A | B |\n|-|-|\n| 1 | 2 |\n"), x=0, y=0, w=30, h=16)
    panel.render()
    joined = "".join(texts)
    assert not any(g in joined for g in "─│┼┌┐└┘┬┴├┤")  # no box glyphs on GUI
    assert all(cell in joined for cell in "AB12")  # cells still drawn
    assert any(0 < w < 1.0 or 0 < h < 1.0 for _, _, w, h in fills)  # thin strokes


def test_table_cell_has_vertical_inner_margin_on_gui():
    # Cell text must not sit flush against the horizontal rules: at least ~1px of
    # inner top margin between the top rule and the header text on a vector backend.
    backend = _VectorBackend(width=30, height=16)
    text_ys: dict[str, float] = {}
    hlines: list[float] = []
    orig_text, orig_fill = backend.draw_text, backend.fill_rect

    def text_spy(x, y, text, style=None):
        text_ys[text] = y
        return orig_text(x, y, text) if style is None else orig_text(x, y, text, style)

    def fill_spy(x, y, w, h, style=None):
        if w > 1.0 and h < 1.0:  # a horizontal rule stroke
            hlines.append(y)
        return orig_fill(x, y, w, h) if style is None else orig_fill(x, y, w, h, style)

    backend.draw_text, backend.fill_rect = text_spy, fill_spy
    panel = Panel(backend)
    panel.add(MarkdownView("| Head |\n|-|\n| val |\n"), x=0, y=0, w=30, h=16)
    panel.render()
    base_h = backend.base_size[1]
    margin_units = text_ys["Head"] - min(hlines)
    assert margin_units * base_h >= 1.0  # at least one device pixel of clearance


def test_table_rows_are_distinguished_by_background_banding(backend):
    # Instead of an inter-row rule, the header takes a distinct fill and body
    # rows zebra-stripe, so rows read apart without extra vertical lines.
    panel = Panel(backend)
    doc = "| H |\n|-|\n| r0 |\n| r1 |\n| r2 |\n"
    panel.add(MarkdownView(doc), x=0, y=0, w=16, h=12)
    panel.render()
    snap = backend.snapshot()

    def row_bg(needle):
        y = next(i for i, r in enumerate(snap) if needle in r)
        return backend.style_at(snap[y].index(needle), y).bg

    assert row_bg("H") == _HEADER_BG      # header band
    assert row_bg("r0") is None            # first body row: surface
    assert row_bg("r1") == _STRIPE_BG      # zebra stripe
    assert row_bg("r2") is None            # back to surface


def test_table_uses_inter_row_lines_not_zebra_on_gui():
    # On a vector backend rows are separated by a cheap hairline between each one
    # (not zebra bands); only the header keeps a fill.
    backend = _VectorBackend(width=30, height=20)
    hrules: set[float] = set()
    bands: list[tuple] = []
    orig = backend.fill_rect

    def spy(x, y, w, h, style=None):
        bg = style.bg if style else None
        if w > 1 and h < 0.5:
            hrules.add(round(y, 2))
        if bg in (_HEADER_BG, _STRIPE_BG) and w > 1:
            bands.append(bg)
        return orig(x, y, w, h) if style is None else orig(x, y, w, h, style)

    backend.fill_rect = spy
    panel = Panel(backend)
    panel.add(MarkdownView("| N |\n|-|\n| a |\n| b |\n| c |\n"), x=0, y=0, w=30, h=20)
    panel.render()
    # top, header/body, two between the three body rows, bottom = five rules.
    assert len(hrules) == 5
    # Header fills; body rows do not zebra-stripe on GUI.
    assert _HEADER_BG in bands
    assert _STRIPE_BG not in bands


def test_table_band_fill_stays_inside_the_border_columns_on_tui():
    # The header/stripe fill must not paint over the column rules — a border
    # column keeps the surface background.
    backend = MemoryBackend(width=20, height=10, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(MarkdownView("| H | K |\n|-|-|\n| a | b |\n"), x=0, y=0, w=20, h=10)
    panel.render()
    snap = backend.snapshot()
    hy = next(i for i, r in enumerate(snap) if "H" in r)
    row = snap[hy]
    bar_col = row.index("│")
    assert backend.style_at(bar_col, hy).bg is None                 # rule: surface
    assert backend.style_at(row.index("H"), hy).bg == _HEADER_BG     # cell: filled


def test_table_below_an_image_stays_on_the_grid_on_tui(tmp_path):
    # A screenshot above the table: its aspect height is fractional (7.5 rows
    # here), and every row after it started mid-cell. The column bars then
    # truncated to the row above -- drawn over the ┌ ┬ ┼ junctions and missing
    # from each cell's last line -- and two wrapped lines rounded onto one row.
    (tmp_path / "shot.png").write_bytes(_png_bytes(300, 120))
    caps = CapabilityProfile({**PROFILE_TUI, "images": True})
    backend = MemoryBackend(width=24, height=30, capabilities=caps)
    panel = Panel(backend)
    doc = "![s](shot.png)\n\n| A | B |\n|-|-|\n| one two three four | 2 |\n"
    view = MarkdownView(doc, base_dir=str(tmp_path))
    panel.add(view, x=0, y=0, w=24, h=30)
    panel.render()
    assert all(t == int(t) for t in view._row_tops)
    rows = ["".join(r) for r in backend.snapshot()]
    top = next(i for i, r in enumerate(rows) if "┌" in r)
    assert "┬" in rows[top] and "├" in rows[top + 2] and "┼" in rows[top + 2]
    assert "one two three" in rows[top + 3] and "four" in rows[top + 4]
    for line in (top + 1, top + 3, top + 4):
        assert rows[line].startswith("│") and rows[line].count("│") == 3, rows[line]
    assert "└" in rows[top + 5]


def test_table_rules_match_the_column_bar_color_on_tui():
    # The junctions and ── runs were auto-inked to a text floor while the bars
    # were not, so the rules read brighter than the bars they join.
    from puikit import Item, VSplit
    from puikit.color import LC_BODY, legible_ink
    from puikit.theme import THEME_TUI

    muted = (70, 74, 86)  # a theme whose rule color sits below the body floor
    theme = replace(THEME_TUI, muted_text=muted)
    assert legible_ink(muted, theme.surfaces["content"], LC_BODY) != muted
    backend = MemoryBackend(width=20, height=10, capabilities=PROFILE_TUI)
    panel = Panel(backend, theme=theme)
    panel.auto_ink = True  # as a host app (XeFM) runs it
    view = MarkdownView("| H | K |\n|-|-|\n| a | b |\n")
    panel.set_layout(VSplit(Item(view, hints={"surface": "content"})))
    panel.render()
    snap = backend.snapshot()
    my = next(i for i, r in enumerate(snap) if "┼" in r)
    by = next(i for i, r in enumerate(snap) if "a" in r)
    bar = backend.style_at(snap[by].index("│"), by).fg
    assert backend.style_at(snap[my].index("┼"), my).fg == bar
    assert backend.style_at(snap[my].index("─"), my).fg == bar == muted


def test_table_cell_wraps_japanese_at_the_column_edge():
    # East Asian text has no spaces: it used to move to the next line as one
    # "word" after a Latin one, leaving the first line nearly empty.
    view = MarkdownView("| 内容 |\n|-|\n| Microsoft の署名付きで通常のアプリとして |\n")
    backend = MemoryBackend(width=24, height=10, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=10)
    panel.render()
    body = [r for r in view._rows if r.table and not r.table.hline and not r.table.header][0]
    lines = ["".join(t for t, _s, _h in line) for line in body.table.cells[0][3]]
    assert lines[0].startswith("Microsoft の")
    assert "".join(lines).replace(" ", "") == "Microsoftの署名付きで通常のアプリとして"


def test_japanese_wrap_keeps_kinsoku():
    from puikit.widgets.markdown_view import _wrap_spans
    measure = lambda t, _s: sum(2 if ord(c) > 0x2E80 else 1 for c in t)
    st = Style()
    rows = _wrap_spans([("あいうえ。かきく（けこ）", st, None)], 8, measure, word=True)
    texts = ["".join(t for t, _s, _h in r) for r in rows]
    assert all(not t.startswith(("。", "）")) for t in texts), texts
    assert all(not t.endswith("（") for t in texts), texts
    assert "".join(texts) == "あいうえ。かきく（けこ）"


def test_table_columns_keep_short_words_whole():
    # The AI_AGENT_SESSIONS shape: a column of short keys beside long prose.
    # Scaling every column by the same factor squeezed the key column to a few
    # cells ("pro|mpt|_ar|gs") because of its neighbour's length; each column
    # now keeps its longest word and the prose does the wrapping.
    prose = " ".join(["word"] * 60)
    doc = f"| Key | What it is |\n|-|-|\n| prompt_args | {prose} |\n| env | Extra |\n"
    view = MarkdownView(doc)
    backend = MemoryBackend(width=60, height=40, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=60, h=40)
    panel.render()
    body = next(r for r in view._rows if r.table and not r.table.hline and not r.table.header)
    key_lines = body.table.cells[0][3]
    assert ["".join(t for t, _s, _h in ln) for ln in key_lines] == ["prompt_args"]
    assert body.table.edges[-1] <= 60


def test_column_widths_follow_automatic_table_layout():
    from puikit.widgets.markdown_view import _column_widths
    # Everything fits unwrapped: max-content.
    assert _column_widths([3, 4], [5, 10], 20) == [5, 10]
    # Words fit: min-content first, the rest by how much more each wants.
    assert _column_widths([11, 4], [11, 400], 50) == [11, 39]
    assert _column_widths([2, 2], [6, 10], 10) == [4, 6]
    # Not even the words fit: min-content scaled down together, floored.
    assert _column_widths([10, 30], [10, 30], 20) == [5, 15]
    assert _column_widths([1, 40], [1, 40], 20)[0] == 3.0


def test_column_widths_take_html_percentages():
    from puikit.widgets.markdown_view import _column_widths
    # Half and half of the whole width: a long word on the left (the README's
    # video URL) no longer takes the room an image on the right wanted.
    assert _column_widths([80, 0], [80, 60], 100, [0.5, 0.5]) == [50, 50]
    # The table grows only as far as its content needs at those shares.
    assert _column_widths([5, 5], [10, 20], 100, [0.5, 0.5]) == [20, 20]
    # A column without a share gets what the others leave.
    assert _column_widths([5, 5], [10, 200], 100, [0.25, None]) == [25, 75]
    # Shares over the whole are ignored, as are none at all.
    assert _column_widths([3, 4], [5, 10], 20, [0.8, 0.8]) == [5, 10]
    assert _column_widths([3, 4], [5, 10], 20, [None, None]) == [5, 10]


def test_table_right_alignment(backend):
    panel = Panel(backend)
    doc = "| N |\n| --: |\n| 7 |\n"
    panel.add(MarkdownView(doc), x=0, y=0, w=12, h=8)
    panel.render()
    # The lone digit hugs the right edge of its (widened) column, not the left.
    body = next(row for row in backend.snapshot() if "7" in row)
    assert body.index("7") > body.index("│")


def test_anchor_link_scrolls_to_heading():
    doc = "\n".join(["[go](#target-section)"] + [""] * 30 + ["## Target Section", "body"])
    view = MarkdownView(doc)
    backend = MemoryBackend(width=30, height=6, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=30, h=6)
    panel.render()
    assert view.offset == 0.0
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=1, y=0))
    assert view.offset > 0.0  # jumped down toward the heading


# --- incremental search -------------------------------------------------------
#
# A host viewer (XeFM's file viewer) drives these; the widget owns match finding,
# scroll-to-match and highlighting over its own wrapped layout. Every row is one
# base unit tall here, so display row i sits at content offset i. A jump outside
# the viewport's comfort band centers the match (see widgets/_scroll.py): with
# the 8-unit viewport used below the centering shift is int((8 - 1) / 2) = 3,
# so a far match at row i lands at offset i - 3 — the offset assertions below
# rely on both facts.


def _paras(*texts: str) -> str:
    """Blank-line-separated paragraphs, so each stays its own (unwrapped) row."""
    return "\n\n".join(texts)


def test_search_finds_matching_rows(backend):
    view = MarkdownView(_paras("alpha", "beta", "gamma alpha", "delta"))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    # Two paragraphs contain 'alpha' (rows 0 and 4; blanks are rows 1/3/5).
    assert view.search_set("alpha") == 2
    assert view._search_rows == [0, 4]
    assert view.search_status() == (1, 2)          # first match current
    assert view.offset == 0.0                       # row 0 already at top


def test_search_is_case_insensitive(backend):
    view = MarkdownView(_paras("Alpha", "beta"))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    assert view.search_set("ALPHA") == 1
    assert view.search_status() == (1, 1)


def test_search_scrolls_to_nearest_and_navigates(backend):
    # 20 paragraphs; 'needle' in #0, #5, #8 -> display rows 0, 10, 16. A far
    # jump centers the match: offset = row - 3 (clamped to 0 at the top).
    parts = [f"line{i} needle" if i in (0, 5, 8) else f"line{i}" for i in range(20)]
    view = MarkdownView(_paras(*parts))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    assert view.search_set("needle") == 3
    assert view._search_rows == [0, 10, 16]
    assert view._search_pos == 0 and view.offset == 0.0
    view.search_navigate(1)
    assert view._search_pos == 1 and view.offset == 7.0
    view.search_navigate(1)
    assert view._search_pos == 2 and view.offset == 13.0
    view.search_navigate(1)                          # wraps to first
    assert view._search_pos == 0 and view.offset == 0.0
    view.search_navigate(-1)                         # wraps back to last
    assert view._search_pos == 2 and view.offset == 13.0


def test_search_navigate_within_view_does_not_scroll(backend):
    # Both matches sit inside the viewport's comfort band, so walking between
    # them leaves the scroll alone (no jump for a match already in view).
    view = MarkdownView(_paras("needle", "x", "needle", "y"))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    assert view.search_set("needle") == 2
    assert view._search_rows == [0, 4]
    assert view.offset == 0.0
    view.search_navigate(1)
    assert view._search_pos == 1 and view.offset == 0.0
    view.search_navigate(-1)
    assert view._search_pos == 0 and view.offset == 0.0


def test_search_nearest_match_at_or_after_offset(backend):
    parts = [f"line{i} needle" if i in (0, 8) else f"line{i}" for i in range(20)]
    view = MarkdownView(_paras(*parts))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    view.scroll_by(6.0)                              # viewport top at row 6
    assert view.offset == 6.0
    view.search_set("needle")                        # nearest at/after row 6 -> row 16
    assert view._search_pos == 1 and view.offset == 13.0  # centered: 16 - 3


def test_search_no_match_restores_origin(backend):
    parts = [f"line{i} hit" if i == 9 else f"line{i}" for i in range(20)]
    view = MarkdownView(_paras(*parts))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    view.scroll_by(5.0)
    view.search_begin()                              # origin = 5.0 (current top)
    assert view.search_set("hit") == 1               # scrolls away to row 18
    assert view.offset == 15.0                       # centered: 18 - 3
    assert view.search_set("hit-nope") == 0          # extend to a dead pattern
    assert view.search_status() == (0, 0)
    assert view.offset == 5.0                        # back to the search origin


def test_search_accept_keeps_scroll_cancel_restores(backend):
    parts = [f"line{i} needle" if i == 6 else f"line{i}" for i in range(20)]
    view = MarkdownView(_paras(*parts))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()

    view.search_begin()                              # origin = 0
    view.search_set("needle")
    assert view.offset == 9.0                         # row 12, centered: 12 - 3
    view.search_accept()                              # keep scroll, drop chrome
    assert view.offset == 9.0
    assert view._search_pattern == "" and view._search_rows == []

    view.search_begin()                              # new origin = 9
    view.search_set("line0")
    assert view.offset == 0.0
    view.search_cancel()                             # restore origin
    assert view.offset == 9.0
    assert view._search_pattern == "" and view._search_rows == []


def test_search_highlights_matched_glyphs(backend):
    view = MarkdownView(_paras("alpha beta", "gamma"))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    view.search_set("alpha")
    panel.render()                                    # repaint with highlights
    snap = backend.snapshot()
    row = next(y for y, r in enumerate(snap) if "alpha" in r)
    col = snap[row].index("alpha")
    expected = _search_bg(view.style.bg or DEFAULT_THEME.surface_bg("content"), True)
    # The matched glyphs carry the (current-match) highlight background; the next
    # column (the space after 'alpha') does not.
    assert backend.style_at(col, row).bg == expected
    assert backend.style_at(col + len("alpha"), row).bg != expected


def test_search_highlight_preserves_run_color(backend):
    # A match landing inside an inline-code run keeps the code color, only its
    # background is tinted — the highlight overlays style, it doesn't replace it.
    from puikit.widgets.markdown_view import _CODE_FG

    view = MarkdownView("plain `codeword` plain")
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=40, h=8)
    panel.render()
    view.search_set("codeword")
    panel.render()
    snap = backend.snapshot()
    row = next(y for y, r in enumerate(snap) if "codeword" in r)
    col = snap[row].index("codeword")
    st = backend.style_at(col, row)
    expected = _search_bg(view.style.bg or DEFAULT_THEME.surface_bg("content"), True)
    assert st.bg == expected                          # highlighted
    assert st.fg == _CODE_FG                           # still the inline-code color


def test_search_highlight_covers_the_full_sized_heading_row():
    # A match in a sized heading tints the whole (taller-than-a-cell) heading row,
    # not just the top body cell: the tint is a fill_rect at the row's own height,
    # because draw_text's own background fills exactly one base cell (which would
    # leave the bottom of a 2x-tall heading glyph un-highlighted). See the
    # _draw_search_row fill/redraw path.
    backend = SizedBackend(width=40, height=30, capabilities=PROFILE_GUI_DESKTOP)
    fills: list[tuple[float, float, float, float, object]] = []
    orig_fill = backend.fill_rect

    def fill_spy(x, y, w, h, style=None):
        fills.append((x, y, w, h, style.bg if style else None))
        return orig_fill(x, y, w, h) if style is None else orig_fill(x, y, w, h, style)

    backend.fill_rect = fill_spy
    view = MarkdownView("# needle heading")
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=40, h=30)
    panel.render()
    heading_h = view._rows[0].height
    assert heading_h == DEFAULT_HEADING_SCALES[1]     # 2x a body cell, so > 1.0
    view.search_set("needle")
    panel.render()                                    # repaint with highlights
    expected = _search_bg(view.style.bg or DEFAULT_THEME.surface_bg("content"), True)
    hl_fills = [f for f in fills if f[4] == expected]
    assert hl_fills                                   # the tint was painted...
    assert all(h == heading_h for _, _, _, h, _ in hl_fills)  # ...to the full row height


def test_search_recomputes_on_rewrap():
    # A word that wraps to a different display row on a narrower pane still
    # resolves to a match after the re-layout (the match set is keyed on the
    # wrap width and rebuilt when it changes).
    view = MarkdownView("aaa bbb ccc needle ddd eee fff")
    backend = MemoryBackend(width=40, height=8, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=40, h=8)
    panel.render()
    assert view.search_set("needle") == 1
    wide_row = view._search_rows[0]
    # Re-lay-out narrower so the paragraph wraps onto more rows.
    panel.remove(view)
    narrow = MemoryBackend(width=10, height=8, capabilities=PROFILE_TUI)
    panel2 = Panel(narrow)
    panel2.add(view, x=0, y=0, w=10, h=8)
    panel2.render()                                   # _sync_search rebuilds the set
    assert view._search_rows and "needle" in "".join(narrow.snapshot())
    # The match row index tracked the re-wrap (more rows -> larger index).
    assert view._search_rows[0] >= wide_row


def test_clear_search_drops_highlights(backend):
    view = MarkdownView(_paras("alpha", "beta"))
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    view.search_set("alpha")
    assert view._search_rows
    view.clear_search()
    assert view._search_pattern == "" and view._search_rows == [] and view._search_pos == -1


# --- text selection + copy ----------------------------------------------------

_SEL_DOC = "# Title\n\nsome **bold** and `code` and a [link](http://x.com)\n"


def _drag(panel, x0, y0, x1, y1):
    """A press -> drag -> release gesture, in widget-local base units."""
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=float(x0), y=float(y0)))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=float(x1), y=float(y1)))
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=float(x1), y=float(y1)))


def _mk(backend, source=_SEL_DOC, selectable=True, w=60, h=12):
    panel = Panel(backend)
    view = MarkdownView(source, selectable=selectable)
    panel.add(view, x=0, y=0, w=w, h=h)
    panel.render()
    return panel, view


def test_not_selectable_by_default(backend):
    _panel, view = _mk(backend, selectable=False)
    _drag(_panel, 0, 0, 100, 0)
    assert view.selection_text() == ""  # a drag on an inert view selects nothing


def test_select_all_and_copy_plain(backend):
    panel, view = _mk(backend)
    panel.dispatch_event(Event(type=EventType.KEY, key="a", modifiers={"cmd"}))
    assert view.selection_text() == "Title\n\nsome bold and code and a link\n"
    panel.dispatch_event(Event(type=EventType.KEY, key="c", modifiers={"cmd"}))
    # MemoryBackend has no clipboard_rich, so the rich reps drop to plain text.
    assert backend.get_clipboard() == "Title\n\nsome bold and code and a link\n"


def test_selection_html_carries_formatting(backend):
    panel, view = _mk(backend)
    panel.dispatch_event(Event(type=EventType.KEY, key="a", modifiers={"cmd"}))
    html = view.selection_html()
    assert "<h1>" in html and "</h1>" in html          # heading structure
    assert "<strong>bold</strong>" in html             # bold run
    assert "<code>code</code>" in html                 # inline code -> monospace
    assert '<a href="http://x.com">link</a>' in html   # link target


def test_drag_selects_a_row(backend):
    panel, view = _mk(backend)
    _drag(panel, 0, 0, 100, 0)               # across the heading row (wide x)
    assert view.selection_text() == "Title"
    assert view.selection_html() == "<html><body><h1>Title</h1></body></html>"


def test_double_click_selects_word(backend):
    panel, view = _mk(backend)
    # Row 2 is the paragraph; double-click lands on a word and grabs it whole.
    row2_y = view._row_tops[2]
    pos = view._pos_at(6.0, row2_y)          # somewhere inside "bold"
    for _ in range(2):                        # two presses at the same spot -> word
        panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=6.0, y=row2_y))
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=6.0, y=row2_y))
    assert view.selection_text() == "bold"


def _select_all(panel):
    panel.dispatch_event(Event(type=EventType.KEY, key="a", modifiers={"cmd"}))


@pytest.mark.parametrize("w", range(4, 40))
def test_copy_does_not_carry_the_wrap(backend, w):
    # Wherever the view wraps, the copy is the text: words keep their space,
    # Japanese gains none, a hard break and a paragraph break stay.
    source = ("# A heading of words\n\nsome plain words, wrapped somewhere  \nhard break\n\n"
              "日本語の文章は、空白なしで折り返されます。\n\n- an item of the list\n")
    panel, view = _mk(backend, source=source, w=w, h=12)
    _select_all(panel)
    lines = [ln.strip() for ln in view.selection_text().split("\n")]
    assert [ln.lstrip("•-* ") for ln in lines if ln] == [
        "A heading of words", "some plain words, wrapped somewhere", "hard break",
        "日本語の文章は、空白なしで折り返されます。", "an item of the list"]
    html = view.selection_html()
    assert html.count("<h1>") == 1 and "<h1>A heading of words</h1>" in html
    assert "日本語の文章は、空白なしで折り返されます。" in html


def test_copy_of_a_wrapped_code_line_is_one_line(backend):
    code = "first = call(argument, another)\n    second = 2"
    panel, view = _mk(backend, source=f"```\n{code}\n```", w=16, h=12)
    assert len(view._rows) > 2
    _select_all(panel)
    assert view.selection_text().strip("\n") == code


def test_partial_selection_across_a_wrap(backend):
    panel, view = _mk(backend, source="alpha beta gamma delta", w=11, h=6)
    assert view._rows[1].joint is not None
    view._sel_anchor, view._sel_cursor = (0, 0, 0, 6), (1, 0, 0, 5)
    assert view.selection_text() == "beta gamma"
    assert view.selection_html() == "<html><body>beta gamma</body></html>"


def test_copy_of_a_wrapped_table_cell_adds_no_space(backend):
    source = ("| 名前 | 説明 |\n|---|---|\n"
              "| 項目 | 日本語の長い説明が折り返されます |\n| two | some words that wrap |\n")
    panel, view = _mk(backend, source=source, w=24, h=20)
    assert any(len(c[3]) > 1 for row in view._rows if row.table for c in row.table.cells)
    _select_all(panel)
    assert "項目\t日本語の長い説明が折り返されます" in view.selection_text()
    assert "two\tsome words that wrap" in view.selection_text()
    assert "<td>日本語の長い説明が折り返されます</td>" in view.selection_html()


def test_drag_suppresses_link_open(backend):
    opened = []

    class OpeningBackend(MemoryBackend):
        def open_url(self, url):
            opened.append(url)
            return True

    be = OpeningBackend(width=60, height=12, capabilities=PROFILE_GUI_DESKTOP)
    panel, view = _mk(be)
    # Drag across the paragraph row that ends on the link, then a click is
    # synthesized on release — the drag must swallow it, not open the URL.
    row2_y = view._row_tops[2]
    _drag(panel, 0, row2_y, 100, row2_y)
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=100, y=row2_y))
    assert opened == []
    assert "link" in view.selection_text()


def test_set_source_clears_selection(backend):
    panel, view = _mk(backend)
    panel.dispatch_event(Event(type=EventType.KEY, key="a", modifiers={"cmd"}))
    assert view.selection_text()
    view.set_source("new content")
    assert view.selection_text() == ""


_TABLE_DOC = (
    "Intro\n\n"
    "| Name | Qty |\n|------|-----|\n| Apple | 3 |\n| Pear | 7 |\n\n"
    "Outro\n"
)


def _first(view, pred):
    return next(i for i, r in enumerate(view._rows) if pred(r))


def test_table_select_all_copies_cells(backend):
    panel, view = _mk(backend, source=_TABLE_DOC, w=40, h=16)
    panel.dispatch_event(Event(type=EventType.KEY, key="a", modifiers={"cmd"}))
    # Plain: tab-separated cells, one line per table text row (borders drop out).
    assert "Name\tQty" in view.selection_text()
    assert "Apple\t3" in view.selection_text()
    assert "Pear\t7" in view.selection_text()
    # HTML: a real table, header cells as <th>, body as <td> (no redundant <strong>).
    html = view.selection_html()
    assert "<table>" in html and "</table>" in html
    assert "<th>Name</th>" in html and "<th>Qty</th>" in html
    assert "<tr><td>Apple</td><td>3</td></tr>" in html


def test_table_partial_cell_selection(backend):
    panel, view = _mk(backend, source=_TABLE_DOC, w=40, h=16)
    body = _first(view, lambda r: r.table is not None
                  and not r.table.hline and not r.table.header)  # the "Apple" row
    y = view._row_tops[body]
    text_x = view._rows[body].table.cells[0][0]  # first cell's text origin
    # Drag from the cell start across 3 glyphs -> "App".
    view._sel_anchor = view._pos_at(text_x, y)
    view._sel_cursor = view._pos_at(text_x + 3.0, y)
    assert view._sel_anchor == (body, 0, 0, 0)
    assert view.selection_text() == "App"
    assert view.selection_html() == "<html><body><table><tr><td>App</td></tr></table></body></html>"


def test_table_cell_selection_is_highlighted(backend):
    # The selected cell text must paint the theme's selection background — a table
    # row draws itself and continues, so its highlight overlay is easy to miss.
    panel, view = _mk(backend, source=_TABLE_DOC, w=40, h=16)
    body = _first(view, lambda r: r.table is not None
                  and not r.table.hline and not r.table.header)  # the "Apple" row
    y = view._row_tops[body]
    text_x = view._rows[body].table.cells[0][0]
    view._sel_anchor = view._pos_at(text_x, y)
    view._sel_cursor = view._pos_at(text_x + 5.0, y)  # "Apple"
    panel.render()
    row_y = int(y)
    line = backend.snapshot()[row_y]
    sel_bg = DEFAULT_THEME.text_selection_bg
    painted = "".join(
        line[cx] for cx in range(len(line)) if backend.style_at(cx, row_y).bg == sel_bg
    )
    assert painted == "Apple"


def test_table_empty_cell_keeps_column(backend):
    # A middle empty cell still emits an empty column (tab / <td></td>) so the
    # row keeps its shape on paste.
    doc = "| A | B | C |\n|---|---|---|\n| x |  | z |\n"
    panel, view = _mk(backend, source=doc, w=40, h=10)
    panel.dispatch_event(Event(type=EventType.KEY, key="a", modifiers={"cmd"}))
    assert "x\t\tz" in view.selection_text()
    assert "<td>x</td><td></td><td>z</td>" in view.selection_html()


def test_table_double_click_selects_cell_word(backend):
    panel, view = _mk(backend, source=_TABLE_DOC, w=40, h=16)
    body = _first(view, lambda r: r.table is not None
                  and not r.table.hline and not r.table.header)
    y = view._row_tops[body]
    text_x = view._rows[body].table.cells[0][0]
    for _ in range(2):  # double-click inside "Apple"
        panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=text_x + 1.0, y=y))
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=text_x + 1.0, y=y))
    assert view.selection_text() == "Apple"


def test_hit_test_on_indented_row(backend):
    # A fenced code line hangs at a left pad (row.x0 > 0); the pointer x and the
    # spans' x are both absolute, so an absolute-x hit lands on the right glyph.
    panel, view = _mk(backend, source="```\nhello_world = 42\n```\n")
    row, y = view._rows[0], view._row_tops[0]
    assert row.x0 > 0
    glyphs = view._row_glyphs(0)
    _r, _c, _l, col = view._pos_at(row.x0 + 6.0, y)   # 6 glyphs in from content start
    assert glyphs[col] == "w"                  # "hello_" is 6 chars
    assert view._pos_at(0.0, y) == (0, 0, 0, 0)  # left of the pad -> row start


# --- drag past the edge auto-scrolls ------------------------------------------


class _Clock:
    """A monotonic clock the test advances by hand, so the time-based
    auto-scroll rate is deterministic."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(_input.time, "monotonic", c)
    return c


def test_selection_drag_below_the_view_scrolls_and_extends(backend, clock):
    doc = "\n\n".join(f"paragraph {i} text" for i in range(40))
    panel, view = _mk(backend, source=doc, h=6)
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0.0, y=0.0))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=2.0, y=40.0))
    on_screen = view.selection_text()
    for _ in range(10):
        clock.advance(1 / 60)
        backend.run_animation_ticks()
    assert view.offset > 0
    # Rows the pointer could never reach have joined the selection.
    assert len(view.selection_text()) > len(on_screen)
    assert view.selection_text().startswith("paragraph 0")


def test_selection_drag_release_stops_the_edge_scroll(backend, clock):
    doc = "\n\n".join(f"paragraph {i} text" for i in range(40))
    panel, view = _mk(backend, source=doc, h=6)
    panel.dispatch_event(Event(type=EventType.MOUSE_DOWN, x=0.0, y=0.0))
    panel.dispatch_event(Event(type=EventType.MOUSE_DRAG, x=2.0, y=40.0))
    clock.advance(1 / 60)
    backend.run_animation_ticks()
    panel.dispatch_event(Event(type=EventType.MOUSE_UP, x=2.0, y=40.0))
    settled = (view.offset, view.selection_text())
    for _ in range(10):
        clock.advance(1 / 60)
        backend.run_animation_ticks()
    assert (view.offset, view.selection_text()) == settled
    assert backend.tick_callbacks == []


def test_search_matcher_unions_extra_rows(backend):
    # A host-plugged matcher (e.g. Migemo) adds rows the literal test misses;
    # its spans are drawn by the same highlight pass. (pattern, text) -> spans
    # or None for "no opinion".
    view = MarkdownView(_paras("聖杯の話", "the grail row", "plain"))

    def matcher(pattern, text):
        if pattern != "grail":
            return None
        i = text.find("聖杯")
        return [(i, i + 2)] if i >= 0 else []

    view.search_matcher = matcher
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    assert view.search_set("grail") == 2           # literal row + matcher row
    assert view._search_rows == [0, 2]
    panel.render()                                  # draws the matcher spans


def test_search_matcher_none_result_stays_literal(backend):
    view = MarkdownView(_paras("聖杯の話", "the grail row"))
    view.search_matcher = lambda pattern, text: None
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    assert view.search_set("grail") == 1
    assert view._search_rows == [2]


# --- on_link: a per-view link handler ----------------------------------------

def _opening_backend(opened, **kw):
    class OpeningBackend(MemoryBackend):
        def open_url(self, url):
            opened.append(url)
            return True
    return OpeningBackend(**kw)


def test_on_link_sees_a_clicked_href_first_whatever_its_scheme():
    opened, seen = [], []
    backend = _opening_backend(opened, width=40, height=8, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView("see [docs](myapp:page/2) here",
                        on_link=lambda url: seen.append(url) or True)
    panel.add(view, x=0, y=0, w=40, h=8)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=5, y=0))
    assert seen == ["myapp:page/2"]
    assert opened == []          # handled: the OS never hears of it


def test_a_declining_on_link_leaves_the_builtin_behavior():
    opened, seen = [], []
    backend = _opening_backend(opened, width=40, height=8, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    view = MarkdownView("see [docs](http://x) here",
                        on_link=lambda url: seen.append(url) or False)
    panel.add(view, x=0, y=0, w=40, h=8)
    panel.render()
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=5, y=0))
    assert seen == ["http://x"] and opened == ["http://x"]


def test_each_view_has_its_own_handler():
    a, b = [], []
    va = MarkdownView("[x](s:1)", on_link=lambda u: a.append(u) or True)
    vb = MarkdownView("[x](s:1)", on_link=lambda u: b.append(u) or True)
    va.follow_link("s:1")
    assert a == ["s:1"] and b == []
    vb.follow_link("s:2")
    assert b == ["s:2"]


# --- keyboard link focus -------------------------------------------------------

def _key(name, mods=()):
    return Event(type=EventType.KEY, key=name, modifiers=frozenset(mods))


def _shown(source, *, width=40, height=8, caps=PROFILE_TUI, **kw):
    backend = MemoryBackend(width=width, height=height, capabilities=caps)
    panel = Panel(backend)
    view = MarkdownView(source, **kw)
    panel.add(view, x=0, y=0, w=width, h=height)
    panel.render()
    return backend, panel, view


def test_focus_advance_walks_links_in_document_order(backend):
    _b, _p, view = _shown("[one](u:1) and [two](u:2)\n\n[three](u:3)")
    hrefs = []
    while view.focus_advance(1):
        hrefs.append(view.focused_link)
    assert hrefs == ["u:1", "u:2", "u:3"]
    # Off the end: the focus is cleared and the step is refused, so the focus
    # order can move on past the view.
    assert view.focused_link is None


def test_focus_advance_backwards():
    _b, _p, view = _shown("[one](u:1) and [two](u:2)")
    assert view.focus_advance(-1) and view.focused_link == "u:2"
    assert view.focus_advance(-1) and view.focused_link == "u:1"
    assert not view.focus_advance(-1)


def test_a_wrapped_link_is_one_stop():
    _b, _p, view = _shown("[a link long enough to wrap twice](u:1) [next](u:2)", width=12)
    assert view.focus_advance(1) and view.focused_link == "u:1"
    assert view.focus_advance(1) and view.focused_link == "u:2"


def test_links_in_a_table_are_stops():
    _b, _p, view = _shown("| Key | Action |\n| --- | --- |\n| `C` | [copy](a:copy) |\n"
                          "| `M` | [move](a:move) |", width=40, height=10)
    assert view.focus_advance(1) and view.focused_link == "a:copy"
    assert view.focus_advance(1) and view.focused_link == "a:move"


def test_enter_follows_the_focused_link_and_is_inert_without_one():
    seen = []
    _b, _p, view = _shown("[one](u:1)", on_link=lambda u: seen.append(u) or True)
    assert not view.handle_event(_key("enter"))
    view.focus_advance(1)
    assert view.handle_event(_key("enter"))
    assert seen == ["u:1"]


def test_the_focused_link_is_highlighted(backend):
    panel = Panel(backend)
    view = MarkdownView("[one](u:1) two")
    panel.add(view, x=0, y=0, w=20, h=8)
    panel.render()
    fill = DEFAULT_THEME.selection_active_bg
    assert backend.style_at(1, 0).bg != fill
    view.focus_advance(1)
    panel.render()
    assert backend.style_at(1, 0).bg == fill       # inside "one"
    assert backend.style_at(5, 0).bg != fill       # "two" is not the link


def test_stepping_scrolls_the_link_into_view():
    source = "\n\n".join(f"para {i}" for i in range(30)) + "\n\n[end](u:end)"
    _b, panel, view = _shown(source, height=6)
    assert view.offset == 0
    assert view.focus_advance(1) and view.focused_link == "u:end"
    assert view.offset > 0
    panel.render()


def test_the_first_step_starts_from_the_viewport():
    source = "[top](u:top)\n\n" + "\n\n".join(f"para {i}" for i in range(30)) + "\n\n[low](u:low)"
    _b, panel, view = _shown(source, height=6)
    view.offset = 40.0
    panel.render()
    assert view.focus_advance(1) and view.focused_link == "u:low"


def test_panel_tab_reaches_the_links_of_a_focused_view():
    """The Panel's Tab traversal asks the focused leaf to consume the step, so
    a top-level view's links are stops in the ordinary focus order."""
    _b, panel, view = _shown("[one](u:1) [two](u:2)")
    panel.set_focused(view)
    panel.dispatch_event(_key("tab"))
    assert view.focused_link == "u:1"
    panel.dispatch_event(_key("tab"))
    assert view.focused_link == "u:2"
    panel.dispatch_event(_key("tab", {"shift"}))
    assert view.focused_link == "u:1"


def test_set_source_drops_the_link_focus():
    _b, panel, view = _shown("[one](u:1)")
    view.focus_advance(1)
    view.set_source("[other](u:9)")
    panel.render()
    assert view.focused_link is None


# --- code-block copy button -----------------------------------------------------

_CODE_DOC = "Intro [docs](u:1)\n\n```\nfirst line\n  second\n```\n\nafter\n\n~~~py\nx = 1\n~~~"


def test_code_copy_is_off_by_default():
    _b, _p, view = _shown(_CODE_DOC, height=20)
    assert all(row.copy_block < 0 for row in view._rows)
    assert view.focus_advance(1) and view.focused_link == "u:1"
    assert not view.focus_advance(1)


def test_code_copy_puts_the_button_on_each_blocks_first_row():
    backend, _p, view = _shown(_CODE_DOC, height=20, code_copy=True)
    firsts = [(i, row) for i, row in enumerate(view._rows) if row.copy_label >= 0]
    assert [row.copy_label for _, row in firsts] == [0, 1]
    for i, row in firsts:
        # Right-aligned at the end of the block's first line: no row of its own.
        text = _row_text(backend, i).rstrip()
        assert text.endswith("Copy") and row.spans and row.code_bg is not None
    assert not any(r.copy_block >= 0 for r in view._rows)  # no bands on a grid


def test_a_long_first_line_wraps_short_of_the_button():
    backend, _p, view = _shown("```\n" + "x" * 60 + "\n```", width=40, height=6,
                               code_copy=True)
    first = next(i for i, r in enumerate(view._rows) if r.copy_label >= 0)
    line = _row_text(backend, first)
    assert line.rstrip().endswith("Copy") and "x Copy" not in line
    assert line.count("x") < 40 - 6


def test_on_a_vector_backend_copy_shows_on_hover_over_bands():
    backend = _VectorBackend(width=40, height=10)
    panel = Panel(backend)
    view = MarkdownView("```\nabc\n```", code_copy=True)
    panel.add(view, x=0, y=0, w=40, h=10)
    panel.render()
    rows = view._rows
    # Thin bands above and below the line, chrome to a selection.
    assert rows[0].copy_block >= 0 and rows[-1].copy_block >= 0
    assert 0 < rows[0].height < 1
    first = next(i for i, r in enumerate(rows) if r.copy_label >= 0)
    assert view._link_hits == []  # no pointer over it: no button
    panel.dispatch_event(Event(type=EventType.MOUSE_MOVE, x=5, y=1))  # over the block
    panel.render()
    assert any(h[4].startswith("\x00code-copy:") for h in view._link_hits)
    assert first == 1


def test_a_bullet_dots_its_first_row():
    sems = parse_markdown("::: bullet success\nhello\n\nmore\n:::\n\n::: bullet\nx\n:::")
    dotted = [s for s in sems if s.dot is not None]
    assert [d.dot for d in dotted] == [("success", 0.0), ("", 0.0)]
    assert all(s.inset == 2.0 for s in sems if s.runs)
    backend, _p, view = _shown("::: bullet error\nhello\n:::", width=30)
    assert backend.snapshot()[0].startswith("●")
    assert backend.style_at(0, 0).fg == (241, 76, 76)


def test_bullets_in_a_row_are_joined_by_a_timeline():
    doc = ("::: bullet success\none\n\ntwo\n:::\n\n::: bullet\nthree\n:::\n\n"
           "::: box\nyou\n:::\n\n::: bullet\nfour\n:::")
    backend, _p, view = _shown(doc, width=30, height=20)
    lines = backend.snapshot()
    dots = [i for i, line in enumerate(lines) if line.startswith("●")]
    assert len(dots) == 3
    # From under the first dot down to the second: a bar in the gutter.
    assert all(lines[y].startswith("│") for y in range(dots[0] + 1, dots[1]))
    # The user's box breaks it: nothing between the second dot and the third.
    assert not any(lines[y].startswith("│") for y in range(dots[1] + 1, dots[2]))
    assert len(view._timeline(view._rows)) == 1


def test_plain_text_between_bullets_breaks_the_timeline():
    _b, _p, view = _shown("::: bullet\na\n:::\n\nplain\n\n::: bullet\nb\n:::",
                          width=30, height=10)
    assert view._timeline(view._rows) == []


def test_a_theme_switch_lays_the_text_out_in_the_new_colors():
    from dataclasses import replace as _replace
    backend, panel, view = _shown("::: box\nyou\n:::\n\nplain", width=30, height=6)
    x = next(i for i, ch in enumerate(backend.snapshot()[0]) if ch == "y")
    before = backend.style_at(x, 0).bg
    assert before == panel.theme.button_secondary_bg
    panel.theme = _replace(panel.theme, button_secondary_bg=(10, 200, 30))
    panel.render()
    assert backend.style_at(x, 0).bg == (10, 200, 30)
    # The view's own style (an app setting its colors from the theme) too.
    view.style = Style(fg=(1, 2, 3))
    panel.render()
    row = next(i for i, line in enumerate(backend.snapshot()) if line.startswith("plain"))
    assert backend.style_at(0, row).fg == (1, 2, 3)


def test_the_copy_buttons_are_tab_stops_and_enter_copies_the_block():
    seen = []
    _b, panel, view = _shown(_CODE_DOC, height=20, code_copy=True,
                             on_link=lambda u: seen.append(u) or True)
    assert view.focus_advance(1) and view.focused_link == "u:1"
    assert view.focus_advance(1)
    assert view.handle_event(_key("enter"))
    assert panel.get_clipboard() == "first line\n  second"
    assert view.focus_advance(1)
    assert view.handle_event(_key("enter"))
    assert panel.get_clipboard() == "x = 1"
    assert seen == []                        # on_link never hears of a button


@pytest.mark.parametrize("caps", [PROFILE_TUI, PROFILE_GUI_DESKTOP])
def test_a_click_copies_and_the_button_reads_copied(caps):
    backend, panel, view = _shown("```\nabc\n```", width=30, caps=caps, code_copy=True)
    assert _row_text(backend, 0).rstrip().endswith("Copy")
    x = _row_text(backend, 0).index("Copy")
    panel.dispatch_event(Event(type=EventType.MOUSE_CLICK, x=x + 1, y=0))
    assert panel.get_clipboard() == "abc"
    panel.render()
    assert _row_text(backend, 0).rstrip().endswith("Copied")
    view.focus_advance(1)                    # moving on resets the label
    panel.render()
    assert _row_text(backend, 0).rstrip().endswith("Copy")


def test_a_selection_leaves_the_button_out():
    _b, _p, view = _shown("```\nabc\n```\n\ntail", height=10, code_copy=True,
                          selectable=True)
    view._select_all()
    assert "Copy" not in view.selection_text()
    assert view.selection_text().startswith("abc")
    assert "Copy" not in view.selection_html()


def test_search_does_not_match_the_button():
    _b, _p, view = _shown("```\nabc\n```", height=10, code_copy=True)
    assert view.search_set("Copy") == 0


def _row_text(backend, y):
    return "".join(backend.snapshot()[y])


def test_a_longer_fence_holds_a_shorter_one():
    sems = parse_markdown("````\n```\ninner\n```\n````\nafter")
    assert sems[0].block == "code"
    assert [t for t, _, _ in sems[0].runs] == ["```", "inner", "```"]
    assert sems[-1].block == "para"


def test_a_fence_closes_only_on_its_own_character_and_a_bare_line():
    sems = parse_markdown("```\n~~~\n``` not a close\n```\n")
    assert [t for t, _, _ in sems[0].runs] == ["~~~", "``` not a close"]


def test_focus_stop_kinds_names_links_and_copy_buttons():
    assert MarkdownView("plain").focus_stop_kinds == frozenset()
    assert MarkdownView("see [docs](u:1)").focus_stop_kinds == {"link"}
    assert MarkdownView("| a |\n| - |\n| [x](u:1) |").focus_stop_kinds == {"link"}
    assert MarkdownView("```\nx\n```").focus_stop_kinds == frozenset()   # no button
    assert MarkdownView("```\nx\n```", code_copy=True).focus_stop_kinds == {"copy"}
    both = MarkdownView("[a](u:1)\n\n```\nx\n```", code_copy=True)
    assert both.focus_stop_kinds == {"link", "copy"}


# --- sliced layout ------------------------------------------------------------
#
# A long document is laid out a slice per frame on animation ticks, so opening
# it never stalls the UI thread for the whole layout. A zero slice makes each
# frame lay out only what it must show, which keeps these tests deterministic.

_LONG_DOC = "\n\n".join(
    f"## Section {i}\n\nParagraph {i} with enough words to wrap across a line or two."
    for i in range(200)
)


def _sliced_view(monkeypatch, profile=PROFILE_GUI_DESKTOP, source=_LONG_DOC):
    from puikit.widgets import markdown_view
    monkeypatch.setattr(markdown_view, "_LAYOUT_SLICE", 0.0)
    backend = MemoryBackend(width=30, height=10, capabilities=profile)
    panel = Panel(backend)
    view = MarkdownView(source)
    panel.add(view, x=0, y=0, w=30, h=10)
    panel.render()
    return backend, panel, view


def _whole_layout(profile=PROFILE_GUI_DESKTOP, source=_LONG_DOC):
    backend = MemoryBackend(width=30, height=10, capabilities=profile)
    panel = Panel(backend)
    view = MarkdownView(source)
    panel.add(view, x=0, y=0, w=30, h=10)
    panel.render()
    view._extend_layout()  # whatever the first frame's slice left
    return view


@pytest.mark.parametrize("profile", [PROFILE_TUI, PROFILE_GUI_DESKTOP])
def test_long_document_lays_out_over_ticks(monkeypatch, profile):
    backend, _panel, view = _sliced_view(monkeypatch, profile)
    # The first frame lays out the visible rows, not the whole document.
    assert not view._layout_done
    assert view._row_tops[-1] >= 10
    assert "Section 0" in "\n".join(backend.snapshot())
    first = len(view._rows)
    for _ in range(10_000):
        if not backend.tick_callbacks:
            break
        backend.run_animation_ticks()
    assert view._layout_done
    assert len(view._rows) > first
    # Built in slices, it is the same layout built at once.
    whole = _whole_layout(profile)
    assert view._row_tops == whole._row_tops
    assert view._anchors == whole._anchors


def test_short_document_lays_out_in_its_first_frame(monkeypatch):
    backend, _panel, view = _sliced_view(monkeypatch, source="# Title\n\nshort")
    assert view._layout_done
    assert not backend.tick_callbacks


def test_still_backend_finishes_the_layout_in_one_frame(monkeypatch):
    still = CapabilityProfile(PROFILE_TUI, animation_ticks=False)
    backend, _panel, view = _sliced_view(monkeypatch, still)
    assert view._layout_done
    assert view._row_tops == _whole_layout(still)._row_tops


def test_end_key_finishes_a_partial_layout(monkeypatch):
    _backend, _panel, view = _sliced_view(monkeypatch)
    assert view._handle_key("end")
    assert view._layout_done
    assert view.offset == pytest.approx(view._row_tops[-1] - view._view_h)


def test_scrolling_lays_out_the_rows_scrolled_to(monkeypatch):
    _backend, _panel, view = _sliced_view(monkeypatch)
    view.scroll_by(40.0)
    assert view.offset == pytest.approx(40.0)
    assert view._row_tops[-1] >= 40.0 + view._view_h


def test_search_sees_rows_not_yet_laid_out(monkeypatch):
    _backend, _panel, view = _sliced_view(monkeypatch)
    view.search_begin()
    assert view.search_set("Section 199") == 1
    assert view._layout_done


def test_heading_jump_reaches_a_heading_not_yet_laid_out(monkeypatch):
    _backend, _panel, view = _sliced_view(monkeypatch)
    view.follow_link("#section-150")
    assert view._layout_done
    assert view.offset > 0


# --- update_source: a document that grows while it is read --------------------


def _md_panel(backend, source, **kw):
    panel = Panel(backend)
    view = MarkdownView(source, **kw)
    panel.add(view, x=0, y=0, w=24, h=8)
    panel.render()
    return panel, view


def test_update_source_reuses_the_unchanged_lines(backend):
    paras = "\n\n".join(f"para {i}" for i in range(20))
    panel, view = _md_panel(backend, paras)
    view._extend_layout()
    kept = list(view._rows[:4])
    view.update_source(paras + " more")
    panel.render()
    view._extend_layout()
    # The rows of the lines before the change are the very same objects.
    assert view._rows[:4] == kept
    assert all(a is b for a, b in zip(view._rows[:4], kept))
    assert any("more" in "".join(t for t, _s, _h in r.spans) for r in view._rows)


def test_update_source_keeps_the_scroll_position(backend):
    paras = "\n\n".join(f"para {i}" for i in range(30))
    panel, view = _md_panel(backend, paras)
    view.scroll_by(5)
    offset = view.offset
    view.update_source(paras + "\n\nnew")
    panel.render()
    assert view.offset == offset


def test_follow_end_keeps_showing_the_end(backend):
    panel, view = _md_panel(backend, "start")
    view.follow_end = True
    text = "start"
    for i in range(30):
        text += f"\n\nline {i}"
        view.update_source(text)
        panel.render()
    assert view.offset > 0
    assert view.offset + view._view_h >= view._row_tops[-1] - 1e-3
    assert any("line 29" in row for row in ("".join(r) for r in backend.snapshot()))


def test_follow_end_lets_the_reader_scroll_away(backend):
    text = "\n\n".join(f"line {i}" for i in range(30))
    panel, view = _md_panel(backend, text)
    view.follow_end = True
    view.update_source(text + "\n\nx")
    panel.render()
    view.scroll_by(-4)
    offset = view.offset
    view.update_source(text + "\n\nxy")
    panel.render()
    assert view.offset == offset


def test_update_source_keeps_a_selection_before_the_change(backend):
    text = "alpha beta\n\ngamma"
    panel, view = _md_panel(backend, text, selectable=True)
    view._sel_anchor, view._sel_cursor = (0, 0, 0, 0), (0, 0, 0, 5)
    view.update_source(text + " delta")
    panel.render()
    assert view.selection_text() == "alpha"
    view.update_source("changed")
    panel.render()
    assert view.selection_text() == ""


# --- fenced containers (::: box / ::: indent) ----------------------------------


def test_fenced_containers_parse_into_insets_and_boxes():
    src = ("before\n\n::: box\nmine\n\n```\n:::\n```\n:::\n\n::: indent\nreply\n:::\n\n"
           "::: unknown\nplain\n:::\n\n::: box\nsecond\n:::")
    sems = parse_markdown(src)
    by = {"".join(t for t, _, _ in s.runs): s for s in sems if s.runs}
    assert by["before"].inset == 0 and by["before"].box is None
    mine = by["mine"]
    assert mine.box == (0, 0.0, 0.0) and mine.inset > 0 and mine.inset_r > 0
    code = [s for s in sems if s.block == "code"][0]
    assert code.box == mine.box  # a ':::' line in a code block is code
    assert [t for t, _, _ in code.runs] == [":::"]
    assert by["reply"].inset > 0 and by["reply"].box is None
    assert by["plain"].inset == 0  # an unknown name keeps its content as is
    assert by["second"].box[0] == 1  # boxes count in document order
    # The panel's bands above and below its content.
    assert sum(1 for s in sems if s.block == "pad") == 4


def test_a_box_in_an_indent_moves_with_it():
    sems = parse_markdown("::: indent\n::: box\nx\n:::\n:::")
    [x] = [s for s in sems if s.runs]
    assert x.box[1] > 0 and x.inset > x.box[1]


def test_a_box_fills_its_rows_on_tui():
    backend, _p, view = _shown("top\n\n::: box\nhello\n:::\n\nafter", width=30)
    row = next(y for y in range(8) if "hello" in backend.snapshot()[y])
    x = backend.snapshot()[row].index("hello")
    assert x > 0  # inside the panel's side padding
    bg = DEFAULT_THEME.button_secondary_bg
    assert backend.style_at(0, row).bg == bg  # the panel spans the row
    assert backend.style_at(x, row).bg == bg  # the text sits on it
    assert backend.style_at(0, 0).bg != bg


def test_a_box_is_one_rounded_panel_on_gui():
    backend = _VectorBackend(width=30, height=10)
    rects = []
    orig = backend.draw_round_rect

    def spy(x, y, w, h, radius, style, hints):
        rects.append((x, y, w, h, style))
        return orig(x, y, w, h, radius, style, hints)

    backend.draw_round_rect = spy
    panel = Panel(backend)
    panel.add(MarkdownView("::: box\none\n\ntwo\n:::"), x=0, y=0, w=30, h=10)
    panel.render()
    [(x, y, w, h, style)] = rects  # one panel for all its rows
    assert style.bg == DEFAULT_THEME.button_secondary_bg and h > 3


def test_a_field_box_looks_like_the_text_field_on_gui():
    # A chat's earlier messages over its message field (xefm#1019): the
    # field's fill, border and corner, its text inset and its band.
    from puikit.widgets.base import CONTROL_HEIGHT
    backend = _VectorBackend(width=30, height=10)
    rects = []
    orig = backend.draw_round_rect

    def spy(x, y, w, h, radius, style, hints):
        rects.append((radius, h, style))
        return orig(x, y, w, h, radius, style, hints)

    backend.draw_round_rect = spy
    panel = Panel(backend)
    panel.add(MarkdownView("::: box field\none\n:::"), x=0, y=0, w=30, h=10)
    panel.render()
    [(radius, h, style)] = rects
    assert radius == 4.0 and style.bg == DEFAULT_THEME.control_bg
    assert style.fg == DEFAULT_THEME.control_border
    assert abs(h - CONTROL_HEIGHT) < 0.05  # one line: as tall as the field
    sems = parse_markdown("::: box field\none\n:::")
    [one] = [s for s in sems if s.runs]
    assert one.inset == 1.0 and one.box[0] == (0, "field")


def test_selection_skips_container_fences():
    _b, panel, view = _shown("::: box\nhello\n:::\n\n::: indent\nworld\n:::", width=30)
    view._select_all()
    panel.render()
    text = view.selection_text()
    assert "hello" in text and "world" in text and ":::" not in text


def test_pad_x_narrows_the_column_and_keeps_the_bar_at_the_edge():
    src = "\n\n".join(f"word {n} " * 6 for n in range(30))
    backend, panel, view = _shown(src, width=40, height=8)
    view.pad_x = 5
    panel.render()
    snap = backend.snapshot()
    assert all(line[:5].strip() == "" for line in snap)  # blank on the left
    rows_x = [r.x0 for r in view._rows if r.spans]
    assert min(rows_x) == 5
    # The scrollbar still draws in the view's last column, past the padding.
    assert any(line[39] != " " or backend.style_at(39, y) != backend.style_at(38, y)
               for y, line in enumerate(snap))
    assert all(line[34:39].strip() == "" for line in snap)


def test_a_tab_in_code_is_drawn_as_its_columns_on_tui():
    # A terminal skips the cells a tab moves over: drawn raw, the last frame's
    # text showed through and the line ran past the block (xefm#1019).
    backend, _p, view = _shown("```\n1\tone\n```", width=30)
    row = next(y for y in range(6) if "one" in backend.snapshot()[y])
    line = backend.snapshot()[row]
    assert "\t" not in line and line.index("one") - line.index("1") == 4
    from puikit.widgets.markdown_view import _code_texts
    assert _code_texts(parse_markdown("```\n1\tone\n```")) == ["1\tone"]  # Copy keeps it


def test_a_field_box_has_half_block_bands_on_tui():
    # Half a cell above and below the text, as a text field gets on a vector
    # backend: a row each, half in the panel (xefm#1019).
    backend, _p, view = _shown("top\n\n::: box field\nhello\n:::\n\nafter", width=30)
    rows = backend.snapshot()
    y = next(i for i, r in enumerate(rows) if "hello" in r)
    assert "▄" in rows[y - 1] and "▀" in rows[y + 1]
    x = rows[y - 1].index("▄")
    field = DEFAULT_THEME.control_bg
    assert backend.style_at(x, y - 1).fg == field
    assert backend.style_at(x, y + 1).fg == field
    assert backend.style_at(rows[y].index("hello"), y).bg == field


# --- CommonMark / GitHub fidelity ---------------------------------------------


def _plain(runs):
    return [(t, set(r)) for t, r, _ in runs]


def test_emphasis_nests_through_a_delimiter_stack():
    runs = _parse_inline("*(none; **Subshell Here** in mode)*")
    assert _plain(runs) == [("(none; ", {"italic"}), ("Subshell Here", {"italic", "bold"}),
                            (" in mode)", {"italic"})]
    runs = _parse_inline("**between *a* and *b***")
    assert ("b", {"bold", "italic"}) in _plain(runs)
    assert "*" not in "".join(t for t, _, _ in runs)


def test_a_lone_star_does_not_pair_with_a_later_closer():
    runs = _parse_inline("wildcards (*, ?, []) and *inside* one")
    assert _plain(runs) == [("wildcards (*, ?, []) and ", set()), ("inside", {"italic"}),
                            (" one", set())]


def test_code_span_drops_one_padding_space_each_side():
    assert _plain(_parse_inline("`` ` ``")) == [("`", {"code"})]
    assert _plain(_parse_inline("`` `x` is `` y"))[0] == ("`x` is", {"code"})
    assert _plain(_parse_inline("`  two  `")) == [(" two ", {"code"})]


def test_code_span_closes_only_on_an_equal_backtick_run():
    assert _plain(_parse_inline("``a`b``")) == [("a`b", {"code"})]


def test_entities_decode():
    assert "".join(t for t, _, _ in _parse_inline("a &amp; &lt;dir&gt; &#169;")) == "a & <dir> ©"


def test_inline_html_tags_apply_their_roles():
    assert _plain(_parse_inline("<kbd>method</kbd> x")) == [("method", {"code"}), (" x", set())]
    assert _plain(_parse_inline("<b>`role`</b>: y"))[0] == ("role", {"bold", "code"})
    runs = _parse_inline('<a href="https://x.y">go</a>')
    assert runs == [("go", frozenset({"link"}), "https://x.y")]
    assert "".join(t for t, _, _ in _parse_inline("a<br>b <span>c</span><!-- hid -->")) == "a\nb c"


def test_a_placeholder_tag_stays_text():
    assert "".join(t for t, _, _ in _parse_inline("run <dir> as <name>")) == "run <dir> as <name>"


def test_list_item_takes_lazy_continuation_lines():
    sems = [s for s in parse_markdown("- one\nlazy two\n- three") if s.block != "blank"]
    assert [s.block for s in sems] == ["list", "list"]
    assert "".join(t for t, _, _ in sems[0].runs) == "one lazy two"


def test_only_an_item_numbered_one_interrupts_a_paragraph():
    sems = [s for s in parse_markdown("default\n3) and more\n1. real") if s.block != "blank"]
    assert [s.block for s in sems] == ["para", "list"]
    assert "3) and more" in "".join(t for t, _, _ in sems[0].runs)


def test_next_item_ends_a_paragraph_inside_an_item():
    src = "1. a\n\n   para in a\n2. b\n3. c"
    sems = [s for s in parse_markdown(src) if s.block != "blank"]
    assert [s.block for s in sems] == ["list", "para", "list", "list"]


def test_list_depth_follows_content_columns():
    sems = [s for s in parse_markdown("10. a\n    - b\n- c") if s.block == "list"]
    assert [s.level for s in sems] == [0, 1, 0]


def test_indented_code_block():
    sems = [s for s in parse_markdown("para\n\n    code line\n      more\n\nafter") if s.block != "blank"]
    assert [s.block for s in sems] == ["para", "code", "para"]
    assert [t for t, _, _ in sems[1].runs] == ["code line", "  more"]


def test_four_spaces_continue_a_paragraph():
    sems = [s for s in parse_markdown("para\n    still para") if s.block != "blank"]
    assert [s.block for s in sems] == ["para"]


def test_fence_in_a_list_item_loses_the_item_indent_and_sits_under_it():
    src = "1. step\n\n   ```\n   cmd\n     arg\n   ```\n\n   more\n\nout"
    sems = [s for s in parse_markdown(src) if s.block != "blank"]
    code = next(s for s in sems if s.block == "code")
    assert [t for t, _, _ in code.runs] == ["cmd", "  arg"]
    assert code.inset > 0
    more = next(s for s in sems if s.block == "para" and s.runs[0][0] == "more")
    assert more.inset == code.inset
    out = next(s for s in sems if s.block == "para" and s.runs[0][0] == "out")
    assert out.inset == 0


def test_html_comment_block_is_hidden():
    sems = [s for s in parse_markdown("<!-- a\nb -->\ntext") if s.block != "blank"]
    assert [s.block for s in sems] == ["para"]


def test_html_block_images_and_heading():
    src = '<p>\n  <a href="x"><img src="a.svg" alt="A" /></a>\n  <img src="b.png">\n</p>\n\n<h2 align="center">Title</h2>'
    sems = [s for s in parse_markdown(src) if s.block != "blank"]
    row = next(s for s in sems if s.block == "images")
    assert [(src, alt, href) for src, alt, href, _w, _h in row.images] == [
        ("a.svg", "A", "x"), ("b.png", "", None)]
    assert any(s.block == "heading" and s.level == 2 for s in sems)


def test_html_images_split_at_text_and_take_width_attrs():
    src = '<p><img src="a.png" width="280"> <img src="b.png" height="20px"> words <img src="c.png" width="50%"></p>'
    blocks = [s for s in parse_markdown(src) if s.block != "blank"]
    assert [s.block for s in blocks] == ["images", "para", "images"]
    assert [(w, h) for _s, _a, _h, w, h in blocks[0].images] == [(280, None), (None, 20)]
    assert blocks[2].images[0][3] is None


def _png_file(tmp_path, name, w, h):
    path = tmp_path / name
    path.write_bytes(_png_bytes(w, h))
    return str(path)


def _gui_rows(src, base_dir, width=60):
    view = MarkdownView(src, base_dir=base_dir)
    backend = MemoryBackend(width=width, height=20, capabilities=PROFILE_GUI_DESKTOP)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=width, h=20)
    panel.render()
    return view, [r for r in view._rows if r.images]


def test_html_images_flow_side_by_side_and_wrap(tmp_path):
    for name in "abc":
        _png_file(tmp_path, name + ".png", 190, 36)
    src = ('<p>\n  <a href="https://w"><img src="a.png"></a>\n  &nbsp;\n'
           '  <a href="https://m"><img src="b.png"></a>\n  <img src="c.png">\n</p>')
    view, rows = _gui_rows(src, str(tmp_path), width=700)
    assert len(rows) == 1 and len(rows[0].images) == 3
    xs = [it[0] for it in rows[0].images]
    assert xs == sorted(xs) and xs[1] > xs[0] + rows[0].images[0][3] - 1e-6
    hrefs = [h for *_, h in view._link_hits if h in ("https://w", "https://m")]
    assert hrefs == ["https://w", "https://m"]
    # Too narrow for all three: they wrap, keeping their size, a gap
    # between the rows.
    _view, rows = _gui_rows(src, str(tmp_path), width=300)
    assert len(rows) > 1
    assert rows[1].height > rows[1].images[0][4] and rows[0].height == rows[0].images[0][4]


def test_a_resize_lays_out_only_what_shows_and_reuses_measures(tmp_path):
    _png_file(tmp_path, "a.png", 40, 10)
    src = "\n\n".join(f"Paragraph {i} with some words to wrap" for i in range(400))
    src += '\n\n<p><img src="a.png"></p>'
    view = MarkdownView(src, base_dir=str(tmp_path))
    backend = MemoryBackend(width=80, height=10, capabilities=PROFILE_GUI_DESKTOP)
    sizes = []
    real = backend.image_size
    backend.image_size = lambda s: sizes.append(s) or real(s)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=80, h=10)
    view._layout_ticking = True   # no ticks: drive the slices by hand
    panel.render()
    view._extend_layout()
    assert view._layout_done and len(sizes) == 1
    measured = len(view._measure_memo)
    panel2 = Panel(backend)
    panel2.add(view, x=0, y=0, w=60, h=10)
    panel2.render()
    # The new width shows its rows at once and leaves the rest for later.
    assert not view._layout_done and view._row_tops[-1] >= 10
    assert len(view._measure_memo) == measured   # every word was measured before
    view._extend_layout()
    assert view._layout_done and len(sizes) == 1  # the image was not read again


def test_html_images_read_as_alt_links_without_graphics(tmp_path):
    _png_file(tmp_path, "a.png", 190, 36)
    view = MarkdownView('<p><a href="https://w"><img src="a.png" alt="Get it"></a></p>',
                        base_dir=str(tmp_path))
    backend = MemoryBackend(width=30, height=6, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=30, h=6)
    panel.render()
    assert "Get it" in backend.snapshot()[0]
    assert any(h == "https://w" for *_, h in view._link_hits)


def test_html_table_becomes_a_table():
    src = ('<table>\n<tr><th>GUI</th><th>TUI</th></tr>\n<tr><td>\n\nhttps://x.y/v\n\n</td>'
           '<td><img src="t.gif" alt="T"></td></tr>\n</table>')
    tbl = next(s.table for s in parse_markdown(src) if s.block == "table")
    assert [r[0][0] for r in tbl.header] == ["GUI", "TUI"]
    assert isinstance(tbl.rows[0][1], _CellImage) and tbl.rows[0][1].path == "t.gif"


def test_html_table_cell_width_percent_sets_its_column(tmp_path):
    src = ('<table>\n<tr><th width="50%">GUI</th><th width="50%">TUI</th></tr>\n<tr><td>\n\n'
           'https://github.com/user-attachments/assets/f121401d-990b-445d-aa79-526d34e4a44e\n\n</td>'
           '<td>x</td></tr>\n</table>')
    tbl = next(s.table for s in parse_markdown(src) if s.block == "table")
    assert tbl.widths == [0.5, 0.5]
    view = MarkdownView(src)
    backend = MemoryBackend(width=60, height=20, capabilities=PROFILE_TUI)
    panel = Panel(backend)
    panel.add(view, x=0, y=0, w=60, h=20)
    panel.render()
    edges = next(r.table.edges for r in view._rows if r.table)
    left, right = edges[1] - edges[0], edges[2] - edges[1]
    assert abs(left - right) <= 1, edges


def test_table_cell_image_takes_a_caption():
    src = "| a |\n|---|\n| <img src=\"d.jpg\" width=\"260\"><br>**Dark+** |"
    cell = next(s.table for s in parse_markdown(src) if s.block == "table").rows[0][0]
    assert isinstance(cell, _CellImage) and cell.path == "d.jpg"
    assert _plain(cell.caption) == [("Dark+", {"bold"})]


def test_br_breaks_a_table_cell_line(backend):
    panel = Panel(backend)
    panel.add(MarkdownView("| A |\n|---|\n| x<br>y |"), x=0, y=0, w=24, h=8)
    panel.render()
    text = "\n".join(backend.snapshot())
    assert "<br>" not in text and "x" in text and "y" in text
