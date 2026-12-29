"""Low-level ctypes bindings for Win32, Direct2D, and DirectWrite.

No ``pywin32`` / ``comtypes`` dependency: window messages go through plain
``user32``/``kernel32`` stdcall exports, and the handful of Direct2D /
DirectWrite COM interfaces we need are called by walking each object's vtable
by hand (see ``ComPtr.call``) rather than declaring full per-interface ctypes
Structures. Each ``call(index, ...)`` site names the method it's invoking and
the index is the method's position in the interface's vtable (counting
inherited base-interface methods first, per the COM ABI) — see the docstring
on ``ComPtr`` for how the indices below were derived.

This module only wires up the primitives the backend actually uses: a few
``ID2D1RenderTarget`` drawing calls, one solid-color brush, text layout
metrics (``IDWriteTextLayout.GetMetrics``), and image decode (WIC — the one
COM interface here that's a real CoCreateInstance class rather than a plain
DLL export). Text *metrics* are measured through DirectWrite's own layout
engine rather than GDI, since GDI's metrics for the same font/text can
disagree with DirectWrite's actual rendering by a wide margin; GDI is used
only for the monospace base/grid font's cell size, which doesn't need to
match anything since each grid glyph gets its own backend-declared clip cell.

``numpy`` (a real, mandatory dependency — see pyproject.toml) vectorizes the
one piece of actual pixel math this module does: alpha-premultiplying a
decoded image's pixels by hand before handing them to D2D, since neither
WIC's format converter nor ``ID2D1RenderTarget.CreateBitmap`` will do it
themselves (see ``_premultiply_bgra``).
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from typing import Any

from ..image import upright_size
from ..text import utf16_units

import numpy as np

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)
d2d1 = ctypes.WinDLL("d2d1")
dwrite = ctypes.WinDLL("dwrite")

PTR_SIZE = ctypes.sizeof(ctypes.c_void_p)

LRESULT = ctypes.c_ssize_t
WPARAM = wintypes.WPARAM
LPARAM = wintypes.LPARAM
HWND = wintypes.HWND

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, ctypes.c_uint, WPARAM, LPARAM)


# --- GUIDs -------------------------------------------------------------------


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_uint8 * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "GUID":
        s = s.replace("{", "").replace("}", "")
        d1, d2, d3, d4a, d4b = s.split("-")
        data4 = bytes.fromhex(d4a) + bytes.fromhex(d4b)
        return cls(int(d1, 16), int(d2, 16), int(d3, 16), (ctypes.c_uint8 * 8)(*data4))


IID_IDWriteFactory = GUID.from_str("b859ee5a-d838-4b5b-a2e8-1adc7d93db48")


# --- Direct2D structs --------------------------------------------------------


class D2D1_COLOR_F(ctypes.Structure):
    _fields_ = [("r", ctypes.c_float), ("g", ctypes.c_float), ("b", ctypes.c_float), ("a", ctypes.c_float)]


class D2D1_POINT_2F(ctypes.Structure):
    _fields_ = [("x", ctypes.c_float), ("y", ctypes.c_float)]


class D2D1_RECT_F(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_float),
        ("top", ctypes.c_float),
        ("right", ctypes.c_float),
        ("bottom", ctypes.c_float),
    ]


class D2D1_ROUNDED_RECT(ctypes.Structure):
    _fields_ = [("rect", D2D1_RECT_F), ("radiusX", ctypes.c_float), ("radiusY", ctypes.c_float)]


class D2D1_SIZE_U(ctypes.Structure):
    _fields_ = [("width", ctypes.c_uint32), ("height", ctypes.c_uint32)]


class D2D1_MATRIX_3X2_F(ctypes.Structure):
    _fields_ = [
        ("_11", ctypes.c_float),
        ("_12", ctypes.c_float),
        ("_21", ctypes.c_float),
        ("_22", ctypes.c_float),
        ("_31", ctypes.c_float),  # dx
        ("_32", ctypes.c_float),  # dy
    ]

    @classmethod
    def identity(cls) -> "D2D1_MATRIX_3X2_F":
        return cls(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    @classmethod
    def translation(cls, dx: float, dy: float) -> "D2D1_MATRIX_3X2_F":
        return cls(1.0, 0.0, 0.0, 1.0, dx, dy)

    @classmethod
    def scale_about(cls, sx: float, sy: float, cx: float, cy: float) -> "D2D1_MATRIX_3X2_F":
        # scale around (cx, cy): translate(-c) * scale * translate(c)
        return cls(sx, 0.0, 0.0, sy, cx - sx * cx, cy - sy * cy)


class D2D1_PIXEL_FORMAT(ctypes.Structure):
    _fields_ = [("format", ctypes.c_uint32), ("alphaMode", ctypes.c_uint32)]


class D2D1_MATRIX_5X4_F(ctypes.Structure):
    """A 5x4 color transform (D2D1ColorMatrix's ColorMatrix property): rows are
    the R,G,B,A inputs plus a 5th bias row, columns the R,G,B,A outputs, so
    out_c = sum_in(in * m[in][c]) + m[bias][c]. Row-major, matching d2d1_1.h."""

    _fields_ = [(f"_{r}{c}", ctypes.c_float) for r in range(1, 6) for c in range(1, 5)]


class D2D1_GRADIENT_STOP(ctypes.Structure):
    _fields_ = [("position", ctypes.c_float), ("color", D2D1_COLOR_F)]


class D2D1_LINEAR_GRADIENT_BRUSH_PROPERTIES(ctypes.Structure):
    _fields_ = [("startPoint", D2D1_POINT_2F), ("endPoint", D2D1_POINT_2F)]


class D2D1_RADIAL_GRADIENT_BRUSH_PROPERTIES(ctypes.Structure):
    _fields_ = [
        ("center", D2D1_POINT_2F),
        ("gradientOriginOffset", D2D1_POINT_2F),
        ("radiusX", ctypes.c_float),
        ("radiusY", ctypes.c_float),
    ]


D2D1_DRAW_TEXT_OPTIONS_NONE = 0
D2D1_DRAW_TEXT_OPTIONS_CLIP = 0x00000002
DWRITE_MEASURING_MODE_NATURAL = 0
DWRITE_WORD_WRAPPING_NO_WRAP = 1
D2D1_ANTIALIAS_MODE_PER_PRIMITIVE = 0
D2D1_ANTIALIAS_MODE_ALIASED = 1

D2D1_LAYER_OPTIONS_NONE = 0


class D2D1_LAYER_PARAMETERS(ctypes.Structure):
    """Parameters for ID2D1RenderTarget::PushLayer (the offscreen-compositing
    layer used for fade transitions — see animation.md). Field
    order/types mirror d2d1.h's v1.0 struct exactly; ctypes default alignment
    (largest member is an 8-byte pointer, no #pragma pack in the header) matches
    the native layout, so no _pack_."""

    _fields_ = [
        ("contentBounds", D2D1_RECT_F),        # clip/bounds of the layer
        ("geometricMask", ctypes.c_void_p),    # ID2D1Geometry* — NULL
        ("maskAntialiasMode", ctypes.c_uint32),
        ("maskTransform", D2D1_MATRIX_3X2_F),
        ("opacity", ctypes.c_float),           # the group alpha g
        ("opacityBrush", ctypes.c_void_p),     # ID2D1Brush* — NULL
        ("layerOptions", ctypes.c_uint32),
    ]


def infinite_rect() -> D2D1_RECT_F:
    """D2D1::InfiniteRect() — an unbounded layer. Prefer a real widget rect
    where possible: an unbounded layer forces D2D to allocate a full-target
    intermediate."""
    import sys

    f = sys.float_info.max
    return D2D1_RECT_F(-f, -f, f, f)


# --- generic COM vtable calling ----------------------------------------------


def _read_ptr(address: int) -> int:
    return ctypes.cast(ctypes.c_void_p(address), ctypes.POINTER(ctypes.c_void_p))[0] or 0


# Keyed by (restype, *argtypes) — see ComPtr.call for why this exists.
_functype_cache: dict[tuple, Any] = {}
# Keyed by (slot address, signature): the foreign function bound to one vtable
# slot. Every object of one interface shares the slots, so this stays as small
# as the set of methods called.
_bound_cache: dict[tuple, Any] = {}


class ComPtr:
    """A COM interface pointer, called by raw vtable index.

    Declaring full per-interface ``ctypes.Structure`` vtables (as most ctypes
    COM wrappers do) means getting every inherited base-interface method's
    *signature* right, even ones never called. Since a vtable is just a flat
    array of function pointers, ``call`` only needs the target method's
    *position* in that array (inherited methods counted, in declaration
    order) and that one method's real signature — every index used below is
    annotated with the interface/method it names, derived from the public
    d2d1.h / dwrite.h declaration order.
    """

    __slots__ = ("addr", "_bound")

    def __init__(self, addr: int = 0):
        self.addr = addr or 0
        self._bound = None

    def __bool__(self) -> bool:
        return bool(self.addr)

    def call(self, index: int, restype, argtypes: list, *args):
        # The resolved foreign function is kept per pointer and method index:
        # an object's vtable never changes, so reading the vtable and the slot
        # and binding a function to it again on every call (three ctypes
        # round trips, most of a draw call's Python cost) is redone work. A
        # frame of a file list makes ~700 of these calls on a handful of
        # long-lived objects (the device context, the brush, the cached text
        # layouts), and the cache took the Direct2D pass from ~20 to ~15 ms
        # (xefm#884, docs/windows_backend.md).
        #
        # The entry keeps the signature it was bound with, and a call with
        # another one rebinds: callers may declare one method two ways (a
        # c_char_p and a c_void_p data pointer), and a function bound for the
        # first rejects the second's arguments - on the render thread, every
        # frame, which left the window up and frozen. Comparing a short list
        # of types is cheap next to the binding it saves.
        bound = self._bound
        if bound is not None:
            entry = bound.get(index)
            if entry is not None and entry[0] is restype and entry[1] == argtypes:
                return entry[2](self.addr, *args)
        else:
            bound = self._bound = {}
        vtbl = _read_ptr(self.addr)
        slot = _read_ptr(vtbl + index * PTR_SIZE)
        # ctypes.WINFUNCTYPE(...) builds a new ctypes type every time it's
        # called — expensive (it's metaclass work). The (restype, argtypes)
        # signature is the same on every call to a given D2D/DWrite method,
        # so the constructed type is cached and reused module-wide; objects of
        # one interface share their slots too, so the bound function is.
        sig = (restype, *argtypes)
        fn = _bound_cache.get((slot, sig))
        if fn is None:
            functype = _functype_cache.get(sig)
            if functype is None:
                functype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
                _functype_cache[sig] = functype
            fn = _bound_cache[(slot, sig)] = functype(slot)
        bound[index] = (restype, list(argtypes), fn)
        return fn(self.addr, *args)

    def release(self) -> None:
        if self.addr:
            self.call(2, ctypes.c_uint32, [])  # IUnknown::Release
            self.addr = 0
            self._bound = None


def hresult_ok(hr: int) -> bool:
    return hr >= 0


# --- ID2D1RenderTarget (vtable: IUnknown[0-2], ID2D1Resource.GetFactory[3],
#     CreateBitmap[4], CreateBitmapFromWicBitmap[5], CreateSharedBitmap[6],
#     CreateBitmapBrush[7], CreateSolidColorBrush[8],
#     CreateGradientStopCollection[9], CreateLinearGradientBrush[10],
#     CreateRadialGradientBrush[11], CreateCompatibleRenderTarget[12],
#     CreateLayer[13], CreateMesh[14], DrawLine[15], DrawRectangle[16],
#     FillRectangle[17], DrawRoundedRectangle[18], FillRoundedRectangle[19],
#     DrawEllipse[20], FillEllipse[21], DrawGeometry[22], FillGeometry[23],
#     FillMesh[24], FillOpacityMask[25], DrawBitmap[26], DrawText[27],
#     DrawTextLayout[28], DrawGlyphRun[29], SetTransform[30],
#     GetTransform[31], SetAntialiasMode[32], GetAntialiasMode[33],
#     SetTextAntialiasMode[34], GetTextAntialiasMode[35],
#     SetTextRenderingParams[36], GetTextRenderingParams[37], SetTags[38],
#     GetTags[39], PushLayer[40], PopLayer[41], Flush[42],
#     SaveDrawingState[43], RestoreDrawingState[44], PushAxisAlignedClip[45],
#     PopAxisAlignedClip[46], Clear[47], BeginDraw[48], EndDraw[49],
#     GetPixelFormat[50], SetDpi[51], GetDpi[52], GetSize[53],
#     GetPixelSize[54], GetMaximumBitmapSize[55], IsSupported[56]) -------------

_IDX_RT_CREATE_SOLID_BRUSH = 8
_IDX_RT_CREATE_GRADIENT_STOP_COLLECTION = 9
_IDX_RT_CREATE_LINEAR_GRADIENT_BRUSH = 10
_IDX_RT_CREATE_RADIAL_GRADIENT_BRUSH = 11
_IDX_RT_DRAW_LINE = 15
_IDX_RT_DRAW_RECTANGLE = 16
_IDX_RT_FILL_RECTANGLE = 17
_IDX_RT_DRAW_ROUNDED_RECTANGLE = 18
_IDX_RT_FILL_ROUNDED_RECTANGLE = 19
_IDX_RT_DRAW_TEXT = 27
_IDX_RT_DRAW_TEXT_LAYOUT = 28
_IDX_RT_SET_TRANSFORM = 30
_IDX_RT_SET_ANTIALIAS_MODE = 32
_IDX_RT_SET_TEXT_ANTIALIAS_MODE = 34
# Inherited ID2D1RenderTarget::PushLayer/PopLayer. NOTE: _render_target is an
# ID2D1DeviceContext, which appends its own PushLayer(D2D1_LAYER_PARAMETERS1*)
# overload at a higher slot; index 40 is the v1.0 PushLayer taking the plain
# D2D1_LAYER_PARAMETERS struct below (see rt_push_layer / animation.md).
_IDX_RT_PUSH_LAYER = 40
_IDX_RT_POP_LAYER = 41
_IDX_RT_PUSH_AXIS_ALIGNED_CLIP = 45
_IDX_RT_POP_AXIS_ALIGNED_CLIP = 46
_IDX_RT_CLEAR = 47
_IDX_RT_FLUSH = 42
_IDX_RT_BEGIN_DRAW = 48
_IDX_RT_END_DRAW = 49
_IDX_RT_GET_SIZE = 53

# --- ID2D1Brush (vtable: IUnknown[0-2], GetFactory[3], SetOpacity[4],
#     SetTransform[5], GetOpacity[6], GetTransform[7]) -----------------------
# --- ID2D1SolidColorBrush adds: SetColor[8], GetColor[9] --------------------

_IDX_BRUSH_SET_OPACITY = 4
_IDX_SOLID_BRUSH_SET_COLOR = 8

# --- IDWriteFactory (vtable: IUnknown[0-2], GetSystemFontCollection[3],
#     CreateCustomFontCollection[4], RegisterFontCollectionLoader[5],
#     UnregisterFontCollectionLoader[6], CreateFontFileReference[7],
#     CreateCustomFontFileReference[8], CreateFontFace[9],
#     CreateRenderingParams[10], CreateMonitorRenderingParams[11],
#     CreateCustomRenderingParams[12], RegisterFontFileLoader[13],
#     UnregisterFontFileLoader[14], CreateTextFormat[15], ...) ----------------

_IDX_DWRITE_FACTORY_CREATE_TEXT_FORMAT = 15

# --- IDWriteFactory.CreateTextLayout[18] (same vtable as above; ... after
#     CreateTypography[16], GetGdiInterop[17]) -------------------------------

_IDX_DWRITE_FACTORY_CREATE_TEXT_LAYOUT = 18

# --- IDWriteTextFormat (vtable: IUnknown[0-2], SetTextAlignment[3],
#     SetParagraphAlignment[4], SetWordWrapping[5], ...) ----------------------

_IDX_TEXT_FORMAT_SET_WORD_WRAPPING = 5

# --- IDWriteTextLayout : IDWriteTextFormat (the format's own 25 methods,
#     indices 3-27, then layout-specific methods starting at 28: SetMaxWidth,
#     SetMaxHeight, SetFontCollection/FamilyName/Weight/Style/Stretch/Size
#     (range), SetUnderline, SetStrikethrough, SetDrawingEffect,
#     SetInlineObject, SetTypography, SetLocaleName (28-41), GetMaxWidth[42],
#     GetMaxHeight[43], the matching Get* range accessors (44-57), Draw[58],
#     GetLineMetrics[59], GetMetrics[60], ...) — verified live against a real
#     IDWriteTextLayout (see windows_backend measure_text/measure_line_height).

_IDX_TEXT_LAYOUT_SET_FONT_COLLECTION = 30
_IDX_TEXT_LAYOUT_SET_FONT_FAMILY_NAME = 31
_IDX_TEXT_LAYOUT_GET_LINE_METRICS = 59
_IDX_TEXT_LAYOUT_GET_METRICS = 60
_IDX_TEXT_LAYOUT_GET_CLUSTER_METRICS = 62
# IDWriteTextLayout1 (QueryInterface from a text layout), after IDWriteTextLayout's
# 67 slots: SetPairKerning[67], GetPairKerning[68], SetCharacterSpacing[69].
_IDX_TEXT_LAYOUT1_SET_CHARACTER_SPACING = 69


class DWRITE_TEXT_RANGE(ctypes.Structure):
    # A [startPosition, startPosition+length) span in UTF-16 code units, passed
    # BY VALUE to the SetFont*(…, DWRITE_TEXT_RANGE) range setters. 8 bytes (two
    # uint32); on the Windows x64 ABI a <=8-byte struct is passed in a single
    # integer register regardless of member type, the same as a CJK glyph range
    # would be handed to any C caller.
    _fields_ = [("startPosition", ctypes.c_uint32), ("length", ctypes.c_uint32)]


class DWRITE_TEXT_METRICS(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_float),
        ("top", ctypes.c_float),
        ("width", ctypes.c_float),
        ("widthIncludingTrailingWhitespace", ctypes.c_float),
        ("height", ctypes.c_float),
        ("layoutWidth", ctypes.c_float),
        ("layoutHeight", ctypes.c_float),
        ("maxBidiReorderingDepth", ctypes.c_uint32),
        ("lineCount", ctypes.c_uint32),
    ]


class DWRITE_LINE_METRICS(ctypes.Structure):
    # Per-line metrics from IDWriteTextLayout.GetLineMetrics. ``baseline`` is
    # the distance from the top of the line to the baseline (i.e. the ascent);
    # ``height`` is the full line height, so descent = height - baseline. The
    # length/whitespace fields describe the run and are unused here.
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("trailingWhitespaceLength", ctypes.c_uint32),
        ("newlineLength", ctypes.c_uint32),
        ("height", ctypes.c_float),
        ("baseline", ctypes.c_float),
        ("isTrailingWhitespace", ctypes.c_int32),  # BOOL
    ]


def com_release(p: ComPtr | None) -> None:
    if p:
        p.release()


# --- factory creation (plain DLL exports, not COM method calls) -------------

d2d1.D2D1CreateFactory.restype = ctypes.c_int32
d2d1.D2D1CreateFactory.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]

dwrite.DWriteCreateFactory.restype = ctypes.c_int32
dwrite.DWriteCreateFactory.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]

D2D1_FACTORY_TYPE_SINGLE_THREADED = 0
D2D1_FACTORY_TYPE_MULTI_THREADED = 1
DWRITE_FACTORY_TYPE_SHARED = 0


def create_d2d_factory(multithreaded: bool = False) -> ComPtr:
    """An ID2D1Factory1 (not the plain ID2D1Factory the IID name suggests):
    everything this backend used the classic factory for still works
    unchanged (Factory1 is a strict superset), and CreateDeviceContext's
    device chain (create_d2d_device_context, below) additionally needs the
    Factory1-only CreateDevice method on this same object.

    ``multithreaded``: the backend draws on a render thread of its own
    (_render_thread.py) while the UI thread may still create resources, so
    Direct2D serializes access to the factory and its devices itself."""
    out = ctypes.c_void_p()
    kind = D2D1_FACTORY_TYPE_MULTI_THREADED if multithreaded else D2D1_FACTORY_TYPE_SINGLE_THREADED
    hr = d2d1.D2D1CreateFactory(kind, ctypes.byref(IID_ID2D1Factory1), None, ctypes.byref(out))
    if not hresult_ok(hr):
        raise OSError(f"D2D1CreateFactory failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def create_dwrite_factory() -> ComPtr:
    out = ctypes.c_void_p()
    hr = dwrite.DWriteCreateFactory(DWRITE_FACTORY_TYPE_SHARED, ctypes.byref(IID_IDWriteFactory), ctypes.byref(out))
    if not hresult_ok(hr):
        raise OSError(f"DWriteCreateFactory failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


# --- app-bundled fonts: a custom IDWriteFontCollection built from font FILES,
# so the GUI renders a shipped font (Noto) without it being installed. Every
# index below was verified live loading and rendering the bundled Noto faces.
#
# IDWriteFactory5 (QI'd from the base factory; Windows 10 1709+) exposes the
# clean font-set path: CreateFontFileReference[7] (base IDWriteFactory; also
# validates the file) -> CreateFontSetBuilder[43] -> IDWriteFontSetBuilder1.
# AddFontFile[7] -> IDWriteFontSetBuilder.CreateFontSet[6] -> IDWriteFactory3.
# CreateFontCollectionFromFontSet[37] (inherited). The returned collection is
# passed to CreateTextFormat (its fontCollection parameter, otherwise NULL for
# the system collection), and the font's own family name resolves within it.

IID_IDWriteFactory5 = GUID.from_str("958DB99A-BE2A-4F09-AF7D-65189803D1D3")

_IDX_DWRITE_FACTORY_CREATE_FONT_FILE_REFERENCE = 7    # IDWriteFactory
_IDX_DWRITE_FACTORY3_CREATE_FONT_COLLECTION_FROM_SET = 37
_IDX_DWRITE_FACTORY5_CREATE_FONT_SET_BUILDER = 43
_IDX_DWRITE_FONT_SET_BUILDER_CREATE_FONT_SET = 6
_IDX_DWRITE_FONT_SET_BUILDER1_ADD_FONT_FILE = 7


def create_font_collection_from_files(factory: ComPtr, paths: list[str]) -> ComPtr:
    """An IDWriteFontCollection containing the fonts in ``paths`` (e.g. the
    bundled Noto faces), so CreateTextFormat can select them by family name
    without the fonts being installed. All faces go in one collection, so a
    single collection covers both bundled families (Sans + Mono) and their
    weights."""
    factory5 = com_query_interface(factory, IID_IDWriteFactory5)
    try:
        out = ctypes.c_void_p()
        hr = factory5.call(
            _IDX_DWRITE_FACTORY5_CREATE_FONT_SET_BUILDER, ctypes.c_int32,
            [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out),
        )
        if not hresult_ok(hr):
            raise OSError(f"CreateFontSetBuilder failed: 0x{hr & 0xFFFFFFFF:08x}")
        builder = ComPtr(out.value or 0)
        try:
            for path in paths:
                out = ctypes.c_void_p()
                hr = factory5.call(
                    _IDX_DWRITE_FACTORY_CREATE_FONT_FILE_REFERENCE, ctypes.c_int32,
                    [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                    path, None, ctypes.byref(out),
                )
                if not hresult_ok(hr):
                    raise OSError(f"CreateFontFileReference({path!r}) failed: 0x{hr & 0xFFFFFFFF:08x}")
                font_file = ComPtr(out.value or 0)
                hr = builder.call(_IDX_DWRITE_FONT_SET_BUILDER1_ADD_FONT_FILE, ctypes.c_int32, [ctypes.c_void_p], font_file.addr)
                font_file.release()
                if not hresult_ok(hr):
                    raise OSError(f"AddFontFile({path!r}) failed: 0x{hr & 0xFFFFFFFF:08x}")
            out = ctypes.c_void_p()
            hr = builder.call(_IDX_DWRITE_FONT_SET_BUILDER_CREATE_FONT_SET, ctypes.c_int32, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))
            if not hresult_ok(hr):
                raise OSError(f"CreateFontSet failed: 0x{hr & 0xFFFFFFFF:08x}")
            font_set = ComPtr(out.value or 0)
            try:
                out = ctypes.c_void_p()
                hr = factory5.call(
                    _IDX_DWRITE_FACTORY3_CREATE_FONT_COLLECTION_FROM_SET, ctypes.c_int32,
                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)], font_set.addr, ctypes.byref(out),
                )
                if not hresult_ok(hr):
                    raise OSError(f"CreateFontCollectionFromFontSet failed: 0x{hr & 0xFFFFFFFF:08x}")
                return ComPtr(out.value or 0)
            finally:
                font_set.release()
        finally:
            builder.release()
    finally:
        factory5.release()


def rt_begin_draw(rt: ComPtr) -> None:
    rt.call(_IDX_RT_BEGIN_DRAW, None, [])


def rt_end_draw(rt: ComPtr) -> int:
    return rt.call(_IDX_RT_END_DRAW, ctypes.c_int32, [ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64)], None, None)



def rt_flush(rt: ComPtr) -> int:
    """ID2D1RenderTarget::Flush: queue the batch's draws for the GPU and keep
    the batch open (its clips, layers and transform stay). It does not wait
    for the GPU. Returns the HRESULT."""
    return rt.call(_IDX_RT_FLUSH, ctypes.c_int32, [ctypes.c_void_p, ctypes.c_void_p], None, None)

def rt_clear(rt: ComPtr, color: D2D1_COLOR_F) -> None:
    rt.call(_IDX_RT_CLEAR, None, [ctypes.POINTER(D2D1_COLOR_F)], ctypes.byref(color))


def rt_set_antialias_mode(rt: ComPtr, mode: int) -> None:
    rt.call(_IDX_RT_SET_ANTIALIAS_MODE, None, [ctypes.c_uint32], mode)


def rt_set_text_antialias_mode(rt: ComPtr, mode: int) -> None:
    rt.call(_IDX_RT_SET_TEXT_ANTIALIAS_MODE, None, [ctypes.c_uint32], mode)


def rt_set_transform(rt: ComPtr, m: D2D1_MATRIX_3X2_F) -> None:
    rt.call(_IDX_RT_SET_TRANSFORM, None, [ctypes.POINTER(D2D1_MATRIX_3X2_F)], ctypes.byref(m))


def rt_create_solid_color_brush(rt: ComPtr, color: D2D1_COLOR_F) -> ComPtr:
    out = ctypes.c_void_p()
    hr = rt.call(
        _IDX_RT_CREATE_SOLID_BRUSH,
        ctypes.c_int32,
        [ctypes.POINTER(D2D1_COLOR_F), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
        ctypes.byref(color),
        None,
        ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"CreateSolidColorBrush failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def brush_set_color(brush: ComPtr, color: D2D1_COLOR_F) -> None:
    brush.call(_IDX_SOLID_BRUSH_SET_COLOR, None, [ctypes.POINTER(D2D1_COLOR_F)], ctypes.byref(color))


def brush_set_opacity(brush: ComPtr, opacity: float) -> None:
    brush.call(_IDX_BRUSH_SET_OPACITY, None, [ctypes.c_float], opacity)


def rt_create_gradient_stop_collection(rt: ComPtr, stops: "list[tuple[float, D2D1_COLOR_F]]") -> ComPtr:
    """A gradient stop collection from (position 0..1, color) pairs. Gamma 2.2
    and CLAMP extend mode (a position past the last stop keeps that stop's
    color) -- the vignette relies on CLAMP to darken beyond the ellipse edge."""
    arr = (D2D1_GRADIENT_STOP * len(stops))(*[D2D1_GRADIENT_STOP(p, c) for p, c in stops])
    out = ctypes.c_void_p()
    hr = rt.call(
        _IDX_RT_CREATE_GRADIENT_STOP_COLLECTION, ctypes.c_int32,
        [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
        ctypes.cast(arr, ctypes.c_void_p), len(stops),
        D2D1_GAMMA_2_2, D2D1_EXTEND_MODE_CLAMP, ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"CreateGradientStopCollection failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def rt_create_linear_gradient_brush(rt: ComPtr, p0: D2D1_POINT_2F, p1: D2D1_POINT_2F, stops: ComPtr) -> ComPtr:
    props = D2D1_LINEAR_GRADIENT_BRUSH_PROPERTIES(p0, p1)
    out = ctypes.c_void_p()
    hr = rt.call(
        _IDX_RT_CREATE_LINEAR_GRADIENT_BRUSH, ctypes.c_int32,
        [ctypes.POINTER(D2D1_LINEAR_GRADIENT_BRUSH_PROPERTIES), ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
        ctypes.byref(props), None, stops.addr, ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"CreateLinearGradientBrush failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def rt_create_radial_gradient_brush(
    rt: ComPtr, cx: float, cy: float, rx: float, ry: float, stops: ComPtr
) -> ComPtr:
    """A radial brush centered at (cx, cy) whose gradient position 1.0 sits at
    radii (rx, ry) -- an ellipse, so the falloff fits a non-square window
    without portholing (the reason MacOSBackend draws its vignette this way)."""
    props = D2D1_RADIAL_GRADIENT_BRUSH_PROPERTIES(
        D2D1_POINT_2F(cx, cy), D2D1_POINT_2F(0.0, 0.0), rx, ry
    )
    out = ctypes.c_void_p()
    hr = rt.call(
        _IDX_RT_CREATE_RADIAL_GRADIENT_BRUSH, ctypes.c_int32,
        [ctypes.POINTER(D2D1_RADIAL_GRADIENT_BRUSH_PROPERTIES), ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
        ctypes.byref(props), None, stops.addr, ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"CreateRadialGradientBrush failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def rt_fill_rectangle(rt: ComPtr, rect: D2D1_RECT_F, brush: ComPtr) -> None:
    rt.call(_IDX_RT_FILL_RECTANGLE, None, [ctypes.POINTER(D2D1_RECT_F), ctypes.c_void_p], ctypes.byref(rect), brush.addr)


def rt_draw_rectangle(rt: ComPtr, rect: D2D1_RECT_F, brush: ComPtr, stroke_width: float = 1.0) -> None:
    rt.call(
        _IDX_RT_DRAW_RECTANGLE,
        None,
        [ctypes.POINTER(D2D1_RECT_F), ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p],
        ctypes.byref(rect),
        brush.addr,
        stroke_width,
        None,
    )


def rt_fill_rounded_rectangle(rt: ComPtr, rr: D2D1_ROUNDED_RECT, brush: ComPtr) -> None:
    rt.call(
        _IDX_RT_FILL_ROUNDED_RECTANGLE,
        None,
        [ctypes.POINTER(D2D1_ROUNDED_RECT), ctypes.c_void_p],
        ctypes.byref(rr),
        brush.addr,
    )


def rt_draw_rounded_rectangle(rt: ComPtr, rr: D2D1_ROUNDED_RECT, brush: ComPtr, stroke_width: float = 1.0) -> None:
    rt.call(
        _IDX_RT_DRAW_ROUNDED_RECTANGLE,
        None,
        [ctypes.POINTER(D2D1_ROUNDED_RECT), ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p],
        ctypes.byref(rr),
        brush.addr,
        stroke_width,
        None,
    )


def rt_draw_line(rt: ComPtr, p0: D2D1_POINT_2F, p1: D2D1_POINT_2F, brush: ComPtr, stroke_width: float = 1.0) -> None:
    rt.call(
        _IDX_RT_DRAW_LINE,
        None,
        [D2D1_POINT_2F, D2D1_POINT_2F, ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p],
        p0,
        p1,
        brush.addr,
        stroke_width,
        None,
    )


def rt_draw_text(
    rt: ComPtr,
    text: str,
    text_format: ComPtr,
    rect: D2D1_RECT_F,
    brush: ComPtr,
    options: int = D2D1_DRAW_TEXT_OPTIONS_NONE,
) -> None:
    buf = ctypes.create_unicode_buffer(text)
    # DrawText's stringLength is a UTF-16 *code-unit* count, not a Python
    # character count: an astral codepoint (any emoji above U+FFFF, e.g.
    # U+1F3F7) is one Python str character but encodes as a 2-unit surrogate
    # pair in the WCHAR buffer ctypes just built. len(text) undercounts by
    # one per such character, which silently drops the *last* UTF-16 unit of
    # the buffer — invisible when it lands in trailing padding, but it cuts
    # off the final real character of an unpadded string (e.g. a selected
    # list row's icon-prefixed label losing its last letter).
    length = utf16_units(text)
    rt.call(
        _IDX_RT_DRAW_TEXT,
        None,
        [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(D2D1_RECT_F),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
        ],
        buf,
        length,
        text_format.addr,
        ctypes.byref(rect),
        brush.addr,
        options,
        DWRITE_MEASURING_MODE_NATURAL,
    )


def rt_push_axis_aligned_clip(rt: ComPtr, rect: D2D1_RECT_F,
                              mode: int = D2D1_ANTIALIAS_MODE_PER_PRIMITIVE) -> None:
    rt.call(
        _IDX_RT_PUSH_AXIS_ALIGNED_CLIP,
        None,
        [ctypes.POINTER(D2D1_RECT_F), ctypes.c_uint32],
        ctypes.byref(rect),
        mode,
    )


def rt_pop_axis_aligned_clip(rt: ComPtr) -> None:
    rt.call(_IDX_RT_POP_AXIS_ALIGNED_CLIP, None, [])


def rt_push_layer(rt: ComPtr, params: D2D1_LAYER_PARAMETERS, layer: "ComPtr | None" = None) -> None:
    """Begin an offscreen-compositing layer: subsequent draws render into an
    implicit offscreen surface which PopLayer composites back at
    params.opacity — the Direct2D analog of CGContextBeginTransparencyLayer +
    CGContextSetAlpha. In D2D 1.1 a NULL layer lets the device context manage
    the layer resource (no CreateLayer needed)."""
    rt.call(
        _IDX_RT_PUSH_LAYER,
        None,
        [ctypes.POINTER(D2D1_LAYER_PARAMETERS), ctypes.c_void_p],
        ctypes.byref(params),
        (layer.addr if layer is not None else None),
    )


def rt_pop_layer(rt: ComPtr) -> None:
    rt.call(_IDX_RT_POP_LAYER, None, [])


def dwrite_create_text_format(
    factory: ComPtr, family: str, weight: int, style: int, size: float, stretch: int = 5,
    collection: "ComPtr | None" = None,
) -> ComPtr:
    # ``collection`` (an IDWriteFontCollection from create_font_collection_from_
    # files) resolves ``family`` from a bundled font; None uses the system
    # collection.
    out = ctypes.c_void_p()
    locale = ctypes.create_unicode_buffer("en-us")
    hr = factory.call(
        _IDX_DWRITE_FACTORY_CREATE_TEXT_FORMAT,
        ctypes.c_int32,
        [
            ctypes.c_wchar_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_float,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_void_p),
        ],
        family,
        collection.addr if collection is not None else None,
        weight,
        style,
        stretch,
        size,
        locale,
        ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"CreateTextFormat({family!r}) failed: 0x{hr & 0xFFFFFFFF:08x}")
    fmt = ComPtr(out.value or 0)
    fmt.call(_IDX_TEXT_FORMAT_SET_WORD_WRAPPING, ctypes.c_int32, [ctypes.c_uint32], DWRITE_WORD_WRAPPING_NO_WRAP)
    return fmt


def dwrite_create_text_layout(
    factory: ComPtr, text: str, text_format: ComPtr, max_width: float = 1_000_000.0, max_height: float = 1_000_000.0
) -> ComPtr:
    buf = ctypes.create_unicode_buffer(text)
    length = utf16_units(text)  # UTF-16 code units, not Python chars (see rt_draw_text)
    out = ctypes.c_void_p()
    hr = factory.call(
        _IDX_DWRITE_FACTORY_CREATE_TEXT_LAYOUT,
        ctypes.c_int32,
        [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_float,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_void_p),
        ],
        buf,
        length,
        text_format.addr,
        max_width,
        max_height,
        ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"CreateTextLayout failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def text_layout_set_font_family(layout: ComPtr, family: str, start: int, length: int) -> None:
    """IDWriteTextLayout::SetFontFamilyName[31] over ``[start, start+length)``
    (UTF-16 code units). Overriding the family on a range makes DirectWrite shape
    that range in the named face during Draw/GetMetrics — the single-pass font
    fallback that DrawText (one family per call) cannot do. ``DWRITE_TEXT_RANGE``
    is passed BY VALUE (see the struct)."""
    hr = layout.call(
        _IDX_TEXT_LAYOUT_SET_FONT_FAMILY_NAME, ctypes.c_int32,
        [ctypes.c_wchar_p, DWRITE_TEXT_RANGE],
        family, DWRITE_TEXT_RANGE(start, length),
    )
    if not hresult_ok(hr):
        raise OSError(f"SetFontFamilyName({family!r}) failed: 0x{hr & 0xFFFFFFFF:08x}")


def text_layout_set_font_collection(layout: ComPtr, collection: ComPtr, start: int, length: int) -> None:
    """IDWriteTextLayout::SetFontCollection[30] over ``[start, start+length)``
    (UTF-16 code units), so the range's overridden family name (see
    text_layout_set_font_family) resolves from the bundled custom collection
    rather than the system one. ``DWRITE_TEXT_RANGE`` passed BY VALUE."""
    hr = layout.call(
        _IDX_TEXT_LAYOUT_SET_FONT_COLLECTION, ctypes.c_int32,
        [ctypes.c_void_p, DWRITE_TEXT_RANGE],
        collection.addr, DWRITE_TEXT_RANGE(start, length),
    )
    if not hresult_ok(hr):
        raise OSError(f"SetFontCollection failed: 0x{hr & 0xFFFFFFFF:08x}")


def rt_draw_text_layout(rt: ComPtr, x: float, y: float, layout: ComPtr, brush: ComPtr, options: int = D2D1_DRAW_TEXT_OPTIONS_NONE) -> None:
    """ID2D1RenderTarget::DrawTextLayout[28]: draw a pre-shaped IDWriteTextLayout
    at ``(x, y)``. ``D2D1_POINT_2F`` is passed BY VALUE (2 floats / 8 bytes). On
    Windows x64 an <=8-byte aggregate is passed in one integer register by size,
    not by member type, so this marshals exactly like the ``D2D1_SIZE_U`` (two
    uint32, 8 bytes) that ``rt_create_bitmap_from_pixels`` already passes by value
    here — verified live. Unlike a per-range DrawText, the whole run — including
    CJK ranges overridden onto the bundled face — is shaped and baseline-aligned
    by DirectWrite in this single call."""
    rt.call(
        _IDX_RT_DRAW_TEXT_LAYOUT, None,
        [D2D1_POINT_2F, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32],
        D2D1_POINT_2F(x, y), layout.addr, brush.addr, options,
    )


class DWRITE_CLUSTER_METRICS(ctypes.Structure):
    # width, then a UINT16 length and a UINT16 of flag bits: 8 bytes.
    _fields_ = [("width", ctypes.c_float), ("length", ctypes.c_uint16),
                ("flags", ctypes.c_uint16)]


IID_IDWriteTextLayout1 = GUID.from_str("9064d822-80a7-465c-a986-df65f78b8feb")


def text_layout_set_character_spacing(layout: ComPtr, leading: float, trailing: float,
                                      start: int, length: int) -> None:
    """IDWriteTextLayout1::SetCharacterSpacing[69] over ``[start, start+length)``:
    space added before and after every character of the range — DirectWrite's
    NSKernAttributeName. Takes the IDWriteTextLayout1 a QueryInterface of the
    layout hands back. ``DWRITE_TEXT_RANGE`` passed BY VALUE."""
    hr = layout.call(
        _IDX_TEXT_LAYOUT1_SET_CHARACTER_SPACING, ctypes.c_int32,
        [ctypes.c_float, ctypes.c_float, ctypes.c_float, DWRITE_TEXT_RANGE],
        leading, trailing, 0.0, DWRITE_TEXT_RANGE(start, length),
    )
    if not hresult_ok(hr):
        raise OSError(f"SetCharacterSpacing failed: 0x{hr & 0xFFFFFFFF:08x}")


def text_layout_cluster_widths(layout: ComPtr, max_clusters: int) -> "list[float] | None":
    """The advance of each cluster of a single-line layout, in order —
    IDWriteTextLayout::GetClusterMetrics[62] — or None if there are more than
    ``max_clusters`` (a glyph sequence shaped into more clusters than the caller
    counted is not one it can place)."""
    metrics = (DWRITE_CLUSTER_METRICS * max(1, max_clusters))()
    actual = ctypes.c_uint32()
    hr = layout.call(
        _IDX_TEXT_LAYOUT_GET_CLUSTER_METRICS, ctypes.c_int32,
        [ctypes.POINTER(DWRITE_CLUSTER_METRICS), ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)],
        metrics, max(1, max_clusters), ctypes.byref(actual),
    )
    if not hresult_ok(hr):
        return None
    return [metrics[i].width for i in range(actual.value)]


def text_layout_get_metrics(layout: ComPtr) -> DWRITE_TEXT_METRICS:
    metrics = DWRITE_TEXT_METRICS()
    hr = layout.call(_IDX_TEXT_LAYOUT_GET_METRICS, ctypes.c_int32, [ctypes.POINTER(DWRITE_TEXT_METRICS)], ctypes.byref(metrics))
    if not hresult_ok(hr):
        raise OSError(f"GetMetrics failed: 0x{hr & 0xFFFFFFFF:08x}")
    return metrics


_E_NOT_SUFFICIENT_BUFFER = 0x8007007A


def text_layout_get_line_metrics(layout: ComPtr) -> DWRITE_LINE_METRICS:
    """First line's metrics. Almost always the only line, but NO_WRAP stops
    DirectWrite wrapping, not breaking: a line break in the text still starts
    another line. GetLineMetrics fills up to ``maxCount`` entries and reports
    how many lines exist via ``actualCount``, failing with
    E_NOT_SUFFICIENT_BUFFER when they do not fit, so ask for one and, if there
    are more, again for that many."""

    def read(count: int) -> tuple[int, Any, int]:
        metrics = (DWRITE_LINE_METRICS * count)()
        actual = ctypes.c_uint32()
        hr = layout.call(
            _IDX_TEXT_LAYOUT_GET_LINE_METRICS,
            ctypes.c_int32,
            [ctypes.POINTER(DWRITE_LINE_METRICS), ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)],
            metrics,
            count,
            ctypes.byref(actual),
        )
        return hr, metrics, actual.value

    hr, metrics, actual = read(1)
    if hr & 0xFFFFFFFF == _E_NOT_SUFFICIENT_BUFFER:
        hr, metrics, _ = read(actual)
    if not hresult_ok(hr):
        raise OSError(f"GetLineMetrics failed: 0x{hr & 0xFFFFFFFF:08x}")
    return metrics[0]


def font_line_metrics_dwrite(factory: ComPtr, text_format: ComPtr) -> tuple[float, float]:
    """(ascent, descent) in pixels for ``text_format``'s font, from a probe
    layout's first line: ``baseline`` is the ascent (top→baseline), ``height -
    baseline`` the descent. Works for any font (mono, UI, custom) since it
    reads the laid-out line, not a font-collection lookup."""
    layout = dwrite_create_text_layout(factory, "Mg", text_format)
    try:
        lm = text_layout_get_line_metrics(layout)
        return lm.baseline, lm.height - lm.baseline
    finally:
        layout.release()


def measure_text_dwrite(factory: ComPtr, text: str, text_format: ComPtr) -> tuple[float, float]:
    """Width/height of ``text`` (pixels) exactly as DirectWrite itself would
    lay it out — unlike GDI, which can disagree with DirectWrite's rendering
    by a wide margin for the same font/text (verified: ~40% off for a
    proportional UI font), invisibly widening a text background fill past the
    glyphs it's meant to sit behind. Always one line (the caller's text_format
    has NO_WRAP set), so widthIncludingTrailingWhitespace is the right width
    for layout purposes (trailing spaces still occupy their advance)."""
    layout = dwrite_create_text_layout(factory, text or " ", text_format)
    try:
        metrics = text_layout_get_metrics(layout)
        width = metrics.widthIncludingTrailingWhitespace if text else 0.0
        return width, metrics.height
    finally:
        layout.release()


# --- WIC (Windows Imaging Component) — image decode for draw_image ---------
#
# Unlike D2D1/DWrite, WIC's factory is a real COM class (CoCreateInstance, not
# a plain DLL export), so this needs CoInitializeEx once per thread first.
# Pipeline: CreateDecoderFromFilename -> GetFrame(0) -> CreateFormatConverter
# (-> Initialize to 32bppPBGRA, the format CreateBitmapFromWicBitmap expects
# for a premultiplied-alpha D2D bitmap) -> ID2D1RenderTarget.CreateBitmapFrom
# WicBitmap. Every index/GUID below is verified live against a real decoded
# PNG (see the backend's image cache for how failures are handled — WIC
# operations are wrapped to return None rather than raise, since a missing or
# corrupt image file should fall back like macOS's NSImage init failure, not
# crash the app).

COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
GENERIC_READ = 0x80000000
WIC_DECODE_METADATA_CACHE_ON_DEMAND = 0
WIC_BITMAP_DITHER_TYPE_NONE = 0
WIC_BITMAP_PALETTE_TYPE_CUSTOM = 0
DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_FORMAT_A8_UNORM = 65
D2D1_ALPHA_MODE_PREMULTIPLIED = 1
D2D1_ALPHA_MODE_STRAIGHT = 2
D2D1_BITMAP_INTERPOLATION_MODE_LINEAR = 1

CLSID_WICImagingFactory = GUID.from_str("CACAF262-9370-4615-A13B-9F5539DA4C0A")
IID_IWICImagingFactory = GUID.from_str("EC5EC8A9-C395-4314-9C77-54D7A935FF70")
GUID_WICPixelFormat32bppPBGRA = GUID.from_str("6fddc324-4e03-4bfe-b185-3d77768dc90f")

ole32.CoInitializeEx.restype = ctypes.c_int32
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
ole32.CoCreateInstance.restype = ctypes.c_int32
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
]

# IWICImagingFactory (vtable: IUnknown[0-2], CreateDecoderFromFilename[3],
#     CreateDecoderFromStream[4], CreateDecoderFromFileHandle[5],
#     CreateComponentInfo[6], CreateDecoder[7], CreateEncoder[8],
#     CreatePalette[9], CreateFormatConverter[10], CreateBitmapScaler[11],
#     CreateBitmapClipper[12], CreateBitmapFlipRotator[13], CreateStream[14],
#     CreateColorContext[15], CreateColorTransformer[16], CreateBitmap[17],
#     CreateBitmapFromSource[18], CreateBitmapFromSourceRect[19],
#     CreateBitmapFromMemory[20], CreateBitmapFromHBITMAP[21],
#     CreateBitmapFromHICON[22], CreateComponentEnumerator[23]).
# All three verified live (Windows 11 26200). The enumerator was checked by
# walking it with IWICComponentInfo::GetFriendlyName[10] alongside
# GetFileExtensions[17] and reading the pairs: fourteen decoders, each name
# agreeing with its own extensions, which a wrong index could not produce —
# it would splice in some other method's return value.
_IDX_WIC_FACTORY_CREATE_DECODER_FROM_FILENAME = 3
_IDX_WIC_FACTORY_CREATE_FORMAT_CONVERTER = 10
_IDX_WIC_FACTORY_CREATE_COMPONENT_ENUMERATOR = 23
# The two below serve only the EXIF-orientation path (_wic_upright), which a
# file without an orientation tag never enters; verified live with
# tests/test_image_orientation.py (all eight orientations, JPEG and TIFF).
_IDX_WIC_FACTORY_CREATE_BITMAP_FLIP_ROTATOR = 13
_IDX_WIC_FACTORY_CREATE_BITMAP_FROM_SOURCE = 18
# CreateBitmapScaler[11], between CreateFormatConverter[10] and
# CreateBitmapClipper[12] in wincodec.h. Serves wic_decode_pixels, which
# decodes a picture at the size it is shown (xefm#732).
_IDX_WIC_FACTORY_CREATE_BITMAP_SCALER = 11

# IEnumUnknown (vtable: IUnknown[0-2], Next[3], Skip[4], Reset[5], Clone[6]).
_IDX_ENUM_UNKNOWN_NEXT = 3

# IWICBitmapCodecInfo : IWICComponentInfo (vtable: IUnknown[0-2],
#     GetComponentType[3], GetCLSID[4], GetSigningStatus[5], GetAuthor[6],
#     GetVendorGUID[7], GetVersion[8], GetSpecVersion[9], GetFriendlyName[10],
#     GetContainerFormat[11], GetPixelFormats[12], GetColorManagementVersion[13],
#     GetDeviceManufacturer[14], GetDeviceModels[15], GetMimeTypes[16],
#     GetFileExtensions[17]) — 17 verified live, 10 alongside it as the check.
_IDX_WIC_CODEC_INFO_GET_FILE_EXTENSIONS = 17

#: What CreateComponentEnumerator is asked for: decoders only, default options.
WIC_COMPONENT_TYPE_DECODER = 0x1
WIC_COMPONENT_ENUMERATE_DEFAULT = 0x0

IID_IWICBitmapDecoderInfo = GUID.from_str("D8CD007F-D08F-4191-9BFC-236EA7F0E4B5")

# IWICBitmapDecoder (vtable: IUnknown[0-2], QueryCapability[3], Initialize[4],
#     GetContainerFormat[5], GetDecoderInfo[6], CopyPalette[7],
#     GetMetadataQueryReader[8], GetPreview[9], GetColorContexts[10],
#     GetThumbnail[11], GetFrameCount[12], GetFrame[13]) — verified live.
_IDX_WIC_DECODER_GET_FRAME = 13

# IWICBitmapSource (vtable: IUnknown[0-2], GetSize[3], GetPixelFormat[4],
#     GetResolution[5], CopyPalette[6], CopyPixels[7]); IWICFormatConverter :
#     IWICBitmapSource adds Initialize[8], CanConvert[9] — both verified live.
_IDX_WIC_BITMAP_SOURCE_GET_SIZE = 3
_IDX_WIC_BITMAP_SOURCE_COPY_PIXELS = 7
_IDX_WIC_FORMAT_CONVERTER_INITIALIZE = 8

# IWICBitmapFrameDecode : IWICBitmapSource adds GetMetadataQueryReader[8],
#     GetColorContexts[9], GetThumbnail[10]; IWICMetadataQueryReader (vtable:
#     IUnknown[0-2], GetContainerFormat[3], GetLocation[4],
#     GetMetadataByName[5], GetEnumerator[6]); IWICBitmapFlipRotator :
#     IWICBitmapSource adds Initialize[8]. From wincodec.h; verified live like
#     the two factory indices above.
_IDX_WIC_FRAME_GET_METADATA_QUERY_READER = 8
_IDX_WIC_QUERY_READER_GET_METADATA_BY_NAME = 5
_IDX_WIC_FLIP_ROTATOR_INITIALIZE = 8
# IWICBitmapScaler : IWICBitmapSource adds Initialize[8](source, width,
#     height, WICBitmapInterpolationMode).
_IDX_WIC_SCALER_INITIALIZE = 8

#: WICBitmapInterpolationMode.WICBitmapInterpolationModeFant: an area average,
#: the mode WIC recommends for shrinking a photo, and present on every Windows.
WIC_INTERPOLATION_FANT = 3

#: WICBitmapCreateCacheOption.WICBitmapCacheOnLoad: decode the whole picture
#: into memory once. A flip-rotator turning a quarter pulls its source column
#: by column, which a JPEG frame answers by decoding again and again.
WIC_BITMAP_CACHE_ON_LOAD = 2

#: WICBitmapTransformOptions. The rotations are clockwise.
WIC_TRANSFORM_ROTATE_90 = 0x1
WIC_TRANSFORM_ROTATE_180 = 0x2
WIC_TRANSFORM_ROTATE_270 = 0x3
WIC_TRANSFORM_FLIP_HORIZONTAL = 0x8
WIC_TRANSFORM_FLIP_VERTICAL = 0x10

#: The flip-rotator passes that turn a picture with EXIF orientation N upright
#: (the same turns as Pillow's ``ImageOps.exif_transpose``). The transposed
#: two are a rotation *then* a mirror, as two passes: WIC does not document the
#: order it applies a combined rotate-and-flip option in, and the two orders
#: give mirror-image answers.
_WIC_UPRIGHT_PASSES = {
    2: (WIC_TRANSFORM_FLIP_HORIZONTAL,),
    3: (WIC_TRANSFORM_ROTATE_180,),
    4: (WIC_TRANSFORM_FLIP_VERTICAL,),
    5: (WIC_TRANSFORM_ROTATE_90, WIC_TRANSFORM_FLIP_HORIZONTAL),
    6: (WIC_TRANSFORM_ROTATE_90,),
    7: (WIC_TRANSFORM_ROTATE_270, WIC_TRANSFORM_FLIP_HORIZONTAL),
    8: (WIC_TRANSFORM_ROTATE_270,),
}

#: Where the orientation tag is asked for: the photo-metadata policy first,
#: which WIC maps onto every container it knows (HEIF included), then the raw
#: JPEG and TIFF paths for a codec that does not implement the policy.
_WIC_ORIENTATION_QUERIES = (
    "System.Photo.Orientation",
    "/app1/ifd/{ushort=274}",
    "/ifd/{ushort=274}",
)

VT_UI2 = 18


class PROPVARIANT(ctypes.Structure):
    """Only as much of PROPVARIANT as an unsigned-short answer needs: the type
    tag, and the union read as raw bytes (sized for the 64-bit layout, the
    larger of the two)."""

    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("reserved1", ctypes.c_ushort),
        ("reserved2", ctypes.c_ushort),
        ("reserved3", ctypes.c_ushort),
        ("value", ctypes.c_ubyte * 16),
    ]


ole32.PropVariantClear.restype = ctypes.c_int32
ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]

# ID2D1RenderTarget.CreateBitmap[4] (raw pixel data), DrawBitmap[26] — same
# vtable already used throughout this module (CreateSolidColorBrush[8],
# DrawText[27], etc.); both verified live with a real decoded image. NOT
# CreateBitmapFromWicBitmap[5]: see rt_create_bitmap_from_pixels for why this
# backend reads pixels itself instead of handing D2D the WIC source directly.
_IDX_RT_CREATE_BITMAP = 4
_IDX_RT_DRAW_BITMAP = 26

#: COM apartment state is **per thread**, not per process, so the "have we done
#: this yet" flag has to be too. It was a plain global while every COM call in
#: the toolkit happened on the one UI thread, which made the distinction
#: invisible; borrowing WIC as a general-purpose decoder
#: (:mod:`puikit._platform_image`) broke that assumption, because an application
#: may well ask what formats exist from a worker. A global flag then lets the
#: first thread initialize and every later thread skip it, leaving those threads
#: in no apartment at all — which is not an error anything reports, just calls
#: that fail or misbehave later.
_com_state = threading.local()


def _ensure_com_initialized() -> None:
    if not getattr(_com_state, "ready", False):
        ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        _com_state.ready = True


def create_wic_factory() -> ComPtr:
    _ensure_com_initialized()
    out = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(CLSID_WICImagingFactory), None, CLSCTX_INPROC_SERVER, ctypes.byref(IID_IWICImagingFactory), ctypes.byref(out)
    )
    if not hresult_ok(hr):
        raise OSError(f"CoCreateInstance(WICImagingFactory) failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def wic_load_bitmap_source(factory: ComPtr, path: str) -> ComPtr | None:
    """A 32bpp BGRA IWICBitmapSource — straight alpha, not premultiplied
    despite the "PBGRA" target format name (verified via CopyPixels that the
    converter does not actually scale color channels by alpha; see
    rt_create_bitmap_from_pixels for where the real premultiplication
    happens) — wrapping the decoded frame for ``path``, or None if the file
    can't be decoded (missing, corrupt, unsupported format). Mirrors
    MacOSBackend's NSImage init returning nil, so a bad path degrades to "no
    image drawn" rather than an exception.

    Turned upright by the frame's EXIF orientation, as ``NSImage`` turns it on
    macOS: a path source looks the same on every backend (see _wic_upright)."""
    buf = ctypes.create_unicode_buffer(path)
    decoder_out = ctypes.c_void_p()
    hr = factory.call(
        _IDX_WIC_FACTORY_CREATE_DECODER_FROM_FILENAME,
        ctypes.c_int32,
        [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
        buf,
        None,
        GENERIC_READ,
        WIC_DECODE_METADATA_CACHE_ON_DEMAND,
        ctypes.byref(decoder_out),
    )
    if not hresult_ok(hr) or not decoder_out.value:
        return None
    decoder = ComPtr(decoder_out.value)
    try:
        frame_out = ctypes.c_void_p()
        hr = decoder.call(
            _IDX_WIC_DECODER_GET_FRAME, ctypes.c_int32, [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)], 0, ctypes.byref(frame_out)
        )
        if not hresult_ok(hr) or not frame_out.value:
            return None
        frame = ComPtr(frame_out.value)
        try:
            conv_out = ctypes.c_void_p()
            hr = factory.call(
                _IDX_WIC_FACTORY_CREATE_FORMAT_CONVERTER, ctypes.c_int32, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(conv_out)
            )
            if not hresult_ok(hr) or not conv_out.value:
                return None
            converter = ComPtr(conv_out.value)
            hr = converter.call(
                _IDX_WIC_FORMAT_CONVERTER_INITIALIZE,
                ctypes.c_int32,
                [
                    ctypes.c_void_p,
                    ctypes.POINTER(GUID),
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.c_double,
                    ctypes.c_uint32,
                ],
                frame.addr,
                ctypes.byref(GUID_WICPixelFormat32bppPBGRA),
                WIC_BITMAP_DITHER_TYPE_NONE,
                None,
                0.0,
                WIC_BITMAP_PALETTE_TYPE_CUSTOM,
            )
            if not hresult_ok(hr):
                converter.release()
                return None
            return _wic_upright(factory, converter, _wic_frame_orientation(frame))
        finally:
            frame.release()
    finally:
        decoder.release()


def wic_image_size(factory: ComPtr, path: str) -> tuple[int, int] | None:
    """The pixel size of ``path``'s first frame as it is drawn — upright, so
    swapped for an EXIF quarter turn, in step with
    :func:`wic_load_bitmap_source` — or ``None`` when WIC cannot read the file.

    Stops at the frame rather than going on to the format converter
    :func:`wic_load_bitmap_source` builds: the size is metadata, and asking for
    it should not cost a conversion of pixels nobody has asked to see. What it
    *does* answer, and the reason it exists, is whether WIC can read the file at
    all — which on Windows is a question about the codecs installed, not about
    the format."""
    buf = ctypes.create_unicode_buffer(path)
    decoder_out = ctypes.c_void_p()
    hr = factory.call(
        _IDX_WIC_FACTORY_CREATE_DECODER_FROM_FILENAME,
        ctypes.c_int32,
        [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
        buf,
        None,
        GENERIC_READ,
        WIC_DECODE_METADATA_CACHE_ON_DEMAND,
        ctypes.byref(decoder_out),
    )
    if not hresult_ok(hr) or not decoder_out.value:
        return None
    decoder = ComPtr(decoder_out.value)
    try:
        frame_out = ctypes.c_void_p()
        hr = decoder.call(
            _IDX_WIC_DECODER_GET_FRAME, ctypes.c_int32,
            [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)], 0, ctypes.byref(frame_out)
        )
        if not hresult_ok(hr) or not frame_out.value:
            return None
        frame = ComPtr(frame_out.value)
        try:
            return upright_size(*wic_bitmap_size(frame), _wic_frame_orientation(frame))
        finally:
            frame.release()
    finally:
        decoder.release()


def _wic_frame_orientation(frame: ComPtr) -> int:
    """The frame's EXIF orientation (1-8), or 1 when it has none or the
    metadata cannot be read — a picture with no readable tag is drawn as
    stored, which is what it was before anything here asked."""
    reader_out = ctypes.c_void_p()
    hr = frame.call(
        _IDX_WIC_FRAME_GET_METADATA_QUERY_READER, ctypes.c_int32,
        [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(reader_out))
    if not hresult_ok(hr) or not reader_out.value:
        return 1
    reader = ComPtr(reader_out.value)
    try:
        for query in _WIC_ORIENTATION_QUERIES:
            value = PROPVARIANT()
            hr = reader.call(
                _IDX_WIC_QUERY_READER_GET_METADATA_BY_NAME, ctypes.c_int32,
                [ctypes.c_wchar_p, ctypes.POINTER(PROPVARIANT)], query, ctypes.byref(value))
            if not hresult_ok(hr):
                continue
            try:
                if value.vt == VT_UI2:
                    return int.from_bytes(bytes(value.value[:2]), "little")
            finally:
                ole32.PropVariantClear(ctypes.byref(value))
        return 1
    finally:
        reader.release()


def _wic_upright(factory: ComPtr, source: ComPtr, orientation: int) -> ComPtr:
    """``source`` turned upright for ``orientation``. Takes over the caller's
    reference to ``source`` and hands back one to the result — which is
    ``source`` itself when there is nothing to turn.

    The picture is first cached whole (``WIC_BITMAP_CACHE_ON_LOAD``), then run
    through one flip-rotator per pass in :data:`_WIC_UPRIGHT_PASSES`. A step
    that fails stops there and returns what has been built so far: a picture
    drawn as stored is better than none."""
    passes = _WIC_UPRIGHT_PASSES.get(orientation)
    if not passes:
        return source
    cached_out = ctypes.c_void_p()
    hr = factory.call(
        _IDX_WIC_FACTORY_CREATE_BITMAP_FROM_SOURCE, ctypes.c_int32,
        [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
        source.addr, WIC_BITMAP_CACHE_ON_LOAD, ctypes.byref(cached_out))
    if not hresult_ok(hr) or not cached_out.value:
        return source
    source.release()
    current = ComPtr(cached_out.value)
    for option in passes:
        rotator_out = ctypes.c_void_p()
        hr = factory.call(
            _IDX_WIC_FACTORY_CREATE_BITMAP_FLIP_ROTATOR, ctypes.c_int32,
            [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(rotator_out))
        if not hresult_ok(hr) or not rotator_out.value:
            return current
        rotator = ComPtr(rotator_out.value)
        hr = rotator.call(
            _IDX_WIC_FLIP_ROTATOR_INITIALIZE, ctypes.c_int32,
            [ctypes.c_void_p, ctypes.c_uint32], current.addr, option)
        if not hresult_ok(hr):
            rotator.release()
            return current
        current.release()  # the rotator holds its own reference to its source
        current = rotator
    return current


_wic_thread = threading.local()


def wic_thread_factory() -> ComPtr:
    """A WIC factory for the calling thread, created on its first use there.

    Per thread because a COM apartment is (see :data:`_com_state`): the image
    decode worker (xefm#732) must not use the UI thread's factory."""
    factory = getattr(_wic_thread, "factory", None)
    if factory is None:
        factory = _wic_thread.factory = create_wic_factory()
    return factory


def wic_decode_pixels(factory: ComPtr, path: str, side: Any = 0):
    """Decode ``path`` upright with its long side at most ``side`` pixels (0:
    full size), as premultiplied BGRA ready for :func:`rt_create_bitmap_from_premultiplied`.

    ``(data, width, height, full_width, full_height)``: the pixels and their
    size, then the upright size of the whole picture. ``None`` when WIC cannot
    read the file. ``side`` may be a function of the full upright size instead,
    for a caller that needs the aspect to know the size. Needs no render
    target, so it runs on the decode worker (xefm#732); everything slow - the
    file read, the decode, the scale, the premultiply - happens here.

    The scaler sits right on the frame, so a JPEG decoder that can scale while
    it decodes (``IWICBitmapSourceTransform``) does, and the orientation pass
    after it turns the small picture rather than the large one."""
    buf = ctypes.create_unicode_buffer(path)
    decoder_out = ctypes.c_void_p()
    hr = factory.call(
        _IDX_WIC_FACTORY_CREATE_DECODER_FROM_FILENAME,
        ctypes.c_int32,
        [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
        buf, None, GENERIC_READ, WIC_DECODE_METADATA_CACHE_ON_DEMAND, ctypes.byref(decoder_out),
    )
    if not hresult_ok(hr) or not decoder_out.value:
        return None
    decoder = ComPtr(decoder_out.value)
    frame = scaler = None
    try:
        frame_out = ctypes.c_void_p()
        hr = decoder.call(
            _IDX_WIC_DECODER_GET_FRAME, ctypes.c_int32,
            [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)], 0, ctypes.byref(frame_out))
        if not hresult_ok(hr) or not frame_out.value:
            return None
        frame = ComPtr(frame_out.value)
        stored_w, stored_h = wic_bitmap_size(frame)
        if stored_w <= 0 or stored_h <= 0:
            return None
        orientation = _wic_frame_orientation(frame)
        full_w, full_h = upright_size(stored_w, stored_h, orientation)
        full_side = max(full_w, full_h)
        if callable(side):
            side = side(full_w, full_h)
        want = full_side if not side or side <= 0 else max(1, min(int(side), full_side))
        source = frame
        if want < full_side:
            # The long side is the same in either orientation, so the stored
            # picture is scaled by the same factor the upright one needs.
            k = want / full_side
            scaler_out = ctypes.c_void_p()
            hr = factory.call(
                _IDX_WIC_FACTORY_CREATE_BITMAP_SCALER, ctypes.c_int32,
                [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(scaler_out))
            if hresult_ok(hr) and scaler_out.value:
                scaler = ComPtr(scaler_out.value)
                hr = scaler.call(
                    _IDX_WIC_SCALER_INITIALIZE, ctypes.c_int32,
                    [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32],
                    frame.addr, max(1, round(stored_w * k)), max(1, round(stored_h * k)),
                    WIC_INTERPOLATION_FANT)
                if hresult_ok(hr):
                    source = scaler
        conv_out = ctypes.c_void_p()
        hr = factory.call(
            _IDX_WIC_FACTORY_CREATE_FORMAT_CONVERTER, ctypes.c_int32,
            [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(conv_out))
        if not hresult_ok(hr) or not conv_out.value:
            return None
        converter = ComPtr(conv_out.value)
        hr = converter.call(
            _IDX_WIC_FORMAT_CONVERTER_INITIALIZE, ctypes.c_int32,
            [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_uint32, ctypes.c_void_p,
             ctypes.c_double, ctypes.c_uint32],
            source.addr, ctypes.byref(GUID_WICPixelFormat32bppPBGRA),
            WIC_BITMAP_DITHER_TYPE_NONE, None, 0.0, WIC_BITMAP_PALETTE_TYPE_CUSTOM)
        if not hresult_ok(hr):
            converter.release()
            return None
        upright = _wic_upright(factory, converter, orientation)
        try:
            width, height = wic_bitmap_size(upright)
            data = _premultiply_bgra(wic_copy_pixels_bgra(upright, width, height))
        finally:
            upright.release()
        return data, width, height, full_w, full_h
    finally:
        if scaler is not None:
            scaler.release()
        if frame is not None:
            frame.release()
        decoder.release()


def wic_decoder_extensions(factory: ComPtr) -> frozenset[str]:
    """Lowercase, dotted file extensions every **installed** WIC decoder claims.

    This is the one honest answer to "can this machine show a HEIC?". WIC's
    codec set is not fixed: HEIF, AVIF and camera RAW arrive as Microsoft Store
    extensions the user may or may not have, and a list written down here would
    promise formats that produce nothing on half the machines that read it.
    Enumerating the registered decoders asks the machine instead.

    Fails soft — an empty set — because it is an optimization hint, not a
    prerequisite: a caller that gets nothing decodes its own pictures, which
    works everywhere and is merely slower.

    Measured on Windows 11 26200 with the HEIF, HEVC, Raw, WebP and AV1
    extensions installed: fourteen decoders, 65 extensions. The enumeration ends
    on ``S_FALSE`` with ``fetched == 0``, which is what the loop above stops on.
    """
    enum_out = ctypes.c_void_p()
    hr = factory.call(
        _IDX_WIC_FACTORY_CREATE_COMPONENT_ENUMERATOR,
        ctypes.c_int32,
        [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
        WIC_COMPONENT_TYPE_DECODER,
        WIC_COMPONENT_ENUMERATE_DEFAULT,
        ctypes.byref(enum_out),
    )
    if not hresult_ok(hr) or not enum_out.value:
        return frozenset()
    enumerator = ComPtr(enum_out.value)
    found: set[str] = set()
    try:
        while True:
            item_out = ctypes.c_void_p()
            fetched = ctypes.c_uint32(0)
            hr = enumerator.call(
                _IDX_ENUM_UNKNOWN_NEXT,
                ctypes.c_int32,
                [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32)],
                1,
                ctypes.byref(item_out),
                ctypes.byref(fetched),
            )
            if not hresult_ok(hr) or fetched.value == 0 or not item_out.value:
                break
            item = ComPtr(item_out.value)
            try:
                # Defined further down, with the D3D interop helpers; it raises
                # rather than returning None, and one decoder that will not
                # answer is no reason to abandon the rest of the list.
                info = com_query_interface(item, IID_IWICBitmapDecoderInfo)
            except OSError:
                continue
            finally:
                item.release()
            if not info:
                continue
            try:
                # Lowercased because the codecs disagree with each other about
                # case: most answer ".png", ".bmp", but Microsoft's Raw Image
                # Decoder and JPEG XL Decoder answer ".CR2", ".NEF", ".JXL".
                # Verified on Windows 11 26200. Drop the .lower() and those two
                # decoders' formats — every camera RAW, and JPEG XL — silently
                # stop matching the suffixes a caller asks about.
                for ext in _wic_codec_extensions(info).split(","):
                    ext = ext.strip().lower()
                    if ext.startswith(".") and len(ext) > 1:
                        found.add(ext)
            finally:
                info.release()
    finally:
        enumerator.release()
    return frozenset(found)


def _wic_codec_extensions(info: ComPtr) -> str:
    """``IWICBitmapCodecInfo::GetFileExtensions`` as a string — the usual COM
    two-call dance: ask with a zero-length buffer for the length it wants, then
    ask again with one that size."""
    needed = ctypes.c_uint32(0)
    hr = info.call(
        _IDX_WIC_CODEC_INFO_GET_FILE_EXTENSIONS,
        ctypes.c_int32,
        [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)],
        0,
        None,
        ctypes.byref(needed),
    )
    if not hresult_ok(hr) or needed.value == 0:
        return ""
    buf = ctypes.create_unicode_buffer(needed.value)
    hr = info.call(
        _IDX_WIC_CODEC_INFO_GET_FILE_EXTENSIONS,
        ctypes.c_int32,
        [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)],
        needed.value,
        buf,
        ctypes.byref(needed),
    )
    return buf.value if hresult_ok(hr) else ""


def wic_bitmap_size(source: ComPtr) -> tuple[int, int]:
    w = ctypes.c_uint32()
    h = ctypes.c_uint32()
    source.call(
        _IDX_WIC_BITMAP_SOURCE_GET_SIZE,
        ctypes.c_int32,
        [ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)],
        ctypes.byref(w),
        ctypes.byref(h),
    )
    return (w.value, h.value)


