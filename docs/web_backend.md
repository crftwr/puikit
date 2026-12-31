# PuiKit Web Backend — Design

Status: **describes the implemented v1** (`puikit/backends/web_backend.py`,
`puikit/backends/_web_server.py`, `puikit/backends/_ttf.py`,
`puikit/backends/web/`).

The web backend is the pixel/vector GUI backend for a **web browser** — the
`CanvasBackend` slot in the roadmap (`CLAUDE.md`, Planned Backends). A PuiKit app
runs unchanged on it: `create_backend("web")` (aliases `"webbrowser"` /
`"browser"`) launches the user's browser and renders the same widget code that
runs on curses / macOS / Windows.

    python examples/demo_catalog/main.py --backend web
    python examples/demo_catalog/main.py --backend web --font-size 18
    make demo-web            # or hello-web

It advertises the web GUI capability profile (`PROFILE_GUI_WEB`): pixel layout,
vector control faces, **proportional fonts**, layering, transparency, shadows,
images, hover, and a native cursor.

---

## 1. Shape: a local server + a canvas replayer

```
Python process                                  Browser tab
──────────────                                  ───────────
WebBackend                                       index.html
  display list (base-unit ops)                     <canvas>
  ── serialize to pixels + CSS ──▶  WebSocket  ──▶  client.js replays ops
  event loop  ◀── normalized JSON ── WebSocket ◀──  keydown / mouse / wheel
_web_server (HTTP + WebSocket)                    client.css (@font-face)
```

- **`open()`** starts a local HTTP + WebSocket server (`_web_server.WebServer`)
  on an ephemeral `127.0.0.1` port, then opens the browser at it with the stdlib
  `webbrowser` module — the module the backend is named after. It blocks until
  the tab connects and reports its canvas size (or a 15 s timeout), so the app's
  first `render()` sizes to the real window.
- **`present()`** serializes the frame's display list and queues it as one
  JSON text frame (a newer one replaces it while it waits; see Transport). The
  client clears the canvas, replays each op and says it drew.
- **Input** (`keydown` / mouse / `wheel`) is streamed back as small JSON
  messages; a reader thread turns each into a PuiKit `Event` on a queue that the
  event loop drains.
- **`close()`** sends a `shutdown` message, then tears the socket down. The
  client tries to `window.close()` the tab — browsers only honor that for a tab
  a script opened, so a `webbrowser`-launched tab usually can't self-close — and
  otherwise replaces the frozen last frame with an "app exited" notice, so the
  tab never sits showing a dead UI.

The client is deliberately dumb: **all** base-unit→pixel math and font
resolution happen in Python, so each op is already in CSS pixels with a
ready-made CSS font/color string. `client.js` knows nothing about widgets, base
units, or layout — it is a canvas command interpreter plus an input reporter.

### Transport (hand-rolled WebSocket)

`_web_server` implements the RFC 6455 subset a single trusted localhost client
needs — handshake (`Sec-WebSocket-Accept`), unfragmented masked text frames in,
unmasked text frames out, ping/pong, close — with `socket` + `http.server` +
`hashlib` only. This keeps PuiKit dependency-free, the same choice the Windows
backend makes with raw ctypes. One HTTP server serves both the client assets
(`/`, `/client.js`, `/client.css`, `/fonts/*.ttf`), the images (`/image/<token>`,
§3) and the `/ws` upgrade. It binds 127.0.0.1, but the browser need not be on the
same machine: it may reach the port through SSH forwarding. There
is exactly one client (the launched tab), and a later connection replaces an
earlier one. `tests/test_web_backend.py` exercises the framing both ways with a
tiny hand-rolled client over a real socket.

**A frame is a list of pieces the page keeps.** Each display-list command's
ops are serialized once and kept as a numbered *piece*, under the command
with its row taken out (the ops are made at y = 0), so a row that only moved
is the same piece. The page keeps every piece it is sent; a frame names
them:

