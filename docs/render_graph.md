# Layer 2: the render graph — Design (#308)

Status: phases 1-4 (§11) are implemented, @preview. `puikit.gpu.graph` runs
on every GPU backend:

- the Python executor on Metal (macOS) and Direct3D 11 (Windows): in a
  `SceneView`, as the background and as the foreground;
- the WebGL2 executor in the web client;
- the GL ES 3 executor in XeFM Pocket (Android).

The last two run the background and foreground only. Phase 5 is not started.
The decisions in §12 are taken; §14 lists what phases 2-4 added. Since
PuiKit 1.54 the render graph is the public 3D API and Layer 1 is internal
(§15). Where a graph is drawn (`SceneView`, `Scene`, `gpu.Offscreen`) is in
[`gpu.md`](gpu.md).

The tie-breaker for every choice here: first, can XeFM's backgrounds be
built on it; second, does it close off a later extension.

## 1. Why a second layer

Layer 1 runs the app's Python `draw(frame)` every frame. That is the right
shape when the app makes its state every frame (a simulation, a plot, a 3D
view that follows input), and it cannot work where the GPU is not driven
from Python:

- **Web.** The scene runs in the browser, which may be on another machine.
- **Android.** The scene runs on the app's own GL ES surface, driven from
  Kotlin.

There, the backend can only send a description, and the client runs it.

The `Shader` graph already does this for XeFM's backgrounds: passes,
targets, bakes and geometry passes run on all four platforms from one GLSL
source. But its contract is fixed by those scenes:

- one uniform struct;
- `pass_params`;
- vertices only from `gl_VertexID`;
- no vertex buffers.

It also gives the app no way to change a running scene except replacing it.

Layer 2 is that graph rebuilt on Layer 1's terms:

- shaders are GLSL 450 through `puikit.shaderc`;
- the app declares every input format, as in WebGPU;
- the app declares **parameters** it can change at event rate, without
  per-frame Python and without replacing the scene.

## 2. Goals and limits

Goals:

1. **One description, every GPU backend.** The graph is plain data. Each
   backend runs it with its own executor:
   - Python over `puikit.gpu` on Metal, and on Direct3D 11 once
     `puikit.gpu` has it;
   - JavaScript over WebGL2 on the web;
   - Kotlin over GL ES 3 on Android.
2. **No per-frame Python** on any backend. Anything that changes every frame
   is a function, on the GPU, of the built-in values (§5) and the parameters.
3. **Event-rate control.** `set_scene_params` changes declared parameters.
   A change costs:
   - a few bytes on the desktop backends;
   - one small message on web and Android.

   Changes may be smoothed on the side that draws.
4. **The four surfaces.** The same graph runs:
   - in a `SceneView`;
   - as the background;
   - as the foreground;
   - offscreen.
5. **The app chooses formats.** It chooses vertex layouts, uniform blocks,
   texture formats and blends, checked against the shader's reflection as
   Layer 1 does.

Limits of version 1, all set by GL ES 3.0 / WebGL2:

- No compute and no storage buffers.
- Float render targets only where the GPU renders to them. On WebGL2 that
  needs `EXT_color_buffer_float`, so the graph must allow for an `rgba8`
  fallback (§9).
- Nothing evaluated on the CPU per frame. In particular there are no matrix
  expressions: a camera that moves with time is computed in a shader, and a
  camera the app moves comes in as a parameter (§6).

## 3. Shape: `Scene(graph=...)`

The surface settings stay on `puikit.Scene`:

- `backdrop`, `opacity`, `speed`;
- `resolution_scale`, `pixel_density`, `frame_rate`;
- `idle`, `adaptive_scale`, `label`.

The content is either Layer 1's `draw` or Layer 2's `graph`, exactly one:

```python
from puikit import Scene
from puikit.gpu import graph as g

backend.set_background(Scene(graph=GLOBE, backdrop=theme.background,
                             params={"light": (0.3, 0.8, 0.5)}))
view = SceneView(graph=GLOBE)
```

`Scene.params` sets initial values over the graph's defaults.

What the backend already does for a Scene stays the same for both kinds of
content:

- the clock, the idle rules, the render-scale calibration and the budgets;
- live resize;
- the composite pass that applies opacity and the fade (`_metal_scene.py`).

