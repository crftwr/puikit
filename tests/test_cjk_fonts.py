"""Embedded Japanese (Noto CJK JP) fonts across the non-terminal backends.

Three groups:

* ``text.is_cjk`` / ``text.cjk_segments`` — the pure-Python classification the
  GUI backends route on (cross-platform).
* The **web** backend measurement chain ``[primary, cjk]`` — exactness against a
  direct ``_ttf`` sum, Latin invariance, graceful absence, bold invariance.
* The **macOS** cascade (darwin only) — Japanese resolves to the bundled Noto CJK
  face, Latin stays on the primary, and measurement reflects the CJK advances.

The Windows backend routes CJK through a per-segment CJK text format; its logic
that is testable off-Windows is the shared ``text.cjk_segments`` split covered
below (DirectWrite rendering itself needs a Windows run).
"""

import os
import sys

import pytest

from puikit import Font, FontWeight, Style, TextAttribute
from puikit.font import grid_aligned
from puikit.backend import DEFAULT_STYLE
from puikit.backends import _ttf
from puikit.backends.web_backend import WebBackend
from puikit.text import cjk_segments, display_width, is_cjk

_FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "puikit", "fonts")
_CJK_SANS = os.path.join(_FONT_DIR, "NotoSansCJKjp-Regular.otf")
_CJK_MONO = os.path.join(_FONT_DIR, "NotoSansMonoCJKjp-Regular.otf")
_HAS_CJK = os.path.exists(_CJK_SANS) and os.path.exists(_CJK_MONO)
requires_cjk = pytest.mark.skipif(not _HAS_CJK, reason="Noto CJK JP fonts not downloaded")

# Han, hiragana, katakana, halfwidth katakana, CJK punctuation, fullwidth Latin.
_JP = "漢字あいうアイウｱｲｳ、。「」ＡＢ"


# --- text.is_cjk / cjk_segments ---------------------------------------------


@pytest.mark.parametrize("ch", ["漢", "あ", "ア", "ｱ", "、", "。", "「", "」", "Ａ"])
def test_is_cjk_true_for_japanese(ch):
    assert is_cjk(ch)


@pytest.mark.parametrize("ch", ["A", "z", "1", " ", "-", "é", "✓", "@"])
def test_is_cjk_false_for_latin_and_symbols(ch):
    assert not is_cjk(ch)


def test_is_cjk_covers_halfwidth_katakana_which_is_width_one():
    # Halfwidth katakana is display-width 1, so char_width alone can't gate it.
    assert display_width("ｱ") == 1 and is_cjk("ｱ")


def test_cjk_segments_splits_and_roundtrips():
    text = "file_漢字.txt ｱｲｳ"
    segs = cjk_segments(text)
    assert segs == [("file_", False), ("漢字", True), (".txt ", False), ("ｱｲｳ", True)]
    assert "".join(seg for seg, _ in segs) == text


def test_cjk_segments_empty_and_pure():
    assert cjk_segments("") == []
    assert cjk_segments("plain") == [("plain", False)]
    assert cjk_segments("漢字") == [("漢字", True)]


# --- web backend measurement chain ------------------------------------------


@requires_cjk
def test_web_measures_japanese_from_cjk_advances_exactly():
    """A *proportional* Japanese run (a sized mono or the UI face — both flow,
    not grid) measures the exact sum of the CJK table's advances, no em-estimate
    term. (Grid-aligned text measures in columns instead — see the grid test.)"""
    b = WebBackend(open_browser=False)
    for style, kind in ((Style(font=Font(size=14.0, monospace=True)), "mono"),
                        (Style(font=Font(size=14.0, monospace=False)), "sans")):
        face = b._face(style)
        primary, cjk = face.tables[0], b._cjk_tables[kind]
        assert cjk is not None
        em = face.px / b._base_w
        expected = 0.0
        for ch in _JP:
            cp = ord(ch)
            table = primary if primary.has_glyph(cp) else cjk
            assert table.has_glyph(cp)  # every _JP char is covered by the chain
            expected += table.advance(cp) * em
        assert b.measure_text(_JP, style) == pytest.approx(expected, abs=1e-9)


