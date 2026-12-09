"""PuiKit's shader toolchain (@preview, #308): GLSL 450 -> SPIR-V -> each API.

A shader is standard GLSL 450 as Vulkan uses it - ``layout(set, binding)`` on
each resource, ``layout(location)`` on each stage input and output,
``gl_VertexIndex`` / ``gl_InstanceIndex`` - with no PuiKit dialect. glslang
compiles a stage to SPIR-V; SPIRV-Cross writes it for each target and reports
its interface:

=========  ==========================================  ================
target     for                                          entry point
=========  ==========================================  ================
``msl``    Metal (MSL 2.1)                              ``main0``
``hlsl``   Direct3D 11 (HLSL shader model 5.0)          ``main``
``essl``   GL ES 3.0 and WebGL2 (ESSL 3.00)             ``main``
=========  ==========================================  ================

A resource's slot on every target is its binding number - Metal's
``[[buffer(n)]]`` / ``[[texture(n)]]`` / ``[[sampler(n)]]``, HLSL's ``b``/``t``/
``s``/``u`` registers - so the app's ``(set, binding)`` is what it binds by.
Only set 0 is taken for now (Direct3D 11 and GL ES have no sets).

What the app's data must look like is not fixed by PuiKit: :class:`Compiled`
carries the stage's :class:`Reflection`, and :func:`pack` lays Python values
out at the offsets it gives. :func:`unsupported` says what a target cannot run
(a storage buffer in GL ES 3.0) before anything is drawn.

The compilers are found as described in :mod:`puikit.shaderc._tools`; results
are kept in memory and, where :func:`puikit.background.shader_cache_dir` names
one, on disk, under the key :func:`cache_key` makes - the same key a
precompiled bundle is looked up by.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from . import _tools
from ._pack import PackError, block_size, pack
from ._reflect import Member, Reflection, Resource, Variable, parse
from ._tools import ToolError, missing

__all__ = ["TARGETS", "STAGES", "ShaderError", "PackError", "ToolError", "Compiled",
           "Reflection", "Resource", "Member", "Variable", "compile_stage", "cache_key",
           "needs", "unsupported", "CAPABILITIES", "pack", "block_size", "missing"]

logger = logging.getLogger(__name__)

TARGETS = ("msl", "hlsl", "essl")
STAGES = tuple(_tools.STAGE_FLAGS)

#: Bump when what this module writes for the same source and compilers changes.
FORMAT = 1

#: What each target can run, as :func:`needs` names it. GL ES 3.0 / WebGL2
#: have no storage buffers, storage images or compute stage; every target here
#: takes 3D textures and several colour outputs.
CAPABILITIES: "dict[str, frozenset[str]]" = {
    "msl": frozenset({"storage_buffer", "storage_texture", "compute", "texture3d",
                      "multiple_outputs"}),
    "hlsl": frozenset({"storage_buffer", "storage_texture", "compute", "texture3d",
                       "multiple_outputs"}),
    "essl": frozenset({"texture3d", "multiple_outputs"}),
}


class ShaderError(Exception):
    """A shader that cannot be compiled or cannot run on a target."""


@dataclass(frozen=True)
class Compiled:
    """One stage, compiled: its SPIR-V, its interface, and its source for each
    target asked for (``sources[target]``, entry point ``entry[target]``)."""
    stage: str
    key: str
    spirv: bytes = field(repr=False)
    reflection: Reflection = field(repr=False)
    sources: "Mapping[str, str]" = field(repr=False)
    entry: "Mapping[str, str]" = field(default_factory=dict)


def _defines(defines: "Mapping[str, Any] | Iterable[Any] | None") -> "tuple[tuple[str, str], ...]":
    if not defines:
        return ()
    items = defines.items() if isinstance(defines, Mapping) else (
        (d, "") if isinstance(d, str) else tuple(d) for d in defines)
    return tuple(sorted((str(k), "" if v is None else str(v)) for k, v in items))


def cache_key(source: str, stage: str, defines: Any = None,
              targets: "Iterable[str]" = TARGETS, toolchain: "str | None" = None) -> str:
    """The key a compiled stage is kept and looked up by: the source, the stage,
    the defines, the targets, the toolchain's version and this module's
    :data:`FORMAT`. A precompiled entry whose key differs is not used."""
    h = hashlib.sha256()
    for part in (source, stage, json.dumps(_defines(defines)), ",".join(sorted(targets)),
                 _tools.version() if toolchain is None else toolchain, str(FORMAT)):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def needs(reflection: Reflection) -> "frozenset[str]":
    """The capabilities a stage needs (see :data:`CAPABILITIES`)."""
    out = set()
    for r in reflection.resources:
        if r.kind == "storage_buffer":
            out.add("storage_buffer")
        elif r.kind == "storage_texture":
            out.add("storage_texture")
        if "3D" in r.type:
            out.add("texture3d")
    if reflection.stage == "compute":
        out.add("compute")
    if reflection.stage == "fragment" and len(reflection.outputs) > 1:
        out.add("multiple_outputs")
    return frozenset(out)


def unsupported(compiled: "Compiled | Reflection", target: str) -> "list[str]":
    """What of ``compiled`` ``target`` cannot run, as sentences; empty when it can."""
    refl = compiled.reflection if isinstance(compiled, Compiled) else compiled
    lacking = sorted(needs(refl) - CAPABILITIES.get(target, frozenset()))
    out = [f"{refl.stage} stage needs {what}, which {target} lacks" for what in lacking]
    for r in refl.resources:
        if r.set != 0:
            out.append(f"{r.name or r.block} is in set {r.set}; only set 0 is taken for now")
    return out


def _from_disk(key: str) -> "dict[str, Any] | None":
    folder = _cache_folder()
    if folder is None:
        return None
    path = folder / f"{key}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _to_disk(key: str, entry: "dict[str, Any]") -> None:
    folder = _cache_folder()
    if folder is None:
        return
    try:
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f"{key}.tmp"
        tmp.write_text(json.dumps(entry), encoding="utf-8")
        tmp.replace(folder / f"{key}.json")
    except OSError as e:
        logger.warning("shader cache not written: %s", e)


def _cache_folder():
    from ..background import shader_cache_dir
    base = shader_cache_dir()
    return None if base is None else base / "shaderc"


def _entry(stage: str, key: str, data: "dict[str, Any]") -> Compiled:
    return Compiled(stage=stage, key=key, spirv=base64.b64decode(data["spirv"]),
                    reflection=parse(data["reflection"], stage),
                    sources=dict(data["sources"]),
                    entry={t: _tools.ENTRY_NAMES[t] for t in data["sources"]})


@functools.lru_cache(maxsize=256)
def _compile(source: str, stage: str, defines: tuple, targets: tuple, name: str) -> Compiled:
    key = cache_key(source, stage, defines, targets)
    data = _from_disk(key)
    if data is None:
        try:
            spirv = _tools.to_spirv(source, stage, defines, name)
            data = {"spirv": base64.b64encode(spirv).decode("ascii"),
                    "reflection": _tools.reflect(spirv),
                    "sources": {t: _tools.cross(spirv, stage, t) for t in targets}}
        except ToolError as e:
            raise ShaderError(str(e)) from e
        _to_disk(key, data)
    return _entry(stage, key, data)


def compile_stage(source: str, stage: str, defines: Any = None,
                  targets: "Iterable[str]" = TARGETS, name: str = "shader") -> Compiled:
    """``source`` compiled for ``stage`` (``vertex``, ``fragment``, ``compute``)
    and written for each of ``targets``. ``defines`` (a mapping, or names) are
    put in as the preprocessor's; ``name`` stands for the source in errors.
    Raises :class:`ShaderError` with the compiler's message."""
    if stage not in STAGES:
        raise ShaderError(f"unknown stage {stage!r} (one of {', '.join(STAGES)})")
    targets = tuple(targets)
    for t in targets:
        if t not in TARGETS:
            raise ShaderError(f"unknown target {t!r} (one of {', '.join(TARGETS)})")
    return _compile(source, stage, _defines(defines), targets, name)
