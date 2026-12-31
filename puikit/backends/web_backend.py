"""Web backend — renders into a browser tab launched with ``webbrowser``.

This is the pixel/vector GUI backend for a web browser (the ``CanvasBackend``
slot in the roadmap). The Python process runs a local HTTP + WebSocket server
(``_web_server``), opens the user's browser at it with the stdlib ``webbrowser``
module, and streams one serialized display list per frame to a ``<canvas>`` that
replays it; the page streams input events back, which the event loop turns into
PuiKit ``Event`` objects. It advertises the web GUI capability profile
(``PROFILE_GUI_WEB``): pixel layout, vector control faces, proportional fonts,
layering, transparency, shadows, images, and hover.

**Text is measured in Python.** The layout/measurement seam runs synchronously
inside ``panel.render()``, before anything reaches the browser, so the backend
cannot ask the canvas how wide a run is. Instead it predicts the browser's
rendering: the page draws with the *same* bundled Noto faces and
``fontKerning: "none"``, so a run's width is the plain sum of its glyphs' advance
widths — which ``_ttf`` reads straight from the font files. Each face is a chain
``[primary, cjk]``: the Latin/Greek/Cyrillic Noto face, then the bundled Noto CJK
JP face for Japanese, so both sides of that measurement match what the browser
draws. (Only a glyph *no* bundled face has — astral emoji, exotic scripts — falls
to a browser font-fallback whose advance Python estimates by em width; see
``docs/web_backend.md``.)

**Deferred for v1** (advertised off, so the Panel substitutes its fallbacks):
composited ``animate`` transitions (kept immediate; geometry/blink still animate
through ``request_animation_ticks``), IME composition, and drop-*in* drag &
drop. Everything the demo catalog exercises otherwise runs.
"""

from __future__ import annotations

import base64
import functools
import json
import logging
import os
import queue
import secrets
import sys
import threading
import time
import weakref
import webbrowser
from array import array
from collections import OrderedDict
from collections.abc import Callable
from itertools import cycle
from operator import mul
from typing import Any

from ..backend import (_block_commands, _moved_command, 
    Backend,
    DEFAULT_STYLE,
    EventHandler,
    Style,
    TextAttribute,
    _run_tick_callbacks,
    is_transparent,
)
from ..capability import PROFILE_GUI_WEB, CapabilityProfile
from ..event import Event, EventType, char_key_event, is_typed_char
from ..font import Font, FontMetrics, grid_aligned
from ..text import _one_line
from . import _ttf
from ._web_server import WebServer

_DEFAULT_FG = (230, 230, 230)
_DEFAULT_BG = (24, 24, 24)
_SCROLLBAR_THUMB = (150, 150, 150)
_SCROLLBAR_TRACK = (60, 60, 60)

_ASSET_DIR = os.path.join(os.path.dirname(__file__), "web")
_FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fonts")

# The web GUI profile, minus the axes v1 does not implement yet. Each override
# turns a capability *off* so the Panel layer substitutes its documented
# fallback (an immediate transition, a plain command key, a clipboard copy),
# never calling a primitive this backend does not serve.
PROFILE_WEB = CapabilityProfile(
    {
        **PROFILE_GUI_WEB,
        # Geometry/color transitions and self-driven motion (caret blink, busy
        # spinner) run through timed re-render ticks; composited fade/scale stay
        # immediate until a real animate() lands.
        "animation_ticks": True,
        "animation": False,
        # IME is engaged through a hidden, caret-positioned <input> in the page
        # that owns composition while a text widget is focused (see client.js).
        "ime": True,
        "drag_and_drop": False,
        # draw_icon falls back to a text/emoji glyph — no icon set is bundled.
        "icons": False,
        # A shader background is rendered in WebGL behind the UI canvas; surface
        # fills dissolve at set_surface_opacity so it shows through.
        "background_shader": True,
        # set_foreground: a scene on a canvas of its own over everything, the
        # post effect's included (client.js fg), cleared to transparent.
        "foreground_shader": True,
        # Scene(graph=) (puikit.gpu.graph, layer 2) as the background and the
        # foreground: the graph goes to the client as data (gpu._wire), which
        # runs it in WebGL2 with no per-frame Python. A Scene's draw (layer 1,
        # Python every frame) does not run here.
        "background_scene": True,
        "foreground_scene": True,
        "scene_graph": True,
        "scene_draw": False,
        # A CRT/phosphor post effect is composited over the whole frame by a
        # WebGL pass in the client (see set_post_effect / client.js fx).
        "post_effects": True,
        # call_on_main_thread queues the callback with the events: a worker
        # (a terminal's pty reader) hands its output over at once instead of
        # waiting for the next animation tick (xefm#1034).
        "main_thread_dispatch": True,
    }
)

# DOM KeyboardEvent.key -> the canonical PuiKit key name (the same vocabulary the
# curses/macOS backends use). Printable keys are not here — they route through
# char_key_event so the shared keyboard contract owns the glyph rules.
_DOM_KEYS = {
    "ArrowUp": "up",
    "ArrowDown": "down",
    "ArrowLeft": "left",
    "ArrowRight": "right",
    "Enter": "enter",
    "Tab": "tab",
    "Escape": "escape",
    "Backspace": "backspace",
    "Delete": "delete",
    "Home": "home",
    "End": "end",
    "PageUp": "pageup",
    "PageDown": "pagedown",
    "Insert": "insert",
    "ContextMenu": "apps",
    # The platform's Back (Android's Back button or gesture, a browser's Back
    # key): what it means - close what is on top, or leave - is the app's.
    "BrowserBack": "back",
    **{f"F{i}": f"f{i}" for i in range(1, 13)},
}

# Browser modifier flags -> contract modifier names. The browser's Meta is the
# platform command key (Cmd on macOS, the Windows key elsewhere); PuiKit calls
# the command modifier "cmd", matching the macOS backend.
_MODS = (("shift", "shift"), ("ctrl", "ctrl"), ("alt", "alt"), ("meta", "cmd"))


def _modifier_names(mods: dict) -> frozenset[str]:
    return frozenset(name for flag, name in _MODS if mods.get(flag))


def translate_key(key: str, mods: dict) -> Event | None:
    """Translate a browser KeyboardEvent (its ``key`` + modifier flags) into a
    PuiKit ``Event``. Module-level so the mapping is testable without a browser.

    Returns ``None`` for a bare modifier press (Shift/Control/...) and anything
    with no PuiKit meaning."""
    modifiers = _modifier_names(mods)
    named = _DOM_KEYS.get(key)
    if named is not None:
        return Event(type=EventType.KEY, key=named, modifiers=modifiers)
    # A single produced character (letter, digit, punctuation, space): defer to
    # the shared contract helper for the lowercase-letter / shifted-glyph rules.
    if len(key) == 1 and is_typed_char(key):
        return char_key_event(key, modifiers)
    return None


def _rgba01(color: tuple[int, ...] | None, default: tuple[int, ...]) -> list[float]:
    """A shader uniform ``[r, g, b, a]`` in 0..1 from an RGB(A) 0..255 color, or
    the default when ``color`` is None."""
    c = color if color is not None else default
    if len(c) == 4:
        return [c[0] / 255.0, c[1] / 255.0, c[2] / 255.0, c[3] / 255.0]
    return [c[0] / 255.0, c[1] / 255.0, c[2] / 255.0, 1.0]


def _css_color(color: tuple[int, ...] | None, alpha: float = 1.0) -> str | None:
    """An ``rgba(...)`` string for the client, or None to skip the paint."""
    if color is None:
        return None
    if len(color) == 4:
        r, g, b, a = color
        alpha = alpha * (a / 255.0)
    else:
        r, g, b = color
    return f"rgba({r},{g},{b},{alpha:.3f})"


def _load_optional(path: str) -> _ttf.TrueTypeFont | None:
    """Load a metrics table, or ``None`` when the file is absent/unreadable. Used
    for the *optional* CJK faces: a dev setup that skipped the large CJK download
    still runs, degrading to the em-width estimate for Japanese."""
    try:
        return _ttf.load(path)
    except OSError:
        return None


class _Face:
    """A resolved font: an ordered chain of metrics tables (Python-side
    measurement) and the CSS string the browser draws with — the two name the
    same bundled faces *in the same order*, so the width the browser renders
    equals the sum of advances this chain reports.

    The chain is ``[primary, cjk]`` (``cjk`` present only when the CJK face is
    bundled). ``_measure_units`` walks it per glyph: the first table that has a
    glyph supplies its advance; a glyph no table has falls to the em estimate.
    Vertical metrics (``ascent_px`` / ``line_px``) come from the **primary**
    table only — the base unit and line pitch are defined by the primary face,
    never the taller CJK face."""

    __slots__ = ("tables", "css", "px", "ascent_px", "line_px", "grid_tiles")

    def __init__(self, tables: list[_ttf.TrueTypeFont], css: str, px: float):
        self.tables = tables
        self.css = css
        self.px = px
        primary = tables[0]
        self.ascent_px = primary.ascent * px
        self.line_px = primary.line_height * px
        # Memo of "does this glyph advance exactly one base-unit column in the
        # primary face", the test _ser_grid_text batches on. Bounded per face by
        # the glyphs actually drawn, and the face cache bounds the faces.
        self.grid_tiles: dict[str, bool] = {}


#: Image formats every current browser engine decodes. The web backend hands
#: the client raw bytes in a data URL and the page's ``<img>`` does the reading,
#: so this is a statement about browsers, not about anything running here.
_BROWSER_IMAGE_FORMATS = frozenset({
    ".png", ".apng", ".jpg", ".jpeg", ".jfif", ".gif", ".webp", ".avif",
    ".bmp", ".ico", ".cur", ".svg",
})


def _asset_id(source: Any) -> str:
    """The id the client files an image's bytes under.

    Built from the source's identity (``puikit.image.source_key``) rather than
    its path: the same path holds different pixels after a rebuild, and a
    ``RasterImage`` holds different pixels after it is painted into. Either way
    the id changes, the bytes are sent again, and the client draws the picture
    that is actually there."""
    from ..image import source_key

    key = source_key(source)
    if key[0] == "raster":
        return f"raster:{key[1]}:{key[2]}"
    _, path, mtime, size = key
    return str(path) if mtime is None else f"{path}#{mtime}:{size}"