def wic_copy_pixels_bgra(source: ComPtr, width: int, height: int) -> bytes:
    """Raw, tightly-packed 32bpp BGRA pixels (straight alpha, as the format
    converter actually produces them — see _premultiply_bgra)."""
    stride = width * 4
    buf = ctypes.create_string_buffer(stride * height)
    source.call(
        _IDX_WIC_BITMAP_SOURCE_COPY_PIXELS,
        ctypes.c_int32,
        [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p],
        None,
        stride,
        stride * height,
        buf,
    )
    return buf.raw


def _premultiply_bgra(raw: bytes) -> bytes:
    """Scale each pixel's B/G/R by its own alpha/255 (vectorized: measured
    ~12-14x faster than a pure-Python byte loop, e.g. ~62ms vs. ~780ms for a
    1920x1080 image) — required because neither WIC's format converter nor
    ID2D1RenderTarget will do it: converting to "32bppPBGRA" was verified
    (via CopyPixels) to leave color channels unscaled at low alpha, and
    ID2D1RenderTarget.CreateBitmap (and CreateBitmapFromWicBitmap) both
    *reject* D2D1_ALPHA_MODE_STRAIGHT outright (0x88982f80) on this basic
    (non-DeviceContext) render target — D2D1_ALPHA_MODE_PREMULTIPLIED is the
    only mode it accepts for a created bitmap, so the data has to actually
    be premultiplied before CreateBitmap sees it. A one-time, per-image-path
    cost regardless — the resulting ID2D1Bitmap is cached."""
    pixels = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 4)
    bgr = pixels[:, :3].astype(np.uint16)
    alpha = pixels[:, 3].astype(np.uint16)
    out = pixels.copy()
    out[:, :3] = (bgr * alpha[:, None]) // 255
    return out.tobytes()


