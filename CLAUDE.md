# PuiKit - Project Design Document

## Overview

PuiKit is a capability-based Python UI framework that supports both TUI (terminal) and GUI (desktop, web) backends.

The goal is to build apps and widgets once, and run them on multiple backends without splitting implementations.

First user: [xefm](https://github.com/crftwr/xefm) — a dual-pane TUI/GUI file manager.

**This document holds the principles and policies.** The detail lives in
[`docs/`](docs/README.md) — one guide per system — and in
[`examples/demo_catalog/README.md`](examples/demo_catalog/README.md), which
tours every widget page. Prefer adding depth there and a pointer here.

---

## Design Philosophy

### Core Principles

- Apps and widgets specify **what to draw (intent)**
- **How to draw (implementation)** is decided by the backend
- Widget implementations stay unified — no TUI/GUI branching
- Differences between backends are absorbed in the Panel layer and below
- Apps never branch directly on capabilities

```python
# BAD: app branches on capability directly
if backend.capabilities["pixel_layout"]:
    do_pixel_thing()

# GOOD: app passes intent and hints only
panel.add(widget, x=0, y=0, w=30, h=20, hints={"min_px": 200})
```

### Capability-Based Approach

Backends declare their own capabilities. The Panel layer interprets them.
Apps and widgets remain unaware of capabilities.

---

## Architecture

```
App / Widget layer
(FileList, ScrollBar, PreviewPane, ...)
        ↓  base-unit coordinates + hints
   Panel / Layout layer
(coordinate transform, capability resolution, layer management)
        ↓
   Backend
(draw_box, draw_icon, draw_text, ...)
        ↓
  TUI: curses      GUI-Desktop: CoreGraphics etc.      GUI-Web: Canvas etc.
```

---

## Six Axes of Abstraction

### 1. Rendering — [`docs/rendering_system.md`](docs/rendering_system.md)

Drawing primitives are implemented by the backend. Core APIs are shared across
TUI/GUI; extended APIs fall back gracefully.

```python
# Core (all backends implement)
backend.draw_text(x, y, text, style)
backend.draw_box(x, y, w, h)         # hints={"fill": True} fills the interior
backend.draw_scrollbar(x, y, h, pos, ratio)
backend.fill_rect(x, y, w, h, style) # pane background fill
backend.dim_rect(x, y, w, h)         # GUI: translucent overlay; TUI: dim attrs

# Extended (GUI only; TUI falls back)
backend.draw_icon(x, y, icon_name)   # TUI: text emoji fallback
backend.draw_image(x, y, path)       # TUI: no-op, or a real inline image on
                                     # kitty / iTerm2 / WezTerm / sixel
backend.draw_shadow(x, y, w, h)      # TUI: shadow_rect stand-in
```

The TUI renders `draw_box` with `┌─┐└─┘` and `draw_scrollbar` as
background-painted cells; GUI backends stroke real lines and rects. The
character-grid stand-ins — and the rule that **box-drawing lines must sit on the
default background** or they break into dashes — are in
[`docs/box_drawing.md`](docs/box_drawing.md).

### 2. Layout — [`docs/layout_system.md`](docs/layout_system.md)

Coordinates are base-unit-based (TUI-compatible). GUI backends convert to pixels.

```python
panel.add(widget, x=0, y=0, w=30, h=20, hints={"min_px": 200})

# or declaratively (puikit.layout): weighted splits with min hints
panel.set_layout(VSplit(
    Item(header, size=3),
    Item(HSplit(
        Item(sidebar, weight=1, hints={"min_px": 220, "min": 18}),
        Item(main, weight=2),
    )),
))
```

The **base unit is a logical length**, not a character: on TUI it grounds in one
terminal character; on GUI it is the glyph box of the base monospaced grid font,
so the unit scales with the base font. GUI backends treat base-unit coordinates
as **hints**, not hard constraints; `pixel_layout` backends get fractional
boundaries, others snap every boundary to whole base units.

Sizing resolves fixed → intrinsic (`size="content"`, the widget measures itself)
→ weighted → an overflow priority ladder. **Region separation is intent, not
geometry** — `divider="subtle"` costs a device pixel on GUI and nothing on TUI
(surface-role contrast carries it), `divider="strong"` buys a whole base unit
line. Semantic `hints={"surface": role}` resolve to colors through the `Theme`.

### 3. Layering

Z-order and overlay management.

```python
panel.push_layer(dialog, z=10, hints={"shadow": True, "dim_below": True})
```

- TUI: draw order only; `dim_below` approximated by graying cells, `shadow` by a
  thin darkened band hugging the right/bottom edges (`shadow_rect`)
- GUI: real layer compositing; transparency and drop shadows rendered natively

Wide (CJK) glyphs straddling a layer or shadow edge are repaired in the backend,
not by widgets — see [`docs/box_drawing.md`](docs/box_drawing.md).

### 4. Animation — [`docs/animation.md`](docs/animation.md)

```python
panel.animate(widget, hints={"transition": "fade", "duration_ms": 200})
```

One intent, resolved by the Panel into one of two playback models. **Compositing
backends** play `fade` / `slide` / `scale` / `size` / `color` / `highlight`
frame-by-frame over `duration_ms`. **Stepped backends** (a terminal — smooth
motion on a character grid only reads as flicker) play *every* kind as exactly
two frames: one whole-cell intermediate, then the target. A **still backend**
applies the change immediately. Every kind works in every model; no kind is
TUI-only or GUI-only.

### 5. Events (Keyboard & Mouse) — [`docs/keyboard_contract.md`](docs/keyboard_contract.md)

```python
event.type    # key / mouse_click / mouse_drag / ime_composition / ...
event.hints   # backend-specific additional info
```

- TUI: scancode-centric; mouse limited to click and scroll
- GUI: rich modifier keys; hover, drag, multi-touch supported

**Keyboard contract.** One normalized `Event(KEY, key, char, modifiers)` on every
backend: `key` is a canonical identity string (`"left"`, `"a"`, `"space"`,
`"f5"`), `modifiers` a `frozenset`. Letters are lowercase + Shift in modifiers; a
shifted symbol's identity is the produced glyph with Shift *dropped* (`Shift+1` →
`("!", {})` everywhere). The printable-glyph rules live in one shared helper,
`puikit.event.char_key_event`, that every backend routes through, so they can't
drift per backend.

