"""The compilers behind :mod:`puikit.shaderc`: glslang and SPIRV-Cross (#308).

Two ways to reach them, the same settings either way:

- **puikit-shaderc**, the two as one library in ``puikit/_bin/`` (or on the
  system's library path), called through ctypes (:mod:`._lib`). What an app
  ships, and what is used whenever it is there.
- **The command-line tools** - ``glslang`` (or ``glslangValidator``) and
  ``spirv-cross`` from ``PATH``, as Homebrew and the Vulkan SDK install them,
  or from ``PUIKIT_GLSLANG`` / ``PUIKIT_SPIRV_CROSS`` - otherwise.

An app may also ship its shaders precompiled and need neither.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

#: glslang's ``-S`` name for each stage.
STAGE_FLAGS = {"vertex": "vert", "fragment": "frag", "compute": "comp"}

#: SPIRV-Cross's options for each target. Every target takes a resource's slot
#: from its binding (Metal ``[[buffer(n)]]`` / ``[[texture(n)]]`` /
#: ``[[sampler(n)]]``; HLSL's ``b``/``t``/``s``/``u`` registers), so the slots
#: are the app's binding numbers, not the order SPIRV-Cross met them in.
#: ESSL takes Direct3D's and Metal's depth range in clip space (0..w) and maps
#: it onto GL's (-w..w) at the end of a vertex stage, and negates y there too:
#: GL puts clip-space +y at a texture's last row, Metal and Direct3D at its
#: first, so with the flip a pass writes the same rows on every API and a
#: shader samples them with the same coordinates (row 0 at v = 0). A GL
#: executor shows its frame flipped (it draws it to the window upside down,
#: as docs/render_graph.md §8 says) and swaps the front face it culls by.
TARGET_OPTIONS = {
    "msl": ("--msl", "--msl-version", "20100", "--msl-decoration-binding"),
    "hlsl": ("--hlsl", "--shader-model", "50"),
    "essl": ("--es", "--version", "300"),
}

#: The name each target gives a stage's entry point.
ENTRY_NAMES = {"msl": "main0", "hlsl": "main", "essl": "main"}

#: Seconds a compiler may take before it is taken to have hung.
TIMEOUT = 60.0


class ToolError(Exception):
    """A compiler is missing, or refused the source; the message says which."""


def _find(env: str, *names: str) -> "str | None":
    override = os.environ.get(env)
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def glslang() -> "str | None":
    return _find("PUIKIT_GLSLANG", "glslang", "glslangValidator")


def spirv_cross() -> "str | None":
    return _find("PUIKIT_SPIRV_CROSS", "spirv-cross")


def _library():
    from . import _lib
    return _lib.load()


def missing() -> "str | None":
    """Why shaders cannot be compiled here, or None when they can."""
    if _library() is not None:
        return None
    lacking = [name for name, path in (("glslang", glslang()), ("spirv-cross", spirv_cross()))
               if path is None]
    if not lacking:
        return None
    return (f"{' and '.join(lacking)} not found: ship puikit-shaderc in puikit/_bin/, "
            f"install them (Homebrew: brew install glslang spirv-cross; or the Vulkan SDK) "
            f"or ship the shaders precompiled")


def _run(args: "list[str]", what: str) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT)
    except FileNotFoundError as e:
        raise ToolError(f"{what}: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise ToolError(f"{what}: no answer in {TIMEOUT:.0f} s") from e


@functools.lru_cache(maxsize=1)
def version() -> str:
    """Both tools' versions, part of every cache key: a new compiler may write
    different code from the same source."""
    if _library() is not None:
        from . import _lib
        return _lib.version()
    parts = []
    g, s = glslang(), spirv_cross()
    if g:
        out = _run([g, "--version"], "glslang").stdout
        m = re.search(r"Glslang Version:\s*(\S+)", out)
        parts.append("glslang " + (m.group(1) if m else out.strip().splitlines()[0] if out else "?"))
    if s:
        out = _run([s, "--revision"], "spirv-cross")
        parts.append("spirv-cross " + (out.stdout.strip() or out.stderr.strip() or "?"))
    return "; ".join(parts)


def _need(path: "str | None") -> str:
    if path is None:
        raise ToolError(missing() or "a shader compiler is missing")
    return path


def to_spirv(source: str, stage: str, defines: "tuple[tuple[str, str], ...]" = (),
             name: str = "shader") -> bytes:
    """``source`` (GLSL 450, Vulkan semantics) compiled for ``stage`` to SPIR-V.
    ``defines`` are put in as ``-D``; ``name`` stands for the file in errors."""
    if stage not in STAGE_FLAGS:
        raise ToolError(f"unknown stage {stage!r} (one of {', '.join(STAGE_FLAGS)})")
    if _library() is not None:
        from . import _lib
        # -D's preamble: "#define NAME VALUE" a line (glslang's TPreamble).
        preamble = "".join(f"#define {k} {v}\n" if v != "" else f"#define {k}\n"
                           for k, v in defines)
        try:
            return _lib.to_spirv(source, stage, preamble)
        except _lib.LibError as e:
            # Source string 0 is the file the tool would have named.
            text = re.sub(r"(ERROR|WARNING): 0:", rf"\1: {name}:", str(e))
            lines = [ln for ln in text.splitlines() if ln.strip()]
            raise ToolError(f"{name} ({stage}): " + "\n".join(lines)) from None
    tool = _need(glslang())
    with tempfile.TemporaryDirectory(prefix="puikit-shaderc-") as tmp:
        src, out = Path(tmp) / "shader.glsl", Path(tmp) / "shader.spv"
        src.write_text(source, encoding="utf-8")
        args = [tool, "-V", "--target-env", "vulkan1.0", "-S", STAGE_FLAGS[stage]]
        args += [f"-D{k}={v}" if v != "" else f"-D{k}" for k, v in defines]
        args += ["-o", str(out), str(src)]
        done = _run(args, "glslang")
        if done.returncode != 0 or not out.exists():
            text = (done.stdout + done.stderr).replace(str(src), name)
            lines = [ln for ln in text.splitlines() if ln.strip() and ln.strip() != name]
            raise ToolError(f"{name} ({stage}): " + "\n".join(lines))
        return out.read_bytes()


def _cross(spirv: bytes, args: "tuple[str, ...]", what: str) -> str:
    tool = _need(spirv_cross())
    with tempfile.TemporaryDirectory(prefix="puikit-shaderc-") as tmp:
        src, out = Path(tmp) / "shader.spv", Path(tmp) / "out.txt"
        src.write_bytes(spirv)
        done = _run([tool, str(src), *args, "--output", str(out)], "spirv-cross")
        if done.returncode != 0 or not out.exists():
            raise ToolError(f"spirv-cross ({what}): {(done.stderr or done.stdout).strip()}")
        return out.read_text(encoding="utf-8")


def cross(spirv: bytes, stage: str, target: str) -> str:
    """``spirv`` as ``target``'s source (``msl``, ``hlsl`` or ``essl``)."""
    if target not in TARGET_OPTIONS:
        raise ToolError(f"unknown target {target!r} (one of {', '.join(TARGET_OPTIONS)})")
    # Only what the entry point uses is declared, as reflect() lists it: GL ES
    # counts every std140 block in the source active, used or not, and one the
    # graph does not bind for that pass fails each draw (INVALID_OPERATION).
    args = (*TARGET_OPTIONS[target], "--remove-unused-variables")
    if _library() is not None:
        from . import _lib
        flags = _lib.REMOVE_UNUSED
        if target == "essl" and stage == "vertex":
            flags |= _lib.FIXUP_CLIPSPACE | _lib.FLIP_VERT_Y
        if target == "hlsl":
            flags |= _lib.HLSL_COMPAT
        try:
            return _lib.cross(spirv, target, flags)
        except _lib.LibError as e:
            raise ToolError(f"spirv-cross ({target}): {e}") from None
    if target == "essl" and stage == "vertex":
        args = (*args, "--fixup-clipspace", "--flip-vert-y")
    if target == "hlsl":
        # Direct3D 11 has no point size (a point is a pixel): with the compat
        # option gl_PointSize is written to a dropped variable and
        # gl_PointCoord reads (0.5, 0.5), the point's centre, rather than
        # either being refused - a points pass draws, as dots. (Masking the
        # output builtin does not reach the HLSL backend.)
        args = (*args, "--hlsl-enable-compat")
    return _cross(spirv, args, target)


