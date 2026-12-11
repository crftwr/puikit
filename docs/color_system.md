# PuiKit Color & Legibility — Design

Status: **implemented.** A theme states the colors it *wants*; the draw layer
*guarantees* they stay readable on whatever background they land on, on every
theme, without a widget ever hand-tuning a color per theme.

- **`puikit.color`** — the perceptual color math: APCA contrast (`apca_lc`,
  `max_achievable_lc`), OKLab/OKLCh conversion, and the two primitives
  `legible_ink` (adjust a foreground to a background) and `ensure_text_headroom`
  (adjust a background so a foreground is possible).
- **`Panel.auto_ink`** (default **off**) + **`DrawContext._text_style`** — the
  one seam every text run crosses; when on, each run is lifted to a weight-aware
  legibility floor against its own resolved background.
- **`DrawContext.ink()`** — the explicit form, for a widget that paints its own
  fill and picks a foreground against it; **`draw_text(..., ink=False)`** — the
  opt-out, for text whose palette a widget owns deliberately (syntax colors).
- **`derive_theme`** — the recipe layer: the status surface is derived through
  `ensure_text_headroom`, so a mid-luminance accent that can't bear text is
  deepened just enough, while vivid accents are untouched.

This document is the single reference for how PuiKit keeps text legible. It
follows the framework rule: a widget or theme states *intent* (a semantic
color), and the Panel/color layer decides *how* to render it legibly per theme —
apps never branch on which theme is active.

---

## 1. The problem this solves

A theme is a set of colors chosen to look good **together on one background**.
The moment there are several themes — a dark one, a light one, one with a vivid
accent — a color picked as a constant starts failing:

- A directory name painted in the **accent** reads fine as bright blue on a
  near-black surface and nearly vanishes as the same blue on the dark surface it
  was tuned against (blue has low luminance; blue-on-black is the classic
  low-contrast trap).
- A **status bar** that is the raw accent carries text that is legible over a
  blue accent and **invisible** over a light-purple one — no foreground, black
  or white, has enough contrast on a mid-luminance fill.
- A **diff band** or **search highlight** hardcoded as a dark tint reads correct
  on a dark theme and as a **dark smear on a light theme**.

Every one of these is the same fact: **contrast is a property of a
(foreground, background) *pair*, not of a color.** A static palette cannot
guarantee it, because the palette author does not know which background each
color will actually land on, on which theme. The system below computes the
missing half at the moment both halves are known — draw time — and, where the
background itself makes legibility impossible, fixes the background in the theme
recipe instead.

---

## 2. The metric — APCA, not WCAG 2

Legibility is measured with **APCA** (the Accessible Perceptual Contrast
Algorithm, SAPC 0.1.9 constants), not the WCAG 2 contrast ratio.

WCAG 2's ratio is **polarity-blind and wrong in dark mode**: it systematically
over-rates light-text-on-dark, the exact case every dark theme lives in, so a
pairing it calls "AA pass" can read poorly and one it fails can be fine. APCA is
**polarity-aware** (light-on-dark and dark-on-light are different formulas) and
tuned for self-luminous displays.

`apca_lc(text, bg)` returns a signed **lightness contrast Lc**, roughly
−108…+106: positive is dark-on-light (normal polarity), negative is
light-on-dark (reverse). Only the *magnitude* is compared to a target; the sign
just reports polarity. Y (screen luminance) uses a plain 2.4 exponent — APCA's
own transfer function, deliberately not the piecewise sRGB EOTF.

The target levels, from APCA's readability guidance (`puikit.color`):

| constant | Lc | use |
|---|---|---|
| `LC_MIN_NONTEXT` | 45 | spot/decorative text, disabled labels, deliberately dim |
| `LC_LARGE` | 60 | large or **bold** UI text — headers, footers, status bars |
| `LC_BODY` | 75 | body / content text — list rows, file names, columns |
| `LC_PREFERRED` | 90 | dense or fluent-reading body text |