**Command keys vs. text input — focus-gated.** A keypress is a *command* or
*text*; conflating them breaks under an IME (a CJK input source would compose a
file manager's single-letter bindings instead of dispatching them). PuiKit gates
on focus rather than splitting event types: a text widget sets
`wants_text_input = True`, and the Panel calls `backend.begin_text_input()` /
`end_text_input()` as focus enters and leaves it. While a text widget is focused
the GUI backend engages the OS text-input system; otherwise it delivers plain
command KEY events and never touches the IME. Default no-op on terminals.

### 6. System Integration

| Feature            | TUI      | GUI-Desktop     | GUI-Web          | Mobile           | Game (OpenGL)    |
|--------------------|----------|-----------------|------------------|------------------|------------------|
| Clipboard          | Text only | Rich formats   | Security-limited | Limited          | None             |
| Drag & Drop        | None     | OS-integrated   | Limited          | None             | None             |
| IME / CJK input    | Limited  | Full            | Full             | Full (virtual KB)| None             |
| Native file dialog | None     | Available       | None             | None             | None             |
| System tray        | None     | Available       | None             | None             | None             |
| Native menus       | None (widget) | OS NSMenu  | None (widget)    | None (widget)    | None (widget)    |
| Touch / gestures   | None     | None            | Limited          | Full             | Partial          |
| Gamepad input      | None     | None            | None             | None             | Full             |

**Menus** are intent, resolved by the Panel like every other axis. An app builds
one backend-agnostic `Menu` (items carry an `on_select`, an optional `submenu`, a
`shortcut` hint, separators, and `enabled`/`checked` that may be **predicates**
re-evaluated when the menu opens), then hands it to the Panel:

```python
panel.popup_menu(menu, x, y)              # context menu
# a MenuBar widget placed in the layout installs the bar:
panel.set_layout(VSplit(Item(MenuBar(menu), size="content"), Item(body, weight=1)))
```

`native_menus` backends realize it with the OS menu API (macOS `NSMenu`), and a
`MenuBar` widget then claims **zero** in-window space. Other backends fall back
to a widget-rendered menu (`puikit.widgets.menu`). The app never branches.

Either way the bar follows the app's **modality**: the in-window one for free
(the top interactive layer takes events exclusively), the OS one because the
Panel hands the backend a gate — an OS bar lives outside the layer stack, so a
click on it never passes through `dispatch_event`, and without the gate every
item would go on driving the surface under an open dialog (xefm#388). A context
menu is never gated: it is raised by whatever surface is already on top.

**Drag & drop** splits into two capabilities — drop-*in* (`drag_and_drop`) and
drag-*out* (`os_drag_drop`, which a terminal app can never have, since the
emulator owns the window). The share sheet (`os_share`, `Panel.share_files`)
is their sibling, and has no terminal fallback. See
[`docs/drag_drop.md`](docs/drag_drop.md).

---

## Beyond the Six Axes: Surface Effects

Three subsystems apply the same intent model to the backend's *output surface*
rather than to a widget. Each is a backend-agnostic **description** handed to
the backend once (typically from the active theme), never a renderer the app
drives, and each no-ops safely where the capability is absent:

- **Backgrounds** ([`docs/backgrounds.md`](docs/backgrounds.md)) — what sits
  behind the UI: a render graph (`Scene(graph=)`, one GLSL 450 source compiled
  for every backend) or a static `Wallpaper`. The older GPU `Shader` (MSL / HLSL /
  GLSL, one dialect per backend, with `ShaderTexture`s, `Pass`es and `Target`s)
  is deprecated since 1.54 and goes in 2.0: new work uses the graph.
  `set_surface_opacity` is the theme's one "how
  see-through is the UI" knob.
- **Post effects** ([`docs/post_effects.md`](docs/post_effects.md)) — what
  composites over the frame: the CRT / phosphor `PostEffect`.
- **Text effects** ([`docs/text_effects.md`](docs/text_effects.md)) — how a
  string *arrives*, applied at the `DrawContext.draw_text` seam so no widget
  pays for it.

---

## Capability Profiles

Profiles are declared per backend type in **`puikit/capability.py`**, using
inheritance and overrides (`PROFILE_TUI`, `PROFILE_GUI_WEB`,
`PROFILE_GUI_DESKTOP`, `PROFILE_MOBILE`, `PROFILE_GAME`). That module is the
source of truth — no document restates the flags, so they cannot drift.

Expressiveness ranking: `TUI < GUI-Web ≈ Mobile < GUI-Desktop`; Game backends are
a separate axis (GPU-first, input-rich, no OS shell integration).

---

## Panel Layer Responsibilities

```python
class Panel:
    def add(self, widget, x, y, w, h, hints={})     # layout management
    def push_layer(self, widget, z, hints={})        # layer management
    def draw(self, primitive, *args, hints={})       # rendering delegation
    def animate(self, widget, hints={})              # animation management
    def request_text_input(self, x, y, hints={})    # IME / input management
```

- Capability resolution happens in the Panel layer
- Fallback chains are contained in the Panel layer
- Widgets only need to know the Panel API

---

## Backends

| Backend | Status | Notes |
|---|---|---|
| `VTBackend` | Shipping | TUI, all platforms — what `"tui"` resolves to. Owns the console/tty directly (no curses): wide-glyph grid, one write per frame, inline images. |
| `CursesBackend` | Deprecated | TUI escape hatch (`"curses"`) for terminals off the xterm dialect, macOS and Linux only (windows-curses dropped in 1.19.0); warns, removed in 2.0. Pure Python. |
| `MacOSBackend` | Shipping | macOS native GUI (PyObjC; AppKit, CoreGraphics, CoreText, Metal). |
| `WindowsBackend` | Shipping | Windows native GUI, raw `ctypes` — no `pywin32`/`comtypes`. See [`docs/windows_backend.md`](docs/windows_backend.md). |
| `WebBackend` | Shipping | Browser `<canvas>` over a local HTTP + WebSocket server, no dependencies. See [`docs/web_backend.md`](docs/web_backend.md). |
| `MemoryBackend` | Shipping | Headless, for tests. |
| `GTKBackend` | Future | Linux GUI. |
| `UIKitBackend` / `AndroidBackend` | Further future | Swift/ObjC and Kotlin/JNI bridges. |
| `OpenGLBackend` | Further future | Game / embedded (OpenGL or OpenGL ES; Python + C++). |

`clipboard_rich`, `native_file_dialog`, `system_tray`, and `media_keys` remain
unimplemented on both `WindowsBackend` and `MacOSBackend` — unused by any PuiKit
app so far.

---

## Repository Layout

```
puikit/
├── puikit/
│   ├── panel.py          # Panel / layout / layer / animation orchestration
│   ├── backend.py        # Backend interface definition
│   ├── capability.py     # CapabilityProfile definitions (source of truth)
│   ├── layout.py         # HSplit / VSplit / Item resolution
│   ├── focus.py          # Focus resolution + traversal protocol
│   ├── event.py          # Event model, shared key-normalization helper
│   ├── theme.py          # Surface roles → per-backend colors
│   ├── color.py          # APCA/OKLab legibility math
│   ├── font.py           # Font descriptors
│   ├── text.py           # Width, wrapping, elide/truncate
│   ├── textfx.py         # Text effects
│   ├── image.py          # Image loading / fit resolution
│   ├── background.py     # Shader backgrounds
│   ├── posteffect.py     # Post-processing effects
│   ├── easing.py         # Easing curves
│   ├── menu.py           # Backend-agnostic Menu model
│   ├── widgets/          # Shared widget library
│   └── backends/
│       ├── curses_backend.py
│       ├── vt_backend.py       (+ _vt.py)  # TUI without curses; owns the console
│       ├── macos_backend.py    (+ _macos_menu.py, _metal.py)
│       ├── windows_backend.py  (+ _win32_native.py, _win32_ime.py,
│       │                          _win32_dragdrop.py, _win32_menu.py,
│       │                          _d3d_shader.py)
│       ├── web_backend.py      (+ _web_server.py, _ttf.py, web/)
│       ├── memory_backend.py
│       └── _terminal_graphics.py   # kitty / iTerm2 / sixel inline images
├── docs/                 # Per-system design guides — see docs/README.md
├── examples/
│   ├── hello_world/          # minimal single-label app
│   ├── demo_catalog/         # widget showcase (see its README.md)
│   └── background_shader/    # GPU background feasibility demo
├── scripts/              # Release tooling (version bump, preflight, fonts), Pages banner render
├── tests/
├── CLAUDE.md             # this file
├── README.md
└── pyproject.toml
```

---

## API Compatibility Policy

PuiKit is **released** — 1.0, on PyPI, with apps pinning it and expecting an
upgrade to be uneventful. The public API is a contract now, not a draft. The
default answer to "can I change this shape?" is **no; add beside it.**

### What counts as public

Everything reachable without a leading underscore: the names in
`puikit.__all__`, the `Backend` method surface, the `Panel` / widget APIs, and
the descriptor dataclasses (`Shader`, `Wallpaper`, `PostEffect`, `Theme`,
`Font`, `Menu`, …) — including their field **names, order, defaults and
accepted values**.

Underscore names (`_bg_rate`, `MacOSBackend._render_shader`, `_BG_RAMP_DOWN`)
are internal and may change. But **say so in the commit message**: xefm already
imports `puikit.backends._metal`, `._d3d_shader` and `._terminal_graphics` from
its tools and tests, so "private" here means *unannounced*, not *unused*.

### The additive recipe

Almost every feature fits through it, and when it does the change is invisible
to existing callers:

- **New dataclass field** → append it **last**, with a default that reproduces
  the old behavior. Appending keeps positional construction binding correctly;
  inserting mid-list silently mis-assigns every caller's arguments.
- **New function parameter** → append it last with a default. Never reorder,
  rename, or repurpose an existing one.
- **New accepted value** for a string-ish field → fine. And make an
  *unrecognized* value degrade to the previous behavior rather than raise, so a
  forward-looking config costs the feature, not the app.
- **New capability** → declare it in `capability.py`; backends lacking it
  inherit the base no-op. That is why `set_background`, `set_post_effect` and
  friends are always safe to call.
- **Never** remove or rename a public name, tighten an accepted range, or change
  a return type.

Verify it rather than assume it. The checklist that has actually caught things:

```python
Shader(src, 0.6, 0.7, ink, backdrop, 0.5, hlsl, glsl)  # old positional arity still binds
Shader(**dataclasses.asdict(old)) == old               # round-trips
dataclasses.replace(old, speed=1.0)                    # replace() unaffected

# A new parameter's default must reproduce the old output *exactly*:
px = MetalBackground.texture_pixels
assert bytes(px(r.render_to_texture(64, 40, 2.0))) == \
       bytes(px(r.render_to_texture(64, 40, 2.0, 1.0)))
```

The last one is what actually proves it. "Looks the same" is not the bar —
byte-identical is, because the old call site must be untouched, not merely
close.

### When it cannot be additive

An incompatible change needs a **migration period**, never a flag day:

1. **Keep the old spelling working.** Accept both; translate the old to the new
   internally.
2. **Warn**, naming the replacement and the version that drops it. (Illustrative
   — `freeze_when_idle` never shipped; the field went in as `idle` precisely so
   this would not be needed.)

   ```python
   warnings.warn(
       "Shader(freeze_when_idle=...) is deprecated and will be removed in "
       "PuiKit 2.0; use idle='freeze' / idle='fade' instead.",
       DeprecationWarning, stacklevel=2,
   )
   ```

   `stacklevel=2` so the warning points at the app's line, not ours. A warning
   that does not name both the replacement and the removal version is not a
   migration path — it is a nuisance the app will silence.
3. **Overlap for at least one minor release**, and document the swap in
   `docs/` beside the feature it belongs to.
4. **Remove only in a major version** — except for @preview names (below).

Use the helpers in `puikit/_deprecation.py` rather than a hand-rolled
`warnings.warn`: `warn_deprecated(what, use=, removed_in=)` for a deprecated
argument or call, and `module_getattr(module, moved, extra)` as a module's
`__getattr__` (PEP 562) for a name that left `__all__` but still resolves.
Both produce the one message shape: "X is deprecated and will be removed in
PuiKit N; use Y instead."

### @preview names

A name or field documented as **@preview** is public but not yet promised:
its shape may still change. It follows the migration steps above with one
difference — it may be **removed in a minor release**, provided it warned
for **at least one minor release** first (deprecated in 1.N, removed in
1.N+2 at the earliest; the warning names that version). A patch release
never removes one. A stable name — one not marked @preview — still goes only
in a major version.

Example: Layer 1 of the GPU API (`gpu.Device`, `Scene(draw=)`, …) was
@preview; it became internal in 1.54 with warnings and is removed in 1.56
([`docs/gpu.md`](docs/gpu.md)).

### Versioning

`__version__` in `puikit/__init__.py` is the single source of truth
(`pyproject.toml` derives it), and it is semver: **patch** for fixes, **minor**
for additive features — the recipe above — and **major** for anything a pinned
app could notice. Release tooling lives in `scripts/`, driven by the Makefile's
release pipeline — `make tag VERSION=x.y.z`, then `make release-github`, then
`make release-whl` (the same shape as XeFM's; `make release-status` shows
progress).

### Release notes

`make release-github` calls `gh release create --generate-notes`, which produces little
more than a compare link here — this repo lands work as direct commits, and the
generator has only merged PRs to list. So every release gets hand-written notes
afterwards:

```bash
gh release edit vX.Y.Z --notes-file notes.md
```

They are for someone deciding whether to upgrade, not for someone reviewing the
work. **At most three bullets**, one for each change a user would actually
notice, one to three sentences each: the symptom or the capability, not the
mechanism. Name the affected backends when a change is platform-specific. Then
fold everything else — smaller fixes, packaging, docs — into one short "Also"
paragraph, so nothing is dropped silently but nothing minor gets a headline
either. Close with the `**Full Changelog**` compare link.

```markdown
## PuiKit 1.0.3

- **Monospace text no longer drifts off the column grid** (macOS, web) — a glyph
  the grid font doesn't draw at exactly one column (♡, ★, ▶, halfwidth katakana)
  used to slide every character after it out of alignment. Those glyphs now get
  their own cell, sized to fit it.
- **`Shader.idle="fade"`** — an animated background can now dissolve into its
  backdrop when the app goes idle, instead of freezing on whatever frame the
  animation happened to stop at. Default stays `"freeze"`.

Also: the curses vertical scrollbar thumb slides in eighths of a cell rather than
snapping to whole rows, and the version string is single-sourced from
`puikit/__init__.py` (1.0.2 shipped with metadata saying 1.0.1).

**Full Changelog**: https://github.com/crftwr/puikit/compare/v1.0.2...v1.0.3
```

The reasoning behind a change belongs in the commit body, which is where it is
already written at length — notes that restate it are the failure mode to avoid.

---

## Multi-Language Policy

PuiKit is primarily Python, but backends may include compiled components in other languages.

- **C++ extension modules** may be used for performance-critical native rendering
- The Python backend class always owns lifecycle and high-level logic; a compiled layer handles only the hot rendering path
- Compiled extensions are optional where possible — the Python backend falls back gracefully if the extension is missing
- Build tooling lives inside the relevant backend directory
- Current mix: `CursesBackend` pure Python; `MacOSBackend` Python (PyObjC);
  `WindowsBackend` Python (`ctypes`) + `numpy` for image alpha premultiply;
  `WebBackend` Python + JS canvas replayer. Future backends may add Swift, Rust, or JS.

---

## Before changing code: check for other sessions, use a worktree

Several sessions may work on this repository at once. Before the first change of
a session, check that no other session is already changing the same checkout:

```
git status -sb       # changes you did not make, or a branch for other work
git worktree list    # worktrees already in use, and their branches
```

- **If the checkout has changes you did not make, or is on a branch for other
  work, make a worktree** and do all of your work there. Do not stash, commit,
  discard or switch away from what another session left.
- **If it is clean and on `main`**, a feature branch in place is fine.
- A worktree goes beside the checkout, as `../puikit-{worktree-name}`:

  ```
  git fetch origin
  git worktree add --no-track -b {branch} ../puikit-{worktree-name} origin/main
  ```

**The same goes for any neighbouring repository** the work also changes
(ExoHands, desktop-io): check its checkout in the same way, and put its worktree at
`../{repository}-{worktree-name}`.

A new worktree has no `.venv` (it is gitignored); `make venv` or `make test` there
makes one. Do not use the main checkout's: it is installed from the main
checkout's code.

---

## Development Policy

- Use xefm as the first real user; validate the design by migrating it to PuiKit incrementally
- Widget tests should be written in a way that runs identically on TUI and GUI
- PuiKit is published on PyPI; every change is measured against the
  [API Compatibility Policy](#api-compatibility-policy) above before it lands
- New subsystem depth goes in `docs/`, not this file; keep the axes above at
  principle level with a pointer

---

## Language Policy

- All documents, code, comments, and commit messages are written in **English**
- The user may give instructions in Japanese; Claude should respond in English and implement accordingly