On the desktop, a graph *is* a Layer 1 draw: the Python executor is a
`draw(frame)` (§8). So `MetalSceneRenderer`, and its Direct3D twin to come,
run both.

## 4. The description

A `RenderGraph` is frozen data in five parts.

```python
GLOBE = g.RenderGraph(
    params=[
        g.Param("light", "vec3", default=(0.4, 0.6, 0.7), smooth=0.4),
        g.Param("spin", "float", default=1.0, smooth=1.0),
        g.Param("highlight", "vec4", default=(0, 0, 0, 0)),
    ],
    textures=[
        g.Image("earth", "assets/earth.jpg", format="rgba8unorm-srgb", mip_levels="full"),
        g.Target("depth", format="depth32float"),             # sized with the screen
    ],
    samplers=[
        g.Sampler("map", filter="linear", address=("repeat", "clamp-to-edge"),
                  mipmap_filter="linear"),
    ],
    buffers=[
        g.Buffer("sphere", vertex_bytes, "vertex"),
        g.Buffer("sphere_idx", index_bytes, "index"),
    ],
    pipelines=[
        g.Pipeline("globe", GLOBE_GLSL,
                   buffers=[gpu.VertexBufferLayout(32, (...))],
                   targets=[gpu.ColorTarget(g.SCREEN_FORMAT)],
                   depth_stencil=gpu.DepthStencil()),
    ],
    passes=[
        g.Pass(color=[g.Color(g.SCREEN, clear=g.CLEAR)],
               depth=g.Depth("depth"),
               draws=[g.Draw("globe", vertex_buffers=["sphere"], index_buffer="sphere_idx",
                             count=index_count,
                             bindings={0: g.Block({"time": g.TIME, "aspect": g.ASPECT,
                                                   "light": g.param("light"),
                                                   "spin": g.param("spin")}),
                                       1: ("earth", "map")})]),
    ],
)
```

### 4.1 Resources

| Kind | Fields | Notes |
|---|---|---|
| `Target(name, size=SCREEN or (w, h[, d]), scale=1.0, format, mip_levels=1, depth=1)` | A texture the passes write. | Sized with the screen (times `scale`) and reallocated on resize, or an absolute size that lives as long as the scene. 3D through `(w, h, d)`. Formats are Layer 1's (`TEXTURE_FORMATS`). |
| `Image(name, path_or_bytes, format, mip_levels)` | An image the passes sample. | Decoded off the UI thread as `Shader` textures are (`_bg_textures`). Web gets it by URL, Android by path. |
| `Buffer(name, data, usage)` | Vertex, index or uniform data made once by the app's Python (a mesh, a table). | Static. Changing it means a new graph. Shipped to clients as binary beside the description (§7). |
| `Sampler(name, filter, address, mipmap_filter)` | As `device.create_sampler`. | |

`SCREEN` is the surface's colour target. Its format is the backend's
(`g.SCREEN_FORMAT`, resolved when the graph is run), and its size is the
frame's.

### 4.2 Pipelines

`Pipeline(name, source, fragment_source=None, vertex_defines, fragment_defines,
buffers, targets, primitive, depth_stencil)` takes the same arguments as
`device.create_render_pipeline`, checked the same way (`validate_pipeline`
and reflection).

A `ColorTarget` names a format or `g.SCREEN_FORMAT`.

### 4.3 Passes

`Pass(color, depth=None, draws, when="frame", slices=None, level=0)`:

| Field | Meaning |
|---|---|
| `color` | `Color(target, load="clear", clear=(r, g, b, a) or g.CLEAR, slice=0, level=0)`: Layer 1's `ColorAttachment` by name. `g.CLEAR` is the surface's clear (the backdrop as a background, transparent as a foreground or in a view), Layer 1's `frame.clear`. |
| `depth` | `Depth(target, load, clear)`. |
| `draws` | One or more `Draw(pipeline, vertex_buffers, index_buffer, count, instances=1, first=0, bindings)`. `count` and `instances` take an int or `g.param("n")` (an `int` parameter). |
| `when` | `"frame"`: every frame. `"once"`: a bake, run when the scene is set and its images have loaded. `"change"`: a bake run again whenever a parameter it reads changes. |
| `slices` | Run the pass once per slice of a 3D colour target (`g.SLICE` is the index), as `Shader` bakes do. |

Bindings go by binding number, as in Layer 1:

