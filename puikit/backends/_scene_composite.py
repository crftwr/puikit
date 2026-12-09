"""The composite pass a Scene's frame goes through on its way to the surface
(``_metal_scene``, ``_d3d_scene``): opacity and the idle fade applied, over
the backdrop as a background, premultiplied as a foreground, and the frame
put in the surface's top-left corner. GLSL 450 for :mod:`puikit.shaderc`;
PuiKit's shader bundle (``puikit/shaderc/builtin.json``) carries them
compiled for machines with no shader compiler.
"""

COMPOSITE_VERTEX = """#version 450
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""

#: The frame (``scene``, top-left of the drawable, pixel for pixel) times
#: ``params.x`` (opacity x fade): premultiplied for a foreground
#: (``params.y`` 1), over ``backdrop`` for a background. Outside the frame
#: nothing (the layer's contentsRect does not show it).
COMPOSITE = """#version 450
layout(location = 0) out vec4 color;
layout(set = 0, binding = 0) uniform Composite { vec4 backdrop; vec4 params; };
layout(set = 0, binding = 1) uniform sampler2D scene;
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    ivec2 size = textureSize(scene, 0);
    if (p.x >= size.x || p.y >= size.y) { color = vec4(0.0); return; }
    vec4 c = texelFetch(scene, p, 0) * params.x;
    color = params.y > 0.5 ? c : vec4(backdrop.rgb * (1.0 - c.a) + c.rgb, 1.0);
}
"""

#: Every stage PuiKit itself compiles, for its bundle: (source, stage, defines).
STAGES = ((COMPOSITE_VERTEX, "vertex", None), (COMPOSITE, "fragment", None))
