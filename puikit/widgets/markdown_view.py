"""A scrolling, read-only rich-text view of CommonMark-ish Markdown.

Where :class:`~puikit.widgets.text_block.TextBlock` renders one flat ``Style``
across its whole text and :class:`~puikit.widgets.log_view.LogView` renders one
``Style`` per line, a Markdown document is *intra-line* rich: a single sentence
may mix bold, italic, inline ``code`` and a link. ``MarkdownView`` keeps the
PuiKit seam intact while still drawing that:

- it parses the source once into **semantic** blocks (headings, paragraphs,
  list items, block quotes, fenced code, rules) whose inline runs carry only
  *roles* (``bold`` / ``italic`` / ``code`` / ``link``), never colors;
- at draw time the active :class:`~puikit.theme.Theme` turns those roles into
  concrete ``Style``s, so the same document follows the backend's palette —
  accent links and headings on GUI, the nearest xterm-256 cell on TUI;
- prose carries a **proportional** ``Font`` and code (fenced blocks and inline
  spans) a **monospace** ``Font``; headings carry a larger size per level
  (``#`` biggest), set as a **multiple of the body size** so a larger or smaller
  body face scales the headings with it. On ``fonts``-capable backends these render as real
  proportional / fixed-advance faces at their sizes, and on a terminal they all
  fold back to the one grid font (bold / italic preserved as attributes, size
  dropped) — one implementation, every backend, no per-row branch.

Because prose is proportional and headings are sized, wrapping measures runs
through ``DrawContext.measure_text`` (not a column count) and **each display row
keeps its own height** from ``DrawContext.line_height`` — a big heading reserves
its taller row without spacing the body to match. The view is **virtualized**
over those heights: rows carry a cumulative-top index so a draw binary-searches
to the first visible row and stops at the pane edge, so a long document scrolls
cheaply. Navigation is pure scrolling (a document has no "current item"):
arrows / page keys / home / end move the viewport and the mouse wheel scrolls.

For a host that wants find-in-document, the ``search_*`` methods drive an
incremental search over the rendered text — every occurrence of the pattern is
highlighted in place (each styled run keeps its own color under the tint), the
matching display rows form the navigable set, and scrolling brings the current
match into view. The host owns the search-input UI (a text field / bar) and
calls in; match finding, scrolling and highlighting stay here because they need
the widget's own wrapped, proportional layout.

The Markdown subset covers the common GitHub-flavored cases: ATX headings
(``#``..``######``) and setext (``===`` / ``---`` underline) headings,
paragraphs with hard line breaks (two trailing spaces or a backslash),
``-``/``*``/``+`` and ordered list items (nested by indentation) including
``[ ]`` / ``[x]`` task items, ``>`` block quotes (nested and multi-line,
reflowed), ``` ``` ``` /
``~~~`` fenced code, ``::: box`` / ``::: indent`` / ``::: bullet <role>``
fenced containers (a rounded panel; an indented block; one with a colored dot), ``---`` horizontal rules, GFM pipe ``| tables |`` (a cell
that is exactly one image renders it, sized to its column), block images —
relative paths resolving against ``base_dir``, and ``http(s)://`` sources
fetched once into a cache by a background thread, the view re-rendering when
they land — and the inline runs ``**bold**``, ``*italic*`` / ``_italic_``,
``~~strikethrough~~``, ```` `code` ````, ``[text](url)`` / ``[text][ref]``
reference links, ``<autolinks>`` and bare URLs, backslash escapes and
character entities. A ``[jump](#heading)`` link scrolls the view to that heading.

Where GitHub's look depends on CommonMark's finer rules the parse follows them:
emphasis pairs through a delimiter stack, a code span drops one padding space
each side, a list item takes lazy continuation lines and the blocks indented
to its content column, only an item numbered 1 starts a list mid-paragraph, and
a line indented four columns past its container is an indented code block.
Raw HTML reads as GitHub's sanitized view shows it: ``<b>`` / ``<kbd>`` /
``<a href>`` / ``<br>`` and their kin apply inline, other known elements drop
away, and an HTML block's ``<img>``s flow side by side at their natural size
(``width`` / ``height`` winning, a click following an ``<a href>`` around one),
its ``<h1>`` a heading and its ``<table>`` a table (a cell's ``width="50%"``
sizing its column). A tag name that is no HTML element (``<dir>``) stays
text: the placeholder its writer meant.

Links are reachable from the keyboard as well as the mouse: Tab / Shift+Tab step
through them in document order (each is an internal stop of the view's place in
the focus order — see ``focus_advance``), the stepped-to link is highlighted and
scrolled into view, and Enter follows it. A host that gives a link a meaning of
its own — an in-app page, its own URL scheme — installs ``on_link``, which sees
every href first, whatever its scheme, and declines what it does not handle;
the built-in behavior (``#slug`` scrolls, anything else goes to
``Panel.open_url``) then applies.

With ``code_copy=True`` every fenced code block gets a **Copy** button at the
right end of its first line (which wraps short of it) — on a vector backend
while the pointer is over the block, as GitHub and VS Code show theirs. It is a stop in the same Tab order as the links, so
Enter copies the block from the keyboard (a terminal has no hover to reveal it),
and a click copies it too; the block's text goes to ``Panel.set_clipboard``
exactly as written in the source, and the button reads *Copied* until the focus
moves on. The button never reaches ``on_link``, and a selection that spans it
leaves it out. Off by default, so a document view that never asked for it lays
out exactly as before.
"""

from __future__ import annotations

import bisect
import copy
import math
import os
import re
import string
import time
import unicodedata
from dataclasses import dataclass, field, replace
from html import escape as _html_escape
from html import unescape as _html_unescape
from typing import Callable

from .. import _remote_image
from ..backend import DEFAULT_STYLE, Color, Style, TextAttribute
from ..event import Event, EventType
from ..font import Font
from ..image import aspect_extent
from ..layout import LayoutContext, SizeRequest
from ..panel import DrawContext
from ..text import glyph_runs, may_break_between, word_bounds
from ..theme import DEFAULT_THEME, Theme, lift
from ._input import EdgeAutoScroll, MultiClickTracker
from ._scroll import search_scroll_offset
from .base import Widget

# Syntax highlighting is optional: if Pygments is installed a fenced code block
# with a language tag (``` ```python ```) is colored; without it (or for an
# unknown language) the block still renders, just in the one flat code color.
try:  # pragma: no cover - import guard
    from pygments.lexers import get_lexer_by_name

    _PYGMENTS = True
except Exception:  # pragma: no cover
    _PYGMENTS = False

# Lexer options for every lexer :func:`_highlight` builds. Pygments preprocesses
# its input before lexing, and ``stripnl`` — on by default — eats the blank lines
# at the top and bottom of that input: a code block opening with a blank line
# would tokenize from its first non-blank line, and every row of the block would
# then carry the *next* line's text. ``stripall`` would do the same to leading
# indentation, which in code is the one thing that must not move.
_LEXER_OPTS = {"stripnl": False, "stripall": False}

# Default body / code faces. ``Font()`` (all defaults) is the backend's
# proportional UI font on GUI; ``Font(monospace=True)`` is its fixed-advance
# face. Both fold to the single terminal font on a non-``fonts`` backend, so a
# document still reads correctly there (see docs/font_system.md §6).
DEFAULT_TEXT_FONT = Font()
DEFAULT_CODE_FONT = Font(monospace=True)

# Keeps a position taken at the bottom of the viewport inside the last visible
# row rather than on the boundary of the next one.
_EDGE_INSET = 1e-3

# How long one frame may spend laying the document out (seconds). A long
# document is wrapped a slice per frame on animation ticks rather than all at
# once in its first draw, so opening it never stalls the UI thread for the
# whole layout; the first frame still lays out at least the visible rows.
_LAYOUT_SLICE = 0.008

# Heading sizes per level, as MULTIPLES of the body font size (## smaller than
# #, down to 1.0 = body size at level 6). Kept relative, not absolute points, so
# a document with a larger or smaller body face scales its headings to match;
# the absolute point size is body_size x scale, resolved per backend at layout.
# Visual only — a font size never reshapes the layout, it just draws bigger and
# reserves a taller row (docs/font_system.md §7). Dropped on a terminal, where
# every heading is simply bold. Override via MarkdownView(heading_scales=...).
DEFAULT_HEADING_SCALES = {1: 2.0, 2: 1.6, 3: 1.3, 4: 1.15, 5: 1.07, 6: 1.0}

# A drawn fragment: text, the style it draws in, and an optional hyperlink
# target (a clickable link span carries its URL; everything else is None).
Span = tuple[str, Style, "str | None"]
# An inline run as parsed: text, the set of semantic roles on it, and the link
# URL if the run is (inside) a ``[text](url)`` link.
InlineRun = tuple[str, frozenset, "str | None"]

# Inline code reads as a distinct face independent of the surface; the body fg
# is theme-driven but code keeps a stable warm tint over a panel-ish fill, the
# same convention every editor uses for a code span.
_CODE_FG = (206, 145, 120)

# Left indent reserved per block-quote nesting level, in base units: one column
# for the vertical bar plus a space of gutter before the quoted content.
_QUOTE_INDENT = 2.0
# A list's left padding per nesting level, in base units, as GitHub gives each
# list 2em: an item's text starts _LIST_INDENT in from its parent's text (or
# the margin), and its marker hangs right-aligned just before the text.
_LIST_INDENT = 3.0
# Fenced containers (``::: name`` ... ``:::``, the Pandoc / markdown-it
# syntax): ``indent`` moves its content right by _DIV_INDENT; ``box`` draws it
# on a rounded, filled panel, _BOX_PAD_X inside the panel's sides, with a
# _BOX_PAD_Y (of a line) band above and below on a vector backend.
_DIV_INDENT = 2.0
# A ``::: bullet <role>`` block indents like ``indent`` and marks its first row
# with a dot in the gutter, colored by the role (a step in a timeline); a
# thin line joins the dots of bullets that follow one another (_timeline).
_DOT_COLORS = {"success": (115, 201, 145), "error": (241, 76, 76),
               "warning": (204, 167, 0)}
# A vector backend's band above and below a code block's lines (a fraction of
# a line), so the panel does not hug its first and last row.
_CODE_PAD_Y = 0.3
_BOX_PAD_X = 1.5
_BOX_PAD_Y = 0.45
# ``::: box field`` draws its panel as a text field looks - the field's fill,
# border and corner, its text inset, and its band above and below a line on a
# vector backend (TextArea's) - so a message written earlier reads like the
# field it was typed in (a chat's transcript over its message field).
_FIELD_PAD_X = 1.0
_FIELD_RADIUS = 4.0


def _field_box(box) -> bool:
    """Whether ``box`` (a row's or line's ``(ordinal, left, right)``) is a
    ``::: box field``: its ordinal is then ``(n, "field")``."""
    return box is not None and isinstance(box[0], tuple)


def _box_bg(box, theme):
    """A box panel's fill: a field's on a ``::: box field``, else the
    secondary button's."""
    return theme.control_bg if _field_box(box) else theme.button_secondary_bg
# Horizontal padding inside a table cell, and the width reserved for each
# vertical border column, both in base units (a border is one grid column so the
# ``│`` has a cell of its own and never lands on top of text).
_TABLE_PAD = 1.0
_TABLE_BORDER = 1.0
# Inner left/right padding of a fenced code block, in base units, so the text
# does not sit flush against the edge of its filled background.
_CODE_PAD = 1.0
# The code-copy button's label, and what it reads once it has copied. Equal
# lengths in the monospace code face, so the swap does not move the button.
_COPY_LABEL = " Copy "
_COPIED_LABEL = "Copied"
# The href a code-copy button carries in place of a URL: never a real link (a
# NUL cannot appear in one), so it is told apart without a separate span kind,
# and it is intercepted before ``on_link`` sees anything.
_COPY_HREF = "\x00code-copy:"

# Syntax palette (VS Code Dark+ hues, tuned to read on the code block's fill) and
# the neutral default when a token has no category. Categories mirror the seven
# XeFM uses in its Pygments text viewer (``get_syntax_color`` in ``xefm.colors``):
# keyword / string / comment / number / operator / builtin / name.
_SYNTAX_DEFAULT_FG: Color = (212, 212, 212)
_SYNTAX: dict[str, Color] = {
    "keyword": (86, 156, 214),    # blue
    "string": (206, 145, 120),    # orange-brown
    "comment": (106, 153, 85),    # green
    "number": (181, 206, 168),    # light green
    "operator": (212, 212, 212),  # default gray (VS Code leaves these neutral)
    "builtin": (78, 201, 176),    # teal
    "name": (156, 220, 254),      # light blue (identifiers)
}


def _syntax_color(token_type) -> Color | None:
    """Map a Pygments token type to a palette color, by the same substring test
    XeFM's viewer uses so the two stay visually in step. None → the block default."""
    s = str(token_type)
    if "Keyword" in s:
        return _SYNTAX["keyword"]
    if "String" in s:
        return _SYNTAX["string"]
    if "Comment" in s:
        return _SYNTAX["comment"]
    if "Number" in s:
        return _SYNTAX["number"]
    if "Operator" in s or "Punctuation" in s:
        return _SYNTAX["operator"]
    if "Builtin" in s:
        return _SYNTAX["builtin"]
    if "Name" in s:
        return _SYNTAX["name"]
    return None


def _highlight(lines: list[str], lang: str) -> list[list[tuple[str, "Color | None"]]] | None:
    """Tokenize ``lines`` as ``lang`` with Pygments, returning per-source-line
    ``(text, color)`` segments (color None = block default). Returns None when
    Pygments is absent, the language is unknown, or the tokens do not reproduce
    the lines given, so the caller falls back to plain code. One row per input
    line is preserved so wrapping stays line-based."""
    if not _PYGMENTS or not lang:
        return None
    try:
        lexer = get_lexer_by_name(lang, **_LEXER_OPTS)
    except Exception:
        return None
    out: list[list[tuple[str, Color | None]]] = [[]]
    try:
        tokens = lexer.get_tokens("\n".join(lines))
    except Exception:
        return None
    for token_type, text in tokens:
        color = _syntax_color(token_type)
        parts = text.split("\n")
        for k, part in enumerate(parts):
            if k > 0:
                out.append([])
            if part:
                out[-1].append((part, color))
    # Pygments appends a trailing newline; keep exactly one row per source line.
    if len(out) > len(lines):
        out = out[: len(lines)]
    while len(out) < len(lines):
        out.append([])
    # Row i must *be* line i: the caller lays these out against the block's own
    # source lines, so a row holding another line's text silently rewrites the
    # code. A lexer that reshapes its input despite _LEXER_OPTS gives the block
    # up to the plain path above instead — losing the colors, not the text.
    if any("".join(t for t, _ in row) != line for row, line in zip(out, lines)):
        return None
    return out

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_HRULE_RE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")
_LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
# A fenced container's line: three or more colons, then a name when it opens.
_DIV_RE = re.compile(r"^\s*(:{3,})\s*([A-Za-z][\w-]*)?(?:\s+([\w-]+))?\s*$")
_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]*)(?:\s+\"[^\"]*\")?\)")
# A standalone image line: ![alt](path). Rendered as its own block, sized to
# the image's aspect ratio (the inline form mid-paragraph is intentionally not
# supported — an image is a block here; the one other placement is a table
# cell whose entire content is one image, matched with this same regex).
_IMAGE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)\s]*)(?:\s+\"[^\"]*\")?\)$")
# A setext underline turns the paragraph line(s) above it into a heading: a run
# of ``=`` is level 1, a run of ``-`` is level 2. Only reached with paragraph
# text above (a bare ``---`` at a block start is a horizontal rule instead).
_SETEXT_RE = re.compile(r"^\s{0,3}(=+|-+)\s*$")
# A GitHub task-list marker at the head of a list item's text: ``[ ]`` / ``[x]``.
_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
# A link reference definition line: ``[label]: url "optional title"``. Collected
# in a pre-pass so a ``[text][label]`` / ``[label]`` reference resolves even when
# the definition appears later in the document.
_REF_DEF_RE = re.compile(r'^ {0,3}\[([^\]]+)\]:\s*<?([^>\s]+)>?(?:\s+["\'(].*)?$')
# An angle-bracket autolink: an absolute ``<scheme:...>`` URI or a bare
# ``<user@host>`` email (the latter opens as ``mailto:``).
_AUTOLINK_RE = re.compile(
    r"<((?:[a-zA-Z][a-zA-Z0-9+.\-]*:[^<>\s]+)|(?:[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+))>"
)
# A bare URL written inline (GFM autolink extension), linkified where it starts
# at a word boundary. Trailing sentence punctuation is trimmed by ``_trim_url``.
_BARE_URL_RE = re.compile(r"https?://[^\s<>]+")
_SCHEME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*:")
# GFM pipe-table delimiter row (``| --- | :--: |``): every cell is dashes with
# optional leading/trailing ``:`` for alignment. Presence of this row on the
# line below a header row is what marks a block as a table.
_TABLE_DELIM_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")


@dataclass
class _CellImage:
    """A table cell whose entire content is one ``![alt](path)`` image — the
    only image form a cell renders, mirroring the block-level rule that an
    image is never inline within text. ``path`` is the raw source as written;
    resolution (``base_dir``, the remote-download cache) happens at layout."""

    alt: str
    path: str
    # Text under the image in the same cell (``<img ...><br>**Dark+**``): a
    # screenshot gallery's label. Empty for an image alone.
    caption: list = field(default_factory=list)


# A table cell: its parsed inline runs, or a whole-cell image.
_Cell = "list[InlineRun] | _CellImage"


@dataclass
class _Table:
    """A parsed GFM pipe table: each header/body cell is a list of inline runs
    (or a whole-cell image), and ``aligns`` is one of ``left`` / ``center`` /
    ``right`` per column. ``widths`` is each column's share of the table width
    from an HTML cell's ``width="50%"`` (a fraction, or None where none was
    given); empty for a pipe table."""

    header: list[_Cell]
    aligns: list[str]
    rows: list[list[_Cell]]
    widths: list[float | None] = field(default_factory=list)


@dataclass
class _SemLine:
    """One semantic line of the document: its block kind, an optional rendered
    prefix (a list marker), and its inline runs (role-tagged, not yet colored).
    ``wrap`` is False for atoms that must stay on one row (a fenced code line, a
    rule, a blank spacer). ``data`` carries the image path for an ``image``
    block, ``checked`` the state of a ``[ ]`` / ``[x]`` task item (else None),
    ``quote_depth`` the block-quote nesting level (0 = not quoted), and ``table``
    the parsed grid for a ``table`` block."""

    block: str  # heading | para | list | code | rule | blank | image | table
    level: int  # heading level, or list nesting depth
    prefix: str  # rendered indent / marker, drawn before the inline runs
    runs: list[InlineRun] = field(default_factory=list)
    wrap: bool = True
    data: str | None = None
    checked: bool | None = None
    quote_depth: int = 0
    table: _Table | None = None
    # Fenced containers around the line: extra left / right inset (base
    # units), and the ``box`` it sits in as (ordinal, panel left, panel right
    # margin) - the ordinal counts boxes in document order, so an unchanged
    # prefix parses equal (update_source keeps its layout).
    inset: float = 0.0
    inset_r: float = 0.0
    box: tuple[int, float, float] | None = None
    # A bullet's dot on this line: (role, x of the bullet's gutter).
    dot: tuple[str, float] | None = None
    # An ``images`` block: the pictures of one line of HTML, side by side as a
    # browser flows them - each (src, alt, href, width attr, height attr).
    images: list[tuple[str, str, str | None, int | None, int | None]] | None = None


class _Line(list):
    """One wrapped line of spans. ``joint`` is what stood between it and the
    line before: the whitespace the wrap dropped there ("" when it dropped
    none), or None when the line starts the text or follows a hard break. A
    copy joins lines with it, so where the view wrapped never shows."""

    joint: str | None = None


@dataclass
class _Row:
    """One laid-out display row. ``x0`` is the base-unit x of its first span (a
    hanging indent under a list marker / quote bar); ``height`` is the row's own
    height (a sized heading or an image is taller than body text). A text row
    carries ``spans``; an ``image`` row carries ``(path, alt, w, h)`` instead and
    is drawn with ``draw_image`` (``path`` already resolved to a local file)."""

    x0: float
    spans: list[Span]
    height: float
    image: tuple[str, str | None, float, float] | None = None
    # Structural lines a vector backend strokes as real hairlines instead of box
    # glyphs: ``rule`` = a full-width horizontal rule; ``quote`` = the count of
    # left-margin vertical bars (block-quote nesting depth, 0 = none). Both stay
    # absent on a grid backend only for width — the glyphs still draw there.
    rule: bool = False
    quote: int = 0
    # A ``table`` block lays out as one ``_Row`` per grid row carrying this
    # payload instead of ``spans``; ``_draw_table_row`` renders its cells + rules.
    table: "_TableRow | None" = None
    # A fenced-code row: the fill color painted across the whole block width
    # behind the text (a continuous background, not just per-glyph), else None.
    code_bg: Color | None = None
    # Heading level (1..6) when this row belongs to an ATX/setext heading, else 0.
    # Carried so a rich (HTML) copy of a selection can wrap the row in <h1>..<h6>
    # rather than losing the heading to a flat bold line.
    heading: int = 0
    # Chrome, not text, when >= 0: a code block's band above / below its lines
    # (a vector backend). A selection or a search never sees it. ``fill_x``
    # overrides where a code row's fill starts.
    copy_block: int = -1
    fill_x: float | None = None
    # The containers the row sits in (see _SemLine): its left inset (where a
    # quote's bars start), the right margin a code fill stops at, the box.
    inset: float = 0.0
    fill_r: float = 0.0
    box: tuple[int, float, float] | None = None
    dot: tuple[str, float] | None = None
    # The first row of a code block carries its Copy button at its right end
    # (``copy_x`` is the button's right edge): the ordinal of the block, else -1.
    copy_label: int = -1
    copy_x: float = 0.0
    # A row of an ``images`` block: each picture as (x, path, alt, w, h, href),
    # drawn bottom-aligned in the row as inline images sit on a line.
    images: list[tuple[float, str, str | None, float, float, str | None]] | None = None
    # Set on a row that only continues the one above, wrapped (see _Line).
    joint: str | None = None


@dataclass
class _TableRow:
    """A laid-out table row. A ``hline`` row is a pure horizontal border whose
    ``role`` (``top`` / ``mid`` / ``bottom``) picks the box-drawing junctions where
    the column bars cross it; a text row carries per-cell ``(x, width, align,
    wrapped_lines)`` and a vertical bar at each of the shared border ``edges``.
    Keeping horizontals and verticals on separate grid rows means the ``│`` from a
    text row sits directly above/below the ``┼`` of a border row and connects."""

    cells: list[tuple[float, float, str, list[_Line]]]
    edges: list[float]
    hline: bool = False
    role: str = ""
    pad_v: float = 0.0  # inner top/bottom margin so text clears the rules (vector)
    bg: Color | None = None  # row band fill (header / zebra stripe), else surface
    header: bool = False  # the table's header text row (copies its cells as <th>)
    # Per-cell image payloads, aligned with ``cells``: ``(path, alt, w, h)`` for
    # a whole-cell image (path resolved, sized to its column), else None. None
    # for the whole list on a row with no image cells, the common case.
    images: list[tuple[str, str | None, float, float] | None] | None = None
    # Per-cell y offset of the text lines, aligned with ``cells``: an image
    # cell's caption starts under its image. None when no cell has one.
    text_dy: list[float] | None = None


