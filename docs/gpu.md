# The GPU API (`puikit.gpu`, @preview)

`puikit.gpu` is layer 1 of PuiKit's 3D system (#308): direct calls that make
buffers, textures and pipelines and record draws, in the shape WebGPU gives
them. Shaders are GLSL 450, compiled by [`puikit.shaderc`](shaderc.md). The
app decides every input format: vertex layouts, uniform blocks and bindings
come from the Python code and the shader, not from PuiKit.

The API runs on Metal (macOS) and Direct3D 11 (Windows): offscreen, in a
`SceneView`, and as the window's background or foreground (a `Scene`).
`gpu.Device()` picks the platform's; `gpu.available_backends()` lists them.
Layer 2 (the declarative scene) also runs on the web and Android, where
there is no layer 1; see [`render_graph.md`](render_graph.md).

## A frame

```python
from puikit import gpu

device = gpu.Device()                       # Metal on macOS
pipeline = device.create_render_pipeline(
    SHADER, vertex_defines={"VERTEX": 1},   # one file, both stages
    buffers=[gpu.VertexBufferLayout(32, (gpu.VertexAttribute(0, "float32x3", 0),
                                         gpu.VertexAttribute(1, "float32x3", 12),
                                         gpu.VertexAttribute(2, "float32x2", 24)))],
    targets=[gpu.ColorTarget("rgba8unorm")],
    primitive=gpu.Primitive(cull_mode="back"),
    depth_stencil=gpu.DepthStencil())

vertices = device.create_buffer(vertex_bytes, "vertex")
frame = pipeline.pack("Frame", {"view_proj": m, "time": t})   # bytes, with the draw

enc = device.create_command_encoder()
rp = enc.begin_render_pass([gpu.ColorAttachment(color)], gpu.DepthAttachment(depth))
rp.set_pipeline(pipeline)
rp.set_vertex_buffer(0, vertices)
rp.set_bindings({0: frame, 1: (texture, sampler)})
rp.draw(vertex_count)
rp.end()
device.submit(enc)
pixels = device.read_texture(color)         # RGBA rows, top first
```

[`examples/gpu_demos/cube.py`](../examples/gpu_demos/cube.py) is the whole
version: a lit, textured cube drawn twice through a per-instance buffer.

## On screen: `SceneView`

`puikit.widgets.SceneView(draw)` is a widget that takes the rect layout gives
it. Once per frame the backend calls `draw(frame)` with a `SceneFrame`:
`device`, `encoder`, `color` (the size of the view in pixels; build pipelines
for `color.format`), `depth` (depth32float, or None with `depth=False`),
`width`, `height`, `scale`, `time` (seconds since the first frame) and `frame`.
`draw` records passes into `encoder`, and the backend submits and presents
them.

```python
scene = None

def draw(f):
    global scene
    if scene is None:
        scene = CubeScene(f.device, f.color.format)
    scene.frame(f.encoder, f.color, f.depth, f.time)

panel.set_layout(VSplit(Item(title, size="content"), Item(SceneView(draw), weight=1)))
```

- `animate=True` (the default) redraws every display frame. With
  `animate=False` it redraws only when the UI renders. Either way a view is
  drawn at most once per display refresh, unless its size changed: a second
  frame in one refresh would wait on the UI thread for a drawable. While the
  window is resized live, frames present with the resize's Core Animation
  transaction, so the picture keeps up with the edge.
- The UI stays on top. On macOS each view has a CAMetalLayer of its own
  under the UI view (over a shader background), and the UI's raster leaves the
  view's rect transparent. A popup, a menu or a dialog over the view covers it
  as it covers any widget, and a view scrolled half out of its pane shows only
  the half that is in.
- If `draw` raises, the view stops. It shows the error where the picture was
  and writes the traceback to stderr once. The rest of the UI keeps running.
  `view.restart(draw=None)` starts it again (with a new `draw` if given),
  clock and frame count from zero: how a page switching scenes recovers.
- Without the `scene_view` capability (a terminal, or a backend not done yet)
  the view shows its `fallback` text and `draw` is never called.

## Behind or over the window: `Scene`

The same `draw(frame)` runs as the window's background or foreground when it
is wrapped in a `puikit.Scene` and set as a `Shader` is:

```python
backend.set_background(Scene(draw=draw, backdrop=theme.background))
backend.set_foreground(Scene(draw=overlay, opacity=0.7))
backend.set_surface_opacity(0.35)            # let the background through the panes
```

The backend runs a `Scene` with a `Shader`'s machinery - its tick, the idle
fade or freeze (`idle`), `frame_rate`, `resolution_scale` / `pixel_density`,
the render scale calibration against the scene's share of the GPU
(`adaptive_scale`, `set_scene_budget`), live resize - so XeFM-style scenes can
be written with puikit.gpu instead of PuiKit's own passes. What differs:

- `frame.time` is the scene's clock (`speed` applied, slowed and parked with
  the idle rules), not seconds since the first frame. `frame.seed`,
  `seed_prev` and `seed_mix` are a Shader's seeds.
- `frame.clear` is what to clear the target to: the `backdrop` (opaque) for a
  background, transparent for a foreground. A foreground draws premultiplied
  colour, its alpha how much it covers; it never takes input.
- `opacity` and the idle fade are applied by the backend in a composite
  pass after `draw` (a foreground's colour scaled, a background mixed over
  its backdrop), so `draw` never sees them. The layer's own opacity is the
  backend's (the render scale's fade-in).
- At a render scale below 1 the frame is a smaller target, scaled up by the
  compositor; `draw` always fills the whole of `frame.color`. A full-size
  frame at full opacity is drawn straight into the drawable.
- A `draw` that raises stops the scene: the traceback goes to stderr once, a
  background shows its backdrop and a foreground goes away. Setting a new
  `Scene` (even with the same `draw`) starts it again.
- Capabilities `background_scene` and `foreground_scene`; a backend without
  them no-ops, as for a Shader.

The demo catalog's **3D** page and `examples/gpu_demos/main.py` (`b`) run
each demo in a view, as the background or as the foreground. A demo with a
clear colour of its own takes `frame.clear` instead when it is transparent,
so as a foreground the UI shows around what it draws; it runs opaque. One
that paints every pixel (`paints_all`: planet, volume, bloom) runs at 0.7,
so the UI stays readable under it.

## Layer 2: `RenderGraph`

`puikit.gpu.graph` describes a scene as data: resources, pipelines, passes,
and which built-in value or app-declared parameter feeds each uniform block
member. The backend runs it with no per-frame Python, which is what lets
web and Android clients run it. `Scene(graph=...)` and
`SceneView(graph=...)` take one. `backend.set_scene_params(...)` and
`view.set_params(...)` change parameters at event rate, eased on the side
that draws. See [`render_graph.md`](render_graph.md).

## The demos

`examples/gpu_demos` holds the 3D demos. Each is a class built for a colour
format and drawing one frame into a colour and a depth texture (the shape
is in `common.py`), so the same demo runs in a window, in the demo catalog's
**3D** page and offscreen in `tests/test_gpu_demos.py`.

```bash
python examples/gpu_demos/main.py      # left/right switch, 1-8 jump, space pause, b where, d dialog, q quit
```

Together they cover what XeFM's backgrounds are built from, so each of those
techniques can be seen working on the new layer before the scenes move to it:

| Demo | Exercises | As in XeFM's |
|---|---|---|
| Lit cubes | vertex + index buffers, a per-instance buffer, a uniform block, a sampled texture, depth, culling | (the general case) |
| Ray-traced planet | a fullscreen pass with no vertex buffer, all shading per pixel | Earth, Pelagic |
| Starfield | points from `gl_VertexIndex` (`gl_PointSize`, `gl_PointCoord`), `max` and additive blends | starfield (mesh) |
| Wave mesh | a grid made in the vertex stage, triangles + lines, premultiplied over with `less-equal` and no depth writes | wave (mesh) |
| HDR bloom | `rgba16float` targets, a half-size target, five passes, one pipeline with values per draw | Crystal, the lens passes |
| Baked volume | a 3D texture rendered slice by slice once, sampled as `sampler3D` in a ray march | the baked 3D targets |
| Fragment depth | quads from `gl_InstanceIndex`, spheres traced per pixel writing `gl_FragDepth` | Crystal's traced panels |
| Textured globe | an `rgba8unorm-srgb` image, its mips generated on the GPU, repeat/clamp per axis, 32-bit indices | Earth's map |