#: Content types for the image files a browser reads (_BROWSER_IMAGE_FORMATS),
#: sent with the file's own bytes.
_IMAGE_CONTENT_TYPES = {
    ".png": "image/png", ".apng": "image/apng", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".jfif": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".bmp": "image/bmp",
    ".ico": "image/x-icon", ".cur": "image/x-icon", ".svg": "image/svg+xml",
}

#: How many images the page may still fetch by token. An image is fetched once
#: right after it is first drawn, so this only has to outlast that.
_IMAGE_TOKENS_MAX = 512

logger = logging.getLogger(__name__)


@functools.lru_cache(maxsize=8)
def _translated(hlsl: str) -> str:
    """A scene with passes and no ``source_glsl`` runs on GLSL as its HLSL
    respelled (``glsl_from_hlsl``), translated once per source."""
    from .._hlsl_glsl import glsl_from_hlsl
    return glsl_from_hlsl(hlsl)


def _encode_raster(raster: Any) -> tuple[bytes, str] | None:
    """A raster as an image file the browser reads: PNG when any pixel is
    transparent, JPEG (quality 90) when none is, since a photo - the usual
    raster - is many times smaller as a JPEG and loses nothing visible. Needs
    Pillow, and returns ``None`` without it (the page then draws nothing, the
    same as an unreadable file). Runs on the image request's thread, never the
    UI thread (see :meth:`WebBackend._image_response`)."""
    import io

    try:
        image = raster.to_pillow()
    except Exception:
        return None
    buffer = io.BytesIO()
    try:
        if image.getchannel("A").getextrema()[0] < 255:
            image.save(buffer, format="PNG")
            return buffer.getvalue(), "image/png"
        image.convert("RGB").save(buffer, format="JPEG", quality=90)
        return buffer.getvalue(), "image/jpeg"
    except Exception:
        return None


