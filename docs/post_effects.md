# PuiKit Post Effects — Design

A **post effect** is a full-screen "look" composited over the rendered frame —
today, a CRT / phosphor screen. It is not a widget and not part of the layout:
it is a property of the backend's *output surface*.

`puikit/posteffect.py` · capability `post_effects` · see also
[`backgrounds.md`](backgrounds.md), the same intent model applied *under* the UI.

---

## 1. The model: a description, not a renderer

A `PostEffect` names an effect family and carries **normalized 0..1**
parameters. A backend that owns real pixels interprets them, to macOS's look
(§4); a character grid has no sub-cell pixels and ignores it.

```python
from puikit.posteffect import CRT, PRESETS, PostEffect

backend.set_post_effect(CRT)                       # the tuned default
backend.set_post_effect(CRT.with_tint((80, 255, 140)))
backend.set_post_effect(PostEffect(bloom=0.4, scanline=0.2))
backend.set_post_effect(None)                      # clear
```

The app never branches. Backends without the capability inherit the base no-op,
so the call is always safe — a monochrome theme is the closest a TUI gets to the
look. A backend that *does* implement it must re-apply the stored effect across
window resizes on its own.

Set it once, typically when a theme that recommends it becomes active. Effects
are theme-associated data, not components.

---

## 2. Parameters

All strengths are normalized `0..1` and clamped in `__post_init__` (on a frozen
dataclass, via `object.__setattr__`) so a config file cannot push a backend out
of range. `0` everywhere is a no-op pass; `is_noop` lets a backend skip the
whole composite.