def test_web_grid_measures_columns_not_advance():
    """A grid-aligned font (font=None, or an unsized/unnamed monospace request)
    measures in COLUMNS — a wide CJK glyph is 2 columns — so a monospace mixed
    CJK/Latin layout stays column-aligned (matches the native backends)."""
    b = WebBackend(open_browser=False)
    for style in (DEFAULT_STYLE, Style(font=Font(monospace=True))):
        assert grid_aligned(style.font)
        assert b.measure_text("あいう", style) == pytest.approx(6.0)   # 3 × 2 cols
        assert b.measure_text("漢字ｱ", style) == pytest.approx(5.0)     # 2+2+1
        assert b.measure_text("abcdef", style) == pytest.approx(6.0)   # unchanged


def test_web_grid_text_serializes_column_aligned_cells():
    """The grid draw path emits a ``gtext`` op whose cells sit on base-unit
    column boundaries: a batched primary-font run per contiguous stretch, and
    each wide/CJK glyph on its own column."""
    b = WebBackend(open_browser=False)
    bw = b._base_w
    ops = b._serialize([("text", 0, 0, "a漢b", DEFAULT_STYLE)])
    gtext = [o for o in ops if o[0] == "gtext"]
    assert len(gtext) == 1
    *_, x_px, total_px, cells = gtext[0]
    # "a" at col 0, "漢" at col 1 (its own cell), "b" at col 3 (after 2-wide 漢).
    # A solo cell carries a third field — the cell width the client seats its
    # ink in; a batched run carries none and is drawn untouched.
    assert cells == [["a", 0.0], ["漢", round(1 * bw, 2), round(2 * bw, 2)], ["b", round(3 * bw, 2)]]
    assert total_px == pytest.approx(4 * bw)  # 1 + 2 + 1 columns
    assert x_px == 0.0


@requires_cjk
def test_web_css_chain_names_cjk_family_in_order():
    b = WebBackend(open_browser=False)
    assert '"PuiMono", "PuiMonoCJK", monospace' in b._face(DEFAULT_STYLE).css
    sans = b._face(Style(font=Font(size=14.0, monospace=False))).css
    assert '"PuiSans", "PuiSansCJK", sans-serif' in sans


def test_web_latin_identical_with_and_without_cjk():
    """Latin measures byte-for-byte the same whether or not the CJK tables load —
    the CJK face sits after the primary, so any glyph it already covers is
    untouched. (Proportional style, to exercise the advance chain — a grid font
    would measure by column and never consult the tables.)"""
    latin = "The quick brown fox — Hello, World! 12345 (){}[]"
    prop = Style(font=Font(size=14.0, monospace=False))
    with_cjk = WebBackend(open_browser=False)
    without = WebBackend(open_browser=False)
    without._cjk_tables = {"mono": None, "sans": None}
    without._face_cache.clear()
    without._measure_cache.clear()
    assert with_cjk.measure_text(latin, prop) == without.measure_text(latin, prop)


def test_web_graceful_absence_uses_em_estimate():
    """With the CJK tables forced absent, a *proportional* Japanese run still
    measures (via the em-width estimate) exactly as before the CJK face existed.
    (Grid text measures by column and does not use the estimate.)"""
    prop = Style(font=Font(size=14.0, monospace=False))
    b = WebBackend(open_browser=False)
    b._cjk_tables = {"mono": None, "sans": None}
    b._face_cache.clear()
    b._measure_cache.clear()
    face = b._face(prop)
    em = face.px / b._base_w
    expected = sum((display_width(ch) / 2.0) * em for ch in _JP)
    assert b.measure_text(_JP, prop) == pytest.approx(expected, abs=1e-9)


@requires_cjk
def test_web_bold_cjk_measures_equal_to_regular():
    """Bold and regular CJK runs measure equal widths (advances are
    weight-invariant; bold reuses the Regular CJK table)."""
    b = WebBackend(open_browser=False)
    regular = Style(font=Font(size=14.0, monospace=True))
    bold = Style(font=Font(size=14.0, monospace=True, weight=FontWeight.BOLD))
    assert b.measure_text(_JP, regular) == pytest.approx(b.measure_text(_JP, bold), abs=1e-9)
    # The bold face reuses the *same* (Regular) CJK table object.
    assert b._face(regular).tables[1] is b._face(bold).tables[1]