`max_achievable_lc(bg)` returns the best `|Lc|` **any** ink can reach on a
background (pure black or white, whichever is farther). It is the hard ceiling:
if a target exceeds it, no foreground can satisfy it and the *background* must
change (§5, §7).

---

## 3. The color space — OKLab / OKLCh

When a color must be moved to hit a contrast target, it is moved in **OKLab**, a
perceptually-uniform space, not raw sRGB. The point is to change a color's
**lightness** while preserving its **hue and chroma**: a directory blue that is
too dim is raised toward legibility and stays recognizably blue, rather than
washing to pale gray the way an sRGB lerp toward white would.

`rgb_to_oklab` / `oklab_to_rgb` are Björn Ottosson's transforms (standard
piecewise sRGB EOTF on the way in). `oklab_distance` is the Euclidean ΔE, used
to measure how far an adjustment moved a color — smaller means more of the
designer's intent was preserved.

---

## 4. The two primitives

Both live in `puikit.color`, are pure functions, and are **floor-only**: a color
that already meets its target is returned unchanged, so a theme's designed colors
are kept everywhere they already read and touched only where they would fail.

### 4a. `legible_ink(ink, background, target=LC_BODY)` — fix the foreground

Returns `ink` if it already clears `target` on `background`. Otherwise it blends
`ink` in OKLab toward whichever pole (white/black) the background is farther
from, stopping at the **minimum** move that reaches the target — hue preserved,
chroma spent only as far as needed. Contrast is monotonic along that blend, so a
short binary search nails it. If the background physically can't support the
target (`max_achievable_lc < target`), it returns the best-effort pole — the
caller should read that as "fix the background," not a legible result.

`legible_ink` is `lru_cache`d: across a frame there are only a handful of
distinct `(ink, bg, target)` triples, so per-row redraws are effectively free.

### 4b. `ensure_text_headroom(bg, toward, target, *, margin=3)` — fix the background

The complement. Where `legible_ink` adjusts a foreground to a fixed background,
this nudges a *background* just far enough that *some* foreground becomes
possible on it — for the case a background is itself too mid-luminance to bear
legible text. `bg` is blended toward `toward` (normally the theme background, so
the move is **polarity-correct**: a dark theme deepens the color, a light theme
lightens it) by the smallest amount that reaches `target + margin`. Floor-only.

The division of labor: **`legible_ink` extracts the maximum a background allows;
`ensure_text_headroom` guarantees a background allows enough.** They meet at
`max_achievable_lc` — the moment `legible_ink` would fall short is exactly the
moment `ensure_text_headroom` is needed.

### 4c. `ensure_fill_distinct(fill, surfaces, min_de, *, text, text_lc=LC_LARGE)` — keep a mark visible

A fill that marks something — a selection — is derived against one background
but drawn on several: a list's selection on the page and inside a popup, a text
selection on the page and inside an input. This moves `fill` toward white or
black, whichever reaches `min_de` (OKLab ΔE) from every one of `surfaces` in the
smaller move, and no further than keeps `text` at `min(its Lc now, text_lc)` on
it. Floor-only; a fill that cannot get there within the text floor gets as far
as it can.

---

## 5. The three layers

Legibility is produced by three layers, each stating intent one level up:

1. **Palette** — a `Theme`'s semantic colors (`text`, `muted_text`, `accent`,
   the `surfaces`). This is the only thing a theme author hand-picks: the hues
   they *want*. See `docs/interaction_states.md` §5 for the control palette.

2. **Recipes** — `derive_theme` (§7) expands the palette into the full set of
   surfaces and states, and where a derived background must carry text it is run
   through `ensure_text_headroom`. This is where a background is *made* able to
   bear text.

3. **Auto-ink** — at draw time (§6), every foreground is lifted to a floor
   against its own resolved background. This is where a foreground is *made*
   legible on whatever it landed on.