# Box-drawing glyph for a junction by which of its four arms carry a line. Used
# to stroke a connected table grid on a character backend (a vector backend just
# overlaps real strokes, so it needs none of these).
_BOX = {
    (0, 1, 0, 1): "┌", (0, 1, 1, 0): "┐", (1, 0, 0, 1): "└", (1, 0, 1, 0): "┘",
    (1, 1, 0, 1): "├", (1, 1, 1, 0): "┤", (0, 1, 1, 1): "┬", (1, 0, 1, 1): "┴",
    (1, 1, 1, 1): "┼", (0, 0, 1, 1): "─", (1, 1, 0, 0): "│",
}


def _box_glyph(up: bool, down: bool, left: bool, right: bool) -> str:
    return _BOX.get((int(up), int(down), int(left), int(right)), "─")


# --- inline parsing -----------------------------------------------------------


def _trim_url(url: str) -> str:
    """Trim trailing sentence punctuation a bare URL scooped up (``see http://x.``
    → ``http://x``), keeping a ``)`` only while parens stay balanced (so a URL
    with a real trailing paren survives)."""
    while url and url[-1] in ".,;:!?)":
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


#: What a backslash escapes: ASCII punctuation alone (CommonMark 2.4). Before
#: anything else it is a literal backslash, so ``C:\Users`` reads as written.
_ESCAPABLE = frozenset(string.punctuation)


def _escaped(text: str, i: int) -> bool:
    """Whether the ``\\`` at ``i`` escapes the character after it."""
    return i + 1 < len(text) and text[i + 1] in _ESCAPABLE


def _match_bracket(text: str, i: int) -> int:
    """Index just past the ``]`` matching the ``[`` at ``i`` (respecting nesting
    and backslash escapes), or ``-1`` if unbalanced."""
    depth, j, n = 0, i, len(text)
    while j < n:
        if text[j] == "\\" and _escaped(text, j):
            j += 2
            continue
        if text[j] == "[":
            depth += 1
        elif text[j] == "]":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return -1


def _resolve_reflink(text: str, i: int, refs: dict[str, str]) -> tuple[str, str, int] | None:
    """Resolve a reference link at ``[`` position ``i`` — full ``[text][label]``,
    collapsed ``[text][]``, or shortcut ``[label]`` — to ``(label_text, url,
    end)`` using ``refs``, or None when it is not a (defined) reference."""
    close = _match_bracket(text, i)
    if close < 0:
        return None
    label_text = text[i + 1 : close - 1]
    n = len(text)
    if close < n and text[close] == "[":  # full or collapsed
        close2 = _match_bracket(text, close)
        if close2 < 0:
            return None
        ref = text[close + 1 : close2 - 1].strip() or label_text
        end = close2
    else:  # shortcut
        ref, end = label_text, close
    url = refs.get(ref.strip().lower())
    if url is None:
        return None
    return label_text, url, end


#: Character entities GitHub decodes in prose: named (``&amp;``), decimal
#: (``&#169;``) and hexadecimal (``&#xA9;``).
_ENTITY_RE = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
# An HTML open / close tag, and its attributes (CommonMark 6.6's raw HTML).
_HTML_ATTR = r"""[A-Za-z_:][\w.:-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?"""
_HTML_TAG_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)((?:\s+" + _HTML_ATTR + r")*)\s*(/?)>")
_HTML_ATTR_RE = re.compile(r"""([A-Za-z_:][\w.:-]*)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'=<>`]+))?""")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
# Inline HTML a document may use for what Markdown cannot say (``<kbd>``, a
# ``<br>`` in a table cell): the tags that carry a role this view draws.
_HTML_ROLE_TAGS = {
    "b": "bold", "strong": "bold", "i": "italic", "em": "italic", "cite": "italic",
    "var": "italic", "dfn": "italic", "s": "strike", "del": "strike", "strike": "strike",
    "code": "code", "kbd": "code", "samp": "code", "tt": "code",
}
# The HTML elements a renderer knows. A tag named here renders as GitHub does
# it - its role, or nothing when it carries none (``<span>``, ``<sup>``, a
# ``<p align>``); any other name is a placeholder the writer meant to be read
# (``<dir>``, ``<name>``) and stays text. Obsolete names that read as words
# (``dir``, ``menu``) are left out for that reason.
_HTML_ELEMENTS = frozenset("""
a abbr address article aside b bdi bdo blockquote body br caption center cite code
col colgroup dd del details dfn div dl dt em figcaption figure font footer h1 h2 h3
h4 h5 h6 header hr html i img ins kbd li main mark nav ol p picture pre q s samp
section small source span strike strong sub summary sup table tbody td tfoot th
thead tr tt u ul var video wbr
""".split())


def _html_attrs(text: str) -> dict[str, str]:
    """An HTML tag's attributes, names lowercased, quotes stripped."""
    out: dict[str, str] = {}
    for m in _HTML_ATTR_RE.finditer(text or ""):
        v = m.group(2) or ""
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out.setdefault(m.group(1).lower(), _html_unescape(v))
    return out


def _is_ws(c: str) -> bool:
    return not c or c.isspace()


def _is_punct(c: str) -> bool:
    return bool(c) and unicodedata.category(c)[0] in "PS"


@dataclass
class _Delim:
    """A run of emphasis delimiters (``*``, ``_``, ``~~``) awaiting a partner:
    ``count`` characters still unmatched of the ``orig`` written."""

    ch: str
    count: int
    orig: int
    can_open: bool
    can_close: bool


def _tokenize_inline(
    text: str, roles: frozenset, refs: dict[str, str]
) -> list[tuple]:
    """First pass of the inline parse: ``text`` as nodes - ``("text", s)``,
    an atomic ``("run", s, roles, href)`` (a code span, an autolink), the runs
    of a link's label ``("runs", runs)``, an HTML ``("tag", name, closing,
    attrs)``, and the emphasis delimiter runs ``("delim", _Delim)`` that
    :func:`_match_emphasis` pairs afterwards."""
    nodes: list[tuple] = []
    buf: list[str] = []
    i, n = 0, len(text)

    def flush() -> None:
        if buf:
            nodes.append(("text", "".join(buf)))
            buf.clear()

    while i < n:
        c = text[i]
        if c == "\\" and _escaped(text, i):
            buf.append(text[i + 1])
            i += 2
            continue
        if c == "`":
            k = i
            while k < n and text[k] == "`":
                k += 1
            width = k - i
            # The closer is a backtick run of exactly the same length: a
            # longer or shorter one inside the span is part of its content.
            j = k
            close = -1
            while j < n:
                if text[j] == "`":
                    e = j
                    while e < n and text[e] == "`":
                        e += 1
                    if e - j == width:
                        close = j
                        break
                    j = e
                else:
                    j += 1
            if close == -1:
                buf.append(text[i:k])
                i = k
                continue
            flush()
            # CommonMark 6.1: line ends become spaces, and one space each side
            # is stripped when both are there - ``` `` ` `` ``` is a backtick.
            body = text[k:close].replace("\n", " ")
            if len(body) >= 2 and body[0] == " " and body[-1] == " " and body.strip(" "):
                body = body[1:-1]
            # An inline code span is literal: its contents are not re-parsed.
            nodes.append(("run", body, frozenset({"code"}), None))
            i = close + width
            continue
        if c == "&":
            m = _ENTITY_RE.match(text, i)
            if m:
                decoded = _html_unescape(m.group(0))
                if decoded != m.group(0):
                    buf.append(decoded)
                    i = m.end()
                    continue
        if c == "<":
            m = _AUTOLINK_RE.match(text, i)
            if m:
                flush()
                target = m.group(1)
                url = target if _SCHEME_RE.match(target) else "mailto:" + target
                nodes.append(("run", target, frozenset({"link"}), url))
                i = m.end()
                continue
            m = _HTML_COMMENT_RE.match(text, i)
            if m:
                i = m.end()
                continue
            m = _HTML_TAG_RE.match(text, i)
            if m and m.group(2).lower() in _HTML_ELEMENTS:
                flush()
                nodes.append(("tag", m.group(2).lower(), bool(m.group(1)), m.group(3)))
                i = m.end()
                continue
            buf.append(c)
            i += 1
            continue
        if c == "[":
            m = _LINK_RE.match(text, i)
            if m:
                flush()
                # Carry the link's URL into every run of its (still inline-parsed)
                # label, so a click anywhere on the label opens it.
                nodes.append(("runs", _scan_inline(m.group(1), roles | {"link"}, m.group(2), refs)))
                i = m.end()
                continue
            ref = _resolve_reflink(text, i, refs)
            if ref is not None:
                label_text, url, end = ref
                flush()
                nodes.append(("runs", _scan_inline(label_text, roles | {"link"}, url, refs)))
                i = end
                continue
            buf.append(c)
            i += 1
            continue
        if c in "*_~":
            k = i
            while k < n and text[k] == c:
                k += 1
            if c == "~" and k - i != 2:  # GFM strikethrough: exactly ``~~``
                buf.append(text[i:k])
                i = k
                continue
            # CommonMark 6.2's flanking rules. ``_`` inside a word neither
            # opens nor closes, so ``snake_case_name`` reads as written.
            prev = text[i - 1] if i > 0 else ""
            nxt = text[k] if k < n else ""
            left = not _is_ws(nxt) and (not _is_punct(nxt) or _is_ws(prev) or _is_punct(prev))
            right = not _is_ws(prev) and (not _is_punct(prev) or _is_ws(nxt) or _is_punct(nxt))
            if c == "_":
                can_open = left and (not right or _is_punct(prev))
                can_close = right and (not left or _is_punct(nxt))
            else:
                can_open, can_close = left, right
            flush()
            nodes.append(("delim", _Delim(c, k - i, k - i, can_open, can_close)))
            i = k
            continue
        # A bare URL at a word boundary (GFM): linkify it, leaving any trailing
        # sentence punctuation behind for normal text.
        if (
            c in "hH"
            and "link" not in roles
            and (i == 0 or not text[i - 1].isalnum())
        ):
            bm = _BARE_URL_RE.match(text, i)
            if bm:
                url = _trim_url(bm.group(0))
                if url:
                    flush()
                    nodes.append(("run", url, frozenset({"link"}), url))
                    i += len(url)
                    continue
        buf.append(c)
        i += 1
    flush()
    return nodes


def _match_emphasis(nodes: list[tuple]) -> list[tuple]:
    """Pair the delimiter runs in ``nodes`` the way CommonMark's "process
    emphasis" does: each closer takes the nearest opener of its kind before
    it (the rule of three aside), so ``*a **b** c*`` nests instead of the
    first ``*`` ending at the ``**``. A pair becomes ``("group", roles,
    children)``; a delimiter left unpaired becomes its own text."""
    nodes = list(nodes)
    pos = 0
    while pos < len(nodes):
        node = nodes[pos]
        if node[0] != "delim" or not node[1].can_close:
            pos += 1
            continue
        closer = node[1]
        found = -1
        for j in range(pos - 1, -1, -1):
            m = nodes[j]
            if m[0] != "delim" or m[1].ch != closer.ch or not m[1].can_open:
                continue
            opener = m[1]
            if closer.ch == "~":
                if opener.count == closer.count:
                    found = j
                    break
                continue
            if ((opener.can_close or closer.can_open)
                    and (opener.orig + closer.orig) % 3 == 0
                    and not (opener.orig % 3 == 0 and closer.orig % 3 == 0)):
                continue
            found = j
            break
        if found < 0:
            pos += 1
            continue
        opener = nodes[found][1]
        if closer.ch == "~":
            use, added = 2, frozenset({"strike"})
        else:
            use = 2 if opener.count >= 2 and closer.count >= 2 else 1
            added = frozenset({"bold"} if use == 2 else {"italic"})
        inner = [("text", d[1].ch * d[1].count) if d[0] == "delim" else d
                 for d in nodes[found + 1 : pos]]
        opener.count -= use
        closer.count -= use
        repl: list[tuple] = []
        if opener.count:
            repl.append(nodes[found])
        repl.append(("group", added, inner))
        if closer.count:
            repl.append(node)
        nodes[found : pos + 1] = repl
        pos = found + len(repl) - (1 if closer.count else 0)
    return [("text", d[1].ch * d[1].count) if d[0] == "delim" else d for d in nodes]


def _scan_inline(
    text: str, roles: frozenset, href: str | None = None, refs: dict[str, str] | None = None
) -> list[InlineRun]:
    """Split ``text`` into role-tagged runs, emphasis nested
    (``**bold _and italic_**``). ``roles`` is the set already in force from the
    enclosing scan; ``href`` is the link URL when scanning inside a link; ``refs``
    resolves ``[text][label]`` reference links. A literal ``\\n`` is a hard line
    break, passed through for the wrapper to split a row on; so is ``<br>``."""
    refs = refs or {}
    nodes = _match_emphasis(_tokenize_inline(text, roles, refs))
    out: list[InlineRun] = []
    # The roles HTML tags have opened so far, and the ``<a href>`` in force:
    # a tag may close in another emphasis group than it opened in.
    tag_roles: dict[str, int] = {}
    hrefs: list[str] = []

    def emit(t: str, r: frozenset, h: str | None) -> None:
        if not t:
            return
        r = r | {k for k, v in tag_roles.items() if v > 0}
        if hrefs and hrefs[-1]:
            r = r | {"link"}
            h = h or hrefs[-1]
        r = frozenset(r)
        if out and out[-1][1] == r and out[-1][2] == h:
            out[-1] = (out[-1][0] + t, r, h)
        else:
            out.append((t, r, h))

    def walk(items: list[tuple], r: frozenset) -> None:
        for node in items:
            kind = node[0]
            if kind == "text":
                emit(node[1], r, href)
            elif kind == "run":
                emit(node[1], r | node[2], node[3] or href)
            elif kind == "runs":
                for t, rr, h in node[1]:
                    emit(t, r | rr, h or href)
            elif kind == "group":
                walk(node[2], r | node[1])
            elif kind == "tag":
                _, name, closing, attrs = node
                if name in ("br", "wbr"):
                    if name == "br" and not closing:
                        emit("\n", r, href)
                elif name in _HTML_ROLE_TAGS:
                    role = _HTML_ROLE_TAGS[name]
                    if closing:
                        if tag_roles.get(role, 0) > 0:
                            tag_roles[role] -= 1
                    else:
                        tag_roles[role] = tag_roles.get(role, 0) + 1
                elif name == "a":
                    if closing:
                        if hrefs:
                            hrefs.pop()
                    else:
                        hrefs.append(_html_attrs(attrs).get("href", ""))
                elif name == "img" and not closing:
                    # An image amid text has no place in a row: its alt
                    # text stands in, as a browser shows a broken one.
                    emit(_html_attrs(attrs).get("alt", ""), r, href)
                # Any other element carries nothing this view draws.

    walk(nodes, roles)
    return out


def _parse_inline(text: str, refs: dict[str, str] | None = None) -> list[InlineRun]:
    return _scan_inline(text, frozenset(), refs=refs)


# --- block parsing ------------------------------------------------------------


def _list_interrupts(m: "re.Match[str]") -> bool:
    """Whether the list item ``m`` may start a list in the middle of a
    paragraph (CommonMark 5.2): a bullet with text, or an ordered item
    numbered 1 - so a wrapped line that happens to begin ``3)`` or ``404.``
    stays in its sentence."""
    marker, text = m.group(2), m.group(3)
    if not text.strip():
        return False
    return marker in ("-", "*", "+") or int(marker[:-1]) == 1


def _is_block_break(line: str) -> bool:
    """True when ``line`` starts a new block, so a paragraph stops gathering."""
    s = line.strip()
    lm = _LIST_RE.match(line)
    return (
        s == ""
        or bool(_HEADING_RE.match(line))
        or bool(_HRULE_RE.match(s))
        or s.startswith(">")
        or bool(lm and _list_interrupts(lm))
        or bool(_FENCE_RE.match(line))
        or bool(_DIV_RE.match(line))
        or _html_block_kind(line, interrupting=True) is not None
    )


def _indent_width(line: str) -> int:
    """Columns of leading whitespace, a tab counting to the next multiple of 4."""
    exp = line.expandtabs(4)
    return len(exp) - len(exp.lstrip(" "))


def _strip_columns(line: str, cols: int) -> str:
    """``line`` with up to ``cols`` columns of leading whitespace removed; a
    tab only partly inside them leaves its remaining columns as spaces, and
    the rest of the line (tabs in code included) is kept as written."""
    col = k = 0
    while k < len(line) and col < cols and line[k] in " \t":
        step = 4 - col % 4 if line[k] == "\t" else 1
        if col + step > cols:
            return " " * (col + step - cols) + line[k + 1:]
        col += step
        k += 1
    return line[k:]


def _list_content_col(m: "re.Match[str]", line: str) -> int:
    """The column a list item's content starts at (CommonMark 5.2): after
    the marker and its spaces - just one when more than four follow, as the
    rest then indent a code block - which a later line must reach to belong
    to the item."""
    exp = line.expandtabs(4)
    em = _LIST_RE.match(exp) or m
    marker_end = em.end(2)
    if not em.group(3).strip() or em.start(3) - marker_end > 4:
        return marker_end + 1
    return em.start(3)


# CommonMark 4.6's HTML block starts: a comment, a block-level element (which
# may interrupt a paragraph), or any known element alone on its line (which
# may not). A placeholder such as ``<dir>`` is not a known element, so it
# stays text where GitHub would swallow it.
_HTML_BLOCK_TAGS = frozenset("""
address article aside base basefont blockquote body caption center col colgroup dd
details dialog div dl dt fieldset figcaption figure footer form frame frameset h1 h2
h3 h4 h5 h6 head header hr html iframe legend li link main menuitem nav noframes ol
optgroup option p param picture search section summary table tbody td tfoot th thead
title tr track ul video
""".split())
_HTML_BLOCK6_RE = re.compile(r"^ {0,3}</?([A-Za-z][A-Za-z0-9-]*)(?:\s|/?>|$)")
_HTML_BLOCK7_RE = re.compile(
    r"^ {0,3}(?:<[A-Za-z][A-Za-z0-9-]*(?:\s+" + _HTML_ATTR + r")*\s*/?>|</[A-Za-z][A-Za-z0-9-]*\s*>)\s*$")


def _html_block_kind(line: str, interrupting: bool = False) -> str | None:
    """``comment`` / ``table`` / ``block`` when ``line`` opens an HTML block,
    else None; ``interrupting`` asks for the kinds that may cut a paragraph."""
    if re.match(r"^ {0,3}<!--", line):
        return "comment"
    m = _HTML_BLOCK6_RE.match(line)
    if m and m.group(1).lower() in _HTML_BLOCK_TAGS:
        return "table" if re.match(r"^ {0,3}<table\b", line, re.I) else "block"
    if not interrupting:
        m7 = _HTML_BLOCK7_RE.match(line)
        if m7:
            name = re.match(r"^ {0,3}</?([A-Za-z][A-Za-z0-9-]*)", line).group(1).lower()
            if name in _HTML_ELEMENTS and name not in ("pre", "script", "style", "textarea"):
                return "block"
    return None


def _fence_closing(opening: str) -> "re.Pattern[str]":
    """CommonMark's closing fence for ``opening``: the same character, at
    least as many of it, and nothing after but spaces."""
    return re.compile(r"^\s*" + re.escape(opening[0]) + "{" + str(len(opening)) + r",}\s*$")


def _contain(name: str | None, sems: list[_SemLine], boxes: list[int],
             arg: str | None = None) -> None:
    """Apply a fenced container named ``name`` to its parsed lines. An
    unknown name leaves them as they are (Pandoc keeps the content too)."""
    if name in ("indent", "bullet"):
        left, right = _DIV_INDENT, 0.0
        if name == "bullet":
            first = next((m for m in sems if m.block not in ("blank", "pad")), None)
            if first is not None and first.dot is None:
                first.dot = (arg or "", first.inset)
                for m in sems:
                    if m.dot is not None and m is not first:
                        m.dot = (m.dot[0], m.dot[1] + left)
                for m in sems:
                    if m.box is not None:
                        o, bl, br = m.box
                        m.box = (o, bl + left, br + right)
                    m.inset += left
                return
    elif name == "box":
        field_look = arg == "field"
        left = right = _FIELD_PAD_X if field_look else _BOX_PAD_X
        ordinal = (boxes[0], "field") if field_look else boxes[0]
        boxes[0] += 1
        pad = "field" if field_look else ""
        sems.insert(0, _SemLine("pad", 0, pad, [], wrap=False))
        sems.append(_SemLine("pad", 0, pad, [], wrap=False))
    else:
        return
    for sem in sems:
        if sem.dot is not None:
            sem.dot = (sem.dot[0], sem.dot[1] + left)
        if sem.box is not None:
            # An inner container's box moves with this one's inset (a box in
            # a box draws the inner one only).
            o, bl, br = sem.box
            sem.box = (o, bl + left, br + right)
        elif name == "box":
            sem.box = (ordinal, sem.inset, sem.inset_r)
        sem.inset += left
        sem.inset_r += right


def _hard_break(raw: str) -> bool:
    """A source line ends with a hard line break when it has two+ trailing spaces
    or a trailing backslash (GFM) — the next line then starts its own row."""
    return raw.endswith("  ") or raw.rstrip(" ").endswith("\\")


def _join_para(raw_lines: list[str]) -> str:
    """Join a paragraph's source lines into one flow: a hard break at a line end
    becomes a literal ``\\n`` (a forced row break the wrapper honors), every other
    join a space. A ``\\`` that signalled the break is dropped."""
    segs: list[str] = []
    n = len(raw_lines)
    for k, raw in enumerate(raw_lines):
        s = raw.strip()
        hard = k < n - 1 and _hard_break(raw)
        if hard and not raw.endswith("  ") and s.endswith("\\"):
            s = s[:-1]
        segs.append(s)
        if k < n - 1:
            segs.append("\n" if hard else " ")
    return "".join(segs)


def _split_table_row(line: str) -> list[str]:
    """Split a pipe-table row into trimmed cell texts, honoring ``\\|`` escapes
    and the optional leading/trailing outer pipes.

    Only ``\\|`` is resolved here. GFM gives that one pair its own rule — it is
    the only way a pipe reaches a cell at all, code spans included — but every
    other backslash is ordinary inline text and belongs to :func:`_parse_inline`,
    which knows that a code span takes its content literally. Unescaping the
    whole row instead swallowed the backslash *and* the character behind it, so
    a cell reading ``\\`` came out as an empty code span (xefm#389)."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells: list[str] = []
    buf: list[str] = []
    k = 0
    while k < len(s):
        ch = s[k]
        if ch == "\\" and k + 1 < len(s):
            # Either way the pair is consumed as one unit, so the pipe in a
            # "\\|" never reads as a cell boundary.
            buf.append("|" if s[k + 1] == "|" else ch + s[k + 1])
            k += 2
            continue
        if ch == "|":
            cells.append("".join(buf))
            buf = []
            k += 1
            continue
        buf.append(ch)
        k += 1
    cells.append("".join(buf))
    return [c.strip() for c in cells]


def _slug(text: str) -> str:
    """A GitHub-style heading anchor slug: lowercased, punctuation dropped, spaces
    to hyphens. ``## My Section!`` -> ``my-section`` so ``[x](#my-section)`` finds it."""
    text = re.sub(r"[^\w\- ]", "", text).strip().lower()
    return re.sub(r"\s+", "-", text)