#: The JSON lists of SPIRV-Cross's reflection that hold bound resources.
_RESOURCE_LISTS = ("ubos", "ssbos", "textures", "separate_images", "separate_samplers",
                   "images", "acceleration_structures")


def _used(spirv: bytes) -> "tuple[dict[int, tuple[int, int]], set[int], dict[int, str]] | None":
    """Each resource variable's (set, binding), the ids ``spirv``'s entry
    points name, and the names of ids; None when the module cannot be read."""
    import struct
    if len(spirv) < 20 or len(spirv) % 4:
        return None
    words = struct.unpack(f"<{len(spirv) // 4}I", spirv)
    if words[0] != 0x07230203:
        return None
    sets: "dict[int, int]" = {}
    bindings: "dict[int, int]" = {}
    names: "dict[int, str]" = {}
    entries: "list[int]" = []
    refs: "dict[int, set[int]]" = {}       # function -> ids its instructions name
    calls: "dict[int, set[int]]" = {}      # function -> functions it calls
    current = None
    i = 5
    while i < len(words):
        count, op = words[i] >> 16, words[i] & 0xFFFF
        if count == 0:
            return None
        ops = words[i + 1:i + count]
        if op == 15 and len(ops) >= 2:                 # OpEntryPoint
            entries.append(ops[1])
        elif op == 5 and len(ops) >= 2:                # OpName
            raw = struct.pack(f"<{len(ops) - 1}I", *ops[1:])
            names[ops[0]] = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
        elif op == 71 and len(ops) >= 3:               # OpDecorate
            if ops[1] == 34:                           # DescriptorSet
                sets[ops[0]] = ops[2]
            elif ops[1] == 33:                         # Binding
                bindings[ops[0]] = ops[2]
        elif op == 54 and len(ops) >= 2:               # OpFunction
            current = ops[1]
            refs[current], calls[current] = set(), set()
        elif op == 56:                                 # OpFunctionEnd
            current = None
        elif current is not None:
            # Every operand word: a literal that happens to equal a variable's
            # id only keeps a resource, never drops one.
            refs[current].update(ops)
            if op == 57 and len(ops) >= 3:             # OpFunctionCall
                calls[current].add(ops[2])
        i += count
    seen: "set[int]" = set()
    todo = list(entries)
    used: "set[int]" = set()
    while todo:
        f = todo.pop()
        if f in seen or f not in refs:
            continue
        seen.add(f)
        used |= refs[f]
        todo.extend(calls[f])
    return {v: (sets.get(v, 0), b) for v, b in bindings.items()}, used, names


