# The shader toolchain (`puikit.shaderc`, @preview)

This page covers the first step of PuiKit's shader system (#308): a shader is
standard GLSL 450, compiled to SPIR-V and written out for each graphics API by
the industry's standard tools. #308 holds the whole design. This step is the
toolchain on its own; the backends, the data API, precompiled bundles and the
3D demos build on it.

## The language

A shader is GLSL 450 as Vulkan uses it, with no PuiKit dialect:

- `layout(set = 0, binding = N)` on every resource;
- `layout(location = N)` on every stage input and output;
- `gl_VertexIndex` and `gl_InstanceIndex`;
- `std140` and `std430` blocks.

Stages can share one file through `#ifdef` and a define given at compile time.

```glsl
#version 450
layout(std140, set = 0, binding = 0) uniform Frame { mat4 view_proj; vec4 tint; };
#ifdef VERTEX
layout(location = 0) in vec3 position;
void main() { gl_Position = view_proj * vec4(position, 1.0); }
#else
layout(location = 0) out vec4 color;
void main() { color = tint; }
#endif
```

Only set 0 is taken for now, since Direct3D 11 and GL ES have no sets.

## Compiling

```python
from puikit import shaderc

vs = shaderc.compile_stage(source, "vertex", {"VERTEX": 1}, name="cube.glsl")
vs.sources["msl"], vs.sources["hlsl"], vs.sources["essl"]   # one per target
vs.entry["msl"]                                              # "main0"
vs.reflection.by_name("Frame").members                       # offsets, strides
```

A stage is compiled in three steps:

1. glslang compiles it to SPIR-V.
2. SPIRV-Cross writes it for each target:

   | Target | Output |
   |---|---|
   | `msl` | Metal Shading Language 2.1 |
   | `hlsl` | HLSL shader model 5.0, for Direct3D 11 |
   | `essl` | GLSL ES 3.00, for GL ES 3.0 and WebGL2 |

3. SPIRV-Cross reports the stage's interface (reflection).

A resource's slot on every target is its binding number:

- Metal: `[[buffer(n)]]`, `[[texture(n)]]` and `[[sampler(n)]]`;
- HLSL: the `b`, `t`, `s` and `u` registers.

A compile error raises `ShaderError` with the compiler's message, naming the
source by `name` and giving the line.

## The app's data

PuiKit does not decide what data a shader takes; the shader's declarations do,
and reflection reports them. `shaderc.pack(resource, values)` lays out Python
values for a buffer block, so the app never works out `std140` or `std430`
padding:

```python
frame = vs.reflection.by_name("Frame")
data = shaderc.pack(frame, {"view_proj": m, "tint": (1, 0.5, 0, 1)})
```

- A member left out is zero.
- A name the block lacks, or a value of the wrong size, raises `PackError`.
- A matrix is given as it is written on paper and as numpy indexes it,
  `m[row][col]`. The block's own order is applied by `pack`.

## What a target can run

`shaderc.unsupported(compiled, target)` lists what a target lacks, before
anything is drawn. GL ES 3.0 and WebGL2 have no storage buffers, storage
images or compute stage. SPIRV-Cross would still write a storage buffer into
ESSL 3.00, so PuiKit refuses it itself.

## The compilers

A stage is looked up in the disk cache, then in the loaded bundles, and
compiled only when it is in neither. An app whose bundle holds every stage it
draws never compiles, and needs no compiler. One is needed where shaders are
compiled: while writing them, when making a bundle, in the tests, and in an
app that compiles shaders it cannot know in advance.

The compiler is, in order:

1. **puikit-shaderc**, one library holding glslang and SPIRV-Cross
   (`libpuikit-shaderc.dylib`, `puikit-shaderc.dll`), loaded from
   `puikit/_bin/`, then from the system's library path. It is built and
   released by [crftwr/puikit-bin-deps](https://github.com/crftwr/puikit-bin-deps)
   for macOS (universal, 14.0+) and Windows (x64, arm64), and is not in the
   PuiKit wheel. `make venv` fetches it into a development checkout
   (`scripts/fetch_shaderc.py`, pinned by release tag and SHA-256); an app
   that compiles at run time ships it in its bundled package's `_bin/`. Its
   output is byte-identical to the command-line tools' below.
2. **The command-line tools**, when the library is absent:
   - `glslang` (or `glslangValidator`) and `spirv-cross`;
   - found on `PATH`, or named by `PUIKIT_GLSLANG` and `PUIKIT_SPIRV_CROSS`;
   - installed with `brew install glslang spirv-cross` or the Vulkan SDK.

`shaderc.missing()` says what is lacking when neither is there.

Results are kept in memory, and on disk where `shader_cache_dir()` names a
folder. The key is the source, stage, defines, targets and toolchain version
(`shaderc.cache_key`).

Both projects are permissively licensed: glslang under BSD-3-Clause, SPIRV-Cross
under Apache-2.0. The GPL-3.0 text in glslang's licence file is a Bison
exception left from when glslang used Bison, which it no longer does.

What each target gets beyond the plain translation:

- **ESSL vertex stages** are written with y negated (`--flip-vert-y`), so a
  GL target's rows land as on Metal and Direct3D: row 0 at the top. A GL
  executor draws the frame upside down onto its canvas and takes the other
  winding as front-facing.
- **HLSL** is written with SPIRV-Cross's compatibility option. Direct3D 11
  has no point size: `gl_PointSize` is dropped, and `gl_PointCoord` reads
  `(0.5, 0.5)`, so a points pass draws one-pixel dots. The `point_size`
  capability (`CAPABILITIES`) says which targets size points.

## Precompiled bundles

A packaged app, or a platform without the tools (Android, a Windows machine
without the Vulkan SDK), runs its shaders from a bundle: every stage it uses,
compiled for every target ahead of time.

- **Recording.** Run the app, or its tests, with
  `PUIKIT_SHADER_BUNDLE_RECORD=<file>` on a machine with the tools. Every
  stage compiled is compiled for all targets and written to the file at
  exit, merged into what it holds.
  `shaderc.write_bundle(path)` does the same from code;
  `write_bundle(path, targets=("essl",))` keeps only some targets, for a
  package that runs on one platform (an Android APK needs only ESSL).
  To bundle a render graph's stages, call `graph.compile_stages(graph)` while
  recording: every pipeline, and the fallback pipelines a GL ES client builds
  when it cannot render to a target's format.
- **The file** is a zip (deflated): `index.json` holds the format and, per
  stage, its reflection and the targets it was written for; `<key>/<target>`
  holds each translated source. Adding a bundle reads the index only; a
  source is read the first time a backend asks for it. The SPIR-V is left
  out: no backend runs it.
- **Loading.** `shaderc.add_bundle(path)` (or a mapping), or
  `PUIKIT_SHADER_BUNDLE` (paths separated by `os.pathsep`). A bundle is
  looked at before the tools.
- **The key** (`shaderc.bundle_key`) is the source, stage, defines and
  `shaderc.FORMAT`, not the toolchain, so a bundle made with one version of
  the tools serves a machine with none. A bundle of another `FORMAT` is
  ignored, with a warning.
- **Without the tools**, a stage missing from the bundle raises
  `ShaderError`, naming the stage.
- `shaderc.available()` is true when the tools are there or an app bundle
  is loaded; `shaderc.bundled()` says whether the bundles hold a stage (for given targets).

PuiKit's own stages (a Scene's composite) ship in
`puikit/shaderc/builtin.zip`, made by `scripts/make_shader_bundle.py`.

Planned: the compiler libraries bundled per platform, for compiling at run
time without the tools.
