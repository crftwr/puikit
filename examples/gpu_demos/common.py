"""What the 3D demos' graphs share: a fullscreen vertex stage, a sphere mesh
and a world map made on the CPU, so the demos need no asset."""

from __future__ import annotations

import math
import struct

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


MAP_W, MAP_H = 512, 256


def world_map(width: int = MAP_W, height: int = MAP_H) -> bytes:
    """An equirectangular map: sine-sum continents, ice caps and a graticule
    every 30 degrees, as sRGB-encoded RGBA8 rows top (north) first."""
    out = bytearray(width * height * 4)
    for y in range(height):
        lat = math.pi * (0.5 - (y + 0.5) / height)
        cl = math.cos(lat)
        for x in range(width):
            lon = 2 * math.pi * (x + 0.5) / width
            h = (math.sin(lon * 2 + 1.3) * cl + math.sin(lon * 3 - lat * 4) * 0.6
                 + math.sin(lon * 7 + lat * 5) * 0.25 + math.sin(lat * 3 + 0.5) * 0.5)
            if abs(lat) > 1.2:
                r, g, b = 235, 240, 245
            elif h > 0.45:
                r, g, b = (70, 130, 60) if h < 1.1 else (150, 125, 80)
            else:
                r, g, b = 20, 60 + int(30 * max(h + 1, 0)), 130
            if (x * 12) % width < 12 or (y * 6) % height < 6:   # graticule
                r, g, b = 230, 200, 90
            i = (y * width + x) * 4
            out[i:i + 4] = bytes((r, g, b, 255))
    return bytes(out)