def _delim_align(cell: str) -> str:
    """Column alignment from a delimiter cell: ``:--`` left, ``--:`` right,
    ``:-:`` center, plain dashes default to left (GitHub's default)."""
    cell = cell.strip()
    left, right = cell.startswith(":"), cell.endswith(":")
    if left and right:
        return "center"
    if right:
        return "right"
    return "left"


def _collect_refs(lines: list[str]) -> tuple[dict[str, str], list[str]]:
    """First pass: pull ``[label]: url`` reference definitions out of the source
    (skipping fenced code) into a dict, blanking their lines so they never render
    — a later ``[text][label]`` resolves even when the def appears below it."""
    refs: dict[str, str] = {}
    kept: list[str] = []
    in_fence, fence_marker = False, ""
    for ln in lines:
        fm = _FENCE_RE.match(ln)
        if fm:
            marker = fm.group(1)[0]
            if in_fence:
                if marker == fence_marker:
                    in_fence = False
            else:
                in_fence, fence_marker = True, marker
            kept.append(ln)
            continue
        if not in_fence:
            m = _REF_DEF_RE.match(ln)
            if m:
                refs.setdefault(m.group(1).strip().lower(), m.group(2))
                kept.append("")
                continue
        kept.append(ln)
    return refs, kept


def _code_texts(sems: list[_SemLine]) -> list[str]:
    """Each fenced code block's text, in document order, as its source lines
    joined — what that block's Copy button puts on the clipboard."""
    return ["\n".join(t for t, _, _ in sem.runs) for sem in sems if sem.block == "code"]


_MD_LINE_END_RE = re.compile(r"\r\n|\r|\n")


def parse_markdown(src: str) -> list[_SemLine]:
    """Parse Markdown source into the semantic line list the view lays out."""
    # CommonMark's line endings: LF, CR or CRLF. A CRLF file split at LF alone
    # kept a "\r" on every line: in code blocks it reached the draw, and a
    # table's rows no longer ended in "|" (#217).
    lines = _MD_LINE_END_RE.split(src)
    refs, lines = _collect_refs(lines)
    return _parse_lines(lines, refs)


def _parse_lines(lines: list[str], refs: dict[str, str],
                 boxes: list[int] | None = None) -> list[_SemLine]:
    """The block loop, over a (ref-stripped) line list. Split from
    ``parse_markdown`` so a block quote can re-parse its inner lines recursively
    (nested quotes, lists in quotes, reflowed multi-line quotes) with the same
    reference definitions in scope."""
    out: list[_SemLine] = []
    if boxes is None:
        boxes = [0]
    # The content columns of the list items still open (CommonMark's list
    # containers): a block indented to an item's column after a blank line -
    # a second paragraph, a fenced code block - is inside it, so it shifts
    # right with the item's text and its own indentation counts from there.
    cols: list[int] = []
    # Where the block being parsed began in ``out``, and the list inset it
    # takes: applied when the next block starts (see settle).
    mark, mark_inset = 0, 0.0

    def settle() -> None:
        if mark_inset:
            for sem in out[mark:]:
                if sem.block != "list":
                    sem.inset += mark_inset

    i, n = 0, len(lines)
    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        settle()
        mark, mark_inset = len(out), 0.0
        if stripped:
            w = _indent_width(raw)
            while cols and w < cols[-1]:
                cols.pop()
            base = cols[-1] if cols else 0
            mark_inset = _LIST_INDENT * len(cols)
            # An indented code block: four columns past the container's
            # content, at a block start (it never cuts a paragraph).
            after_break = (i == 0 or not lines[i - 1].strip()
                           or (out and out[-1].block in ("heading", "rule", "code", "table", "image")))
            if w >= base + 4 and after_break:
                code_lines: list[str] = []
                while i < n and (not lines[i].strip() or _indent_width(lines[i]) >= base + 4):
                    code_lines.append(_strip_columns(lines[i], base + 4))
                    i += 1
                while code_lines and not code_lines[-1].strip():
                    code_lines.pop()
                    i -= 1
                runs = [(ln, frozenset(), None) for ln in code_lines]
                out.append(_SemLine("code", 0, "", runs, wrap=False, data=None))
                continue

            kind = _html_block_kind(raw)
            if kind is not None:
                # An HTML block runs to a blank line - a comment to its
                # ``-->``, a table to its ``</table>`` (GitHub reads the
                # Markdown between its cells, blank lines and all).
                block: list[str] = []
                if kind == "comment":
                    while i < n:
                        block.append(lines[i])
                        i += 1
                        if "-->" in block[-1]:
                            break
                    continue
                if kind == "table":
                    while i < n:
                        block.append(lines[i])
                        i += 1
                        if re.search(r"</table\s*>", block[-1], re.I):
                            break
                else:
                    while i < n and lines[i].strip():
                        block.append(lines[i])
                        i += 1
                out.extend(_html_block_sems("\n".join(block), refs))
                continue

        div = _DIV_RE.match(raw)
        if div:
            i += 1
            if not div.group(2):
                continue  # a stray closing fence
            # Gather to the matching close: a nested container opens and
            # closes its own, and a code block is taken whole (a ``:::`` line
            # in it is code).
            width, inner, depth = len(div.group(1)), [], 0
            while i < n:
                ln = lines[i]
                f = _FENCE_RE.match(ln)
                if f:
                    closing = _fence_closing(f.group(1))
                    inner.append(ln)
                    i += 1
                    while i < n and not closing.match(lines[i]):
                        inner.append(lines[i])
                        i += 1
                    if i < n:
                        inner.append(lines[i])
                        i += 1
                    continue
                d = _DIV_RE.match(ln)
                i += 1
                if d:
                    if d.group(2):
                        depth += 1
                    elif depth:
                        depth -= 1
                    elif len(d.group(1)) >= width:
                        break
                inner.append(ln)
            sems = _parse_lines(inner, refs, boxes)
            _contain(div.group(2), sems, boxes, div.group(3))
            out.extend(sems)
            continue

        fence = _FENCE_RE.match(raw)
        if fence:
            opening = fence.group(1)
            # The info string after the opening fence names the language; its
            # first word drives syntax highlighting (``data`` carries it).
            info = raw[fence.end():].strip()
            lang = info.split()[0] if info else ""
            # CommonMark's closing fence: the same character, at least as many
            # of it as opened the block, and nothing after but spaces. So a
            # block opened with four backticks can hold a line of three — how a
            # writer embeds text that itself contains a fence.
            closing = _fence_closing(opening)
            # A fence indented N columns (inside a list item, say) takes up
            # to N off each of its lines (CommonMark 4.5), so the code keeps
            # its own indentation and not the item's.
            fence_w = _indent_width(raw)
            i += 1
            code_lines: list[str] = []
            while i < n and not closing.match(lines[i]):
                code_lines.append(_strip_columns(lines[i], fence_w))
                i += 1
            i += 1  # consume the closing fence (or run off the end)
            # One sem for the whole block (so it tokenizes as a unit); each source
            # line is a plain run, literal — fenced code is never inline-parsed.
            runs = [(ln, frozenset(), None) for ln in code_lines]
            out.append(_SemLine("code", 0, "", runs, wrap=False, data=(lang or None)))
            continue

        if stripped == "":
            out.append(_SemLine("blank", 0, "", [], wrap=False))
            i += 1
            continue

        img = _IMAGE_RE.match(stripped)
        if img:
            alt, path = img.group(1), img.group(2)
            out.append(
                _SemLine("image", 0, "", [(alt, frozenset(), None)], wrap=False, data=path)
            )
            i += 1
            continue

        m = _HEADING_RE.match(raw)
        if m:
            out.append(_SemLine("heading", len(m.group(1)), "", _parse_inline(m.group(2), refs)))
            i += 1
            continue

        if _HRULE_RE.match(stripped):
            out.append(_SemLine("rule", 0, "", [], wrap=False))
            i += 1
            continue

        if stripped.startswith(">"):
            # Gather the whole block quote (consecutive '>' lines and their lazy
            # paragraph continuations), strip one '>' level, and parse the inner
            # text recursively so a nested quote, a list inside a quote, and a
            # multi-line quoted paragraph all render (the last reflows as a flow).
            inner: list[str] = []
            while i < n and lines[i].strip():
                ln = lines[i]
                if ln.lstrip().startswith(">"):
                    inner.append(re.sub(r"^\s*>\s?", "", ln))
                elif _is_block_break(ln):
                    break
                else:
                    inner.append(ln.strip())
                i += 1
            for sem in _parse_lines(inner, refs, boxes):
                sem.quote_depth += 1
                out.append(sem)
            continue

        if "|" in raw and i + 1 < n and _TABLE_DELIM_RE.match(lines[i + 1]):
            header = _split_table_row(raw)
            ncol = len(header)
            aligns = [_delim_align(d) for d in _split_table_row(lines[i + 1])]
            aligns = (aligns + ["left"] * ncol)[:ncol]

            def cell(text: str) -> "list[InlineRun] | _CellImage":
                # A cell that opens with an image renders it (the common
                # side-by-side screenshot table), any text after it as a
                # caption below.
                return _cell_content(text, refs)

            i += 2
            body: list[list["list[InlineRun] | _CellImage"]] = []
            while i < n and lines[i].strip() and "|" in lines[i] and not _is_block_break(lines[i]):
                cells = (_split_table_row(lines[i]) + [""] * ncol)[:ncol]
                body.append([cell(c) for c in cells])
                i += 1
            tbl = _Table(header=[cell(c) for c in header], aligns=aligns, rows=body)
            out.append(_SemLine("table", 0, "", [], wrap=False, table=tbl))
            continue

        lm = _LIST_RE.match(raw)
        if lm:
            # Its depth is the number of items it sits inside: those whose
            # content column its marker reaches (popped above otherwise).
            depth = len(cols)
            col = _list_content_col(lm, raw)
            cols.append(col)
            mark_inset = 0.0
            marker = lm.group(2)
            bullet = "• " if marker in ("-", "*", "+") else marker + " "
            # Gather the item's paragraph: every following non-blank line that
            # starts no block of its own, indented or not (CommonMark's lazy
            # continuation). A list marker short of the content column is the
            # next item of an enclosing list; one past it a nested list, when
            # it may start one mid-paragraph.
            content = [lm.group(3)]
            i += 1
            while i < n and lines[i].strip():
                nxt = lines[i]
                nm = _LIST_RE.match(nxt)
                if nm and _indent_width(nxt) < col:
                    break
                if _is_block_break(nxt) or _SETEXT_RE.match(nxt) and nxt.strip().startswith("="):
                    break
                content.append(nxt.strip())
                i += 1
            text = " ".join(content)
            # A GitHub task item: a '[ ]'/'[x]' at the head of a bullet item
            # renders as an (un)checked box in place of the bullet.
            checked: bool | None = None
            tm = _TASK_RE.match(text)
            if tm and marker in ("-", "*", "+"):
                checked = tm.group(1).lower() == "x"
                text = tm.group(2)
                bullet = ("☑ " if checked else "☐ ")
            out.append(
                _SemLine(
                    "list", depth, "  " * depth + bullet,
                    _parse_inline(text, refs), checked=checked,
                )
            )
            continue

        # Paragraph, or a setext heading when the gathered line(s) are followed
        # by a '===' / '---' underline.
        para_raw = [raw]
        i += 1
        while i < n and not _is_block_break(lines[i]) and not _SETEXT_RE.match(lines[i]):
            # Inside a list item, a marker short of its content column is the
            # next item of a list already open - not a new list, so it ends
            # the paragraph whatever its number.
            if cols and _LIST_RE.match(lines[i]) and _indent_width(lines[i]) < cols[-1]:
                break
            para_raw.append(lines[i])
            i += 1
        if i < n and _SETEXT_RE.match(lines[i]) and any(p.strip() for p in para_raw):
            level = 1 if lines[i].lstrip()[0] == "=" else 2
            out.append(_SemLine("heading", level, "", _parse_inline(_join_para(para_raw), refs)))
            i += 1
            continue
        out.append(_SemLine("para", 0, "", _parse_inline(_join_para(para_raw), refs)))
    settle()
    return out


_HTML_IMG_RE = re.compile(r"<img\b([^>]*)>", re.I)
_HTML_HEADING_RE = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1\s*>", re.I | re.S)
_HTML_ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr\s*>", re.I | re.S)
_HTML_CELL_RE = re.compile(r"<(td|th)\b([^>]*)>(.*?)</\1\s*>", re.I | re.S)
# A cell (an HTML one, or a pipe-table one) that opens with an image, maybe
# inside a link, maybe followed by a ``<br>`` and a caption.
_CELL_IMG_RE = re.compile(
    r"^\s*(?:<a\b[^>]*>\s*)?(?:<img\b([^>]*)>|!\[([^\]]*)\]\(([^)\s]*)(?:\s+\"[^\"]*\")?\))"
    r"\s*(?:</a\s*>)?\s*(?:<br\s*/?>)?\s*(.*?)\s*$", re.I | re.S)


def _cell_content(text: str, refs: dict[str, str]) -> "list[InlineRun] | _CellImage":
    """A table cell's parsed content: an image (with any caption below it)
    when the cell opens with one, else its inline runs."""
    m = _CELL_IMG_RE.match(text)
    if m:
        if m.group(1) is not None:
            attrs = _html_attrs(m.group(1))
            alt, path = attrs.get("alt", ""), attrs.get("src", "")
        else:
            alt, path = m.group(2), m.group(3)
        if path:
            caption = _parse_inline(m.group(4), refs) if m.group(4) else []
            return _CellImage(alt, path, caption)
    return _parse_inline(text, refs)


def _html_block_sems(html: str, refs: dict[str, str]) -> list[_SemLine]:
    """Render an HTML block the way GitHub's sanitized view reads: a
    ``<table>`` as a table (its cells' images and text), an ``<img>`` as an
    image block, an ``<h1>``..``<h6>`` as a heading, and the text between as
    paragraphs with their inline tags applied. A cell's ``align`` and a
    percentage ``width`` lay its column out as a browser would."""
    out: list[_SemLine] = []
    rows = _HTML_ROW_RE.findall(html)
    if re.search(r"<table\b", html, re.I) and rows:
        grid: list[list["list[InlineRun] | _CellImage"]] = []
        aligns: list[str] = []
        widths: dict[int, float] = {}
        for row in rows:
            cells = _HTML_CELL_RE.findall(row)
            grid.append([_cell_content(re.sub(r"\s+", " ", body), refs) for _, _, body in cells])
            if not aligns:
                aligns = [(_html_attrs(attrs).get("align", "left").lower()) for _, attrs, _ in cells]
            for j, (_, attrs, _) in enumerate(cells):
                pct = _html_percent(_html_attrs(attrs).get("width"))
                if pct is not None:
                    # The widest any row asks for, as a browser takes it.
                    widths[j] = max(widths.get(j, 0.0), pct)
        ncol = max((len(r) for r in grid), default=0)
        if ncol:
            aligns = [a if a in ("left", "center", "right") else "left"
                      for a in (aligns + ["left"] * ncol)[:ncol]]
            grid = [(r + [[]] * ncol)[:ncol] for r in grid]
            out.append(_SemLine("table", 0, "", [], wrap=False,
                                table=_Table(header=grid[0], aligns=aligns, rows=grid[1:],
                                             widths=[widths.get(j) for j in range(ncol)]
                                             if widths else [])))
        return out

    def text_block(chunk: str) -> None:
        pos = 0
        for hm in _HTML_HEADING_RE.finditer(chunk):
            para(chunk[pos:hm.start()])
            out.append(_SemLine("heading", int(hm.group(1)), "",
                                _parse_inline(re.sub(r"\s+", " ", hm.group(2)).strip(), refs)))
            pos = hm.end()
        para(chunk[pos:])

    def para(chunk: str) -> None:
        runs = _parse_inline(re.sub(r"\s+", " ", chunk).strip(), refs)
        if any(t.strip() for t, _, _ in runs):
            out.append(_SemLine("para", 0, "", runs))

    def has_text(chunk: str) -> bool:
        return bool(_html_unescape(re.sub(r"<[^>]*>", "", chunk)).strip())

    # Images with nothing but whitespace (an ``&nbsp;``, the ``<a>`` around
    # each) between them share a line, as a browser flows them: one
    # ``images`` block, a row of download buttons staying a row.
    group: list[tuple[str, str, str | None, int | None, int | None]] = []

    def flush() -> None:
        if group:
            out.append(_SemLine("images", 0, "", [], wrap=False, images=list(group)))
            group.clear()

    href: str | None = None
    seg = 0
    for tm in _HTML_IMG_OR_A_RE.finditer(html):
        tag = tm.group(0)
        if tag[:4].lower() == "<img":
            between = html[seg:tm.start()]
            if has_text(between):
                flush()
                text_block(between)
            attrs = _html_attrs(tm.group(2))
            if attrs.get("src"):
                group.append((attrs["src"], attrs.get("alt", ""), href,
                              _html_px(attrs.get("width")), _html_px(attrs.get("height"))))
            seg = tm.end()
        elif tag[:2] == "</":
            href = None
        else:
            href = _html_attrs(tm.group(1)).get("href") or None
    tail = html[seg:]
    if has_text(tail):
        flush()
        text_block(tail)
    flush()
    return out


_HTML_IMG_OR_A_RE = re.compile(r"<a\b([^>]*)>|</a\s*>|<img\b([^>]*)>", re.I)


def _html_px(value: str | None) -> int | None:
    """An HTML ``width`` / ``height`` in pixels (``280``, ``280px``), else None
    - a percentage depends on a container this view does not have."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:px)?\s*", value or "")
    return max(1, round(float(m.group(1)))) if m else None


def _html_percent(value: str | None) -> float | None:
    """An HTML ``width="50%"`` as a fraction of the container (0.5), else None."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*%\s*", value or "")
    if not m:
        return None
    pct = float(m.group(1)) / 100.0
    return min(1.0, pct) if pct > 0 else None


# --- styling (roles -> concrete Style, theme-driven) --------------------------


def _block_style(
    block: str,
    level: int,
    base: Style,
    theme: Theme,
    text_font: Font,
    code_font: Font,
    heading_scales: dict[int, float],
    body_size: float,
) -> Style:
    """Base style for a whole semantic line, before inline roles are layered.
    Prose blocks carry the proportional ``text_font``; a heading carries it at
    its per-level point size (``body_size`` x the level's scale); a fenced code
    block carries the monospace ``code_font``."""
    if block == "heading":
        # A heading reads as a heading by weight and size alone — same color as
        # the body, no underline. On a terminal the size folds away, leaving the
        # bold that still distinguishes it. The size is relative to the body, so
        # a larger/smaller body face scales every heading with it.
        attr = base.attr | TextAttribute.BOLD
        scale = heading_scales.get(level)
        font = replace(text_font, size=body_size * scale) if scale is not None else text_font
        return Style(fg=base.fg, bg=base.bg, attr=attr, font=font)
    if block == "code":
        return Style(fg=_CODE_FG, bg=theme.control_bg, attr=base.attr, font=code_font)
    return Style(fg=base.fg, bg=base.bg, attr=base.attr, font=text_font)


def _run_style(run_roles: frozenset, base: Style, theme: Theme, code_font: Font) -> Style:
    """Layer inline roles onto a block's base style. An inline ``code`` run
    swaps to the monospace ``code_font`` over the block's proportional one."""
    fg, bg, attr, font = base.fg, base.bg, base.attr, base.font
    if "bold" in run_roles:
        attr |= TextAttribute.BOLD
    if "italic" in run_roles:
        attr |= TextAttribute.ITALIC
    if "strike" in run_roles:
        attr |= TextAttribute.STRIKETHROUGH
    if "code" in run_roles:
        fg, bg, font = _CODE_FG, theme.control_bg, code_font
    if "link" in run_roles:
        fg, attr = theme.accent, attr | TextAttribute.UNDERLINE
    return Style(fg=fg, bg=bg, attr=attr, font=font)


# --- span wrapping (style-preserving) -----------------------------------------


def _merge_cells(cells: list[Span]) -> list[Span]:
    """Collapse a run of (glyph, style, href) cells into spans, joining neighbors
    that share a style *and* href so the row draws in as few ``draw_text`` calls
    as possible (and a link stays one contiguous hit region)."""
    spans: list[Span] = []
    for glyph, style, href in cells:
        if spans and spans[-1][1] == style and spans[-1][2] == href:
            spans[-1] = (spans[-1][0] + glyph, style, href)
        else:
            spans.append((glyph, style, href))
    return spans


def _measure_cells(cells: list[Span], measure) -> float:
    """Width of a run of (glyph, style, href) cells, measuring each maximal
    same-style sub-run as a unit (so proportional kerning within a run is honored)."""
    return sum(measure(text, style) for text, style, _ in _merge_cells(cells))


def _wrap_spans(spans: list[Span], width: float, measure, *, word: bool) -> list[_Line]:
    """Word-wrap a styled line to ``width`` base units, preserving each glyph's
    style (and link href) across the break. A literal ``\\n`` cell is a hard line
    break: the flow is split there and each segment starts a fresh row."""
    cells: list[Span] = [
        (g, st, href) for text, st, href in spans for g in glyph_runs(text)
    ]
    if not any(c[0] == "\n" for c in cells):
        return _wrap_cells(cells, width, measure, word=word)
    rows: list[_Line] = []
    seg: list[Span] = []
    for c in cells:
        if c[0] == "\n":
            rows.extend(_wrap_cells(seg, width, measure, word=word))
            seg = []
        else:
            seg.append(c)
    rows.extend(_wrap_cells(seg, width, measure, word=word))
    return rows or [_Line()]


# --- incremental-search highlight ---------------------------------------------

# Search-match background = the surface blended toward amber, firmer for the
# current match — derived from the surface (not a fixed dark constant) so the
# highlight tracks the theme (a dark wash on a dark surface, a pale one on a
# light one), matching XeFM's text-viewer isearch.
_SEARCH_HUE: Color = (200, 175, 55)
_SEARCH_TINT = 0.24
#: The tints over a scene (the surface translucent over a wallpaper); a hit is
#: filled as a mark there too (DrawContext.fill_mark). See _search_bg.
_SEARCH_TINT_SCENE = 0.46
_SEARCH_CURRENT_TINT_SCENE = 0.62
_SEARCH_CURRENT_TINT = 0.46


def _mix(a: Color, b: Color, t: float) -> Color:
    """Linear RGB blend a->b by ``t`` (0..1)."""
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))  # type: ignore[return-value]


