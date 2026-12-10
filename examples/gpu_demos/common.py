"""What the 3D demos share: the demo shape, a fullscreen pass, meshes, a camera.

A demo is a class with ``title``, ``elements`` (one line: what of the GPU
layer it exercises) and two methods::

    demo = Demo(device, color_format)       # pipelines for that colour format
    demo.frame(encoder, color, depth, time) # one frame into color (+ depth)

``depth`` is a depth32float texture the size of ``color``. A demo that keeps
size-dependent targets of its own reallocates them when ``color`` changes
size. Per-frame values go in as bytes (``pipeline.pack``), so no buffer is
written while the GPU may still read it.
"""

from __future__ import annotations

import math
import struct

from puikit.gpu import mat

#: A vertex stage covering the target with one triangle, no vertex buffer:
#: ``uv`` runs 0..1 left to right and top to bottom (texture rows top first).
FULLSCREEN_VERTEX = """#version 450
layout(location = 0) out vec2 uv;
void main() {
    vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);
    uv = vec2(p.x, 1.0 - p.y);
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""

#: GLSL helpers several demos paste in: hashes and value noise.
NOISE_GLSL = """
float hash11(float n) { return fract(sin(n) * 43758.5453123); }
float hash31(vec3 p) { return fract(sin(dot(p, vec3(127.1, 311.7, 74.7))) * 43758.5453); }
float noise3(vec3 p) {
    vec3 i = floor(p), f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    float n000 = hash31(i), n100 = hash31(i + vec3(1, 0, 0));
    float n010 = hash31(i + vec3(0, 1, 0)), n110 = hash31(i + vec3(1, 1, 0));
    float n001 = hash31(i + vec3(0, 0, 1)), n101 = hash31(i + vec3(1, 0, 1));
    float n011 = hash31(i + vec3(0, 1, 1)), n111 = hash31(i + vec3(1, 1, 1));
    return mix(mix(mix(n000, n100, f.x), mix(n010, n110, f.x), f.y),
               mix(mix(n001, n101, f.x), mix(n011, n111, f.x), f.y), f.z);
}
float fbm3(vec3 p) {
    float s = 0.0, a = 0.5;
    for (int i = 0; i < 5; ++i) { s += a * noise3(p); p = p * 2.03 + 1.7; a *= 0.5; }
    return s;
}
"""


def orbit_camera(time: float, aspect: float, distance: float = 3.4, height: float = 1.1,
                 speed: float = 0.25, target=(0.0, 0.0, 0.0), fov: float = 50.0):
    """A camera circling ``target``: ``(view_proj, eye)``."""
    a = time * speed
    eye = (target[0] + distance * math.sin(a), target[1] + height,
           target[2] + distance * math.cos(a))
    view_proj = mat.multiply(mat.perspective(math.radians(fov), aspect, 0.05, 50.0),
                             mat.look_at(eye, target))
    return view_proj, eye


def sphere_mesh(stacks: int = 32, slices: int = 64) -> "tuple[bytes, bytes, int]":
    """A unit sphere: 8 floats a vertex (position, normal, uv - u around from
    -z, v top to bottom) and 32-bit counter-clockwise indices:
    ``(vertices, indices, index count)``."""
    verts, idx = [], []
    for i in range(stacks + 1):
        v = i / stacks
        phi = v * math.pi
        for j in range(slices + 1):
            u = j / slices
            theta = u * 2 * math.pi
            x, y, z = -math.sin(phi) * math.sin(theta), math.cos(phi), -math.sin(phi) * math.cos(theta)
            verts += [x, y, z, x, y, z, u, v]
    row = slices + 1
    for i in range(stacks):
        for j in range(slices):
            a, b = i * row + j, (i + 1) * row + j
            idx += [a, b, a + 1, a + 1, b, b + 1]
    return struct.pack(f"<{len(verts)}f", *verts), struct.pack(f"<{len(idx)}I", *idx), len(idx)


class SizedTargets:
    """Textures that follow the frame's size: ``get(device, w, h)`` makes
    them again when the size changes (``make(device, w, h)`` returns a dict)."""

    def __init__(self, make) -> None:
        self._make, self._size, self._targets = make, None, None

    def get(self, device, width: int, height: int) -> dict:
        if self._size != (width, height):
            self._size, self._targets = (width, height), self._make(device, width, height)
        return self._targets