- `(texture, sampler)` names for a sampled texture;
- a buffer name for a uniform buffer;
- `Block({...})` for a uniform block packed per draw.

A `Block` maps each member of the shader's block to a **value source**:

- a built-in (§5);
- `g.param(name)`;
- a constant.

Reflection names the block and its members. A member nobody feeds, or a
value of the wrong shape, is an error when the graph is made, not when it
draws.

### 4.4 Checks

Names are per kind: a texture and a sampler may share one, since where a
name is used says which kind it is. Each check raises `GraphError`, which
says what does not fit.

**When the graph is made** (`RenderGraph(...)`, no GPU and no compiler):

- unknown names, or names used as the wrong kind;
- a pass reading what nothing wrote this frame or in a bake;
- a pass reading its own output;
- a `"frame"` pass writing a bake's output;
- `SCREEN` written by a pass other than the last of the frame passes, or
  not written at all;
- a bake writing `SCREEN` or a screen-sized target, or reading a target no
  earlier bake wrote;
- a `"change"` bake that reads no parameter;
- a draw whose pipeline disagrees with its pass (target count and formats,
  depth, vertex buffer count);
- counts that are not whole numbers or `int` parameters.

**When the executor first builds the graph for a device** (it compiles the
shaders, so reflection is known):

- everything `device.create_render_pipeline` checks;
- a binding a stage declares that the draw does not give;
- a block member nothing feeds, or a value given for a member the block
  does not have;
- a value source whose size does not match its member (a `vec3` parameter
  for a `vec4`);
- a 2D texture bound where the shader samples a 3D one, or the reverse.

A failure there stops the scene as a draw that raises does. A binding the
draw gives that neither stage declares is not an error: it is not bound, so
the passes of one source may share a binding table and each pipeline takes
what its entry point reads.

Version 1 keeps `Shader`'s rule that the screen is written once, last.

## 5. Built-in values

These are the values the side that draws computes each frame. They are the
same everywhere, which is what lets a client run a graph alone.

| Name | Type | Value |
|---|---|---|
| `TIME` | float | The scene's clock: `speed` applied, slowed and stopped by the idle rules. |
| `FRAME` | int | Frames drawn since the scene was set. |
| `RESOLUTION` | vec2 | `SCREEN`'s size in pixels (the frame's, at the render scale). |
| `ASPECT` | float | `RESOLUTION.x / RESOLUTION.y`. |
| `PIXEL_SCALE` | float | Render pixels per point. |
| `SEED`, `SEED_PREV`, `SEED_MIX` | float | The scene seeds (`_bg_seed`), as a `Shader` has them. |
| `SLICE` | int | The slice a `slices` pass is writing. |
| `TARGET_SIZE` | vec3 | The size of the pass's first colour target. |
| `OPACITY` | float | The scene's `opacity` times the idle fade, 0..1 (a `Shader`'s `opacity` uniform). |

By default the composite applies the opacity and the idle fade, putting the
screen output (premultiplied) over the backdrop times them. A graph made
with `RenderGraph(opacity="scene")` answers them itself, reading `OPACITY`
(a scene that fades only part of its picture when the app idles), and the
composite puts its output over the backdrop whole.

There is no `ink` and no `backdrop` value. Theme colours are parameters,
which the app sets when the theme is applied (§6), and the clear is
`g.CLEAR`.

## 6. Parameters and events

### 6.1 Declaring

`Param(name, type, default, smooth=0.0, min=None, max=None)`:

- `type` is one of:
  - `float`, `vec2`, `vec3`, `vec4`;
  - `int`;
  - `color` (an sRGB `(r, g, b[, a])` 0-255, delivered as a linear `vec4`);
  - `mat4`.
- `smooth` is a time constant in seconds. A new value is approached
  exponentially on the side that draws, so values sent at event rate move
  smoothly. `int` and `mat4` are never smoothed, because matrices do not
  interpolate componentwise.
- `min` / `max` clamp the value.

### 6.2 Changing

```python
backend.set_scene_params("background", light=(0.1, 0.9, 0.4), highlight=(x, y, 1, 0))
backend.set_scene_params("foreground", progress=0.42, transition=0.3)
view.set_params(spin=0.0)
```

- A name the graph does not declare, or a value of the wrong shape, raises
  `ValueError`: that is a mistake in the app's code.