class D2D1_BITMAP_PROPERTIES(ctypes.Structure):
    _fields_ = [("pixelFormat", D2D1_PIXEL_FORMAT), ("dpiX", ctypes.c_float), ("dpiY", ctypes.c_float)]


def rgba_to_bgra(raw: bytes) -> bytes:
    """Swap the R and B channels of a tightly-packed 32bpp buffer.

    A :class:`~puikit.image.RasterImage` carries RGBA because that is the order
    every decoder hands over — Pillow's ``tobytes()`` needs no conversion at all
    — and D2D wants BGRA. Vectorized for the same reason _premultiply_bgra is:
    a per-byte Python loop over a 1920x1080 image is an order of magnitude
    slower than the array shuffle, and this runs once per image."""
    pixels = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 4)
    out = pixels.copy()
    out[:, 0] = pixels[:, 2]
    out[:, 2] = pixels[:, 0]
    return out.tobytes()


def rt_create_bitmap_from_raster(rt: ComPtr, raster: Any) -> ComPtr | None:
    """An ID2D1Bitmap over a :class:`~puikit.image.RasterImage`'s pixels — the
    same "hand D2D a premultiplied BGRA buffer" path the WIC route ends in,
    entered with a buffer that never went through a decoder here.

    Two conversions, both unavoidable and both once per image: RGBA to BGRA
    because that is the channel order D2D's format takes, and straight alpha to
    premultiplied because this render target rejects anything else (see
    :func:`_premultiply_bgra`)."""
    premultiplied = _premultiply_bgra(rgba_to_bgra(bytes(raster.data)))
    return _rt_create_bitmap(rt, premultiplied, raster.width, raster.height)


