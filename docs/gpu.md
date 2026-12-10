# GPU scenes (`puikit.gpu`, @preview)

A 3D scene in PuiKit is a **render graph** (`puikit.gpu.graph`, #308):
resources, pipelines and passes described as data, with a built-in value or
an app-declared parameter feeding each uniform block member. The backend
runs it with no per-frame Python, so the same graph runs on Metal (macOS),
Direct3D 11 (Windows), and WebGL 2 / GL ES on the web and Android. Shaders
are GLSL 450, compiled by [`puikit.shaderc`](shaderc.md).

The graph itself (what it describes, the built-ins, parameters, the checks)
is [`render_graph.md`](render_graph.md). This page covers where a graph is
drawn, the types it shares with `puikit.gpu`, and the layer underneath,
which is internal.

| Where | Takes | Capability |
|---|---|---|
| In the layout | `puikit.widgets.SceneView(graph=...)` | `scene_view` |
| Behind or over the window | `backend.set_background(Scene(graph=...))`, `set_foreground(...)` | `background_scene`, `foreground_scene` |
| Offscreen, to pixels | `gpu.Offscreen(graph).render(w, h, time=...)` | (a GPU backend on this machine) |

## On screen: `SceneView`

`SceneView(graph=g, params=None, animate=True, depth=True, fallback=..., on_pointer=None, on_scroll=None)` is a widget
that takes the rect layout gives it and runs the graph there.
`view.set_params(**values)` changes parameters at event rate, eased on the
side that draws (each parameter's `smooth`, or `transition=`).

```python
view = SceneView(graph=globe_graph(), on_pointer=lambda u, v: view.set_params(light=...))
panel.set_layout(VSplit(Item(title, size="content"), Item(view, weight=1)))
```

- `animate=True` (the default) redraws every display frame. With
  `animate=False` it redraws only when the UI renders. Either way a view is
  drawn at most once per display refresh, unless its size changed. While the
  window is resized live, frames present with the resize's Core Animation
  transaction, so the picture keeps up with the edge.
- The UI stays on top. On macOS each view has a CAMetalLayer of its own
  under the UI view (over a shader background), and the UI's raster leaves the
  view's rect transparent. A popup, a menu or a dialog over the view covers it
  as it covers any widget, and a view scrolled half out of its pane shows only
  the half that is in.
- If the graph fails (a shader that does not compile, a binding that does
  not match), the view stops. It shows the error where the picture was and
  writes it to stderr once; the rest of the UI keeps running.
  `view.restart()` starts it again, clock and frame count from zero.
- Without the `scene_view` capability (macOS only for now: a terminal,
  Windows and the web lack it) the view shows its `fallback` text.

## Behind or over the window: `Scene`

The same graph runs as the window's background or foreground when it is
wrapped in a `puikit.Scene` and set as a `Shader` is:

```python
backend.set_background(Scene(graph=g, backdrop=theme.background))
backend.set_foreground(Scene(graph=overlay, opacity=0.7))
backend.set_surface_opacity(0.35)            # let the background through the panes
backend.set_scene_params("background", light=(0.3, 0.8, 0.5))
```

The backend runs a `Scene` with a `Shader`'s machinery - its tick, the idle
fade or freeze (`idle`), `frame_rate`, `resolution_scale` / `pixel_density`,
the render scale calibration against the scene's share of the GPU
(`adaptive_scale`, `set_scene_budget`), live resize. What a graph sees:

- `g.TIME` is the scene's clock (`speed` applied, slowed and parked with the
  idle rules). `g.SEED`, `g.SEED_PREV` and `g.SEED_MIX` are a Shader's seeds.
- The screen starts as the `backdrop` (opaque) for a background, transparent
  for a foreground. A foreground draws premultiplied colour, its alpha how
  much it covers; it never takes input.
- `opacity` and the idle fade are applied by the backend after the graph (a
  foreground's colour scaled, a background mixed over its backdrop), unless
  the graph reads `g.OPACITY` and says it applies it itself
  (`RenderGraph(opacity="scene")`).
- At a render scale below 1 the screen target is smaller, scaled up by the
  compositor.
- A graph that fails stops the scene: the error goes to stderr once, a
  background shows its backdrop and a foreground goes away. Setting a new
  `Scene` starts it again.
- A backend without `background_scene` / `foreground_scene` no-ops, as for a
  Shader.

## Offscreen: `gpu.Offscreen`

For tests, thumbnails and tools, `gpu.Offscreen` draws a graph to pixels with
no window, on this machine's GPU (Metal or Direct3D 11):

```python
from puikit import gpu

off = gpu.Offscreen(graph, params={"tint": (255, 160, 64)})
pixels = off.render(480, 300, time=12.0)         # RGBA rows, top first, tightly packed
off.set_params(tint=(64, 160, 255))              # at once; transition= to ease
```

- The graph keeps its state between calls: what its `once` and `change`
  passes baked, and its parameters' values. Its images are loaded before the
  constructor returns.
- `render(width, height, *, time, seed, seed_prev, seed_mix, scale, opacity,
  clear, format)`: the frame's built-ins, as a backend hands a `Scene` them;
  `clear` is what the screen starts as (transparent by default); `format` one
  of `gpu.TEXTURE_FORMATS` (`rgba8unorm` by default).
- `gpu.Offscreen.available()` says whether this machine has a GPU backend;
  without one the constructor raises `gpu.GpuError`, as `render` does for a
  graph that fails. `off.backend` names the one drawing (`"metal"`,
  `"d3d11"`).

## The types a graph shares with `puikit.gpu`

A graph's pipelines are described with these, from `puikit.gpu`:

- **`VertexBufferLayout(stride, attributes, step_mode="vertex")`** and
  **`VertexAttribute(location, format, offset=0)`**: one vertex buffer slot. A
  format is WebGPU's (`float32x3`, `unorm8x4`, `uint32`…; `VERTEX_FORMATS`).
- **`ColorTarget(format, blend=None)`** with **`Blend`** /
  **`BlendComponent`**, and `BLEND_OVER` (premultiplied), `BLEND_ADD` and
  `BLEND_MAX` ready made. `TEXTURE_FORMATS` lists the formats.
- **`Primitive(topology="triangle-list", cull_mode="none", front_face="ccw")`**
  and **`DepthStencil(format="depth32float", depth_write=True, depth_compare="less")`**.
- **`GpuError`**: what a failing graph or `Offscreen` raises.

`puikit.gpu.mat` holds plain-Python 4x4 helpers (`perspective`,
`orthographic`, `look_at`, `translation`, `rotation`, `scale`, `multiply`,
`transform`) for values an app computes once, such as a parameter.

## Conventions

The same as WebGPU, Metal and Direct3D, on every backend:

- clip space has y up and depth 0..1;
- texture row 0 is the top, in uploads and in readback;
- counter-clockwise triangles face front.

## The demos

`examples/gpu_demos` holds the 3D demos, each a render graph
([`graphs.py`](../examples/gpu_demos/graphs.py)) with what the pointer and
the wheel set. They run in a window, in the demo catalog's **3D** page, and
offscreen in `tests/test_gpu_demos.py`:

```bash
python examples/gpu_demos/main.py      # left/right switch, 1-9 jump, b where, d dialog, q quit
```

| Demo | Exercises |
|---|---|
| Globe | a mesh with a camera computed in the shader, an image with its mips, parameters from the pointer and the wheel |
| Starfield | points from `gl_VertexIndex`, `max` and additive blends, an `int` parameter as the draw count |
| HDR bloom | `rgba16float` targets, a half-size target, five passes, texel steps from `textureSize` |

`b` runs the current demo in a view, as the background or as the
foreground. One that paints every pixel (`paints_all`: bloom) runs as a
foreground at 0.7, so the UI stays readable under it.

## Platform notes

The graph runs on each backend's own GPU API; the checks are the same
everywhere, so a graph that runs on one runs on the others.

- **Direct3D 11.** Stages are translated to HLSL 5.0 by `shaderc` and
  compiled by `D3DCompile`, cached. No storage buffers or storage textures
  yet. A point is one pixel wide; `gl_PointCoord` reads the point's centre.
  HLSL's compiler refuses an implicit-gradient sample (`texture`) in a loop of
  varying length: sample with `textureLod` there, as a ray march should
  anyway. Without glslang and SPIRV-Cross, stages come from a precompiled
  bundle ([`shaderc.md`](shaderc.md)).
- **Metal.** Textures live in private GPU memory; `Offscreen.render` copies
  the frame to a shared buffer and waits for the GPU, so it is for tests and
  tools, not per-frame work.
- **WebGL 2 / GL ES.** See [`render_graph.md`](render_graph.md) §9 for the
  formats a client may not render to.

## The layer underneath (internal since 1.54)

Graphs run on an imperative layer - a device, command encoders, render
passes, in WebGPU's shape - that PuiKit keeps for its own executors
(`puikit/gpu/_device.py`, `_metal.py`, `_d3d11.py`, `_runner.py`). It is not a
public API: it exists only on Metal and Direct3D 11, and a scene written on it
could not run on the web or Android, where the graph is executed by the
client. Apps describe a graph instead.

Until 1.54 these names were public (@preview). They still resolve, each with
a `DeprecationWarning`, and are removed in **PuiKit 1.56**:

| Was | Use |
|---|---|
| `gpu.Device`, `gpu.ColorAttachment`, `gpu.DepthAttachment`, `gpu.available_backends`, `gpu.validate_pipeline`, `gpu.validate_interface` | a render graph, drawn with `gpu.Offscreen`, `Scene(graph=)` or `SceneView(graph=)`; `gpu.Offscreen.available()` |
| `gpu.graph.render(device, graph, w, h, ...)` | `gpu.Offscreen(graph).render(w, h, ...)` |
| `gpu.graph.GraphRunner`, `gpu.graph.ParamState` | `gpu.Offscreen`, `Scene(graph=)`, `SceneView(graph=)`; `Offscreen.set_params`, `Backend.set_scene_params`, `SceneView.set_params` |
| `Scene(draw=...)`, `SceneView(draw)`, `SceneView.restart(draw)` | `Scene(graph=...)`, `SceneView(graph=...)` |
| `puikit.SceneFrame`, `puikit.widgets.SceneFrame` | (a graph reads the frame's values as built-ins: `g.TIME`, `g.RESOLUTION`…) |