- Values take effect on the next frame drawn.
- `transition=` overrides the declared `smooth` for this call. `0` jumps.
- Calls between two frames fold into one, the latest value winning. A mouse
  move per event is therefore fine: a client gets at most one message a
  frame.
- A change **wakes a parked scene**. A scene that has frozen or faded for
  idle draws again until the change has settled (including its smoothing),
  then parks again.
  - Under reduced motion, smoothing is skipped: the value jumps and one
    frame is drawn.
- `"change"` bakes that read a changed parameter run before the next frame.
- `Scene(..., params=)` sets values when the scene is set. They apply at
  once, with no smoothing.

### 6.3 Per backend

| Backend | Delivery |
|---|---|
| macOS, Windows | Stored on the UI thread. The executor reads the current (smoothed) values when it packs each `Block`. |
| Web | A `scene_params` message `{layer, values, transition}`, at most one per frame per layer, sent again after a reload. The client smooths and packs. |
| Android | The same message, to the Kotlin executor. |

### 6.4 What parameters are for

Parameters cover anything the app knows and the GPU does not:

- **Theme values**: colours, exposure, options XeFM bakes into its source
  today as constants.
- **Event-driven state**: the selected item's position, the focused pane's
  rectangle, a task's progress, a hover point.
- **A camera the app controls**: a `mat4` made with `puikit.gpu.mat` when the
  user drags, sent as it changes.

Motion that runs by itself (an orbit, a drift, a pulse) is a function of
`TIME` in the shader, as XeFM's scenes already are.

## 7. Wire format

The executors outside Python receive the graph as data:

- **A JSON document.** Resources, pipelines (with reflection: block layouts
  and binding numbers), passes, parameters (declaration and current value),
  and the Scene's surface settings.
- **Per pipeline, GLSL ES 3.00 per stage.** Made by SPIRV-Cross from the
  same SPIR-V the desktop backends use (`shaderc` target `essl300`), so a
  client needs no shader toolchain.
- **Buffers and images as binary.**
  - Web: by URL, as `Shader` textures are now.
  - Android: by path.

Sent with the `background` / `foreground` messages that carry a `Shader`
graph today, with `kind: "rgraph"` and the document under `graph`.
`puikit/gpu/_wire.py` (`graph_message`) makes it; its module docstring is
the reference for the fields. A parameter change is a message of its own:
`{"type": "scene_params", "layer", "values", "transition"}`.

The Python side therefore needs the toolchain (glslang and SPIRV-Cross) or
the precompiled bundle ([`shaderc.md`](shaderc.md)) to make the ESSL. On
Android, Python runs on the device without the tools, so **an Android app
ships the bundle of its graphs' stages**.

The ESSL vertex stages are written with y negated (`--flip-vert-y`), so a
GL target's rows land as on Metal and Direct3D: row 0 at the top, `v = 0`.
The client's composite then draws the frame upside down onto the canvas,
and its front face is the other winding.

## 8. Executors

All executors share the same steps:

1. Allocate resources: screen-sized targets again on resize, bakes once.
2. Build the pipelines.
3. Run the bakes.
4. Each frame:
   - advance the smoothing of parameters;
   - pack each `Block` from the built-in values and the parameters, by the
     reflection offsets;
   - record the frame passes in order.

The surface's composite pass applies opacity and the fade, as for a Layer 1
`Scene`.

| Executor | Where | Notes |
|---|---|---|
| Python | `puikit/gpu/_runner.py`, on Layer 1 (internal) | Runs on Metal and Direct3D 11. Also behind `gpu.Offscreen(graph).render(width, height, time=)`, which returns pixels, for tests and thumbnails. |
| JavaScript | the web client (`makeRenderGraph` in `client.js`) | WebGL2. Checks `EXT_color_buffer_float` (§9). |
| Kotlin | XeFM Pocket's `RenderGraph.kt` | GL ES 3; a port of the JavaScript one. |

`tests/test_render_graph_webgl.py` pins the WebGL2 executor to the Python
one on Metal. It runs the client's own code in headless Chrome
(`tests/webgl_harness.py`) and compares pixels: orientation, parameters
and colours, bakes, 3D slices, vertex and index buffers, and the demo
graphs. The Kotlin executor is a line-for-line port of the JavaScript one
and is checked by eye in the emulator.

## 9. Formats a GL ES client may not render to

