# PuiKit Widget Catalog — Existing and Potential

Status: **part inventory, part design backlog.** The "Existing widgets"
section describes shipped widgets (`puikit/widgets/`). The "Potential widgets"
section is a backlog of ideas, each scored against PuiKit's design priorities —
it is *not* a commitment to build any of them.

This document exists to answer one recurring question: *do we add a new widget,
or is the need already met?* PuiKit's whole premise is that apps describe intent
and the framework resolves it across backends. A new widget is a new piece of
that vocabulary and a new thing to maintain on every backend forever. So before
adding one we ask the questions in §2.

---

## 1. Existing widgets

One implementation each, running unchanged on every backend.

| Widget | Module | Role |
|--------|--------|------|
| `Widget` | `base.py` | Base class: geometry, `measure`, draw, event, focus |
| `Container` | `container.py` | Groups children; layout host |
| `Label` | `label.py` | Single-line static text (opt-in `selectable`: drag-select + copy) |
| `TextBlock` | `text_block.py` | Multi-line static text with wrapping (opt-in `selectable`: drag-select + copy; a wrapped line copies as one line) |
| `Button` | `button.py` | Clickable, label-sized (intrinsic), `on_click` |
| `Checkbox` | `checkbox.py` | Boolean toggle |
| `RadioGroup` | `radio.py` | Mutually exclusive choice |
| `DropDown` | `dropdown.py` | Read-only selection; list opens as a `push_layer` popup. As wide as its longest option, measured in its face, unless `width` is given; a label that does not fit ends in "…" |
| `ComboBox` | `combo_box.py` | Editable drop-down: type-to-filter list + free text |
| `TextEdit` | `text_edit.py` | Single-line editable text; full IME/composition, mouse + keyboard selection, word-wise caret move/delete (Ctrl / Alt-Option), Cmd-Left/Right to the line ends and Cmd-Backspace deleting back to the start, clipboard copy/cut/paste. Scrolls horizontally keeping a few columns of text visible past the caret on either side, and pulls hidden text back in when an edit shortens the line. `mask="•"` makes it a password field (glyphs shown masked; copy/cut disabled); `placeholder="…"` shows muted text while the field is empty; `enabled=False` grays it out, and it takes no focus, keys or pointer |
| `TextArea` | `text_area.py` | Multi-line editable text: `TextEdit`'s editing (IME, selection, word motion, clipboard) over lines that soft-wrap at the field's width (at a space where one fits). Up/Down move by visual row keeping the column, and are left unhandled on the first/last row so a host can recall history; Home/End go to the row's ends, Ctrl+Home/End (Cmd+Up/Down) to the text's. Enter breaks the line, or with `submit_on_enter` submits - a line break is then Shift/Alt/Ctrl+Enter or Ctrl+J (a terminal's Ctrl+J arrives as Enter with `char="\n"`). Measures as tall as its wrapped text between `min_rows` and `max_rows`, then scrolls with a scrollbar; paste keeps line breaks |
| `ProgressBar` | `progress_bar.py` | Read-only determinate ratio bar |
| `BusyIndicator` | `busy_indicator.py` | Indeterminate activity spinner (`animation` fallback) |
| `Splitter` | `splitter.py` | Two panes with a draggable divider (drag to resize); `keep="first"` (or `"second"`) keeps that pane's length when the splitter is resized, as a sidebar does |
| `ListView` | `list.py` | Scrollable selectable rows; text by default (over-long rows clip, or elide with `ellipsis`/`elide_where`), or a widget per row via `row_factory`; `allow_no_selection` permits `selected == -1`, drawn with no highlight at all; `set_items(items, key=…)` refreshes the same list, keeping the selection by identity and the scroll offset; the row under the pointer is tinted a step off the pane it sits on (`hover=False` turns that off); `fill_bleed=True` runs a selected or hovered row's fill on into the margin on the list's sides, edge to edge of the pane, while its content keeps the margin; a selected widget row's own text is kept legible on the selection fill (auto-ink for that row, `hints["ink"]`, even with the Panel's `auto_ink` off) |
| `LogView` | `log_view.py` | Virtualized append-only stream; per-line color, wrap, drag-select + copy (a wrapped line copies as one line; a drag held past an edge keeps scrolling, so a selection runs past one screenful), tail-follow |
| `MarkdownView` | `markdown_view.py` | Scrolling read-only Markdown viewer; proportional prose + monospace/sized headings, clickable links (Tab / Enter from the keyboard; per-view `on_link` handler for any scheme), images; opt-in `selectable` (drag-select + copy as plain **and** rich HTML; a drag held past an edge keeps scrolling); opt-in `code_copy` (a Copy button at the end of each fenced code block's first line, a Tab stop; on hover on a vector backend); `focus_stop_kinds` says which stops a document has (`link`, `copy`), for a host's key hint; `update_source` replaces a document that grows (a streamed reply, a log) keeping the scroll, a selection in the unchanged part and the layout of the lines before the change, and with `follow_end` keeps showing the end while the reader stays there |
| `TreeView` / `TreeNode` | `tree.py` | Expandable hierarchical rows with indentation |
| `Tabs` | `tabs.py` | Title strip swapping a content pane |
| `MenuBar` / `MenuPopup` | `menu.py` | Widget-rendered menu fallback (non-`native_menus` backends) |
| `MessageBox` | `message_box.py` | Modal alert/confirm via `push_layer` (shadow + dim_below) |
| `ScrollBar` | `scroll_bar.py` | Backend-fixed-width thumb/track |
| `ScrollView` | `scroll_view.py` | Scrollable viewport; cycles focusable children |
| `ImageView` | `image.py` | Image on GUI; text/no-op fallback on TUI |
| `SceneView` | `scene_view.py` | Runs a render graph in the layout (@preview, #308; [`gpu.md`](gpu.md)): a GPU surface under the UI on macOS, fallback text elsewhere |
| `LayoutView` | `layout_view.py` | Demo host for the layout system |

---

## 2. How we decide whether to add a widget

In priority order. A "yes" to an earlier question usually means **don't** add a
new widget.

1. **Can existing flexibility already do it?** If the need is met by
   *configuring* an existing widget (a new hint, a style, a mode flag) or by
   *combining* existing widgets in a `Container`/layout, do that instead. A
   `SpinBox` is a `TextEdit` between two `Button`s; an "editable dropdown" might
   be a `DropDown` configuration rather than a new class. Prefer composition and
   configuration over a new entry in the vocabulary.
2. **Does it belong at the widget layer at all?** Some needs are really
   *layout/Panel* concerns (a resizable splitter mutates layout weights; a
   tooltip is a `push_layer` policy). Those may be better as Panel/layout
   features than as leaf widgets.
3. **Does it isolate a real backend-abstraction question?** The widgets worth
   building teach the framework something — a new capability-fallback path, a
   new intrinsic-sizing case, a drag interaction. If it exercises an axis we
   haven't, that's a point in favor.
4. **Does the first real user (xefm) need it?** A dual-pane file manager's needs
   (a splitter, a multi-column table) outrank speculative widgets.
5. **Is the new surface area worth the perpetual cost?** Every widget must be
   correct on TUI *and* every GUI backend, forever.

The rest of this document records candidate widgets and how they score against
these questions — especially question 1.

---

## 3. Potential widgets

### 3.1 High value — fill obvious holes

#### Slider
Continuous or stepped value chosen by dragging a thumb.
- **Existing flexibility?** No. No current widget represents a continuous value
  along a track.
- **Abstraction value:** High. Intrinsically sized on the cross axis (a
  backend-fixed track thickness, like `ScrollBar`) and weighted on the main
  axis. TUI draws `◄──●──►` and moves on arrow / `h`/`l`; GUI gives a draggable
  thumb with hover + `MOUSE_DRAG`. Good unification test for drag.
- **Verdict:** Strong candidate. Small, isolates one axis.

#### ProgressBar + BusyIndicator — **shipped**
Read-only ratio display, split into two intents instead of one widget.
- **Existing flexibility?** Partly — a determinate bar is close to a styled,
  non-interactive `Slider`. With no `Slider` yet, `ProgressBar` ships as its own
  small value-only widget (painted like `ScrollBar` — pill on vector backends,
  cell fills on a grid); a caption rides in a sibling `Label`.
- **Resolved:** the *determinate* and *indeterminate* cases were separated.
  `ProgressBar` carries a value (0..1); the indeterminate "busy but unmeasured"
  case became its own `BusyIndicator`, because only it needs the `animation`
  capability and a still-backend fallback — folding it into a value-bearing bar
  would have made the bar carry machinery it has no value for.
- **Abstraction value:** `BusyIndicator` is the clean `animation` test: it
  drives its own per-frame ticks via `panel.request_animation_ticks` on capable
  backends (GUI), and on a still backend (TUI) derives its frame from the wall
  clock — advancing on any other re-render — so it never branches on the backend.
- **Verdict:** Built as two widgets. Revisit folding the determinate bar into a
  `Slider(readonly=True)` mode if/when `Slider` lands.

#### SpinBox / NumberInput
Numeric entry with +/- steppers and clamping.
- **Existing flexibility?** **Largely yes** — this is `TextEdit` + two `Button`s
  in a `Container`, with numeric validation. The open question is whether the
  validation/clamping logic deserves a reusable class or stays app-side.
- **Abstraction value:** Low-moderate; stresses intrinsic width (sized to digit
  count) but introduces no new backend path.
- **Verdict:** Prefer composition first. Promote to a widget only if several
  apps re-implement the same stepper+validation glue.

### 3.2 Medium — real need, more design surface

#### ComboBox (editable dropdown) — **shipped**
Type-to-filter / free-text entry over a list.
- **Existing flexibility?** The call was whether to extend `DropDown` with an
  `editable`/`filter` flag or add a class. It shipped as its **own class** that
  *composes* the existing parts rather than re-deriving them: an embedded real
  `TextEdit` owns the editing (cursor, IME composition, horizontal scroll) and
  the floating list reuses `DropDown`'s `push_layer` popup pattern. A flag on
  `DropDown` would have grown that read-only control two divergent modes; a thin
  composing widget kept each part single-purpose.
- **Abstraction value:** Moderate but real — while the popup is open it is the
  modal layer, yet it *forwards* the editing keys back to the field underneath,
  so typing filters the list live (IME and free text included).
- **Verdict:** Built as a composing widget, not a `DropDown` mode.

#### Splitter / resizable pane handle — **shipped**
A draggable divider between two panes.
- **Existing flexibility?** The earlier verdict was "layout/Panel layer, not a
  leaf." It shipped instead as a **self-contained two-pane widget** (`Splitter`,
  a focus container hosting `first`/`second` plus a draggable handle) rather than
  an interactive mutator of the declarative layout's weights. The deviation was
  deliberate: a leaf split pane is reusable anywhere a widget goes (inside a
  list row, a dialog, a tab), needs no new Panel/layout vocabulary, and isolates
  the **drag** axis cleanly (`MOUSE_DRAG` → fraction, clamped to per-pane
  minimums). A layout-weight-mutating divider is still worth building later for
  splits declared in `set_layout`; the two can coexist.
- **Abstraction value:** High and directly xefm-relevant (dual-pane resize); the
  first widget to exercise drag.
- **Verdict:** Built as a leaf composite. Revisit a layout-level interactive
  divider separately.

#### Table / DataGrid
Multi-column rows with headers and per-column widths/alignment.
- **Existing flexibility?** Partly — `ListView`'s `row_factory` already makes
  each row an arbitrary widget, so a row of column widgets approximates it. The
  open question is whether column intrinsic-sizing/alignment is common enough to
  standardize rather than re-derive per app.
- **Abstraction value:** High; column intrinsic sizing is a meaty layout case.
  Directly relevant to xefm's name/size/date file list.
- **Verdict:** Likely build (xefm needs it), but explore "`ListView` + column
  layout helper" before a monolithic widget.

#### Tooltip
Hover-triggered transient popup.
- **Existing flexibility?** It's a `push_layer` + `hover` *policy*, not really a
  standalone widget. Consider a Panel-level tooltip hint on any widget rather
  than a `Tooltip` class.
- **Abstraction value:** Low-moderate; reuses layering + hover. Pure on `hover`
  backends; TUI no-ops or routes to a status line.
- **Verdict:** Pursue as a Panel hint, not a leaf widget.

### 3.3 Lower priority / defer

#### Rich text / Markdown — **shipped** (`MarkdownView`)
Inline mixed styles, links, flowing content.
- **Existing flexibility?** `TextBlock` wraps and `Style.font` carries per-run
  faces, but the missing piece was a **styled-run model** (intra-line mixed
  styles + link hrefs). `MarkdownView` introduces it and uses it to render
  Markdown: proportional prose vs. monospace code, per-level sized headings,
  block quotes/lists/rules, **fenced code** (continuous panel background, plus
  optional **Pygments syntax highlighting** when a language tag is present),
  GFM pipe **tables** (boxed with connected corner/tee/cross junctions, per-column
  alignment; rows separated by a per-row hairline on a vector backend and by a
  header fill + zebra stripes on a character grid, where a rule per row would cost
  a whole text row), **task lists** (`- [ ]` / `- [x]`), **clickable hyperlinks**
  (`Panel.open_url`, new `os_open` capability, clipboard fallback on TUI, a
  `pointer` cursor over a link's hit rect, `#heading` anchors scroll in-document;
  **keyboard links** — Tab / Shift+Tab step through them as internal focus
  stops, highlighted and scrolled into view, Enter follows one; and a per-view
  **`on_link(href) -> bool`** handler that sees every followed href first,
  whatever its scheme, so a host can give links in-app meanings and decline the
  rest to the built-in behavior),
  and **block images** (sized to aspect ratio via `aspect_extent`, alt glyph on
  TUI; a table cell that opens with an image renders it fitted to its column
  — the side-by-side screenshot table. A relative path resolves against
  `base_dir` — `from_file` defaults it to the document's directory — and an
  `http(s)://` source is fetched once into a temp cache by a background thread,
  the alt text standing in until the view re-renders; see
  [`images.md`](images.md) §7). A long document is **laid out a slice per
  frame** on animation ticks (about 8 ms each): the first frame lays out what it
  shows, the scrollbar sizes itself from an estimate meanwhile, and whatever
  needs every row — search, select-all, End, a `#heading` jump, Tab through
  links — finishes the layout on demand; a backend without ticks lays it out at
  once. Inline runs cover bold / italic / **strikethrough** (`~~…~~`, a real
  `TextAttribute.STRIKETHROUGH`) / code / links, including `<autolinks>`, bare
  URLs, and `[text][ref]` reference links; blocks cover ATX **and setext**
  headings, **hard line breaks**, **nested / reflowed block quotes**, and
  **fenced containers** (`::: box` / `::: indent` / `::: bullet <role>` ...
  `:::`, the Pandoc and markdown-it syntax): a box is a rounded, outlined panel
  on a vector backend and a plain fill on a grid; an indent moves its content
  right; a bullet indents too and puts a dot beside its first line, colored by
  its role (`success`, `error`, `warning`, `accent`, else muted) - a timeline of
  steps, a thin line joining the dots of bullets that follow one another (a
  box or plain text between them breaks it); an unknown name keeps its content as is. `pad_x` pads the content on
  both sides inside the view, its scrollbar staying at the edge.
  The parse follows CommonMark where GitHub's rendering depends on it:
  emphasis pairs through a **delimiter stack** (`*a **b** c*` nests), a code
  span drops one padding space each side (``` `` ` `` ``` is a backtick),
  entities decode, a list item takes **lazy continuation** lines and a block
  indented to its content column (a second paragraph, a fenced block, which
  sits under the item's text and loses only the item's indentation), only an
  item numbered 1 may start a list mid-paragraph, and a line indented four
  columns past its container is an **indented code block**. Lists are padded
  per level as GitHub pads them, the marker hanging right-aligned before the
  text. **Raw HTML** reads the way GitHub's sanitized view does: `<b>` / `<i>` /
  `<kbd>` / `<code>` / `<s>` / `<a href>` / `<br>` apply inline, other known
  elements drop away, a comment is hidden, and an HTML block renders its
  `<img>`s side by side as a browser flows them (natural size, a `width` /
  `height` attribute winning; a click on one inside `<a href>` follows it; the
  alt texts on a backend that cannot draw them), its `<h1>`..`<h6>` as headings
  and a `<table>` as a table. An SVG is drawn by resvg where it is installed
  (`puikit/_resvg.py`; on macOS `NSImage` without it). A tag name that is no HTML element (`<dir>`, `<name>`) stays text, the
  placeholder its writer meant. A table cell that opens with an image takes
  any text after it (`<img ...><br>**Dark+**`) as a caption under the image.
  Virtualized over variable row heights.
  **`measure(lc, "y", width)`** reports the document's laid-out height at a
  width — the same layout `draw` runs (which now takes a `LayoutContext`), on a
  throwaway copy so a view on screen is untouched — so it works as a
  `size="content"` item and a dialog can fit its box to it
  (`view.measure(panel.layout_context(), "y", w)`).
- **Outcome:** the styled-run model now lives in `markdown_view.py`; if a second
  consumer appears, lift it (span list + wrap) into a shared helper and let
  `TextBlock` opt in, rather than duplicating it.

##### Code-block Copy button — **shipped**
`MarkdownView(..., code_copy=True)` puts a **Copy** button at the right end of
every fenced code block's first line, which wraps short of it, so no row is
spent on it. A vector backend shows it while the pointer is over the block (as
GitHub and VS Code do; thin bands above and below the lines replace the row it
used to take); a grid always shows it. It rides the link machinery rather than
adding a second focus model: the button carries a private href (a NUL-prefixed
`\x00code-copy:<n>` no real link can spell), so it is a Tab / Shift+Tab stop in
document order beside the links, Enter or a click activates it, and
`follow_link` intercepts it before `on_link` sees anything. The block's source
text goes to `Panel.set_clipboard` (OSC 52 / the OS clipboard, per backend), and
the label reads *Copied* — the same width in the code face — until the keyboard
focus moves; a focused button shows on a vector backend too. The button and
the bands are chrome: `selection_text` / `selection_html` skip them and a search
never matches them. Off by default (additive), so an existing view lays out
unchanged.

##### Selection + copy — **shipped**
`MarkdownView(..., selectable=True)` adds read-only text selection: drag-select,
double-click word / triple-click line (a following drag then grows by that unit),
shift-click extend, `Cmd`/`Ctrl`+`A` select-all, and `Cmd`/`Ctrl`+`C` copy. It
**parallels** `SelectableText` (`_selection.py`, used by `Label`/`TextBlock`)
rather than reusing it, because this view scrolls (`self.offset`), stacks rows at
variable heights (`_row_tops`), and draws each row from **styled spans** — so both
the pointer hit-test and the highlight measure each glyph in *its own* `Style`
(the flat mixin's single-style prefix measure would mis-place a proportional run),
positioned over `_rows` as `(row_index, glyph_index)` so a selection rides the
existing virtualized scroll. It reuses the small shared helpers `MultiClickTracker`
(`_input.py`) and `word_bounds` / `glyph_runs` (`text.py`).

The selection position is a **4-tuple `(row, cell, line, glyph)`**: a prose / code /
heading row is a flat glyph run (`cell = line = 0`), while a **table** row is 2-D —
cells side by side, each wrapped into lines — so the position addresses a cell, a
wrapped line, and a glyph, and the tuple sorts in reading order (row, cell-major,
line, glyph) so one range math covers both. Table cells select and highlight
per-cell, including partial text within a cell.

Copy is **rich**: `selection_text()` yields plain rows joined by newlines (a table
row's selected cells tab-separated, so a paste lands in spreadsheet columns), and
`selection_html()` maps each run's `Style` to semantic HTML — `<strong>` / `<em>` /
`<s>` / `<u>` / `<code>` (monospace run) / `<a href>`, a heading row wrapped in
`<h1>`..`<h6>` (a `_Row.heading` field carries the level), and a table as a real
`<table>` (header row as `<th>`, body as `<td>`; a `_TableRow.header` flag marks
it). The copy goes through the **new `clipboard_rich` capability**:
`Panel.set_clipboard_rich(text, html=…)` → `Backend.set_clipboard_rich`, which the
macOS backend realizes as an `NSPasteboardTypeHTML` type written alongside the
plain string (a rich editor keeps the formatting, a plain target reads the text),
while every other backend falls back to plain text — so the widget issues one
intent and never branches (mirroring the `os_open` link fallback above). Images
carry no spans, so they are not part of a selection.

##### Future work (TODO)
1. **Inline images.** A standalone `![alt](url)` line is a block, and a table
   cell that is exactly one image renders it — but a mid-paragraph image *run*
   (a row as tall as its tallest run) is rare and layout-heavy, so it stays
   deferred.
2. **Themeable syntax palette.** The seven syntax colors are fixed module
   constants (VS Code Dark+ hues, mirroring XeFM's `xefm.colors` categories); lift
   them onto `Theme` if a light-surface code block ever needs different hues.

*Shipped since the initial cut* (all GitHub-rendered, so in scope): GFM tables,
task lists, strikethrough, `<autolink>` / bare-URL / reference links, setext
headings, hard line breaks, nested + reflowed block quotes, `#heading` anchor
links, the link-hover `pointer` cursor, a continuous code-block background,
optional **Pygments syntax highlighting** (graceful flat-color fallback when
Pygments is absent or the language is unknown), and **text selection + rich
(HTML) copy** (the new `clipboard_rich` capability).

#### Accordion / collapsible panel
- **Existing flexibility?** **Yes** — `Tree` (disclosure) and `Tabs` (swapping)
  already cover the need. No new widget.

#### Date / color pickers
- **Existing flexibility?** No, and they are very backend-divergent (GUI wants
  native pickers; TUI wants a grid widget).
- **Verdict:** Defer until an app actually needs one; likely a strong
  `native_*`-capability fallback story when it happens.

---

## 4. Current recommendation

Shipped since this doc was first written: **ProgressBar**, **BusyIndicator**,
**ComboBox**, **Splitter**, **LogView**, and **MarkdownView** (see §1 and the
resolved entries in §3); `MarkdownView` carries open future work in §3.3.

- **To exercise the abstraction layer:** build **Slider** next — the one small
  widget still missing that isolates drag *and* cross-axis intrinsic sizing
  together (the determinate `ProgressBar` could then fold into a
  `Slider(readonly=True)` mode). `BusyIndicator` already covers the `animation`
  fallback story.
- **To unblock xefm:** the dual-pane resize is covered by the new **Splitter**;
  prioritize the **Table** (or a `ListView` column helper) next, and revisit a
  *layout-level* interactive divider for splits declared in `set_layout`.
- **Resist adding:** SpinBox, Tooltip, Accordion — each is reachable by
  configuring or combining what already exists. Add them only if real apps keep
  re-deriving the same glue.
