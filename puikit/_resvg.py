"""SVG to pixels with resvg, through ctypes - every backend's SVG decoder.

The library is puikit-resvg: resvg's own C API, built by the puikit-bin-deps
repository with its default features (text with the system's fonts, SVGZ,
embedded raster images) and nothing else linked. ``scripts/fetch_resvg.py``
puts one in a development checkout's ``puikit/_bin/``; an application ships
its copy there. :func:`load` finds it, in order, at:

1. ``_bin/`` inside the puikit package;
2. the system's library path (``ctypes.util.find_library``).

Without it SVG stays what it was: drawn where the platform's own decoder reads
it (``NSImage`` on macOS, the browser on the web backend) and an unknown
format elsewhere, where a document shows the picture's alt text instead.

Why one decoder for every backend rather than each platform's: Direct2D's SVG
support draws no ``<text>`` (a badge or a button comes out as a blank shape),
the terminals decode through Pillow, which reads no SVG at all, and Android's
decoder has none either. macOS's ``NSImage`` does draw SVG, but it goes to
resvg too, so a document looks the same on every platform. resvg renders the
same picture everywhere, into the straight-alpha
:class:`~puikit.image.RasterImage` (or, for Windows and macOS, the
premultiplied bitmap they take) that every backend already draws.

The system fonts are loaded once, on the first SVG, and shared; a parse and a
render hold a lock, so the worker threads decoding images take turns (an SVG
renders in a millisecond or two at the sizes a UI draws).
"""

from __future__ import annotations

import ctypes as C
import ctypes.util
import logging
import os
import sys
import threading
from functools import lru_cache
from typing import Any, Callable

log = logging.getLogger("puikit.resvg")

#: File suffixes resvg reads (``.svgz`` is gzip-compressed SVG).
SUFFIXES = frozenset({".svg", ".svgz"})

#: The longest side a render may have, in pixels: a picture is drawn at most
#: at the window's size, and a hostile ``width="1e9"`` must not allocate it.
MAX_SIDE = 16384


class _Transform(C.Structure):
    _fields_ = [(n, C.c_float) for n in "abcdef"]


class _Size(C.Structure):
    _fields_ = [("width", C.c_float), ("height", C.c_float)]


def _names() -> "list[str]":
    if sys.platform == "darwin":
        return ["libpuikit-resvg.dylib"]
    if sys.platform == "win32":
        return ["puikit-resvg.dll"]
    return ["libpuikit-resvg.so"]


def bundled_dir() -> str:
    """``puikit/_bin/``: where a bundled copy of the library sits."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "_bin")


_lib: Any = None
_error: "str | None" = None
_tried = False
_options: Any = None
_lock = threading.Lock()


def _bind(lib: Any) -> None:
    vp = C.c_void_p
    lib.resvg_options_create.restype = vp
    lib.resvg_options_create.argtypes = []
    lib.resvg_options_load_system_fonts.restype = None
    lib.resvg_options_load_system_fonts.argtypes = [vp]
    lib.resvg_options_set_resources_dir.restype = None
    lib.resvg_options_set_resources_dir.argtypes = [vp, C.c_char_p]
    lib.resvg_parse_tree_from_data.restype = C.c_int32
    lib.resvg_parse_tree_from_data.argtypes = [C.c_char_p, C.c_size_t, vp, C.POINTER(vp)]
    lib.resvg_get_image_size.restype = _Size
    lib.resvg_get_image_size.argtypes = [vp]
    lib.resvg_render.restype = None
    lib.resvg_render.argtypes = [vp, _Transform, C.c_uint32, C.c_uint32, C.c_char_p]
    lib.resvg_tree_destroy.restype = None
    lib.resvg_tree_destroy.argtypes = [vp]
    # puikit-resvg's one addition (puikit-bin-deps resvg/shim.rs): the size
    # through pointers. ctypes on Windows ARM64 misreads the two-float struct
    # resvg_get_image_size returns; a system libresvg has no shim, and there
    # the struct return is used.
    if hasattr(lib, "pkr_image_size"):
        fp = C.POINTER(C.c_float)
        lib.pkr_image_size.restype = None
        lib.pkr_image_size.argtypes = [vp, fp, fp]


def _image_size(tree: Any) -> "tuple[float, float]":
    if hasattr(_lib, "pkr_image_size"):
        w, h = C.c_float(), C.c_float()
        _lib.pkr_image_size(tree, C.byref(w), C.byref(h))
        return float(w.value), float(h.value)
    s = _lib.resvg_get_image_size(tree)
    return float(s.width), float(s.height)


def load() -> Any:
    """The loaded library, or None (:func:`load_error` says why)."""
    global _lib, _error, _tried
    if _tried:
        return _lib
    with _lock:
        if _tried:
            return _lib
        candidates = [os.path.join(bundled_dir(), n) for n in _names()]
        found = ctypes.util.find_library("puikit-resvg")
        if found:
            candidates.append(found)
        for path in candidates:
            if not (os.path.isabs(path) and os.path.exists(path)) and path is not found:
                continue
            try:
                lib = C.CDLL(path)
                _bind(lib)
            except (OSError, AttributeError) as e:
                _error = f"{path}: {e}"
                continue
            _lib, _error = lib, None
            break
        else:
            if _error is None:
                _error = "puikit-resvg is not installed (scripts/fetch_resvg.py)"
        _tried = True
    return _lib


def load_error() -> "str | None":
    load()
    return _error


def available() -> bool:
    """Whether SVG can be decoded here."""
    return load() is not None


def is_svg(source: Any) -> bool:
    """Whether ``source`` is a path naming an SVG file."""
    if not isinstance(source, (str, os.PathLike)):
        return False
    return os.path.splitext(os.fspath(source))[1].lower() in SUFFIXES


def _shared_options() -> Any:
    """The options every parse uses, made once: the system's fonts loaded
    (the slow part, a scan of the font folders). Call with ``_lock`` held."""
    global _options
    if _options is None:
        _options = _lib.resvg_options_create()
        _lib.resvg_options_load_system_fonts(_options)
    return _options


def _parse(path: str) -> Any:
    """A render tree for the file at ``path``, or None. Call with ``_lock``
    held; the caller destroys the tree. A relative ``<image href>`` in it
    resolves against the file's own folder."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    opt = _shared_options()
    folder = os.path.dirname(os.path.abspath(path))
    _lib.resvg_options_set_resources_dir(opt, folder.encode("utf-8"))
    tree = C.c_void_p()
    rc = _lib.resvg_parse_tree_from_data(data, len(data), opt, C.byref(tree))
    if rc != 0 or not tree.value:
        log.info(f"resvg could not parse {path} (error {rc})")
        return None
    return tree