# --- direct _ttf on the CJK OTF ---------------------------------------------


@requires_cjk
@pytest.mark.parametrize("path", [_CJK_MONO, _CJK_SANS])
def test_ttf_parses_cjk_otf(path):
    face = _ttf.load(path)
    assert face.units_per_em == 1000
    assert face.has_glyph(ord("あ")) and face.has_glyph(ord("漢"))
    assert face.advance(ord("漢")) == pytest.approx(1.0, abs=1e-6)  # full-width ≈ 1 em
    assert face.advance(ord("ｱ")) == pytest.approx(0.5, abs=1e-6)   # halfwidth kana ≈ 0.5 em


# --- macOS cascade (darwin only) --------------------------------------------

_IS_DARWIN = sys.platform == "darwin"


@pytest.mark.skipif(not (_IS_DARWIN and _HAS_CJK), reason="macOS + Noto CJK JP required")
def test_macos_cascade_routes_japanese_to_bundled_cjk():
    CoreText = pytest.importorskip("CoreText")
    Cocoa = pytest.importorskip("Cocoa")
    from Foundation import NSAttributedString
    from puikit.backends import macos_backend as mb

    assert mb._ensure_bundled_fonts()  # primary Noto faces
    if not mb._ensure_cjk_fonts():
        pytest.skip("Core Text could not register the CJK faces")

    size = 14.0
    base = Cocoa.NSFont.fontWithName_size_("Noto Sans Mono", size)
    composed = mb._with_cjk_cascade(base, size, monospace=True)

    def family_for(font, ch):
        n = len(ch.encode("utf-16-le")) // 2
        cf = CoreText.CTFontCreateForString(font, ch, (0, n))
        return str(CoreText.CTFontCopyFamilyName(cf))

    def width(font, s):
        a = NSAttributedString.alloc().initWithString_attributes_(
            s, {Cocoa.NSFontAttributeName: font})
        return a.size().width

    # Latin stays on the primary; Japanese resolves to the bundled CJK face.
    assert family_for(composed, "A") == "Noto Sans Mono"
    assert family_for(composed, "漢") == "Noto Sans Mono CJK JP"
    assert family_for(composed, "ｱ") == "Noto Sans Mono CJK JP"
    # Emoji fallback is preserved (the system cascade sits after the CJK entry).
    assert family_for(composed, "😀") == family_for(base, "😀")

    # Measurement reflects the CJK advances, and Latin is unchanged vs. the base.
    tab = _ttf.load(_CJK_MONO)
    assert width(composed, _JP) == pytest.approx(
        sum(tab.advance(ord(c)) for c in _JP) * size, abs=0.5)
    assert width(composed, "Latin only 123") == width(base, "Latin only 123")


@pytest.mark.skipif(not (_IS_DARWIN and _HAS_CJK), reason="macOS + Noto CJK JP required")
def test_macos_cascade_preserves_oblique_size():
    """A synthetic-italic (oblique) font carries its point size in its text
    matrix, not a size attribute. The CJK cascade must not re-apply the point
    size on top of that matrix (which scaled a 14pt italic to 196pt = 14², the
    giant slanted-text bug on the only faces that ever take the oblique path —
    the bundled Noto UI/Mono, which ship no real italic member)."""
    Cocoa = pytest.importorskip("Cocoa")
    CoreText = pytest.importorskip("CoreText")
    from puikit.backends import macos_backend as mb

    assert mb._ensure_bundled_fonts()
    if not mb._ensure_cjk_fonts():
        pytest.skip("Core Text could not register the CJK faces")

    size = 14.0
    base = Cocoa.NSFont.fontWithName_size_(mb._BUNDLED_UI, size)
    oblique = mb._oblique(base)
    # Sanity: the oblique bakes the size into its matrix diagonal, not pointSize.
    assert oblique.pointSize() == pytest.approx(size)
    assert CoreText.CTFontGetMatrix(oblique).c > 0.1  # a real horizontal shear

    composed = mb._with_cjk_cascade(oblique, size, monospace=False)
    assert composed.pointSize() == pytest.approx(size)  # not size**2
    m = CoreText.CTFontGetMatrix(composed)
    assert m.a == pytest.approx(size) and m.d == pytest.approx(size)  # shear kept
    assert m.c == pytest.approx(CoreText.CTFontGetMatrix(oblique).c)

    # A normally sized (non-oblique) face still round-trips through the cascade.
    plain = mb._with_cjk_cascade(base, size, monospace=False)
    assert plain.pointSize() == pytest.approx(size)


