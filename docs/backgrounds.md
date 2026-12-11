# PuiKit Backgrounds — Design

What can sit **behind** the UI: a GPU fragment shader, a static wallpaper image,
or nothing at all. Like a post effect, a background is a *description*, not a
renderer — it names what to draw and carries a few normalized parameters, and
the backend decides how (or whether) to realize it.

`puikit/background.py` · capabilities `background_shader` / `background` · see
also [`post_effects.md`](post_effects.md), the same model applied *over* the UI.

---

> **`Shader` is deprecated (1.54) and goes in PuiKit 2.0.** Write an animated
> background as `Scene(graph=...)`, a [render graph](render_graph.md): one
> GLSL 450 source for every backend, with everything a Shader does and
> parameters, depth and vertex buffers besides. `ShaderTexture`, `Target`,
> `Pass`, `glsl_from_hlsl` and the `*_PRELUDE` sources go with it. Building a
> Shader raises a `DeprecationWarning`; it still runs until 2.0. The rest of
> this page describes it for the apps that still use it.

## 1. Three kinds, one call

```python
backend.set_background(None)                 # solid — surfaces' own color only
backend.set_background(Wallpaper("~/pic.png", fit="fill", opacity=0.6))
backend.set_background(Shader(source=MSL, source_hlsl=HLSL, source_glsl=GLSL))
backend.set_background(Scene(graph=graph))   # a render graph (@preview)
```

| Kind | Capability | What it is |
|---|---|---|
| `None` | — | Nothing behind the UI but the surfaces' own color |
| `Wallpaper` | `background` | One static image scaled to fill the window, no tick |
| `Shader` | `background_shader` | Deprecated (1.54, removed in 2.0). A fragment shader painted across the window by the GPU, with its own redraw tick |
| `Scene` | `background_scene` | A [render graph](render_graph.md) the backend runs with a Shader's tick, idle rules and render scale (@preview, #308; [`gpu.md`](gpu.md)) |

A backend lacking the matching capability inherits the base no-op, so the call
is always safe — and the gate is per *kind*: a backend with `background` but not
`background_shader` no-ops on a `Shader` alone. A backend that implements them
re-fits the background across window resizes on its own.

A background sits **under** everything the UI paints, so it shows through only
where the UI paints no opaque fill — most visible under a sparse layout, or when
`set_surface_opacity(< 1)` makes panes translucent (see §5).

---

## 2. `Wallpaper`

| Field | Meaning |
|---|---|
| `image` | Path (`~` expanded by the backend). A path that fails to load draws **nothing** — the `backdrop` shows — so a bad path degrades gracefully instead of raising. |
| `fit` | `"fill"` (cover, cropping overflow — default), `"fit"` (contain, letterboxed), `"stretch"` (ignore aspect), `"center"` (native size, centered). |
| `opacity` | Image alpha `0..1`, composited over `backdrop`. Applied **by the backend**. |
| `backdrop` | Color cleared under the image — seen through a translucent image, in `"fit"`'s letterbox bars, and around a `"center"`. `None` uses the backend's neutral dark clear; pass the theme background to stay on-palette. |

---

## 3. `Shader`

The animated kind. An app writes **only a fragment function**; a per-dialect
prelude supplies the uniform layout and a vertex stage that covers the viewport
with a single triangle (cheaper than a quad, and needing no vertex buffer). So
an app cannot break the vertex stage, and a prelude can gain new uniforms
without touching a single app shader.

```metal
fragment float4 puikit_bg_fragment(
    float4 pos [[position]],
    constant BackgroundUniforms &u [[buffer(0)]]) {
    float2 uv = pos.xy / u.resolution;
    return float4(u.ink.rgb, uv.x);
}
```

Uniforms, shared by all three dialects: `resolution` (drawable pixels), `time`
(seconds since the background was set, scaled by `speed`), `opacity`, `ink`,
`backdrop`, `seed`, `pixel_scale`.

**`pixel_scale`** is how many render pixels make one point (the UI's unit, a
CSS pixel on the web): the display's density times the scene's render scale —
2 on a Retina display at full scale, 1 at half, 0.5 on a standard display at
half. A scene that sizes something in points (a gap, a speed, a stroke) uses it
to look the same on every display; without it, a scene tuned in a Retina
display's pixels draws everything twice as large, and moves it twice as fast,
on a standard one.

**`seed`** is for a scene that moves *between* compositions rather than through
one. It is a whole number 0..65535 the backend draws at random when the
background is set, and again **once** when the user comes back to a background
that parked — on the first tick at which the app is really in use (focused,
recent input, not reduced motion), not on every wake: a mouse crossing an
unfocused window re-arms the tick on each move without anyone coming back
(`backends/_bg_seed.py`). On that return `seed_prev` keeps the old seed and
`seed_mix` eases 0 → 1 over six seconds of wall time, so a scene can blend the
old composition into the new one instead of cutting — hashing `floor(time /
period)` with the seed is how a scene picks what each period shows. The web and
Android clients keep the seed the same way on their side.