Layers 2 and 3 are coupled by the ceiling: **auto-ink can only reach the
contrast a background physically allows**, so a text-bearing background must be
given headroom by the recipe layer first. A background that carries no text (a
pure divider) needs none.

---

## 6. Auto-ink at the draw seam

`draw_text` funnels every run through `DrawContext._text_style`; `measure_text`
does not, so inking changes rendering only, never measurement. When
`Panel.auto_ink` is set (default **off**, so existing apps render unchanged),
`_text_style` — after resolving the run's default foreground and its opaque
background — lifts the foreground with `legible_ink` to a **weight-aware
target** (`_auto_ink_target`):

- `DIM` → `LC_MIN_NONTEXT` (45): deliberately de-emphasized, kept faint but not
  invisible.
- `BOLD` → `LC_LARGE` (60): bold/large text needs less contrast to read.
- otherwise → `LC_BODY` (75).

It is skipped when there is no concrete background — including a **transparent
fill**, where the glyphs land on whatever a widget painted underneath and that
widget owns the contrast (a list's cursor row that strokes an outline over a
fill, say). Turning it on is one line: `panel.auto_ink = True`.

**Translucent surfaces.** Where the backend draws surface fills translucently
over a scene (`set_surface_opacity` below 1 with `has_wallpaper`), a fill is not
seen as its declared colour: a white chrome bar at 0.6 over dark water reads as a
mid gray, and text inked for white came out faint on it. Auto-ink then inks the
run against the declared fill as before, and floors that result again against
the fill *as seen* -- mixed toward the theme's page background (the backdrop a
scene is drawn over) by `1 - opacity` -- with the declared fill still picking the
polarity (`legible_ink(..., pole_from=fill)`): text on a light bar stays dark and
goes as dark as the gray needs, to black if it cannot carry the target. The
second pass only ever strengthens the first. The scene behind is an estimate,
and on a dark fill it is darker than a bright patch of scene, so judging by it
alone would loosen light-on-dark text; with the floor, a dark translucent bar
inks exactly as an opaque one. APCA alone would turn it white there, which then fails over a bright
patch of the scene. The base layout and cover layers composite this way; a
floating overlay (dialog, menu) draws in an opaque group and is inked for its own
fill. A dark surface mixed toward a dark page barely moves, so light-on-dark text
is unchanged.

Two explicit escape hatches sit alongside the automatic path:

- **`ctx.ink(color, *, on=None, target=LC_BODY)`** — the manual form. A widget
  that paints its own local fill (a selection tint, a highlight) passes that fill
  as `on` so its text contrasts against what is actually behind it, not the pane
  default. Same floor-only `legible_ink` underneath.