@pytest.mark.skipif(not _IS_DARWIN, reason="macOS only")
def test_macos_cascade_noop_without_cjk_files(monkeypatch):
    from puikit.backends import macos_backend as mb
    Cocoa = pytest.importorskip("Cocoa")
    assert mb._ensure_bundled_fonts()
    base = Cocoa.NSFont.fontWithName_size_("Noto Sans Mono", 14.0)
    # Force the "files absent" path: cascade must return the base font untouched.
    monkeypatch.setattr(mb.os.path, "exists", lambda _p: False)
    monkeypatch.setattr(mb, "_cjk_fonts_registered", None)
    assert mb._ensure_cjk_fonts() is False
    assert mb._with_cjk_cascade(base, 14.0, True) is base


# --- macOS synthetic bold for the CJK fallback (issue #238) -------------------


@pytest.mark.skipif(not _IS_DARWIN, reason="macOS only")
def test_cjk_bold_ranges_are_utf16_offsets():
    """The ranges handed to NSAttributedString are UTF-16, not code points: an
    astral kanji (Ext B, a surrogate pair) is 2 units, and getting that wrong
    slides every later range left by one pair."""
    from puikit.backends.macos_backend import _cjk_bold_ranges

    assert _cjk_bold_ranges("Latin 日本語 tail") == [(6, 3)]
    assert _cjk_bold_ranges("a𠀋b語c") == [(1, 2), (4, 1)]   # 𠀋 is 2 UTF-16 units
    assert _cjk_bold_ranges("ｱ mixed 語") == [(0, 1), (8, 1)]  # halfwidth katakana
    # Nothing to embolden: pure Latin, and emoji (the OS cascade supplies those,
    # so stroking them would be wrong).
    assert _cjk_bold_ranges("Latin only") == []
    assert _cjk_bold_ranges("🙂🎉") == []
    assert _cjk_bold_ranges("") == []


@pytest.mark.skipif(not (_IS_DARWIN and _HAS_CJK), reason="macOS + Noto CJK JP required")
@pytest.mark.parametrize(
    "text,regular,bold",
    [
        # The grid path: font=None (the base faces) and a grid-aligned monospace.
        ("日本語の太字", Style(), Style(attr=TextAttribute.BOLD)),
        # Halfwidth katakana is display width 1, so it rides the multi-glyph
        # segment branch rather than the per-wide-glyph one.
        ("ｱｲｳｴｵ", Style(), Style(attr=TextAttribute.BOLD)),
        ("日本語の太字", Style(font=Font(monospace=True)),
         Style(font=Font(monospace=True, weight=FontWeight.BOLD))),
        # The flow path: proportional, sized, and the attribute source of bold.
        ("日本語の太字", Style(font=Font()), Style(font=Font(weight=FontWeight.BOLD))),
        ("日本語の太字", Style(font=Font(size=28)),
         Style(font=Font(size=28, weight=FontWeight.BOLD))),
        ("日本語の太字", Style(font=Font()),
         Style(font=Font(), attr=TextAttribute.BOLD)),
    ],
)
def test_macos_bold_japanese_renders_heavier_than_regular(text, regular, bold):
    """Issue #238: bold Japanese rendered at regular weight. The bundled Noto CJK
    face ships Regular only and the cascade names it by family, which bypasses
    Core Text's trait matching — so the weight has to be synthesized. Rendered
    offscreen (no window); the assertion is on inked coverage, which was
    *byte-identical* between regular and bold before the fix."""
    import macos_ink as ink

    be = ink.font_only_backend()
    r, b = ink.coverage(be, text, regular), ink.coverage(be, text, bold)
    assert r > 0
    assert b > r * 1.05, f"bold Japanese is not heavier than regular ({b / r:.3f}x)"