def rt_create_bitmap_from_pixels(rt: ComPtr, source: ComPtr, width: int, height: int) -> ComPtr | None:
    """An ID2D1Bitmap built from ``source``'s pixels, premultiplied by hand
    (see _premultiply_bgra) — not CreateBitmapFromWicBitmap, which would have
    D2D pull straight-alpha pixels from the WIC source directly; this render
    target only accepts premultiplied bitmap data."""
    raw = wic_copy_pixels_bgra(source, width, height)
    return _rt_create_bitmap(rt, _premultiply_bgra(raw), width, height)


def rt_create_bitmap_from_premultiplied(rt: ComPtr, premultiplied: bytes,
                                        width: int, height: int) -> ComPtr | None:
    """An ID2D1Bitmap over pixels :func:`wic_decode_pixels` already decoded
    and premultiplied on another thread: only the copy into the bitmap is left
    for the UI thread."""
    return _rt_create_bitmap(rt, premultiplied, width, height)


def _rt_create_bitmap(rt: ComPtr, premultiplied: bytes, width: int, height: int) -> ComPtr | None:
    """CreateBitmap over a ready premultiplied-BGRA buffer. The tail the
    bitmap builders share; only where the bytes came from differs."""
    buf = ctypes.create_string_buffer(premultiplied, len(premultiplied))
    props = D2D1_BITMAP_PROPERTIES(D2D1_PIXEL_FORMAT(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_PREMULTIPLIED), 96.0, 96.0)
    size = D2D1_SIZE_U(width, height)
    out = ctypes.c_void_p()
    hr = rt.call(
        _IDX_RT_CREATE_BITMAP,
        ctypes.c_int32,
        [D2D1_SIZE_U, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(D2D1_BITMAP_PROPERTIES), ctypes.POINTER(ctypes.c_void_p)],
        size,
        buf,
        width * 4,
        ctypes.byref(props),
        ctypes.byref(out),
    )
    if not hresult_ok(hr) or not out.value:
        return None
    return ComPtr(out.value)


