"""A :class:`~puikit.gpu.graph.RenderGraph` as data for an executor outside
Python (docs/render_graph.md §7): the web client's WebGL2 one, and Android's.

Everything a client would need a shader toolchain for is done here: each
pipeline's stages as GLSL ES 3.00 (SPIRV-Cross, from the SPIR-V the desktop
backends use), what they bind and by which name, and every uniform block's
layout - its constants already packed, and where each built-in or parameter
goes. A client only writes numbers at offsets.

The message (JSON) holds:

- ``params``: each declaration (``name``, ``type``, ``default``, ``smooth``,
  ``min``, ``max``) and ``values``, the current targets.
- ``textures``: targets (``format``, ``size`` - ``"screen"`` or a list -,
  ``scale``, ``mip_levels``, ``fallback``) and images (``url`` from the
  backend's ``image_source``; ``file``, the encoded file, base64; or raw
  rows top first - ``url`` from ``blob_source`` or ``data`` base64 - with
  ``width`` / ``height``; ``format``, ``mip_levels``).
- ``buffers`` (``url`` from ``blob_source`` or ``data`` base64) and ``samplers``.
- ``pipelines``: ``vertex`` / ``fragment`` ESSL (``fallback``: the pair made
  with every fallback target's ``PUIKIT_FALLBACK_<name>`` defined, when the
  graph has any), ``blocks`` / ``textures`` (binding -> the name the ESSL
  declares it by), vertex ``buffers``, ``targets`` (format, blend),
  ``primitive``, ``depth_stencil``.
- ``passes``: colour and depth attachments, ``when``, ``slices`` and draws.
  A draw's ``count`` / ``instances`` is a number or ``["param", name]``; its
  ``bindings`` map a binding to ``{"block": base64, "fields": [...]}``,
  ``{"texture": name, "sampler": name}`` or ``{"buffer": name}``. A field is
  ``[offset, kind, count, stride, source]``: ``kind`` ``f``/``i``/``u``,
  ``count`` scalars ``stride`` bytes apart in fours (a mat4's columns; 0 when
  contiguous), ``source`` ``["builtin", name]`` or ``["param", name]``.
"""

from __future__ import annotations

import base64
from typing import Any, Callable, Mapping

from .. import shaderc
from . import GpuError
from .graph import (CLEAR, SCREEN, SCREEN_FORMAT, Block, GraphError, Image, ParamRef,
                    RenderGraph, Target, _Builtin, check_reflection)

__all__ = ["graph_message", "VERSION"]

#: Bumped when the message changes in a way an older client misreads.
VERSION = 1


def _b64(data: bytes) -> str:
    return base64.b64encode(bytes(data)).decode("ascii")


def _merge_defines(base: Any, extra: "dict[str, str]") -> "dict[str, str]":
    out: "dict[str, str]" = {}
    if base:
        items = base.items() if isinstance(base, Mapping) else (
            (d, "") if isinstance(d, str) else tuple(d) for d in base)
        out.update({str(k): "" if v is None else str(v) for k, v in items})
    out.update(extra)
    return out


def _stages(p: Any, extra: "dict[str, str]") -> "tuple[Any, Any]":
    name = p.name
    try:
        vs = shaderc.compile_stage(p.source, "vertex", _merge_defines(p.vertex_defines, extra),
                                   ("essl",), name)
        fs = shaderc.compile_stage(p.fragment_source if p.fragment_source is not None
                                   else p.source, "fragment",
                                   _merge_defines(p.fragment_defines, extra), ("essl",), name)
    except shaderc.ShaderError as e:
        raise GraphError(f"pipeline {name!r}: {e}") from e
    for stage in (vs, fs):
        problems = shaderc.unsupported(stage, "essl")
        if problems:
            raise GraphError(f"pipeline {name!r}: " + "; ".join(problems))
    return vs, fs


def _blend(b: Any) -> Any:
    if b is None:
        return None
    return {k: [c.operation, c.src_factor, c.dst_factor]
            for k, c in (("color", b.color), ("alpha", b.alpha))}


_KIND = {"float": "f", "vec": "f", "mat": "f", "int": "i", "ivec": "i", "uint": "u",
         "uvec": "u", "bool": "u", "bvec": "u"}