## What the app chooses

- **Vertex layout.** Each `VertexBufferLayout` is one buffer slot with a
  stride, a step mode (`"vertex"` or `"instance"`) and attributes. An
  attribute names the shader location, a WebGPU format (`float32x3`,
  `unorm8x4`, `uint32`…) and its offset.
- **Uniform and storage blocks.** Declare them in GLSL as you like;
  `pipeline.pack(name, values)` lays out a dict at the offsets the shader's
  reflection reports, std140 or std430. Matrices are `m[row][col]` and are
  written column-major. Members left out are zero. `block_size(name)` is the
  buffer size to allocate.
- **Bindings.** `set_bindings({binding: object})`: a buffer for a block, a
  `(texture, sampler)` pair for a `sampler2D` or `sampler3D`, a texture or a
  sampler for the separate kinds. The binding number is the slot on every
  backend.
- **Per-draw values.** A uniform block can also be given as bytes - what
  `pipeline.pack` returns, up to 4096 - and goes with the draw. Each draw
  keeps its own, so one pipeline can be drawn several times in a frame with
  different values; a buffer written twice before a submit would give every
  draw the last write. Per-frame values are best passed this way, since the
  GPU may still be reading a buffer for the frame before.
- **Textures.** `create_texture(w, h, format, usage, data, depth=1,
  mip_levels=1)`: `depth` > 1 makes it 3D; `mip_levels="full"` gives the
  whole chain, which `generate_mipmaps(texture)` fills from level 0. A
  render pass writes one slice and one level (`ColorAttachment(slice=,
  level=)`); `write_texture` / `read_texture` take a level (and a slice to
  read). `rgba8unorm-srgb` samples as linear values.
- **Samplers.** `create_sampler(filter, address, mipmap_filter="none")`:
  `address` is one mode or one per axis (`("repeat", "clamp-to-edge")`).
- **Blends.** `ColorTarget(format, blend)`, with `BLEND_OVER`
  (premultiplied), `BLEND_ADD` and `BLEND_MAX` ready made.

## What PuiKit checks

At pipeline creation:

- every vertex input has an attribute, with the right number of components;
- no attribute ends past its stride, no location is given twice;
- every fragment output has a target;
- a binding is the same kind in both stages;
- the shader needs nothing the backend lacks (`shaderc.unsupported`);
- on Metal, buffer bindings stay below 16 (slots 16 and up hold vertex
  buffers).

At each draw: a pipeline is set, every vertex buffer it reads is set, every
binding is set with the right kind of object (a 3D texture for a
`sampler3D`), and every uniform buffer or bytes is large enough. Errors are
`gpu.GpuError` with a sentence that names the binding or location.

## Conventions

The same as WebGPU, Metal and Direct3D, on every backend:

- clip space has y up and depth 0..1 (`mat.perspective` builds that);
- texture row 0 is the top, in uploads and in readback;
- counter-clockwise triangles face front.

`puikit.gpu.mat` holds the plain-Python 4x4 helpers: `perspective`,
`orthographic`, `look_at`, `translation`, `rotation`, `scale`, `multiply`,
`transform`.

## Direct3D 11 notes

`puikit/gpu/_d3d11.py` drives Direct3D 11 through ctypes on the backend's
device. Shaders are compiled to HLSL 5.0 by `shaderc` and to bytecode by
`D3DCompile`, cached. The checks are Metal's, word for word, so a graph that
runs on one runs on the other. What differs:

- No storage buffers or storage textures yet (`device.capabilities`).
- A point is one pixel wide; `gl_PointCoord` reads the point's centre
  (no `point_size` capability).
- HLSL's compiler refuses an implicit-gradient sample (`texture`) in a loop
  of varying length. Sample with `textureLod` there, as a ray march should
  anyway.
- Without glslang and SPIRV-Cross, the app's stages come from a precompiled
  bundle ([`shaderc.md`](shaderc.md)).

## Metal notes

Textures live in private GPU memory. `create_texture(data=…)` and
`write_texture` go through a staging buffer, and `read_texture` copies to a
shared buffer and waits for the GPU. Readback is for tests and offscreen
output, not per-frame work.