| Field | Meaning |
|---|---|
| `source` | **MSL** (Metal), defining `puikit_bg_fragment`. Compiled at `set_background` time; source that fails to compile draws nothing and reports the compiler error rather than raising. Empty → Metal runs `source_glsl` translated (§3.6). |
| `source_hlsl` | The same scene in **HLSL** for Direct3D 11. `None` → the Windows backend runs `source_glsl` translated (§3.6), or with no GLSL either draws the plain backdrop. |
| `source_glsl` | The same scene in **GLSL ES 3.00** for WebGL2 and Android's OpenGL ES 3: the single-pass form (`GLSL_PRELUDE`), or for a scene with passes or textures the pass form (§3.5). `None` → a single-pass scene draws the plain backdrop on web; a scene with passes or textures runs on the web and Android backends as its `source_hlsl` translated (`glsl_from_hlsl`). |
| `speed` | Multiplier on `time`. `0` freezes the scene. |
| `opacity` | Passed through as a uniform — **advisory**: the shader decides how to use it (unlike `Wallpaper`, where the backend applies it). |
| `ink` | Line/particle color. `None` lets the backend fill in the theme foreground, so a shader stays on-palette by default; a shader may ignore it. |
| `backdrop` | Clear color under the shader, also a uniform. |
| `resolution_scale` | Fraction of native drawable size to render at, `0.1`..`1`, upscaled by the compositor. |
| `idle` | What the scene comes to rest as when the backend parks it: `"freeze"` (default) holds the last frame, `"fade"` dissolves it to `backdrop` first. See §4.1. An unrecognized value falls back to `"freeze"`. |
| `textures` | Images the scene samples (§3.1). A plain path is shorthand for `ShaderTexture(path)`. |
| `frame_rate` | The most frames a second the scene is rendered at; `0` = every frame (§3.3). |
| `pixel_density` | Render pixels per point, at most the display's own; `0` (default) leaves the scale to `resolution_scale`. `resolution_scale` is a fraction of the *display's* pixels, so a half-scale scene renders twice as coarsely on a standard display as on Retina; a density renders it the same wherever the display can show it (`1.0` = half scale on Retina, full on a standard display). |
| `label` | The scene's name for diagnostics: a GPU failure report names it. Never drawn. |
| `targets` | Offscreen textures the passes write and read (§3.2). |
| `passes` | The scene as a sequence of draws (§3.2). Empty = the single-pass form. |

> **`resolution_scale` is the knob that matters on a Retina display.** Cost is
> per pixel, so `0.5` is a quarter of the work. Crisp geometry wants `1`; a
> soft, diffuse scene — glow, particles, gradients — is usually
> indistinguishable at `0.5`. It is floored at `0.1` rather than `0`, since a
> zero-sized drawable is an error, not a cheap frame.

### 3.1 Textures

A scene that needs real imagery — a map of the world, a photographed sky —
names it in `textures`, a tuple of `ShaderTexture`:

| Field | Meaning |
|---|---|
| `path` | The image file (`~` expanded). Decoded by the OS decoder (ImageIO / WIC) as 8-bit RGBA, so a greyscale map is saved as RGB. |
| `srgb` | `True` for a colour photograph: the sampler returns linear values. `False` (default) for data — masks, heights, normals. |
| `wrap_u` / `wrap_v` | `"repeat"` or `"clamp"` per axis; the defaults (`repeat`, `clamp`) suit an equirectangular map. |
| `mipmaps` | Build a mip chain on upload (default on), so a minified map can be sampled at an explicit level. |

| `name` | How a pass names it among its inputs (§3.2); unused by a single-pass scene. |

A single-pass scene binds them **by position**: entry *i* is slot *i* in every
dialect, with a sampler in the same slot that carries that entry's filtering and
wrap modes.

```metal
fragment float4 puikit_bg_fragment(float4 pos [[position]],
                                   constant BackgroundUniforms &u [[buffer(0)]],
                                   texture2d<float> map [[texture(0)]],
                                   sampler s [[sampler(0)]]) { ... }
```

```hlsl
Texture2D map : register(t0);
SamplerState s : register(s0);
```

**Loading is off the UI thread.** `set_background` runs when a theme is
applied, and a large photograph takes a couple of hundred milliseconds to
decode, so the decode runs on a worker (`_bg_textures.TextureLoad`) and the
renderer uploads the result on the thread that draws. Until then the frame is
the bare `backdrop`. **A failed load fails the background**: the backdrop stays
and the error is reported, the same outcome as a compile error. Re-applying a
shader with the same textures keeps them on the GPU. The window-free
`render_to_texture` paths wait for the decode instead, so a test sees the real
frame.

Sample at an explicit level (`level(l)` / `SampleLevel`) where the scene can:
screen derivatives jump wherever a map's `u` wraps, which picks the smallest mip
along a visible seam, and HLSL rejects implicit-derivative samples in loops.