def _search_bg(surface: Color | None, current: bool, translucent: bool = False) -> Color:
    """Search-highlight background for ``surface``, firmer for the current match.
    Over a scene (``translucent``) the tints step up: they are relative to the
    surface, and a dark surface's tint was swallowed by the brighter scene that
    shows through it."""
    if translucent:
        tint = _SEARCH_CURRENT_TINT_SCENE if current else _SEARCH_TINT_SCENE
    else:
        tint = _SEARCH_CURRENT_TINT if current else _SEARCH_TINT
    return _mix(surface or (30, 30, 38), _SEARCH_HUE, tint)


def _wrap_tokens(cells: list[Span]):
    """Split a cell list into ``(is_space, cells)`` tokens for the word wrap: a
    whitespace run, or a run of glyphs that must stay on one line. Latin words
    run to the next space; a wide (CJK) glyph is a token boundary on either
    side unless kinsoku forbids the break."""
    i, n = 0, len(cells)
    while i < n:
        is_space = cells[i][0].isspace()
        j = i + 1
        while j < n and cells[j][0].isspace() == is_space:
            if not is_space:
                if may_break_between(cells[j - 1][0], cells[j][0]):
                    break
            j += 1
        yield is_space, cells[i:j]
        i = j


def _wrap_cells(cells: list[Span], width: float, measure, *, word: bool) -> list[_Line]:
    """Wrap a flat cell list to ``width`` base units. ``measure(text, style)``
    reports a fragment's width in base units (a column count on the grid, native
    metrics for a proportional font), so the same wrap follows both. ``word=False``
    breaks between glyphs regardless (the fenced-code path), so no content is lost.
    Each line after the first carries its ``joint``."""
    if width <= 0 or not cells:
        return [_Line(_merge_cells(cells))]
    rows: list[_Line] = []
    dropped = ""  # whitespace dropped since the last line was closed
    cur: list[Span] = []
    cur_w = 0.0

    def close_line() -> None:
        nonlocal cur, cur_w, dropped
        line = _Line(_merge_cells(cur))
        if rows:
            line.joint = dropped
        rows.append(line)
        cur, cur_w, dropped = [], 0.0, ""

    def hard_break(token: list[Span]) -> None:
        nonlocal cur, cur_w
        for cell in token:
            w = measure(cell[0], cell[1])
            if cur and cur_w + w > width:
                close_line()
            cur.append(cell)
            cur_w += w

    if not word:
        hard_break(cells)
        if cur:
            close_line()
        return rows

    for is_space, token in _wrap_tokens(cells):
        tok_w = _measure_cells(token, measure)
        if cur_w + tok_w <= width:
            cur.extend(token)
            cur_w += tok_w
            continue
        if cur:
            close_line()
        if is_space:
            dropped += "".join(c[0] for c in token)
            continue  # whitespace at a wrap boundary is dropped
        if tok_w <= width:
            cur, cur_w = list(token), tok_w
        else:
            hard_break(token)
    if cur:
        close_line()
    return rows or [_Line()]


#: The height, in logical pixels, a terminal cell is taken to have when an
#: image's natural size is measured on a character grid (see _natural_width).
_LOGICAL_CELL_H = 16.0


def _natural_width(px_w: float, lc: LayoutContext) -> float:
    """An image's natural width in base units: its pixels at one logical pixel
    each, as a browser shows an image (CSS pixels, not the display's).

    A GUI's base unit is measured in logical units on macOS (points) but in
    device pixels on Windows; ``lc.pixel_scale`` says how many of them make a
    logical pixel (the DPI scale there), so a 190 px badge is as wide at 150%
    on Windows as on macOS.
    A terminal reports its cell in *device* pixels, twice as many on a Retina
    display, and has no way to say what the display's scale is, so a 1280 px
    screenshot came out half as wide in the terminal as in the GUI. On a
    character grid the cell is therefore taken to be :data:`_LOGICAL_CELL_H`
    logical pixels tall, about what a terminal font is at scale 1, with the
    width that the cell's real aspect gives it. Only the natural size uses
    this; the aspect of what is drawn still comes from the real pixels."""
    pbw, pbh = lc.pixel_base
    if lc.snap and pbh > 0:
        return px_w / max(1e-6, pbw * _LOGICAL_CELL_H / pbh)
    return px_w * lc.pixel_scale / max(1e-6, pbw)


def _content_widths(spans: list[Span], measure) -> tuple[float, float]:
    """A table cell's (min-content, max-content) width, as a browser measures
    one: the widest piece the word wrap cannot break (a word; a single CJK
    glyph), and the widest line with no wrapping at all (a hard ``\\n`` break
    still splits it)."""
    cells: list[Span] = [
        (g, st, href) for text, st, href in spans for g in glyph_runs(text)
    ]
    lo = 0.0
    for is_space, token in _wrap_tokens(cells):
        if not is_space:
            lo = max(lo, _measure_cells(token, measure))
    hi, seg = 0.0, []
    for c in cells + [("\n", None, None)]:
        if c[0] == "\n":
            hi = max(hi, _measure_cells(seg, measure))
            seg = []
        else:
            seg.append(c)
    return lo, hi


#: The narrowest a column is squeezed to when not even its words fit.
_MIN_COLUMN = 3.0


def _column_widths(
    min_w: list[float], max_w: list[float], avail: float,
    shares: "list[float | None] | None" = None,
) -> list[float]:
    """Share ``avail`` among table columns as a browser's automatic table layout
    does, by content alone (:func:`_auto_column_widths`) unless ``shares`` says
    otherwise.

    ``shares`` gives a column its fraction of the table width (an HTML
    ``width="50%"``). The table then grows until every such column holds its
    unwrapped content at its share, up to ``avail``; each such column takes its
    share and the columns without one share what is left. The share is the
    author's word, so it holds even below the column's longest word, which then
    breaks: a long URL beside a screenshot no longer squeezes the screenshot.
    Shares adding up to more than the whole are ignored."""
    n = len(min_w)
    shares = (list(shares or []) + [None] * n)[:n]
    fixed = [j for j in range(n) if shares[j]]
    if not fixed or sum(shares[j] for j in fixed) > 1.0 + 1e-9:
        return _auto_column_widths(min_w, max_w, avail)
    max_w = [max(lo, hi) for lo, hi in zip(min_w, max_w)]
    free = [j for j in range(n) if not shares[j]]
    want = max([max_w[j] / shares[j] for j in fixed] + [sum(max_w)])
    rest_share = 1.0 - sum(shares[j] for j in fixed)
    free_max = sum(max_w[j] for j in free)
    if free_max > 0:
        want = max(want, free_max / rest_share) if rest_share > 1e-9 else avail
    table = max(0.0, min(avail, want))
    out = [0.0] * n
    for j in fixed:
        out[j] = max(_MIN_COLUMN, shares[j] * table)
    if free:
        rest = max(0.0, table - sum(out))
        sub = _auto_column_widths([min_w[j] for j in free], [max_w[j] for j in free], rest)
        for j, w in zip(free, sub):
            out[j] = w
    return out


def _auto_column_widths(min_w: list[float], max_w: list[float], avail: float) -> list[float]:
    """Share ``avail`` among table columns by content alone. Every column fits
    unwrapped -> its max-content width. Otherwise each
    column first gets its min-content width (no word is broken) and the rest is
    shared in proportion to how much more each would take unwrapped, so a short
    key column keeps its words whole and the long prose beside it does the
    wrapping. Only when not even the words fit are the min-content widths
    scaled down together (and words break)."""
    max_w = [max(lo, hi) for lo, hi in zip(min_w, max_w)]
    if sum(max_w) <= avail:
        return list(max_w)
    total_min = sum(min_w)
    if total_min <= avail:
        flex = [hi - lo for lo, hi in zip(min_w, max_w)]
        total_flex = sum(flex)
        extra = avail - total_min
        if total_flex <= 0:
            return list(min_w)
        return [lo + extra * f / total_flex for lo, f in zip(min_w, flex)]
    scale = max(0.0, avail) / total_min if total_min > 0 else 0.0
    return [max(_MIN_COLUMN, lo * scale) for lo in min_w]


def _snap_rows(h: float, lc: LayoutContext | None) -> float:
    """``h`` rounded up to whole rows on a character grid, as is. An image's
    aspect height is fractional; on a grid every row after it would then start
    mid-cell, and text (rounded to the nearest row) and the table's column bars
    and border rows would no longer agree on which row is which -- a table
    below a screenshot drew its bars one row up, over its own junctions."""
    if lc is not None and lc.snap and h > 0:
        return float(math.ceil(h - 1e-6))
    return h


class _LayoutJob:
    """A layout at one wrap width, built a block at a time so it can stop and
    resume across frames. ``next_sem`` is the first semantic line not yet laid
    out; ``rows`` / ``tops`` grow together (``tops[-1]`` is the height laid out
    so far)."""

    __slots__ = ("width", "next_sem", "rows", "tops", "anchors", "code_index",
                 "pitch", "body_size", "lh_cache", "marks")

    def __init__(self, width: float):
        self.width = width
        self.next_sem = 0
        self.rows: list[_Row] = []
        self.tops: list[float] = [0.0]
        self.anchors: list[tuple[str, int]] = []  # (slug, first row) per heading
        self.code_index = 0
        self.pitch = 1.0
        self.body_size = 0.0
        self.lh_cache: dict[Font | None, float] = {}
        # Where each semantic line laid out so far began: (rows, anchors,
        # code_index) before it, so ``update_source`` can cut the layout back
        # to the lines that did not change and resume from there.
        self.marks: list[tuple[int, int, int]] = []

    def cut(self, sem: int) -> None:
        """Forget every semantic line from ``sem`` on: the layout resumes
        there."""
        if sem >= self.next_sem:
            return
        rows, anchors, code_index = self.marks[sem]
        self.rows = self.rows[:rows]
        self.tops = self.tops[:rows + 1]
        self.anchors = self.anchors[:anchors]
        self.code_index = code_index
        self.marks = self.marks[:sem]
        self.next_sem = sem