def _fields(resource: Any, block: Block, where: str) -> "tuple[bytes, list]":
    """The block with its constants packed, and where its built-ins and
    parameters go."""
    constants: "dict[str, Any]" = {}
    fields: list = []
    members = {m.name: m for m in resource.members}
    for name, src in block.values.items():
        m = members[name]
        if isinstance(src, (ParamRef, _Builtin)):
            if m.array or m.members:
                raise GraphError(f"{where}.{name}: an array or struct member takes a constant")
            t = m.type
            base = t.rstrip("234")
            kind = _KIND.get(base)
            if kind is None or (base == "mat" and t != "mat4"):
                raise GraphError(f"{where}.{name}: a {t} cannot be fed per frame")
            count = 16 if t == "mat4" else int(t[-1]) if t[-1].isdigit() else 1
            stride = m.matrix_stride if t == "mat4" and m.matrix_stride != 16 else 0
            source = (["param", src.name] if isinstance(src, ParamRef)
                      else ["builtin", src.name])
            fields.append([m.offset, kind, count, stride, source])
        else:
            constants[name] = list(src) if isinstance(src, tuple) else src
    try:
        packed = shaderc.pack(resource, constants)
    except shaderc.PackError as e:
        raise GraphError(f"{where}: {e}") from e
    return packed, fields


def _resource(stages: "tuple[Any, Any]", binding: int) -> Any:
    for s in stages:
        r = s.reflection.resource(0, binding)
        if r is not None:
            return r
    return None