### 3.2 Passes and targets

A scene that is more than one fullscreen draw — bloom, a blur, a tone map over
HDR, a field baked once and sampled every frame — describes itself as
`passes` through `targets`. **What the passes compute is the app's**; PuiKit
allocates the targets, runs the passes in order and binds their inputs, and
that is all it knows. A new kind of scene therefore needs no PuiKit change:
the boundary is the GPU primitives the platforms share (offscreen textures,
fullscreen draws, sampled inputs), with their differences — Metal's
`depthPlane` vs a D3D11 `Texture3D` slice view, pixel formats, register
binding, read/write hazards — absorbed here.

`Target(name, scale=1.0, size=None, format="rgba16f")`:

| Field | Meaning |
|---|---|
| `name` | How passes refer to it; unique, and not a texture's name. |
| `scale` | Fraction of the drawable (`resolution_scale` already applied), rounded down, at least one texel. Reallocated when the drawable resizes. |
| `size` | An absolute `(w, h)`, or `(w, h, d)` for a **3D** target (each ≤ 4096, depth ≤ 512). Lives as long as the shader. |
| `format` | `"rgba16f"` (half float: linear HDR, depths) or `"rgba8"`. |

A target is sampled through a linear, clamp-to-edge sampler with no mips.

`Pass(entry, output=None, inputs=(), params=(), once=False)`:

