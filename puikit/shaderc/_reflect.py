"""What a compiled stage takes and gives, from SPIRV-Cross's reflection (#308).

``spirv-cross --reflect`` prints JSON: the stage's resources by kind (``ubos``,
``ssbos``, ``textures``, ``separate_images``, ``separate_samplers``, ``images``),
its ``inputs`` and ``outputs``, and the ``types`` their blocks are made of, each
member with its offset, array and matrix strides. :func:`parse` turns that into
the dataclasses here, which the rest of PuiKit reads: the backends to bind by
``(set, binding)``, the uniform packer to place each value at its offset.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Resource kinds, as PuiKit names them, by SPIRV-Cross's reflection key.
_KINDS = {
    "ubos": "uniform_buffer",
    "ssbos": "storage_buffer",
    "textures": "sampled_texture",        # a combined image + sampler (sampler2D)
    "separate_images": "texture",         # texture2D, sampled through a sampler
    "separate_samplers": "sampler",
    "images": "storage_texture",          # image2D, read/written by load/store
}


@dataclass(frozen=True)
class Member:
    """A member of a block: where it sits and what it is. ``array`` lists the
    array's sizes (0 for a runtime-sized one); ``members`` a struct's own."""
    name: str
    type: str
    offset: int
    array: "tuple[int, ...]" = ()
    array_stride: int = 0
    matrix_stride: int = 0
    row_major: bool = False
    members: "tuple[Member, ...]" = ()


@dataclass(frozen=True)
class Resource:
    """A resource a stage binds at ``(set, binding)``. ``block`` is a buffer's
    block name, ``size`` its size in bytes (the fixed part, for a storage
    buffer ending in a runtime-sized array), ``type`` a texture's GLSL type."""
    kind: str
    name: str
    set: int
    binding: int
    type: str = ""
    block: str = ""
    size: int = 0
    members: "tuple[Member, ...]" = ()
    readonly: bool = False
    writeonly: bool = False
    array: "tuple[int, ...]" = ()


@dataclass(frozen=True)
class Variable:
    """A stage input or output at ``location``."""
    name: str
    type: str
    location: int


@dataclass(frozen=True)
class Reflection:
    """One stage's interface."""
    stage: str
    resources: "tuple[Resource, ...]" = ()
    inputs: "tuple[Variable, ...]" = ()
    outputs: "tuple[Variable, ...]" = ()
    workgroup_size: "tuple[int, int, int]" = (0, 0, 0)
    raw: "dict[str, Any]" = field(default_factory=dict, compare=False, repr=False)

    def resource(self, set_: int, binding: int) -> "Resource | None":
        for r in self.resources:
            if r.set == set_ and r.binding == binding:
                return r
        return None

    def by_name(self, name: str) -> "Resource | None":
        """A resource by its block name or variable name."""
        for r in self.resources:
            if name in (r.block, r.name):
                return r
        return None


def _members(types: "dict[str, Any]", type_id: str) -> "tuple[Member, ...]":
    out = []
    for m in types.get(type_id, {}).get("members", ()):
        t = m.get("type", "")
        out.append(Member(
            name=m.get("name", ""), type=types[t]["name"] if t in types else t,
            offset=int(m.get("offset", 0)), array=tuple(int(a) for a in m.get("array", ())),
            array_stride=int(m.get("array_stride", 0)),
            matrix_stride=int(m.get("matrix_stride", 0)),
            row_major=bool(m.get("row_major_matrix", False)),
            members=_members(types, t) if t in types else ()))
    return tuple(out)


def parse(data: "dict[str, Any]", stage: str) -> Reflection:
    """A :class:`Reflection` of ``data`` (spirv-cross ``--reflect`` JSON)."""
    types = data.get("types", {})
    resources = []
    for key, kind in _KINDS.items():
        for r in data.get(key, ()):
            t = r.get("type", "")
            block = kind in ("uniform_buffer", "storage_buffer")
            resources.append(Resource(
                kind=kind, name=r.get("name", ""), set=int(r.get("set", 0)),
                binding=int(r.get("binding", 0)),
                type="" if block else t,
                block=types[t]["name"] if block and t in types else "",
                size=int(r.get("block_size", 0)),
                members=_members(types, t) if block else (),
                readonly=bool(r.get("readonly", False)),
                writeonly=bool(r.get("writeonly", False)),
                array=tuple(int(a) for a in r.get("array", ()))))
    resources.sort(key=lambda r: (r.set, r.binding, r.kind))

    def variables(key: str) -> "tuple[Variable, ...]":
        found = [Variable(v.get("name", ""), v.get("type", ""), int(v.get("location", 0)))
                 for v in data.get(key, ()) if "location" in v]
        return tuple(sorted(found, key=lambda v: v.location))

    size = (0, 0, 0)
    for entry in data.get("entryPoints", ()):
        if "workgroup_size" in entry:
            size = tuple(int(x) for x in entry["workgroup_size"])[:3]  # type: ignore[assignment]
    return Reflection(stage=stage, resources=tuple(resources), inputs=variables("inputs"),
                      outputs=variables("outputs"), workgroup_size=size, raw=data)