A `Target` may name `fallback="rgba8unorm"`. A client that cannot render to
its format uses the fallback, and the shader gets
`#define PUIKIT_FALLBACK_<target> 1`, so it can encode HDR (for example
divide by a fixed range). A target without a fallback that the client
cannot render to fails the scene. The client then shows the backdrop and
reports it, as a compile error does today.

## 10. Relationship to `Shader`

- `Shader` stays as it is: released, stable, used by XeFM. It is not
  deprecated by this.
- Since 1.54 a Shader with only `source_glsl` runs as a graph on Metal and
  Direct3D 11 where its stages can be had (§16). Hand-written MSL and HLSL,
  and the web's GLSL ES, run as before.
- Later, `Shader` can become a front end that builds a `RenderGraph`:
  - its `BackgroundUniforms` and `PassUniforms` as `Block`s fed by built-ins;
  - its passes and targets as passes and targets;
  - its geometry passes as draws with no vertex buffer.

  Then each platform has one executor instead of two. This is optional, and
  only worth doing once Layer 2 runs everywhere.
- XeFM's scenes move to `RenderGraph` one at a time, each gaining
  parameters. Earth is a good first one: its options become parameters, and
  its look table and seeds stay as they are.

## 11. Phases

1. **Data model and Python executor on Metal.**
   - `RenderGraph`, checks, built-ins, parameters, `Scene(graph=)`,
     `SceneView(graph=)`, `set_scene_params`, offscreen `g.render`.
   - Some of the demos rewritten as graphs: Globe, Bloom, Starfield.
   - One demo driven by parameters: the light follows the mouse.
2. **Wire format and the WebGL2 executor.** Done.
3. **Precompiled bundle, then the GL ES executor on Android.** Done.
4. **Direct3D 11 for `puikit.gpu`**, which brings Layer 1 and Layer 2 to
   Windows. Done.
5. **XeFM's first scene on `RenderGraph`** with parameters; `Shader` as a
   front end if still wanted.

Capabilities:

- **Surface capabilities**: `background_scene`, `foreground_scene`,
  `scene_view` (as now).
- **Content capabilities**:
  - `scene_draw`: Layer 1, per-frame Python. macOS and Windows.
  - `scene_graph`: Layer 2. macOS, Windows and the web. On Android, when
    the app says it runs graphs: its resize message carries
    `"features": ["rgraph"]`.

A backend takes a Scene on a surface when it has both the surface capability
and the content capability. Otherwise it no-ops, as now.

## 12. Decisions (2026-12-09)

All taken as proposed.