| Field | Meaning |
|---|---|
| `entry` | A fragment function of the shader's source. |
| `output` | The target it writes; `None` for the screen. |
| `inputs` | Names of textures and targets it reads, at most 8, bound from slot 0 in order. |
| `params` | Up to four floats, so one entry can serve several passes (a blur's step, a pyramid level). |
| `once` | Run when the background is set rather than every frame — a bake (below). |

The passes run in order every frame; **the last draws to the screen and is the
only one that may**. It does what a single-pass shader does: returns display
colour mixed over `backdrop` by `opacity` (which carries the idle fade). Each
pass receives the usual `BackgroundUniforms` at `buffer(0)` / `b0`, and
`PassUniforms` at `buffer(1)` / `b1` (HLSL: `pass_params`, `pass_target`,
`pass_inputs[8]`):

```metal
struct PassUniforms {
    float4 params;      // Pass.params
    float4 target;      // the output's width, height, depth (1 if 2D), slice written
    float4 inputs[8];   // each input's width, height, depth (1 if 2D), 0
};

fragment float4 blur(float4 pos [[position]],
                     constant BackgroundUniforms &u [[buffer(0)]],
                     constant PassUniforms &p [[buffer(1)]],
                     texture2d<float> src [[texture(0)]], sampler s [[sampler(0)]]) {
    float2 uv = pos.xy / p.target.xy, step = float2(p.params.x / p.inputs[0].x, 0.0);
    return (src.sample(s, uv - step, level(0)) + src.sample(s, uv + step, level(0))) * 0.5;
}
```

In HLSL every pass of one source declares its own inputs, and several may share
a register: fxc binds per entry point, so `Texture2D a : register(t0)` in one
pass and `Texture3D v : register(t0)` in another is fine.

**A `once` pass is a bake.** Its output must have an absolute `size`, and it
reads only textures and earlier bakes. Writing a 3D target, it runs once per
slice (`target.w` says which). Bakes run a few slices a frame after
`set_background` — the backdrop shows until they are done — and are kept when
the same shader is applied again (and re-run when its textures change).

**A graph that does not hold together** — an unknown name, a pass that reads
what nothing wrote earlier (this frame or in a bake), a pass reading its own
output, a frame pass overwriting a bake, a screen pass that is not last — draws
the bare backdrop and reports why, as a compile error does. Every pass is
checked before anything is compiled (`backends/_bg_graph.py`, which both GPU
backends share).

### 3.3 A frame-rate cap

`Shader.frame_rate` caps how often the GPU renders the scene (`0` = every
frame). The clock still advances every frame and the last frame stays up in
between; a fading scene is never skipped. For a dear scene with a slow camera,
30 looks the same as 60 at half the cost.

On Windows, where the background is rendered inside the UI's own frame, the
renderer also reuses its last texture whenever nothing the shader sees has
changed (the clock, the fade, the seeds, the size) — so a key press or a scroll
over a parked or capped background does not pay for a scene.

### 3.3a Its share of the GPU, and `adaptive_scale`

When a scene is set (at start, on a theme switch) and after the window settles
at a new size, the backend measures it as it fades in and keeps the largest
fraction of its scale whose frames, at the rate it is drawn, take at most a
quarter of the GPU's time ([`frame_timing.md`](frame_timing.md) §3, "The
background's scale"). The fraction changes without steps and nothing is
rebuilt when it does. A scene that breaks when softened - fine lines, a pixel
pattern, text - sets `adaptive_scale=False`: it is not measured and always
renders at its own `resolution_scale` / `pixel_density`, shown at once,
whatever it costs. A post effect is never part of this budget.

### 3.3b What each pass costs (`PUIKIT_PASS_TIMES=1`)

The budget sees a frame's GPU time, not which pass spent it. To find out, set
`PUIKIT_PASS_TIMES=1`. The Metal and Direct3D 11 renderers then time every
frame pass and log the averages every three seconds (logger
`puikit.backends._pass_times`, INFO):

    pass times, ms (starfield, 180 frames): xm_clear -> sf 0.13 |
    sf_star_vs/sf_star_fs -> sf 0.04 | sf_composite -> screen 0.14 | total 0.31

A pass is named as in a GPU capture:

- `entry -> target` for a full-screen pass;
- `vertex/entry -> target` for a geometry pass;
- `screen` for the frame's own output;
- `#1`, `#2` added where two passes would be called alike.

The once passes are not timed. Neither are the frames that measure the scale
(§3.3a), so the times are of the scale the scene settled on.

The two renderers time a pass differently:

- **Metal** gives each pass a command buffer of its own and reads its GPU start
  and end; a pass is timed from the later of its start and the end of the pass
  before. Nothing waits on the CPU.
- **Direct3D 11** waits for the GPU before the frame and after each pass, and
  times the wall clock in between, as the GL ES backends do with `glFinish`.
  - That time is an upper bound: each pass also carries the wait's round trip,
    about 0.5 to 1 ms in a VMware guest.
  - It works where timestamp queries do not; the VMware SVGA adapter reports
    every interval disjoint.
  - The waits slow the frames down.

It is a development aid: off unless set, and it costs nothing then. A tool or
a test can instead set a renderer's `pass_times` to a `PassTimes` of its own and
read it with `take()`.

### 3.4 Compiling on Windows

fxc (`d3dcompiler_47`) inlines every call, so a ray-marched scene takes it
seconds to compile — twelve for one measured in a VM — where Metal takes
milliseconds. Two things keep that off the user:

- **A compile cache.** Compiled bytecode is kept in memory and on disk, keyed
  by the source, entry point and target, so a scene this machine has compiled
  before is ready in milliseconds, across launches. The folder is the app's to
  choose: `puikit.background.set_shader_cache_dir(path)` (its own data folder,
  say), else `%LOCALAPPDATA%\PuiKit\shader-cache`; `PUIKIT_SHADER_CACHE`
  overrides both, and `0`/`off` disables the disk cache.
- **A background compile.** The window path sets a shader with
  `set_shader(..., wait=False)`: what is not cached compiles on worker threads
  (in parallel — D3DCompile releases the GIL), the frame is the bare backdrop
  meanwhile, as while textures load, and the next frame after it finishes
  adopts it. The UI thread never waits for fxc. A compile error is reported when
  the compile ends. The window-free `set_shader()` still compiles in place.

### 3.5 GLSL passes

A scene with passes or textures runs on OpenGL ES 3 as one program per pass,
built by `Shader.pass_program_glsl(entry, screen)`: `GLSL_PASS_PRELUDE` (the
`BackgroundUniforms` and `PassUniforms` as plain uniforms - `pass_params`,
`pass_target`, `pass_inputs[8]`), `#define PUIKIT_ENTRY <entry>` and
`#define PUIKIT_PASS_<entry> 1`, the source, and `GLSL_PASS_MAIN`. An entry is
`vec4 name(vec4 pos)`, `pos` top-left as in Metal and Direct3D. A pass declares
the samplers it reads, named `puikit_s<N>_<anything>` for input slot N (the
renderer binds that uniform to unit N); a source whose passes read different
kinds of texture in one slot guards the declarations with
`PUIKIT_PASS_<entry>`. Only the screen pass flips Y: an offscreen target is
written and sampled in one orientation, so `pos` maps to texture coordinates as
it does on the other APIs.

`glsl_from_hlsl(source_hlsl)` writes HLSL in this form - types, intrinsics
(`lerp`, `frac`, `saturate`, `fmod`, a broadcasting `pow`), texture declarations
and `SampleLevel` / `GetDimensions`, `mul` (row-major constructors to
column-major), array initialisers, entry signatures. It is textual: GLSL ES has
no implicit int -> float or scalar -> vector conversions and no componentwise
comparison operators, so HLSL that leans on them says what it means first
(harmless in HLSL). Check the result with a GLSL compiler (`glslangValidator -S
frag`); XeFM's four picture scenes translate and compile clean.

### 3.6 One source: `source_glsl` on Metal and Direct3D

A `Shader` whose `source` is empty runs its `source_glsl` on Metal; one with no
`source_hlsl` runs it on Direct3D. So a scene can ship one dialect - the one
the GL ES backends already run - instead of three. A source of either native
dialect still wins where it is set. There are two ways it runs:

- **As a render graph** (since 1.54), wherever its stages can be had: the
  shader compiler is there (puikit-shaderc, or glslang and SPIRV-Cross; see
  [shaderc.md](shaderc.md)), or a loaded bundle holds them. The backend runs the Shader as a `Scene(graph=)`
  (`puikit/backends/_shader_graph.py`): each pass a graph pass, its GLSL
  compiled to MSL or HLSL from SPIR-V like any graph's. The source sees what
  it saw - the prelude's uniforms by name (`pass_inputs` the bound textures'
  sizes), `pos` with row 0 at the top, GL's clip space in a geometry pass -
  and a scene draws what the translation draws: every XeFM scene and the
  test scenes within 1/255 on Metal.