@lru_cache(maxsize=512)
def _size_cached(path: str, _mtime: int, _length: int) -> "tuple[int, int] | None":
    with _lock:
        tree = _parse(path)
        if tree is None:
            return None
        try:
            fw, fh = _image_size(tree)
        finally:
            _lib.resvg_tree_destroy(tree)
    w, h = round(fw), round(fh)
    return (w, h) if w > 0 and h > 0 else None


def size(source: Any) -> "tuple[int, int] | None":
    """The SVG's own ``(width, height)`` - its CSS pixels, which is the size a
    browser lays it out at - or None (not an SVG, unreadable, no library)."""
    if not is_svg(source) or load() is None:
        return None
    path = os.fspath(source)
    try:
        st = os.stat(path)
    except OSError:
        return None
    return _size_cached(path, st.st_mtime_ns, st.st_size)


def render(source: Any, side: "int | Callable[[int, int], int]" = 0
           ) -> "tuple[bytes, int, int, int, int] | None":
    """Render the SVG at ``source`` with its long side ``side`` pixels (0: its
    own size; or a function of its own ``(width, height)`` giving that side).
    Returns ``(premultiplied RGBA, width, height, own width, own height)``,
    or None when it cannot be rendered."""
    if load() is None:
        return None
    path = os.fspath(source)
    with _lock:
        tree = _parse(path)
        if tree is None:
            return None
        try:
            fw, fh = _image_size(tree)
            if fw <= 0 or fh <= 0:
                return None
            want = side(max(1, round(fw)), max(1, round(fh))) if callable(side) else side
            long_side = max(fw, fh)
            want = long_side if not want or want <= 0 else float(want)
            scale = min(want, MAX_SIDE) / long_side
            w, h = max(1, round(fw * scale)), max(1, round(fh * scale))
            buf = C.create_string_buffer(w * h * 4)
            _lib.resvg_render(tree, _Transform(w / fw, 0, 0, h / fh, 0, 0), w, h, buf)
        finally:
            _lib.resvg_tree_destroy(tree)
    return buf.raw, w, h, max(1, round(fw)), max(1, round(fh))


def premultiplied_to_bgra(rgba: bytes) -> bytes:
    """Premultiplied RGBA as premultiplied BGRA (the Windows bitmaps' order)."""
    out = bytearray(rgba)
    out[0::4], out[2::4] = rgba[2::4], rgba[0::4]
    return bytes(out)


def premultiplied_to_straight(rgba: bytes, width: int, height: int) -> bytes:
    """Premultiplied RGBA as straight RGBA (what a RasterImage holds): through
    Pillow's own conversion when it is there, else per pixel."""
    try:
        from PIL import Image

        return Image.frombuffer("RGBa", (width, height), rgba, "raw", "RGBa", 0, 1) \
            .convert("RGBA").tobytes()
    except ImportError:
        pass
    out = bytearray(rgba)
    for i in range(0, len(out), 4):
        a = out[i + 3]
        if 0 < a < 255:
            out[i] = min(255, out[i] * 255 // a)
            out[i + 1] = min(255, out[i + 1] * 255 // a)
            out[i + 2] = min(255, out[i + 2] * 255 // a)
    return bytes(out)


def raster(source: Any, side: "int | Callable[[int, int], int]" = 0) -> Any:
    """The SVG at ``source`` as a :class:`~puikit.image.RasterImage` (see
    :func:`render` for ``side``), or None."""
    from .image import RasterImage

    r = render(source, side)
    if r is None:
        return None
    rgba, w, h, _fw, _fh = r
    return RasterImage(w, h, premultiplied_to_straight(rgba, w, h))
