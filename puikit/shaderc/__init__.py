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
one, on disk, under the key :func:`cache_key` makes.

A machine with no compilers - Android, a Windows or Linux install without the
Vulkan SDK, a packaged app - runs from a **precompiled bundle**: each stage
for every target, made where the tools are and looked up by the source, the
stage and the defines (:func:`bundle_key`), never by the toolchain. Make one
by running the app (or its tests) with ``PUIKIT_SHADER_BUNDLE_RECORD=<file>``
set, which writes every stage compiled, for every target, to that file at
exit; or with :func:`write_bundle`. Load it with :func:`add_bundle`, or name
it in ``PUIKIT_SHADER_BUNDLE`` (several, ``os.pathsep`` apart). A bundled
stage is used before the compilers are asked.
"""

from __future__ import annotations

import atexit
import base64
import functools
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from . import _tools
from ._pack import PackError, block_size, pack
from ._reflect import Member, Reflection, Resource, Variable, parse
from ._tools import ToolError, missing

__all__ = ["TARGETS", "STAGES", "ShaderError", "PackError", "ToolError", "Compiled",
           "Reflection", "Resource", "Member", "Variable", "compile_stage", "cache_key",
           "needs", "unsupported", "CAPABILITIES", "pack", "block_size", "missing",
           "bundle_key", "add_bundle", "write_bundle", "bundled", "available"]

logger = logging.getLogger(__name__)

TARGETS = ("msl", "hlsl", "essl")
STAGES = tuple(_tools.STAGE_FLAGS)

#: Bump when what this module writes for the same source and compilers changes.
FORMAT = 4

#: What each target can run, as :func:`needs` names it. GL ES 3.0 / WebGL2
#: have no storage buffers, storage images or compute stage; every target here
#: takes 3D textures and several colour outputs. ``point_size``: a point is
#: gl_PointSize pixels across, with gl_PointCoord over it; Direct3D 11 draws
#: every point one pixel wide and reads gl_PointCoord as its centre.
CAPABILITIES: "dict[str, frozenset[str]]" = {
    "msl": frozenset({"storage_buffer", "storage_texture", "compute", "texture3d",
                      "multiple_outputs", "point_size"}),
    "hlsl": frozenset({"storage_buffer", "storage_texture", "compute", "texture3d",
                       "multiple_outputs"}),
    "essl": frozenset({"texture3d", "multiple_outputs", "point_size"}),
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


# --- precompiled bundles --------------------------------------------------------

#: Bundled stages by bundle_key (add_bundle).
_bundled: "dict[str, dict[str, Any]]" = {}
#: The keys PuiKit's own bundle brought (not the app's).
_builtin_keys: "set[str]" = set()
#: Stages compiled in this process, for every target, by bundle_key: what
#: write_bundle and PUIKIT_SHADER_BUNDLE_RECORD write.
_recorded: "dict[str, dict[str, Any]]" = {}


def bundle_key(source: str, stage: str, defines: Any = None) -> str:
    """The key a stage is bundled under: its source, stage and defines and
    this module's :data:`FORMAT` - not the toolchain, which the machine that
    reads a bundle need not have."""
    h = hashlib.sha256()
    for part in (source, stage, json.dumps(_defines(defines)), str(FORMAT)):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def add_bundle(bundle: Any) -> int:
    """Use the stages in ``bundle`` (a path, or the mapping
    :func:`write_bundle` writes) from now on; returns how many it held. A
    bundle of another :data:`FORMAT` is ignored, with a warning."""
    if not isinstance(bundle, Mapping):
        try:
            with open(os.fspath(bundle), encoding="utf-8") as f:
                bundle = json.load(f)
        except (OSError, ValueError) as e:
            logger.warning("shader bundle %s not read: %s", bundle, e)
            return 0
    if bundle.get("format") != FORMAT:
        logger.warning("shader bundle of format %r ignored (this PuiKit reads %d)",
                       bundle.get("format"), FORMAT)
        return 0
    entries = bundle.get("stages", {})
    _bundled.update(entries)
    _compile.cache_clear()
    return len(entries)


def available() -> bool:
    """Whether stages can be had here at all: the compilers are installed, or
    a bundle is loaded (which may still lack a stage asked for)."""
    return missing() is None or bool(set(_bundled) - _builtin_keys)


def bundled(source: str, stage: str, defines: Any = None) -> bool:
    """Whether a bundle holds this stage."""
    return bundle_key(source, stage, _defines(defines)) in _bundled


def write_bundle(path: Any, merge: bool = True) -> int:
    """Write every stage compiled in this process so far, for every target,
    to ``path`` (merged into what is there, unless ``merge`` is false);
    returns how many the file holds."""
    stages: "dict[str, Any]" = {}
    if merge:
        try:
            with open(os.fspath(path), encoding="utf-8") as f:
                old = json.load(f)
            if old.get("format") == FORMAT:
                stages.update(old.get("stages", {}))
        except (OSError, ValueError):
            pass
    stages.update(_recorded)
    tmp = f"{os.fspath(path)}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"format": FORMAT, "stages": stages}, f, sort_keys=True)
    os.replace(tmp, os.fspath(path))
    return len(stages)


def _record_path() -> "str | None":
    return os.environ.get("PUIKIT_SHADER_BUNDLE_RECORD") or None


def _write_record() -> None:
    path = _record_path()
    if path and _recorded:
        try:
            write_bundle(path)
        except OSError as e:
            logger.warning("shader bundle %s not written: %s", path, e)


def _entry(stage: str, key: str, data: "dict[str, Any]") -> Compiled:
    return Compiled(stage=stage, key=key, spirv=base64.b64decode(data["spirv"]),
                    reflection=parse(data["reflection"], stage),
                    sources=dict(data["sources"]),
                    entry={t: _tools.ENTRY_NAMES[t] for t in data["sources"]})


@functools.lru_cache(maxsize=256)
def _compile(source: str, stage: str, defines: tuple, targets: tuple, name: str) -> Compiled:
    bkey = bundle_key(source, stage, defines)
    data = _bundled.get(bkey)
    if data is not None and all(t in data["sources"] for t in targets):
        return _entry(stage, bkey, data)
    recording = _record_path() is not None
    # Recorded for a bundle: every target, whichever this call asked for.
    want = TARGETS if recording else targets
    key = cache_key(source, stage, defines, want)
    data = _from_disk(key)
    if data is None:
        if _tools.missing() is not None and _bundled:
            raise ShaderError(f"{name} ({stage}) is not in the shader bundle, and "
                              f"{_tools.missing()}")
        try:
            spirv = _tools.to_spirv(source, stage, defines, name)
            sources = {}
            for t in want:
                try:
                    sources[t] = _tools.cross(spirv, stage, t)
                except ToolError:
                    if t in targets:
                        raise
                    # Recorded for a bundle: a target this stage cannot
                    # be written for is left out (the bundle lacks it).
                    logger.info("%s (%s) has no %s translation", name, stage, t)
            data = {"spirv": base64.b64encode(spirv).decode("ascii"),
                    "reflection": _tools.reflect(spirv), "sources": sources}
        except ToolError as e:
            raise ShaderError(str(e)) from e
        _to_disk(key, data)
    if recording:
        _recorded[bkey] = data
    return _entry(stage, key, data)


#: PuiKit's own stages (the Scene composite), precompiled: made by
#: scripts/make_shader_bundle.py, checked by tests/test_shaderc.py.
BUILTIN = os.path.join(os.path.dirname(__file__), "builtin.json")


def _load_env_bundles() -> None:
    if os.path.exists(BUILTIN):
        before = set(_bundled)
        add_bundle(BUILTIN)
        _builtin_keys.update(set(_bundled) - before)
    for path in filter(None, os.environ.get("PUIKIT_SHADER_BUNDLE", "").split(os.pathsep)):
        add_bundle(path)


_load_env_bundles()
atexit.register(_write_record)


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