```
{"type":"defs","reset":false,"defs":[[12,[["gtext",...]]], ...]}   ahead, in order
{"type":"frame","w":800,"h":600,"list":[3,[12,25.42],[12,50.85]],"tdefs":[]}
```

`defs` go in order with the other messages, never replaced, ahead of the
frame that first names them, so a frame replaced before it was sent loses
no piece. A list entry is `id` or `[id, dy]`: the piece drawn moved down
`dy` px (client.js translates the canvas, a clip moved by its rect, since a
clip saves the canvas state). A command that cannot be a key (it holds a
dict of hints) goes as the frame's own piece in `tdefs`, negative ids. A new
base unit, other fonts or a full memo (20000) start over: `"reset":true`.
A page that meets a piece it lacks sends `{"type":"defs_missing"}` and is
sent them all with the next frame; a reloaded page is sent them all too.
`FramePieces` is the page's part in Python, the reference client.js and
XeFM Pocket's `PocketView` follow and what the tests read frames through. A
terminal's frame went from 75 to 10 KB (that is what crosses an SSH link),
and from 16 to 10 ms key to drawn.

**Nothing waits on the socket.** `send()` and `send_frame()` queue and return;
a sender thread writes. Messages (assets, cursor, shutdown, ...) go in order.
A frame waits in a slot of its own, where a newer frame replaces it, and goes
while fewer than two frames are on their way undrawn: the page answers each
frame it draws with `{"type":"drawn"}` (no word for a second, and the next
goes anyway). So a page or a link slower than the frames skips to the newest
frame instead of queueing every one, and the UI thread never blocks on a full
socket. Before, `present()` wrote the frame itself: with a page that drew a
frame in 140 ms (a software-rendered shader background in a container), a
write blocked the UI thread for up to 4.4 s and the frames shown fell over a
minute behind the keys. Two on their way rather than one: waiting for each
answer before the next frame took a terminal's update-to-drawn p90 from 31 to
59 ms; with two it is 25-26 (p50 16 either way).

---

## 2. Text is measured in Python

This is the backend's defining constraint. The layout/measurement seam
(`measure_text`, `measure_line_height`, `font_metrics`, `measure_font_size`)
runs **synchronously inside `panel.render()`**, before anything reaches the
browser — a widget sized to its label, a wrapping paragraph, and a
content-sized region all need a width *now*, not after a round-trip. So the
backend cannot ask the canvas how wide a run is; it must **predict** the
browser's rendering.

It does that by measuring the **same font files the browser draws with**:

- `client.css` binds the bundled Noto faces (`puikit/fonts`, served at `/fonts`)
  as `@font-face` families `PuiMono` / `PuiSans`, and sets `font-kerning: none`
  and `font-variant-ligatures: none` on the canvas.
- `_ttf.py` is a from-scratch TrueType reader (`struct` only) that parses just
  the horizontal-metrics tables — `head` (unitsPerEm), `hhea`, `hmtx` (advance
  widths), `cmap` (format 4 for the BMP, format 12 for astral) — and returns
  advances and ascent/descent as **em fractions**.

With kerning and ligatures disabled, a run's rendered width equals the plain sum
of its glyphs' `hmtx` advances — exactly what `_ttf` returns. So Python's
`measure_text` matches the canvas to the pixel, and a proportional label,
button, or wrapped paragraph lands where the layout placed it. The base unit is
grounded on the mono face's advance × the base font size, kept as a float so
`measure_line_height(font=None)` is exactly `1.0` and the drawing path stays
crisp.

A font size is a **point** size (the native backends hand it to NSFont /
DirectWrite as points), and CSS renders in pixels where `1pt == 96/72 px`, so
the backend multiplies by `_PX_PER_PT` (96/72) when it turns the point size into
the CSS px it draws — otherwise a 12-point config would render at 12px, ~¾ the
size the native backends produce. Everything (base unit, text, measurement) is
in that point-matched pixel space; only `measure_font_size` reports the nominal
point size, so cross-backend relative font math stays consistent.

### The measurement chain (primary → CJK → em estimate)

