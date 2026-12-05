# PuiKit Font System — Design

Status: **implemented**. `Style.font`, the `fonts` / `proportional_text`
capabilities, the Panel fold seam (§6), `measure_text` (§8), the macOS
per-Style render/flow path (§9), and the `demo_catalog` **Fonts** page (§11)
are merged. The base font / base-unit grounding (§3) was already in place.

This document proposes how PuiKit expresses fonts — typeface, size, weight,
slant, and proportional vs. monospaced text — across backends whose font
capabilities differ enormously, from a fixed terminal font to a full GUI text
stack. It follows the framework's existing rule: apps and widgets state
*intent*; the Panel/backend layers decide *how*.

---

## 1. Goals

- One widget implementation picks a font and runs unchanged on TUI and GUI.
- GUI mode can use **proportional** (variable-advance) fonts, arbitrary
  installed families, point sizes, the full weight range, and italics.
- TUI mode degrades honestly: it has exactly one fixed terminal font, so only
  the parts a terminal can still express (bold, italic) survive; face and
  size are simply not available.
- No widget branches on backend type or capabilities to use a font.

## 2. Non-goals (for this iteration)

- Rich text / per-run inline markup inside a single string.
- Arbitrary font fallback chains for missing glyphs. **Exception:** the GUI
  backends bundle a Japanese fallback face (Noto Sans CJK JP, proportional +
  mono) and use it for the CJK glyphs the primary Latin faces lack, so Japanese
  file names render in one embedded typeface everywhere — the web backend via a
  `[primary, cjk]` measurement chain + CSS `@font-face` list, macOS via a
  Core Text `kCTFontCascadeListAttribute` cascade, Windows by shaping the whole
  run in one `IDWriteTextLayout` with a per-range CJK font override (see §9.1).
  Everything *else* still relies on the backend's native fallback as-is. The
  faces are optional (fetched at build time); absent, each backend degrades to
  its native CJK fallback.
- *Implicit* re-flow of the layout to a font's metrics (see §7): a decorative
  font size never reshapes a pane. Note this is **not** a ban on
  content-driven sizing — a widget may *opt in* and size itself to its text
  through the layout's measure protocol (a button to its label, a message
  area to its line count). That path runs entirely through the widget's own
  `measure`; the layout system still never reads a font (`docs/layout_system.md`
  §6).

---

## 3. Mental model: positioning is the layout system's job

This is the load-bearing idea, and the reason the font system can stay small.

PuiKit positioning is **neither a raw character grid nor raw pixels**. It is
the *layout system* (`puikit.layout`: `VSplit` / `HSplit` / `Item` with
`weight`, `size`, and `min_px` / `min` hints). A widget tree describes
how regions divide space; each backend resolves that description with its own
rules:

- TUI snaps every boundary to a whole base unit (a terminal cannot do otherwise).
- GUI resolves to exact device pixels (fractional base units), following the
  window pixel-for-pixel.

So "grid" is a *TUI resolution* of the layout system, and "pixels" is a *GUI
resolution* of the same layout system. The widget never sees either; it sees a
pane with a size. The font system must respect this: **a font is a property of
text rendered inside a pane, and a font never feeds the layout *implicitly*.**
A bigger *decorative* font does not earn a widget more space — it clips. A
widget whose size genuinely *is* its content (a button, a message area) sizes
itself **only** by opting into the layout's intrinsic sizing and reporting a
measured length from its own `measure` (`docs/layout_system.md` §6). Even then
the layout receives a number, never a font: a *per-Style proportional* font
never grounds the base unit — only the base grid font does (see below).

Consequence for text drawing: a widget draws text *within its pane* using the
pane's own coordinate space. That space is expressed in base units for
TUI-compatibility, but on GUI it is continuous (fractional, pixel-exact) and
nothing is snapped. A proportional run therefore flows by its natural advances
from its origin; it is not quantized to columns. The pane's clip trims it at
the pane edge. There is no GUI character grid.

> The base unit is the shared vocabulary that makes a widget portable. On GUI
> it is the glyph box of the **base monospaced grid font** — a backend logical
> length. The base unit *grid* (whole-base-unit snapping, fixed advances) is a
> TUI-only resolution of that vocabulary. Proportional fonts live entirely on
> the GUI side of that line, plus a narrow, honest degrade on TUI.