_IDX_RT_FILL_OPACITY_MASK = 25


def rt_fill_opacity_mask(rt: ComPtr, mask: ComPtr, brush: ComPtr, dest_rect: "D2D1_RECT_F",
                         source_rect: "D2D1_RECT_F") -> None:
    """ID2D1RenderTarget::FillOpacityMask[25]: paint ``brush`` through the
    alpha of ``mask``'s ``source_rect`` into ``dest_rect``. Direct2D requires
    the aliased antialias mode while it is called."""
    rt.call(
        _IDX_RT_FILL_OPACITY_MASK, None,
        [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
         ctypes.POINTER(D2D1_RECT_F), ctypes.POINTER(D2D1_RECT_F)],
        mask.addr, brush.addr, 0, ctypes.byref(dest_rect), ctypes.byref(source_rect),
    )


def rt_draw_bitmap(
    rt: ComPtr,
    bitmap: ComPtr,
    dest_rect: D2D1_RECT_F,
    opacity: float = 1.0,
    source_rect: D2D1_RECT_F | None = None,
) -> None:
    rt.call(
        _IDX_RT_DRAW_BITMAP,
        None,
        [
            ctypes.c_void_p,
            ctypes.POINTER(D2D1_RECT_F),
            ctypes.c_float,
            ctypes.c_uint32,
            ctypes.POINTER(D2D1_RECT_F),
        ],
        bitmap.addr,
        ctypes.byref(dest_rect),
        opacity,
        D2D1_BITMAP_INTERPOLATION_MODE_LINEAR,
        ctypes.byref(source_rect) if source_rect is not None else None,
    )


# --- D3D11 + DXGI + Direct2D 1.1 device context ------------------------------
#
# A plain ID2D1HwndRenderTarget (above) has no blur/effects support -- that
# only exists on ID2D1DeviceContext (Direct2D 1.1+), which has to be built by
# wrapping a D3D11 device instead of attaching directly to an HWND. This
# section builds that chain (D3D11 device -> DXGI swap chain -> ID2D1Device ->
# ID2D1DeviceContext bound to the swap chain's back buffer) so a real drop
# shadow can be rendered via ID2D1Effect (see effect_* below and
# WindowsBackend._render_shadow). ID2D1DeviceContext is a strict superset of
# ID2D1RenderTarget's vtable (same slots 0-56, new methods appended from 57
# on), so every rt_* call above keeps working unchanged once the render
# target holds a device context pointer instead of an HwndRenderTarget one.
#
# Every vtable index below was verified live (create the whole chain against
# a real window, draw a blurred shape, resize, present) before being relied
# on here -- see the throwaway verification script this was developed
# against; a wrong index in raw vtable-index COM calling is a crash, not a
# wrong-answer, so these aren't taken on faith from header order alone.

d3d11 = ctypes.WinDLL("d3d11")
dxgi = ctypes.WinDLL("dxgi")

IID_ID3D11Device = GUID.from_str("db6f6ddb-ac77-4e88-8253-819df9bbf140")
IID_IDXGIDevice = GUID.from_str("54ec77fa-1377-44e6-8c32-88fd5f44c84c")
IID_IDXGIFactory2 = GUID.from_str("50c83a1c-e072-4c48-87b0-3630fa36a6d0")
IID_IDXGISurface = GUID.from_str("cafcb56c-6ac3-4889-bf47-9e23bbd260ec")
IID_ID2D1Factory1 = GUID.from_str("bb12d362-daee-4b9a-aa1d-14ba401cfa1f")
# The purpose-built CLSID_D2D1Shadow effect (color+blur folded into one) was
# tried first but its real CLSID could not be confirmed live (CreateEffect
# returned "not found" for the commonly-cited GUID); CLSID_D2D1GaussianBlur
# is confirmed working, so the shadow's color/alpha is baked into the caster
# shape's own brush before blurring instead of into an effect property.
CLSID_D2D1GaussianBlur = GUID.from_str("1feb6d69-2fe6-4ac9-8c58-1d7f93e7a6a5")
# CRT post-effect color stages (WindowsBackend._render composite pass). Both
# CLSIDs confirmed live via CreateEffect on this backend's device context.
# ColorMatrix realizes tint (luminance->hue) and glow (brightness/contrast);
# Opacity attenuates the blurred bloom before it's added back.
CLSID_D2D1ColorMatrix = GUID.from_str("921F03D6-641C-47DF-852D-B4BB6153AE11")
CLSID_D2D1Opacity = GUID.from_str("811d79a4-de28-4454-8094-c64685f8bd4c")
# The post effect's colour, as macOS's Core Image filters compute it (xefm#1034:
# WindowsBackend._build_crt_chain). GUIDs from mingw-w64's d2d1effects.h.
CLSID_D2D1Blend = GUID.from_str("81c5b77b-13f8-4cdd-ad20-c890547ac65d")
CLSID_D2D1Flood = GUID.from_str("61c23c20-ae69-4d8e-94cf-50078df638f2")
CLSID_D2D1AlphaMask = GUID.from_str("c80ecff0-3fd5-4f05-8328-c5d1724b4f0a")
CLSID_D2D1TableTransfer = GUID.from_str("5bf818c3-5e43-48cb-b631-868396d6a1d4")