Each resolved face (`_Face`) is an **ordered chain of metrics tables**,
`[primary, cjk]`, matched one-to-one by the CSS `@font-face` fallback list the
browser draws with (`"PuiMono", "PuiMonoCJK", monospace`). `_measure_units` walks
the chain per glyph: the first table that *has* the glyph supplies its advance —
the primary Latin/Greek/Cyrillic Noto face for Latin, the bundled **Noto Sans CJK
JP** face (`NotoSansCJKjp` / `NotoSansMonoCJKjp`, Regular only) for Japanese. CSS
order equals Python table order, so the width the browser renders equals the sum
of advances Python measured — pixel-exact for every glyph a bundled face covers,
including Han/kana (full-width ≈ 1 em), halfwidth kana (≈ 0.5 em), and CJK
punctuation `、。「」`.

Only a glyph **no** bundled face has (astral emoji, exotic scripts — or CJK when
the optional CJK face was not downloaded) falls to the **em-width estimate**: a
full-width glyph ≈ 1 em, a half-width one ≈ 0.5 em (`display_width/2` ems), which
the browser's own fallback font draws close to. Two earlier estimates were both
wrong: the `.notdef` box (near-zero — Japanese "wrapped" without visibly
wrapping) and the terminal column count (2 base units per wide glyph, ≈ 1.67 em —
too wide, Japanese wrapped early). The estimate is close, not pixel-exact, so a
run measured through it can still wrap a hair off.

**Bold** CJK measures from the Regular CJK table (Noto CJK advances are
weight-invariant), and the browser synthesizes the bold look. **Line metrics**
(`measure_line_height`, `font_metrics`) come from the **primary** face only — the
CJK face's line box is taller (1.448 em vs 1.362), and the base unit / line pitch
must stay defined by the primary face.

**East Asian Ambiguous width.** `text.char_width` treats Ambiguous characters as
width 1, and the em-estimate path inherits that. Where the CJK face now covers an
Ambiguous glyph, it measures at that face's true advance instead — more correct,
but note it can differ from a `display_width`-based column count a grid widget
assumes.

The CJK files are **optional**: when absent the chain is just `[primary]` and the
em estimate handles Japanese exactly as before, so a dev setup that skipped the
~16 MB download still runs.

### Measurement is cached

