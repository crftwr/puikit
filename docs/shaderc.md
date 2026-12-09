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

For now the compilers are the command-line tools:

- `glslang` (or `glslangValidator`) and `spirv-cross`;
- found on `PATH`, or named by `PUIKIT_GLSLANG` and `PUIKIT_SPIRV_CROSS`;
- installed with `brew install glslang spirv-cross` or the Vulkan SDK;
- `shaderc.missing()` says what is lacking.

Results are kept in memory, and on disk where `shader_cache_dir()` names a
folder. The key is the source, stage, defines, targets and toolchain version
(`shaderc.cache_key`), the same key a precompiled bundle will be looked up by.

Both tools are permissively licensed: glslang under BSD-3-Clause, SPIRV-Cross
under Apache-2.0. The GPL-3.0 text in glslang's licence file is a Bison
exception left from when glslang used Bison, which it no longer does.

Two pieces are planned:

- packaged apps ship their shaders precompiled, so they need no compiler;
- the compiler libraries will be bundled per platform for compiling at run
  time without the tools.