D3D_DRIVER_TYPE_HARDWARE = 1
D3D_DRIVER_TYPE_WARP = 5
D3D11_SDK_VERSION = 7
D3D11_CREATE_DEVICE_SINGLETHREADED = 0x1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20  # required for D2D interop

DXGI_FORMAT_UNKNOWN = 0
DXGI_USAGE_RENDER_TARGET_OUTPUT = 0x20
DXGI_SCALING_NONE = 1
DXGI_SWAP_EFFECT_FLIP_DISCARD = 4
DXGI_ALPHA_MODE_IGNORE = 3

D2D1_BITMAP_OPTIONS_TARGET = 1
D2D1_BITMAP_OPTIONS_CANNOT_DRAW = 2
D2D1_DEVICE_CONTEXT_OPTIONS_NONE = 0
D2D1_INTERPOLATION_MODE_LINEAR = 1
D2D1_COMPOSITE_MODE_SOURCE_OVER = 0
D2D1_COMPOSITE_MODE_PLUS = 9  # additive: dst + src, for the bloom halo lift (enum value 9, NOT 3=DESTINATION_IN)
D2D1_PROPERTY_TYPE_FLOAT = 5
D2D1_PROPERTY_TYPE_MATRIX_5X4 = 17
D2D1_GAUSSIANBLUR_PROP_STANDARD_DEVIATION = 0  # verified live: property[0] name == "StandardDeviation"
D2D1_COLORMATRIX_PROP_COLOR_MATRIX = 0
D2D1_OPACITY_PROP_OPACITY = 0
D2D1_PROPERTY_TYPE_BOOL = 2
D2D1_PROPERTY_TYPE_UINT32 = 3
D2D1_PROPERTY_TYPE_VECTOR4 = 8
D2D1_PROPERTY_TYPE_ENUM = 11
D2D1_COLORMATRIX_PROP_ALPHA_MODE = 1
D2D1_COLORMATRIX_PROP_CLAMP_OUTPUT = 2
D2D1_COLORMATRIX_ALPHA_MODE_PREMULTIPLIED = 1
D2D1_COLORMATRIX_ALPHA_MODE_STRAIGHT = 2
D2D1_BLEND_PROP_MODE = 0
D2D1_BLEND_MODE_LIGHTEN = 3
D2D1_BLEND_MODE_OVERLAY = 11
D2D1_FLOOD_PROP_COLOR = 0
D2D1_PROPERTY_TYPE_BLOB = 9
D2D1_TABLETRANSFER_PROP_RED_TABLE = 0
D2D1_TABLETRANSFER_PROP_GREEN_TABLE = 2
D2D1_TABLETRANSFER_PROP_BLUE_TABLE = 4
D2D1_TABLETRANSFER_PROP_CLAMP_OUTPUT = 8
# A system property every effect has: the precision of its intermediate buffers.
D2D1_PROPERTY_PRECISION = 0x80000007
D2D1_BUFFER_PRECISION_16BPC_FLOAT = 4
# CreateGradientStopCollection args (see rt_create_gradient_stop_collection).
D2D1_GAMMA_2_2 = 0
D2D1_EXTEND_MODE_CLAMP = 0

d3d11.D3D11CreateDevice.restype = ctypes.c_int32
d3d11.D3D11CreateDevice.argtypes = [
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
    ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_void_p,
]

dxgi.CreateDXGIFactory2.restype = ctypes.c_int32
dxgi.CreateDXGIFactory2.argtypes = [ctypes.c_uint32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]


class DXGI_SAMPLE_DESC(ctypes.Structure):
    _fields_ = [("Count", ctypes.c_uint32), ("Quality", ctypes.c_uint32)]


class DXGI_SWAP_CHAIN_DESC1(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint32),
        ("Height", ctypes.c_uint32),
        ("Format", ctypes.c_uint32),
        ("Stereo", wintypes.BOOL),
        ("SampleDesc", DXGI_SAMPLE_DESC),
        ("BufferUsage", ctypes.c_uint32),
        ("BufferCount", ctypes.c_uint32),
        ("Scaling", ctypes.c_uint32),
        ("SwapEffect", ctypes.c_uint32),
        ("AlphaMode", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
    ]


class D2D1_BITMAP_PROPERTIES1(ctypes.Structure):
    _fields_ = [
        ("pixelFormat", D2D1_PIXEL_FORMAT),
        ("dpiX", ctypes.c_float),
        ("dpiY", ctypes.c_float),
        ("bitmapOptions", ctypes.c_uint32),
        ("colorContext", ctypes.c_void_p),
    ]


# --- IUnknown::QueryInterface[0] (needed once: ID3D11Device -> IDXGIDevice,
#     since that's the one interface here not handed back directly by a
#     factory Create* call) ----------------------------------------------

_IDX_UNKNOWN_QUERY_INTERFACE = 0


def com_query_interface(ptr: ComPtr, iid: GUID) -> ComPtr:
    out = ctypes.c_void_p()
    hr = ptr.call(
        _IDX_UNKNOWN_QUERY_INTERFACE, ctypes.c_int32,
        [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(iid), ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"QueryInterface failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def create_d3d11_device(multithreaded: bool = False) -> ComPtr:
    """A hardware ID3D11Device with BGRA support (required for D2D interop),
    falling back to the WARP software rasterizer if no real adapter is
    available -- D3D11CreateDevice can fail to find one in some
    virtualized/RDP environments (this project already special-cases VM
    rendering behavior elsewhere, see swapchain_present below). Single-
    threaded unless ``multithreaded``: without a render thread this backend
    only ever renders from one thread; with one (_render_thread.py), the UI
    thread still resizes the swap chain and builds resources on it."""
    flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT
    if not multithreaded:
        flags |= D3D11_CREATE_DEVICE_SINGLETHREADED

    def _try(driver_type: int) -> tuple[int, ctypes.c_void_p]:
        dev = ctypes.c_void_p()
        hr = d3d11.D3D11CreateDevice(
            None, driver_type, None, flags, None, 0, D3D11_SDK_VERSION, ctypes.byref(dev), None, None
        )
        return hr, dev

    hr, dev = _try(D3D_DRIVER_TYPE_HARDWARE)
    if not hresult_ok(hr):
        hr, dev = _try(D3D_DRIVER_TYPE_WARP)
    if not hresult_ok(hr):
        raise OSError(f"D3D11CreateDevice failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(dev.value or 0)


# --- ID2D1Factory1 : ID2D1Factory adds (after ID2D1Factory's own 0-16):
#     CreateDevice[17], ... -----------------------------------------------

_IDX_FACTORY1_CREATE_DEVICE = 17

# --- ID2D1Device (vtable: IUnknown[0-2], ID2D1Resource.GetFactory[3],
#     CreateDeviceContext[4], ...) -----------------------------------------

_IDX_DEVICE_CREATE_DEVICE_CONTEXT = 4


def create_d2d_device_context(factory1: ComPtr, d3d_device: ComPtr) -> tuple[ComPtr, ComPtr]:
    """(d2d_device, device_context), wrapping ``d3d_device`` through the
    already-created ID2D1Factory1 ``factory1`` (see create_d2d_factory,
    which now requests the Factory1 IID for this)."""
    dxgi_device = com_query_interface(d3d_device, IID_IDXGIDevice)
    try:
        out = ctypes.c_void_p()
        hr = factory1.call(
            _IDX_FACTORY1_CREATE_DEVICE, ctypes.c_int32,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)], dxgi_device.addr, ctypes.byref(out),
        )
        if not hresult_ok(hr):
            raise OSError(f"ID2D1Factory1.CreateDevice failed: 0x{hr & 0xFFFFFFFF:08x}")
        d2d_device = ComPtr(out.value or 0)
        out = ctypes.c_void_p()
        hr = d2d_device.call(
            _IDX_DEVICE_CREATE_DEVICE_CONTEXT, ctypes.c_int32,
            [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)], D2D1_DEVICE_CONTEXT_OPTIONS_NONE, ctypes.byref(out),
        )
        if not hresult_ok(hr):
            raise OSError(f"ID2D1Device.CreateDeviceContext failed: 0x{hr & 0xFFFFFFFF:08x}")
        return d2d_device, ComPtr(out.value or 0)
    finally:
        dxgi_device.release()


def d2d_device_create_context(d2d_device: ComPtr) -> ComPtr:
    """Another ID2D1DeviceContext on ``d2d_device``: it shares the device's
    resources (bitmaps, brushes, effects) with the first, and keeps a batch of
    its own, so it can draw into a bitmap while the other is mid-batch."""
    out = ctypes.c_void_p()
    hr = d2d_device.call(
        _IDX_DEVICE_CREATE_DEVICE_CONTEXT, ctypes.c_int32,
        [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)], D2D1_DEVICE_CONTEXT_OPTIONS_NONE, ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"ID2D1Device.CreateDeviceContext failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


# --- IDXGIFactory2 (adds, after IDXGIObject[0-6]/IDXGIFactory[7-11]/
#     IDXGIFactory1[12-13]): ... CreateSwapChainForHwnd[15], ... -----------
# --- IDXGISwapChain1 (adds, after IDXGIObject[0-6]/IDXGIDeviceSubObject.
#     GetDevice[7]/IDXGISwapChain's own[8-17]): ... Present[8] and
#     GetBuffer[9] are inherited from IDXGISwapChain itself, ResizeBuffers[13]
#     likewise -- IDXGISwapChain1 only *adds* GetDesc1[18] on) -------------

_IDX_FACTORY2_CREATE_SWAPCHAIN_FOR_HWND = 15
_IDX_SWAPCHAIN_PRESENT = 8
_IDX_SWAPCHAIN_GET_BUFFER = 9
_IDX_SWAPCHAIN_RESIZE_BUFFERS = 13

# --- ID2D1DeviceContext adds (after ID2D1RenderTarget's 0-56):
#     ... CreateBitmapFromDxgiSurface[62], CreateEffect[63], ...
#     CreateCommandList[67], ... SetTarget[74], ... DrawImage[83], ... ------

_IDX_DC_CREATE_BITMAP_FROM_DXGI_SURFACE = 62
_IDX_DC_CREATE_EFFECT = 63
_IDX_DC_CREATE_COMMAND_LIST = 67
_IDX_DC_SET_TARGET = 74
_IDX_DC_DRAW_IMAGE = 83

# --- ID2D1CommandList (vtable: IUnknown[0-2], GetFactory[3], Stream[4],
#     Close[5]) --------------------------------------------------------------

_IDX_COMMAND_LIST_CLOSE = 5

# --- ID2D1Properties (vtable: IUnknown[0-2], GetPropertyCount[3],
#     GetPropertyName[4], ..., SetValue[9], ...); ID2D1Effect : ID2D1Properties
#     adds SetInput[14], ..., GetOutput[18] -- both confirmed live: SetValue
#     against property[0] ("StandardDeviation"), GetOutput returns void (not
#     HRESULT), unlike every other Create/Get* call in this module. -----------

_IDX_EFFECT_SET_VALUE = 9
_IDX_EFFECT_SET_INPUT = 14
_IDX_EFFECT_GET_OUTPUT = 18


def create_swapchain_for_hwnd(d3d_device: ComPtr, hwnd: int, width: int, height: int) -> ComPtr:
    out = ctypes.c_void_p()
    hr = dxgi.CreateDXGIFactory2(0, ctypes.byref(IID_IDXGIFactory2), ctypes.byref(out))
    if not hresult_ok(hr):
        raise OSError(f"CreateDXGIFactory2 failed: 0x{hr & 0xFFFFFFFF:08x}")
    factory = ComPtr(out.value or 0)
    try:
        desc = DXGI_SWAP_CHAIN_DESC1(
            max(width, 1), max(height, 1), DXGI_FORMAT_B8G8R8A8_UNORM, False, DXGI_SAMPLE_DESC(1, 0),
            DXGI_USAGE_RENDER_TARGET_OUTPUT, 2, DXGI_SCALING_NONE,
            DXGI_SWAP_EFFECT_FLIP_DISCARD, DXGI_ALPHA_MODE_IGNORE, 0,
        )
        out = ctypes.c_void_p()
        hr = factory.call(
            _IDX_FACTORY2_CREATE_SWAPCHAIN_FOR_HWND, ctypes.c_int32,
            [
                ctypes.c_void_p, HWND, ctypes.POINTER(DXGI_SWAP_CHAIN_DESC1),
                ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            ],
            d3d_device.addr, hwnd, ctypes.byref(desc), None, None, ctypes.byref(out),
        )
        if not hresult_ok(hr):
            raise OSError(f"CreateSwapChainForHwnd failed: 0x{hr & 0xFFFFFFFF:08x}")
        return ComPtr(out.value or 0)
    finally:
        factory.release()


def dc_set_target(dc: ComPtr, image: ComPtr | None) -> None:
    dc.call(_IDX_DC_SET_TARGET, None, [ctypes.c_void_p], image.addr if image is not None else None)