1. **The name is `RenderGraph`**, the industry's term for a pass graph.
2. **No CPU expressions in version 1.** Cameras and the like are computed in
   shaders from `TIME` (as XeFM's Earth computes its camera in a pass), or
   come in as `mat4` parameters. Adding value sources later is additive: a
   new kind of value source in `Block`, implemented by each executor.
3. **Static buffers only.** XeFM's scenes make their geometry from vertex
   and instance ids, so none needs more. A buffer the app replaces at event
   rate can come later as a new parameter type (a buffer parameter) without
   changing what is there.
4. **One screen write, last.** The surface's composite applies opacity
   after it. Several screen passes can be allowed later by relaxing the
   check, since nothing else depends on it.
5. **`Shader` as a front end** is decided after phase 3.

## 13. What phase 1 added beyond the design

- `SceneView(on_pointer=, on_scroll=)`: the pointer's place over the view
  (0..1) and wheel steps, which a graph's parameters usually follow.
- `GraphRunner` and `render(device, graph, w, h, time=, params=)` were
  public, for tests, thumbnails and an app's own surfaces. Since 1.54 they
  are internal; `gpu.Offscreen` replaces them (§15).
- The demos have three graphs (`examples/gpu_demos/graphs.py`): a globe
  whose light and distance follow the pointer and the wheel, a starfield
  whose star count is an `int` parameter, and an HDR bloom whose glow
  follows the pointer. They run in the catalog's **3D** page and in
  `gpu_demos/main.py`, in a view, as the background and as the foreground.

Not yet, compared with `Shader`:

- A `slices` bake runs every slice in its first frame; `Shader` spreads a
  3D bake over several frames.
- Per-pass GPU timing (`PUIKIT_PASS_TIMES`) and per-pass labels in a GPU
  failure report.

## 14. What phases 2-4 added

- **The wire format** (`puikit/gpu/_wire.py`, §7). It refuses what GL ES
  3.0 cannot run, such as storage buffers, with the reason.
- **`graph.check_reflection`**: the binding checks of `GraphRunner`, shared
  with the wire format, so a graph a client gets has passed the same
  checks as one Python runs.
- **The web backend** takes `Scene(graph=)` as the background and
  foreground (`scene_graph`, no `scene_draw`). Buffers and raw images go
  by URL (`/image/<token>`), as image files do.
- **The Android backend** sends buffers and raw images as files. It turns
  on `background_scene`, `foreground_scene` and `scene_graph` when the app
  says it runs graphs.
- **The precompiled shader bundle** ([`shaderc.md`](shaderc.md)). PuiKit's
  own stages (the scene composite) ship in `puikit/shaderc/builtin.zip`,
  so a Scene's composite needs no tools on Windows.
- **`puikit.gpu` on Direct3D 11** (`puikit/gpu/_d3d11.py`), the same API
  as Metal, with the same checks; `Device("d3d11")`. The Windows backend
  runs `Scene(draw=)` and `Scene(graph=)` with `D3DSceneRenderer`
  (`puikit/backends/_d3d_scene.py`). Its limits ([`gpu.md`](gpu.md)):
  - no storage buffers or textures yet;
  - a point is one pixel, and `gl_PointCoord` reads the point's centre
    (the device lacks the `point_size` capability);
  - a texture sampled in a loop of varying length is sampled with
    `textureLod`, which HLSL's compiler requires.

Not yet:

- A `SceneView` on the web and Android: those clients run a graph on a
  surface only.
- Per-pass GPU timing on the client executors.

## 15. Layer 1 internal (PuiKit 1.54)

Layer 1 exists only on Metal and Direct3D 11: a scene written on it cannot
run on the web or Android, where the client executes the graph. Porting it
there would mean a per-frame Python round trip or a second GPU API in each
client. A game-engine-like use grows the graph instead (per-frame data as
parameters, buffer parameters later), so Layer 1 became the part the
executors run on rather than an app API:

- `puikit.gpu` keeps what a graph's pipelines are described with
  (`VertexBufferLayout`, `ColorTarget`, `Primitive`, `DepthStencil`, the
  blends, the format tables, `GpuError`) and gains `gpu.Offscreen`.
- The device, encoders and attachments moved to `puikit/gpu/_device.py`; the
  Python executor (`GraphRunner`, `ParamState`, `render`) to
  `puikit/gpu/_runner.py`.
- `Scene(draw=)`, `SceneView(draw)` and `SceneFrame` are deprecated.
- The demos are graphs only; the Layer 1 demos are gone, and the cube that
  `tests/test_gpu.py` draws lives in `tests/gpu_cube.py`.

The old public names resolve with a `DeprecationWarning` until they are
removed in PuiKit 1.56 (the table in [`gpu.md`](gpu.md)). The capability
`scene_draw` stays while `Scene(draw=)` does.

## 16. A GLSL-only `Shader` as a graph (PuiKit 1.54)

`puikit/backends/_shader_graph.py` describes a Shader's passes as a
`RenderGraph`, and the macOS and Windows backends run a Shader with only
`source_glsl` as that `Scene(graph=)` - replacing the textual
GLSL -> MSL / HLSL translators (#305) wherever the stages can be had (the
compiler there - puikit-shaderc or the command-line tools - or a bundle
holding them). The translators stay as the fallback, which warns, until
PuiKit 1.56.

- One uniform block (binding 0) carries the prelude's names; `pass_inputs`
  comes from an internal value source (`graph._InputSizes`, Python executor
  only), the sizes of the textures the draw binds.
- Sampler slot N is binding N+1. Varyings get one location per name, so the
  two stages, compiled from one text, agree.
- A geometry pass maps GL's clip space onto the graph's: depth halved onto
  0..w, and y turned over for an offscreen target (GL fills it bottom row
  first), not for the screen. Points are quads of six vertices on every
  backend, `gl_PointSize` and `gl_PointCoord` kept.
- The graph answers its opacity (`opacity="scene"`); the screen pass clears
  to the frame's clear, the backdrop, as a Shader's screen starts.
- A Shader draws, through the graph, what it draws translated: the test
  scenes exactly and every XeFM scene within 1/255 on Metal
  (`tests/test_shader_graph.py` compares the two wherever both run).