- **`ctx.draw_text(..., over_fill=True)`** — the widget has already filled the
  run's background with `style.bg` (a code block's row-wide panel, a table band).
  Auto-ink still judges against that colour, but a compositing backend does not
  paint it again behind the glyphs: over a translucent surface a second coat made
  the text's box visibly denser than the rest of the fill. A run drawn with the
  bg of a fill *this context* painted under it (a viewer's header bar, then its
  title in the bar's colour) is treated so without the flag; the same bg where
  nothing was filled (an inline code span) still paints its own box. That box,
  like any text run's background, composites at the surface opacity on macOS and
  Windows, so an inline span and a code block's row read as the same panel.
- **`ctx.fill_mark(x, y, w, h, color)`** — fill a *mark* (a selection, a search
  hit) behind text drawn over it in that colour. Over a scene it keeps
  `MARK_OPACITY` (0.95) instead of fading with the surfaces, which would let a
  bright patch of scene swallow it; elsewhere it is a plain fill. The selectable
  text widgets, `LogView`, `JsonView`, `TextEdit` and `MarkdownView` draw their
  selections with it. `ctx.surface_opacity` tells a widget how much scene shows
  through its fills, for a mark that wants to be firmer there.
- **`ctx.draw_text(..., ink=False)`** — opt a run *out* of auto-ink entirely, for
  text whose palette a widget owns deliberately and does not want normalized: a
  syntax highlighter, a color legend. See §8 for the polarity-conditional pattern
  that uses it.

---

## 7. The recipe layer — `derive_theme`

`derive_theme` builds a full `Theme` from a small palette — background,
foreground, muted, accent, surface, selection, and an optional **`accent2`**
(a secondary hue, defaulting to the accent); every other color is a
lighten/darken/blend of these. This is the **recipe seam**: a theme keeps the
defaults it likes and re-derives any field with its own expression over the
palette. `mix` and `lift` are exported for exactly that.

The two chrome bars are separate surface roles — a global **`status`** bar and a
per-pane **`footer`** — and both *default* to the accent. A theme overrides
either through a `surfaces=` override, so its bars can be anything expressible
over the palette:

```python
# accent status bar, but a neutral gray footer
derive_theme(**palette, surfaces={"footer": mix(background, foreground, 0.16)})

# both bars an 80/20 blend of the background and the secondary accent
derive_theme(**palette, accent2=cyan,
             surfaces={"status": mix(background, accent2, 0.20),
                       "footer": mix(background, accent2, 0.20)})
```

Whatever recipe a theme names, `derive_theme` runs a **headroom pass last** over
the text-bearing bars:

```python
for role in ("status", "footer"):
    surfaces[role] = ensure_text_headroom(surfaces[role], background, LC_LARGE)
```

So a bar that lands mid-luminance — a light-purple accent, or an accent2 blend —
is deepened toward the background just enough to bear chrome text, while a bar
that already has the headroom (a vivid accent, a dark blend) is left exactly as
the recipe drew it. **A theme picks the look; the recipe layer guarantees it's
legible** — the recipe author never has to check contrast by hand.

A **fill pass** follows it, over the selection fills: `selection_active_bg` /
`selection_bg` and `selection_inactive_bg` against the page, the popup and the
raised surface; `text_selection_bg` and `text_selection_inactive_bg` against the
page and the input face (`control_bg`). Each goes through `ensure_fill_distinct`
with `FILL_MIN_DE` (0.10), or `FILL_MIN_DE_INACTIVE` (0.07) for the inactive
ones, which are meant to be the quieter cue. It exists because
`mix(background, foreground, 0.18)` — the inactive list fill — lands at about a
popup's own shade on most dark palettes, and an unfocused list in a dialog showed
no selection at all (puikit#187).

The same primitive applies to any background an *app* derives itself. A file
manager's selection fill — the pane background tinted toward the accent — lands
mid-luminance on a light theme and can't carry a row's body text; running it back
through `ensure_text_headroom(tint, background, LC_BODY)` nudges it toward the
background just enough, a no-op on the dark themes where the tint already has
headroom.

---

## 8. Using it — an app author's guide

**Turn it on and tag surfaces.** Set `panel.auto_ink = True`, build the theme
from `derive_theme`, and tag panes with `hints={"surface": role}` so each run
inherits a real background. That alone makes chrome, lists, logs, dialogs, and
menus legible across every theme — the colors a widget already states are lifted
where needed and left alone where they read.

**When to reach for `ctx.ink`.** Only when a widget paints its *own* fill and the
text sits on that fill rather than the pane background — pass the fill as `on`.
The classic case is a selected/highlighted row: the text must contrast against
the tint, not the surface under it. (If the fill is transparent and the glyphs
land on a stroke/outline below, let auto-ink skip it — the widget owns that.)

**When to reach for `ink=False`.** When a run's exact color *is* the design and
must not be normalized — chiefly **syntax highlighting**. The recommended pattern
is a **polarity-conditional** exemption rather than a blanket one: a syntax
palette is tuned for one polarity, so keep it exact on a matching theme and let
auto-ink re-tone it on the opposite one —

```python
# a dark-tuned syntax palette: exact on dark themes, auto-inked on light ones
ctx.draw_text(x, y, token, Style(fg=color, bg=bg),
              ink=is_light(bg) or color is None)
```

so comments stay recessive as designed on a dark theme, and the same palette is
darkened (hue preserved) to read on a light one.

**Deriving theme-adaptive backgrounds.** A band or highlight that carries a
semantic tint (diff delete/insert, a search match) should be a **blend of the
content background toward a hue**, not a fixed constant — `mix(content, hue, t)`
adapts automatically (a dark band on a dark theme, a pastel one on a light one).
If it will carry text, pass it through `ensure_text_headroom`.

---

## 9. Boundaries — what it does not do

- **Auto-ink is a floor, not a designer.** It guarantees a minimum contrast; it
  does not invent a good palette. Hues, the accent, the muted "comment" gray are
  still design decisions — the floor only stops them from failing.
- **It preserves hue, not the exact color.** A lifted color shifts in lightness
  (and, near the gamut edge, chroma). Where the exact color matters, use
  `ink=False`.
- **It cannot beat the ceiling.** On a background whose `max_achievable_lc` is
  below the target, `legible_ink` returns the best available and the result still
  falls short — that is the recipe layer's signal (§4b, §7), not a bug.
- **It is opt-in.** `Panel.auto_ink` defaults off; a puikit app renders exactly
  as before until it turns the guarantee on.

---

## 10. Terminals with fewer colors — `PUIKIT_COLOR_DEPTH`

The VT backend sends every color as 24-bit SGR (`38;2;r;g;b`). A terminal that
does not implement it does not ignore it: macOS Terminal.app before macOS 26
reads `r`, `g` and `b` as SGR codes of their own, so a theme comes out as stray
colors with its backgrounds gone (checked on macOS 14; macOS 27's Terminal.app
shows 24-bit color). For such a terminal the user sets:

```bash
PUIKIT_COLOR_DEPTH=256   # the xterm 256-color palette (macOS 14/15 Terminal.app)
PUIKIT_COLOR_DEPTH=16    # the 16 ANSI colors (the Linux console)
```

Unset, or `24`, the output is exactly what it always was.

**Nothing is detected.** `TERM` and `COLORTERM` are wrong in both directions
too often to act on: many 24-bit terminals set no `COLORTERM`, and SSH forwards
only `TERM`, so a remote session cannot tell Terminal.app from iTerm2. A guess
would lower the colors of terminals that show them fine today, for the sake of
a few that do not. So only the user's setting changes the depth. Over SSH, set
it on the remote side (in the shell profile, or forwarded with `SendEnv` /
`AcceptEnv`).

**How colors are mapped** (`puikit/backends/_vt_color.py`):

- **256** uses only indices 16-255, the 6x6x6 cube and the gray ramp, whose RGB
  values are fixed by convention. Indices 0-15 are left out: a terminal profile
  redefines them, so aiming at one gives whatever the profile holds. The nearest
  index is chosen in OKLab with hue and chroma counted four times as much as
  lightness, so the dark, muted blue of a selection keeps a hue rather than
  landing on the gray beside the gray surfaces around it.
- **16** uses the ANSI colors, judged by xterm's default palette. The colors
  actually shown are the profile's, so this is a best effort.
- At either depth a cell whose text and background differ never gets one index
  for both: the text moves to the nearest other index on the same side of the
  background (lighter or darker), so it stays readable. Block elements (half
  blocks, shades) are exempt, because both of their colors are areas: a
  drop-shadow band's page half must stay the page's color. Where the palette
  cannot tell the page from its shade (a very dark page at 16 colors), the
  shadow simply merges into the page.
- Colored underlines (SGR 58) are not sent at a reduced depth; the underline
  stays.

**What an app does.** Nothing is required: every color is mapped on the way
out. What the mapping cannot keep is a distinction finer than the palette:
surfaces that differ by a few steps of lightness in one hue (a header one shade
lighter than the pane) can land on one index. An app with themes made for
fewer colors can read `Backend.color_depth` (24, 256 or 16; @preview) and pick
one of them.
