"""East Asian display-width helpers and glyph-run splitting.

A base unit is one *column*. Most characters occupy one column, but East
Asian "Wide" and "Fullwidth" characters (CJK, kana, ...) occupy two, and
emoji-presentation sequences occupy two as well. Layout measurement, the
per-glyph backend renderers, and text widgets all need to agree on this so
wide glyphs don't overlap their neighbors. Keeping the rule in one place means
every layer counts the same way.

Variation selectors are the subtle case: ``"⚠" + U+FE0F`` (text symbol +
emoji-presentation selector) renders as a single two-column emoji glyph, while
the selector itself contributes no column of its own. The width of a base
character therefore depends on whether an emoji selector follows it, so
``display_width``/``truncate_to_width`` look one character ahead;
``char_width`` only gives the in-isolation default.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

_VS_EMOJI = "️"  # VS16: forces emoji (two-column) presentation of the base
_VS_TEXT = "︎"   # VS15: forces text (one-column) presentation of the base
_ZWJ = "‍"       # zero-width joiner: glues emoji into one combined glyph


def _is_variation_selector(ch: str) -> bool:
    return "︀" <= ch <= "️"


#: Characters an application has asked to count as two columns although
#: Unicode gives them one — see :func:`set_wide_chars`.
_widened: frozenset = frozenset()

#: Counts the changes :func:`set_wide_chars` made to the widened set: a width
#: measured before one may be wrong after it. ``DrawContext.measure_epoch``
#: adds it to the backend's own count of font rebuilds.
_measure_epoch = 0


def set_wide_chars(chars) -> frozenset:
    """Count each of ``chars`` as two columns wherever width is measured.

    For the East Asian *Ambiguous* symbols (``○ □ ★ ●``) that a font draws
    full-width while the terminal advances one column for them: the glyph
    then spills over the next character. Counted as two, the layout leaves the
    second column free, and the VT backend writes it blank, so the glyph has
    room without the terminal being told anything. Terminal side, the
    ambiguous width stays *narrow*; the GUI backends simply give the glyph two
    cells.

    ``chars`` is any iterable of characters (a string works). ASCII, and
    anything already zero or two columns wide, is left as it is. Returns
    the set now in force. Call it before drawing: a widget that measured text
    earlier keeps what it measured until it lays out again, unless it keys
    what it keeps on ``DrawContext.measure_epoch``, which a change here moves."""
    global _widened, _measure_epoch
    widened = frozenset(ch for ch in chars
                        if isinstance(ch, str) and len(ch) == 1
                        and ord(ch) >= 128 and _natural_width(ch) == 1)
    if widened != _widened:
        _widened = widened
        _measure_epoch += 1
        for measured in (char_width, display_width):
            clear = getattr(measured, "cache_clear", None)
            if clear is not None:
                clear()
    return widened


def is_widened(glyph: str) -> bool:
    """True for a glyph run whose base :func:`set_wide_chars` made two columns
    wide: the one case where the terminal advances fewer columns than
    :func:`display_width` counts. A variation selector decides the width on
    its own (:func:`_context_width`), so a run carrying one is not widened."""
    return (bool(_widened) and bool(glyph) and glyph[0] in _widened
            and _VS_TEXT not in glyph and _VS_EMOJI not in glyph)


def _natural_width(ch: str) -> int:
    if ch == _ZWJ or _is_variation_selector(ch) or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1


@lru_cache(maxsize=4096)
def char_width(ch: str) -> int:
    """Display columns for a single character in isolation: 0 for a combining
    mark, variation selector, or ZWJ; 2 for East Asian Wide/Fullwidth and for
    the characters :func:`set_wide_chars` widened; else 1.

    A variation selector's effect on the *preceding* character is applied by
    the sequence-aware helpers below, not here."""
    if ch and ord(ch[0]) < 128:
        return 1  # fast path: ASCII is always one column
    if ch in _widened:
        return 2
    return _natural_width(ch)


def is_emoji_glyph(glyph: str) -> bool:
    """True for a glyph run a terminal renders as a *color emoji* whose cell
    advance it decides from its own width table — not from ours.

    This is the one case where ``display_width`` cannot be authoritative on a
    terminal backend: we count an emoji as two columns (per Unicode), but a
    terminal whose width table predates the emoji advances it by **one** (this is
    exactly why ``U+1FAF3`` "palm down hand", a Unicode 14.0 emoji, drifts its
    label one column left in xterm.js / VS Code's terminal while Terminal.app —
    with a newer table — agrees with us). The disagreement is between the
    terminal and *us*; no width count of ours can reconcile it, so a backend
    renders these glyphs **independently** of their neighbours instead (see the
    curses backend's deferred-overlay pass) and the mismatch can no longer push
    the surrounding text.

    A run qualifies if it carries an emoji-presentation selector (``U+FE0F``) or
    a ZWJ, or if its base code point lies in the emoji planes
    (``U+1F000``–``U+1FAFF``). East Asian Wide *text* (CJK) is deliberately
    excluded: every terminal counts it as two columns, so it never drifts — and
    so are CJK Extension ideographs at ``U+20000``+, which sit above the emoji
    range."""
    if not glyph:
        return False
    if _VS_EMOJI in glyph or _ZWJ in glyph:
        return True
    return 0x1F000 <= ord(glyph[0]) <= 0x1FAFF


def _context_width(ch: str, nxt: str) -> int:
    """Columns for ``ch`` given the following character. An emoji-presentation
    selector promotes the base to two columns; a text-presentation selector
    pins it to one; the selector itself is zero-width (handled by char_width)."""
    if nxt == _VS_EMOJI:
        return 2
    if nxt == _VS_TEXT:
        return 1
    return char_width(ch)


@lru_cache(maxsize=8192)
def utf16_units(text: str) -> int:
    """How many UTF-16 code units ``text`` occupies.

    The unit Win32, DirectWrite and NSString ranges all count in, where a
    non-BMP character is two units and one Python character.

    ``surrogatepass``, because a string that came *from* one of those APIs can
    hold a **lone surrogate**: a UTF-16 buffer cut between the halves of a pair
    decodes to one, and ctypes hands it straight through (an application that
    truncates its own control names by units produces exactly this). Strict
    UTF-16 refuses to encode that, which turned one such name into a
    ``UnicodeEncodeError`` out of every measure and every draw of the row that
    held it - a window that cannot paint, from a character. Counted this way
    the number still matches the buffer, since a lone surrogate is one unit.
    """
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


@lru_cache(maxsize=8192)
def display_width(text: str) -> int:
    """Total display columns of ``text``, accounting for emoji/text variation
    selectors that change the preceding character's width.

    Memoized on the whole string, not just per character (``char_width`` is
    cached too). A TUI frame redraws every visible cell, so the same labels,
    paths and box rules are re-measured every frame — and each measurement is a
    Python-level pass over the string. Caching the result cut the curses
    backend's draw time by ~30% on Windows; hashing a string it has seen before
    is far cheaper than walking it again."""
    return sum(_context_width(ch, text[i + 1] if i + 1 < len(text) else "")
               for i, ch in enumerate(text))


def _prefix_to_width(text: str, max_width: int) -> str:
    """Longest prefix of ``text`` whose display width is <= ``max_width``.
    A trailing wide character that would straddle the boundary is dropped; a
    variation selector stays with the base character it modifies."""
    if max_width <= 0:
        return ""
    width = 0
    for i, ch in enumerate(text):
        w = _context_width(ch, text[i + 1] if i + 1 < len(text) else "")
        if width + w > max_width:
            return text[:i]
        width += w
    return text


def truncate_to_width(
    text: str, max_width: float, ellipsis: str = "", measure=None
) -> str:
    """Fit ``text`` into ``max_width`` by truncating its end.

    With the default empty ``ellipsis`` this is a pure prefix truncation
    (a trailing wide char that would straddle the boundary is dropped). When
    ``ellipsis`` is given and the text does not fit, the result is a prefix plus
    the ellipsis, together no wider than ``max_width``.

    ``measure`` defaults to grid columns (``display_width``); pass a backend's
    ``DrawContext.measure_text`` and a base-unit ``max_width`` to truncate a
    **proportional** font by real rendered width instead of column count. For the
    end ellipsis this is ``elide(text, max_width, ellipsis, measure=...)``."""
    if max_width <= 0:
        return ""
    if measure is not None:
        if not ellipsis:
            return _fit_prefix(text, max_width, measure)
        return elide(text, max_width, ellipsis, where="end", measure=measure)
    # Grid (monospace / TUI) fast path.
    if not ellipsis:
        return _prefix_to_width(text, max_width)
    if display_width(text) <= max_width:
        return text
    budget = max_width - display_width(ellipsis)
    if budget <= 0:
        return _prefix_to_width(text, max_width)
    return _prefix_to_width(text, budget) + ellipsis


def attaches_to_base(ch: str) -> bool:
    """True for a code point that renders on the previous base character rather
    than in its own column: combining marks, variation selectors, and the ZWJ."""
    return bool(unicodedata.combining(ch) or _is_variation_selector(ch) or ch == _ZWJ)


def glyph_runs(text: str) -> list[str]:
    """Split ``text`` into one substring per displayed glyph, keeping each base
    character together with its attaching marks / variation selectors and any
    ZWJ-joined sequence. Backends place each run at its own column so the
    terminal (or grid renderer) cannot drift columns by advancing emoji and
    selector sequences by widths that disagree with ``display_width``."""
    glyphs: list[str] = []
    for ch in text:
        if glyphs and (attaches_to_base(ch) or glyphs[-1].endswith(_ZWJ)):
            glyphs[-1] += ch
        else:
            glyphs.append(ch)
    return glyphs


def is_cjk(ch: str) -> bool:
    """True for a character in the CJK / Japanese Unicode blocks the bundled Noto
    Sans CJK JP faces cover: ideographs, hiragana/katakana, CJK punctuation, and
    the half/fullwidth forms. The primary (Latin) faces lack every one of these,
    so the GUI backends route exactly these characters to the embedded CJK face.

    Note halfwidth katakana (``U+FF61``–``FF9F``) is display-width **1** yet still
    Japanese, so ``char_width`` alone cannot gate CJK routing — this block check
    is the criterion instead."""
    cp = ord(ch)
    return (
        0x3000 <= cp <= 0x30FF        # CJK Symbols/Punctuation, Hiragana, Katakana
        or 0x31F0 <= cp <= 0x31FF     # Katakana Phonetic Extensions
        or 0x3400 <= cp <= 0x4DBF     # CJK Unified Ideographs Extension A
        or 0x4E00 <= cp <= 0x9FFF     # CJK Unified Ideographs
        or 0xF900 <= cp <= 0xFAFF     # CJK Compatibility Ideographs
        or 0xFF00 <= cp <= 0xFFEF     # Halfwidth and Fullwidth Forms
        or 0x20000 <= cp <= 0x2FA1F   # CJK Unified Ideographs Ext B–F + Compat Suppl.
    )


def cjk_segments(text: str) -> list[tuple[str, bool]]:
    """Split ``text`` into maximal runs of the same CJK-ness: a list of
    ``(segment, is_cjk)`` in order. A backend that cannot font-fallback a whole
    run at once (the Windows backend draws each run with its own text format)
    renders each segment with the primary or the embedded CJK face accordingly.
    ``"".join(seg for seg, _ in cjk_segments(t)) == t``; empty text ⇒ ``[]``."""
    segments: list[tuple[str, bool]] = []
    for ch in text:
        cjk = is_cjk(ch)
        if segments and segments[-1][1] == cjk:
            segments[-1] = (segments[-1][0] + ch, cjk)
        else:
            segments.append((ch, cjk))
    return segments


def _fit_prefix(text: str, max_width: float, measure) -> str:
    """Longest run of leading glyphs whose measured length is <= ``max_width``.
    ``measure`` is applied to the *growing prefix string*, not summed per glyph,
    so kerning in a proportional font is honored; whole glyphs only (a ZWJ emoji
    sequence or a base + combining marks is never split)."""
    cur = ""
    for glyph in glyph_runs(text):
        if measure(cur + glyph) > max_width:
            break
        cur += glyph
    return cur


def _fit_suffix(text: str, max_width: float, measure) -> str:
    """Longest run of trailing glyphs whose measured length is <= ``max_width``."""
    cur = ""
    for glyph in reversed(glyph_runs(text)):
        if measure(glyph + cur) > max_width:
            break
        cur = glyph + cur
    return cur


def elide(
    text: str,
    max_width: float,
    ellipsis: str = "…",
    where: str = "end",
    measure=display_width,
) -> str:
    """Abbreviate ``text`` to ``max_width``, marking the removed content with
    ``ellipsis`` and keeping the part named by ``where``:

    - ``"end"``    keep the start  -> ``"longfilenam…"``
    - ``"start"``  keep the end    -> ``"…ngfilename.txt"``
    - ``"middle"`` keep both ends  -> ``"longfi…e.txt"`` (ideal for filenames/paths)

    ``measure`` returns the length of a string in the same unit as ``max_width``;
    it defaults to ``display_width`` (grid columns, for monospace / TUI), but a
    pixel backend passes ``DrawContext.measure_text`` so **proportional fonts fit
    by real rendered width**, not column count — the same seam ``wrap_text`` uses,
    and the reason this is more than a monospace-only truncation. The ellipsis
    is measured in the same unit, so the result never exceeds ``max_width``.

    Text already within ``max_width`` is returned unchanged; glyph boundaries are
    respected; with no room for even the ellipsis it falls back to a bare prefix.

    This is the higher-level companion to ``truncate_to_width`` (the pure
    longest-prefix fitter); ``elide(text, w)`` defaults to an end ellipsis."""
    if max_width <= 0:
        return ""
    if measure(text) <= max_width:
        return text
    budget = max_width - measure(ellipsis)
    if budget <= 0:
        # No room for the ellipsis: show as much text as fits instead.
        return _fit_prefix(text, max_width, measure)
    if where == "start":
        return ellipsis + _fit_suffix(text, budget, measure)
    if where == "middle":
        left = _fit_prefix(text, budget / 2, measure)
        right = _fit_suffix(text, budget - measure(left), measure)
        return left + ellipsis + right
    return _fit_prefix(text, budget, measure) + ellipsis


def _char_class(glyph: str) -> str:
    """Coarse class of a display glyph for word selection: whitespace, a word
    character (alphanumeric — including CJK — or underscore), or punctuation. A
    double-click extends over the maximal run of one class, so ``bar`` in
    ``foo bar`` selects whole while the surrounding spaces and dots do not join
    it. Classified by the glyph's base char, so an emoji-plus-selector run stays
    a single unit."""
    c = glyph[0]
    if c.isspace():
        return "space"
    if c.isalnum() or c == "_":
        return "word"
    return "punct"


def is_word_char(glyph: str) -> bool:
    """True when ``glyph`` is a word character — alphanumeric (including CJK) or
    underscore. Whitespace and punctuation are separators. This is the unit
    word-wise caret motion and deletion move over (Option/Ctrl + arrow, and the
    word-delete keys); see :func:`_char_class`."""
    return _char_class(glyph) == "word"


def word_bounds(glyphs: list[str], index: int) -> tuple[int, int]:
    """The half-open glyph range ``(start, end)`` of the word at ``index`` — the
    maximal run of one character class (see :func:`_char_class`) containing it.
    This is the unit a double-click grabs. ``index`` is clamped into range; an
    empty glyph list returns ``(0, 0)``."""
    if not glyphs:
        return (0, 0)
    i = min(max(index, 0), len(glyphs) - 1)
    cls = _char_class(glyphs[i])
    start = i
    while start > 0 and _char_class(glyphs[start - 1]) == cls:
        start -= 1
    end = i + 1
    while end < len(glyphs) and _char_class(glyphs[end]) == cls:
        end += 1
    return (start, end)


# Line breaking for East Asian text, which has no spaces between words: a
# break may fall between any two glyphs when either is wide (an ideograph, kana,
# fullwidth punctuation), so a Japanese sentence wraps at the column edge
# instead of moving to the next line as one huge "word". Kinsoku (the minimal
# set): closing brackets and sentence punctuation never start a line, opening
# brackets never end one.
_NO_LINE_START = frozenset(
    "、。，．・：；？！ー～ァィゥェォッャュョヮヵヶぁぃぅぇぉっゃゅょゎゕゖ"
    "）」』】〕〉》｝］〙〗〟’”,.:;?!)]}%"
)
_NO_LINE_END = frozenset("（「『【〔〈《｛［〘〖〝‘“([{")


def _cjk_glyph(g: str) -> bool:
    return bool(g) and ord(g[0]) >= 0x1100 and unicodedata.east_asian_width(g[0]) in ("W", "F")


def may_break_between(a: str, b: str) -> bool:
    """Whether a word wrap may break between the non-space glyphs ``a`` and
    ``b``: when either is wide (CJK), unless kinsoku forbids it — ``b`` may not
    start a line or ``a`` may not end one. Latin letters next to each other stay
    together, as one word."""
    return ((_cjk_glyph(a) or _cjk_glyph(b))
            and b[:1] not in _NO_LINE_START and a[-1:] not in _NO_LINE_END)


def _tokenize(glyphs: list[str]) -> list[tuple[bool, list[str]]]:
    """Group glyph runs into the units a word wrap may break between: maximal
    whitespace runs, and runs of other glyphs that must stay on one line (a
    Latin word; a CJK glyph with what kinsoku keeps next to it). Each token is
    ``(is_space, glyphs)``."""
    tokens: list[tuple[bool, list[str]]] = []
    for g in glyphs:
        space = g.isspace()
        if tokens and tokens[-1][0] == space and (
                space or not may_break_between(tokens[-1][1][-1], g)):
            tokens[-1][1].append(g)
        else:
            tokens.append((space, [g]))
    return tokens


def _break_glyphs(glyphs: list[str], width: float, measure) -> list[str]:
    """Greedily pack glyph runs into segments each measuring <= ``width``,
    breaking strictly between glyphs (never inside one). A glyph wider than
    ``width`` on its own gets a segment to itself rather than vanishing."""
    segs: list[str] = []
    cur = ""
    for g in glyphs:
        if cur and measure(cur + g) > width:
            segs.append(cur)
            cur = g
        else:
            cur += g
    if cur:
        segs.append(cur)
    return segs


# What a renderer may start a new line at: CRLF as one break, then CR, LF,
# VT, FF, NEL, LINE SEPARATOR and PARAGRAPH SEPARATOR — the set DirectWrite
# breaks at even in a NO_WRAP layout (#217). str.splitlines also splits at
# the C0 separators 0x1C-0x1E and drops a trailing break, so it is not used.
_LINE_BREAK_RE = re.compile("\r\n|[\r\n\v\f\x85\u2028\u2029]")


_LINE_BREAK_BLANKS = str.maketrans(dict.fromkeys("\r\n\v\f\x85\u2028\u2029", " "))


def _one_line(text: str) -> str:
    """``text`` with every line-break character as a space, for a one-line draw.

    ``draw_text`` and ``measure_text`` lay out one line. Handed a break, the
    native text engines start a second one anyway (DirectWrite even in a
    NO_WRAP layout, Core Text in drawAtPoint), so the run draws below itself
    and measures as its longest line (#217). The VT backend has always drawn a
    control character as one blank cell; this gives the pixel backends the
    same answer, one space per break character, so measuring and drawing
    agree everywhere. Text that is all printable, nearly every call, is
    returned as is."""
    if text.isprintable():
        return text
    return text.translate(_LINE_BREAK_BLANKS)


def _split_lines(text: str) -> list[str]:
    """``text`` split into logical lines at any line break, not only ``\\n``.

    Shaped like ``text.split("\\n")`` (a trailing break leaves a trailing
    empty line), so a caller can swap it in; the difference is that text with
    Windows line ends, or another break character, no longer hands a line
    ending in ``\\r`` (or holding a break) to a one-line draw (#217)."""
    return _LINE_BREAK_RE.split(text)


def wrap_text(text: str, width: float, measure, *, word: bool = True) -> list[str]:
    """Break one logical line into segments that each fit within ``width``.

    ``measure`` returns the display length of a string in the same unit as
    ``width`` (columns on a grid backend, base units on a pixel backend), so
    proportional fonts and wide CJK glyphs wrap correctly — the caller supplies
    it from its DrawContext/LayoutContext and the wrap never reads a font.

    ``word`` (default) keeps whole whitespace-separated words together, breaking
    a word between glyphs only when it alone exceeds ``width``. East Asian text,
    which has no spaces, may break next to any wide glyph, except where kinsoku
    forbids it (see :func:`may_break_between`); ``word=False``
    breaks between glyphs regardless. Whitespace pushed to the start of a
    wrapped continuation line is dropped; leading indentation on the first line
    is kept. A blank line stays one (empty) segment."""
    if width <= 0 or measure(text) <= width:
        return [text]
    glyphs = glyph_runs(text)
    if not word:
        return _break_glyphs(glyphs, width, measure) or [""]
    lines: list[str] = []
    cur = ""
    for is_space, gl in _tokenize(glyphs):
        tok = "".join(gl)
        if measure(cur + tok) <= width:
            cur += tok
            continue
        if cur:
            # The space run that pushed us over now ends the line; its trailing
            # whitespace would only be invisible padding, so strip it.
            lines.append(cur.rstrip())
            cur = ""
        if is_space:
            continue  # inter-word space falls at a wrap boundary: drop it
        if measure(tok) <= width:
            cur = tok
        else:
            segs = _break_glyphs(gl, width, measure)
            lines.extend(segs[:-1])
            cur = segs[-1]
    if cur:
        lines.append(cur)
    return lines or [""]


def wrap_gaps(text: str, rows: list[str]) -> list[str]:
    """What stood in ``text`` before each of the ``rows`` it was wrapped into:
    the whitespace the wrap dropped there, "" where it dropped none. A copy puts
    these back between the rows, so where the view wrapped never shows. Works
    for :func:`wrap_text` and any wrap that, like it, drops only whitespace."""
    gaps: list[str] = []
    end = 0
    for row in rows:
        # No row after dropped whitespace starts with any, so the first place
        # the row is found is where it was.
        at = text.find(row, end)
        gaps.append(text[end:at])
        end = at + len(row)
    return gaps


# --- scramble primitives (used by puikit.textfx) ---------------------------------
#
# Junk glyphs for the un-revealed tail of a text reveal, split by rendered width
# so a substituted glyph always occupies exactly the columns its target does.
# Picking from one ASCII pool would make a Japanese filename visibly reflow while
# it decodes — and reflow differently in Windows Terminal than in Terminal.app,
# whose East Asian Width judgments differ. Deliberately drawn from the "technical
# junk" end of ASCII: digits, brackets, slashes, operators read as *data being
# decoded*, whereas letters read as misspelled words.
_SCRAMBLE_NARROW = "!<>-_\\/[]{}=+*^?#01234567890ABCDEF$%&@"
#: Full-width counterparts for wide targets: katakana plus full-width symbols,
#: every one of which is East-Asian-Wide, so it stands in for a wide glyph 1:1.
_SCRAMBLE_WIDE = "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホ０１２３４５６７８９＃＄％＆＠"


def scramble_char(index: int, frame: int, wide: bool) -> str:
    """A junk glyph for column ``index`` on churn-frame ``frame``.

    Deterministic — a cheap integer hash rather than ``random`` — for three
    reasons: the same frame redrawn (a resize, an expose) shows the same junk
    instead of flickering to something new; it touches no global RNG state a
    caller might rely on for their own reproducibility; and it makes a reveal
    testable, since a test can assert an exact frame.
    """
    pool = _SCRAMBLE_WIDE if wide else _SCRAMBLE_NARROW
    h = (index * 2654435761 + frame * 40503) & 0xFFFFFFFF
    h ^= h >> 13
    return pool[h % len(pool)]