def used_bindings(spirv: bytes) -> "set[tuple[int, int]] | None":
    """The (set, binding) of every resource ``spirv``'s entry points use, or
    None when the module cannot be read. A resource declared and never read -
    or read only in a function nothing calls - is not in it, as in OpenGL's
    active uniforms and Direct3D's reflection (SPIRV-Cross's own active
    variables, which its reflection does not apply)."""
    found = _used(spirv)
    if found is None:
        return None
    where, used, _names = found
    return {sb for v, sb in where.items() if v in used}


def reflect(spirv: bytes) -> "dict[str, Any]":
    """SPIRV-Cross's reflection of ``spirv``, as parsed JSON: the resources its
    entry points use (used_bindings), not every one declared, so a source
    shared by several passes binds in each only what that pass reads."""
    if _library() is not None:
        from . import _lib
        try:
            data = json.loads(_lib.cross(spirv, "reflect"))
        except _lib.LibError as e:
            raise ToolError(f"spirv-cross (reflect): {e}") from None
    else:
        data = json.loads(_cross(spirv, ("--reflect",), "reflect"))
    found = _used(spirv)
    if found is not None:
        where, used, names = found
        live = {sb for v, sb in where.items() if v in used}
        # Variables may share a binding (passes of one source, each reading one
        # of them): keep the one the entry points read.
        live_names = {names.get(v) for v in used if v in where}
        for key in _RESOURCE_LISTS:
            if key not in data:
                continue
            kept = [r for r in data[key]
                    if (int(r.get("set", 0)), int(r.get("binding", 0))) in live]
            count: "dict[tuple[int, int], int]" = {}
            for r in kept:
                sb = (int(r.get("set", 0)), int(r.get("binding", 0)))
                count[sb] = count.get(sb, 0) + 1
            data[key] = [r for r in kept
                         if count[(int(r.get("set", 0)), int(r.get("binding", 0)))] == 1
                         or r.get("name") in live_names]
    return data
