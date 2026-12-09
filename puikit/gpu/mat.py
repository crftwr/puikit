"""4x4 matrices for :mod:`puikit.gpu` (@preview): plain Python, ``m[row][col]``.

Column vectors (``clip = proj @ view @ model @ v``), clip depth 0..1 and y up,
as WebGPU, Metal and Direct3D take them; :func:`puikit.shaderc.pack` writes
them in GLSL's column-major order. Right-handed: the camera looks down -z.
"""

from __future__ import annotations

import math
from typing import Sequence

Mat = "list[list[float]]"


def identity() -> "list[list[float]]":
    return [[1.0 if r == c else 0.0 for c in range(4)] for r in range(4)]


def multiply(*ms: "Sequence[Sequence[float]]") -> "list[list[float]]":
    """The product, left to right: ``multiply(p, v, m)`` is ``p @ v @ m``."""
    out = identity()
    for m in ms:
        out = [[sum(out[r][k] * m[k][c] for k in range(4)) for c in range(4)] for r in range(4)]
    return out


def translation(x: float, y: float, z: float) -> "list[list[float]]":
    m = identity()
    m[0][3], m[1][3], m[2][3] = x, y, z
    return m


def scale(x: float, y: "float | None" = None, z: "float | None" = None) -> "list[list[float]]":
    y = x if y is None else y
    z = x if z is None else z
    return [[x, 0, 0, 0], [0, y, 0, 0], [0, 0, z, 0], [0, 0, 0, 1.0]]


def rotation(axis: "Sequence[float]", angle: float) -> "list[list[float]]":
    """Counter-clockwise by ``angle`` radians about ``axis`` (right-handed)."""
    x, y, z = axis
    n = math.sqrt(x * x + y * y + z * z) or 1.0
    x, y, z = x / n, y / n, z / n
    c, s, t = math.cos(angle), math.sin(angle), 1 - math.cos(angle)
    return [[t * x * x + c, t * x * y - s * z, t * x * z + s * y, 0],
            [t * x * y + s * z, t * y * y + c, t * y * z - s * x, 0],
            [t * x * z - s * y, t * y * z + s * x, t * z * z + c, 0],
            [0, 0, 0, 1.0]]


def perspective(fov_y: float, aspect: float, near: float, far: float) -> "list[list[float]]":
    """A perspective projection, ``fov_y`` in radians; depth 0 at ``near``, 1 at ``far``."""
    f = 1.0 / math.tan(fov_y / 2.0)
    return [[f / aspect, 0, 0, 0],
            [0, f, 0, 0],
            [0, 0, far / (near - far), near * far / (near - far)],
            [0, 0, -1.0, 0]]


def orthographic(left: float, right: float, bottom: float, top: float,
                 near: float, far: float) -> "list[list[float]]":
    return [[2 / (right - left), 0, 0, -(right + left) / (right - left)],
            [0, 2 / (top - bottom), 0, -(top + bottom) / (top - bottom)],
            [0, 0, 1 / (near - far), near / (near - far)],
            [0, 0, 0, 1.0]]


def look_at(eye: "Sequence[float]", target: "Sequence[float]",
            up: "Sequence[float]" = (0.0, 1.0, 0.0)) -> "list[list[float]]":
    """The view matrix of a camera at ``eye`` looking at ``target``."""
    def sub(a, b):
        return [a[i] - b[i] for i in range(3)]

    def norm(a):
        n = math.sqrt(sum(v * v for v in a)) or 1.0
        return [v / n for v in a]

    def cross(a, b):
        return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]

    def dot(a, b):
        return sum(a[i] * b[i] for i in range(3))

    f = norm(sub(target, eye))
    s = norm(cross(f, up))
    u = cross(s, f)
    return [[s[0], s[1], s[2], -dot(s, eye)],
            [u[0], u[1], u[2], -dot(u, eye)],
            [-f[0], -f[1], -f[2], dot(f, eye)],
            [0, 0, 0, 1.0]]


def transform(m: "Sequence[Sequence[float]]", v: "Sequence[float]") -> "list[float]":
    """``m @ v`` for a 4-vector (a 3-vector is taken as a point, w = 1)."""
    v4 = list(v) + [1.0] * (4 - len(v))
    return [sum(m[r][k] * v4[k] for k in range(4)) for r in range(4)]
