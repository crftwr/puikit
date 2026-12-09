# The GPU API (`puikit.gpu`, @preview)

`puikit.gpu` is layer 1 of PuiKit's 3D system (#308): direct calls that make
buffers, textures and pipelines and record draws, in the shape WebGPU gives
them. Shaders are GLSL 450, compiled by [`puikit.shaderc`](shaderc.md). The
app decides every input format: vertex layouts, uniform blocks and bindings
come from the Python code and the shader, not from PuiKit.

So far the API runs on Metal, offscreen and in a `SceneView` on macOS.
Direct3D 11, GL ES, the background and foreground surfaces, and layer 2 (the
declarative scene) come next; #308 tracks the plan.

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
frame = device.create_buffer(size=pipeline.block_size("Frame"), usage="uniform")
frame.write(pipeline.pack("Frame", {"view_proj": m, "time": t}))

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
- Without the `scene_view` capability (a terminal, or a backend not done yet)
  the view shows its `fallback` text and `draw` is never called.

`examples/gpu_demos/main.py` is the cube in a window:

```bash
python examples/gpu_demos/main.py      # space pause, +/- cubes, d dialog, q quit
```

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
  `(texture, sampler)` pair for a `sampler2D`, a texture or a sampler for the
  separate kinds. The binding number is the slot on every backend.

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
binding is set with the right kind of object, and every uniform buffer is
large enough. Errors are `gpu.GpuError` with a sentence that names the
binding or location.

## Conventions

The same as WebGPU, Metal and Direct3D, on every backend:

- clip space has y up and depth 0..1 (`mat.perspective` builds that);
- texture row 0 is the top, in uploads and in readback;
- counter-clockwise triangles face front.

`puikit.gpu.mat` holds the plain-Python 4x4 helpers: `perspective`,
`orthographic`, `look_at`, `translation`, `rotation`, `scale`, `multiply`,
`transform`.

## Metal notes

Textures live in private GPU memory. `create_texture(data=…)` and
`write_texture` go through a staging buffer, and `read_texture` copies to a
shared buffer and waits for the GPU. Readback is for tests and offscreen
output, not per-frame work.