What grounds the base unit? The **base grid font** — and *only* it. The
backend takes that font as a `Font` descriptor (the same type a widget uses,
§4); the base unit's pixel size is its glyph box: `advance × line-height`
(`base font → base unit`). This is well-defined precisely because the base
font is **monospaced** — it has a canonical advance and line height. The thing
that must never ground the unit is a *per-Style proportional* font: those flex
and have no canonical metric, and they never do — a widget's font only ever
affects the glyphs inside its already-resolved pane, never the base unit.

### 3.1 One line box for the two default faces

A GUI backend has **two default faces**: the base grid font (`base_font`) and
the default UI font (`ui_font`), each at the base size, in any weight or slant
(`puikit.font.default_face`). A row commonly holds both — a file name in the UI
face beside its size and date in the mono face — so their vertical metrics are
**combined into one line box**:

- **Height.** The base unit is as tall as the taller of the two ascents over
  the deeper of the two descents, rounded up to whole pixels.
- **Baseline.** Every run in either default face puts its baseline on that
  box's ascent line, not on its own ascent. `draw_text` stays top-anchored; what
  it anchors to is the unit box.
- **Width.** Unchanged: the mono face's advance.

`font_metrics` and `measure_line_height` answer the shared box for both faces,
so `draw_text_baseline` agrees with `draw_text`.