Measuring is pure per-character Python (no native layout engine), and a widget
that re-wraps every render — a `TextBlock` measures its lines in both `measure()`
and `draw()` — repeats that work each frame. Scrolling or keying such a page
re-renders identical content, so `WebBackend` caches measured widths by
`(face, text)`; after the first frame the wrap is served from the cache (~5×
faster on the demo's Wrapping page). The client also coalesces wheel events to
one summed scroll per animation frame, so an input flood can't outrun the
render.

---

## 3. Rendering: the op vocabulary

`present()` walks the display list and emits a flat `ops` array. Each op is a
small JSON list `[kind, ...pixel args]`; `client.js` switches on `kind`:

| op | canvas realization |
|----|--------------------|
| `fill` | `fillRect` |
| `box` | optional `fillRect` + inset `strokeRect` |
| `rrect` | `roundRect` path, fill and/or stroke (the vector control face) |
| `check` / `chevron` | stroked check / disclosure path |
| `polyline` | one stroked path, round joints; its points are base64 of little-endian float32 pairs, px from the op's (x, y) |
| `text` | `fillText` at a Python-computed baseline; underline/strike drawn as a rule |
| `dim` | translucent black `fillRect` (the modal scrim) |
| `shadow` | `roundRect` fill with `shadowBlur` (drop shadow under a layer) |
| `sbar` | track + rounded thumb |
| `img` | `drawImage(src-rect → dest-rect)` at a global alpha |
| `clip` / `unclip` | `save` + `rect` + `clip` / `restore` |

Colors arrive as ready `rgba(...)` strings (RGBA folds its alpha in Python);
text attributes are resolved Python-side — `REVERSE` swaps fg/bg, `DIM` scales
the foreground alpha, `BOLD`/`ITALIC` fold into the CSS font, underline /
strikethrough become flags. Coordinates are multiplied by the base unit (float
CSS px) before serialization; the client scales the canvas backing store by
`devicePixelRatio` and draws in CSS px, so output is crisp on HiDPI.

**Images are fetched by the page, not pushed down the socket** (xefm#732). The
browser may be on another machine, at the end of a forwarded port, and a photo of
many megabytes on the WebSocket would hold up every frame and input reply queued
behind it. So before the first frame that references an image, the backend sends
a small `asset` message carrying only `/image/<token>`. The page fetches that URL
on a request of its own, and the server answers it on that request's thread:

- a **path** is streamed as the file's own bytes, with no decode or re-encode;
- a **`RasterImage`** is encoded when fetched, as PNG if any pixel is
  transparent and as JPEG (quality 90) otherwise (`_encode_raster`; needs Pillow).

Neither happens on the UI thread. The token is random, and only registered
images have one, so nothing else on disk can be fetched. A token is kept per
asset id, which follows the source's identity (path + mtime + size, or the
raster's revision). The response is marked immutable, and a reload, which
re-sends the `asset` messages (`_on_connect` clears the sent set), is answered
from the browser's cache. A raster is held weakly: once it is gone, its token
answers 404.

The client waits for `img.decode()` before using an image, so the first
`drawImage` does not decode it on the main thread. When an image arrives it
redraws the latest frame, which was drawn without it.

---

## 4. Events and motion

- **Keyboard** — `client.js` forwards `KeyboardEvent.key` + modifier flags;
  `translate_key` (module-level, tested without a browser) maps named keys and
  routes printable glyphs through the shared `char_key_event`, so `Shift-A` is
  `key="a"` + `{shift}` and `Shift-1` is `("!", {})`, identical to every other
  backend (`docs/keyboard_contract.md`). Browser `Meta` maps to the `cmd`
  command modifier. A small allowlist (reload / close / new-tab / devtools) is
  left to the browser; everything else is `preventDefault`ed and delivered.
- **IME / composition** — a hidden, caret-positioned `<input>` engages the OS
  IME while a text widget is focused. `begin_text_input` / `end_text_input`
  focus / blur it (the browser equivalent of `NSTextInputClient`), and
  `request_text_input` moves it to the field's caret so the candidate window
  appears there. `compositionupdate` streams the preedit as `IME_COMPOSITION`
  (the widget draws it; the input's own text is transparent); `compositionend`
  and direct typing commit as one `char_key_event` per character — the same
  event shapes the macOS backend produces. While the input holds focus the
  window-level key handler stands down and the input's own handler forwards
  command keys and chords (arrows, copy/paste), so navigation still works.
- **Mouse** — down / up, hover `move` vs. `drag` (decided by the tracked press),
  and `wheel` → `MOUSE_SCROLL` with a notch plus precise `scroll_units` (base
  units) for smooth trackpad scrolling. Moves are coalesced to one per animation
  frame. The Panel synthesizes `MOUSE_CLICK` from down/up itself.
- **Resize** — the client reports canvas CSS size on load and on window resize;
  the backend recomputes `size` and enqueues a `RESIZE` event so layouts reflow.
  To avoid a black flash while the reflowed frame is in flight (a round-trip
  away, unlike an in-process GUI backend), the client does **not** resize its
  canvas backing store on the resize event — that would clear it. It only
  updates the CSS display size, letting the browser scale the last bitmap to the
  new window; each `frame` message carries the CSS size it was laid out for, and
  `render()` resizes the backing store to that and clears+paints in one call, so
  the canvas is never composited blank.
- **Animation ticks** — `request_animation_ticks` is driven by a timer thread
  that enqueues a tick sentinel at **60 fps** (by the clock) while callbacks remain; the
  event-loop thread runs them (they re-render), so caret blink, the busy
  spinner, and geometry/color transitions animate. The ticker stops when the
  last callback unregisters. Because a tick re-renders and sends a whole frame,
  the loop **coalesces**: each drain of the queue collapses any number of queued
  ticks into a single re-render (dropping stale frames), so a perpetual
  animation — the Progress page's busy indicators — can't saturate the socket
  and starve input.

---

## 5. Capability profile (`PROFILE_WEB`)

`PROFILE_GUI_WEB` with a few axes turned **off** for v1, so the Panel substitutes
its documented fallback and never calls a primitive this backend does not serve:

| axis | v1 | note |
|------|----|------|
| `pixel_layout`, `hairline`, `vector_shapes`, `fonts`, `proportional_text` | on | full pixel/vector/text fidelity |
| `layering`, `transparency`, `shadow`, `images`, `hover`, `pointer_shape`, `os_open` | on | |
| `ime` | on | composition via a hidden, caret-positioned page `<input>` |
| `background_shader` | on | a WebGL fragment shader behind the UI canvas (§6) |
| `post_effects` | on | a WebGL CRT/phosphor pass composited over the frame (§6) |
| `animation` | **off** | composited fade/scale apply immediately; geometry/blink still animate via `animation_ticks` |
| `animation_ticks` | on | timer-driven re-render, 60 fps, coalesced |
| `drag_and_drop` | **off** | no OS file drop-*in* |
| `icons` | **off** | `draw_icon` falls back to a text/emoji glyph (no icon set bundled) |

Turning a capability off is the framework-sanctioned way to defer it: the app
never branches on the backend, and each fallback is the Panel's existing one.

### Deferred / future work

1. **Composited `animate()`** — real alpha/transform fade/scale/slide via CSS or
   per-group canvas compositing, to flip `animation` on.
2. **Emoji metrics** — astral emoji stay on the em estimate (the CJK face covers
   Japanese now — see "The measurement chain" — but not color emoji, whose
   fallback advance Python still cannot see).
3. **IME clause highlight** — the browser reports the whole preedit but not the
   converting clause, so `target_start/end` collapse (no thick target underline);
   deriving it would need a richer composition source.
4. **Clipboard / drop-in** — the browser clipboard and DataTransfer APIs behind
   `clipboard_rich` / `drag_and_drop`.
5. **Frame diffing** — v1 sends the whole display list each frame; a dirty-rect
   or op-diff protocol would cut bandwidth for large windows.

---

## 6. Shader background (WebGL)

The animated `Shader` background (`puikit.background`) renders on the web backend
in **WebGL**, the browser's native fragment-shader path — the same feature the
macOS backend runs in Metal and the Windows one in Direct3D.

A scene is genuinely per-backend (MSL, HLSL, and GLSL are different languages),
so a cross-platform `Shader` ships each dialect and every backend compiles the
one it speaks — exactly the pattern `source_hlsl` established for Windows. The
web backend reads the new **`source_glsl`** field: `GLSL_PRELUDE` (the uniforms
+ a `main` that flips `gl_FragCoord` to the top-left origin the other dialects
use) is prepended, so a scene is just the one `puikit_bg_fragment(vec2 pos)`
function. A scene with no `source_glsl` draws nothing on web (the plain page
background), just as a missing `source_hlsl` does on Windows.

- **Client** — a second `<canvas>` sits behind the UI canvas (`z-index: 0`) with
  a WebGL2 context. `set_background` sends the compiled GLSL program plus uniforms
  (`ink` / `backdrop` / `opacity` / `speed` / `resolution_scale` / `idle` /
  `frame_rate`); the client compiles it (a broken shader degrades to no
  background, never throws), runs its own `requestAnimationFrame` clock, and
  draws a fullscreen triangle each frame. The clock is client-side, so the scene
  animates with no server round-trip; it parks after 15 s without input on the
  page, as the desktop backends do ([`backgrounds.md`](backgrounds.md) §4.1),
  and `reduced_motion` freezes it.
- **Passes and textures** — a scene with either goes as a `graph` message
  instead: every pass's program (from `source_glsl` in the pass form, or its
  `source_hlsl` translated by `glsl_from_hlsl`), the targets, the once and
  frame steps of `_bg_graph.plan`, and each texture as a URL (`/image/<token>`,
  fetched like an image on a connection of its own; its token is never evicted,
  so a reloaded page finds it again). The client decodes the textures with no
  colour management, bakes the once passes and runs the frame passes in order
  every frame, the last one to the canvas; until the textures arrive it draws
  nothing over the page background.
- **A `Scene(graph=)`** (layer 2, [`render_graph.md`](render_graph.md)) goes as
  an `rgraph` message: the graph as data (`puikit/gpu/_wire.py`), its stages
  already GLSL ES 3.00, buffers and raw images by URL like textures. The
  client's `makeRenderGraph` runs it (`scene_graph`); `set_scene_params` sends
  a `scene_params` message and the client eases the values. The
  deprecated `Scene(draw=)` runs Python every frame, so it does not run
  here (`scene_draw` is false).
- **Showing through** — the UI canvas clears transparent, so the scene shows
  wherever the UI doesn't paint. `set_surface_opacity(<1)` dissolves the flat
  **surface fills** (`fill_rect`) to that alpha so the scene shows through the
  panes, mirroring the macOS `_ui_fill_alpha` rule: fills inside a reveal-exempt
  (`begin_group(opaque=True)`) group — a modal, a full-window overlay — stay
  solid so they occlude the scene, and `has_wallpaper` is true while a scene
  renders so a `reveal_mode="transparent"` pane drops its fill entirely. Text,
  strokes, and framed dialogs never dissolve, so the UI stays legible.

`examples/background_shader/main.py --backend web` is the end-to-end demo (it
ships all three dialects). XeFM's themed scenes ship GLSL too — generated from
their MSL by `tools/generate_shader_glsl.py` and validated with
`glslangValidator` — so its animated backgrounds render on web.

### Post effects (CRT / phosphor)

`set_post_effect` composites a full-frame CRT look (`puikit.posteffect`) in a
second WebGL pass (`post_effects` capability). A third canvas sits on top
(`z-index: 2`, `pointer-events: none` so input still reaches the UI), samples
the **UI canvas and the shader-background canvas as textures**, grades the UI,
lays it over the background and draws scanlines / vignette / roll in one
fragment shader (no flicker: macOS draws none). The UI texture is re-uploaded only when the UI actually
re-renders (a dirty flag); the pass runs its own clock so the animated fields
move. `reduced_motion` drops `roll`/`flicker` (the backend sends
`PostEffect.without_motion()`), matching macOS/Windows. The colour is macOS's
Core Image arithmetic on the UI alone ([`post_effects.md`](post_effects.md)
§4); `bloom`'s blur is sampled (three rings of eight taps), and `curvature`
(barrel distortion) is not applied. The
text-only `drop_shadow` is a canvas shadow on the text ops (the macOS shadow's
depth, blur and alpha), so an effect with nothing else opens no WebGL canvas.
The roll stops while the page is idle, and the pass composites again
only when the UI, the background or its own motion changed. XeFM's **Phosphor** theme pairs its
`post_effect: 'crt'` with the rain shader background, so both render together on
web (`make run-web`, switch to Phosphor).

---

## 7. Relationship to other systems

- **Rendering** (`docs/rendering_system.md`) — the web backend implements the
  core primitive floor plus the `vector_shapes` / `images` / `shadow` extended
  primitives; everything else the Panel resolves before it reaches here.
- **Fonts** (`docs/font_system.md`) — the measurement seam is served from `_ttf`
  advances; a `Style.font` renders a real face/size/weight/slant, folding
  bold/italic from `attr` as the doc specifies.
- **Layout** (`docs/layout_system.md`) — `pixel_layout` is on, so boundaries land
  on device pixels (fractional base units), re-resolved from the canvas size on
  every resize.
- **Capabilities** (`puikit/capability.py`) — `PROFILE_WEB` derives from
  `PROFILE_GUI_WEB`; the app never reads it.