| Field | Effect |
|---|---|
| `name` | Effect family. Only `"crt"` today; the field keeps the door open for e.g. `"lcd"` without changing call sites. |
| `tint` | Monochrome phosphor color: luminance is remapped onto this hue (black→black, white→tint). `None` leaves color untouched — right when the theme is already monochrome. |
| `bloom` | Phosphor glow; bright areas bleed into neighbours. |
| `scanline` | Horizontal CRT scanline darkening. |
| `vignette` | Corner/edge darkening (the tube's falloff). |
| `curvature` | Barrel distortion. Carried by the model; needs a geometry warp — not yet realized. |
| `flicker` | Per-frame brightness wobble. Needs an animating backend; a still one renders a constant slight dim. |
| `glow` | Overall exposure lift, making the phosphor feel emissive. |
| `roll` | A "vertical hold" glitch — a bright noisy band sweeping top-to-bottom. Self-animating, so a still backend ignores it. |
| `drop_shadow` | A soft shadow under the **text** only (see §3). |

### `CRT` and `PRESETS`

`CRT` is the tuned default — `bloom=0.30, scanline=0.15, vignette=0.15,
glow=0.22, roll=0.10` — with **no** tint, so it reinforces whatever hue a
monochrome theme already uses. `PRESETS` maps names to effects so a theme can
recommend `"crt"` by name instead of spelling out every parameter.

---

## 3. Two deliberate scoping decisions

**`drop_shadow` is text-only.** Unlike every other field it is not a full-frame
composite — that would need a two-input blend the layer can't run — so a backend
applies it as it draws the glyphs. Scoping it to text is the point: a
whole-context shadow would also shadow background and selection *fills*, whose
rectangular shadows read as ugly boxes. A grid backend (no sub-pixel offset)
ignores it.

macOS draws it with the glyphs (an `NSShadow` attribute). Direct2D has no
per-draw shadow, so the Windows backend draws each run of text (consecutive
text commands on a row) once into a buffer, over its own blurred shadow, and
keeps it there while the run stays the same; the runs a list brings are drawn
and blurred together, as one band of a ring. Where the run stands in the
frame it is one bitmap draw. The blur matches the `NSShadow` one (σ is half its
radius), and the shadow keeps its place in the display list: over the run's
own background, under what comes after, inside the clip. A theme without a
shadow makes no buffer. The details are in
[`windows_backend.md`](windows_backend.md) §3.

The stand-ins before it drew the text twice. A recorded silhouette per run,
each through its own blur, was over half of a scrolling frame (xefm#901, about
15 ms of 28 in the ARM VM); an unblurred offset copy cost about 8 and lost the
blur.

**`without_motion()` defines what "motion" means, once.** Under reduced motion a
backend composites `effect.without_motion()`, which drops only `flicker` and
`roll` — the two self-driven fields. `bloom` / `scanline` / `vignette` /
`curvature` / `glow` / `drop_shadow` are fixed properties of the surface, so the
screen keeps its material identity: a CRT theme still looks like a CRT, and only
the moving parts stop. Defining the split in the model rather than per backend
is what keeps macOS and Windows from disagreeing.

---

## 4. One look, macOS's

Every backend draws the look macOS draws (xefm#1034). macOS's colour comes from
Core Image's built-in filters, which nobody can change, so their arithmetic -
measured, not guessed - is the definition the others follow:

| Parameter | The look |
|---|---|
| `tint` | `CIColorMonochrome` at intensity 1: in linear light, the Rec. 709 luminance `l` (0.2125, 0.7154, 0.0721) overlaid with the tint `t`: `l < 0.5 ? 2lt : 1 - 2(1-l)(1-t)`. |
| `glow` | `CIColorControls` in linear light, contrast `1 + 0.15g` about 0.5, then saturation `1 + 0.4g` about the luminance, then brightness `+0.12g`; no clamp between the steps. |
| `bloom` | `CIBloom` in linear light, radius `18 * bloom` points (held to 2 when scanlines are drawn): the larger, channel by channel, of a pixel and the image blurred (Gaussian, sigma = radius) times `bloom`. |
| `scanline` | Black rows 2 points high every 4 from the top, alpha `min(s, 0.7)`. |
| `vignette` | Black on an ellipse fitting the window: clear to 0.55 of the half-extents, alpha rising linearly to `min(v, 1)` at 1.45. |
| `roll` | A band 144 points high sweeping down over 1.6-3.2 s, every 5-13 s, starting only while the app is used; the tint (else (170, 255, 185)) lifted by 110 a channel, at most `0.9 * roll`, brightest 85 % down the band. |
| `flicker` | Not drawn on macOS. The web and Android dim the frame by up to `0.08 * flicker` at 47 rad/s; no XeFM theme uses it. |

The colour (tint, glow, bloom) is the **UI's** alone: AppKit applies it as
content filters to the UI view, so the background is never tinted, and the
UI's alpha is kept - a bloom's halo spreads over the background. The overlays
(scanline, vignette, roll) lie over background and UI alike. Back to front the
window is background, UI, post effect, foreground, and no backend draws the
UI's pixels again for an overlay.

| | colour | overlays |
|---|---|---|
| macOS | content filters on the UI view | a layer of its own (`_sync_effect_layer`) |
| Windows | a Direct2D effect graph over the UI bitmap, into a bitmap of its own | fills over the frame |
| web | one WebGL pass over the UI and background canvases | the same pass |
| Android | the UI layer's `RenderEffect` (AGSL from API 33) | a GL layer of its own (`EffectLayer`) |

`tests/test_windows_backend.py` holds Windows to Core Image's output on a strip
of colours (`test_post_effect_colour_matches_core_image`, within 2 levels).

### macOS

| Parameter | Where | Why |
|---|---|---|
| `tint` | `CIColorMonochrome`, content filter on the UI view | |
| `glow` | `CIColorControls` (saturation/brightness/contrast) | |
| `bloom` | `CIBloom`, content filter | |
| `scanline` | **the effect's layer** (`_fx_scanlines`: one row repeated by a `CAReplicatorLayer`) | AppKit's layer content filters honor only Apple's **built-in** CIFilters - a custom `CIFilter`/`CIKernel` subclass is **silently dropped**, no error. |
| `vignette` | the effect's layer (`_fx_vignette`: a radial `CAGradientLayer`) | `CIVignette`'s fixed circular falloff portholes a non-square window; the gradient's ellipse fits the live bounds. |
| `roll` | the effect's layer (`_fx_band`: a gradient moved by a `CABasicAnimation`) | Core Animation moves it; the UI is not drawn again for a roll. |

The effect's layer sits in the container over the UI view and the shader's
layer. Painted into the UI as they once were, every tick of a roll recorded the
whole UI again and the GPU painted it again, and any effect made every frame
draw ([`frame_timing.md`](frame_timing.md) §4). A UI-pixel effect still to come
(curvature, block noise) would be drawn by CoreGraphics with the UI, not as a
post effect.

`_post_effect_filters()` is pure - it takes no view and touches no window - so
the parameter->CIFilter mapping is unit-testable without opening a screen.

### Windows

`_build_crt_chain` builds the graph once per effect; `_effect_ui` runs the UI
bitmap through it into the effect bitmap, again only when the UI bitmap was
drawn again, so a background tick draws one bitmap as before:

- a `ColorMatrix` (premultiplied mode) makes the UI opaque, a `TableTransfer`
  takes it to linear light (the sRGB curve as 256 entries: Direct2D has no
  sRGB-conversion effect), and an `AlphaMask` gives the UI's alpha back at the
  end;
- tint: a `ColorMatrix` to the luminance, a `Flood` of the tint and a `Blend`
  (overlay, the luminance as the destination);
- glow: one `ColorMatrix`, the three controls multiplied together;
- bloom: a `GaussianBlur`, a `ColorMatrix` scaling all four channels, and a
  `Blend` (lighten) with the unblurred image - the maximum where the UI is
  opaque or bare, slightly more where it is translucent (the blend's alpha is
  a union, not a maximum). `SetPrimitiveBlend` does not reach `DrawImage`, so
  the maximum cannot be taken by drawing;
- a `TableTransfer` back to sRGB. The transfer effects divide the alpha out and
  multiply it back themselves: they take premultiplied input.

The effects work in 16-bit float (`D2D1_PROPERTY_PRECISION`), or linear darks
would band. A transition, which keeps the UI bitmap out, records the display
list into a command list for the graph instead. The scanlines, vignette and
roll are fills over the frame (`_render_crt_overlays`), then the foreground.

### Web

The web client composites in WebGL: a canvas over the UI samples the UI canvas
and the shader background's canvas as textures and runs one fragment shader
(see [`web_backend.md`](web_backend.md) §6, "Post effects"): the colour in
linear light on the UI alone, a bloom of three rings of eight taps, then the UI
over the background and the overlays. `drop_shadow` is drawn with the glyphs (a
canvas text shadow, the macOS shadow's depth, blur and alpha), so an effect
that has nothing else composites nothing. Roll and flicker stop when the page
parks, and nothing is composited again until the UI, the background or the
effect's own motion changes.

### Android

The Android backend sends the effect to the app (`posteffect`, with
`drop_shadow`). XeFM Pocket gives the UI's layer a `RenderEffect` for the
colour - an AGSL shader with macOS's arithmetic from API 33, a colour matrix
approximating it before - with the bloom as a blur blended (lighten) over it,
and draws the overlays in a GL layer of its own over the UI
(`EffectLayer.kt`), full size so the lines stay crisp. `drop_shadow` is drawn
with the glyphs (`Paint.setShadowLayer`, the macOS shadow's depth, blur and
alpha). Roll and flicker stop when the app parks, as on the desktop.

## 5. Relationship to other systems

- [`backgrounds.md`](backgrounds.md) — the same descriptor model, applied
  *under* the UI instead of over it; `set_surface_opacity` is how the UI gets
  out of a background's way.
- [`color_system.md`](color_system.md) — a tint remaps luminance *after* the
  legibility math has run, so a theme that is legible before the effect stays
  legible under it.
- [`windows_backend.md`](windows_backend.md) — the Direct2D side.