@pytest.mark.skipif(not (_IS_DARWIN and _HAS_CJK), reason="macOS + Noto CJK JP required")
def test_macos_faux_bold_leaves_emoji_and_latin_alone():
    """Only the characters routed to the Regular-only CJK face are stroked. Latin
    already has a real bold face (stroking it too would double-embolden it), and
    emoji come from the OS cascade."""
    import macos_ink as ink

    be = ink.font_only_backend()
    emoji_r = ink.coverage(be, "🙂🎉", Style())
    emoji_b = ink.coverage(be, "🙂🎉", Style(attr=TextAttribute.BOLD))
    assert emoji_b == pytest.approx(emoji_r, rel=0.01)
    # Latin still gets its real bold, undisturbed.
    latin_r = ink.coverage(be, "Latin bold", Style())
    latin_b = ink.coverage(be, "Latin bold", Style(attr=TextAttribute.BOLD))
    assert latin_b > latin_r * 1.05


@pytest.mark.skipif(not (_IS_DARWIN and _HAS_CJK), reason="macOS + Noto CJK JP required")
@pytest.mark.parametrize("text", ["日本語の太字", "Latin 日本語", "ｱｲｳ", "Latin only"])
def test_macos_faux_bold_does_not_move_advances(text):
    """The stroke is painted on the glyph outline in place, so advances — and
    therefore the column grid, wrapping, and every measure_text caller — are
    unchanged. Noto CJK advances are weight-invariant, so the *flow* measure of
    pure Japanese matches too; a run with Latin in it legitimately differs,
    because its Latin half swaps to a real bold face."""
    import macos_ink as ink

    be = ink.font_only_backend()
    # The grid face is the explicit monospace request (font=None now measures
    # as the proportional UI font, whose Latin bold legitimately differs).
    grid = Font(monospace=True)
    assert be.measure_text(text, Style(font=grid)) == be.measure_text(
        text, Style(font=grid, attr=TextAttribute.BOLD))
    if all(is_cjk(c) for c in text):
        assert be.measure_text(text, Style(font=Font())) == pytest.approx(
            be.measure_text(text, Style(font=Font(weight=FontWeight.BOLD))))


@pytest.mark.skipif(not _IS_DARWIN, reason="macOS only")
def test_macos_faux_bold_declines_without_the_bundled_cascade(monkeypatch):
    """Without the bundled CJK files ``_with_cjk_cascade`` is a no-op and Core
    Text's own default cascade resolves Japanese against the requested font's
    *traits*, picking a real bold system face. Synthesizing on top of that would
    double-embolden it, so the synthesis is gated on the bundled cascade."""
    from puikit.backends import macos_backend as mb

    be = mb.MacOSBackend.__new__(mb.MacOSBackend)
    monkeypatch.setattr(mb, "_cjk_fonts_registered", True)
    assert be._wants_cjk_faux_bold(True) is True
    assert be._wants_cjk_faux_bold(False) is False
    monkeypatch.setattr(mb, "_cjk_fonts_registered", False)
    assert be._wants_cjk_faux_bold(True) is False


@requires_cjk
def test_web_cjk_font_face_declares_a_single_weight():
    """Issue #238 on the web backend. A ``font-weight: 400 700`` range on the
    CJK @font-face claims the Regular-only file already covers bold, so the
    browser finds an exact match, synthesizes nothing, and draws bold Japanese
    with regular outlines (measured in Chrome: ink 1.000x vs regular; 1.124x
    once the range is a plain 400). Family selection is by glyph coverage, so
    the missing 700 does not push Japanese out to a system font."""
    css_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "puikit", "backends", "web", "client.css")
    with open(css_path, encoding="utf-8") as fh:
        css = fh.read()
    for family in ("PuiMonoCJK", "PuiSansCJK"):
        start = css.index(f'font-family: "{family}"')
        block = css[start:css.index("}", start)]
        assert "font-weight: 400;" in block, f"{family} must declare a single weight"
        assert "400 700" not in block, f"{family} must not claim a weight range"