class MarkdownView(Widget):
    _accessible_text = "static"  # its own texts are only read
    focusable = True

    # Text that scrolls past the top or bottom goes on into the margin around
    # it, and the scroll bar sits at its outer edge (DrawContext.bleed).
    bleeds = True

    def __init__(
        self,
        source: str = "",
        style: Style = DEFAULT_STYLE,
        text_font: Font = DEFAULT_TEXT_FONT,
        code_font: Font = DEFAULT_CODE_FONT,
        heading_scales: dict[int, float] = DEFAULT_HEADING_SCALES,
        selectable: bool = False,
        base_dir: str | None = None,
        on_link: Callable[[str], bool] | None = None,
        code_copy: bool = False,
    ):
        self.style = style
        #: A Copy button above every fenced code block (see the module doc).
        self.code_copy = code_copy
        # The code block whose button last copied, so it reads "Copied"; -1
        # for none. Reset when the keyboard focus moves or the source changes.
        self._copied_block = -1
        #: Link handler, per view: called with a followed link's href, exactly
        #: as written, before anything else happens to it — by a click or by
        #: Enter on a keyboard-focused link. Return True to say it was handled;
        #: False (or no handler) leaves the built-in behavior: a ``#slug``
        #: scrolls to that heading, anything else goes to ``Panel.open_url``.
        #: The view interprets no scheme on the handler's behalf, so a host may
        #: use any it likes (``myapp:page``) without PuiKit knowing of it.
        self.on_link = on_link
        # Prose face (proportional on GUI) and code face (monospace). Both fold
        # to the single grid font on a terminal; bold/italic survive as attrs.
        self.text_font = text_font
        self.code_font = code_font
        # Directory a relative image path resolves against (the document's own
        # directory, normally — from_file defaults it). None keeps the historical
        # behavior: the path goes to the backend as written, i.e. relative to
        # the process CWD.
        self.base_dir = base_dir
        # Heading size per level, as a multiple of the body font size (visual
        # only; dropped on a terminal). Resolved to absolute points at layout.
        self.heading_scales = heading_scales
        self._sems: list[_SemLine] = parse_markdown(source)
        self._code_texts = _code_texts(self._sems)

        # Top of the viewport, in base units.
        self.offset: float = 0.0
        # Row pitch of the body face, the unit a line-scroll moves by (1.0 on a
        # terminal). Set each layout.
        self._line_pitch: float = 1.0

        # Wrap cache: a list of _Row. _row_tops[i] is the cumulative top of row i
        # (in base units); _row_tops[-1] is the total content height. Valid only
        # at _wrap_width; rebuilt on a resize.
        self._rows: list[_Row] | None = None
        # The timeline joins of the rows last asked about (_timeline): kept
        # with the list itself, so a new layout is never mistaken for it.
        self._timeline_rows: tuple[list[_Row] | None, int] = (None, 0)
        self._timeline_cache: list[tuple[int, int, float]] = []
        self._row_tops: list[float] = [0.0]
        self._wrap_width: float = -1.0
        self._view_h: float = 1.0
        # A layout depends only on (width, source) — never on the view height
        # or the scroll offset — so it is memoized per wrap width. draw() probes TWO widths each frame (the full width, then one
        # base unit narrower to reserve the scrollbar), so an overflowing document
        # alternates between them every frame; a single slot would miss on both
        # and re-lay-out the whole document twice per scroll step. Keeping both
        # widths warm makes a pure scroll re-lay-out nothing. Cleared when the
        # source changes; bounded so a live resize
        # (a stream of new widths) can't grow it without limit.
        self._layout_cache: dict[
            float, tuple[list[_Row], list[float], dict[str, float], float, _LayoutJob]
        ] = {}
        #: Keep showing the end of the document as it grows: after
        #: :meth:`update_source`, a view that showed its end (or was never
        #: drawn) shows the new end. A view scrolled away from it stays put.
        #: For a log or a conversation that is appended to while it is read.
        self.follow_end = False
        self._pad_x = 0.0
        # Set by update_source: the next draw lays out to the end and scrolls
        # there (follow_end, and the view was at its end).
        self._pin_end = False
        # Layouts still being built, per wrap width (see ``_LayoutJob``): a
        # long document is laid out a slice per frame. ``_layout_done`` says
        # whether the current ``_rows`` are the whole document; ``_layout_lc`` /
        # ``_layout_theme`` are the last draw's, so a call that needs every row
        # (search, select-all, End, a ``#slug`` jump) can finish the layout
        # outside a draw. ``_layout_ticking`` keeps the tick registration single.
        self._layout_jobs: dict[float, _LayoutJob] = {}
        self._layout_done = True
        # What a layout at one width learns that holds at every width: each
        # word's measured width, keyed by (text, style), and each image's size,
        # keyed by its resolved path. A live resize lays the document out at a
        # new width every frame, and it is these two that cost (a text measure
        # is a font shaping, an image size a file read). ``_measure_key`` is
        # what the widths were measured under - the backend's measure epoch
        # (a font change) and its base unit - and empties the memo when it moves.
        self._measure_memo: dict[tuple[str, Style], float] = {}
        self._measure_key: tuple | None = None
        self._epoch = 0
        self._image_sizes: dict[str, tuple[int, int] | None] = {}
        # The width the last draw laid out at, and whether it showed the bar:
        # a draw at another width is a resize in progress (see draw).
        self._drawn_w: float | None = None
        self._drawn_bar = False
        self._layout_lc: LayoutContext | None = None
        self._layout_theme: Theme | None = None
        # The theme and ``style`` the memoized layout was made under: its spans
        # carry their colors, so a change of either lays it out again.
        self._styled_with: tuple[Theme | None, Style | None] = (None, None)
        self._layout_ticking = False
        self._drawn = False

        # Click targets from the last draw: (x0, y0, x1, y1, url) in widget-local
        # base units, one per visible link span. The Panel is kept to open a URL.
        self._link_hits: list[tuple[float, float, float, float, str]] = []
        self._panel = None
        # Heading slug -> its top offset (base units), for ``[jump](#slug)`` links.
        # Rebuilt each layout alongside the row index.
        self._anchors: dict[str, float] = {}
        # Keyboard link focus. ``_links`` is every link in document order, each a
        # list of the span positions it occupies — ``(row, cell, line, span)``,
        # cell and line -1 outside a table — collected from the current layout
        # (``_links_rows`` is the layout it was built from). ``_link_focus`` is an
        # index into it, -1 for none. The ordinal survives a re-wrap: wrapping
        # splits a link's spans across more rows but never changes how many
        # links there are or their order.
        self._links: list[list[tuple[int, int, int, int]]] = []
        self._links_rows: list[_Row] | None = None
        self._links_count = 0  # len(_links_rows) then: a sliced layout grows in place
        self._link_focus: int = -1

        # Incremental search (driven by a host viewer's search bar; see the
        # ``search_*`` methods). The pattern highlights every occurrence in the
        # visible rows; the navigable match set is the display rows that contain
        # it (the row is the unit, mirroring XeFM's text-viewer isearch, which
        # walks matching lines). ``_search_token`` records the (pattern, wrap
        # width) the set was built at so a resize that re-wraps the document
        # rebuilds it; ``_search_origin`` is the pre-search scroll, restored on
        # cancel.
        self._search_pattern: str = ""
        self._search_rows: list[int] = []  # indices into _rows with a hit
        self._search_pos: int = -1         # index into _search_rows (current match)
        self._search_token: tuple[str, float] = ("", -1.0)
        self._search_origin: float = 0.0
        #: Optional extra search matcher a host plugs in on top of the built-in
        #: literal matching: ``(pattern, row_text) -> [(start, end), ...]`` hit
        #: spans, or ``None`` for "no opinion, literal only" (e.g. Migemo makes
        #: romaji match Japanese). A row matches when either test hits, and the
        #: extra spans are highlighted alongside the literal ones.
        self.search_matcher: Callable[[str, str], list[tuple[int, int]] | None] | None = None

        # Read-only text selection (opt-in; a host file viewer sets it). Modeled
        # over the laid-out ``_rows`` as ``(row, cell, line, glyph)`` positions —
        # the same rows the draw virtualizes — so a selection rides the existing
        # scroll and per-glyph styling (which also drives a faithful rich copy).
        # Prose / code / heading rows use ``cell = line = 0`` (a flat glyph run);
        # a table row addresses a cell, a wrapped line within it, and a glyph, so a
        # drag selects cell text and a copy reproduces the grid (TSV / an HTML
        # ``<table>``). The 4-tuple sorts in reading order (row, then cell-major,
        # then line, then glyph), so range math is uniform across both. Click/drag
        # selects, double/triple-click escalate to word/line, and Cmd/Ctrl+A / +C
        # select-all / copy. See the ``--- selection ---`` block.
        self.selectable = selectable
        self._sel_anchor: tuple[int, int, int, int] | None = None  # fixed end
        self._sel_cursor: tuple[int, int, int, int] | None = None  # moving end (drag)
        self._sel_granularity = 1                        # 1 caret / 2 word / 3 line
        self._sel_base: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None = None
        self._sel_clicks: MultiClickTracker[tuple[int, int, int, int]] = MultiClickTracker()
        self._sel_pressed = False   # set between a press in this widget and release
        self._sel_dragged = False   # a drag happened, so the trailing click won't open a link
        # Drag held past the top/bottom edge: keeps scrolling the document under
        # it, so a selection can run past one screenful. ``_sel_drag_x`` /
        # ``_sel_edge_dir`` place the selection's moving end on each scrolled row.
        self._sel_edge_scroll = EdgeAutoScroll(self._sel_edge_step)
        self._sel_drag_x = 0.0
        self._sel_edge_dir = 0
        # Text measurement from the last draw (style-aware), used to hit-test a
        # pointer to a glyph and to place the selection highlight. The column-count
        # default keeps it sane before the first draw.
        self._measure = lambda text, style=None: float(len(text))

        # Remote (http/https) image bookkeeping. ``_remote_pending`` — a layout
        # pass saw a URL whose download hasn't settled; ``_remote_dirty`` — a
        # download settled since that layout (set from the fetch worker thread).
        # On a main-thread-dispatch backend the worker hands the rebuild straight
        # to the UI thread; elsewhere draw() registers ``_remote_tick`` (while
        # anything is pending) and the tick drains the flag — the same two
        # shapes Panel documents for its producer queues. ``_remote_ticking``
        # keeps the registration single.
        self._remote_pending = False
        self._remote_dirty = False
        self._remote_ticking = False

    # --- construction ---------------------------------------------------------

    @classmethod
    def from_file(
        cls,
        path: str,
        style: Style = DEFAULT_STYLE,
        text_font: Font = DEFAULT_TEXT_FONT,
        code_font: Font = DEFAULT_CODE_FONT,
        heading_scales: dict[int, float] = DEFAULT_HEADING_SCALES,
        selectable: bool = False,
        base_dir: str | None = None,
    ) -> "MarkdownView":
        """Build a view from a ``*.md`` file (read as UTF-8). Relative image
        paths resolve against the file's own directory unless ``base_dir``
        overrides it — the way the same document renders on GitHub."""
        with open(path, encoding="utf-8") as f:
            return cls(
                f.read(),
                style=style,
                text_font=text_font,
                code_font=code_font,
                heading_scales=heading_scales,
                selectable=selectable,
                base_dir=base_dir or os.path.dirname(os.path.abspath(path)),
            )

    @property
    def pad_x(self) -> float:
        """Blank space (base units) on each side of the content, inside the
        view: the text column narrows, the scrollbar stays at the view's
        right edge - a reading column in a wide pane, its bar at the edge."""
        return self._pad_x

    @pad_x.setter
    def pad_x(self, value: float) -> None:
        value = max(0.0, float(value))
        if value != self._pad_x:
            self._pad_x = value
            self._layout_cache.clear()
            self._layout_jobs = {}
            self._rows = None
            self._wrap_width = -1.0

    def set_source(self, source: str) -> None:
        self._image_sizes = {}
        self._sems = parse_markdown(source)
        self._code_texts = _code_texts(self._sems)
        self._copied_block = -1
        self.offset = 0.0
        self._rows = None
        self._wrap_width = -1.0
        self._layout_cache.clear()
        self._layout_jobs.clear()
        self._links, self._links_rows, self._link_focus = [], None, -1
        self.clear_search()
        self.clear_selection()

    def update_source(self, source: str) -> None:
        """Replace the document with ``source``, keeping what can be kept: the
        scroll position (or the end, with :attr:`follow_end`), a selection in
        the part that did not change, and the layout of the semantic lines
        before the first one that changed - so a document that grows at its
        end (a reply being streamed in) re-wraps only its last lines, not the
        whole of it. :meth:`set_source` starts afresh instead (back to the
        top, nothing selected)."""
        sems = parse_markdown(source)
        old = self._sems
        same = 0
        limit = min(len(old), len(sems))
        while same < limit and old[same] == sems[same]:
            same += 1
        at_end = self.follow_end and (
            self._pin_end or self._rows is None
            or (self._layout_done
                and self.offset + self._view_h >= self._row_tops[-1] - 1e-3))
        kept_rows = None  # rows still valid at the current width
        jobs: dict[float, _LayoutJob] = {}
        for width, entry in self._layout_cache.items():
            jobs[width] = entry[4]
        for width, job in self._layout_jobs.items():
            jobs.setdefault(width, job)
        for width, job in jobs.items():
            job.cut(same)
            if width == self._wrap_width:
                kept_rows = len(job.rows)
        self._sems = sems
        self._code_texts = _code_texts(sems)
        self._copied_block = -1
        self._layout_cache.clear()
        self._layout_jobs = dict(list(jobs.items())[-4:])
        self._rows = None
        self._wrap_width = -1.0
        self._links, self._links_rows, self._link_focus = [], None, -1
        self.clear_search()
        sel = (self._sel_anchor, self._sel_cursor)
        if None not in sel and (kept_rows is None
                                or max(sel)[0] >= kept_rows):
            self.clear_selection()
        if at_end:
            self._pin_end = True

    # --- image sources --------------------------------------------------------

    def _resolve_src(self, src: str) -> str | None:
        """A drawable local path for an image source as written in the document:
        an ``http(s)://`` URL maps into the download cache (None while its fetch
        is in flight or after it failed — the layout shows the alt text), a
        relative path resolves against ``base_dir`` when one is set, and
        anything else passes through untouched. Resolving here — before the row
        is built — keeps layout (measure_image) and draw (draw_image) reading
        the same file, and keeps every backend URL-unaware."""
        if _remote_image.is_remote(src):
            path = _remote_image.get(src, self._on_remote_done)
            if path is None:
                self._remote_pending = True
            return path
        if self.base_dir and not os.path.isabs(src):
            return os.path.join(self.base_dir, src)
        return src

    def _on_remote_done(self, _url: str) -> None:
        # Fetch-worker side of a settled download: mark the layout stale, and
        # where the backend can dispatch, hand the rebuild to the UI thread now.
        # Elsewhere the animation tick registered by draw() picks the flag up.
        self._remote_dirty = True
        panel = self._panel
        if panel is not None and panel.dispatches_to_main_thread:
            panel.call_on_main_thread(self._remote_refresh)

    def _remote_invalidate(self) -> None:
        """Drop the memoized layout after a download settled: the URL now
        resolves to a real file — or to a permanent failure whose alt text
        stays. The next layout re-resolves and re-arms ``_remote_pending`` if
        other URLs remain in flight."""
        self._remote_dirty = False
        self._remote_pending = False
        self._rows = None
        self._wrap_width = -1.0
        self._layout_cache.clear()
        self._layout_jobs.clear()

    def _restyle(self) -> None:
        """Drop the memoized layout after the theme or ``style`` changed (the
        app switched themes): the rows hold the old colors. The source, the
        scroll offset and the selection stay."""
        self._rows = None
        self._wrap_width = -1.0
        self._layout_cache.clear()
        self._layout_jobs.clear()
        self._links_rows = None

    def _remote_refresh(self) -> None:
        """UI-thread rebuild after a download settled: invalidate and repaint."""
        if not self._remote_dirty:
            return
        self._remote_invalidate()
        if self._panel is not None:
            self._panel.render()

    def _remote_tick(self) -> bool:
        """Per-frame drain for backends without main-thread dispatch (curses,
        web): rebuild when a download has settled, keep ticking while any is
        still in flight. The refresh re-lays-out, which re-arms
        ``_remote_pending`` if URLs remain outstanding."""
        if self._remote_dirty:
            self._remote_refresh()
        if not self._remote_pending:
            self._remote_ticking = False
            return False
        return True

    # --- layout ---------------------------------------------------------------

    def measure(self, ctx: LayoutContext, axis: str, available: float) -> SizeRequest:
        """Height of the whole document wrapped to ``available`` base units —
        the same layout ``draw`` runs, so a view given that height shows all
        of it without a scrollbar. That is what a container needs to size
        itself to the content rather than guess, which on a GUI it cannot:
        table borders, heading sizes and a proportional face all change the
        pitch. It may shrink to one line (the rest then scrolls). Images count
        at their full height. The layout runs on a
        throwaway copy, so a view on screen keeps its rows, caches and scroll
        position. Width: no opinion — the text wraps to whatever it gets."""
        if axis != "y":
            return SizeRequest()
        probe = copy.copy(self)
        probe._layout_cache = {}
        probe._layout_jobs = {}
        # Colors do not move anything, so the default theme lays out the same.
        probe._layout(available, ctx, DEFAULT_THEME)
        h = probe._row_tops[-1]
        return SizeRequest(min=min(h, probe._line_pitch), preferred=h, max=h)

    def _layout(
        self,
        width: float,
        lc: LayoutContext,
        theme: Theme,
        *,
        deadline: float | None = None,
        min_h: float = 0.0,
        max_h: float = float("inf"),
    ) -> bool:
        """Wrap the semantic lines to ``width`` base units into the flat list of
        ``_Row`` (``self._rows``) with its cumulative ``_row_tops`` index, and
        return whether that layout is the whole document. Wrapping and every row
        height go through ``lc`` so a proportional / sized face measures and
        spaces correctly, and an image is sized to its aspect ratio. A finished
        layout is memoized per width; rebuilt only when the width or the source
        changes.

        With no ``deadline`` the layout runs to the end. With one (a
        ``time.perf_counter`` value) it stops once that time has passed and at
        least ``min_h`` is laid out, and the next call at the same width resumes
        where it stopped. It also stops as soon as more than ``max_h`` is laid
        out — all ``draw`` needs to learn that a width overflows the view."""
        cached = self._layout_cache.get(width)
        if cached is not None:
            self._rows, self._row_tops, self._anchors, self._line_pitch = cached[:4]
            self._wrap_width = width
            self._layout_done = True
            return True
        job = self._layout_jobs.get(width)
        if job is None:
            job = _LayoutJob(width)
            # Bounded like the cache: a live resize starts a job per width.
            if len(self._layout_jobs) >= 4:
                self._layout_jobs.pop(next(iter(self._layout_jobs)))
            self._layout_jobs[width] = job
        done = self._run_layout(job, lc, theme, deadline, min_h, max_h)
        self._rows, self._row_tops, self._line_pitch = job.rows, job.tops, job.pitch
        self._anchors = {slug: job.tops[idx] for slug, idx in job.anchors if slug}
        self._wrap_width = width
        self._layout_done = done
        if done:
            del self._layout_jobs[width]
            # Memoize per width. Steady state holds just the two probe widths;
            # extra entries accrue only mid resize, so evict the oldest to keep
            # the dict bounded.
            if len(self._layout_cache) >= 4:
                self._layout_cache.pop(next(iter(self._layout_cache)))
            self._layout_cache[width] = (job.rows, job.tops, self._anchors, job.pitch, job)
        return done

    def _memo_measure(self, lc: LayoutContext) -> Callable[..., float]:
        """``lc.measure_text`` through the view's word-width memo, emptied when
        what the widths depend on changes (a font, the base unit)."""
        key = (self._epoch, lc.base_w, lc.base_h, lc.pixel_base)
        if key != self._measure_key:
            self._measure_key = key
            self._measure_memo = {}
        memo = self._measure_memo
        raw = lc.measure_text

        def measure(text: str, style: Style | None = None) -> float:
            k = (text, style)
            w = memo.get(k)
            if w is None:
                if len(memo) > 50000:
                    memo.clear()
                w = memo[k] = raw(text, style)
            return w
        return measure

    def _run_layout(
        self,
        job: _LayoutJob,
        lc: LayoutContext,
        theme: Theme,
        deadline: float | None,
        min_h: float,
        max_h: float,
    ) -> bool:
        """Lay out ``job``'s remaining semantic lines until the document ends
        (True) or a stop condition of :meth:`_layout` holds (False)."""
        width = job.width
        measure = self._memo_measure(lc)
        # Row height is the line height of the row's font(s); cache per font so a
        # long document does not re-resolve the same face per row. The grid font
        # reports 1.0, so a terminal stays one unit per row.
        lh_cache = job.lh_cache

        def line_height(style: Style) -> float:
            font = style.font
            if font not in lh_cache:
                lh_cache[font] = lc.measure_line_height(style)
            return lh_cache[font]

        if job.next_sem == 0:
            job.pitch = line_height(Style(font=self.text_font))
            # Body face point size, the size headings scale off of. The backend
            # owns the absolute value (the base size when text_font names none);
            # the widget keeps only the per-level ratio (DEFAULT_HEADING_SCALES).
            job.body_size = lc.measure_font_size(Style(font=self.text_font))
        self._line_pitch = job.pitch
        body_size = job.body_size
        rows = job.rows
        tops = job.tops
        sems = self._sems
        start = job.next_sem
        while job.next_sem < len(sems):
            if tops[-1] > max_h:
                return False
            # A sliced call always lays out at least one block, so a run of
            # ticks finishes the document even when every slice is overrun.
            if (deadline is not None and job.next_sem > start and tops[-1] >= min_h
                    and time.perf_counter() >= deadline):
                return False
            sem = sems[job.next_sem]
            job.marks.append((len(rows), len(job.anchors), job.code_index))
            job.next_sem += 1
            first_new = len(rows)
            self._layout_sem(sem, job, width, lc, theme, measure, line_height, body_size)
            for row in rows[first_new:]:
                tops.append(tops[-1] + row.height)
        return True

    def _layout_sem(self, sem: _SemLine, job: _LayoutJob, width: float, lc: LayoutContext,
                    theme: Theme, measure, line_height, body_size: float) -> None:
        """Append the rows of one semantic line to ``job.rows``, inside the
        containers around it."""
        start = len(job.rows)
        pad = self._pad_x
        if pad:
            box, dot = sem.box, sem.dot
            sem = replace(sem, inset=sem.inset + pad, inset_r=sem.inset_r + pad,
                          box=None if box is None else (box[0], box[1] + pad, box[2] + pad),
                          dot=None if dot is None else (dot[0], dot[1] + pad))
        self._layout_sem_rows(sem, job, width - sem.inset_r, lc, theme, measure,
                              line_height, body_size)
        if sem.dot is not None and len(job.rows) > start:
            job.rows[start].dot = sem.dot
        if not (sem.inset or sem.inset_r or sem.box):
            return
        box_bg = _box_bg(sem.box, theme)
        for row in job.rows[start:]:
            row.inset, row.fill_r, row.box = sem.inset, sem.inset_r, sem.box
            if sem.box is not None and row.spans:
                # Text on the panel: its own fill, so a grid cell keeps it.
                row.spans = [(t, replace(st, bg=box_bg)
                              if st.bg is None or st.bg == self.style.bg else st, h)
                             for t, st, h in row.spans]

    def _layout_sem_rows(
        self,
        sem: _SemLine,
        job: _LayoutJob,
        width: float,
        lc: LayoutContext,
        theme: Theme,
        measure: Callable[..., float],
        line_height: Callable[[Style], float],
        body_size: float,
    ) -> None:
        """Append the rows of one semantic line to ``job.rows``."""
        rows = job.rows
        anchors = job.anchors
        qd = sem.quote_depth
        qind = qd * _QUOTE_INDENT + sem.inset
        if sem.block == "pad":
            # The band above / below a box's content: a fraction of a line on
            # a vector backend; a grid spends no rows on it.
            if lc.vector_shapes:
                if sem.prefix == "field":
                    from .base import CONTROL_HEIGHT
                    rows.append(_Row(0.0, [], (CONTROL_HEIGHT - 1.0) / 2))
                else:
                    rows.append(_Row(0.0, [], _BOX_PAD_Y * job.pitch))
            elif sem.prefix == "field":
                # A field's band on a grid: a row drawn half in the panel
                # with a half-block glyph (_draw_box), so the text gets half
                # a cell above and below as a text field does.
                rows.append(_Row(0.0, [], job.pitch))
            return
        if sem.block == "blank":
            rows.append(_Row(0.0, [], job.pitch, quote=qd))
            return
        if sem.block == "rule":
            # A hairline on GUI, a ─ run on grid — resolved by draw_hairline
            # in draw(); the layout just marks the row.
            rows.append(_Row(0.0, [], job.pitch, rule=True, quote=qd))
            return
        if sem.block == "code":
            index = job.code_index if self.code_copy else -1
            job.code_index += 1
            rows.extend(self._layout_code(
                sem, width, measure, line_height, theme, qd, copy_index=index,
                pad_y=_CODE_PAD_Y * job.pitch if lc.vector_shapes else 0.0))
            return
        if sem.block == "table" and sem.table is not None:
            # A vector backend overlaps real strokes, so its border rows need
            # no grid cell of their own (near-zero height keeps the vertical
            # bars of adjacent text rows touching the horizontals); a grid
            # backend gives each border its own one-cell row for the glyphs.
            bh = max(1, lc.base_h)
            border_h = (1.0 / bh) if lc.vector_shapes else job.pitch
            # A small inner top/bottom margin so cell text does not sit flush
            # against the rules on GUI. The grid keeps borders in their own
            # rows (natural gap) and must stay integer-aligned, so 0 there.
            cell_pad_v = max(2.0 / bh, 0.1 * job.pitch) if lc.vector_shapes else 0.0

            rows.extend(
                self._layout_table(
                    sem.table, width - qind, measure, theme, qd, border_h,
                    cell_pad_v, lc.vector_shapes, lc, inset=sem.inset,
                )
            )
            return
        if sem.block == "images":
            self._layout_images(sem, job, width, lc, theme, measure, line_height, body_size)
            return
        if sem.block == "image":
            src = self._resolve_src(sem.data) if sem.data else None
            size = self._image_size(lc, src) if src else None
            alt = sem.runs[0][0] if sem.runs else None
            if src and size and size[0] > 0 and size[1] > 0 and not lc.images:
                # No picture will be drawn, only the alt glyph: one line for
                # it, not a box of blank rows the picture would have filled.
                rows.append(_Row(qind, [], job.pitch,
                                 image=(src, alt, width - qind, job.pitch),
                                 quote=qd))
            elif src and size and size[0] > 0 and size[1] > 0:
                # As a browser lays an image out: its own size, shrunk to
                # the width when wider, never enlarged; its height follows
                # the aspect, however tall, and the document scrolls. Sized
                # in the base unit's *physical* pixels (pixel_base): on a
                # character grid base_w/base_h are (1, 1) while a cell is
                # about twice as tall as wide.
                pbw, pbh = lc.pixel_base
                w = min(max(1.0, width - qind), _natural_width(size[0], lc))
                h = aspect_extent(w, True, size[0], size[1], pbw, pbh)
                rows.append(_Row(qind, [], _snap_rows(h, lc), image=(src, alt, w, h), quote=qd))
            elif src:
                # A real path we cannot size (unreadable / unknown format):
                # reserve one line and let the backend draw the alt glyph
                # (TUI) or its own missing-image treatment.
                rows.append(_Row(0.0, [], job.pitch,
                                 image=(src, alt, width, job.pitch), quote=qd))
            else:
                # A remote image still downloading (or failed for good):
                # show the alt text as a muted line, the way a browser does,
                # and let a completed fetch re-layout it into the real image.
                st = replace(Style(fg=self.style.fg, bg=self.style.bg,
                                   font=self.text_font), fg=theme.muted_text)
                rows.append(_Row(qind, [(alt or "", st, None)],
                                 job.pitch, quote=qd))
            return
        base = _block_style(
            sem.block, sem.level, self.style, theme,
            self.text_font, self.code_font, self.heading_scales, body_size,
        )
        # Quoted text reads muted (a GitHub blockquote), so recolor the base
        # for every run that doesn't set its own color (a link keeps accent).
        if qd:
            base = replace(base, fg=theme.muted_text)
        if sem.block == "heading":
            plain = "".join(t for t, _, _ in sem.runs)
            anchors.append((_slug(plain), len(rows)))
        spans = [
            (text, _run_style(roles, base, theme, self.code_font), href)
            for text, roles, href in sem.runs
        ]
        prefix = sem.prefix
        prefix_w = measure(prefix, base) if prefix else 0.0
        prefix_x, text_x = qind, qind + prefix_w
        if sem.block == "list":
            # GitHub's list: each level pads its text _LIST_INDENT further in,
            # and the marker sits right-aligned against the text. A marker too
            # wide for the padding (``100.`` on a grid) starts at the padding's
            # left edge and pushes its own text right instead of overhanging.
            prefix = prefix.lstrip(" ")
            prefix_w = measure(prefix, base) if prefix else 0.0
            text_x = qind + _LIST_INDENT * (sem.level + 1)
            prefix_x = max(qind + _LIST_INDENT * sem.level, text_x - prefix_w)
            text_x = prefix_x + prefix_w
        avail = max(1.0, width - text_x)
        wrapped = _wrap_spans(spans, avail, measure, word=sem.wrap)
        # A list marker / task box stays a text cell on the first row; a
        # block quote's ``│`` bars are strokes drawn by draw() from the row's
        # quote depth, so the content simply hangs at qind (+ prefix width).
        for k, row in enumerate(wrapped):
            if k == 0 and prefix:
                cells = [(prefix, base, None)] + row
                x0 = prefix_x
            else:
                # Continuation rows hang under the text, indented by the
                # measured prefix width (exact on every backend).
                cells = row
                x0 = text_x
            height = max((line_height(st) for _, st, _ in cells), default=line_height(base))
            hlevel = sem.level if sem.block == "heading" else 0
            rows.append(_Row(x0, cells, height, quote=qd, heading=hlevel,
                             joint=row.joint))

    def _image_size(self, lc: LayoutContext, src: str) -> tuple[int, int] | None:
        """``lc.measure_image(src)``, remembered for as long as the document."""
        if src not in self._image_sizes:
            self._image_sizes[src] = lc.measure_image(src)
        return self._image_sizes[src]

    def _layout_images(
        self,
        sem: _SemLine,
        job: _LayoutJob,
        width: float,
        lc: LayoutContext,
        theme: Theme,
        measure: Callable[..., float],
        line_height: Callable[[Style], float],
        body_size: float,
    ) -> None:
        """Lay out an ``images`` block: its pictures left to right at their
        natural size (an HTML ``width`` / ``height`` wins, as in a browser),
        wrapping to another row when the next does not fit. Where a picture
        cannot be drawn (a terminal without graphics, a format the backend
        does not read) the block reads as its alt texts instead, each a link
        when the picture was one."""
        qd = sem.quote_depth
        qind = qd * _QUOTE_INDENT + sem.inset
        avail = max(1.0, width - qind)
        pbw, pbh = lc.pixel_base
        placed: list[tuple[str, str, str | None, float, float]] = []
        for raw, alt, href, aw, ah in sem.images or []:
            src = self._resolve_src(raw) if raw else None
            size = self._image_size(lc, src) if src and lc.images else None
            if not (size and size[0] > 0 and size[1] > 0):
                placed = []
                break
            pw, ph = size
            if aw and ah:
                pw, ph = aw, ah
            elif aw:
                pw, ph = aw, ph * aw / pw
            elif ah:
                pw, ph = pw * ah / ph, ah
            w = min(avail, _natural_width(pw, lc))
            h = aspect_extent(w, True, pw, ph, pbw, pbh)
            placed.append((src, alt, href, w, h))
        if not placed:
            runs: list[InlineRun] = []
            for _raw, alt, href, _aw, _ah in sem.images or []:
                if not alt:
                    continue
                if runs:
                    runs.append(("   ", frozenset(), None))
                runs.append((alt, frozenset({"link"}) if href else frozenset(), href))
            if runs:
                self._layout_sem_rows(replace(sem, block="para", runs=runs, images=None),
                                      job, width, lc, theme, measure, line_height, body_size)
            return
        base = _block_style("para", 0, self.style, theme, self.text_font,
                            self.code_font, self.heading_scales, body_size)
        gap = measure("  ", base)
        # Between wrapped rows, the room a browser's line box leaves under an
        # inline image (a pixel layout; a grid has no fraction of a row).
        gap_y = 0.0 if lc.snap else 0.3 * job.pitch
        line: list[tuple[float, str, str | None, float, float, str | None]] = []
        x = qind
        first = [True]

        def emit() -> None:
            if line:
                # A later row carries the gap above its pictures, which sit at
                # its bottom: the space falls between the rows.
                lead = 0.0 if first[0] else gap_y
                first[0] = False
                height = _snap_rows(max(h for *_, h, _href in line) + lead, lc)
                job.rows.append(_Row(qind, [], height, quote=qd, images=list(line)))
                line.clear()

        for src, alt, href, w, h in placed:
            if line and x + w > qind + avail + 1e-6:
                emit()
                x = qind
            line.append((x, src, alt or None, w, h, href))
            x += w + gap
        emit()

    def _layout_code(
        self, sem: _SemLine, width: float, measure, line_height, theme: Theme, qd: int,
        copy_index: int = -1, pad_y: float = 0.0,
    ) -> list[_Row]:
        """Lay out a fenced code block: one row per (char-wrapped) source line,
        each carrying a ``code_bg`` so ``draw`` paints a continuous block-wide
        background. When Pygments is present and the fence named a language, runs
        are colored per token; otherwise the whole block is the flat code color."""
        qind = qd * _QUOTE_INDENT + sem.inset
        left = qind + _CODE_PAD
        avail = max(1.0, width - qind - 2 * _CODE_PAD)
        # Tabs drawn as the columns they stand for (stops every 4, as
        # CommonMark reads them): a terminal moves its cursor over a tab
        # without writing the cells it skips, so what the last frame left
        # there showed through and the rest of the line ran on past the
        # block (xefm#1019: a Read tool's numbered lines). The block's text,
        # which Copy hands over, keeps its tabs.
        code_lines = [t.expandtabs(4) for t, _, _ in sem.runs]
        highlighted = _highlight(code_lines, sem.data) if sem.data else None
        # When highlighting, the uncolored default is a neutral gray; without it,
        # the block keeps the flat warm code color (unchanged look).
        default_fg = _SYNTAX_DEFAULT_FG if highlighted is not None else _CODE_FG
        bg = theme.control_bg

        def style_for(color: Color | None) -> Style:
            return Style(fg=color or default_fg, bg=bg, font=self.code_font)

        base = style_for(None)
        h = line_height(base)
        rows: list[_Row] = []
        # The Copy button sits at the right end of the first row, which wraps
        # short of it, so no row of its own is spent on it.
        label_w = 0.0
        if copy_index >= 0:
            label_style = Style(fg=theme.muted_text, bg=bg, font=self.code_font)
            label_w = max(measure(_COPY_LABEL, label_style),
                          measure(_COPIED_LABEL, label_style)) + 1.0
        segments = highlighted if highlighted is not None else [[(ln, None)] for ln in code_lines]
        for k, segs in enumerate(segments):
            spans = [(text, style_for(color), None) for text, color in segs if text]
            row_avail = max(1.0, avail - (label_w if k == 0 else 0.0))
            wrapped = _wrap_spans(spans or [("", base, None)], row_avail, measure, word=False)
            for row in wrapped:
                rows.append(_Row(left, row, h, quote=qd, code_bg=bg, joint=row.joint))
        if copy_index >= 0 and rows:
            rows[0].copy_label = copy_index
            rows[0].copy_x = width - _CODE_PAD
        if pad_y and rows:
            # Bands above and below the lines: chrome (copy_block), so a
            # selection or a search never sees them.
            chrome = max(copy_index, 0)
            rows.insert(0, _Row(left, [], pad_y, quote=qd, code_bg=bg, copy_block=chrome))
            rows.append(_Row(left, [], pad_y, quote=qd, code_bg=bg, copy_block=chrome))
        return rows

    def _layout_table(
        self, tbl: _Table, width: float, measure, theme: Theme, qd: int,
        border_h: float, cell_pad_v: float, vector: bool,
        lc: LayoutContext | None = None, inset: float = 0.0,
    ) -> list[_Row]:
        """Lay a GFM table out as one ``_Row`` per grid row. Columns take their
        natural content width, scaled down proportionally (with a floor) when the
        table would overflow ``width``; each cell then wraps to its column and the
        row is as tall as its tallest cell. Border edges are shared by every row;
        ``border_h`` is the height a horizontal-rule row reserves (thin on a
        vector backend, a full grid cell on a character one), and ``cell_pad_v``
        the inner top/bottom margin added to each text row.

        Rows are told apart differently per backend: a vector backend draws a
        cheap hairline between every row, while a character grid — where a rule
        would cost a whole text row — zebra-stripes the body instead."""
        ncol = len(tbl.aligns)
        if ncol == 0:
            return []
        qind = qd * _QUOTE_INDENT + inset
        base = Style(fg=self.style.fg, bg=self.style.bg, font=self.text_font)
        if qd:
            base = replace(base, fg=theme.muted_text)
        hdr = replace(base, attr=base.attr | TextAttribute.BOLD)

        def to_spans(runs: list[InlineRun], b: Style) -> list[Span]:
            return [(t, _run_style(r, b, theme, self.code_font), h) for t, r, h in runs]

        # An image cell resolves its source and natural pixel size once, here;
        # ``sized`` maps the cell to (path, (iw, ih)). A cell whose image can't
        # be sized yet (downloading / failed / unreadable) falls back to its alt
        # text and lays out as an ordinary text cell.
        sized: dict[int, tuple[str, tuple[int, int]]] = {}

        def norm(c: "list[InlineRun] | _CellImage") -> "list[InlineRun] | _CellImage":
            if isinstance(c, _CellImage):
                src = self._resolve_src(c.path) if c.path else None
                size = self._image_size(lc, src) if lc is not None and src else None
                if src and size and size[0] > 0 and size[1] > 0:
                    sized[id(c)] = (src, size)
                    return c
                alt = [(c.alt, frozenset(), None)] if c.alt else []
                if alt and c.caption:
                    alt.append(("\n", frozenset(), None))
                return alt + list(c.caption)
            return c

        header_cells = [norm(c) for c in tbl.header]
        body_cells = [[norm(c) for c in r] for r in tbl.rows]

        def content_ws(c: "list[InlineRun] | _CellImage", b: Style) -> tuple[float, float]:
            """A cell's (min-content, max-content) width: its longest unbreakable
            piece, and its widest line unwrapped."""
            if isinstance(c, _CellImage):
                src_size = sized[id(c)]
                # The image's own width in base units (physical pixels per base
                # unit: a cell, on a grid). It shrinks to whatever its column
                # gets, so it asks for no minimum; a caption asks for its own.
                lo, hi = _content_widths(to_spans(c.caption, b), measure) if c.caption else (0.0, 0.0)
                return lo, max(hi, _natural_width(src_size[1][0], lc))
            return _content_widths(to_spans(c, b), measure)

        min_w = [0.0] * ncol
        max_w = [0.0] * ncol
        for cells_row, b in [(header_cells, hdr)] + [(r, base) for r in body_cells]:
            for j in range(min(ncol, len(cells_row))):
                lo, hi = content_ws(cells_row[j], b)
                min_w[j] = max(min_w[j], lo)
                max_w[j] = max(max_w[j], hi)
        fixed = ncol * 2 * _TABLE_PAD + (ncol + 1) * _TABLE_BORDER
        content_w = _column_widths(min_w, max_w, width - fixed, tbl.widths)
        if lc is not None and lc.snap:
            # Whole cells on a grid, so every column bar, band fill and cell
            # text lands on one agreed column instead of each rounding a
            # fractional edge its own way.
            content_w = [float(math.floor(w + 1e-6)) for w in content_w]

        # Border-column left coords (ncol + 1) and per-column text origins.
        edges: list[float] = []
        cols: list[tuple[float, float, str]] = []
        x = qind
        for j in range(ncol):
            edges.append(x)
            x += _TABLE_BORDER
            text_x = x + _TABLE_PAD
            cols.append((text_x, content_w[j], tbl.aligns[j]))
            x = text_x + content_w[j] + _TABLE_PAD
        edges.append(x)

        def hline(role: str) -> _Row:
            return _Row(qind, [], border_h, quote=qd, table=_TableRow([], edges, hline=True, role=role))

        def band_row(
            cell_runs: "list[list[InlineRun] | _CellImage]", base_style: Style,
            band_bg: Color | None, header: bool = False,
        ) -> _Row:
            # Cell text carries the band bg per glyph (a grid draw_text replaces the
            # whole cell style, so the fill alone would be erased under the text);
            # draw() also fills the band across the row so the gaps carry it too.
            cells: list[tuple[float, float, str, list[_Line]]] = []
            images: list[tuple[str, str | None, float, float] | None] = []
            text_dy: list[float] = []
            cell_h = self._line_pitch
            for j, (text_x, w, align) in enumerate(cols):
                c = cell_runs[j] if j < len(cell_runs) else []
                if isinstance(c, _CellImage):
                    src, (pw, ph) = sized[id(c)]
                    # Natural size up to the column width (no upscaling a small
                    # icon to fill its column), height following the aspect
                    # ratio, as for a block image.
                    # In the base unit's physical pixels, as for a block image.
                    pbw, pbh = lc.pixel_base
                    iw = min(w, _natural_width(pw, lc))
                    ih = aspect_extent(iw, True, pw, ph, pbw, pbh)
                    images.append((src, c.alt or None, iw, ih))
                    dy = _snap_rows(ih, lc)
                    cap = (_wrap_spans(to_spans(c.caption, base_style), w, measure, word=True)
                           if c.caption else [_Line()])
                    text_dy.append(dy if c.caption else 0.0)
                    cell_h = max(cell_h, dy + (len(cap) * self._line_pitch if c.caption else 0.0))
                    cells.append((text_x, w, align, cap))
                    continue
                images.append(None)
                text_dy.append(0.0)
                lines = _wrap_spans(to_spans(c, base_style), w, measure, word=True)
                cell_h = max(cell_h, len(lines) * self._line_pitch)
                cells.append((text_x, w, align, lines))
            height = cell_h + 2 * cell_pad_v
            return _Row(
                qind, [], height, quote=qd,
                table=_TableRow(cells, edges, pad_v=cell_pad_v, bg=band_bg, header=header,
                                images=images if any(images) else None,
                                text_dy=text_dy if any(text_dy) else None),
            )

        # The header always takes a distinct fill. Body rows: a vector backend
        # rules a cheap hairline between them; a grid backend zebra-stripes them
        # (a rule would cost a whole extra text row there).
        #
        # Both bands lift off the surface the table actually sits on (the view's
        # own bg — e.g. a popup's gray), not a fixed theme role. control_bg /
        # hover_bg are calibrated against the dark content pane, so over a lighter
        # dialog the header read as a disconnected bar and the zebra washed out;
        # lifting from self.style.bg keeps a consistent step on any surface and
        # picks the right polarity for a light theme. The stripe is a hair
        # stronger than a bare hover so the body-row boundary still reads on TUI,
        # where zebra alternation is the only separator between body rows.
        surface = self.style.bg or theme.surface_bg("content") or (30, 30, 38)
        header_bg = lift(surface, 0.12)
        stripe_bg = lift(surface, 0.08)
        rows: list[_Row] = [
            hline("top"),
            band_row(header_cells, replace(hdr, bg=header_bg), header_bg, header=True),
            hline("mid"),
        ]
        for i, r in enumerate(body_cells):
            if i > 0 and vector:
                rows.append(hline("mid"))
            band = None if vector else (stripe_bg if i % 2 == 1 else None)
            rows.append(band_row(r, replace(base, bg=band), band))
        rows.append(hline("bottom"))
        return rows

    # --- drawing --------------------------------------------------------------

    def draw(self, ctx: DrawContext) -> None:
        self._panel = ctx.panel
        self._link_hits = []
        # Keep the style-aware measurement so a later mouse event can hit-test a
        # pointer to a glyph and the selection highlight can place itself.
        self._measure = ctx.measure_text
        self._epoch = ctx.measure_epoch
        theme = ctx.theme or DEFAULT_THEME
        # Use the exact (fractional) width on pixel backends so proportional text
        # wraps to the real pane edge, not a column-snapped one.
        full_w, view_h = ctx.size_units
        self._view_h = view_h
        _, above, bar_r, below = ctx.bleed
        # The bar stands in the margin on the right, if there is one: the text
        # gives up only what of it is left over the text.
        bar_over = max(0.0, 1.0 - bar_r)

        # A remote image that settled since the last layout: rebuild now — this
        # catches backends whose downloads land between natural repaints without
        # the tick/dispatch hooks below ever firing.
        if self._remote_dirty:
            self._remote_invalidate()

        # Whether the bar shows depends on the content height, which depends on
        # the wrap width, which depends on whether the bar shows. Lay out at the
        # full width only until the content overflows, then (only if it does)
        # lay out one base unit narrower to make room for the bar.
        lc = ctx.layout_context()
        last_theme, last_style = self._styled_with
        if (last_theme is not theme and last_theme != theme) or last_style != self.style:
            if last_theme is not None:
                self._restyle()
            self._styled_with = (theme, self.style)
        self._layout_lc, self._layout_theme = lc, theme
        self._drawn = True
        # A draw at another width than the last one is a resize in progress,
        # which draws a new width every frame: lay out only what shows, and
        # leave the rest of the document to the ticks once the width holds.
        resizing = self._drawn_w is not None and full_w != self._drawn_w
        self._drawn_w = full_w
        if resizing and self._drawn_bar and self._estimated_content_h() > 1.5 * view_h:
            # Far longer than the view: the bar stays, so the probe at the
            # full width (only there to learn that) is spared.
            show_bar = True
        else:
            self._layout(full_w, lc, theme, max_h=view_h)
            show_bar = self._row_tops[-1] > view_h
        self._drawn_bar = show_bar
        if show_bar:
            # A long document is laid out a slice per frame: this frame lays out
            # what is on screen (and a little more, until the slice runs out),
            # the ticks below the rest. An open search or link focus works on
            # every row, so it finishes the layout here instead.
            sliced = not self._search_pattern and self._link_focus < 0 and not self._pin_end
            slice_s = 0.0 if resizing else _LAYOUT_SLICE
            deadline = time.perf_counter() + slice_s if sliced else None
            done = self._layout(full_w - bar_over, lc, theme, deadline=deadline,
                                min_h=self.offset + view_h)
            if not done and not self._layout_ticking:
                panel = ctx.panel
                self._layout_ticking = bool(
                    panel is not None and panel.request_animation_ticks(self._layout_tick))
                if not self._layout_ticking:
                    # A still backend renders only on demand: finish now.
                    self._layout(full_w - bar_over, lc, theme)
        rows = self._rows or []
        content_h = self._row_tops[-1]
        if self._pin_end and self._layout_done:
            self.offset = max(0.0, content_h - view_h)
            self._pin_end = False
        self._clamp(content_h)

        # Downloads in flight on a backend without main-thread dispatch: ride
        # the animation tick to notice them settling (curses / web). Desktop
        # backends skip this — the fetch worker dispatches the rebuild directly.
        if (self._remote_pending and not self._remote_ticking
                and ctx.panel is not None
                and not ctx.panel.dispatches_to_main_thread):
            self._remote_ticking = ctx.panel.request_animation_ticks(self._remote_tick)

        # Reconcile the search match set with this (possibly re-wrapped) layout,
        # then note which row is the current match so it highlights firmer.
        self._sync_search()
        current_match = (self._search_rows[self._search_pos]
                         if 0 <= self._search_pos < len(self._search_rows) else -1)
        focus_parts = self._focused_link_parts()

        # Binary-search the cumulative tops for the first row whose bottom is
        # below the viewport top, then draw down until a row starts past the
        # bottom edge (the clip trims the partial rows at either end).
        first = max(0, bisect.bisect_right(self._row_tops, self.offset - above) - 1)
        boxes_drawn: set = set()
        self._draw_timeline(ctx, rows, view_h)
        for index in range(first, len(rows)):
            row = rows[index]
            y = self._row_tops[index] - self.offset
            if y >= view_h + below:
                break
            if row.box is not None and row.box[0] not in boxes_drawn:
                boxes_drawn.add(row.box[0])
                self._draw_box(ctx, rows, index, _box_bg(row.box, theme), theme)
            if row.dot is not None:
                self._draw_dot(ctx, row, y, theme)
            if row.image is not None:
                path, alt, w, h = row.image
                ctx.draw_image(row.x0, y, path, hints={"w": w, "h": h, "fit": "contain", "alt": alt})
                continue
            if row.images:
                for ix, path, alt, w, h, href in row.images:
                    iy = y + row.height - h
                    ctx.draw_image(ix, iy, path, hints={"w": w, "h": h, "fit": "contain", "alt": alt})
                    if href:
                        self._link_hits.append((ix, iy, ix + w, iy + h, href))
                continue
            if row.rule:
                # A full-width horizontal rule centered in the row.
                ctx.draw_hairline(row.inset, y + row.height / 2.0,
                                  self._wrap_width - row.inset - row.fill_r,
                                  style=Style(fg=theme.muted_text))
                continue
            for d in range(row.quote):
                # One vertical bar per block-quote nesting level, each in its own
                # reserved left column (centerline at that column's center).
                ctx.draw_hairline(row.inset + d * _QUOTE_INDENT + 0.5, y, row.height, vertical=True,
                                  style=Style(fg=theme.muted_text))
            if row.table is not None:
                self._draw_table_row(ctx, y, row.height, row.table, theme,
                                     index=index, focus_parts=focus_parts)
                if self.selectable:
                    # A table row draws itself and continues, so overlay its
                    # selection highlight here (the flat-row pass below is skipped).
                    self._draw_selection_row(ctx, y, index, row, theme)
                continue
            if row.code_bg is not None:
                # A continuous fill across the whole block width behind the code,
                # so consecutive rows read as one panel (not a ragged per-glyph bg).
                fx = row.fill_x if row.fill_x is not None else row.x0 - _CODE_PAD
                ctx.fill_rect(fx, y, max(0.0, self._wrap_width - row.fill_r - fx), row.height,
                              Style(bg=row.code_bg))
            x = row.x0
            for si, (text, style, href) in enumerate(row.spans):
                if not text:
                    continue
                if row.copy_block >= 0 and row.copy_block == self._copied_block:
                    text = _COPIED_LABEL
                w = ctx.measure_text(text, style)
                if (index, -1, -1, si) in focus_parts:
                    style = self._focus_link_style(ctx, x, y, w, row.height, style, theme)
                # A code row's panel is already filled across the block: the run
                # must not lay a second coat of it behind its own glyphs.
                ctx.draw_text(x, y, text, style,
                              over_fill=(row.code_bg is not None and style.bg == row.code_bg)
                              or (row.box is not None and style.bg == _box_bg(row.box, theme)))
                if href:
                    self._link_hits.append((x, y, x + w, y + row.height, href))
                x += w
            focused_copy = (index, -1, -1, -2) in focus_parts
            if row.copy_label >= 0 and (focused_copy or self._copy_shown(ctx, rows, index)):
                copied = row.copy_label == self._copied_block
                text = _COPIED_LABEL if copied else _COPY_LABEL
                style = Style(fg=theme.muted_text, bg=row.code_bg, font=self.code_font)
                w = ctx.measure_text(text, style)
                lx = row.copy_x - w
                if focused_copy:
                    style = self._focus_link_style(ctx, lx, y, w, row.height, style, theme)
                ctx.draw_text(lx, y, text, style, over_fill=True)
                self._link_hits.append((lx, y, lx + w, y + row.height,
                                        f"{_COPY_HREF}{row.copy_label}"))
            if self._search_pattern and row.spans:
                self._draw_search_row(ctx, y, row, index == current_match, theme)
            if self.selectable:
                self._draw_selection_row(ctx, y, index, row, theme)

        # A pointing hand over a link, so it reads as clickable. The pointer is
        # taken in widget-local coords (the pointer minus this widget's screen
        # origin) and tested against the visible link spans gathered above.
        # One intent; resolved per backend.
        pointer = ctx.pointer
        if pointer is not None:
            sx, sy, _sw, _sh = ctx.screen_rect
            lx, ly = pointer[0] - sx, pointer[1] - sy
            if any(x0 <= lx < x1 and y0 <= ly < y1 for x0, y0, x1, y1, _ in self._link_hits):
                ctx.set_cursor("pointer")

        if show_bar:
            # While the layout is still growing, size the thumb from the height
            # the whole document is likely to take, not what is laid out so far.
            content_h = max(content_h, self._estimated_content_h())
            ratio = view_h / content_h
            denom = content_h - view_h
            pos = self.offset / denom if denom > 0 else 0.0
            # Fractional width keeps the bar flush to the right edge at pixel
            # granularity; ctx.width is truncated to whole base units.
            ctx.draw_scrollbar(
                ctx.size_units[0] + bar_r - 1, -above, view_h + above + below,
                max(0.0, min(1.0, pos)), ratio, self.style
            )

    def _copy_shown(self, ctx: DrawContext, rows: list[_Row], index: int) -> bool:
        """Whether the Copy button of the code block starting at row ``index``
        shows: always on a grid (no hover there), just copied, or while the
        pointer is over the block on a vector backend."""
        if not ctx.vector_shapes or rows[index].copy_label == self._copied_block:
            return True
        j0 = index - 1 if index > 0 and rows[index - 1].copy_block >= 0 else index
        j1 = index
        while j1 + 1 < len(rows) and rows[j1 + 1].code_bg is not None \
                and rows[j1 + 1].copy_label < 0:
            j1 += 1
            if rows[j1].copy_block >= 0:
                break  # the band below the block
        top = self._row_tops[j0] - self.offset
        bottom = self._row_tops[j1 + 1] - self.offset
        # pointer_in also tells the panel to redraw when the pointer
        # crosses the block's edge.
        return ctx.pointer_in(0.0, top, self._wrap_width, bottom - top)

    def _timeline(self, rows: list[_Row]) -> list[tuple[int, int, float]]:
        """The lines joining the dots of bullets that follow one another:
        (row of a dot, row of the next dot, the gutter's x). A line runs only
        while what lies between is inside a bullet at that gutter (or
        deeper) or blank; a box (a user's message) or plain text breaks it."""
        held, n = self._timeline_rows
        if held is rows and n == len(rows):
            return self._timeline_cache
        out: list[tuple[int, int, float]] = []
        last: tuple[int, float] | None = None
        for i, row in enumerate(rows):
            if row.dot is not None:
                x = row.dot[1]
                if last is not None and abs(last[1] - x) < 1e-6:
                    out.append((last[0], i, x))
                last = (i, x)
                continue
            if last is None:
                continue
            blank = (row.image is None and not row.images and row.table is None and not row.rule
                     and row.code_bg is None and row.copy_block < 0
                     and not any(t.strip() for t, _st, _h in row.spans))
            if row.box is not None or (not blank and row.inset < last[1] + _DIV_INDENT - 1e-6):
                last = None
        self._timeline_rows, self._timeline_cache = (rows, len(rows)), out
        return out

    def _draw_timeline(self, ctx: DrawContext, rows: list[_Row], view_h: float) -> None:
        """The timeline lines on screen, from under one dot to over the next."""
        joins = self._timeline(rows)
        if not joins:
            return
        tops = self._row_tops
        vector = ctx.vector_shapes
        line = ctx.line_height()
        gap = 0.36 * line / 2.0 + 0.15
        for i, j, x in joins:
            if vector:
                y0 = tops[i] + min(rows[i].height, line) / 2.0 + gap
                y1 = tops[j] + min(rows[j].height, line) / 2.0 - gap
                cx = x + _DIV_INDENT / 2.0 - 0.25
            else:
                y0, y1, cx = tops[i + 1], tops[j], x + 0.5
            y0 -= self.offset
            y1 -= self.offset
            top, bottom = -ctx.bleed[1], view_h + ctx.bleed[3]   # into the margin
            if y1 <= top or y0 >= bottom or y1 <= y0:
                continue
            y0, y1 = max(top, y0), min(bottom, y1)
            ctx.draw_hairline(cx, y0, y1 - y0, vertical=True)

    def _draw_dot(self, ctx: DrawContext, row: _Row, y: float, theme: Theme) -> None:
        """A bullet's dot, centered in its gutter beside the row."""
        role, x = row.dot
        color = _DOT_COLORS.get(role)
        if color is None:
            color = theme.accent if role == "accent" else theme.muted_text
        if not ctx.vector_shapes:
            ctx.draw_text(x, y, "●", Style(fg=color))
            return
        pbw, pbh = ctx.layout_context().pixel_base
        line = min(row.height, ctx.line_height())
        dh = 0.36 * line
        dw = dh * pbh / pbw if pbw else dh
        cx = x + _DIV_INDENT / 2.0 - 0.25
        ctx.round_rect(cx - dw / 2.0, y + (line - dh) / 2.0, dw, dh, Style(bg=color),
                       radius=None, hints={"fill": True})

    def _draw_box(self, ctx: DrawContext, rows: list[_Row], index: int, bg: Color,
                  theme: Theme) -> None:
        """The panel of the box row ``index`` sits in, from its first row to
        its last (either may be off screen): rounded and outlined on a vector
        backend, a plain fill on a grid."""
        ordinal, left, right = rows[index].box
        j0 = index
        while j0 > 0 and rows[j0 - 1].box is not None and rows[j0 - 1].box[0] == ordinal:
            j0 -= 1
        j1 = index
        while j1 + 1 < len(rows) and rows[j1 + 1].box is not None \
                and rows[j1 + 1].box[0] == ordinal:
            j1 += 1
        top = self._row_tops[j0] - self.offset
        bottom = self._row_tops[j1 + 1] - self.offset
        width = max(0.0, self._wrap_width - left - right)
        if _field_box(rows[index].box) and not ctx.vector_shapes and j1 > j0:
            # A field on a grid: its first and last rows are its bands, half
            # in the panel - the lower half of the top row, the upper half of
            # the bottom one - and the rows between filled.
            page = self.style.bg if self.style is not None else None
            cells = int(round(width))
            ctx.draw_text(left, top, "▄" * cells, Style(fg=bg, bg=page), ink=False)
            ctx.draw_text(left, bottom - rows[j1].height, "▀" * cells,
                          Style(fg=bg, bg=page), ink=False)
            inner_top = top + rows[j0].height
            inner_bottom = bottom - rows[j1].height
            if inner_bottom > inner_top:
                ctx.fill_rect(left, inner_top, width, inner_bottom - inner_top, Style(bg=bg))
            return
        style = Style(bg=bg, fg=theme.control_border if ctx.vector_shapes else None)
        ctx.round_rect(left, top, width, bottom - top,
                       style, radius=_FIELD_RADIUS if _field_box(rows[index].box) else 8.0,
                       hints={"fill": True})

    def _draw_table_row(
        self, ctx: DrawContext, y: float, height: float, tr: _TableRow, theme: Theme,
        *, index: int = -1, focus_parts: frozenset = frozenset(),
    ) -> None:
        """Draw one table row. A horizontal-border row is a single rule across the
        table width; a text row draws each cell's wrapped lines aligned within its
        column, then a vertical bar at every column edge."""
        stroke = Style(fg=theme.muted_text)
        if tr.hline:
            cy = y + height / 2.0
            if ctx.vector_shapes:
                # One stroke spanning the column-bar centerlines; the (also-stroked)
                # bars of the neighboring text rows cross it, so the frame connects
                # with no junction glyphs of its own.
                x0 = tr.edges[0] + _TABLE_BORDER / 2.0
                x1 = tr.edges[-1] + _TABLE_BORDER / 2.0
                ctx.draw_hairline(x0, cy, x1 - x0, style=stroke)
                return
            # Character grid: a box-drawing junction where each bar crosses this
            # rule (top → corners/tees, mid → tees/cross, bottom → corners/tees)
            # and a ── run filling the cells between them, so the ``│`` of the
            # text rows above and below join into a real frame.
            up = tr.role != "top"
            down = tr.role != "bottom"
            row = int(cy)
            cols = [int(e + _TABLE_BORDER / 2.0) for e in tr.edges]
            for j, col in enumerate(cols):
                # ink=False, as draw_hairline draws the column bars: auto-ink
                # lifted these to a text floor, so the rules read brighter
                # (and bolder) than the bars they join.
                glyph = _box_glyph(up, down, j > 0, j < len(cols) - 1)
                ctx.draw_text(col, row, glyph, stroke, ink=False)
                if j < len(cols) - 1:
                    gap = cols[j + 1] - col - 1
                    if gap > 0:
                        ctx.draw_text(col + 1, row, "─" * gap, stroke, ink=False)
            return
        # The row band (header fill or zebra stripe) is painted per cell up to the
        # column lines but never over them, so the lines keep the surface color and
        # the bars stay a plain stroke. A vector line is a thin stroke centered on
        # the edge, so the fill runs to that centerline (no gap); a grid line is a
        # whole column, so the fill stops one column short of it.
        if tr.bg is not None:
            inset = _TABLE_BORDER / 2.0 if ctx.vector_shapes else _TABLE_BORDER
            end = _TABLE_BORDER / 2.0 if ctx.vector_shapes else 0.0
            for j in range(len(tr.edges) - 1):
                x0 = tr.edges[j] + inset
                ctx.fill_rect(x0, y, tr.edges[j + 1] + end - x0, height, Style(bg=tr.bg))
        if tr.images:
            for (text_x, w, align, _lines), img in zip(tr.cells, tr.images):
                if img is None:
                    continue
                path, alt, iw, ih = img
                if align == "right":
                    ox = max(0.0, w - iw)
                elif align == "center":
                    ox = max(0.0, (w - iw) / 2.0)
                else:
                    ox = 0.0
                ctx.draw_image(text_x + ox, y + tr.pad_v, path,
                               hints={"w": iw, "h": ih, "fit": "contain", "alt": alt})
        for ci, (text_x, w, align, lines) in enumerate(tr.cells):
            for li, line in enumerate(lines):
                lw = sum(ctx.measure_text(t, st) for t, st, _ in line if t)
                if align == "right":
                    ox = w - lw
                elif align == "center":
                    ox = max(0.0, (w - lw) / 2.0)
                else:
                    ox = 0.0
                x = text_x + ox
                dy = tr.text_dy[ci] if tr.text_dy else 0.0
                ly = y + tr.pad_v + dy + li * self._line_pitch
                for si, (text, style, href) in enumerate(line):
                    if not text:
                        continue
                    tw = ctx.measure_text(text, style)
                    if (index, ci, li, si) in focus_parts:
                        style = self._focus_link_style(
                            ctx, x, ly, tw, self._line_pitch, style, theme)
                    # Likewise a banded table row, filled cell-wide above.
                    ctx.draw_text(x, ly, text, style,
                                  over_fill=tr.bg is not None and style.bg == tr.bg)
                    if href:
                        self._link_hits.append((x, ly, x + tw, ly + self._line_pitch, href))
                    x += tw
        for e in tr.edges:
            ctx.draw_hairline(e + _TABLE_BORDER / 2.0, y, height, vertical=True, style=stroke)

    def _draw_search_row(
        self, ctx: DrawContext, y: float, row: _Row, current: bool, theme: Theme
    ) -> None:
        """Overlay incremental-search highlights on one visible text row: every
        occurrence of the pattern in the row's concatenated text is redrawn with a
        highlight background (firmer for the current match), preserving each
        glyph's own color/font/attrs so a styled run — inline code, a link —
        stays recognisable under the tint. A match spanning a style boundary is
        drawn in its constituent runs.

        The row was already drawn by :meth:`draw`; this second pass over the same
        x layout (spans measured left to right from ``row.x0``) repaints only the
        matched substrings. The tint is a ``fill_rect`` spanning the row's own
        ``height`` first, then the glyphs are redrawn over it: ``draw_text``'s own
        background fills exactly one body cell, which clips a sized heading row
        (taller than a cell) to the top of its glyphs — the fill covers the whole
        row height instead. The glyphs keep their own color/font/attrs (only the
        background is the tint) so a styled run — inline code, a link — stays
        recognisable under it."""
        plain = self._row_plain(row)
        low = plain.lower()
        pat = self._search_pattern.lower()
        # Literal occurrences, then the host matcher's extra spans (overlaps
        # just repaint the same glyphs with the same tint).
        hits: list[tuple[int, int]] = []
        idx = low.find(pat)
        while idx >= 0:
            hits.append((idx, idx + len(pat)))
            idx = low.find(pat, idx + len(pat))
        if self.search_matcher is not None:
            extra = self.search_matcher(self._search_pattern, plain)
            if extra:
                hits.extend(extra)
        if not hits:
            return
        surface = self.style.bg or theme.surface_bg("content")
        hl = _search_bg(surface, current, ctx.surface_opacity < 1.0)
        # Per-span offsets: (char_start, text, style, x_start), so a match at any
        # character offset maps to an x position even across span boundaries.
        segs: list[tuple[int, str, Style, float]] = []
        x = row.x0
        pos = 0
        for text, style, _ in row.spans:
            segs.append((pos, text, style, x))
            x += ctx.measure_text(text, style)
            pos += len(text)
        for start, end in hits:
            for c0, text, style, sx in segs:
                s = max(start, c0)
                e = min(end, c0 + len(text))
                if e <= s:
                    continue
                seg = text[s - c0 : e - c0]
                hx = sx + ctx.measure_text(text[: s - c0], style)
                # Paint the tint across the row's full height, then redraw the
                # glyphs over it (a grid backend, which can't composite a
                # transparent glyph over the fill, keeps the tint via bg=hl too).
                ctx.fill_mark(hx, y, ctx.measure_text(seg, style), row.height, hl)
                ctx.draw_text(hx, y, seg, replace(style, bg=hl))

    # --- selection ------------------------------------------------------------
    #
    # Read-only selection over the laid-out ``_rows`` as ``(row, cell, line,
    # glyph)`` positions. It parallels ``SelectableText`` (used by the static
    # Label/TextBlock) but is implemented here because this view scrolls
    # (``self.offset``), stacks rows at variable heights (``_row_tops``), and
    # draws each row from styled spans — so both the hit-test and the highlight
    # measure each glyph in *its own* Style, and the same per-span walk feeds the
    # rich (HTML) copy. A prose / code / heading row is a flat glyph run
    # (``cell = line = 0``); a **table** row is 2-D — cells side by side, each
    # wrapped into lines — so the position addresses a cell, a line within it, and
    # a glyph, and the 4-tuple sorts in reading order (row, cell-major, line,
    # glyph). Only wired when ``selectable`` (a host file viewer opts in).

    def _row_glyphs(self, index: int) -> list[str]:
        """The displayed glyphs of a *flat* row ``index`` (its spans' text
        concatenated, split into glyph runs). A table / image / rule / blank row
        has no spans, so this is empty; a table's own text lives per cell/line and
        is walked by :meth:`_table_lines` instead."""
        rows = self._rows or []
        if not 0 <= index < len(rows):
            return []
        return glyph_runs(self._row_plain(rows[index]))

    def _table_lines(
        self, row: _Row
    ) -> list[tuple[int, int, _Line, list[str], float, float]]:
        """A table text row's cell lines as ``(cell, line, spans, glyphs, x_start,
        y_off)`` in cell-major, line order — the order a ``(cell, line, glyph)``
        sub-position sorts by. ``x_start`` is the absolute x the line's text draws
        at (its alignment offset baked in, mirroring :meth:`_draw_table_row`) and
        ``y_off`` its y from the row top; empty for an ``hline`` / non-table row."""
        tr = row.table
        out: list[tuple[int, int, _Line, list[str], float, float]] = []
        if tr is None or tr.hline:
            return out
        for cell_idx, (text_x, w, align, lines) in enumerate(tr.cells):
            for line_idx, spans in enumerate(lines):
                glyphs = glyph_runs("".join(t for t, _, _ in spans))
                lw = sum(self._measure(t, st) for t, st, _ in spans if t)
                if align == "right":
                    ox = w - lw
                elif align == "center":
                    ox = max(0.0, (w - lw) / 2.0)
                else:
                    ox = 0.0
                dy = tr.text_dy[cell_idx] if tr.text_dy else 0.0
                out.append((cell_idx, line_idx, spans, glyphs, text_x + ox,
                            tr.pad_v + dy + line_idx * self._line_pitch))
        return out

    def _glyph_in_line(self, spans: list[Span], x: float, x_start: float) -> int:
        """Glyph index within a line of ``spans`` drawn from absolute x
        ``x_start``, at absolute x ``x``. Walks spans by measured width, then
        measures the growing glyph prefix within the hit span so a proportional
        font hit-tests by real rendered width (kerning honored). ``x`` left of the
        line lands on glyph 0; past the end returns the glyph count."""
        sx = x_start
        gi = 0
        for text, style, _href in spans:
            gl = glyph_runs(text)
            w = self._measure(text, style) if text else 0.0
            if x < sx + w:
                local = x - sx
                j = 0
                while j < len(gl) and self._measure("".join(gl[: j + 1]), style) <= local:
                    j += 1
                return gi + j
            sx += w
            gi += len(gl)
        return gi

    def _pos_at(self, x: float, y: float) -> tuple[int, int, int, int]:
        """Widget-local ``(x, y)`` (base units) to a ``(row, cell, line, glyph)``
        selection position, resolving the row through the scroll offset and the
        cumulative-tops index the draw uses. A flat row lands at ``cell = line =
        0``; a table row resolves the cell (by column edge), the wrapped line (by
        y), and the glyph within it."""
        rows = self._rows or []
        if not rows:
            return (0, 0, 0, 0)
        x = max(0.0, x)
        doc_y = max(0.0, y) + self.offset
        index = max(0, bisect.bisect_right(self._row_tops, doc_y) - 1)
        index = min(index, len(rows) - 1)
        row = rows[index]
        if row.table is not None:
            if row.table.hline:
                return (index, 0, 0, 0)
            return (index,) + self._table_pos_at(row, x, doc_y - self._row_tops[index])
        return (index, 0, 0, self._glyph_in_line(row.spans, x, row.x0))

    def _table_pos_at(self, row: _Row, x: float, ry: float) -> tuple[int, int, int]:
        """Resolve ``(cell, line, glyph)`` within a table text row at absolute x
        ``x`` and row-local y ``ry``: the cell by which column-edge band ``x``
        falls in, the wrapped line by ``ry``, the glyph within that line."""
        tr = row.table
        lines = self._table_lines(row)
        if not lines or tr is None:
            return (0, 0, 0)
        edges = tr.edges
        cell = max(0, len(edges) - 2)
        for j in range(len(edges) - 1):
            if x < edges[j + 1]:
                cell = j
                break
        cell_lines = [u for u in lines if u[0] == cell]
        if not cell_lines:
            return (cell, 0, 0)
        li = int((ry - tr.pad_v) / self._line_pitch) if self._line_pitch else 0
        li = max(0, min(li, len(cell_lines) - 1))
        _c, line_idx, spans, _glyphs, x_start, _yoff = cell_lines[li]
        return (cell, line_idx, self._glyph_in_line(spans, x, x_start))

    def _selection_range(
        self,
    ) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
        a, b = self._sel_anchor, self._sel_cursor
        if a is None or b is None or a == b:
            return None
        return (a, b) if a <= b else (b, a)

    def _row_end_sub(self, index: int) -> tuple[int, int, int]:
        """The past-the-end sub-position ``(cell, line, glyph)`` of row ``index`` —
        the last table cell line's end, or a flat row's glyph count."""
        rows = self._rows or []
        if not 0 <= index < len(rows):
            return (0, 0, 0)
        row = rows[index]
        if row.table is not None and not row.table.hline:
            lines = self._table_lines(row)
            if lines:
                cell, line, _spans, glyphs, *_ = lines[-1]
                return (cell, line, len(glyphs))
            return (0, 0, 0)
        return (0, 0, len(self._row_glyphs(index)))

    def _row_local_range(
        self, index: int, sel: tuple[tuple[int, int, int, int], tuple[int, int, int, int]]
    ) -> tuple[tuple[int, int, int], tuple[int, int, int]] | None:
        """The selected sub-range ``(lo, hi)`` (each ``(cell, line, glyph)``) within
        row ``index`` for sorted ``sel``, or None when the row holds no non-empty
        selection: the row's own start/end except at the two boundary rows, which
        clip to the caret positions."""
        (r0, c0, l0, g0), (r1, c1, l1, g1) = sel
        if not r0 <= index <= r1:
            return None
        lo = (c0, l0, g0) if index == r0 else (0, 0, 0)
        hi = (c1, l1, g1) if index == r1 else self._row_end_sub(index)
        return (lo, hi) if lo < hi else None

    def _draw_line_range(
        self, ctx: DrawContext, ly: float, height: float, spans: list[Span],
        x_start: float, gstart: int, gend: int, sel_bg: Color,
    ) -> None:
        """Fill+redraw the selected glyph range ``[gstart, gend)`` of one line of
        ``spans`` (drawn from ``x_start``) under ``sel_bg``, keeping each glyph's
        own color/font/attrs over the tint."""
        sx = x_start
        gi = 0
        for text, style, _href in spans:
            gl = glyph_runs(text)
            n = len(gl)
            s = max(gstart, gi)
            e = min(gend, gi + n)
            if e > s:
                hx = sx + self._measure("".join(gl[: s - gi]), style)
                seg = "".join(gl[s - gi : e - gi])
                # A mark: over a scene it keeps its own opacity floor, so a
                # selection on a translucent code block is not washed out.
                ctx.fill_mark(hx, ly, self._measure(seg, style), height, sel_bg)
                ctx.draw_text(hx, ly, seg, replace(style, bg=sel_bg))
            sx += self._measure(text, style) if text else 0.0
            gi += n

    def _draw_selection_row(
        self, ctx: DrawContext, y: float, index: int, row: _Row, theme: Theme
    ) -> None:
        """Overlay the selection highlight on one visible row. A flat row fills its
        selected glyph range across the row height; a table row highlights the
        selected glyphs of each covered cell line at its own x/y."""
        sel = self._selection_range()
        if sel is None:
            return
        lr = self._row_local_range(index, sel)
        if lr is None:
            return
        lo, hi = lr
        sel_bg = theme.text_selection_bg if ctx.focused else theme.text_selection_inactive_bg
        if row.table is not None:
            for cell, line, spans, glyphs, x_start, y_off in self._table_lines(row):
                key = (cell, line)
                if key < (lo[0], lo[1]) or key > (hi[0], hi[1]):
                    continue
                gs = lo[2] if key == (lo[0], lo[1]) else 0
                ge = hi[2] if key == (hi[0], hi[1]) else len(glyphs)
                if ge > gs:
                    self._draw_line_range(ctx, y + y_off, self._line_pitch, spans, x_start, gs, ge, sel_bg)
            return
        self._draw_line_range(ctx, y, row.height, row.spans, row.x0, lo[2], hi[2], sel_bg)

    # --- selection events / copy ----------------------------------------------

    def _selection_mouse(self, event: Event) -> bool:
        """Drive selection from a raw press/drag/release (mirrors
        ``SelectableText._selection_mouse``): a press seeds the anchor and
        escalates caret -> word -> line by repeat count; a drag extends, growing
        by whole words/lines after a double/triple click. The release only clears
        the pressed latch — the trailing synthesized click is left to open a link,
        guarded by ``_sel_dragged`` in ``_handle_click``."""
        if event.type is EventType.MOUSE_UP:
            self._sel_pressed = False
            self._sel_edge_scroll.stop()
            return True
        if event.type is EventType.MOUSE_DRAG:
            if not self._sel_pressed:
                return False
            self._sel_clicks.note_drag()
            self._sel_dragged = True
            # A drag can be outside the widget (the gesture is captured by it
            # until the release), so its endpoint goes through _sel_drag_pos; a
            # press is by definition inside, and reads the pointer straight.
            self._sel_extend_to(
                self._sel_drag_pos(event.x or 0.0, self._sel_pointer_y(event))
            )
            # Held past an edge, the drag also scrolls: without it the selection
            # could never grow beyond the rows already on screen.
            self._sel_update_edge_scroll(event)
            return True
        pos = self._pos_at(event.x or 0.0, event.y or 0.0)
        # MOUSE_DOWN
        self._sel_pressed = True
        self._sel_dragged = False
        count = self._sel_clicks.press(pos)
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

    # --- drag past the edge ---------------------------------------------------

    def _sel_pointer_y(self, event: Event) -> float:
        """The drag's true vertical position in this widget's coordinates. The
        Panel pins a gesture dragged out of the window onto the nearest edge and
        hands back what it clamped away, so how far outside the pointer is
        survives the routing (see ``Event.hints``)."""
        y = event.hints.get("pointer_y")
        return float(y if y is not None else (event.y or 0.0))

    def _sel_drag_pos(self, x: float, y: float) -> tuple[int, int, int, int]:
        """Where a drag endpoint lands, with the pointer first pulled back into
        the viewport: a drag past the edge selects *to* the edge row and lets the
        auto-scroll bring further rows into view, rather than silently selecting
        ahead of what the user can see.

        Past an edge the row's *whole* text comes along — the end of the bottom
        row, the start of the top one — because a pointer below a row is past it
        in reading order, whatever column it sits over."""
        if 0.0 <= y <= self._view_h:
            return self._pos_at(x, y)
        if not self._rows:
            return (0, 0, 0, 0)
        if y < 0.0:
            return (self._pos_at(x, 0.0)[0], 0, 0, 0)
        row = self._pos_at(x, max(0.0, self._view_h - _EDGE_INSET))[0]
        return (row,) + self._row_end_sub(row)

    def _sel_update_edge_scroll(self, event: Event) -> None:
        """Arm, re-aim or stop the auto-scroll from where this drag now sits."""
        y = self._sel_pointer_y(event)
        if y < 0.0:
            direction, overshoot = -1, -y
        elif y > self._view_h:
            direction, overshoot = 1, y - self._view_h
        else:
            direction, overshoot = 0, 0.0
        self._sel_drag_x = event.x or 0.0
        self._sel_edge_dir = direction
        self._sel_edge_scroll.update(self._panel, direction, overshoot)

    def _sel_edge_step(self, rows: float) -> bool:
        """One auto-scroll step of ``rows`` text rows (fractional, signed), taking
        the selection's moving end with it so the newly revealed rows join the
        selection. False once the document is against that end and the view no
        longer moves, which retires the timer."""
        before = self.offset
        self.scroll_by(rows * self._line_pitch)
        if self.offset == before:
            return False
        # One unit outside on the side the drag left by, so the endpoint lands on
        # the whole edge row the same way the drag events themselves do.
        edge_y = -1.0 if self._sel_edge_dir < 0 else self._view_h + 1.0
        self._sel_extend_to(self._sel_drag_pos(self._sel_drag_x, edge_y))
        return True

    def _sel_extend_to(self, pos: tuple[int, int, int, int]) -> None:
        if self._sel_anchor is None:
            self._sel_anchor = pos
        if self._sel_base is None:
            self._sel_cursor = pos
            return
        b0, b1 = self._sel_base
        p0, p1 = self._word_span(pos) if self._sel_granularity == 2 else self._line_span(pos)
        self._sel_anchor = min(b0, p0)
        self._sel_cursor = max(b1, p1)

    def _sub_glyphs(self, pos: tuple[int, int, int, int]) -> list[str]:
        """The glyph list of the display line ``pos`` addresses — a flat row's
        glyphs, or the specific table cell line's glyphs."""
        row_i, cell, line, _g = pos
        rows = self._rows or []
        if not 0 <= row_i < len(rows):
            return []
        row = rows[row_i]
        if row.table is not None and not row.table.hline:
            for c, ln, _spans, glyphs, *_ in self._table_lines(row):
                if (c, ln) == (cell, line):
                    return glyphs
            return []
        return self._row_glyphs(row_i)

    def _word_span(
        self, pos: tuple[int, int, int, int]
    ) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
        row_i, cell, line, g = pos
        start, end = word_bounds(self._sub_glyphs(pos), g)
        return (row_i, cell, line, start), (row_i, cell, line, end)

    def _line_span(
        self, pos: tuple[int, int, int, int]
    ) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
        row_i, cell, line, _g = pos
        return (row_i, cell, line, 0), (row_i, cell, line, len(self._sub_glyphs(pos)))

    def _select_all(self) -> None:
        self._extend_layout()
        rows = self._rows or []
        if not rows:
            return
        last = len(rows) - 1
        cell, line, glyph = self._row_end_sub(last)
        self._sel_anchor = (0, 0, 0, 0)
        self._sel_cursor = (last, cell, line, glyph)
        self._sel_base = None
        self._sel_granularity = 1

    def clear_selection(self) -> None:
        """Drop any selection (e.g. when the source changes)."""
        self._sel_anchor = None
        self._sel_cursor = None
        self._sel_base = None
        self._sel_dragged = False

    def selection_text(self) -> str:
        """The selected text as plain lines joined by newlines (empty when nothing
        is selected). A wrapped paragraph or code line copies as the one line it
        is, however many rows it shows as; a table row copies its selected cells
        tab-separated (a border adds no line)."""
        sel = self._selection_range()
        if sel is None:
            return ""
        rows = self._rows or []
        r0, r1 = sel[0][0], sel[1][0]
        parts: list[str] = []
        for r in range(r0, r1 + 1):
            if not 0 <= r < len(rows):
                continue
            row = rows[r]
            if row.copy_block >= 0:
                continue  # a Copy button is chrome, not document text
            lr = self._row_local_range(r, sel)
            if row.joint is not None and parts:
                text = "".join(self._row_glyphs(r)[lr[0][2]:lr[1][2]]) if lr else ""
                parts[-1] += row.joint + text
            elif row.table is not None:
                if row.table.hline:
                    continue
                parts.append(self._table_row_text(row, lr) if lr else "")
            elif lr is None:
                parts.append("")  # a blank / empty prose row keeps its line break
            else:
                parts.append("".join(self._row_glyphs(r)[lr[0][2]:lr[1][2]]))
        return "\n".join(parts)

    def _table_row_text(
        self, row: _Row, lr: tuple[tuple[int, int, int], tuple[int, int, int]]
    ) -> str:
        """A table text row's selected cells as tab-separated plain text (each
        cell's wrapped lines rejoined, a hard break in it as a space), so a paste
        lands in spreadsheet columns. Every cell across the selected span is
        emitted — an empty one as an empty column — so the tabs keep the columns
        aligned."""
        lo, hi = lr
        per_cell: dict[int, list[str]] = {c: [] for c in range(lo[0], hi[0] + 1)}
        for cell, line, spans, glyphs, *_ in self._table_lines(row):
            key = (cell, line)
            if key < (lo[0], lo[1]) or key > (hi[0], hi[1]):
                continue
            gs = lo[2] if key == (lo[0], lo[1]) else 0
            ge = hi[2] if key == (hi[0], hi[1]) else len(glyphs)
            if ge > gs:
                got = per_cell.setdefault(cell, [])
                if got:
                    got.append(" " if spans.joint is None else spans.joint)
                got.append("".join(glyphs[gs:ge]))
        return "\t".join("".join(per_cell[c]) for c in range(lo[0], hi[0] + 1))

    def selection_html(self) -> str:
        """The selected text as an HTML fragment carrying the shown formatting —
        ``<strong>`` / ``<em>`` / ``<s>`` / ``<u>`` from a run's attributes, a
        monospace run as ``<code>``, a link as ``<a href>``, a heading row wrapped
        in ``<h1>``..``<h6>``, and a table as a real ``<table>`` (``<th>`` header /
        ``<td>`` body cells) — so a rich editor pastes it formatted. Empty when
        nothing is selected."""
        sel = self._selection_range()
        if sel is None:
            return ""
        rows = self._rows or []
        r0, r1 = sel[0][0], sel[1][0]
        out: list[str] = []
        r = r0
        while r <= r1:
            if not 0 <= r < len(rows):
                r += 1
                continue
            row = rows[r]
            if row.table is not None:
                # Gather the contiguous run of table rows into one <table>.
                end = r
                while end + 1 <= r1 and end + 1 < len(rows) and rows[end + 1].table is not None:
                    end += 1
                out.append(self._table_html(r, end, sel))
                r = end + 1
                continue
            if row.copy_block >= 0:
                r += 1
                continue
            # The row and the ones it wrapped onto are one line of HTML.
            frag = ""
            first = r
            while True:
                lr = self._row_local_range(r, sel)
                if r > first:
                    frag += rows[r].joint
                if lr:
                    frag += self._spans_html(rows[r].spans, lr[0][2], lr[1][2],
                                             heading=bool(row.heading))
                r += 1
                if r > r1 or r >= len(rows) or rows[r].joint is None:
                    break
            if row.heading and frag:
                frag = f"<h{row.heading}>{frag}</h{row.heading}>"
            out.append(frag)
        return "<html><body>" + "<br>\n".join(out) + "</body></html>"

    def _table_html(
        self, r0: int, r1: int,
        sel: tuple[tuple[int, int, int, int], tuple[int, int, int, int]],
    ) -> str:
        """Render the selected cells of the contiguous table rows ``[r0, r1]`` as an
        HTML ``<table>`` (its header row's cells as ``<th>``, body as ``<td>``)."""
        rows = self._rows or []
        trs: list[str] = []
        for r in range(r0, r1 + 1):
            row = rows[r]
            tr = row.table
            if tr is None or tr.hline:
                continue
            lr = self._row_local_range(r, sel)
            if lr is None:
                continue
            cells = self._table_cells_html(row, lr, tr.header)
            if cells:
                trs.append("<tr>" + "".join(cells) + "</tr>")
        return "<table>" + "".join(trs) + "</table>" if trs else ""

    def _table_cells_html(
        self, row: _Row, lr: tuple[tuple[int, int, int], tuple[int, int, int]], header: bool
    ) -> list[str]:
        """The selected cells of one table row as ``<th>`` / ``<td>`` HTML, one per
        covered cell (its lines rejoined as in :meth:`_table_row_text`)."""
        lo, hi = lr
        tag = "th" if header else "td"
        per_cell: dict[int, list[str]] = {c: [] for c in range(lo[0], hi[0] + 1)}
        for cell, line, spans, glyphs, *_ in self._table_lines(row):
            key = (cell, line)
            if key < (lo[0], lo[1]) or key > (hi[0], hi[1]):
                continue
            gs = lo[2] if key == (lo[0], lo[1]) else 0
            ge = hi[2] if key == (hi[0], hi[1]) else len(glyphs)
            if ge > gs:
                # A header cell is bold by layout; <th> already conveys that, so
                # drop the per-run BOLD (the ``heading`` flag) to avoid <th><strong>.
                got = per_cell.setdefault(cell, [])
                if got:
                    got.append(" " if spans.joint is None else spans.joint)
                got.append(self._spans_html(spans, gs, ge, heading=header))
        # Every cell across the span emits a <td>/<th> (an empty one included), so
        # the row keeps its column count when a cell has no text.
        return [f"<{tag}>{''.join(per_cell[c])}</{tag}>" for c in range(lo[0], hi[0] + 1)]

    def _spans_html(self, spans: list[Span], gstart: int, gend: int, heading: bool = False) -> str:
        """HTML for the selected glyph range ``[gstart, gend)`` of one line of
        ``spans``, one fragment per (clipped) span styled from its Style. In a
        heading the per-run BOLD (added for weight) is dropped — the ``<h1>``..
        ``<h6>`` wrapper already carries it."""
        out: list[str] = []
        gi = 0
        for text, style, href in spans:
            gl = glyph_runs(text)
            n = len(gl)
            s = max(gstart, gi)
            e = min(gend, gi + n)
            if e > s:
                st = replace(style, attr=style.attr & ~TextAttribute.BOLD) if heading else style
                out.append(self._style_html("".join(gl[s - gi : e - gi]), st, href))
            gi += n
        return "".join(out)

    @staticmethod
    def _style_html(text: str, style: Style, href: str | None) -> str:
        """Wrap ``text`` in the semantic tags its Style implies. Order is
        innermost-first so nested emphasis composes; an in-document ``#anchor``
        link is emitted as plain text (its target is meaningless once pasted)."""
        inner = _html_escape(text)
        attr = style.attr
        if style.font is not None and style.font.monospace:
            inner = f"<code>{inner}</code>"
        if attr & TextAttribute.BOLD:
            inner = f"<strong>{inner}</strong>"
        if attr & TextAttribute.ITALIC:
            inner = f"<em>{inner}</em>"
        if attr & TextAttribute.STRIKETHROUGH:
            inner = f"<s>{inner}</s>"
        link = href is not None and not href.startswith("#")
        # A link already reads as a link via <a>; only add <u> to non-link underlines.
        if attr & TextAttribute.UNDERLINE and not link:
            inner = f"<u>{inner}</u>"
        if link:
            inner = f'<a href="{_html_escape(href, quote=True)}">{inner}</a>'
        return inner

    def _copy_selection(self) -> bool:
        """Put the selection on the clipboard as plain text plus HTML (rich
        editors keep the formatting; a plain target gets the text). No-op with
        nothing selected or before the first draw wires the panel."""
        text = self.selection_text()
        if not text or self._panel is None:
            return False
        self._panel.set_clipboard_rich(text, html=self.selection_html())
        return True

    # --- scrolling ------------------------------------------------------------

    def _content_h(self) -> float:
        return self._row_tops[-1]

    def _clamp(self, content_h: float) -> None:
        self.offset = max(0.0, min(self.offset, max(0.0, content_h - self._view_h)))

    def scroll_by(self, amount: float) -> None:
        self.offset += amount
        # Scrolling ahead of a layout still in progress lays out just far
        # enough to show the rows scrolled to.
        self._extend_layout(self.offset + self._view_h)
        self._clamp(self._content_h())

    # --- sliced layout --------------------------------------------------------

    def _layout_tick(self) -> bool:
        """Per-frame tick while a long document is still being laid out: repaint,
        and the draw lays out the next slice. Stops once the layout is whole or
        the view is no longer drawn (a later draw re-registers)."""
        if self._layout_done or self._panel is None or not self._drawn:
            self._layout_ticking = False
            return False
        self._drawn = False
        self._panel.render()
        return True

    def _extend_layout(self, min_h: float = float("inf")) -> None:
        """Continue a layout still in progress, outside a draw, until at least
        ``min_h`` is laid out or the document ends (the default: all of it). For
        what needs rows not yet laid out — every row for a search, select-all, a
        heading jump, End; the next screenful for a scroll."""
        if self._layout_done or self._layout_lc is None or self._layout_theme is None:
            return
        if self._row_tops[-1] >= min_h:
            return
        self._layout(self._wrap_width, self._layout_lc, self._layout_theme,
                     deadline=0.0, min_h=min_h)

    def _estimated_content_h(self) -> float:
        """The whole document's height at the current width: exact once laid
        out, else what is laid out so far scaled by the share of the source it
        covers."""
        laid = self._row_tops[-1]
        job = self._layout_jobs.get(self._wrap_width)
        if self._layout_done or job is None or job.next_sem <= 0:
            return laid
        return laid * len(self._sems) / job.next_sem

    # --- incremental search ---------------------------------------------------
    #
    # A host viewer (XeFM's modal file viewer) drives these from its shared search
    # bar so the rendered Markdown view gets the same incremental-search UX as the
    # raw text view. Match finding, scroll-to-match and highlighting all need the
    # widget's own (proportional, wrapped) layout, so they live here rather than
    # in the host.

    @staticmethod
    def _row_plain(row: _Row) -> str:
        """A text row's concatenated plain text (empty for image / rule / table /
        blank rows, which carry no spans, so those never match). A code block's
        Copy button is chrome, not text, and reads as empty too."""
        if row.copy_block >= 0:
            return ""
        return "".join(t for t, _, _ in row.spans)

    def _recompute_search_rows(self) -> None:
        """Rebuild the navigable match set (display rows whose plain text contains
        the pattern, case-insensitive — or that the host's ``search_matcher``
        hits) from the current layout."""
        rows = self._rows or []
        pat = self._search_pattern.lower()
        matcher = self.search_matcher

        def hit(row: _Row) -> bool:
            text = self._row_plain(row)
            if pat in text.lower():
                return True
            return bool(matcher(self._search_pattern, text)) if matcher else False

        self._search_rows = [i for i, r in enumerate(rows) if hit(r)] if pat else []
        self._search_token = (self._search_pattern, self._wrap_width)

    def _sync_search(self) -> None:
        """Keep the match set consistent with the layout that draw is about to
        render: after a resize re-wraps the document (a new wrap width), the row
        indices shift, so rebuild the set and re-clamp the current match."""
        if not self._search_pattern:
            return
        if self._search_token != (self._search_pattern, self._wrap_width):
            self._recompute_search_rows()
            if self._search_rows:
                self._search_pos = max(0, min(self._search_pos, len(self._search_rows) - 1))
            else:
                self._search_pos = -1

    def _scroll_to_search_row(self, row_index: int) -> None:
        """Bring display row ``row_index`` into view: no scroll while it already
        has ~3 lines of context inside the viewport, else center it vertically
        (the shared search-jump rule, see widgets/_scroll.py)."""
        if 0 <= row_index < len(self._row_tops) - 1:
            row_top = self._row_tops[row_index]
            row_h = self._row_tops[row_index + 1] - row_top
            self.offset = search_scroll_offset(
                self.offset, self._view_h, row_top, row_h,
                margin=3 * self._line_pitch, snap=self._line_pitch)
            self._clamp(self._content_h())

    def search_begin(self) -> None:
        """Remember the current scroll as the pre-search origin (restored by
        :meth:`search_cancel`) and drop any stale highlights. Call when opening the
        search bar."""
        self._search_origin = self.offset
        self.clear_search()

    def search_set(self, pattern: str) -> int:
        """Set the case-insensitive search ``pattern`` (live, per keystroke):
        highlight every occurrence, scroll to the nearest match at/after the
        current viewport top, and return the number of matching rows. With no
        match, restore the pre-search scroll (mirrors the text viewer)."""
        self._search_pattern = pattern
        self._extend_layout()
        self._recompute_search_rows()
        if self._search_rows:
            self._search_pos = next(
                (k for k, ri in enumerate(self._search_rows)
                 if self._row_tops[ri] >= self.offset), 0)
            self._scroll_to_search_row(self._search_rows[self._search_pos])
        else:
            self._search_pos = -1
            self.offset = self._search_origin
            self._clamp(self._content_h())
        return len(self._search_rows)

    def search_navigate(self, delta: int) -> None:
        """Walk to the previous (``delta < 0``) / next (``delta > 0``) matching
        row, wrapping at the ends. A no-op with no matches."""
        if not self._search_rows:
            return
        self._search_pos = (self._search_pos + delta) % len(self._search_rows)
        self._scroll_to_search_row(self._search_rows[self._search_pos])

    def search_status(self) -> tuple[int, int]:
        """``(position, total)`` for the bar's counter: the 1-based index of the
        current match (0 when off any match) and the matching-row count."""
        n = len(self._search_rows)
        return (self._search_pos + 1 if (n and self._search_pos >= 0) else 0, n)

    def search_accept(self) -> None:
        """Enter: keep the current scroll; drop the pattern and highlights."""
        self.clear_search()

    def search_cancel(self) -> None:
        """Esc / outside click: restore the pre-search scroll and clear."""
        self.offset = self._search_origin
        self._clamp(self._content_h())
        self.clear_search()

    def clear_search(self) -> None:
        """Drop the search pattern, highlights, and match set."""
        self._search_pattern = ""
        self._search_rows = []
        self._search_pos = -1
        self._search_token = ("", -1.0)

    # --- events ---------------------------------------------------------------

    def handle_event(self, event: Event) -> bool:
        if event.type is EventType.MOUSE_SCROLL:
            amount = event.hints.get("scroll_units")
            if amount is None:
                amount = float(event.scroll)
            self.scroll_by(-amount)
            return True
        if self.selectable and event.type in (
            EventType.MOUSE_DOWN, EventType.MOUSE_UP, EventType.MOUSE_DRAG
        ):
            return self._selection_mouse(event)
        if event.type is EventType.MOUSE_CLICK:
            return self._handle_click(event)
        if event.type is EventType.KEY:
            if self.selectable and event.modifiers & {"ctrl", "cmd"}:
                if event.key == "c":
                    self._copy_selection()
                    return True
                if event.key == "a":
                    self._select_all()
                    return True
            if event.means("enter") and self.activate_focused_link():
                return True
            return self._handle_key(event.key)
        return False

    def _handle_click(self, event: Event) -> bool:
        """Follow the link under the click, if any (see :meth:`follow_link`)."""
        if event.x is None or event.y is None:
            return False
        # A click that ended a drag-select (or lands while a selection stands) is
        # part of the selection gesture, not a link activation — swallow it so the
        # drag doesn't also open whatever URL sits under the release point.
        if self.selectable and (self._sel_dragged or self._selection_range() is not None):
            self._sel_dragged = False
            return True
        for x0, y0, x1, y1, url in self._link_hits:
            if x0 <= event.x < x1 and y0 <= event.y < y1:
                self.follow_link(url)
                return True
        return False

    def follow_link(self, url: str) -> None:
        """Follow one link, however it was chosen. ``on_link`` sees it first,
        whatever its scheme; when it declines (or there is none), a ``#slug``
        link scrolls to that heading in-document and anything else goes to the
        Panel (``os_open`` backends launch the OS handler, others copy the URL)
        — no widget branch. A code block's Copy button comes through here too
        (a click or Enter on it) and is handled before ``on_link``: it is the
        view's own control, not a link the document made."""
        if url.startswith(_COPY_HREF):
            self.copy_code_block(int(url[len(_COPY_HREF):]))
            return
        if self.on_link is not None and self.on_link(url):
            return
        if url.startswith("#"):
            self._extend_layout()
            top = self._anchors.get(_slug(url[1:]))
            if top is not None:
                self.offset = top
                self._clamp(self._content_h())
        elif self._panel is not None:
            self._panel.open_url(url)

    def copy_code_block(self, index: int) -> bool:
        """Put fenced code block ``index`` (in document order) on the clipboard,
        exactly as its source wrote it, and mark its button *Copied*. False when
        there is no such block or no panel yet (before the first draw)."""
        if not 0 <= index < len(self._code_texts) or self._panel is None:
            return False
        self._panel.set_clipboard(self._code_texts[index])
        self._copied_block = index
        return True

    # --- keyboard link focus --------------------------------------------------

    def _collect_links(self) -> list[list[tuple[int, int, int, int]]]:
        """Every link in the current layout, in document order, each as the span
        positions it covers. A link is a run of consecutive spans sharing one
        href, so a link wrapped across rows (or split by an inner style change)
        is one stop, and any span without that href — a space, other text —
        ends it. Cached per layout."""
        rows = self._rows
        if rows is self._links_rows and len(rows or ()) == self._links_count:
            return self._links
        links: list[list[tuple[int, int, int, int]]] = []
        prev: str | None = None

        def visit(key: tuple[int, int, int, int], href: str | None) -> None:
            nonlocal prev
            if href is None:
                prev = None
                return
            if href == prev and links:
                links[-1].append(key)
            else:
                links.append([key])
            prev = href

        for r, row in enumerate(rows or ()):
            if row.table is not None:
                if row.table.hline:
                    continue
                for ci, (_x, _w, _a, lines) in enumerate(row.table.cells):
                    prev = None  # a cell boundary ends a link
                    for li, line in enumerate(lines):
                        for si, (text, _st, href) in enumerate(line):
                            if text:
                                visit((r, ci, li, si), href)
                prev = None
                continue
            if row.image is not None or row.images or row.rule:
                prev = None
                continue
            if row.copy_label >= 0:
                # The Copy button at the end of a code block's first row: a
                # stop of its own (si -2 marks it), before the code's text.
                prev = None
                links.append([(r, -1, -1, -2)])
            for si, (text, _st, href) in enumerate(row.spans):
                if text:
                    visit((r, -1, -1, si), href)
        self._links, self._links_rows = links, rows
        self._links_count = len(rows or ())
        if self._link_focus >= len(links):
            self._link_focus = -1
        return links

    def _focused_link_parts(self) -> frozenset:
        links = self._collect_links()
        if 0 <= self._link_focus < len(links):
            return frozenset(links[self._link_focus])
        return frozenset()

    @staticmethod
    def _focus_link_style(
        ctx: DrawContext, x: float, y: float, w: float, h: float,
        style: Style, theme: Theme,
    ) -> Style:
        """Paint the keyboard-focused link's highlight under one of its spans
        and return the style to draw the span's text in: the theme's active
        selection fill, the span's own color and font kept — a link reads as a
        link while it is the focused one."""
        bg = getattr(theme, "selection_active_bg", None)
        if bg is None:
            return replace(style, attr=style.attr | TextAttribute.REVERSE)
        ctx.fill_rect(x, y, w, h, Style(bg=bg))
        return replace(style, bg=bg)

    @property
    def focus_stop_kinds(self) -> frozenset[str]:
        """Which kinds of keyboard stops the document has: ``"link"`` for any
        link, ``"copy"`` for a code block's Copy button (``code_copy``). Read
        from the parsed document, so a host can know before the first draw —
        a dialog uses it to say what Tab reaches in its key hint."""
        kinds = set()
        if self.code_copy and self._code_texts:
            kinds.add("copy")
        for sem in self._sems:
            runs = list(sem.runs)
            if sem.table is not None:
                for cell in [*sem.table.header, *(c for row in sem.table.rows for c in row)]:
                    runs.extend(cell.caption if isinstance(cell, _CellImage) else cell)
            if any(href for _t, _r, href in runs):
                kinds.add("link")
                break
        return frozenset(kinds)

    @property
    def focused_link(self) -> str | None:
        """The href of the keyboard-focused link, or None."""
        links = self._collect_links()
        if not 0 <= self._link_focus < len(links):
            return None
        r, ci, li, si = links[self._link_focus][0]
        row = self._rows[r]
        if si == -2:
            return f"{_COPY_HREF}{row.copy_label}"
        if ci < 0:
            return row.spans[si][2]
        return row.table.cells[ci][3][li][si][2]

    def focus_advance(self, direction: int) -> bool:
        """Step keyboard focus to the next (``direction`` > 0) or previous link,
        scrolling it into view. With no link focused the step starts from the
        viewport: forwards at the first link at or below its top, backwards at
        the last one above its bottom. Stepping off either end clears the link
        focus and returns False, so the focus order moves on to the next widget
        — the same contract as :meth:`FocusContainer.focus_advance`, which is
        how the Panel's Tab traversal reaches links at all."""
        self._copied_block = -1
        self._extend_layout()
        links = self._collect_links()
        if not links:
            return False
        if self._link_focus < 0:
            tops = self._row_tops
            if direction > 0:
                visible = [i for i, link in enumerate(links)
                           if tops[link[0][0]] >= self.offset - _EDGE_INSET]
                target = visible[0] if visible else len(links)
            else:
                bottom = self.offset + self._view_h
                visible = [i for i, link in enumerate(links)
                           if tops[link[-1][0] + 1] <= bottom + _EDGE_INSET]
                target = visible[-1] if visible else -1
        else:
            target = self._link_focus + (1 if direction > 0 else -1)
        if not 0 <= target < len(links):
            self._link_focus = -1
            return False
        self._link_focus = target
        self._scroll_link_into_view(links[target])
        return True

    def clear_link_focus(self) -> None:
        """Drop the keyboard link focus (nothing highlighted, Enter inert)."""
        self._link_focus = -1

    def activate_focused_link(self) -> bool:
        """Follow the keyboard-focused link; False when none is focused."""
        url = self.focused_link
        if url is None:
            return False
        self.follow_link(url)
        return True

    def _scroll_link_into_view(self, parts: list[tuple[int, int, int, int]]) -> None:
        top = self._row_tops[parts[0][0]]
        bottom = self._row_tops[parts[-1][0] + 1]
        if top < self.offset:
            self.offset = top
        elif bottom > self.offset + self._view_h:
            self.offset = max(top, bottom - self._view_h)
        self._clamp(self._content_h())

    def _handle_key(self, key: str | None) -> bool:
        if key == "up":
            self.scroll_by(-self._line_pitch)
        elif key == "down":
            self.scroll_by(self._line_pitch)
        elif key == "pageup":
            self.scroll_by(-self._view_h)
        elif key == "pagedown":
            self.scroll_by(self._view_h)
        elif key == "home":
            self.offset = 0.0
        elif key == "end":
            self._extend_layout()
            self.offset = max(0.0, self._content_h() - self._view_h)
        else:
            return False
        return True
