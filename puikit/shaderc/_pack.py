"""Python values into a buffer block, at the offsets reflection gives (#308).

The app hands a block's values by name - ``{"view_proj": m, "time": 1.5}`` -
and never works out ``std140``/``std430`` padding: each member goes to the
offset, array stride and matrix stride the compiled shader reports
(:class:`~puikit.shaderc._reflect.Member`). A matrix is given as the app writes
it on paper and as numpy indexes it, ``m[row][col]`` (or flat, row after row);
the block's own order (GLSL's column-major unless ``row_major``) is applied
here.
"""

from __future__ import annotations

import re
import struct
from typing import Any, Mapping, Sequence

from ._reflect import Member, Resource

#: Scalar formats by GLSL type prefix.
_SCALARS = {"float": "f", "int": "i", "uint": "I", "bool": "I", "double": "d"}
_PREFIX = {"": "f", "i": "i", "u": "I", "b": "I", "d": "d"}

_VEC = re.compile(r"^([iubd]?)vec([234])$")
_MAT = re.compile(r"^(d?)mat([234])(?:x([234]))?$")


class PackError(ValueError):
    """A value does not fit the member it was given for."""


def _flat(value: Any) -> "list[Any]":
    if hasattr(value, "tolist"):          # numpy, array.array
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        out: list = []
        for v in value:
            out.extend(_flat(v))
        return out
    return [value]


def _scalar(fmt: str, value: Any) -> Any:
    if fmt == "I" and isinstance(value, bool):
        return int(value)
    return float(value) if fmt in "fd" else int(value)


def _put(buf: bytearray, offset: int, fmt: str, values: "Sequence[Any]", where: str) -> None:
    size = struct.calcsize("<" + fmt)
    if offset + size * len(values) > len(buf):
        raise PackError(f"{where}: past the end of the block ({len(buf)} bytes)")
    try:
        struct.pack_into(f"<{len(values)}{fmt}", buf, offset,
                         *(_scalar(fmt, v) for v in values))
    except (TypeError, ValueError, struct.error) as e:
        raise PackError(f"{where}: {e}") from e


def _one(buf: bytearray, m: Member, base: int, value: Any, where: str) -> None:
    """One element of member ``m`` (not an array) at ``base``."""
    t = m.type
    if m.members:
        if not isinstance(value, Mapping):
            raise PackError(f"{where}: a struct takes a mapping of its members")
        _fill(buf, m.members, base, value, where)
        return
    if t in _SCALARS:
        vals = _flat(value)
        if len(vals) != 1:
            raise PackError(f"{where}: {t} takes one value, got {len(vals)}")
        _put(buf, base, _SCALARS[t], vals, where)
        return
    vec = _VEC.match(t)
    if vec:
        vals = _flat(value)
        n = int(vec.group(2))
        if len(vals) != n:
            raise PackError(f"{where}: {t} takes {n} values, got {len(vals)}")
        _put(buf, base, _PREFIX[vec.group(1)], vals, where)
        return
    mat = _MAT.match(t)
    if mat:
        cols = int(mat.group(2))
        rows = int(mat.group(3) or mat.group(2))
        vals = _flat(value)
        if len(vals) != cols * rows:
            raise PackError(f"{where}: {t} takes {rows}x{cols} values (rows of {cols}), "
                            f"got {len(vals)}")
        fmt = "d" if mat.group(1) else "f"
        stride = m.matrix_stride or 16
        if m.row_major:
            for r in range(rows):
                _put(buf, base + r * stride, fmt, vals[r * cols:(r + 1) * cols], where)
        else:
            for c in range(cols):
                _put(buf, base + c * stride, fmt, vals[c::cols][:rows], where)
        return
    raise PackError(f"{where}: cannot pack a {t}")


def _member(buf: bytearray, m: Member, base: int, value: Any, where: str) -> None:
    if not m.array:
        _one(buf, m, base + m.offset, value, where)
        return
    # The outermost size is the last listed (SPIRV-Cross lists inner first);
    # nested arrays come as nested sequences.
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (list, tuple)):
        raise PackError(f"{where}: an array takes a sequence")
    size = m.array[-1]
    if size and len(value) > size:
        raise PackError(f"{where}: {len(value)} elements for an array of {size}")
    inner = Member(m.name, m.type, 0, m.array[:-1], m.array_stride, m.matrix_stride,
                   m.row_major, m.members)
    stride = m.array_stride
    if inner.array:
        stride = m.array_stride * max(1, _count(inner.array))
    for i, v in enumerate(value):
        _member(buf, inner, base + m.offset + i * stride, v, f"{where}[{i}]")


def _count(sizes: "tuple[int, ...]") -> int:
    n = 1
    for s in sizes:
        n *= max(1, s)
    return n


def _fill(buf: bytearray, members: "tuple[Member, ...]", base: int,
          values: "Mapping[str, Any]", where: str) -> None:
    known = {m.name: m for m in members}
    for name, value in values.items():
        m = known.get(name)
        if m is None:
            raise PackError(f"{where}: no member {name!r} (has {', '.join(known) or 'none'})")
        _member(buf, m, base, value, f"{where}.{name}" if where else name)


def block_size(resource: Resource) -> int:
    """Bytes to allocate for ``resource``'s block: its size rounded up to 16,
    which Direct3D needs of a constant buffer and every API accepts."""
    return max(16, (resource.size + 15) // 16 * 16)


def pack(resource: Resource, values: "Mapping[str, Any]", size: "int | None" = None) -> bytes:
    """``values`` laid out as ``resource``'s block wants, members left out as
    zeros. ``size`` overrides the length (a storage buffer's runtime array)."""
    if resource.kind not in ("uniform_buffer", "storage_buffer"):
        raise PackError(f"{resource.name}: a {resource.kind} has no block to pack")
    buf = bytearray(size if size is not None else block_size(resource))
    _fill(buf, resource.members, 0, values, resource.block or resource.name)
    return bytes(buf)