def graph_message(graph: RenderGraph, values: "Mapping[str, Any] | None" = None, *,
                  image_source: "Callable[[str], dict] | None" = None,
                  blob_source: "Callable[[bytes], dict] | None" = None) -> dict:
    """``graph`` as the wire message (module docstring). ``values``: the
    parameters' current targets (the declared defaults where left out).
    ``image_source(path)`` gives a file image's ``{"url": ...}``; without it
    a file image is read and sent inline. ``blob_source(data)`` likewise
    gives a buffer's or a data image's ``{"url": ...}`` (raw bytes); without
    it they go inline, base64. Raises :class:`GraphError` for a
    graph whose shaders do not compile or do not fit it."""
    decl = {p.name: p for p in graph.params}
    current = {p.name: p.default for p in graph.params}
    for k, v in (values or {}).items():
        if k not in decl:
            raise GraphError(f"no parameter {k!r}")
        try:
            current[k] = decl[k].coerce(v)
        except ValueError as e:
            raise GraphError(str(e)) from e
    fallbacks = {f"PUIKIT_FALLBACK_{t.name}": "1" for t in graph.textures
                 if isinstance(t, Target) and t.fallback is not None}

    compiled: "dict[str, tuple[Any, Any]]" = {}
    pipelines = []
    for p in graph.pipelines:
        stages = _stages(p, {})
        compiled[p.name] = stages
        try:
            from . import validate_interface
            validate_interface(stages[0].reflection, stages[1].reflection, p.buffers,
                               p.targets)
        except GpuError as e:
            raise GraphError(f"pipeline {p.name!r}: {e}") from e
        blocks, textures = {}, {}
        for s in stages:
            for r in s.reflection.resources:
                if r.kind == "uniform_buffer":
                    blocks[str(r.binding)] = r.block or r.name
                elif r.kind == "sampled_texture":
                    textures[str(r.binding)] = r.name
                else:
                    raise GraphError(f"pipeline {p.name!r}: {r.name or r.block} is a "
                                     f"{r.kind}, which GL ES 3.0 lacks")
        entry: "dict[str, Any]" = {
            "name": p.name,
            "vertex": stages[0].sources["essl"], "fragment": stages[1].sources["essl"],
            "blocks": blocks, "textures": textures,
            "buffers": [{"stride": b.stride, "step": b.step_mode,
                         "attributes": [[a.location, a.format, a.offset] for a in b.attributes]}
                        for b in p.buffers],
            "targets": [{"format": t.format, "blend": _blend(t.blend)} for t in p.targets],
            "primitive": {"topology": p.primitive.topology, "cull": p.primitive.cull_mode,
                          "front": p.primitive.front_face},
            "depth_stencil": (None if p.depth_stencil is None else
                              {"write": p.depth_stencil.depth_write,
                               "compare": p.depth_stencil.depth_compare}),
        }
        if fallbacks:
            fv, ff = _stages(p, fallbacks)
            entry["fallback"] = {"vertex": fv.sources["essl"], "fragment": ff.sources["essl"]}
        pipelines.append(entry)
    check_reflection(graph, {n: (s[0].reflection, s[1].reflection)
                             for n, s in compiled.items()})

    def blob(data: bytes) -> dict:
        return blob_source(bytes(data)) if blob_source is not None else {"data": _b64(data)}

    textures = []
    for t in graph.textures:
        if isinstance(t, Target):
            textures.append({"name": t.name, "kind": "target", "format": t.format,
                             "size": "screen" if t.screen_sized else [int(v) for v in t.size],
                             "scale": float(t.scale), "mip_levels": int(t.mip_levels),
                             "fallback": t.fallback})
        else:
            assert isinstance(t, Image)
            entry = {"name": t.name, "kind": "image", "format": t.format,
                     "mip_levels": t.mip_levels}
            if t.data is not None:
                entry.update(blob(t.data), width=int(t.width), height=int(t.height))
            elif image_source is not None:
                entry.update(image_source(str(t.path)))
            else:
                import os
                with open(os.path.expanduser(t.path), "rb") as f:
                    entry.update(file=_b64(f.read()))
            textures.append(entry)

    def count(v: Any) -> Any:
        return ["param", v.name] if isinstance(v, ParamRef) else int(v)

    passes = []
    for i, ps in enumerate(graph.passes):
        draws = []
        for d in ps.draws:
            stages = compiled[d.pipeline]
            bindings = {}
            for binding, v in d.bindings.items():
                where = f"pass {i}, draw of {d.pipeline!r}, binding {binding}"
                if isinstance(v, Block):
                    r = _resource(stages, binding)
                    if r is None:
                        continue                 # declared by neither stage: unused
                    packed, fields = _fields(r, v, where)
                    bindings[str(binding)] = {"block": _b64(packed), "fields": fields}
                elif isinstance(v, tuple):
                    bindings[str(binding)] = {"texture": v[0], "sampler": v[1]}
                else:
                    bindings[str(binding)] = {"buffer": v}
            draws.append({"pipeline": d.pipeline, "count": count(d.count),
                          "instances": count(d.instances), "first": int(d.first),
                          "vertex_buffers": list(d.vertex_buffers),
                          "index_buffer": d.index_buffer, "bindings": bindings})
        passes.append({
            "color": [{"target": c.target, "load": c.load,
                       "clear": "clear" if c.clear is CLEAR else [float(x) for x in c.clear],
                       "slice": int(c.slice), "level": int(c.level)} for c in ps.color],
            "depth": (None if ps.depth is None else
                      {"target": ps.depth.target, "load": ps.depth.load,
                       "clear": float(ps.depth.clear)}),
            "when": ps.when, "slices": bool(ps.slices), "label": ps.label, "draws": draws})

    return {
        "version": VERSION,
        "label": graph.label,
        "params": [{"name": p.name, "type": p.type, "default": _jsonable(p.default),
                    "smooth": p.smooth, "min": p.min, "max": p.max} for p in graph.params],
        "values": {k: _jsonable(v) for k, v in current.items()},
        "textures": textures,
        "buffers": [{"name": b.name, "usage": b.usage, "index_format": b.index_format,
                     **blob(b.data)} for b in graph.buffers],
        "samplers": [{"name": s.name, "filter": s.filter,
                      "address": list(s.address) if isinstance(s.address, (list, tuple))
                      else [s.address] * 3, "mipmap_filter": s.mipmap_filter}
                     for s in graph.samplers],
        "pipelines": pipelines,
        "passes": passes,
        "screen": SCREEN,
        "screen_format": SCREEN_FORMAT,
    }


def _jsonable(v: Any) -> Any:
    return list(v) if isinstance(v, tuple) else v