- **Translated**, as the fallback where neither is there: by `msl_from_glsl`
  on Metal and `hlsl_from_glsl` on Direct3D (`Shader.hlsl_sources()` gives
  each entry's HLSL). The fallback is deprecated: it logs a warning and
  raises a `DeprecationWarning` once per Shader, and goes in PuiKit 1.56.
  After that a GLSL-only Shader needs the compiler or its stages in a bundle
  (record them with `PUIKIT_SHADER_BUNDLE_RECORD`) on macOS and Windows.

The translators are textual, like `glsl_from_hlsl`, and keep the GLSL to a few rules
(`puikit/_glsl_dialects.py` lists them): uniforms are the prelude's and a scene
declares only its samplers, `puikit_s<N>_<name>`; no matrices for Direct3D (its
`*` is per component, and telling a matrix product apart needs types); array
constructors only as a declaration's initialiser; loop hints as `PUIKIT_LOOP` /
`PUIKIT_UNROLL` / `PUIKIT_BRANCH` before the statement (`[loop]` and friends in
HLSL, empty macros in the GLSL preludes, nothing in MSL - `glsl_from_hlsl`
writes them for HLSL's own); identifiers starting `pkx_` are the translators'.

- **MSL** has no mutable globals, so the uniforms, the samplers and the scene's
  own globals become members of a `Scene` struct, every function a member
  function, and each entry a `fragment` function that builds the struct and
  calls it. Constants and struct types stay at namespace scope; arrays become
  `metal::array` (GLSL's value semantics); `out` / `inout` parameters become
  `thread` references. A namespace holds only the functions its entries reach,
  and the samplers those read, so passes that bind a 2D and a 3D texture at one
  slot never meet in one struct.
- **HLSL** keeps the globals (`static`), adds a maker function per struct (HLSL
  has no struct constructors), splats one-argument vector constructors with a
  cast, and wraps each entry in a function with the `SV_Position` /
  `SV_Target` semantics.

Entries whose preprocessed source differs - a source testing `PUIKIT_SCREEN`
or `PUIKIT_PASS_<entry>` - are translated once per distinct set: a namespace
each in MSL, a program each in HLSL. A source that does not translate gets an
`#error` line in place of the translation, which the backend's compiler reports
as it reports any other mistake: the plain backdrop and an error string.

Every XeFM scene, its GLSL translated, draws byte-for-byte what its hand-written
MSL draws (rain differs by 1/255 in a few pixels), at the same GPU cost. The
rules above are the translators'; the graph route takes any GLSL 450 that
glslang accepts, matrices included.

### 3.7 Geometry passes (`@preview`)

A pass with `vertex` set draws geometry instead of the fullscreen triangle:
`vertices` x `instances` vertices of `primitive`, with no vertex buffer, blended
over what its output holds. A scene that is mostly empty space - stars, dots,
panels, a mesh traced per pixel only where it lands - then costs what it draws,
not what the screen holds: on XeFM Pocket's Mali GPU the starfield went from 20
to 90 fps this way and Crystal from 454 ms to about 20 ms a frame.

| Field | Meaning |
|---|---|
| `Pass.vertex` | The source's vertex function, `vec4 name(int vertex_id, int instance_id)`, returning the clip position. |
| `Pass.vertices`, `instances` | How many of each to draw. |
| `Pass.primitive` | `triangles` (default), `triangle_strip`, `lines`, `line_strip`, `points` (sized by `gl_PointSize`). |
| `Pass.blend` | `replace` (default), `over` (premultiplied; keeps the destination's alpha), `add` (rgb; keeps alpha), `max`, `add_max` (adds rgb, keeps the larger alpha). |
| `Pass.depth` | Less-than test with writes against the output's depth buffer. |
| `Pass.clear` | Clear the output's colour to zero (and its depth to the far plane) first; otherwise the pass draws over what is there. |
| `Target.depth` | A depth buffer beside a 2D target. |

The source is written once, in GLSL, as for the GL ES backends: the vertex
function lives under `#ifdef PUIKIT_VERTEX_STAGE` with its varyings declared
`out`, the fragment entry under `PUIKIT_MESH` reads the same varyings `in`
(`flat` for whole numbers), and a fragment may write `gl_FragDepth`. **The clip
space is GL's** on every backend: depth runs -w..w, and an offscreen target is
written bottom row first, so a projection that puts `+y` up the screen lands a
point at the top of a target read back by `pos` only when it negates `y` (as a
fragment pass reading the target by position expects). The translations keep
that meaning: their vertex stage halves the depth onto Metal's and Direct3D's
0..w and turns Y over for an offscreen target (not for the screen), so the same
projection lands on the same pixel and the same depth everywhere.

Per backend:

- **GL ES** (Android, web): `glDrawArraysInstanced` with the program
  `pass_vertex_glsl(vertex)` + `pass_program_glsl(entry, screen, mesh=True)`.
- **Metal**: a `vertex` function per vertex stage (`vertex_id`, `instance_id`)
  whose output struct carries the varyings by name (`[[user(name)]]`, `[[flat]]`)
  and, for `points`, `[[point_size]]`; a fragment writing `gl_FragDepth`
  returns `[[depth(any)]]`. Blends are the pipeline's, depth a `Depth32Float`
  attachment loaded or cleared with the pass.
- **Direct3D 11**: `SV_VertexID` / `SV_InstanceID`, varyings as `TEXCOORD<i>`
  sorted by name (so declare the same ones in both stages), `SV_Depth`, blend
  and depth-stencil states, a `D32_FLOAT` buffer. Direct3D 11 rasterises a
  point as one pixel whatever its size, so a `points` pass draws each point as
  a quad of six vertices `gl_PointSize` pixels across, expanded in the vertex
  stage; a point there is clipped by its quad, where GL ES drops a point whose
  centre leaves the clip volume.

The translation names its functions (`_glsl_dialects.stage_function`):
`pkx_vs_<vertex>` (`_points`, `_screen` variants) and `pkx_mesh_<entry>`. A
scene with native MSL or HLSL instead defines `Pass.vertex` and `Pass.entry`
itself, in its own API's conventions, and its `points` are Direct3D's one pixel.

A geometry pass into a drawable-sized target draws into the part the frame's
fraction uses, as every pass does (`pass_target` is that part's size). The
scenes in `tests/geometry_scenes.py` - a cube and a torus traced against their
meshes, instanced points under every blend, fragment depth - pin the backends
to what GL ES draws.

### Shader source is the one genuinely backend-specific thing

MSL, HLSL, and GLSL are different languages, so a cross-platform scene ships all
three and each backend compiles the dialect it speaks - or ships GLSL alone,
translated for the other two (3.6). Everything else —
`speed`, `opacity`, `ink`, `backdrop`, `resolution_scale`, `idle` — is shared.
`is_noop` is true only when *no* dialect has source (a scene with one language's
source still renders on the backend that speaks it).

Two prelude details worth knowing before editing one:

- **Metal (`SHADER_PRELUDE`).** The uniform struct's field order is
  load-bearing: Metal aligns `float4` to 16 bytes, so the two scalars sit in the
  tail of the first 16-byte slot. `_metal.py` packs the buffer to match — change
  the two together.
- **WebGL (`GLSL_PRELUDE`).** ES 3.00, not ES 1.00, because real scenes use
  integer bit-hashes (`uint` xorshift) and dynamically indexed arrays, neither
  legal in ES 1.00. `gl_FragCoord` is bottom-left origin in GL while Metal/D3D
  `position` is top-left, so `main` flips Y — a scene written for the other
  dialects then maps unchanged, and `pos` is top-left everywhere. The
  `#version` directive must stay the very first line.

---

## 4. Per-backend realization

| Backend | How |
|---|---|
| macOS | The shader gets its own `CAMetalLayer` behind a transparent view, so it advances **without repainting the UI**. `_metal.py`. |
| Windows | Renders into an offscreen texture that the D2D device context wraps as a bitmap and draws as the frame's backdrop. The texture lives on the backend's own D3D device precisely so D2D wraps it with no copy. `_d3d_shader.py`; see [`windows_backend.md`](windows_backend.md) §9. |
| Web | WebGL2 in the canvas replayer; see [`web_backend.md`](web_backend.md) §6. A single-pass scene goes as its GLSL program; a scene with passes or textures as its resolved graph (`_bg_graph.plan`: every pass's program in the pass form of §3.5, the textures by URL, the targets, the once and frame steps), which the client runs as Metal and Direct3D do - half-float targets where the GPU renders to them, 3D targets baked slice by slice, the seeds (`seed`, `seed_prev`, `seed_mix`) kept as `SceneSeed` keeps them. The client parks as the desktop backends do (§4.1) - it gets `idle` and `frame_rate` in the message - and draws at most 60 frames a second unless the scene names a `frame_rate`. |
| Android | The app's own OpenGL ES 3 surface under the main window's view (XeFM Pocket: `BackgroundView.kt`, `ShaderGraph.kt`), sent the web backend's messages - the graph's textures by path instead of URL - and running them the same way. The messages go to the main window only. It renders at no more than 1.5 pixels per dp unless the scene names a `pixel_density`. |
| Curses | No sub-cell pixels — no-op. |

Both GPU paths gate the capability at runtime on whether the shader-compile path
is actually usable (`HAVE_D3D_SHADER` on Windows, the Metal gate on macOS), so
the app falls back to a plain backdrop rather than failing.

**A failed GPU frame leaves a report (macOS).** Every command buffer
`_metal.py` commits goes through `GpuWatch` (xefm#892). Each render pass
carries a label (`entry -> target`, `screen` for the drawable, `backdrop` for a
frame drawn before the scene is ready), and per-encoder error status is turned
on. A completion handler records each buffer's GPU time. When a buffer fails,
the handler writes a report to stderr and to the unified log (`NSLog`, so it
survives an app launched from Finder). The report holds the error, the state of
each pass (`FAULTED`, or `affected` / `pending` when a pass was only caught up
in someone else's fault), the frame's scene time, size, fade and seed, and the
GPU times of the last 30 frames. Only the first three failures are reported.
After repeated GPU errors macOS refuses every later submission from the
process ("Ignored (for causing prior/excessive GPU errors)"), so later failures
add nothing. On a failure, pull the report out with:

```
log show --last 30m --predicate 'eventMessage CONTAINS "[puikit]"'
```

The report also names the GPU and the scene (`Shader.label`). A buffer macOS
aborted has no GPU time (`GPUEndTime` is left at the largest tick count), so it
reads `n/a (aborted)`.

**A scene the GPU failed on stops (macOS).** A hang, a page fault, refused
submissions, a removed device or a shader stack overflow stops the scene at
once; any other failure stops it after three in a row, since a single "victim
of GPU error/recovery" can be another process's hang. The backend then drops
the GPU layer and paints the plain backdrop, says so on stderr and in the
unified log, and stops the animation tick. It submits nothing more, because
going on after a hang is what makes macOS refuse the process for good. Setting
the same scene again does not bring it back; setting a different one does, and
if macOS refuses the process by then, that one stops too.

### 4.1 Idle parking, and `idle`

An animated background is the one thing that keeps an otherwise-idle app
redrawing forever, so the desktop backends stop it when nobody is watching. No
app opt-in: the ramp lives in `MacOSBackend` / `WindowsBackend`.

After `_BG_IDLE_TIMEOUT` (15s) without input, or as soon as the window loses
focus, the rate eases to zero over `_BG_RAMP_DOWN` (40s) — smoothed at both ends
so the *change in speed* stays under ~0.2% per frame, well below where the eye
reads the ramp itself as motion. At zero the tick unregisters, letting the frame
timer fall back to its idle rate; input re-arms it and it eases back up over
`_BG_RAMP_UP` (15s). The scene's clock counts **animated** time, so a background
parked for ten minutes resumes where it stopped rather than teleporting — which
is why a scene must take all its motion from the `time` uniform and nothing else.

`idle` decides what is left on screen, and it is a property of the **scene**:

- `"freeze"` (default) — the last frame stays. Right when every frame is a
  composed image: a lit interior, a landscape, anything worth looking at still.
- `"fade"` — the scene dissolves into its `backdrop` and parks on an empty frame.
  Right when the scene *is* motion — falling rain, streaming stars, a
  fly-through. Frozen, such a scene is an arbitrary smear of half-drawn objects
  sitting where the animation ran out; it reads as a hang, not a rest state.

**The two want opposite things from the rate, so only one of them ramps it.** A
freezing scene coasts down over `_BG_RAMP_DOWN` — the ramp is how it *arrives* at
the frame it will hold. A dissolving scene keeps full speed and simply goes:
slowing it as well puts a visible deceleration on screen for the entire fade,
which is the "it has stopped" reading the fade exists to avoid. Only presence
ramps for a fade. Once presence hits zero the rate drops outright rather than
coasting — there is nothing left on screen to witness the change, and a 40s coast
on an invisible scene is pure battery. The same asymmetry makes resume cheap: the
rate snaps back to full while the scene is still at zero opacity, so only the
fade-in is ever seen.

The fade is applied by scaling the `opacity` uniform on its way into the buffer,
so **a scene needs no shader change to support it** — provided it ends on the
usual `mix(backdrop, rgb, coverage * opacity)`. A scene that instead *adds* its
color would park on a visible ghost; test for it.

**Reduced motion is not idleness** and never fades, however a scene is marked:
the user is still there, and a slow dissolve is exactly the motion the setting
asks to be rid of, so its rest state is the still frame. That is the one case
where the two ramps diverge, and the reason the fade is tracked separately from
the rate.

The web and Android clients park with these same timings and rules (15 s,
40 s down, 15 s up; reduced motion freezes), counting input on their own side:
in the browser, keys, pointer and wheel events on the page.

---

## 5. `set_surface_opacity` — how the UI gets out of the way

A background is invisible under an opaque UI, so the app/theme has one knob for
"how see-through is the UI":

```python
backend.set_surface_opacity(0.75)
```

It affects **only flat surface fills** (pane and row backgrounds). Text,
strokes, and framed dialog boxes stay opaque so the UI stays legible, and an
opaque overlay group — a modal dialog — is exempt so it occludes rather than
dissolves. It is deliberately separate from `set_background`: one knob, reused
across background kinds. A character grid has no sub-cell alpha, so it ignores
values below `1`.

A fill that *marks* something — a selected row — is a surface fill too, and at
the surface opacity the scene shows through it as much as through the pane: over
a busy scene a marked row over a dark patch can come out the color of an unmarked
row over a bright one. Such a fill names the least opacity it keeps:

```python
ctx.fill_rect(x, y, w, 1, Style(bg=selection), opacity=0.95)
```

`opacity` is a floor, never a cap — under an opaque UI the fill is opaque as
always — and a grid ignores it like the knob itself.

`ListView` and `TreeView` draw their selected row this way, at
`widgets.base.SELECTION_OPACITY` (0.95).

---

## 6. History: why there is no CPU background kind

There used to be a third kind, `Background3D`: line segments generated on the
CPU and stroked by the backend, with an `ANIMATIONS` registry an app extended
with its own scenes. It was removed once every real scene had moved to a shader,
because it lost on every axis:

- cost scaled with what it drew, rather than being per-pixel and density-free
- a whole scene was stroked in **one** color, so gradients were impossible
- it was drawn *inside* the UI's render pass, so animating it repainted the
  entire UI every frame no matter how little it drew — the one that decided it

See git history if you ever need the old implementation.

---

## 7. The foreground (`set_foreground`)

Back to front the window is **background, UI, post effect, foreground**. The
foreground pairs with the background: a scene drawn over everything else,
post effect included - not limited to effects (something crossing in front
of the UI). It is provisional in this release.

- The scene is a `Shader` like a background's - the same sources, `speed`,
  `ink`, `resolution_scale`, `frame_rate`, `idle`, `adaptive_scale` - but it
  is cleared to **transparent**, not to a `backdrop`, and its output is
  **premultiplied** colour whose alpha is how much it covers.
- It takes no input: every click and scroll reaches the UI.
- `opacity` is advisory, as a background's, and keeping the UI legible is
  the scene's own responsibility; PuiKit enforces no cap.
- It runs and parks as a background does (idle, reduced motion, frame rate),
  with its own `SceneMotion` (`_scene_motion`, shared with the background's
  state machine) and its own share of the GPU.
- **Budgets.** `set_scene_budget(background=0.25, foreground=0.25)` sets each
  scene's share of the GPU's time; a change measures them again. The scene
  says whether it may be softened (`adaptive_scale`), the app how much GPU it
  may use. A post effect is never counted.
- Capability `foreground_shader`; a backend without it no-ops.
- A `Scene` (a render graph, [`gpu.md`](gpu.md)) is a foreground too, under
  `foreground_scene`: its screen starts transparent, and a composite pass
  scales its colour by `opacity` times the idle fade.

| Backend | Realization |
|---|---|
| macOS | A second `CAMetalLayer` at the top of the container (over the UI view and the post effect's layer), not opaque; its renderer clears to transparent (`MetalBackground.transparent`). Drawn with each UI frame and by its tick between them, as the background's. A `Scene` gets `MetalSceneRenderer` (`_metal_scene.py`) on the same layer instead: the app's frame, then a composite pass for the opacity and a smaller frame's corner. |
| Windows | A second `D3DShaderBackground` on the backend's device, cleared to transparent (`transparent`), rendered before the frame's batch opens as the background's is, and drawn last with premultiplied alpha (`dc_wrap_texture_as_bitmap(premultiplied=True)`): over the UI, or over the post effect's composite and overlays when there is one. Its tick only advances its motion; the frame the tick asks for renders it. |
| Web | A canvas of its own over the UI (z 1) and the post effect (z 2), taking no pointer events; the client's scene module (`makeScene`, the background's too) with a premultiplied-alpha WebGL2 context that clears to transparent before each frame. A `foreground` message (the background's shape) carries the scene, a `budget` message the shares; both are sent again on a reload. |
| Android | The app's top layer: every layer of the main window is a SurfaceControl of the app's own under the PocketView's surface, in an order it sets (background, UI, post effect, foreground; XeFM Pocket's SceneLayer, EffectLayer). The foreground is the background's scene machinery cleared to transparent, its buffer the scene's size, stretched by the compositor. The `foreground` and `budget` messages are the web's. |

## 8. Relationship to other systems

- [`post_effects.md`](post_effects.md) — the over-the-UI twin
- [`rendering_system.md`](rendering_system.md) — the display list a background
  sits beneath
- `examples/background_shader/main.py` — the runnable feasibility demo