def swapchain_bind_target(dc: ComPtr, swap_chain: ComPtr, width: int, height: int) -> ComPtr:
    """Fetch the swap chain's back buffer, wrap it as an ID2D1Bitmap1, and
    SetTarget the device context at it. Returns the bitmap: the caller must
    release it (and unbind via dc_set_target(dc, None)) before ever calling
    ResizeBuffers -- a live back-buffer reference makes that fail (see
    swapchain_resize)."""
    out = ctypes.c_void_p()
    hr = swap_chain.call(
        _IDX_SWAPCHAIN_GET_BUFFER, ctypes.c_int32,
        [ctypes.c_uint32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
        0, ctypes.byref(IID_IDXGISurface), ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"IDXGISwapChain1.GetBuffer failed: 0x{hr & 0xFFFFFFFF:08x}")
    surface = ComPtr(out.value or 0)
    try:
        props = D2D1_BITMAP_PROPERTIES1(
            D2D1_PIXEL_FORMAT(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_PREMULTIPLIED),
            96.0, 96.0, D2D1_BITMAP_OPTIONS_TARGET | D2D1_BITMAP_OPTIONS_CANNOT_DRAW, None,
        )
        out = ctypes.c_void_p()
        hr = dc.call(
            _IDX_DC_CREATE_BITMAP_FROM_DXGI_SURFACE, ctypes.c_int32,
            [ctypes.c_void_p, ctypes.POINTER(D2D1_BITMAP_PROPERTIES1), ctypes.POINTER(ctypes.c_void_p)],
            surface.addr, ctypes.byref(props), ctypes.byref(out),
        )
        if not hresult_ok(hr):
            raise OSError(f"CreateBitmapFromDxgiSurface failed: 0x{hr & 0xFFFFFFFF:08x}")
        bitmap = ComPtr(out.value or 0)
    finally:
        surface.release()
    dc_set_target(dc, bitmap)
    return bitmap


D2D1_ALPHA_MODE_IGNORE = 3


def dc_wrap_texture_as_bitmap(dc: ComPtr, texture_addr: int,
                              premultiplied: bool = False) -> ComPtr | None:
    """Wrap a D3D11 texture (given by its COM pointer address) as a *source*
    ID2D1Bitmap the device context can DrawBitmap, via its IDXGISurface. Used to
    composite the D3D shader background (rendered into that texture on the same
    device this context wraps) as the frame's backdrop. The texture stays owned by
    the caller; the returned bitmap must be released after the draw. Returns None
    if the surface cannot be wrapped."""
    tex = ComPtr(texture_addr)
    try:
        surface = com_query_interface(tex, IID_IDXGISurface)
    except OSError:
        return None
    try:
        # A plain (non-target) source bitmap; a background writes opaque pixels,
        # so ALPHA_MODE_IGNORE composites it straight without a premultiply. A
        # foreground's are premultiplied colour over transparent: its alpha is
        # what it covers.
        props = D2D1_BITMAP_PROPERTIES1(
            D2D1_PIXEL_FORMAT(DXGI_FORMAT_B8G8R8A8_UNORM,
                              D2D1_ALPHA_MODE_PREMULTIPLIED if premultiplied else D2D1_ALPHA_MODE_IGNORE),
            96.0, 96.0, 0, None,
        )
        out = ctypes.c_void_p()
        hr = dc.call(
            _IDX_DC_CREATE_BITMAP_FROM_DXGI_SURFACE, ctypes.c_int32,
            [ctypes.c_void_p, ctypes.POINTER(D2D1_BITMAP_PROPERTIES1), ctypes.POINTER(ctypes.c_void_p)],
            surface.addr, ctypes.byref(props), ctypes.byref(out),
        )
    finally:
        surface.release()
    if not hresult_ok(hr) or not out.value:
        return None
    return ComPtr(out.value)


def swapchain_resize(dc: ComPtr, swap_chain: ComPtr, target_bitmap: ComPtr, width: int, height: int) -> ComPtr:
    dc_set_target(dc, None)
    target_bitmap.release()
    hr = swap_chain.call(
        _IDX_SWAPCHAIN_RESIZE_BUFFERS, ctypes.c_int32,
        [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32],
        0, max(width, 1), max(height, 1), DXGI_FORMAT_UNKNOWN, 0,
    )
    if not hresult_ok(hr):
        raise OSError(f"IDXGISwapChain1.ResizeBuffers failed: 0x{hr & 0xFFFFFFFF:08x}")
    return swapchain_bind_target(dc, swap_chain, width, height)


def swapchain_present(swap_chain: ComPtr) -> int:
    """Sync interval 0: present without waiting for the next vsync. Waiting
    (interval 1) measured ~16ms per present in a VMware guest -- likely the
    virtual display's vsync timing being slow/unreliable to signal -- vs.
    ~4ms with interval 0; no observed downside (this backend only redraws on
    demand via InvalidateRect, not continuously, so there's no tearing
    concern from racing ahead of the display)."""
    return swap_chain.call(_IDX_SWAPCHAIN_PRESENT, ctypes.c_int32, [ctypes.c_uint32, ctypes.c_uint32], 0, 0)


def dc_create_command_list(dc: ComPtr) -> ComPtr:
    out = ctypes.c_void_p()
    hr = dc.call(_IDX_DC_CREATE_COMMAND_LIST, ctypes.c_int32, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))
    if not hresult_ok(hr):
        raise OSError(f"CreateCommandList failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


_IDX_DC_CREATE_BITMAP = 57


def dc_create_target_bitmap(dc: ComPtr, width: int, height: int, alpha_only: bool = False) -> ComPtr:
    """A premultiplied BGRA bitmap the device context can draw into (and then
    draw from): an offscreen layer, kept on the GPU. ``alpha_only``: an A8
    bitmap instead, a quarter the size, for a mask (rt_fill_opacity_mask)."""
    props = D2D1_BITMAP_PROPERTIES1(
        D2D1_PIXEL_FORMAT(DXGI_FORMAT_A8_UNORM if alpha_only else DXGI_FORMAT_B8G8R8A8_UNORM,
                          D2D1_ALPHA_MODE_PREMULTIPLIED),
        96.0, 96.0, D2D1_BITMAP_OPTIONS_TARGET, None,
    )
    out = ctypes.c_void_p()
    hr = dc.call(
        _IDX_DC_CREATE_BITMAP, ctypes.c_int32,
        [D2D1_SIZE_U, ctypes.c_void_p, ctypes.c_uint32,
         ctypes.POINTER(D2D1_BITMAP_PROPERTIES1), ctypes.POINTER(ctypes.c_void_p)],
        D2D1_SIZE_U(max(1, width), max(1, height)), None, 0, ctypes.byref(props), ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"ID2D1DeviceContext.CreateBitmap failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def command_list_close(command_list: ComPtr) -> None:
    hr = command_list.call(_IDX_COMMAND_LIST_CLOSE, ctypes.c_int32, [])
    if not hresult_ok(hr):
        raise OSError(f"ID2D1CommandList.Close failed: 0x{hr & 0xFFFFFFFF:08x}")


def dc_create_effect(dc: ComPtr, clsid: GUID) -> ComPtr:
    out = ctypes.c_void_p()
    hr = dc.call(
        _IDX_DC_CREATE_EFFECT, ctypes.c_int32,
        [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(clsid), ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError(f"CreateEffect failed: 0x{hr & 0xFFFFFFFF:08x}")
    return ComPtr(out.value or 0)


def effect_set_input(effect: ComPtr, index: int, image: ComPtr) -> None:
    effect.call(
        _IDX_EFFECT_SET_INPUT, None, [ctypes.c_uint32, ctypes.c_void_p, wintypes.BOOL], index, image.addr, True
    )


def effect_set_value_float(effect: ComPtr, index: int, value: float) -> None:
    v = ctypes.c_float(value)
    hr = effect.call(
        _IDX_EFFECT_SET_VALUE, ctypes.c_int32,
        [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint8), ctypes.c_uint32],
        index, D2D1_PROPERTY_TYPE_FLOAT, ctypes.cast(ctypes.byref(v), ctypes.POINTER(ctypes.c_uint8)), 4,
    )
    if not hresult_ok(hr):
        raise OSError(f"ID2D1Effect.SetValue(float) failed: 0x{hr & 0xFFFFFFFF:08x}")


def effect_set_value_matrix_5x4(effect: ComPtr, index: int, matrix: D2D1_MATRIX_5X4_F) -> None:
    hr = effect.call(
        _IDX_EFFECT_SET_VALUE, ctypes.c_int32,
        [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint8), ctypes.c_uint32],
        index, D2D1_PROPERTY_TYPE_MATRIX_5X4,
        ctypes.cast(ctypes.byref(matrix), ctypes.POINTER(ctypes.c_uint8)), ctypes.sizeof(matrix),
    )
    if not hresult_ok(hr):
        raise OSError(f"ID2D1Effect.SetValue(matrix5x4) failed: 0x{hr & 0xFFFFFFFF:08x}")


def _effect_set_value_bytes(effect: ComPtr, index: int, kind: int, value: Any, what: str) -> None:
    hr = effect.call(
        _IDX_EFFECT_SET_VALUE, ctypes.c_int32,
        [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint8), ctypes.c_uint32],
        index, kind, ctypes.cast(ctypes.byref(value), ctypes.POINTER(ctypes.c_uint8)), ctypes.sizeof(value),
    )
    if not hresult_ok(hr):
        raise OSError(f"ID2D1Effect.SetValue({what}) failed: 0x{hr & 0xFFFFFFFF:08x}")


def effect_set_value_enum(effect: ComPtr, index: int, value: int) -> None:
    _effect_set_value_bytes(effect, index, D2D1_PROPERTY_TYPE_ENUM, ctypes.c_uint32(value), "enum")


def effect_set_value_bool(effect: ComPtr, index: int, value: bool) -> None:
    _effect_set_value_bytes(effect, index, D2D1_PROPERTY_TYPE_BOOL, wintypes.BOOL(bool(value)), "bool")


def effect_set_value_vector4(effect: ComPtr, index: int, value: tuple) -> None:
    _effect_set_value_bytes(effect, index, D2D1_PROPERTY_TYPE_VECTOR4, (ctypes.c_float * 4)(*value), "vector4")


def effect_set_value_floats(effect: ComPtr, index: int, values: Any) -> None:
    """A float-array property (a transfer effect's table)."""
    _effect_set_value_bytes(effect, index, D2D1_PROPERTY_TYPE_BLOB,
                            (ctypes.c_float * len(values))(*values), "float[]")


def effect_get_output(effect: ComPtr) -> ComPtr:
    out = ctypes.c_void_p()
    effect.call(_IDX_EFFECT_GET_OUTPUT, None, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))  # returns void
    return ComPtr(out.value or 0)


def dc_draw_image(dc: ComPtr, image: ComPtr, composite_mode: int = D2D1_COMPOSITE_MODE_SOURCE_OVER) -> None:
    dc.call(
        _IDX_DC_DRAW_IMAGE, None,
        [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32],
        image.addr, None, None, D2D1_INTERPOLATION_MODE_LINEAR, composite_mode,
    )


# --- window class / message loop --------------------------------------------


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("style", ctypes.c_uint),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", ctypes.c_void_p),
    ]


WS_OVERLAPPED = 0x00000000
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_OVERLAPPEDWINDOW = (
    WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
)
WS_VISIBLE = 0x10000000
WS_POPUP = 0x80000000

WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

CS_HREDRAW = 0x0002
CS_VREDRAW = 0x0001
CS_OWNDC = 0x0020

CW_USEDEFAULT = 0x80000000 - 0x100000000  # INT_MIN as a signed 32-bit value

SW_SHOW = 5
SW_SHOWNORMAL = 1
SW_SHOWNA = 8  # show without activating (WindowStyle.activates=False)

IDC_ARROW = 32512
IDC_IBEAM = 32513
IDC_WAIT = 32514
IDC_CROSS = 32515
IDC_SIZENWSE = 32642
IDC_SIZENESW = 32643
IDC_SIZEWE = 32644
IDC_SIZENS = 32645
IDC_SIZEALL = 32646
IDC_NO = 32648
IDC_HAND = 32649
IDC_APPSTARTING = 32650
IDC_HELP = 32651

WM_DESTROY = 0x0002
WM_SIZE = 0x0005
WM_SETFOCUS = 0x0007
WM_KILLFOCUS = 0x0008
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_ERASEBKGND = 0x0014
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_SYSCHAR = 0x0106
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEWHEEL = 0x020A
WM_MOUSELEAVE = 0x02A3
WM_SETCURSOR = 0x0020
WM_INITMENUPOPUP = 0x0117
WM_NCDESTROY = 0x0082
WM_GETMINMAXINFO = 0x0024
WM_DPICHANGED = 0x02E0
WM_APP = 0x8000

# PeekMessageW: pull the message out of the queue rather than leaving it there.
PM_NOREMOVE = 0x0000
PM_REMOVE = 0x0001

# MsgWaitForMultipleObjectsEx: wake for any queued input, and also when the
# queue already holds a message an earlier PeekMessageW marked as seen —
# without MWMO_INPUTAVAILABLE such a message would not wake the wait, so a
# peek-then-wait loop can block with work already pending.
QS_ALLINPUT = 0x04FF
MWMO_INPUTAVAILABLE = 0x0004
INFINITE = 0xFFFFFFFF

# SetWindowPos flags.
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

# SetWindowPos places, and the GetWindow relation to the window above.
HWND_TOP = 0
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
GW_HWNDPREV = 3
GWL_EXSTYLE = -20

TME_LEAVE = 0x00000002
HTCLIENT = 1

MK_CONTROL = 0x0008
MK_SHIFT = 0x0004

VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_HOME = 0x24
VK_END = 0x23
VK_PRIOR = 0x21  # Page Up
VK_NEXT = 0x22  # Page Down
VK_DELETE = 0x2E
VK_APPS = 0x5D
VK_INSERT = 0x2D
VK_RETURN = 0x0D
VK_TAB = 0x09
VK_ESCAPE = 0x1B
VK_BACK = 0x08
VK_F1 = 0x70
VK_SPACE = 0x20
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_PROCESSKEY = 0xE5  # a key the IME is taking
VK_PACKET = 0xE7      # a character injected by SendInput, not a key
VK_OEM_AUTO = 0xF3    # Japanese IME: 半角/全角, reported alternately with ENLW
VK_OEM_ENLW = 0xF4

# MapVirtualKeyEx: scan code -> virtual key, telling left and right apart.
MAPVK_VSC_TO_VK_EX = 3

# ToUnicodeEx flag (Windows 10 1607+): translate without changing the
# keyboard's state, so a dead key half-typed is not consumed by the lookup.
TOUNICODE_NO_STATE_CHANGE = 0x4


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwFlags", ctypes.c_uint),
        ("hwndTrack", HWND),
        ("dwHoverTime", ctypes.c_uint),
    ]


user32.RegisterClassExW.restype = ctypes.c_uint16
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]

user32.CreateWindowExW.restype = HWND
user32.CreateWindowExW.argtypes = [
    ctypes.c_uint32,
    ctypes.c_wchar_p,
    ctypes.c_wchar_p,
    ctypes.c_uint32,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    HWND,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
]

user32.DefWindowProcW.restype = LRESULT
user32.DefWindowProcW.argtypes = [HWND, ctypes.c_uint, WPARAM, LPARAM]

user32.GetMessageW.restype = ctypes.c_int
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), HWND, ctypes.c_uint, ctypes.c_uint]
user32.PeekMessageW.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), HWND, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostMessageW.argtypes = [HWND, ctypes.c_uint, WPARAM, LPARAM]
# Block until a message arrives OR the timeout expires — the event loop's wait,
# in place of GetMessageW, so an animation deadline can bound the sleep
# (nCount 0 / pHandles NULL waits on the message queue alone).
user32.MsgWaitForMultipleObjectsEx.restype = ctypes.c_uint32
user32.MsgWaitForMultipleObjectsEx.argtypes = [
    ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
]

user32.LoadCursorW.restype = ctypes.c_void_p
user32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
user32.SetCursor.argtypes = [ctypes.c_void_p]
user32.SetCursor.restype = ctypes.c_void_p

user32.GetClientRect.argtypes = [HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.IsIconic.argtypes = [HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindow.argtypes = [HWND, ctypes.c_uint]
user32.GetWindow.restype = HWND
user32.GetWindowLongW.argtypes = [HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long
user32.IsWindowVisible.argtypes = [HWND]
user32.IsWindowVisible.restype = wintypes.BOOL


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    ]


user32.GetWindowPlacement.argtypes = [HWND, ctypes.POINTER(WINDOWPLACEMENT)]
user32.GetWindowPlacement.restype = wintypes.BOOL
user32.ValidateRect.argtypes = [HWND, ctypes.c_void_p]
user32.InvalidateRect.argtypes = [HWND, ctypes.c_void_p, wintypes.BOOL]
user32.DestroyWindow.argtypes = [HWND]
user32.ShowWindow.argtypes = [HWND, ctypes.c_int]
user32.UpdateWindow.argtypes = [HWND]
user32.GetUpdateRect.argtypes = [HWND, ctypes.c_void_p, wintypes.BOOL]
user32.GetUpdateRect.restype = wintypes.BOOL
user32.SetWindowTextW.argtypes = [HWND, ctypes.c_wchar_p]

user32.SetTimer.restype = ctypes.c_void_p
user32.SetTimer.argtypes = [HWND, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p]
user32.KillTimer.argtypes = [HWND, ctypes.c_void_p]

user32.SetCapture.restype = HWND
user32.SetCapture.argtypes = [HWND]
user32.ReleaseCapture.argtypes = []

user32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]

user32.GetKeyState.restype = ctypes.c_short
user32.GetKeyState.argtypes = [ctypes.c_int]

user32.GetKeyboardState.restype = wintypes.BOOL
user32.GetKeyboardState.argtypes = [ctypes.POINTER(ctypes.c_ubyte)]
user32.GetKeyboardLayout.restype = ctypes.c_void_p
user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
user32.MapVirtualKeyExW.restype = ctypes.c_uint
user32.MapVirtualKeyExW.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
user32.ToUnicodeEx.restype = ctypes.c_int
user32.ToUnicodeEx.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_ubyte),
                               ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint,
                               ctypes.c_void_p]

user32.ClientToScreen.argtypes = [HWND, ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.ScreenToClient.argtypes = [HWND, ctypes.POINTER(wintypes.POINT)]

user32.SetWindowPos.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]

kernel32.GetModuleHandleW.restype = ctypes.c_void_p
kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]


def get_module_handle() -> int:
    return kernel32.GetModuleHandleW(None) or 0


_dpi_awareness_set = False


