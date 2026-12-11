"""puikit-shaderc: glslang and SPIRV-Cross as one library, through ctypes (#308).

The library is built by the puikit-bin-deps repository - glslang and
SPIRV-Cross pinned to one Vulkan SDK tag, statically linked, behind a small C
API of its own (``pks_to_spirv``, ``pks_cross``) that does what PuiKit ran the
command-line tools for, with the same settings. An application ships it in
``puikit/_bin/`` (``scripts/fetch_shaderc.py`` puts one in a development
checkout); :func:`load` finds it, in order, at:

1. ``_bin/`` inside the puikit package;
2. the system's library path (``ctypes.util.find_library``).

Nothing per-user is searched, and no environment variable redirects it.
Without it, :mod:`puikit.shaderc` runs the command-line tools from ``PATH``
as before. A library of another ABI is refused.

Calls are serialized: glslang's process-wide state is set up once, and one
compile at a time costs nothing PuiKit notices (stages are cached).
"""

from __future__ import annotations

import ctypes as C
import ctypes.util
import logging
import os
import sys
import threading

log = logging.getLogger("puikit.shaderc")

#: The ``pks_abi()`` this PuiKit speaks.
ABI = 1

STAGES = {"vertex": 0, "fragment": 1, "compute": 2}
TARGETS = {"msl": 0, "hlsl": 1, "essl": 2, "reflect": 3}
REMOVE_UNUSED, FIXUP_CLIPSPACE, FLIP_VERT_Y, HLSL_COMPAT = 1, 2, 4, 8


class LibError(Exception):
    """The library refused a source; the message is the compiler's."""


def _names() -> "list[str]":
    if sys.platform == "darwin":
        return ["libpuikit-shaderc.dylib"]
    if sys.platform == "win32":
        return ["puikit-shaderc.dll"]
    return ["libpuikit-shaderc.so"]


def bundled_dir() -> str:
    """``puikit/_bin/``: where a bundled copy of the library sits."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "_bin")


_lib = None
_error: "str | None" = None
_lock = threading.Lock()


def _bind(lib) -> None:
    u32p = C.POINTER(C.c_uint32)
    lib.pks_abi.restype = C.c_int
    lib.pks_abi.argtypes = []
    lib.pks_version.restype = C.c_char_p
    lib.pks_version.argtypes = []
    lib.pks_to_spirv.restype = C.c_int
    lib.pks_to_spirv.argtypes = [C.c_char_p, C.c_int, C.c_char_p, C.POINTER(u32p),
                                 C.POINTER(C.c_size_t), C.POINTER(C.c_void_p)]
    lib.pks_cross.restype = C.c_int
    lib.pks_cross.argtypes = [u32p, C.c_size_t, C.c_int, C.c_int, C.POINTER(C.c_void_p),
                              C.POINTER(C.c_void_p)]
    lib.pks_free.restype = None
    lib.pks_free.argtypes = [C.c_void_p]


def load():
    """The loaded library, or None (:func:`load_error` says why)."""
    global _lib, _error
    if _lib is not None or _error is not None:
        return _lib
    candidates = [os.path.join(bundled_dir(), n) for n in _names()]
    found = ctypes.util.find_library("puikit-shaderc")
    if found:
        candidates.append(found)
    errors = []
    for path in candidates:
        if os.path.isabs(path) and not os.path.exists(path):
            continue
        try:
            lib = C.CDLL(path)
            _bind(lib)
            abi = lib.pks_abi()
        except (OSError, AttributeError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        if abi != ABI:
            errors.append(f"{path}: ABI {abi}, but this PuiKit speaks {ABI}")
            continue
        log.info("puikit-shaderc (%s) loaded from %s", lib.pks_version().decode(), path)
        _lib = lib
        return _lib
    _error = "; ".join(errors) or "puikit-shaderc not found (not in puikit/_bin/ nor on the system's library path)"
    return None


def load_error() -> "str | None":
    load()
    return _error


def version() -> str:
    """``glslang X.Y.Z; spirv-cross <tag>`` of the loaded library."""
    return load().pks_version().decode()


def _take(lib, p: C.c_void_p) -> str:
    if not p.value:
        return ""
    try:
        return C.string_at(p.value).decode("utf-8", "replace")
    finally:
        lib.pks_free(p.value)


def to_spirv(source: str, stage: str, preamble: str) -> bytes:
    """``source`` (GLSL 450) for ``stage`` as SPIR-V; ``preamble`` the
    ``#define`` lines. Raises :class:`LibError` with glslang's messages."""
    lib = load()
    words, count, msgs = C.POINTER(C.c_uint32)(), C.c_size_t(), C.c_void_p()
    with _lock:
        rc = lib.pks_to_spirv(source.encode("utf-8"), STAGES[stage],
                              preamble.encode("utf-8") if preamble else None,
                              C.byref(words), C.byref(count), C.byref(msgs))
        text = _take(lib, msgs)
        if rc != 0:
            raise LibError(text.strip() or "glslang failed")
        try:
            return C.string_at(words, count.value * 4)
        finally:
            lib.pks_free(C.cast(words, C.c_void_p))


def cross(spirv: bytes, target: str, flags: int = 0) -> str:
    """``spirv`` as ``target``'s source (``msl``, ``hlsl``, ``essl``) or
    SPIRV-Cross's reflection JSON (``reflect``)."""
    lib = load()
    n = len(spirv) // 4
    words = (C.c_uint32 * n).from_buffer_copy(spirv[:n * 4])
    out, msgs = C.c_void_p(), C.c_void_p()
    with _lock:
        rc = lib.pks_cross(words, n, TARGETS[target], flags, C.byref(out), C.byref(msgs))
        text, err = _take(lib, out), _take(lib, msgs)
    if rc != 0:
        raise LibError(err.strip() or "spirv-cross failed")
    return text