Before this, the unit came from the mono face alone and each face drew from its
own ascent. Text in the two faces only lined up when their metrics happened to
match, and a box sized from the mono face held UI text off-centre. The bundled
Noto pair matched by design (Noto Sans and Noto Sans Mono share 1069 / −293), so
the defaults looked right, but any named pair did not (crftwr/xefm#788, puikit
Discussion #182).

This does not reopen the rule above. The UI face that joins the box is a single,
constructor-level face, as canonical as `base_font`, not a per-Style font. A
face of its own (a named family, or a size) keeps its own metrics and its own
`measure_line_height`, and never touches the unit.

What it costs:

- **Matched pair: nothing.** The box is the mono face's own line, and every
  baseline lands where it did. The bundled Noto pair renders pixel-identical.
- **UI face shorter in both** (MS Gothic beside Noto Sans Mono): the unit is
  unchanged and the UI runs move down onto the mono baseline.
- **UI face taller** (Georgia beside Courier New, Hiragino Sans beside Menlo):
  the unit grows to hold it, so fewer rows fit. Hiragino Sans at 40 pt takes a
  Menlo unit from 47 px to 65 px. The UI face no longer overflows its row.
- **Box-drawing and block glyphs drawn as text** (`│ ├─ █ ░`) are sized to the
  mono face's own line. When the unit is taller than that line, they leave a
  gap between rows. Frames, dividers, tables and the cursor are vector shapes on
  GUI and are unaffected.

How each backend realizes it:

- **Windows** offsets each run's draw origin. The grid path moves each glyph
  rect by (shared ascent − the face's ascent). The flow path re-anchors the
  laid-out line's `GetLineMetrics().baseline` onto the shared ascent, which also
  removes DirectWrite's tallest-run baseline (§9.1). The pixel round-up goes
  below the baseline.
- **macOS** pins each default-face run's line height to (shared ascent + that
  face's descent). A pinned line height puts its slack above the glyphs, so the
  baseline lands on the shared ascent with no origin shift. The pixel round-up
  goes above the baseline, matching how the grid path pinned the unit before.
- **Web** always draws its default faces from the bundled Noto pair (`ui_font`
  names no family there), so its box is already shared.

---

## 4. The Font descriptor

A small, immutable value. Every field has a "use the backend default"
sentinel, so a `Font` only overrides what it names.

```python
class FontWeight(IntEnum):   # CSS 100..900 scale
    THIN = 100; EXTRA_LIGHT = 200; LIGHT = 300; REGULAR = 400
    MEDIUM = 500; SEMI_BOLD = 600; BOLD = 700; EXTRA_BOLD = 800; BLACK = 900

class FontSlant(Enum):
    ROMAN; ITALIC

@dataclass(frozen=True)
class Font:
    family: str | None = None        # installed family; None = backend default UI font
    size: float | None = None        # points; None = backend base size
    weight: FontWeight = FontWeight.REGULAR
    slant: FontSlant = FontSlant.ROMAN
    monospace: bool = False           # request a fixed-advance face
```

Field semantics per backend:

| Field       | GUI                                   | TUI                                |
|-------------|----------------------------------------|------------------------------------|
| `family`    | resolves to that installed family      | ignored (one terminal font)        |
| `size`      | point size, **visual only** (see §7)   | ignored                            |
| `weight`    | full range mapped to native weights    | `>= SEMI_BOLD` → bold attribute    |
| `slant`     | real italic / oblique                  | `ITALIC` → italic attribute        |
| `monospace` | choose monospaced vs. proportional UI font | ignored (always monospaced)    |

`Font()` with all defaults means "the backend's default **proportional** UI
font"; an unnamed `Font(monospace=True)` means "the backend's default **mono**
face". Both defaults are **configurable** on the backend constructor: `base_font`
is the monospaced grid font that also **defines** the base unit on GUI (§3), and
`ui_font` is the default proportional face. A default that itself names no family
drops to the OS system face (SF Mono / San Francisco on macOS):

```python
MacOSBackend(
    base_font=Font(family="Menlo", size=14, monospace=True),  # default mono + grid
    ui_font=Font(family="Helvetica Neue"),                    # default proportional
)
```

`Backend.set_base_font(font)` replaces the base font while the app runs, on macOS,
Windows, the browser and Android. Windows keep their pixel frames and get a RESIZE event, because the
same frame now holds a different number of base units. A Style with its own
`Font.size` keeps that size.

So an unnamed `Font()` resolves to `ui_font`, and an unnamed `Font(monospace=True)`
to `base_font`'s family — every widget shares one configurable pair of faces
instead of hardcoding the OS system font. Only the family is taken from the
defaults; the size is the shared base size, so both still scale together.

**The GUI default.** A Style that carries **no** font (`font=None`) does *not*
render in the monospaced base font on GUI — the Panel substitutes the
proportional UI font (`Font()`) for it on any `proportional_text` backend (§6),
so widgets read native by default without naming a font. `font=None` still
means "the base grid font" on whole-unit (TUI) backends, and the base font
still grounds the base unit everywhere (§3) — the substitution touches only
glyph rendering, never the base unit. A widget that needs a fixed advance
(a log stream, code, a column-aligned table) pins `Font(monospace=True)`.

---

## 5. Where fonts live: `Style.font`

Text already travels through the framework as `(text, Style)`. A font is one
more optional facet of a Style, alongside `fg` / `bg` / `attr`:

```python
@dataclass(frozen=True)
class Style:
    fg: Color | None = None
    bg: Color | None = None
    attr: TextAttribute = TextAttribute.NORMAL
    font: Font | None = None     # None -> GUI: proportional UI font; TUI: base grid
```

Widgets opt in locally:

```python
Label("Welcome", Style(font=Font(size=28, weight=FontWeight.SEMI_BOLD)))
Label("body text", Style(font=Font()))            # proportional UI font on GUI
Label("code", Style(font=Font(monospace=True)))   # monospaced on GUI
Label("plain")                                     # GUI default (proportional)
```

`TextAttribute.BOLD` / `ITALIC` continue to work and compose with a font (the
stronger of attribute-bold and `font.weight` wins; either italic source makes
it italic).

---

## 6. Capabilities and the fallback seam

Two new capability flags:

- `fonts` — the backend honors real font faces, sizes, weights, and slants.
- `proportional_text` — the backend can render variable-advance text (no
  character grid) and therefore measures text widths that are not the column
  count.

```
PROFILE_TUI:         fonts=False, proportional_text=False
PROFILE_GUI_WEB:     fonts=True,  proportional_text=True   (→ desktop, mobile)
PROFILE_GAME:        fonts=True,  proportional_text=True
```

The font policy lives in **one place** — the Panel/DrawContext layer
(`_resolve`) — so widgets and backends both stay simple. That one seam does two
symmetric things, depending on the backend's capabilities:

```
if style.font is None and caps.supports("proportional_text"):
    font = Font()        # GUI default: text without a named font reads native
                         # (proportional), not the monospaced base grid font
elif style.font is not None and not caps.supports("fonts"):
    if font.weight >= SEMI_BOLD:  attr |= BOLD
    if font.slant is ITALIC:      attr |= ITALIC
    drop font            # face/size/proportional simply do not exist here
```

So a `proportional_text` backend sees `Font()` for unstyled text (and any
explicit `font` intact), while a backend that lacks `fonts` sees `None` (its
one terminal font, with weight/slant folded to attributes). No widget ever asks
"does this backend have fonts?". The substitution changes only glyph rendering;
the base unit is still grounded in the backend's monospaced `base_font` (§3),
which never reads a Style.

---

## 7. Font size reshapes the layout only on explicit opt-in

The layout system (§3) sized the pane. A *decorative* font size is **visual
emphasis inside that pane**, not an implicit request for more space. So on GUI:

- Text renders at the requested point size.
- Decorative text taller or wider than its pane clips at the pane edge,
  exactly like any other overflow — the same way an over-long string clips.
- A widget that wants its big title to fit asks the *layout system* for the
  room (`Item(title, size=3, ...)` or a `min_px` hint), never the font system.

What font size must **not** do is reshape the layout *implicitly* — every style
tweak silently reflowing the tree. But a widget whose size genuinely *is* its
content may reshape *explicitly*: it opts into intrinsic sizing
(`Item(widget, size="content")` or a `min="content"` floor) and reports a
measured length from its own `measure` (`docs/layout_system.md` §6). A button
measures its label, a message area its line count. The measurement may consult
a font, but it crosses into the layout as a plain number — the layout system
never reads the font, and a *per-Style* font never grounds the base unit (only
the base grid font does, §3).

This keeps the single source of truth for geometry (the layout system), lets
font metrics influence size only through a deliberate, per-widget door, and
preserves the clipping/hit-testing math for everything that did not opt in.

---

## 8. Measuring text

Proportional text cannot be laid out by counting characters, so a widget that
centers, right-aligns, or wraps proportional text needs to ask how wide a run
is. One method, resolved by the backend, returned in the **pane's own unit
(base units; fractional on GUI)** so a widget mixes it freely with pane sizes:

```python
DrawContext.measure_text(text, style=DEFAULT_STYLE) -> float   # width in base units
Backend.measure_text(text, style=DEFAULT_STYLE) -> float
```

- Default / whole-unit backends: `len(displayed columns)` — exact and cheap.
- GUI with a proportional or sized font: native text measurement, divided by
  the base unit width, so the result stays in the shared base unit. (The
  divisor is the base unit width — the base grid font's advance, §3 — so a
  proportional run's width is expressed as a multiple of the base unit, the
  same unit pane sizes use.)

This is the same hook intrinsic sizing uses (`docs/layout_system.md` §6): a
widget sized to its text calls `LayoutContext.measure_text` from inside its
`measure`. Both contexts hand the backend the style *after* the font fold of
§6 (`panel.fold_font`), so a `measure` and the `draw` that follows it see the
same face: a style naming no font measures as the proportional UI font on a
GUI, exactly as it is drawn.

A widget that only ever uses the base monospaced font can keep counting
characters and never call this; it exists for widgets that opt into real
fonts.

### Keeping widths across frames: `measure_epoch`

```python
DrawContext.measure_epoch -> int
```

A widget that measures a whole list once and keeps the widths (a file
list's column widths) must know when they went stale. `measure_epoch`
changes whenever `measure_text`, `measure_line_height` or `font_metrics`
may answer differently, and never while they cannot. It moves when the
backend rebuilds its fonts (`set_base_font`, and on Windows the window
moving to a monitor with another DPI) and when `text.set_wide_chars`
changes the widened set. Key what is kept on it and compare for equality;
the number means nothing on its own.

The value a draw reads belongs to the fonts that draw uses: a backend moves
it on the UI thread, before the RESIZE and redraw that follow a rebuild. A
backend whose measures depend on the text alone (a character grid) never
moves its share, so there only `set_wide_chars` changes it.

Probing a few widths (`measure_text(" ")`, `"W"`) to notice a change is what
this replaces: a probe can stay the same while other widths move, as whole
pixel advances do from one size to the next.

**Vertical companion — `measure_line_height`.** Width is not the only metric a
font carries: a taller proportional or sized font also needs more *vertical*
space per line. A widget that stacks lines (a wrapped `TextBlock`) asks for its
row pitch the same way it asks for width — through the backend, in base units —
so it never reads a font:

```python
DrawContext.line_height(style=DEFAULT_STYLE) -> float          # row pitch in base units
LayoutContext.measure_line_height(style=DEFAULT_STYLE) -> float
Backend.measure_line_height(style=DEFAULT_STYLE) -> float
```

- Default / whole-unit backends, and both default faces on GUI (the base grid
  font and the default UI font at the base size): `1.0` — the base unit *is*
  their shared line box (§3.1), so ordinary text is unchanged.
- GUI with a real per-Style font: the font's line height (ascender − descender
  + leading), rounded up to whole device pixels, divided by the base unit
  height. A multi-line widget advances each row by this pitch in `draw` and
  reserves `line_count × pitch` in its `measure`, so a 18pt run does not overlap
  the row below it.

One more consequence on the draw side: because a proportional glyph is **not**
one base unit wide, `DrawContext.draw_text` must not slice a flow run to
`ceil(width)` columns the way it does grid text — that would drop trailing
glyphs that still fit. Flow text (a resolved `style.font`) is handed to the
backend whole and trimmed by the pane clip rect at the exact pixel edge; only
base-grid text is column-sliced.

---

## 9. Backend responsibilities

**TUI (curses):** nothing new to render. The Panel has already folded any
font into `attr`, so the backend keeps drawing as it does today. `fonts` and
`proportional_text` are False; `measure_text` is the default column count.

**GUI (macOS, Windows, future Canvas/GTK):**

- Resolve a `Font` to a native font object (family, size, weight, slant,
  monospaced vs. proportional), with caching keyed by the resolved request.
- Render base-font text (`font is None`) on the base unit grid as today — this
  keeps monospaced widgets (lists, tables) column-aligned.
- Render any real `Font` (a face, a size, or `monospace=False`) with the
  font's **natural advances** from the run origin; the pane clip trims it.
  This is where the GUI "no text grid" behavior lives.
- Implement `measure_text` for the proportional path.

A helper distinguishes the two render paths: a run is grid-aligned only when
it carries no distinguishing font request (the base monospaced font); anything
else flows.

#### What may share one draw call

Placing every glyph in its own call is always correct and always slowest, so
the grid path batches: a contiguous run of glyphs goes out as **one** string,
positioned by the text engine's own advances (macOS corrects the base face's
advance to the rounded-up base unit with a constant kern; the web emits one
`fillText` per cell). Windows does what macOS does with DirectWrite's character
spacing (`IDWriteTextLayout1::SetCharacterSpacing`, trailing = base unit −
advance): a run is one cached text layout and one `DrawTextLayout`; a run whose
clusters the face does not advance evenly (a fallback glyph) is refused and
drawn one `DrawText` per glyph, as before.

Batching is sound **only for glyphs the resolved face advances by exactly one
base unit**, and that is narrower than "display width 1". Two ordinary kinds of
text break it, and both must be split out and drawn alone at their column:

- a glyph the base face **lacks**, supplied by the fallback at *its* advance —
  U+2661 ♡ and U+2605 ★ come from Noto CJK at 12.0 against a 7.2 grid, and
  halfwidth katakana at 6.0;
- a glyph the base face **has**, at a non-column advance — U+25B6 ▶ is
  double-advance in Noto Sans Mono.

Neither is East Asian Wide, so `display_width` reports one column for both and
only the *face* knows otherwise: the test is a measured advance, not glyph
coverage (coverage catches the first kind and misses the second). Get it wrong
and a single ♡ in a log line slides every character after it off the grid,
which is exactly what the column-counted wrap, `measure_text`, and mouse
hit-testing all assume cannot happen.

Splitting a glyph out fixes the *columns*, not the glyph: it was still drawn
for a wider box than the grid gives it, so its ink can cross into the
neighbouring cell (♡ is inked 10.2pt against an 8pt column). So a solo glyph is
also **seated** — a horizontal-only transform, baseline and every vertical
metric untouched.

The seating is deliberately the *smallest* correction that works, because where
a glyph sits inside its box is usually designed and must not be second-guessed:

- ink that already fits is left exactly as the face drew it — U+3002 。 hugs the
  left of its em on purpose, U+300C 「 the right, and a CJK ideograph's slack
  inside a two-column slot is the face's own side bearing;
- ink that overhangs an edge is nudged the minimum distance back inside
  (U+25B6 ▶ again: narrow ink parked to the right of a double-wide advance, so
  it needs a shift and no scaling at all);
- only ink genuinely *wider* than the cell is scaled down, by exactly the ratio
  that makes it fit.

Wide (2-column) glyphs are drawn alone for the same reason and already were;
they go through the same seating, which for a well-fitted ideograph is a no-op.

**Where the seating runs.** macOS does it in the backend, from Core Text ink
bounds. The web *cannot*: a solo glyph may be drawn from the browser's own
fallback stack, and the font tables the Python side reads carry advances only,
no ink — so the backend marks each solo cell with the cell width to seat it in
and the client does the measuring (`measureText`'s `actualBoundingBox*`) and the
transform. That is the one piece of layout the "dumb pixel replayer" client owns,
and only because the measurement is not available anywhere else. Windows draws
one glyph per call and does not seat yet; its solo glyphs still spill.

### 9.1 CJK fallback and the shared baseline

The bundled Noto CJK JP face is a **fallback layer**, never the primary/base
face, so the Latin base unit and line pitch stay bit-identical (§8). One rule
governs where mixed-script text sits vertically, and every GUI backend must
honor it:

> **A run's baseline is `y + (primary font's ascent)`, independent of the run's
> content** — or, for a default face, `y + (the shared ascent)` (§3.1). Fallback (CJK) glyphs align to that baseline; being taller, they
> extend *above* the primary font's line-box top and slightly below its
> baseline — exactly the CSS "strut" model, where the line box comes from the
> element's own font and taller inline glyphs overflow it.

This invariant is what lets two runs on the same row (a file name and its
adjacent `<DIR> … date` column) share one visual baseline, and what keeps a
label from jumping when its text changes from Latin to Japanese. It is
content-independent **by requirement**, not incidentally.

The backends realize it differently:

- **Web** / **macOS** get it for free: the browser's `@font-face` fallback and
  Core Text's cascade both align fallback glyphs to the *primary* font's
  baseline. No extra work.
- **Windows** must correct for a DirectWrite quirk. `DrawTextLayout` sizes a
  line to the **tallest run actually present**, so a run with a CJK range would
  get `baseline = y + cjk_ascent` — dropping the *whole* run (Latin included)
  below a pure-Latin run by `cjk_ascent − primary_ascent`. The same happens for
  any glyph DirectWrite takes from a system fallback face (Segoe UI Symbol /
  Emoji for `⧸` or `🇺🇸`, crftwr/xefm#788). The backend reads the laid-out
  line's own `GetLineMetrics().baseline` and moves the run so that baseline lands
  where the run's baseline belongs. It does not need to know which face
  fallback picked. The result is the same content-independent baseline the
  other backends produce; the shift is *removing* DirectWrite's content
  dependence, not adding one. (`SetLineSpacing(UNIFORM)` would be the direct
  "strut" knob, but it only partially overrides the tallest-run baseline, so the
  metric-based origin shift is used instead.)

The **grid** path anchors CJK the same way per cell: each wide glyph is drawn
in its embedded-CJK format nudged up by the same `primary_ascent − cjk_ascent`,
so grid and flow agree and columns stay aligned.

#### Bold on a Regular-only fallback

The bundled CJK faces ship **Regular only**, so a bold run's Japanese has no
real bold face to reach and the weight must be synthesized. Every platform can
do this; the trap is that **naming a face precisely enough also tells the
platform not to bother**. Issue #238 was that trap, hit twice, by two different
mechanisms — the symptom identical in both: bold Japanese rendering at exactly
regular weight (ink 1.000x) while the Latin beside it in the same run thickened.

- **macOS** — `_with_cjk_cascade` names the fallback by *family*, which bypasses
  the trait matching Core Text's own default cascade would have done, so the
  face comes back Regular and Core Text synthesizes nothing. The backend
  emboldens the run itself with a stroke (`NSStrokeWidthAttributeName`) applied
  **per range** — only to `text.is_cjk` characters, since the Latin in the same
  run already carries a real bold (stroking it too would double-embolden it) and
  emoji come from the OS cascade.
- **Web** — the CJK `@font-face` declared `font-weight: 400 700`. A range claims
  the face already *covers* 700, so the browser finds an exact match and has
  nothing to synthesize; it drew the Regular outlines. Declaring a single `400`
  restores the synthesis (measured in Chrome: 1.000x → 1.124x). Family selection
  is by glyph coverage, not weight, so the missing 700 never pushes Japanese out
  to a system font.
- **Windows** — `_create_cjk_text_format` asks the custom collection for weight
  700 and relies on DirectWrite's algorithmic bold simulation for a family with
  no bold member. Not reproduced on a Windows machine, so unlike the two above
  this one is reasoned from the API contract rather than measured.

Whatever does the emboldening, **advances must not move**: a stroke is painted on
the glyph outline in place, and the browser's synthesis likewise measured
240.00px at both weights. That is what keeps the column grid, wrapping, and every
`measure_text` caller exact — measurement never sees the synthesis at all.

The macOS stroke is sized to **match a real Japanese bold, not a Latin one**: it
thickens a stem by 2.40% of the em, against +2.39% for Hiragino Kaku Gothic ProN
W3→W6 and +2.48% for YuGothic Medium→Bold. Matching the *Latin* face's own
regular→bold delta (+6.21%) would be wrong — a kanji packs many more strokes into
the em, and thickening one that far closes the counters of dense glyphs (鬱, 議)
into a blot at UI sizes.

It is gated on the bundled cascade actually being installed. Without it the
cascade call is a no-op and Core Text's default cascade resolves Japanese against
the requested font's traits — picking a real bold system face on its own, which
synthesizing on top of would double-embolden.

---

## 10. Public API surface (additions only)

```
puikit.font:    Font, FontWeight, FontSlant, grid_aligned, default_face (§3.1)
puikit.Style:   + font: Font | None
puikit.Backend: + measure_text(text, style) -> float
DrawContext:    + measure_text(text, style) -> float
capabilities:   + fonts, proportional_text
```

No existing signature changes; `Style.font` defaults to `None` so all current
code and tests render identically.

---

## 11. Validation

- Widget tests run against TUI and GUI capability profiles (existing
  `MemoryBackend` pattern): assert that a font folds to bold/italic attributes
  under the TUI profile and is preserved under the GUI profile.
- `measure_text` returns the column count on whole-unit backends.
- macOS-only tests (skipped elsewhere) cover font resolution/caching and the
  grid-vs-flow render-path decision.
- A `Fonts` page in `demo_catalog` showcases weights, slant, families, and
  proportional vs. monospaced text — full on GUI, degraded on TUI.

---

## 12. Open questions

1. **Weight folding threshold on TUI** — fold `>= SEMI_BOLD` to bold (current
   proposal), or only `>= BOLD`?
2. **Named family + weight on GUI** — for an installed family, how hard should
   we push synthetic weights/italics when the family lacks that face? Proposal:
   best-effort via the platform font manager, accept the native fallback.
3. **`measure_text` unit** — base units (proposed, keeps one vocabulary) vs. pixels
   (more natural for proportional, but reintroduces a second unit for widgets).
4. **Base GUI font configuration** — *resolved.* The base font is named with
   the `Font` descriptor (§4) and passed to the backend constructor
   (`MacOSBackend(base_font=Font(...))`); the `Font` type and
   `Backend.resolve_font` are implemented. The base unit's pixel size is
   **derived** from that base font's glyph box — `base font → base unit` — and
   scales with its size. This is well-defined because the base font is
   monospaced. *Per-Style proportional fonts never affect the base unit* (the
   font-independence that matters); only the base grid font grounds it. Full
   per-Style proportional rendering on widgets (`Style.font`) remains the open
   draft.