def set_process_dpi_awareness() -> None:
    """Make the process Per-Monitor-DPI-Aware (v2) so Windows renders the
    window at the display's true pixel density instead of bitmap-stretching a
    96-DPI surface. Idempotent, and a no-op if awareness was already fixed by a
    manifest (the calls then fail harmlessly). Degrades across Windows
    versions: PerMonitorV2 (Win10 1703+) -> Per-Monitor (Win8.1+) -> System."""
    global _dpi_awareness_set
    if _dpi_awareness_set:
        return
    _dpi_awareness_set = True
    fn = getattr(user32, "SetProcessDpiAwarenessContext", None)
    if fn is not None:
        fn.restype = wintypes.BOOL
        fn.argtypes = [ctypes.c_void_p]
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (HANDLE)-4.
        if fn(ctypes.c_void_p(-4)):
            return
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        if shcore.SetProcessDpiAwareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE, S_OK
            return
    except (OSError, AttributeError):
        pass
    fn2 = getattr(user32, "SetProcessDPIAware", None)
    if fn2 is not None:
        fn2()


#: DwmSetWindowAttribute's "draw this title bar dark", from Windows 10 20H1.
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20


def set_title_bar_dark(hwnd: int, dark: bool) -> None:
    """Draw the window's title bar in the dark or the light variant. A Windows
    too old for the attribute refuses it and keeps its light one."""
    fn = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
    fn.restype = ctypes.c_long
    fn.argtypes = [HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    value = wintypes.BOOL(dark)
    fn(hwnd, _DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(value), ctypes.sizeof(value))


def get_dpi_for_window(hwnd: int) -> int:
    """The window's monitor DPI (96 == 100% scaling). Falls back to 96 on
    Windows older than 10 (1607), where GetDpiForWindow is unavailable."""
    fn = getattr(user32, "GetDpiForWindow", None)
    if fn is not None:
        fn.restype = ctypes.c_uint
        fn.argtypes = [HWND]
        dpi = fn(hwnd)
        if dpi:
            return int(dpi)
    return 96


def loword(value: int) -> int:
    return value & 0xFFFF


def hiword(value: int) -> int:
    return (value >> 16) & 0xFFFF


def signed_word(value: int) -> int:
    value &= 0xFFFF
    return value - 0x10000 if value >= 0x8000 else value


# --- clipboard ----------------------------------------------------------

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

user32.OpenClipboard.argtypes = [HWND]
user32.CloseClipboard.argtypes = []
user32.EmptyClipboard.argtypes = []
user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]

kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]


def get_clipboard_text(hwnd: int) -> str:
    if not user32.OpenClipboard(hwnd):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(hwnd: int, text: str) -> None:
    if not user32.OpenClipboard(hwnd):
        return
    try:
        user32.EmptyClipboard()
        data = (text + "\0").encode("utf-16-le", "surrogatepass")
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        user32.SetClipboardData(CF_UNICODETEXT, handle)
    finally:
        user32.CloseClipboard()


# --- file clipboard: CF_HDROP + "Preferred DropEffect" ---------------------------
#
# What Explorer writes on Copy / Cut and reads on Paste: a DROPFILES header
# followed by the paths, NUL-separated and ending in a double NUL, as UTF-16;
# plus a registered "Preferred DropEffect" DWORD — DROPEFFECT_MOVE (2) for a
# Cut, DROPEFFECT_COPY (1) otherwise.

CF_HDROP = 15
DROPEFFECT_COPY = 1
DROPEFFECT_MOVE = 2


class DROPFILES(ctypes.Structure):
    _fields_ = [("pFiles", wintypes.DWORD), ("pt", wintypes.POINT),
                ("fNC", wintypes.BOOL), ("fWide", wintypes.BOOL)]


user32.RegisterClipboardFormatW.restype = ctypes.c_uint
user32.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
user32.GetClipboardSequenceNumber.argtypes = []
shell32.DragQueryFileW.restype = ctypes.c_uint
shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]

_DROP_EFFECT_FORMAT = None


def _drop_effect_format() -> int:
    global _DROP_EFFECT_FORMAT
    if _DROP_EFFECT_FORMAT is None:
        _DROP_EFFECT_FORMAT = user32.RegisterClipboardFormatW("Preferred DropEffect")
    return _DROP_EFFECT_FORMAT


def _global_bytes(data: bytes):
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        return None
    ptr = kernel32.GlobalLock(handle)
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(handle)
    return handle


def dropfiles_bytes(paths: list) -> bytes:
    """The CF_HDROP payload for ``paths``: a DROPFILES header (wide names),
    then the names NUL-separated, ending in a double NUL, as UTF-16."""
    header = DROPFILES(ctypes.sizeof(DROPFILES), wintypes.POINT(0, 0), False, True)
    names = ("\0".join(str(p) for p in paths) + "\0\0").encode("utf-16-le", "surrogatepass")
    return bytes(header) + names


def set_clipboard_files(hwnd: int, paths: list, cut: bool = False) -> bool:
    """Put ``paths`` on the clipboard the way Explorer's Copy / Cut does."""
    if not paths or not user32.OpenClipboard(hwnd):
        return False
    try:
        user32.EmptyClipboard()
        hdrop = _global_bytes(dropfiles_bytes(paths))
        if hdrop is None or not user32.SetClipboardData(CF_HDROP, hdrop):
            return False
        effect = DROPEFFECT_MOVE if cut else DROPEFFECT_COPY
        handle = _global_bytes(effect.to_bytes(4, "little"))
        if handle is not None:
            user32.SetClipboardData(_drop_effect_format(), handle)
        return True
    finally:
        user32.CloseClipboard()


def get_clipboard_files(hwnd: int):
    """``(paths, cut)`` from the clipboard's CF_HDROP, or None when it holds
    no files."""
    if not user32.OpenClipboard(hwnd):
        return None
    try:
        hdrop = user32.GetClipboardData(CF_HDROP)
        if not hdrop:
            return None
        count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
        paths = []
        for i in range(count):
            length = shell32.DragQueryFileW(hdrop, i, None, 0)
            buf = ctypes.create_unicode_buffer(length + 1)
            shell32.DragQueryFileW(hdrop, i, buf, length + 1)
            if buf.value:
                paths.append(buf.value)
        cut = False
        handle = user32.GetClipboardData(_drop_effect_format())
        if handle:
            ptr = kernel32.GlobalLock(handle)
            if ptr:
                try:
                    cut = bool(ctypes.c_uint32.from_address(ptr).value & DROPEFFECT_MOVE)
                finally:
                    kernel32.GlobalUnlock(handle)
        return (paths, cut) if paths else None
    finally:
        user32.CloseClipboard()


def clipboard_sequence() -> int:
    return int(user32.GetClipboardSequenceNumber())


# --- shell (open URL / file) -------------------------------------------------

shell32.ShellExecuteW.restype = ctypes.c_void_p
shell32.ShellExecuteW.argtypes = [
    HWND,
    ctypes.c_wchar_p,
    ctypes.c_wchar_p,
    ctypes.c_wchar_p,
    ctypes.c_wchar_p,
    ctypes.c_int,
]


def shell_open(path_or_url: str) -> bool:
    result = shell32.ShellExecuteW(None, "open", path_or_url, None, None, SW_SHOWNORMAL)
    return result is not None and ctypes.cast(result, ctypes.c_void_p).value not in (None, 0) and result > 32


# --- native menus -------------------------------------------------------

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_POPUP = 0x00000010
MF_BYCOMMAND = 0x00000000
MF_GRAYED = 0x00000001
MF_ENABLED = 0x00000000
MF_CHECKED = 0x00000008
MF_UNCHECKED = 0x00000000
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100

user32.CreateMenu.restype = ctypes.c_void_p
user32.CreateMenu.argtypes = []
user32.CreatePopupMenu.restype = ctypes.c_void_p
user32.CreatePopupMenu.argtypes = []
user32.AppendMenuW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_wchar_p]
user32.SetMenu.argtypes = [HWND, ctypes.c_void_p]
user32.DestroyMenu.argtypes = [ctypes.c_void_p]
user32.EnableMenuItem.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
user32.CheckMenuItem.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
user32.TrackPopupMenu.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    HWND,
    ctypes.c_void_p,
]
user32.GetSubMenu.restype = ctypes.c_void_p
user32.GetSubMenu.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.GetMenuItemCount.argtypes = [ctypes.c_void_p]
user32.SetForegroundWindow.argtypes = [HWND]


# --- System tray (Shell_NotifyIconW) + monitor enumeration -------------------

NIM_ADD = 0x0
NIM_MODIFY = 0x1
NIM_DELETE = 0x2
NIF_MESSAGE = 0x1
NIF_ICON = 0x2
NIF_TIP = 0x4
NIF_INFO = 0x10
NIIF_INFO = 0x1
NIN_BALLOONUSERCLICK = 0x405  # WM_USER + 5


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", ctypes.c_void_p),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", ctypes.c_void_p),
    ]


shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


class NOTIFYICONIDENTIFIER(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", HWND),
        ("uID", wintypes.UINT),
        ("guidItem", ctypes.c_byte * 16),
    ]


shell32.Shell_NotifyIconGetRect.argtypes = [
    ctypes.POINTER(NOTIFYICONIDENTIFIER), ctypes.POINTER(wintypes.RECT)]
shell32.Shell_NotifyIconGetRect.restype = ctypes.c_long  # HRESULT


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


MONITORINFOF_PRIMARY = 0x1
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p,
    ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
user32.EnumDisplayMonitors.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, MONITORENUMPROC, wintypes.LPARAM]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
user32.MonitorFromRect.restype = ctypes.c_void_p
MONITOR_DEFAULTTONULL = 0

SW_HIDE = 0
SW_MINIMIZE = 6


# --- screen marks: a layered, click-through window with per-pixel alpha ------
#
# A mark is a rectangle drawn over *other applications*, see-through wherever
# it paints nothing and click-through everywhere. On Windows that is a layered
# window: UpdateLayeredWindow hands the compositor the whole surface, alpha
# included, from a 32-bit top-down DIB section that Direct2D renders into
# through an ID2D1DCRenderTarget.
#
# Deliberately a private path rather than a window style. A layered window
# cannot present a DXGI swap chain, so per-pixel alpha here means *not* the
# surface every ordinary window draws through -- which is the reason it is a
# mark's mechanism and not a published WindowStyle flag
# (docs/window_management.md).

WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000

ULW_ALPHA = 0x00000002
LWA_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01

BI_RGB = 0
DIB_RGB_COLORS = 0


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(BITMAPINFO), ctypes.c_uint,
    ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL

user32.GetDC.argtypes = [HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.UpdateLayeredWindow.argtypes = [
    HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    ctypes.POINTER(wintypes.SIZE), wintypes.HDC,
    ctypes.POINTER(wintypes.POINT), wintypes.COLORREF,
    ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD,
]
user32.UpdateLayeredWindow.restype = wintypes.BOOL
user32.SetLayeredWindowAttributes.argtypes = [
    HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL


def create_layered_surface(width: int, height: int) -> tuple:
    """A memory DC holding a 32-bit top-down DIB section, sized in pixels.

    The one surface both halves need: Direct2D renders into it (BindDC) and
    UpdateLayeredWindow reads it. Top-down (a negative biHeight) so Direct2D's
    origin and GDI's agree, and 32bpp because the alpha channel is the point.
    Returns (hdc, hbitmap, previous_bitmap) for destroy_layered_surface."""
    hdc = gdi32.CreateCompatibleDC(None)
    if not hdc:
        raise OSError("CreateCompatibleDC failed: %d" % ctypes.get_last_error())
    info = BITMAPINFO()
    info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    info.bmiHeader.biWidth = max(1, int(width))
    info.bmiHeader.biHeight = -max(1, int(height))  # negative: top-down rows
    info.bmiHeader.biPlanes = 1
    info.bmiHeader.biBitCount = 32
    info.bmiHeader.biCompression = BI_RGB
    bits = ctypes.c_void_p()
    hbitmap = gdi32.CreateDIBSection(
        hdc, ctypes.byref(info), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
    if not hbitmap:
        err = ctypes.get_last_error()
        gdi32.DeleteDC(hdc)
        raise OSError("CreateDIBSection failed: %d" % err)
    previous = gdi32.SelectObject(hdc, hbitmap)
    return (hdc, hbitmap, previous)


def destroy_layered_surface(hdc: int, hbitmap: int, previous: int) -> None:
    """Release what create_layered_surface built."""
    if hdc:
        if previous:
            gdi32.SelectObject(hdc, previous)
        if hbitmap:
            gdi32.DeleteObject(hbitmap)
        gdi32.DeleteDC(hdc)


def update_layered_window(hwnd: int, hdc: int, x: int, y: int,
                          width: int, height: int) -> bool:
    """Put the surface on screen at (x, y): position, size and pixels in one
    call, which is how a layered window is painted -- it gets no WM_PAINT.
    ULW_ALPHA + AC_SRC_ALPHA means the DIB's own (premultiplied) alpha is the
    per-pixel opacity, so the mark is see-through wherever it drew nothing."""
    screen_dc = user32.GetDC(None)
    try:
        position = wintypes.POINT(int(x), int(y))
        size = wintypes.SIZE(int(width), int(height))
        source = wintypes.POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        return bool(user32.UpdateLayeredWindow(
            hwnd, screen_dc, ctypes.byref(position), ctypes.byref(size),
            hdc, ctypes.byref(source), 0, ctypes.byref(blend), ULW_ALPHA))
    finally:
        user32.ReleaseDC(None, screen_dc)


# --- ID2D1DCRenderTarget (ID2D1RenderTarget[0-56] + BindDC[57]), created by
#     ID2D1Factory::CreateDCRenderTarget[16] (after ReloadSystemMetrics[3],
#     GetDesktopDpi[4], Create*Geometry[5-10], CreateStrokeStyle[11],
#     CreateDrawingStateBlock[12], CreateWicBitmapRenderTarget[13],
#     CreateHwndRenderTarget[14], CreateDxgiSurfaceRenderTarget[15]) ----------

_IDX_FACTORY_CREATE_DC_RENDER_TARGET = 16
_IDX_DC_RT_BIND_DC = 57

D2D1_RENDER_TARGET_TYPE_DEFAULT = 0
D2D1_RENDER_TARGET_USAGE_NONE = 0
D2D1_FEATURE_LEVEL_DEFAULT = 0
D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE = 2


class D2D1_RENDER_TARGET_PROPERTIES(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("pixelFormat", D2D1_PIXEL_FORMAT),
        ("dpiX", ctypes.c_float),
        ("dpiY", ctypes.c_float),
        ("usage", ctypes.c_uint32),
        ("minLevel", ctypes.c_uint32),
    ]


def create_dc_render_target(factory: ComPtr) -> ComPtr:
    """An ID2D1DCRenderTarget that draws premultiplied BGRA into a GDI DC.

    96 DPI is stated rather than defaulted (0 would take the desktop's): a
    mark is positioned in the physical screen pixels screen_frames() reports,
    so one DIP has to be one pixel whatever the display scale is."""
    props = D2D1_RENDER_TARGET_PROPERTIES(
        D2D1_RENDER_TARGET_TYPE_DEFAULT,
        D2D1_PIXEL_FORMAT(DXGI_FORMAT_B8G8R8A8_UNORM, D2D1_ALPHA_MODE_PREMULTIPLIED),
        96.0, 96.0, D2D1_RENDER_TARGET_USAGE_NONE, D2D1_FEATURE_LEVEL_DEFAULT,
    )
    out = ctypes.c_void_p()
    hr = factory.call(
        _IDX_FACTORY_CREATE_DC_RENDER_TARGET, ctypes.c_int32,
        [ctypes.POINTER(D2D1_RENDER_TARGET_PROPERTIES), ctypes.POINTER(ctypes.c_void_p)],
        ctypes.byref(props), ctypes.byref(out),
    )
    if not hresult_ok(hr):
        raise OSError("ID2D1Factory.CreateDCRenderTarget failed: 0x%08x" % (hr & 0xFFFFFFFF))
    return ComPtr(out.value or 0)


def dc_render_target_bind(rt: ComPtr, hdc: int, width: int, height: int) -> None:
    """Point the DC render target at ``hdc``'s top-left width x height. Called
    before every BeginDraw: it is also how the target learns its size, so a
    resized mark re-binds rather than being recreated."""
    rect = wintypes.RECT(0, 0, int(width), int(height))
    hr = rt.call(
        _IDX_DC_RT_BIND_DC, ctypes.c_int32,
        [wintypes.HDC, ctypes.POINTER(wintypes.RECT)], hdc, ctypes.byref(rect),
    )
    if not hresult_ok(hr):
        raise OSError("ID2D1DCRenderTarget.BindDC failed: 0x%08x" % (hr & 0xFFFFFFFF))