class WebBackend(Backend):
    PROFILE = PROFILE_WEB

    #: CSS pixels per point (1pt = 1/72in, 1px = 1/96in). A font size is a point
    #: size on the native backends; the web multiplies by this to draw it at the
    #: same visual size rather than treating the number as CSS pixels.
    _PX_PER_PT = 96.0 / 72.0

    def __init__(
        self,
        width: int = 100,
        height: int = 30,
        title: str = "PuiKit",
        base_font: Font | None = None,
        ui_font: Font | None = None,
        port: int = 0,
        open_browser: bool = True,
    ):
        self._initial_size = (width, height)
        self._title = title
        # Base (monospaced grid) font grounds the base unit; the UI font is the
        # default proportional face an unnamed Font() resolves to.
        self._base_font = base_font or Font(size=14.0, monospace=True)
        self._ui_font = ui_font
        # Moves whenever what measure_text answers may change (a new base
        # font): DrawContext.measure_epoch, and the Panels' default-style memo.
        self._measure_epoch = 0
        self._base_pt = float(self._base_font.size or 14.0)
        # A font "size" is a POINT size — the native backends hand it to
        # NSFont / DirectWrite as points. CSS renders in pixels, where 1pt is
        # 96/72 px, so convert: without this a 12pt config draws at 12px, ~3/4
        # the size the native backends produce. base_pt stays the nominal point
        # size (what measure_font_size reports); _base_px is what actually gets
        # drawn, and the base unit + every measurement derive from it, so the
        # whole UI stays in one consistent (point-matched) pixel space.
        self._base_px = self._base_pt * self._PX_PER_PT
        self._port = port
        self._open_browser = open_browser

        # Loaded metrics tables for the four bundled (Latin/Greek/Cyrillic) Noto
        # faces. These are the *primary* faces: the base unit and every Latin
        # advance come from here, so their behavior must never change.
        self._tables = {
            ("mono", False): _ttf.load(os.path.join(_FONT_DIR, "NotoSansMono-Regular.ttf")),
            ("mono", True): _ttf.load(os.path.join(_FONT_DIR, "NotoSansMono-Bold.ttf")),
            ("sans", False): _ttf.load(os.path.join(_FONT_DIR, "NotoSans-Regular.ttf")),
            ("sans", True): _ttf.load(os.path.join(_FONT_DIR, "NotoSans-Bold.ttf")),
        }
        # Optional CJK fallback faces (Noto Sans CJK JP, Regular only — advances
        # are weight-invariant, so bold reuses the Regular table). A glyph the
        # primary face lacks (Japanese) is measured from these instead of the em
        # estimate. Absent files => None: the backend degrades to the em estimate
        # with no error, and the CSS chain drops the CJK family to match.
        self._cjk_tables = {
            "mono": _load_optional(os.path.join(_FONT_DIR, "NotoSansMonoCJKjp-Regular.otf")),
            "sans": _load_optional(os.path.join(_FONT_DIR, "NotoSansCJKjp-Regular.otf")),
        }
        mono = self._tables[("mono", False)]
        # One base unit in CSS pixels, kept as floats so the drawing path stays
        # crisp and measure_line_height(font=None) is exactly 1.0.
        self._base_w = mono.advance(ord("M")) * self._base_px
        self._base_h = mono.line_height * self._base_px
        self._face_cache: dict[tuple, _Face] = {}
        # Measured widths keyed by (face css, text). Text measurement is pure
        # per-character Python here (no native layout engine), and a widget that
        # re-wraps every render — a wrapping TextBlock measures its lines in both
        # measure() and draw() — would repeat that work each frame. Scrolling /
        # keying such a page re-renders identical content, so the cache makes
        # every frame after the first cheap. Bounded so unbounded unique text
        # (a busy log) can't grow it without limit.
        self._measure_cache: dict[tuple[str, str], float] = {}

        # Display list (base-unit coords + Style/Font), rebuilt each frame.
        self._back: list[tuple] = []

        # Transport + event plumbing.
        self._server: WebServer | None = None
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._quit = False
        self._connected = threading.Event()
        self._canvas_px: tuple[float, float] | None = None
        self._pressed_button: str | None = None
        self._sent_images: set[str] = set()
        # Images the page may fetch, by unguessable token: the token for each
        # asset id (kept, so a reload's fetch hits the browser's cache), and what
        # each token serves - a path, or a weak reference to a raster. Read by
        # the server's request threads, hence the lock.
        self._image_tokens: dict[str, str] = {}
        self._image_sources: "OrderedDict[str, tuple[str, Any]]" = OrderedDict()
        self._image_lock = threading.Lock()
        # A background scene's textures, by path and by token (_texture_source).
        self._texture_tokens: dict[str, str] = {}
        self._texture_paths: dict[str, str] = {}
        # A graph scene's buffers and raw images, by token (_blob_source).
        self._blob_tokens: dict[str, str] = {}
        self._blobs: dict[str, bytes] = {}
        # Each graph scene's parameters (set_scene_params) and its message
        # without them, per layer: a reloaded page is sent the current values.
        self._scene_state: dict[str, Any] = {}
        self._scene_wire: dict[str, Any] = {}
        self._pointer_shape: str | None = None
        # Active background (a Shader, or None), and the surface-reveal machinery
        # that lets it show through: fills recorded inside a reveal-exempt
        # (opaque overlay) group stay solid, others dissolve at surface_opacity.
        self._background: Any = None
        self._reveal_exempt_depth = 0
        self._group_opaque: list[bool] = []
        # Active full-screen post effect (a PostEffect, or None).
        self._post_effect: Any = None
        # Per page: the (display list, size) it shows (_frame_unchanged).
        self._last_frames: dict[int, Any] = {}
        # The items _drain took off the queue and is handling, and how far it
        # got: input_pending looks at what is left of them.
        self._batch: list = []
        self._batch_at = 0

        # Animation ticks: callbacks driven by a repeating enqueue of _TICK.
        self._tick_callbacks: list[Any] = []
        self._tick_lock = threading.Lock()
        self._ticker: threading.Thread | None = None

    # --- capabilities ------------------------------------------------------

    @property
    def capabilities(self) -> CapabilityProfile:
        return self.PROFILE

    # --- lifecycle ---------------------------------------------------------

    def open(self) -> None:
        self._note_ui_thread()
        self._quit = False
        server = WebServer(_ASSET_DIR, _FONT_DIR, self._on_message, self._on_connect,
                           image=self._image_response)
        self._awaiting_connect = True      # the page may answer as soon as it is served
        self._port = server.start()
        self._server = server
        url = f"http://127.0.0.1:{self._port}/"
        if self._open_browser:
            webbrowser.open(url)
        # Wait for the tab to connect and report its canvas size, so the app's
        # first render() sizes to the real window instead of the seed size. If
        # the browser never opens (headless CI), proceed after a timeout — the
        # app still runs; it just has nowhere to draw.
        self._wait_connect()

    #: Whether open() is still waiting for the page's first size. Off once it
    #: gave up, so a first size that comes later is a RESIZE - the app has
    #: rendered for the seed size by then - not an answer nobody reads.
    _awaiting_connect = False

    def _wait_connect(self) -> None:
        self._awaiting_connect = True
        try:
            answered = self._connected.wait(timeout=15.0)
        finally:
            self._awaiting_connect = False
        if not answered and self._connected.is_set():
            self._queue.put(Event(type=EventType.RESIZE))   # landed as this gave up

    def close(self) -> None:
        self._quit = True
        self._stop_ticker()
        if self._server is not None:
            # Ask the tab to close itself as the app exits. The browser only
            # honors window.close() for a tab a script opened, so a
            # webbrowser-launched tab usually can't self-close; the client falls
            # back to an "app exited" notice (see client.js). Sent before the
            # socket teardown so the message lands first.
            self._server.send(json.dumps({"type": "shutdown"}))
            self._server.close()
            self._server = None

    @property
    def url(self) -> str:
        """The address the client page is served at (valid after open())."""
        return f"http://127.0.0.1:{self._port}/"

    # --- geometry ----------------------------------------------------------

    @property
    def size(self) -> tuple[int, int]:
        if self._canvas_px is None:
            return self._initial_size
        w, h = self._canvas_px
        return (max(1, int(w / self._base_w)), max(1, int(h / self._base_h)))

    @property
    def size_units(self) -> tuple[float, float]:
        if self._canvas_px is None:
            return (float(self._initial_size[0]), float(self._initial_size[1]))
        w, h = self._canvas_px
        return (w / self._base_w, h / self._base_h)

    @property
    def base_size(self) -> tuple[int, int]:
        return (int(self._base_w), int(self._base_h))

    @property
    def base_pixel_size(self) -> tuple[float, float]:
        return (self._base_w, self._base_h)

    def set_base_font(self, font: Font) -> None:
        """A new base font at run time (View > Font Size): the base unit and
        every face that names no size follow it. The serializer's epoch holds
        the base unit, the point size and the face cache, so the next frame is
        drawn afresh; the window keeps its pixels and holds more or fewer
        units, and a RESIZE has the app lay out again."""
        self._assert_ui_thread("set_base_font")
        self._base_font = font
        self._base_pt = float(font.size or 14.0)
        self._base_px = self._base_pt * self._PX_PER_PT
        mono = self._tables[("mono", False)]
        self._base_w = mono.advance(ord("M")) * self._base_px
        self._base_h = mono.line_height * self._base_px
        self._face_cache = {}
        self._measure_cache = {}
        self._measure_epoch += 1
        if self._server is not None:
            self._post_font_resize()

    def _post_font_resize(self) -> None:
        """Tell every open window that its size in units changed."""
        self._queue.put(Event(type=EventType.RESIZE))

    # --- fonts / measurement ----------------------------------------------

    def _face(self, style: Style) -> _Face:
        """Resolve ``style`` to a drawable+measurable face, folding the Style's
        bold/italic attributes into the font (like the Panel does for a grid
        backend, but here the real weight/slant is honored)."""
        font = style.font
        attr = style.attr
        bold = (font.bold if font else False) or bool(attr & TextAttribute.BOLD)
        italic = (font.italic if font else False) or bool(attr & TextAttribute.ITALIC)
        mono = font.monospace if font else True  # font=None -> the mono base grid font
        family = font.family if font else None
        # The Style names a POINT size; convert to CSS px so it draws at the same
        # visual size as the native backends (see _PX_PER_PT).
        pt = float((font.size if font and font.size else None) or self._base_pt)
        px = pt * self._PX_PER_PT
        key = (mono, bool(bold), bool(italic), family, px)
        face = self._face_cache.get(key)
        if face is None:
            kind = "mono" if mono else "sans"
            # Measurement chain: the primary (Latin) face, then the CJK fallback
            # face when it is bundled. Order here MUST equal the CSS @font-face
            # order below — the browser walks the same chain to draw, so the
            # rendered width equals our per-glyph sum of advances.
            tables = [self._tables[(kind, bool(bold))]]
            cjk = self._cjk_tables.get(kind)
            if cjk is not None:
                tables.append(cjk)
            # The CJK @font-face family (present only when its table is), sits
            # between the primary family and the generic keyword.
            cjk_css = f'"{"PuiMonoCJK" if kind == "mono" else "PuiSansCJK"}", ' if cjk is not None else ""
            # CSS family: our bundled @font-face names, or a named installed
            # family the browser has (metrics then approximate the bundled sans).
            if family:
                css_family = f'"{family}", "PuiSans", {cjk_css}sans-serif'
            elif mono:
                css_family = f'"PuiMono", {cjk_css}monospace'
            else:
                css_family = f'"PuiSans", {cjk_css}sans-serif'
            weight = 700 if bold else 400
            slant = "italic " if italic else ""
            css = f"{slant}{weight} {px:.2f}px {css_family}"
            face = _Face(tables, css, px)
            self._face_cache[key] = face
        return face

    def _measure_units(self, text: str, face: _Face) -> float:
        """Width of ``text`` in base units, summed per glyph from the face's
        table chain (``[primary, cjk]``). For each character the first table that
        *has* the glyph supplies its advance — the primary (Latin) face for
        Latin/Greek/Cyrillic, the bundled CJK face for Japanese — so the result
        is the exact sum of advances the browser will render (both faces are 1000
        upm and draw at the same px, so one ``em_units`` factor covers whichever
        matched). Only a glyph *no* table has (astral emoji, exotic scripts, or —
        when the CJK face is not bundled — CJK) falls to the **em-width estimate**:
        a full-width glyph ~1 em, a half-width one ~0.5 em (``display_width/2``
        ems), which the browser's own fallback font draws close to."""
        from ..text import display_width

        key = (face.css, text)
        cached = self._measure_cache.get(key)
        if cached is not None:
            return cached

        tables = face.tables
        em_units = face.px / self._base_w  # one em of this face, in base units
        total = 0.0
        for ch in text:
            cp = ord(ch)
            advance = None
            for table in tables:
                if table.has_glyph(cp):
                    advance = table.advance(cp) * em_units
                    break
            if advance is None:
                advance = (display_width(ch) / 2.0) * em_units
            total += advance

        if len(self._measure_cache) > 20000:
            self._measure_cache.clear()
        self._measure_cache[key] = total
        return total

    def measure_text(self, text: str, style: Style = DEFAULT_STYLE) -> float:
        # A grid-aligned font (font=None, or an unsized/unnamed monospace
        # request) tiles one glyph per base-unit column, so it measures in
        # COLUMNS (display_width) — a wide (CJK) glyph is 2 columns, not its
        # ~1.67-column natural advance. This matches the native backends and the
        # grid draw path in _ser_text, so a mixed CJK/Latin monospace layout
        # stays column-aligned. Proportional/sized text measures by advance.
        text = _one_line(text)     # a line break is a space, as drawn (#217)
        if grid_aligned(style.font):
            from ..text import display_width
            return float(display_width(text))
        return self._measure_units(text, self._face(style))

    def measure_line_height(self, style: Style = DEFAULT_STYLE) -> float:
        face = self._face(style)
        return face.line_px / self._base_h

    def measure_font_size(self, style: Style = DEFAULT_STYLE) -> float:
        # The nominal POINT size (what a widget deriving one size from another
        # keeps the ratio of), not the scaled render px — matches the native
        # backends, which report points here.
        font = style.font
        if font is not None and font.size is not None:
            return float(font.size)
        return self._base_pt

    def font_metrics(self, style: Style = DEFAULT_STYLE) -> FontMetrics:
        face = self._face(style)
        ascent = face.ascent_px / self._base_h
        descent = (face.line_px - face.ascent_px) / self._base_h
        return FontMetrics(ascent=ascent, descent=descent)

    # --- drawing (display list, base-unit coordinates) --------------------

    def clear(self) -> None:
        self._back = []

    def draw_text(self, x: int, y: int, text: str, style: Style = DEFAULT_STYLE) -> None:
        # One line, measured and drawn alike: a break is a space (#217).
        self._back.append(("text", x, y, _one_line(text), style))

    def draw_box(
        self, x: int, y: int, w: int, h: int,
        style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("box", x, y, w, h, style, hints or {}))

    def fill_rect(self, x: float, y: float, w: float, h: float, style: Style = DEFAULT_STYLE,
                  *, opacity: float | None = None) -> None:
        # Surface fills dissolve at the surface opacity so a shader background
        # shows through — except inside a reveal-exempt (opaque overlay) group,
        # which stays solid to occlude the base. Captured now, at draw time, when
        # the group depth is live (mirrors macOS _ui_fill_alpha).
        alpha = 1.0 if self._reveal_exempt_depth > 0 else self.surface_opacity
        if opacity is not None:
            alpha = max(alpha, min(1.0, opacity))  # a mark keeps its own floor
        self._back.append(("fill", x, y, w, h, style, alpha))

    def draw_block(self, block: Any, x: float, y: float) -> None:
        """A recorded block (DrawContext.draw_block) as one command: its row
        taken out like any other, so in the frame it is one piece the page
        keeps, and a block drawn again, or moved, is that piece again
        (_frame_parts). Its display-list commands are made once per surface
        state (a fill's opacity depends on it) with the block at the origin.
        A block holding an image is put on the list as its commands: present
        looks images up there."""
        state = (self._reveal_exempt_depth > 0, self.surface_opacity)
        cmds = block.backend_data.get(("web", state))
        if cmds is None:
            cmds = block.backend_data[("web", state)] = _block_commands(self, block)
        if any(c[0] == "image" for c in cmds):
            self._back.extend([_moved_command(c, x, y) for c in cmds])
            return
        self._back.append(("block", x, y, block, state))

    def _ser_block(self, cmd, ops):
        """A block's ops: its display-list commands moved to (x, y)."""
        _, x, y, block, state = cmd
        for c in block.backend_data[("web", state)]:
            handler = getattr(self, "_ser_" + c[0], None)
            if handler is not None:
                handler(_moved_command(c, x, y), ops)

    def draw_round_rect(
        self, x: float, y: float, w: float, h: float, radius: float | None,
        style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("rrect", x, y, w, h, radius, style, hints or {}))

    def draw_check(
        self, x: float, y: float, w: float, h: float,
        style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("check", x, y, w, h, style))

    def draw_chevron(
        self, x: float, y: float, w: float, h: float, expanded: bool,
        style: Style = DEFAULT_STYLE, hints: dict[str, Any] | None = None,
    ) -> None:
        self._back.append(("chevron", x, y, w, h, expanded, style))

    def draw_polyline(self, x: float, y: float, points: Any, style: Style = DEFAULT_STYLE,
                      width: float = 1.0) -> None:
        self._back.append(("polyline", x, y, points, style, width))

    def dim_rect(
        self, x: int, y: int, w: int, h: int, scrim: Any = None,
        per_cell: bool = False, fade: bool = False,
    ) -> None:
        # Compositing backend: a real translucent overlay, so the whole-cell
        # scrim/per_cell/fade hints (the terminal stand-ins) are ignored.
        self._back.append(("dim", x, y, w, h))

    def flash_rect(self, x: int, y: int, w: int, h: int, color: Any) -> None:
        self._back.append(("flash", x, y, w, h, tuple(color)))

    def draw_shadow(
        self, x: int, y: int, w: int, h: int, radius: float | None = None,
        corners: tuple[str, ...] | None = None, bg: tuple[int, ...] | None = None,
    ) -> None:
        self._back.append(("shadow", x, y, w, h, radius, bg))

    def draw_scrollbar(
        self, x: int, y: int, h: int, pos: float, ratio: float,
        style: Style = DEFAULT_STYLE, orientation: str = "vertical",
        surface: tuple[int, int, int] | None = None,
    ) -> None:
        self._back.append(("sbar", x, y, h, pos, ratio, style, orientation))

    def draw_image(self, x: int, y: int, source: Any, hints: dict[str, Any] | None = None) -> None:
        self._back.append(("image", x, y, source, hints or {}))

    def image_formats(self) -> frozenset[str]:
        """What a browser decodes from the bytes this backend hands it.

        A fixed list rather than a probe, because the decoder is on the other end
        of the socket: the page's ``<img>`` is what reads the asset, and there is
        no way to ask it in advance. These are the formats every current engine
        supports; anything else the application decodes itself and sends as a
        :class:`~puikit.image.RasterImage`, which arrives here as a PNG the
        browser is certain to read."""
        return _BROWSER_IMAGE_FORMATS

    def push_clip(self, x: float, y: float, w: float, h: float) -> None:
        self._back.append(("clip", x, y, w, h))

    def pop_clip(self) -> None:
        self._back.append(("unclip",))

    def begin_group(self, key: Any, rect: Any = None, opaque: bool = False) -> None:
        # Track opaque-overlay nesting so fills inside it keep their solid alpha
        # (a modal / full-window layer occludes the shader background instead of
        # dissolving into it). Not a drawing op — state only.
        self._group_opaque.append(bool(opaque))
        if opaque:
            self._reveal_exempt_depth += 1

    def end_group(self, key: Any) -> None:
        if self._group_opaque:
            if self._group_opaque.pop():
                self._reveal_exempt_depth -= 1

    # --- frame serialization ----------------------------------------------

    def _px_rect(self, x, y, w, h):
        return [self._px_w(x), self._px_h(y), self._px_w(w), self._px_h(h)]

    # Pixels go out rounded to 1/100: a float's full repr (0.40000000000006813)
    # made a terminal frame a third larger to build, send and parse
    # (xefm#1034). The values are mostly whole columns and rows, so the
    # rounded pixel is looked up rather than rounded again (round() is ~5x a
    # dict hit); a cache is per base size and dropped when it grows large.
    def _px_w(self, units):
        cache = self._px_cache_w
        if cache[0] != self._base_w or len(cache[1]) > 4096:
            cache = self._px_cache_w = (self._base_w, {})
        px = cache[1].get(units)
        if px is None:
            px = cache[1][units] = round(units * self._base_w, 2)
        return px

    def _px_h(self, units):
        cache = self._px_cache_h
        if cache[0] != self._base_h or len(cache[1]) > 4096:
            cache = self._px_cache_h = (self._base_h, {})
        px = cache[1].get(units)
        if px is None:
            px = cache[1][units] = round(units * self._base_h, 2)
        return px

    _px_cache_w: tuple = (None, {})
    _px_cache_h: tuple = (None, {})

    #: Commands whose JSON is kept (_serialize_json); past it the memo restarts.
    _SER_MEMO_MAX = 20000
    _ser_memo: dict = {}
    _ser_epoch: tuple = ()

    def _serialize_json(self, display_list: list[tuple]) -> str:
        """The frame's ops as JSON text, as ``json.dumps(self._serialize(...))``
        writes them. Each command's ops are kept as text from frame to frame,
        under the command itself: a list from an unchanged widget, a terminal
        row that only moved, repeats most of its commands, and those cost a
        lookup instead of the pixel math and the dumping (xefm#1034). What the
        ops depend on besides the command - the base unit, the fonts, the
        scrollbar's width - is the memo's epoch; a command that cannot be a
        key (one holding a dict of hints) is serialized every time."""
        epoch = (self._base_w, self._base_h, self._base_pt, id(self._face_cache), self.scrollbar_units)
        if epoch != self._ser_epoch:
            self._ser_memo, self._ser_epoch = {}, epoch
        memo = self._ser_memo
        parts: list = []
        for cmd in display_list:
            try:
                frag = memo.get(cmd)
                keyed = True
            except TypeError:           # unhashable: a hints dict
                frag, keyed = None, False
            if frag is None:
                handler = getattr(self, "_ser_" + cmd[0], None)
                if handler is None:
                    frag = ""
                else:
                    ops: list = []
                    handler(cmd, ops)
                    frag = ",".join(json.dumps(op, separators=(",", ":")) for op in ops)
                if keyed:
                    if len(memo) >= self._SER_MEMO_MAX:
                        memo.clear()
                    memo[cmd] = frag
            if frag:
                parts.append(frag)
        return "[" + ",".join(parts) + "]"

    #: Command kinds whose ops are kept at y = 0 and placed by the page with
    #: a vertical offset (_frame_parts): their second field is the row.
    _ROW_RELATIVE = frozenset({"fill", "box", "rrect", "check", "chevron", "polyline", "dim", "flash",
                               "shadow", "sbar", "text", "clip", "image", "block"})
    _piece_ids = 0
    _piece_gen = 0

    def _frame_parts(self, display_list: list[tuple], transport: Any) -> "tuple[str, str, str]":
        """The frame as pieces the page keeps (xefm#1034): ``(defs, list,
        tdefs)`` as JSON text. Each command's ops are kept as a numbered piece
        under the command - its row taken out, so a row that moved is the
        same piece - and the page keeps every piece it was sent (``defs``,
        sent ahead of the frame in order, never dropped); the frame is the
        list of pieces, ``id`` or ``[id, dy]`` (drawn moved down ``dy``
        px). ``tdefs`` are this frame's own pieces, for a command that cannot
        be a key. ``defs`` is empty when the page holds them all. A new
        epoch (another base unit, other fonts) or a full memo starts the
        pieces over (``reset``)."""
        epoch = (self._base_w, self._base_h, self._base_pt, id(self._face_cache), self.scrollbar_units)
        if epoch != self._ser_epoch:
            self._ser_memo, self._ser_epoch = {}, epoch
            self._piece_gen += 1
        memo = self._ser_memo
        known_by = self.__dict__.setdefault("_piece_known", {})
        known = known_by.get(id(transport))
        if known is None or known[0] != self._piece_gen:
            known = known_by[id(transport)] = (self._piece_gen, set())
            reset = True
        else:
            reset = False
        sent = known[1]
        defs: list = []
        tdefs: list = []
        order: list = []
        rel = self._ROW_RELATIVE
        temp = 0
        for cmd in display_list:
            kind = cmd[0]
            y = 0
            if kind in rel:
                y = cmd[2]
                key = (kind, cmd[1]) + cmd[3:]
            else:
                key = cmd
            try:
                entry = memo.get(key)
                keyed = True
            except TypeError:           # unhashable: a hints dict
                entry, keyed = None, False
            if entry is None:
                handler = getattr(self, "_ser_" + kind, None)
                ops: list = []
                if handler is not None:
                    handler((kind, cmd[1], 0) + cmd[3:] if kind in rel else cmd, ops)
                frag = ",".join(json.dumps(op, separators=(",", ":")) for op in ops)
                if keyed and frag:
                    if len(memo) >= self._SER_MEMO_MAX:
                        # Full: start the pieces over, the page's too.
                        memo.clear()
                        self._piece_gen += 1
                        return self._frame_parts(display_list, transport)
                    self._piece_ids += 1
                    entry = (self._piece_ids, frag)
                    memo[key] = entry
                elif keyed:
                    entry = (0, "")
                    memo[key] = entry
                elif frag:
                    temp -= 1
                    entry = (temp, frag)
                    tdefs.append(f"[{temp},[{frag}]]")
                else:
                    continue
            pid, frag = entry
            if not frag:
                continue
            if pid > 0 and pid not in sent:
                sent.add(pid)
                defs.append(f"[{pid},[{frag}]]")
            dy = self._px_h(y) if y else 0
            order.append(f"[{pid},{json.dumps(dy)}]" if dy else str(pid))
        defs_json = ""
        if defs or reset:
            defs_json = ('{"type":"defs","reset":' + ("true" if reset else "false")
                         + ',"defs":[' + ",".join(defs) + "]}")
        return defs_json, "[" + ",".join(order) + "]", "[" + ",".join(tdefs) + "]"

    def _forget_pieces(self, transport: Any) -> None:
        """The page behind ``transport`` holds no pieces (a reload, or it says
        one is missing): the next frame sends every piece it draws."""
        self.__dict__.get("_piece_known", {}).pop(id(transport), None)

    @staticmethod
    def _frame_json(msg: dict, ops_json: str) -> str:
        """``msg`` as JSON with ``"ops"`` (already JSON text) last."""
        head = json.dumps(msg, separators=(",", ":"))
        return head[:-1] + ',"ops":' + ops_json + "}"

    def _serialize(self, display_list: list[tuple]) -> list:
        ops: list = []
        for cmd in display_list:
            kind = cmd[0]
            handler = getattr(self, "_ser_" + kind, None)
            if handler is not None:
                handler(cmd, ops)
        return ops

    def _ser_fill(self, cmd, ops):
        _, x, y, w, h, style, alpha = cmd
        col = _css_color(style.bg, alpha)
        if col:
            ops.append(["fill", *self._px_rect(x, y, w, h), col])

    def _ser_box(self, cmd, ops):
        _, x, y, w, h, style, hints = cmd
        rect = self._px_rect(x, y, w, h)
        fill = _css_color(style.bg) if hints.get("fill") else None
        stroke = _css_color(style.fg) if style.fg else _css_color(_DEFAULT_FG)
        ops.append(["box", *rect, stroke, fill, 1.0])

    def _ser_rrect(self, cmd, ops):
        _, x, y, w, h, radius, style, hints = cmd
        rect = self._px_rect(x, y, w, h)
        fill = _css_color(style.bg) if hints.get("fill") else None
        stroke = _css_color(style.fg) if style.fg else None
        lw = float(hints.get("line_width", 1))
        ops.append(["rrect", *rect, radius, stroke, fill, lw])

    def _ser_check(self, cmd, ops):
        _, x, y, w, h, style = cmd
        ops.append(["check", *self._px_rect(x, y, w, h), _css_color(style.fg or _DEFAULT_FG)])

    def _ser_chevron(self, cmd, ops):
        _, x, y, w, h, expanded, style = cmd
        ops.append(["chevron", *self._px_rect(x, y, w, h), bool(expanded),
                    _css_color(style.fg or _DEFAULT_FG)])

    def _ser_polyline(self, cmd, ops):
        """The points go as base64 of little-endian float32 pairs, px from the
        op's (x, y): as JSON numbers a waveform of 400 points took longer to
        parse on a phone than the rest of its frame."""
        _, x, y, points, style, width = cmd
        px = array("f", map(mul, points, cycle((self._base_w, self._base_h))))
        if sys.byteorder == "big":
            px.byteswap()
        ops.append(["polyline", self._px_w(x), self._px_h(y), _css_color(style.fg or _DEFAULT_FG),
                    float(width), base64.b64encode(px).decode("ascii")])

    def _ser_dim(self, cmd, ops):
        _, x, y, w, h = cmd
        ops.append(["dim", *self._px_rect(x, y, w, h)])

    def _ser_flash(self, cmd, ops):
        # A one-frame highlight *tint* over the existing content (the stepped
        # stand-in the Panel paints when composited animation is off), so a
        # translucent wash — not an opaque cover that would hide the widget.
        _, x, y, w, h, color = cmd
        ops.append(["fill", *self._px_rect(x, y, w, h), _css_color(color, 0.45)])

    def _ser_shadow(self, cmd, ops):
        _, x, y, w, h, radius, bg = cmd
        ops.append(["shadow", *self._px_rect(x, y, w, h), radius,
                    _css_color(bg or _DEFAULT_BG)])

    def _ser_sbar(self, cmd, ops):
        _, x, y, length, pos, ratio, style, orientation = cmd
        thumb = _css_color(style.fg or _SCROLLBAR_THUMB)
        track = _css_color(style.bg or _SCROLLBAR_TRACK)
        if orientation == "horizontal":
            rect = self._px_rect(x, y, length, self.scrollbar_units)
        else:
            rect = self._px_rect(x, y, self.scrollbar_units, length)
        ops.append(["sbar", *rect, float(pos), float(ratio), thumb, track, orientation])

    def _ser_clip(self, cmd, ops):
        _, x, y, w, h = cmd
        ops.append(["clip", *self._px_rect(x, y, w, h)])

    def _ser_unclip(self, cmd, ops):
        ops.append(["unclip"])

    def _ser_text(self, cmd, ops):
        _, x, y, text, style = cmd
        if not text:
            return
        face = self._face(style)
        fg = style.fg or _DEFAULT_FG
        bg = style.bg
        if style.attr & TextAttribute.REVERSE:
            fg, bg = (bg or _DEFAULT_BG), (style.fg or _DEFAULT_FG)
        alpha = 0.55 if style.attr & TextAttribute.DIM else 1.0
        x_px = self._px_w(x)
        top_px = self._px_h(y)
        baseline = round(top_px + face.ascent_px, 2)
        fg_css = _css_color(fg, alpha)
        underline = bool(style.attr & TextAttribute.UNDERLINE)
        strike = bool(style.attr & TextAttribute.STRIKETHROUGH)

        if grid_aligned(style.font):
            self._ser_grid_text(ops, face, x, top_px, baseline, text, bg, fg_css, underline, strike)
            return

        width_px = round(self._measure_units(text, face) * self._base_w, 2)
        # Background band behind the run (skip a transparent request, which asks
        # to paint glyphs only over whatever is beneath).
        if bg is not None and not is_transparent(bg):
            ops.append(["fill", x_px, top_px, width_px, face.line_px, _css_color(bg)])
        ops.append(["text", x_px, baseline, text, face.css, fg_css, underline, strike])

    def _ser_grid_text(self, ops, face, x, top_px, baseline, text, bg, fg_css, underline, strike):
        """Serialize a grid-aligned run as a ``gtext`` op that places each cell at
        its own base-unit column, so a wide (CJK) glyph fills its full
        display_width and rows stay column-aligned — the pixel-backend equivalent
        of the native backends' per-glyph grid path. A single ``fillText`` at the
        run's natural advance instead packs a wide glyph into ~1.67 columns and
        drifts every following column.

        Cells batch: a maximal run of glyphs the **primary** (monospace) face
        advances by exactly one column is emitted as ONE cell (one ``fillText``)
        — pure-ASCII text stays a single draw, as before. Anything else is broken
        out and placed at its own column, because inside a batched cell the
        browser advances by the font's metrics and one off-metric glyph slides
        every glyph after it off the grid. Two ways a glyph earns that: the
        primary **lacks** it, so the browser draws it from the fallback face at
        *its* advance (CJK, and single-column symbols like U+2661 HEART); or the
        primary *has* it but at a non-column advance (U+25B6 BLACK
        RIGHT-POINTING TRIANGLE is double-advance yet East-Asian-Ambiguous, so
        ``display_width`` calls it one column).

        A solo cell carries a third field, the width of the cell it must sit in,
        which asks the client to **seat** it: the glyph was drawn for whatever
        box its face gives it, so its ink can still cross into the neighbour
        (♡ is inked wider than a column). The seating itself has to happen in
        the client, not here — the glyph may come from the browser's own
        fallback stack, and the tables this side reads carry advances only, no
        ink extents. A batched cell has no third field and is never touched."""
        from ..text import display_width, glyph_runs

        primary = face.tables[0]
        tiles = face.grid_tiles
        # [text, x_px] for a batched column run; [text, x_px, cell_px] for a
        # solo glyph, whose third field is the cell the client must seat it in.
        cells: list = []
        seg: list[str] = []         # accumulating on-grid glyphs
        seg_col = 0
        col = 0
        for glyph in glyph_runs(text):
            on_grid = tiles.get(glyph)
            if on_grid is None:
                on_grid = all(primary.has_glyph(ord(ch)) for ch in glyph) and abs(
                    primary.advance_text(glyph) * face.px - self._base_w
                ) < 0.01
                tiles[glyph] = on_grid
            width = max(1, display_width(glyph))
            if on_grid:
                if not seg:
                    seg_col = col
                seg.append(glyph)
            else:
                if seg:
                    cells.append(["".join(seg), self._px_w(x + seg_col)])
                    seg = []
                cells.append([glyph, self._px_w(x + col), self._px_w(width)])
            col += width
        if seg:
            cells.append(["".join(seg), self._px_w(x + seg_col)])

        x_px = self._px_w(x)
        total_px = self._px_w(col)
        if bg is not None and not is_transparent(bg):
            ops.append(["fill", x_px, top_px, total_px, face.line_px, _css_color(bg)])
        ops.append(["gtext", face.css, fg_css, baseline, underline, strike, x_px, total_px, cells])

    def _ser_image(self, cmd, ops):
        from ..image import CONTAIN, COVER, contain_box, cover_source

        _, x, y, source, hints = cmd
        size = self.image_size(source)
        if size is None:
            return
        iw, ih = size
        w_units = hints.get("w", max(1, round(iw / self._base_w)))
        h_units = hints.get("h", max(1, round(ih / self._base_h)))
        tx, ty, tw, th = self._px_rect(x, y, w_units, h_units)
        fit = hints.get("fit", "fill")
        src = hints.get("src")
        # Source crop (client canvas is top-left origin, so no Y flip).
        if src is not None:
            fx, fy, fw, fh = src
            sx, sy, sw, sh = fx * iw, fy * ih, fw * iw, fh * ih
        else:
            sx, sy, sw, sh = 0.0, 0.0, float(iw), float(ih)
        dx, dy, dw, dh = tx, ty, tw, th
        if fit == CONTAIN and src is None:
            ox, oy, bw, bh = contain_box(tw, th, iw, ih)
            dx, dy, dw, dh = tx + ox, ty + oy, bw, bh
        elif fit == COVER and src is None:
            sx, sy, sw, sh = cover_source(iw, ih, tw, th)
        alpha = float(hints.get("alpha", 1.0))
        ops.append(["img", _asset_id(source), sx, sy, sw, sh, dx, dy, dw, dh, alpha])

    # --- present ----------------------------------------------------------

    def present(self) -> None:
        frame, self._back = self._back, []
        server = self._server
        if server is None:
            return
        # Make sure the client holds the bytes of every image this frame draws
        # before the frame references it (sent once per distinct path).
        for cmd in frame:
            if cmd[0] == "image":
                self._ensure_image(cmd[3])
        # The CSS-pixel size this frame was laid out for. The client sizes its
        # canvas backing store to match *this*, not the live window — so mid-
        # resize it CSS-scales the last frame instead of clearing to black while
        # the reflowed frame is in flight (see client.js render()).
        w, h = self._canvas_px or (
            self._initial_size[0] * self._base_w,
            self._initial_size[1] * self._base_h,
        )
        if self._frame_unchanged(frame, (w, h)):
            return      # the page shows this frame already
        defs, order, tdefs = self._frame_parts(frame, server)
        if defs:
            server.send(defs)       # in order, never replaced: ahead of the frame
        # A frame replaces one not sent yet (WebServer.send_frame); a transport
        # without that slot (Android's) sends every frame.
        send = getattr(server, "send_frame", server.send)
        send('{"type":"frame","w":%s,"h":%s,"list":%s,"tdefs":%s}' % (
            json.dumps(w), json.dumps(h), order, tdefs))

    def _frame_unchanged(self, frame: list, size: tuple) -> bool:
        """Whether the page shows this frame already: the same display list
        at the same size as the last frame sent to it. Not the first frame on a
        connection (a reloaded page has nothing on its canvas)."""
        # Per page: a secondary window (Android) is a View of its own.
        key = id(self._server)
        last = self._last_frames.get(key)
        self._last_frames[key] = (frame, size)
        return last is not None and last[1] == size and last[0] == frame

    def _ensure_image(self, source: Any) -> None:
        """Make sure the page holds the image this frame is about to reference,
        telling it once per :func:`_asset_id` where to fetch it.

        Only a URL goes down the WebSocket. The page fetches the image itself,
        on a connection of its own, and the server answers that request on its
        own thread (:meth:`_image_response`): neither reading a photo nor
        encoding a raster happens on the UI thread, and a large image never sits
        in front of the frames and input on the socket. The browser may be on
        another machine, reached through a forwarded port, so that queue is a
        real network link.

        Keyed on the source's identity rather than its name, so a file rewritten
        under the same path is fetched again instead of the page redrawing the
        copy it was given first — and so a raster that was painted into arrives
        again with its new pixels."""
        from ..image import is_raster

        asset = _asset_id(source)
        if asset in self._sent_images or self._server is None:
            return
        self._sent_images.add(asset)
        if is_raster(source):
            try:
                entry = ("raster", weakref.ref(source))
            except TypeError:
                entry = ("raster", lambda source=source: source)
        else:
            entry = ("path", str(source))
        with self._image_lock:
            token = self._image_tokens.get(asset)
            if token is None:
                token = self._image_tokens[asset] = secrets.token_urlsafe(18)
            self._image_sources[token] = entry
            self._image_sources.move_to_end(token)
            while len(self._image_sources) > _IMAGE_TOKENS_MAX:
                self._image_sources.popitem(last=False)
            if len(self._image_tokens) > 4 * _IMAGE_TOKENS_MAX:
                live = set(self._image_sources)
                self._image_tokens = {a: t for a, t in self._image_tokens.items() if t in live}
        self._server.send(json.dumps({"type": "asset", "id": asset, "url": f"/image/{token}"}))

    def _image_response(self, token: str) -> tuple[bytes | str, str] | None:
        """What GET /image/<token> serves, on that request's thread: a file
        path with its content type, sent as its own bytes with no decode, or a
        raster's pixels encoded by :func:`_encode_raster`. ``None`` (404) for a
        token nobody registered, a file that is not an image a browser reads,
        or a raster that has since died."""
        with self._image_lock:
            entry = self._image_sources.get(token)
            if entry is None and token in self._texture_paths:
                entry = ("path", self._texture_paths[token])
            if entry is None and token in self._blobs:
                return self._blobs[token], "application/octet-stream"
        if entry is None:
            return None
        kind, ref = entry
        if kind == "path":
            # An unlisted suffix still goes: the browser reads an image by its
            # bytes, and the type is only a hint.
            ext = os.path.splitext(ref)[1].lower()
            return ref, _IMAGE_CONTENT_TYPES.get(ext, "application/octet-stream")
        raster = ref()
        return None if raster is None else _encode_raster(raster)

    # --- system integration ------------------------------------------------

    def set_pointer_shape(self, shape: str | None) -> None:
        # The Panel re-asserts the hovered region's cursor every render; only
        # push a message when it actually changes, so a steady pointer costs
        # nothing per frame.
        resolved = shape or "default"
        if resolved == self._pointer_shape:
            return
        self._pointer_shape = resolved
        if self._server is not None:
            self._server.send(json.dumps({"type": "cursor", "shape": resolved}))

    def open_url(self, url: str) -> bool:
        if self._server is not None and self._server.send(
            json.dumps({"type": "open_url", "url": url})
        ):
            return True
        return super().open_url(url)

    # --- background (shader) ------------------------------------------------

    def set_background(self, background: Any) -> None:
        """Install a shader background rendered in WebGL behind the UI canvas, or
        clear it with ``None`` / a scene with no GLSL. A ``Shader`` (it ships
        GLSL like it ships HLSL for Windows) and a ``Scene(graph=)`` (sent as
        data, :meth:`_scene_message`) are handled; anything else clears to
        solid. A scene of one program goes as that program; one
        with passes or textures as its resolved graph (:meth:`_graph_message`),
        translated from its HLSL when it has no GLSL of its own."""
        self._background = background
        self._adopt_scene("background", background)
        self._send_background()

    def _send_background(self) -> None:
        if self._server is None:
            return
        scene = self._scene_message("background")
        if scene is not None:
            self._server.send(json.dumps(scene))
            return
        graph = self._graph_message()
        if graph is not None:
            self._server.send(json.dumps(graph))
            return
        prog = self._shader_program()
        if prog is None:
            self._server.send(json.dumps({"type": "background", "kind": "none"}))
            return
        self._server.send(json.dumps({
            "type": "background", "kind": "shader", "source": prog,
            **self._scene_settings(self._background),
        }))

    # --- foreground (a scene over everything) --------------------------------

    _foreground: Any = None
    _budget: "tuple[float, float]" = (0.25, 0.25)

    def set_foreground(self, scene: Any) -> None:
        """See ``Backend.set_foreground``: the client draws it on a canvas of
        its own over the UI and the post effect, cleared to transparent and
        composited premultiplied; it takes no pointer events. The same message
        as a background's, typed ``foreground``."""
        from ..background import Scene, Shader
        self._foreground = (scene if isinstance(scene, (Shader, Scene)) and not scene.is_noop
                            else None)
        self._adopt_scene("foreground", self._foreground)
        self._send_foreground()

    def set_scene_budget(self, background: float = 0.25, foreground: float = 0.25) -> None:
        """See ``Backend.set_scene_budget``: the client measures each scene
        against its share."""
        clamp = lambda v: min(1.0, max(0.01, float(v)))       # noqa: E731
        self._budget = (clamp(background), clamp(foreground))
        self._send_budget()

    def _send_foreground(self) -> None:
        if self._server is None:
            return
        scene = self._foreground
        message = self._scene_message("foreground")
        if message is not None:
            self._server.send(json.dumps(message))
            return
        message = self._build_graph_message(scene, "foreground") if scene is not None else None
        if message is None:
            prog = self._program_of(scene)
            message = ({"type": "foreground", "kind": "shader", "source": prog,
                        **self._scene_settings(scene)} if prog is not None
                       else {"type": "foreground", "kind": "none"})
        self._server.send(json.dumps(message))

    # --- Scene(graph=): a render graph run by the client ----------------------

    def _adopt_scene(self, layer: str, scene: Any) -> None:
        """Note the layer's scene: a new graph scene starts its parameters
        from its ``params``; anything else forgets them."""
        from ..background import Scene
        if (isinstance(scene, Scene) and scene.graph is not None and not scene.is_noop
                and self.capabilities.supports("scene_graph")):
            wire = self._scene_wire.get(layer)
            if wire is None or wire[0] is not scene:
                from ..gpu._runner import ParamState
                self._scene_state[layer] = ParamState(scene.graph.params, scene.params)
                self._scene_wire[layer] = (scene, None)
            return
        self._scene_state.pop(layer, None)
        self._scene_wire.pop(layer, None)

    def _scene_message(self, layer: str) -> "dict | None":
        """The layer's graph scene as the client's ``rgraph`` message, or None
        when the layer holds none (or its graph cannot be made: logged once,
        and the layer then shows nothing)."""
        entry = self._scene_wire.get(layer)
        if entry is None:
            return None
        scene, wire = entry
        if wire is None:
            from ..gpu import GpuError
            from ..gpu._wire import graph_message
            try:
                wire = graph_message(scene.graph, image_source=self._texture_source,
                                     blob_source=self._blob_source)
            except (GpuError, OSError) as e:
                logger.warning("%s scene not drawn: %s", layer, e)
                wire = False
            self._scene_wire[layer] = (scene, wire)
        if wire is False:
            return {"type": layer, "kind": "none"}
        state = self._scene_state[layer]
        values = {k: list(v) if isinstance(v, tuple) else v for k, v in state.target.items()}
        return {"type": layer, "kind": "rgraph", "graph": {**wire, "values": values},
                **self._scene_settings(scene)}

    def _blob_source(self, data: bytes) -> dict:
        """Where the client reads a graph's buffer or raw image: GET
        /image/<token>, the bytes as they are. Kept for the backend's life,
        as a scene's textures are, under one token per content."""
        import hashlib
        key = hashlib.sha256(data).hexdigest()
        with self._image_lock:
            token = self._blob_tokens.get(key)
            if token is None:
                token = self._blob_tokens[key] = secrets.token_urlsafe(18)
                self._blobs[token] = data
        return {"url": f"/image/{token}"}

    def set_scene_params(self, layer: str, transition: "float | None" = None,
                         **values: Any) -> None:
        """See ``Backend.set_scene_params``: checked here, then eased by the
        client, which runs the scene."""
        if layer not in ("background", "foreground"):
            raise ValueError(f"layer is background or foreground, not {layer!r}")
        from ..background import Scene
        scene = self._background if layer == "background" else self._foreground
        if not isinstance(scene, Scene):
            return
        if scene.graph is None:
            raise ValueError(f"the {layer} scene is a draw, which has no parameters")
        state = self._scene_state.get(layer)
        if state is None:
            return
        state.set(values, transition)
        if self._server is None:
            return
        sent = {k: list(state.target[k]) if isinstance(state.target[k], tuple)
                else state.target[k] for k in values}
        self._server.send(json.dumps({
            "type": "scene_params", "layer": layer, "values": sent,
            "transition": None if transition is None else max(0.0, float(transition)),
        }))

    def _send_budget(self) -> None:
        if self._server is None:
            return
        self._server.send(json.dumps({"type": "budget", "background": self._budget[0],
                                      "foreground": self._budget[1]}))

    def _scene_settings(self, bg: Any) -> dict:
        """What a client needs besides the program(s): the uniforms' values,
        the resolution and how the scene rests."""
        from ..background import Scene
        return {
            "speed": float(bg.speed),
            "opacity": float(bg.opacity),
            "ink": _rgba01(getattr(bg, "ink", None), (255, 255, 255)),
            # A Scene's default backdrop is the desktop renderers' (_metal_scene).
            "backdrop": _rgba01(bg.backdrop, (20, 20, 20) if isinstance(bg, Scene)
                                else (10, 10, 14)),
            "resolution_scale": float(bg.resolution_scale),
            "pixel_density": float(bg.pixel_density),
            "reduced_motion": self.reduced_motion,
            # What the scene rests as when the app goes idle (Shader.idle):
            # a client that parks the animation honours it.
            "idle": "fade" if bg.fades_when_idle else "freeze",
            "frame_rate": float(bg.frame_rate),
            # Whether the client may render it at a fraction of its scale
            # (Shader.adaptive_scale); a client that does not know it measures.
            "adaptive_scale": bool(getattr(bg, "adaptive_scale", True)),
        }

    def _shader_program(self) -> str | None:
        """The active shader's GLSL program, or None when nothing renders as a
        single program (no background, not a Shader, no ``source_glsl``, a
        no-op, or a scene with textures or passes - that one goes as a graph)."""
        from ..background import Shader

        return self._program_of(self._background)

    @staticmethod
    def _program_of(scene: Any) -> "str | None":
        """A scene's single GLSL program (see _shader_program), or None."""
        from ..background import Shader
        if isinstance(scene, Shader) and not scene.is_noop and not scene.textures and not scene.passes:
            return scene.program_glsl
        return None

    _graph_cache: "tuple[Any, bool, dict | None] | None" = None

    def _graph_message(self) -> "dict | None":
        """:meth:`_build_graph_message`, kept per background: has_wallpaper asks
        on every render, and building every pass's program is not free."""
        key = (self._background, self.reduced_motion)
        cache = self._graph_cache
        if cache is not None and cache[0] is key[0] and cache[1] == key[1]:
            return cache[2]
        message = self._build_graph_message()
        self._graph_cache = (key[0], key[1], message)
        return message

    def _build_graph_message(self, scene: Any = None, kind: str = "background") -> "dict | None":
        """The ``background`` message for a :class:`Shader` with passes or
        textures, in the GLSL pass form (``GLSL_PASS_PRELUDE``): every pass's
        program, the textures (:meth:`_texture_source`), the targets and the
        steps of ``_bg_graph.plan``. None for any other background, or for a
        graph that does not hold together (logged)."""
        from ..background import Shader
        from ._bg_graph import plan

        bg = self._background if kind == "background" else scene
        if not (isinstance(bg, Shader) and not bg.is_noop and (bg.passes or bg.textures)):
            return None
        glsl = bg.source_glsl or (_translated(bg.source_hlsl) if bg.source_hlsl else None)
        if not glsl:
            return None
        if glsl is not bg.source_glsl:
            from ..background import _copy_shader
            bg = _copy_shader(bg, source_glsl=glsl)
        resolved = plan(bg)
        if resolved.error:
            logger.warning("background shader not drawn: %s", resolved.error)
            return None
        programs: "list" = []
        index: "dict[tuple[str, bool, str], int]" = {}

        def step(s) -> dict:
            key = (s.entry, s.output is None, s.vertex)
            if key not in index:
                index[key] = len(programs)
                fragment = bg.pass_program_glsl(s.entry, s.output is None, mesh=bool(s.vertex))
                # A geometry pass (@preview) carries its vertex stage too.
                programs.append({"vertex": bg.pass_vertex_glsl(s.vertex), "fragment": fragment}
                                if s.vertex else fragment)
            out = {"program": index[key], "output": s.output, "entry": s.entry,
                   "inputs": [list(r) for r in s.inputs],
                   "params": list(s.params) + [0.0] * (4 - len(s.params))}
            if s.vertex:
                out.update(vertices=s.vertices, instances=s.instances,
                           primitive=s.primitive, blend=s.blend)
            if s.depth or s.clear:
                out.update(depth=s.depth, clear=s.clear)
            return out

        once = [step(s) for s in resolved.once]
        frame = [step(s) for s in resolved.frame]
        return {
            "type": kind, "kind": "graph",
            "programs": programs, "once": once, "frame": frame,
            "textures": [{**self._texture_source(str(t.path)), "srgb": bool(t.srgb),
                          "wrap_u": t.wrap_u, "wrap_v": t.wrap_v, "mipmaps": bool(t.mipmaps)}
                         for t in bg.textures],
            "targets": [{"scale": float(t.scale),
                         "size": list(t.size) if t.size is not None else None,
                         "format": t.format,
                         **({"depth": True} if getattr(t, "depth", False) else {})}
                        for t in resolved.targets],
            **self._scene_settings(bg),
        }

    def _texture_source(self, path: str) -> dict:
        """Where the client reads a scene's texture: a URL the page fetches
        like an image (GET /image/<token>), on a connection of its own. Its
        token is kept for the backend's life, never evicted with the images',
        so a reloaded page still finds the scene it is sent again."""
        with self._image_lock:
            token = self._texture_tokens.get(path)
            if token is None:
                token = self._texture_tokens[path] = secrets.token_urlsafe(18)
                self._texture_paths[token] = path
        return {"url": f"/image/{token}"}

    @property
    def has_wallpaper(self) -> bool:
        # True when a shader actually renders behind the UI, so a
        # reveal_mode="transparent" pane drops its fill to expose it.
        return (self._shader_program() is not None or self._graph_message() is not None
                or self._scene_wire.get("background", (None, False))[1] is not False)

    def _on_reduced_motion_changed(self) -> None:
        # Re-issue the background and post effect so the client freezes / resumes
        # their motion (a shader's clock, the effect's roll/flicker).
        self._send_background()
        self._send_post_effect()
        self._send_foreground()

    # --- post effect (CRT/phosphor look) -----------------------------------

    def set_post_effect(self, effect: Any) -> None:
        """Composite a full-screen CRT/phosphor effect over the frame (a WebGL
        post pass in the client), or clear it with ``None`` / a no-op effect."""
        self._post_effect = effect
        self._send_post_effect()

    def _send_post_effect(self) -> None:
        if self._server is None:
            return
        eff = self._post_effect
        if eff is None or eff.is_noop:
            self._server.send(json.dumps({"type": "posteffect", "on": False}))
            return
        # Reduced motion drops the self-driven fields (roll / flicker), keeping
        # the static look — the same split PostEffect.without_motion() defines,
        # so web matches macOS/Windows.
        if self.reduced_motion:
            eff = eff.without_motion()
        self._server.send(json.dumps({
            "type": "posteffect", "on": True,
            "tint": list(eff.tint[:3]) if eff.tint else None,
            "bloom": eff.bloom, "scanline": eff.scanline, "vignette": eff.vignette,
            "glow": eff.glow, "flicker": eff.flicker, "roll": eff.roll,
            # Drawn with the glyphs, not composited (PostEffect.drop_shadow): a
            # client that draws text itself applies it there.
            "drop_shadow": eff.drop_shadow,
        }))

    # --- text input / IME --------------------------------------------------

    def begin_text_input(self) -> None:
        # A text widget took focus: hand keyboard focus to the page's hidden
        # <input> so the OS IME composes there (the browser equivalent of
        # engaging NSTextInputClient).
        if self._server is not None:
            self._server.send(json.dumps({"type": "ime", "action": "begin"}))

    def end_text_input(self) -> None:
        if self._server is not None:
            self._server.send(json.dumps({"type": "ime", "action": "end"}))

    def request_text_input(self, x: float, y: float, hints: dict[str, Any] | None = None) -> None:
        """Position the hidden IME input at the focused field's caret (screen
        base units, possibly fractional), so the candidate window appears
        there rather than at the page origin."""
        if self._server is not None:
            self._server.send(json.dumps({
                "type": "ime", "action": "caret",
                "x": x * self._base_w, "y": y * self._base_h, "h": self._base_h,
            }))

    # --- animation ticks ---------------------------------------------------

    def request_animation_ticks(self, callback) -> None:
        with self._tick_lock:
            if callback not in self._tick_callbacks:
                self._tick_callbacks.append(callback)
            self._ensure_ticker()

    # 60 a second, as the desktop backends tick. It was 30, so a perpetual
    # animation would not saturate the socket and starve input; since frames
    # go through the sender thread, at most two in flight and a frame not yet
    # sent replaced by the newer one, the frames sent keep to what the link and
    # the page take, and they are pieces the page mostly holds already
    # (xefm#1034). Android ticks the same. Ticks waiting in the queue are
    # coalesced (_drain).
    _TICK_INTERVAL = 1 / 60.0

    def _ensure_ticker(self) -> None:
        # Under _tick_lock, which _tick_loop holds when it decides to exit and
        # clears _ticker: a ticker still alive but on its way out would
        # otherwise take no new callback, and the animation would freeze.
        if self._ticker is not None:
            return
        self._ticker = threading.Thread(target=self._tick_loop, daemon=True)
        self._ticker.start()

    def _tick_loop(self) -> None:
        # Enqueue a tick sentinel every _TICK_INTERVAL by the clock while
        # callbacks remain; the loop thread runs them (they re-render), so ticks
        # never touch the UI state off-thread. Exits once the list drains, and
        # is restarted on the next request_animation_ticks. A tick that comes
        # late does not bring the missed ones after it.
        due = time.monotonic()
        while not self._quit:
            with self._tick_lock:
                if not self._tick_callbacks:
                    self._ticker = None
                    return
            self._queue.put(_TICK)
            due += self._TICK_INTERVAL
            now = time.monotonic()
            if due <= now:
                due = now + self._TICK_INTERVAL
            time.sleep(due - now)

    def _stop_ticker(self) -> None:
        with self._tick_lock:
            self._tick_callbacks = []

    def _run_ticks(self) -> None:
        with self._tick_lock:
            callbacks = list(self._tick_callbacks)
        # Fault-isolated: a raising callback is logged and dropped rather than
        # aborting the frame with everything after it skipped.
        survivors = _run_tick_callbacks(callbacks)
        with self._tick_lock:
            # Keep only callbacks that survived and were not removed meanwhile.
            self._tick_callbacks = [cb for cb in self._tick_callbacks if cb in survivors]

    # --- incoming client messages -----------------------------------------

    def _on_connect(self) -> None:
        # A reconnected tab (a reload) starts with an empty image cache, a
        # default cursor, and no WebGL background, so forget what the previous
        # page was told and re-issue the background.
        self._last_frames.clear()   # nothing on its canvas: the next frame is whole
        self._forget_pieces(self._server)   # and no pieces kept
        self._sent_images.clear()
        self._pointer_shape = None
        self._send_background()
        self._send_post_effect()
        self._send_foreground()
        if self._budget != (0.25, 0.25):
            self._send_budget()

    def _on_message(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            return
        kind = msg.get("type")
        if kind == "defs_missing":
            # The page met a piece it does not hold: send them all again.
            self.call_on_main_thread(lambda: self._forget_pieces(self._server))
            return
        if kind == "resize":
            self._handle_resize(msg)
        elif kind == "key":
            event = translate_key(msg.get("key", ""), msg.get("mods", {}))
            if event is not None:
                self._queue.put(event)
        elif kind == "mouse":
            event = self._mouse_event(msg)
            if event is not None:
                self._queue.put(event)
        elif kind == "ime_preedit":
            # In-progress composition (marked text): the widget draws it, the
            # browser owns the candidate window. The browser reports the whole
            # preedit but not the highlighted clause, so target_start/end
            # collapse (a plain thin underline, no thick target rule).
            self._queue.put(Event(
                type=EventType.IME_COMPOSITION,
                hints={"preedit": msg.get("text", ""),
                       "caret": int(msg.get("caret", 0)),
                       "target_start": 0, "target_end": 0},
            ))
        elif kind == "ime_commit":
            text = msg.get("text", "")
            if text:
                # End composition, then deliver each committed character as a
                # KEY event through the shared contract helper — identical to
                # the macOS backend's insertText: path, so a committed glyph
                # inserts the same on every backend.
                self._queue.put(Event(type=EventType.IME_COMPOSITION,
                                      hints={"preedit": "", "caret": 0}))
                for ch in text:
                    self._queue.put(char_key_event(ch))

    def _handle_resize(self, msg: dict) -> None:
        w = float(msg.get("w", 0)) or 1.0
        h = float(msg.get("h", 0)) or 1.0
        new_px = (w, h)
        changed = new_px != self._canvas_px
        self._canvas_px = new_px
        first = not self._connected.is_set() and self._awaiting_connect
        self._connected.set()
        # Fire on any *pixel* size change, not just a whole-base-unit one: the
        # client resizes (and thereby clears) the canvas on every resize, so
        # without a re-render even a sub-cell resize leaves it black until the
        # next event. The first resize open() waited for is the connect
        # handshake (open()'s own first render() paints it), so it enqueues
        # nothing; one that comes after open() gave up is a resize.
        if not first and changed:
            self._queue.put(Event(type=EventType.RESIZE))

    def _mouse_event(self, msg: dict) -> Event | None:
        bx = float(msg.get("x", 0)) / self._base_w
        by = float(msg.get("y", 0)) / self._base_h
        mods = _modifier_names(msg.get("mods", {}))
        button = msg.get("button", "left")
        kind = msg.get("kind")
        if kind == "down":
            self._pressed_button = button
            return Event(EventType.MOUSE_DOWN, x=bx, y=by, button=button, modifiers=mods)
        if kind == "up":
            self._pressed_button = None
            return Event(EventType.MOUSE_UP, x=bx, y=by, button=button, modifiers=mods)
        if kind == "cancel":
            # The press stopped being one (a touch turned into a scroll or a
            # long press; the DOM's pointercancel). A release off the window,
            # so the Panel fires no click, flagged for a widget that tracks
            # its own gesture and must not read the clamped point as a move.
            if self._pressed_button is None:
                return None
            button, self._pressed_button = self._pressed_button, None
            return Event(EventType.MOUSE_UP, x=-1e6, y=-1e6, button=button,
                         modifiers=mods, hints={"cancel": True})
        if kind == "move":
            if self._pressed_button is not None:
                return Event(EventType.MOUSE_DRAG, x=bx, y=by,
                             button=self._pressed_button, modifiers=mods)
            return Event(EventType.MOUSE_MOVE, x=bx, y=by, modifiers=mods)
        if kind == "context_menu":
            # A touch screen's long press (Android's view sends it): a context
            # menu wanted here, for a widget that has one.
            return Event(EventType.CONTEXT_MENU, x=bx, y=by, modifiers=mods)
        if kind == "scroll":
            dy = float(msg.get("dy", 0.0))
            dx = float(msg.get("dx", 0.0))
            # Positive scroll = away/up; the browser's wheel deltaY is positive
            # downward, so invert. Precise (trackpad) deltas ride in hints as
            # base units for smooth scrolling.
            notch = -1 if dy > 0 else 1 if dy < 0 else 0
            return Event(
                EventType.MOUSE_SCROLL, x=bx, y=by, scroll=notch, modifiers=mods,
                hints={"scroll_units": -dy / self._base_h,
                       "scroll_units_x": -dx / self._base_w},
            )
        return None

    # --- event loop --------------------------------------------------------

    def _drain(self, first: Any, handler: EventHandler) -> None:
        """Handle ``first`` plus everything already queued behind it, in order,
        collapsing any number of animation ticks into a single re-render at the
        end. Under a perpetual animation the ticker keeps enqueuing ticks; if a
        render falls behind, the backlog collapses to one frame (drop stale
        frames) instead of rendering each and starving input."""
        handler = self._watch_handler(handler)
        items = [first]
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                break
        tick = False
        self._batch = items
        for i, item in enumerate(items):
            self._batch_at = i
            if item is _TICK:
                tick = True
            elif item is _WAKE:
                pass
            elif isinstance(item, _MainThreadCall):
                item.run(self)
            elif isinstance(item, Event):
                handler(item)
        self._batch = []
        if tick and not self._quit:
            self._run_ticks()

    def call_later(self, delay_seconds: float, callback: Callable[[], None]) -> Callable[[], None]:
        """A call queued with the events, as call_on_main_thread queues one:
        ``0`` now, behind the input already queued (Panel's frame put off
        behind input runs right after it), a delay from a timer thread at its
        deadline - not at the next animation tick, as the base class's
        fallback would. UI-thread-only."""
        self._assert_ui_thread("call_later")
        state = {"cancelled": False, "timer": None}

        def run() -> None:
            if not state["cancelled"]:
                state["cancelled"] = True
                callback()
        item = _MainThreadCall(run)
        if delay_seconds <= 0:
            self._queue.put(item)
        else:
            timer = threading.Timer(delay_seconds, self._queue.put, (item,))
            timer.daemon = True
            state["timer"] = timer
            timer.start()

        def cancel() -> None:
            self._assert_ui_thread("cancel (from call_later)")
            state["cancelled"] = True
            if state["timer"] is not None:
                state["timer"].cancel()
        return cancel

    def call_on_main_thread(self, callback: Callable[[], None]) -> None:
        """Run ``callback`` on the event-loop thread, in order with the events
        queued before it; wakes a loop blocked on the queue. Thread-safe."""
        self._queue.put(_MainThreadCall(callback))

    def input_pending(self) -> bool:
        """A key, mouse button, wheel or IME event is waiting: later in the
        batch _drain is handling, or still in the queue. Panel.render skips a
        frame the next event would replace. Pointer moves are left out, so a
        moving pointer does not starve the frame."""
        rest = self._batch[self._batch_at + 1:]
        with self._queue.mutex:
            rest = rest + list(self._queue.queue)
        for item in rest:
            if isinstance(item, tuple) and len(item) == 2:
                item = item[1]      # (window, event) on Android
            if isinstance(item, Event) and item.type in _INPUT_TYPES:
                return True
        return False

    def run_event_loop(self, handler: EventHandler) -> None:
        self._quit = False
        while not self._quit:
            try:
                first = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            self._drain(first, handler)

    def run_event_loop_iteration(self, handler: EventHandler, timeout_ms: int = 0) -> bool:
        if self._quit:
            return False
        try:
            first = self._queue.get(timeout=max(0.0, timeout_ms / 1000.0))
        except queue.Empty:
            return not self._quit
        self._drain(first, handler)
        return not self._quit

    def quit(self) -> None:
        self._quit = True
        self._queue.put(_WAKE)


# Loop control sentinels (identity-compared in the loop).
_TICK = object()
_WAKE = object()


class _MainThreadCall:
    """A call_on_main_thread callback, queued with the events."""

    __slots__ = ("callback",)

    def __init__(self, callback: Callable[[], None]) -> None:
        self.callback = callback

    def run(self, backend: "WebBackend") -> None:
        try:
            backend._watch_callback(self.callback, "main-thread call")()
        except Exception:   # noqa: BLE001 - one bad callback must not end the loop
            logger.exception("call_on_main_thread callback failed")

#: Where an op names its y: a page places a piece ``[id, dy]`` by moving it
#: down ``dy`` px (client.js and PocketView translate the canvas instead).
_OP_Y = {"fill": 2, "box": 2, "rrect": 2, "check": 2, "chevron": 2, "polyline": 2,
         "dim": 2, "shadow": 2,
         "sbar": 2, "clip": 2, "text": 2, "gtext": 3, "img": 7}


class FramePieces:
    """What a page does with the pieces (_frame_parts), in Python: the
    reference the page and PocketView follow, and what tests read frames
    through. Feed it each message in order."""

    def __init__(self) -> None:
        self.pieces: dict = {}

    def take(self, msg: dict) -> "dict | None":
        """Keep a ``defs`` message's pieces; return a ``frame`` message with
        its pieces put together as ``"ops"``; None for anything else."""
        kind = msg.get("type")
        if kind == "defs":
            if msg.get("reset"):
                self.pieces.clear()
            for pid, ops in msg.get("defs", []):
                self.pieces[pid] = ops
            return None
        if kind != "frame" or "list" not in msg:
            return None
        temp = {pid: ops for pid, ops in msg.get("tdefs", [])}
        ops: list = []
        for entry in msg["list"]:
            pid, dy = (entry, 0) if isinstance(entry, int) else entry
            for op in temp.get(pid) if pid < 0 else self.pieces[pid]:
                if dy and op[0] in _OP_Y:
                    op = list(op)
                    i = _OP_Y[op[0]]
                    op[i] = round(op[i] + dy, 2)
                ops.append(op)
        out = dict(msg)
        out["ops"] = ops
        return out


#: What input_pending counts as waiting input.
_INPUT_TYPES = frozenset({EventType.KEY, EventType.MOUSE_DOWN, EventType.MOUSE_UP,
                          EventType.MOUSE_SCROLL, EventType.IME_COMPOSITION})
