"""Android backend (prototype, XeFM Pocket Phase 0 - crftwr/xefm#1059).

The web backend's shape with the browser replaced by an Android View: Python
keeps the display list and does every base-unit -> pixel and font decision
(:class:`~puikit.backends.web_backend.WebBackend`), and a Kotlin replayer paints
the resulting ops on an ``android.graphics.Canvas``. Only the transport differs:

- frames go out through ``bridge.onMessage(json)``, a method of a JVM object the
  app hands in (Chaquopy makes it callable from Python);
- input comes back as the same normalized JSON messages ``client.js`` sends,
  through :meth:`AndroidBackend.deliver`, called from the Android main thread.

The Kotlin half lives with the app for now; it moves into PuiKit once the shape
settles (as ``web/client.js`` lives with the web backend).

Coordinates are in density-independent pixels (dp), which play the role of CSS
pixels here: the View scales its canvas by the display density.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import queue
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Any

from ..backend import CapabilityNotSupported, DeviceScreen, WindowHandle, WindowStyle
from ..capability import CapabilityProfile
from ..event import Event, EventType
from ..gamepad import GamepadMap
from .web_backend import (_BROWSER_IMAGE_FORMATS, _FONT_DIR, _TICK, _WAKE, PROFILE_WEB, WebBackend,
                          _asset_id, _encode_raster, _modifier_names, _rgba01, translate_key)

PROFILE_ANDROID = CapabilityProfile(
    {
        **PROFILE_WEB,
        # A shader background: the app runs the scene's GLSL ES 3.00 program (the
        # one the web backend ships) on an OpenGL ES 3 surface behind the main
        # window. Textures and passes are not bound, as on the web.
        "background_shader": True,
        # set_post_effect: the app draws the main window into a texture and
        # composites the web client's CRT pass over it and the background.
        "post_effects": True,
        "ime": False,
        "hover": False,
        "pointer_shape": False,
        # open_url hands a URL or a file to another app (an intent).
        "os_open": True,
        "system_notifications": True,
        "touch": True,
        "virtual_keyboard": True,
        "gamepad": True,
        # create_window() opens a surface on the secondary display (an Android
        # Presentation) - the bottom screen of a dual-screen handheld - or,
        # on a single screen, docks it along the bottom of the main one.
        "multi_window": True,
    }
)

logger = logging.getLogger(__name__)


@functools.lru_cache(maxsize=8)
def _translated(hlsl: str) -> str:
    """A scene with passes and no ``source_glsl`` runs here as its HLSL
    respelled (``glsl_from_hlsl``), translated once per source."""
    from ..background import glsl_from_hlsl
    return glsl_from_hlsl(hlsl)

_ANDROID_IMAGE_FORMATS = frozenset(_BROWSER_IMAGE_FORMATS) - {".svg", ".ico", ".cur"}

#: Where known dual-screen models' screens sit (device_screens' ``position``).
#: Android says nothing about it - the default display is the top screen on
#: some devices and the bottom one on others - so, as a terminal emulator is
#: told by its TERM_PROGRAM, a model is told by Build.MANUFACTURER and
#: Build.MODEL (lowercase). Each entry names the screens by the app's ids for
#: them: "default" (display 0) and "other". Add a model only after checking
#: it on the device itself.
_SCREEN_POSITIONS: dict[tuple[str, str], dict[str, str]] = {}



class _BridgeTransport:
    """Stands in for the web backend's ``WebServer``: the only two calls the
    backend makes on its transport are ``send`` and ``close``."""

    def __init__(self, bridge: Any):
        self._bridge = bridge

    def send(self, text: str) -> None:
        self._bridge.onMessage(text)

    def close(self) -> None:
        pass


class _Surface:
    """The main window's parked per-surface state (a window handle carries its
    own copy of the same four fields)."""

    def __init__(self) -> None:
        self.back: list[tuple] = []
        self.canvas_px: tuple[float, float] | None = None
        self.transport: Any = None
        self.pending_key_t: float | None = None


class AndroidWindowHandle(WindowHandle):
    """A secondary surface: a View on another display, with its own display
    list, size and transport. The backend swaps these in while the window is
    the render target (:meth:`AndroidBackend._window_scope`)."""

    def __init__(self, backend: "AndroidBackend", window_id: str, bridge: Any):
        self._backend = backend
        self.window_id = window_id
        self.transport = _BridgeTransport(bridge)
        self.back: list[tuple] = []
        self.canvas_px: tuple[float, float] | None = None
        self.pending_key_t: float | None = None
        self.sized = threading.Event()
        self.activates = True
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.transport.send(json.dumps({"type": "close"}))
            self._backend._windows.pop(self.window_id, None)

    @property
    def closed(self) -> bool:
        return self._closed

    def update_platform_options(self, platform_options=None) -> None:
        """``{"android": {"display": ...}}`` as :meth:`AndroidBackend.create_window`
        takes it: the window moves - to the other screen, or docked under the
        main one. The surface is opened again where it now goes and the old
        one closed; this handle, its Panel and ``on_event`` stay, the next
        render sends everything again, and a RESIZE follows."""
        self._backend._replace_surface(self, platform_options)

    def resize_to_px(self, w: float, h: float) -> None:
        """A window docked under the main screen takes ``h`` (dp) of it; one
        on a screen of its own fills that screen and ignores this."""
        self.transport.send(json.dumps({"type": "resize_to", "w": float(w), "h": float(h)}))

    @property
    def size_units(self) -> tuple[float, float]:
        if self.canvas_px is None:
            return (0.0, 0.0)
        b = self._backend
        return (self.canvas_px[0] / b._base_w, self.canvas_px[1] / b._base_h)


_default_bridge: Any = None
_current: "AndroidBackend | None" = None


def set_bridge(bridge: Any) -> None:
    """Register the app's bridge for backends created without one.

    The Android app's launcher calls this before handing control to the
    Python app, so an app that picks its backend by name -
    ``create_backend("android")`` or the ``"gui"`` alias - needs no
    Android-specific argument."""
    global _default_bridge
    _default_bridge = bridge


def deliver(text: str, window_id: str | None = None) -> None:
    """Hand an input message to the backend most recently created - the
    entry point for the app's Kotlin side, which knows windows by id but not
    the Python objects behind them. Dropped while no backend exists yet."""
    backend = _current
    if backend is not None:
        backend.deliver(text, window_id)


class AndroidBackend(WebBackend):
    PROFILE = PROFILE_ANDROID

    def __init__(self, bridge: Any = None, width: int = 80, height: int = 24, *,
                 style: WindowStyle | None = None, frame_autosave_name: str | None = None,
                 **kwargs: Any):
        # style / frame_autosave_name: what an app passes the "gui" alias for a
        # desktop window. Accepted and ignored, as the window-style contract
        # asks of a backend without the capability: an Android window has no
        # frame to style and no position to restore.
        kwargs.setdefault("open_browser", False)
        super().__init__(width=width, height=height, **kwargs)
        if bridge is None:
            bridge = _default_bridge
        if bridge is None:
            raise RuntimeError("AndroidBackend needs the app's bridge: pass bridge= or call set_bridge() first")
        self._bridge = bridge
        global _current
        _current = self
        # uptimeMillis of the newest key not yet drawn, carried on the next
        # frame so the View can log key-to-draw latency (Phase 0 measurement).
        self._pending_key_t: float | None = None
        #: Gamepad buttons: Android button name -> physical position -> key
        #: (puikit.gamepad), with the held gamepad modifiers; set_gamepad
        #: puts another map here.
        self.gamepad = GamepadMap()
        self._windows: dict[str, AndroidWindowHandle] = {}
        # The main window's per-surface state while a secondary window is the
        # render target (see _window_scope); None in _active is the main window.
        self._main_surface = _Surface()
        self._active: AndroidWindowHandle | None = None

    @property
    def font_dir(self) -> str:
        """Where the bundled font files live; the View loads the same files."""
        return _FONT_DIR

    # --- lifecycle ---------------------------------------------------------

    def open(self) -> None:
        self._note_ui_thread()
        self._quit = False
        self._server = _BridgeTransport(self._bridge)  # type: ignore[assignment]
        self._main_surface.transport = self._server
        self._on_connect()
        # The View answers with a "resize" carrying its size in dp; wait for it
        # so the first render() lays out for the real surface.
        self._bridge.onMessage(json.dumps({"type": "hello", "font_dir": _FONT_DIR}))
        self._connected.wait(timeout=15.0)

    # --- input -------------------------------------------------------------

    def deliver(self, text: str, window_id: str | None = None) -> None:
        """Hand one input message from a View to the backend. Thread-safe: it
        only parses and enqueues. ``window_id`` names a secondary window; None
        is the main window."""
        if window_id is None or window_id == "main":
            self._on_message(text)
            return
        window = self._windows.get(window_id)
        if window is not None:
            self._on_window_message(window, text)

    # --- secondary windows -------------------------------------------------

    #: Accepted values of create_window's ``display``.
    WINDOW_DISPLAYS = (None, "secondary", "main")

    PLATFORM_NAME = "android"

    def create_window(self, width: int, height: int, title: str = "",
                      style: WindowStyle | None = None, *,
                      platform_options=None) -> WindowHandle:
        """Open a secondary window: on a dual-screen device, the other screen.

        Left to itself the window goes where a second window best fits the
        device, so an app calls ``create_window`` the same everywhere. The one
        Android option, in ``platform_options={"android": {"display": ...}}``,
        says which screen:

        - ``None`` (default): the secondary (presentation) display when the
          device has one; otherwise docked along the bottom of the main
          screen, ``height`` base units tall, the main window giving up that
          much room.
        - ``"secondary"``: only on a secondary display;
          :class:`CapabilityNotSupported` without one.
        - ``"main"``: docked on the main screen even when a secondary display
          exists.

        ``width`` is ignored on Android: a window takes its display's (or the
        main screen's) full width, and ``title`` has no frame to go in. Of
        ``style``, ``activates=False`` is honored: the window never takes
        keyboard focus (touch still reaches it), so keys keep going to the main
        window - a touch control surface on the other screen.
        """
        self._assert_ui_thread("create_window")
        display = self._own_platform_options(platform_options, ("display",)).get("display")
        if display not in self.WINDOW_DISPLAYS:
            raise ValueError(f"display must be one of {self.WINDOW_DISPLAYS!r}, not {display!r}")
        window_id = f"w{len(self._windows) + 1}"
        activates = style.activates if style is not None else True
        spec = {"display": display, "h": height * self._base_h, "focusable": bool(activates)}
        bridge = self._bridge.openWindow(window_id, json.dumps(spec))
        if bridge is None:
            raise CapabilityNotSupported("multi_window")
        window = AndroidWindowHandle(self, window_id, bridge)
        window.activates = bool(activates)
        self._windows[window_id] = window
        window.transport.send(json.dumps({"type": "hello", "font_dir": _FONT_DIR}))
        window.sized.wait(timeout=15.0)
        window._height = height
        return window

    def _replace_surface(self, window: "AndroidWindowHandle", platform_options) -> None:
        """WindowHandle.update_platform_options: a new surface where the
        window now goes, under the same id and handle."""
        self._assert_ui_thread("update_platform_options")
        display = self._own_platform_options(platform_options, ("display",)).get("display")
        if display not in self.WINDOW_DISPLAYS:
            raise ValueError(f"display must be one of {self.WINDOW_DISPLAYS!r}, not {display!r}")
        if window.closed:
            return
        spec = {"display": display, "h": getattr(window, "_height", 0) * self._base_h,
                "focusable": bool(window.activates)}
        # The old surface goes first, so the new one never stacks on it.
        window.transport.send(json.dumps({"type": "close"}))
        bridge = self._bridge.openWindow(window.window_id, json.dumps(spec))
        if bridge is None:
            raise CapabilityNotSupported("multi_window")
        window.transport = _BridgeTransport(bridge)
        window.back = []
        window.canvas_px = None
        window.sized.clear()
        # The new View knows no image yet: every asset is told again.
        self._sent_images.clear()
        window.transport.send(json.dumps({"type": "hello", "font_dir": _FONT_DIR}))
        window.sized.wait(timeout=15.0)
        self._queue.put((window, Event(type=EventType.RESIZE)))

    def _on_window_message(self, window: AndroidWindowHandle, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            return
        kind = msg.get("type")
        event: Event | None = None
        if kind == "resize":
            new_px = (float(msg.get("w", 0)) or 1.0, float(msg.get("h", 0)) or 1.0)
            changed = new_px != window.canvas_px
            window.canvas_px = new_px
            if not window.sized.is_set():
                window.sized.set()
                return
            if changed:
                event = Event(type=EventType.RESIZE)
        elif kind in ("key", "gamepad"):
            if not window.activates:
                # A window that takes no keyboard focus passes keys on to the
                # main window (the platform may still have sent it some).
                self._on_message(text)
                return
            if "t" in msg:
                window.pending_key_t = float(msg["t"])
            event = self._key_event(msg)
        elif kind == "mouse":
            event = self._mouse_event(msg)
        if event is not None:
            self._queue.put((window, event))

    @contextmanager
    def _window_scope(self, window: WindowHandle | None):
        """Make ``window`` (None: the main window) the render target. The web
        backend keeps one surface's state in ``_back`` / ``_canvas_px`` /
        ``_server`` / ``_pending_key_t``; each surface's copy lives in its
        :class:`_Surface` while another one is active, and is swapped in here."""
        target = window if isinstance(window, AndroidWindowHandle) else None
        previous = self._active
        if target is previous:
            yield
            return
        self._park(previous)
        self._load(target)
        try:
            yield
        finally:
            self._park(target)
            self._load(previous)

    def _surface(self, window: "AndroidWindowHandle | None") -> Any:
        return self._main_surface if window is None else window

    def _park(self, window: "AndroidWindowHandle | None") -> None:
        s = self._surface(window)
        s.back, s.pending_key_t = self._back, self._pending_key_t

    def _load(self, window: "AndroidWindowHandle | None") -> None:
        s = self._surface(window)
        self._back, self._pending_key_t = s.back, s.pending_key_t
        self._canvas_px = s.canvas_px
        self._server = s.transport  # type: ignore[assignment]
        self._active = window

    def _handle_resize(self, msg: dict) -> None:
        # The web backend's resize, but recorded on the main surface: it
        # arrives on the input thread, possibly while a secondary window is the
        # render target, whose live size must not be overwritten.
        new_px = (float(msg.get("w", 0)) or 1.0, float(msg.get("h", 0)) or 1.0)
        changed = new_px != self._main_surface.canvas_px
        self._main_surface.canvas_px = new_px
        if self._active is None:
            self._canvas_px = new_px
        first = not self._connected.is_set()
        self._connected.set()
        if not first and changed:
            self._queue.put(Event(type=EventType.RESIZE))

    def _drain(self, first: Any, handler: Any) -> None:
        """The web backend's drain, plus (window, event) pairs routed to that
        window's on_event (a bound Panel scopes its own dispatch + render)."""
        handler = self._watch_handler(handler)
        items = [first]
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                break
        tick = False
        for item in items:
            if item is _TICK:
                tick = True
            elif item is _WAKE:
                pass
            elif isinstance(item, Event):
                handler(item)
            elif isinstance(item, tuple) and len(item) == 2:
                window, event = item
                if window.on_event is not None and not window.closed:
                    window.on_event(event)
        if tick and not self._quit:
            self._run_ticks()

    def _on_message(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            return
        if msg.get("type") in ("key", "gamepad"):
            if "t" in msg:
                self._pending_key_t = float(msg["t"])
            event = self._key_event(msg)
            if event is not None:
                self._queue.put(event)
            return
        if msg.get("type") == "displays":
            # Each screen's size in dp, the main one first (the app reports
            # them at start and when one comes or goes). A change after the
            # first report is a RESIZE, so the app can lay itself out again.
            screens = [(float(w), float(h)) for w, h in msg.get("screens", [])]
            changed = bool(self._screens) and screens != self._screens
            self._screens = screens
            # Every screen with its id and physical size (device_screens).
            self._device = msg.get("device") or {}
            if changed:
                self._queue.put(Event(type=EventType.RESIZE))
            return
        if msg.get("type") == "hardware_keyboard":
            present = bool(msg.get("present"))
            changed = self._hw_keyboard is not None and present != self._hw_keyboard
            self._hw_keyboard = present
            if changed:
                self._queue.put(Event(type=EventType.RESIZE))
            return
        if msg.get("type") == "notification_clicked":
            callback = getattr(self, "_notify_click", None)
            if callback is not None:
                self.call_later(0, callback)  # on the UI thread
            return
        if msg.get("type") == "visibility":
            # The activity started or stopped (Back, Home, another app).
            self._main_visible = bool(msg.get("visible", True))
            return
        super()._on_message(text)

    # --- the main window's visibility -----------------------------------------
    # On Android the main window is the activity: hiding it sends the task to
    # the back, as the platform's own Back does at an app's root (the app
    # keeps running; the launcher or Recents brings it back).

    _main_visible = True
    _screens: list[tuple[float, float]] = []

    # --- the platform: other apps, the clipboard, notifications, the IME -----

    def open_url(self, url: str) -> bool:
        """Hand ``url`` - a link, or a file path - to the app Android picks
        (an intent; a file goes through the app's FileProvider)."""
        self._bridge.onMessage(json.dumps({"type": "open_url", "url": url}))
        return True

    def get_clipboard(self) -> str:
        try:
            return str(self._bridge.getClipboard() or "")
        except Exception:  # an app bridge without the call
            return super().get_clipboard()

    def set_clipboard(self, text: str) -> None:
        super().set_clipboard(text)
        self._bridge.onMessage(json.dumps({"type": "clipboard", "text": text}))

    def post_notification(self, title: str, text: str = "", on_click=None) -> bool:
        """An Android notification; a tap on it brings the app forward
        (``on_click`` runs then)."""
        self._notify_click = on_click
        self._bridge.onMessage(json.dumps({"type": "notify", "title": title, "text": text}))
        return True

    def set_soft_keyboard(self, visible: bool) -> None:
        self._bridge.onMessage(json.dumps({"type": "soft_keyboard", "visible": bool(visible)}))

    _device: dict = {}

    def device_screens(self) -> list:
        """Every screen, the main window's first, as the app reports them:
        ids "default" (display 0) and "other", ``position`` from
        :data:`_SCREEN_POSITIONS` for a known model."""
        info = self._device
        model = (str(info.get("manufacturer", "")).lower(), str(info.get("model", "")).lower())
        positions = _SCREEN_POSITIONS.get(model, {})
        found = []
        for d in info.get("screens", []):
            inches = d.get("inches")
            found.append(DeviceScreen(
                id=str(d["id"]), size=(float(d["w"]), float(d["h"])),
                inches=(float(inches[0]), float(inches[1])) if inches else None,
                position=positions.get(str(d["id"])), main=bool(d.get("main"))))
        found.sort(key=lambda s: not s.main)
        return found

    def _update_main_platform_options(self, platform_options) -> None:
        """``main_window.update_platform_options``: the main window's one
        Android option, ``{"android": {"screen": id}}``, moves it - the
        activity - to that screen (an id from :meth:`device_screens`). A
        secondary window stays where it is until it is told otherwise (its
        own ``update_platform_options``); ``screen_frames()`` then reports
        the screens with the new main one first, and a RESIZE follows."""
        screen = self._own_platform_options(platform_options, ("screen",)).get("screen")
        if screen is None:
            return
        known = {s.id for s in self.device_screens()}
        if known and screen not in known:
            raise ValueError(f"screen must be one of {sorted(known)!r}, not {screen!r}")
        self._bridge.onMessage(json.dumps({"type": "place_main", "screen": str(screen)}))

    _hw_keyboard: bool | None = None

    def hardware_keyboard(self) -> bool | None:
        return self._hw_keyboard

    _work: dict = {}
    _work_seq = 0

    def begin_background_work(self, label: str = "") -> Any:
        """A foreground service while any work is under way, so Android does
        not stop the app when it goes out of sight; ``label`` is its
        notification's text."""
        self._work_seq += 1
        token = self._work_seq
        self._work = {**self._work, token: label}
        self._send_work()
        return token

    def end_background_work(self, token: Any) -> None:
        if token in self._work:
            self._work = {k: v for k, v in self._work.items() if k != token}
            self._send_work()

    def _send_work(self) -> None:
        labels = [label for label in self._work.values() if label]
        self._bridge.onMessage(json.dumps({"type": "background_work",
                                           "active": bool(self._work),
                                           "text": labels[-1] if labels else ""}))

    def screen_frames(self) -> list:
        """[(frame, visible_frame)] per screen, main screen first, in dp: the
        main screen at the origin and each other one to its right (Android
        gives screens no relative position)."""
        frames, x = [], 0.0
        for w, h in self._screens:
            frames.append(((x, 0.0, w, h), (x, 0.0, w, h)))
            x += w
        return frames

    def _hide_main_window(self) -> None:
        self._main_visible = False
        self._bridge.onMessage(json.dumps({"type": "hide"}))

    def _is_main_window_visible(self) -> bool:
        return self._main_visible

    def _send_background(self) -> None:
        """The background belongs to the main window: sent on its transport
        even when a secondary window is the render target. A scene with passes
        or textures goes as its resolved graph (:meth:`_graph_message`); one
        that is a single GLSL program goes the web backend's way."""
        with self._window_scope(None):
            message = self._graph_message()
            if message is None:
                super()._send_background()
            else:
                self._server.send(json.dumps(message))

    def _send_post_effect(self) -> None:
        """The main window's, like the background (see _send_background)."""
        with self._window_scope(None):
            super()._send_post_effect()

    def _shader_program(self) -> "str | None":
        # A scene with passes or textures renders here too (see _graph_message),
        # so has_wallpaper is true for it as well.
        if self._graph_message() is not None:
            return "graph"
        return super()._shader_program()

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

    def _build_graph_message(self) -> "dict | None":
        """The ``background`` message for a :class:`Shader` with passes or
        textures and a ``source_glsl`` in the pass form (``GLSL_PASS_PRELUDE``):
        every pass's program, the textures (by path, decoded by the app), the
        targets and the steps of ``_bg_graph.plan``. None for any other
        background, or for a graph that does not hold together (logged)."""
        from ..background import Shader
        from ._bg_graph import plan

        bg = self._background
        if not (isinstance(bg, Shader) and not bg.is_noop and (bg.passes or bg.textures)):
            return None
        glsl = bg.source_glsl or (_translated(bg.source_hlsl) if bg.source_hlsl else None)
        if not glsl:
            return None
        if glsl is not bg.source_glsl:
            from dataclasses import replace
            bg = replace(bg, source_glsl=glsl)
        resolved = plan(bg)
        if resolved.error:
            logger.warning("background shader not drawn: %s", resolved.error)
            return None
        programs: "list[str]" = []
        index: "dict[tuple[str, bool], int]" = {}

        def step(s) -> dict:
            key = (s.entry, s.output is None)
            if key not in index:
                index[key] = len(programs)
                programs.append(bg.pass_program_glsl(s.entry, s.output is None))
            return {"program": index[key], "output": s.output,
                    "inputs": [list(r) for r in s.inputs],
                    "params": list(s.params) + [0.0] * (4 - len(s.params))}

        once = [step(s) for s in resolved.once]
        frame = [step(s) for s in resolved.frame]
        return {
            "type": "background", "kind": "graph",
            "programs": programs, "once": once, "frame": frame,
            "textures": [{"path": str(t.path), "srgb": bool(t.srgb), "wrap_u": t.wrap_u,
                          "wrap_v": t.wrap_v, "mipmaps": bool(t.mipmaps)}
                         for t in bg.textures],
            "targets": [{"scale": float(t.scale),
                         "size": list(t.size) if t.size is not None else None,
                         "format": t.format} for t in resolved.targets],
            "speed": float(bg.speed),
            "opacity": float(bg.opacity),
            "ink": _rgba01(bg.ink, (255, 255, 255)),
            "backdrop": _rgba01(bg.backdrop, (10, 10, 14)),
            "resolution_scale": float(bg.resolution_scale),
            "pixel_density": float(bg.pixel_density),
            "reduced_motion": self.reduced_motion,
            "idle": "fade" if bg.fades_when_idle else "freeze",
            "frame_rate": float(bg.frame_rate),
        }

    def _key_event(self, msg: dict) -> Event | None:
        """A ``key`` message (a keyboard key, by its browser name) or a
        ``gamepad`` one (a button by its Android name - ``"a"``, ``"l1"``,
        ``"dpad_down"`` - going down, or up with ``"up": true``) as a KEY
        event, or None.

        A gamepad button goes through :attr:`gamepad`: layout, then the key
        table, with its modifiers (L1 / R1 unless ``set_gamepad`` chose
        others) held as gamepad modifiers. What comes out is a
        keyboard key (``enter``, ``pagedown``) or, for a combination the table
        does not list, the position itself with the held gamepad modifiers in
        ``modifiers`` beside any keyboard ones (``dpad_left`` + ``l1``). Its
        position rides in ``hints["gamepad"]``."""
        mods = msg.get("mods", {})
        if msg.get("type") != "gamepad":
            return translate_key(msg.get("key", ""), mods)
        button = str(msg.get("button", ""))
        if msg.get("up"):
            pressed = self.gamepad.release(button)
        else:
            pressed = self.gamepad.press(button)
        if pressed is None:
            return None
        key, held = pressed
        return Event(type=EventType.KEY, key=key, modifiers=_modifier_names(mods) | held,
                     hints={"gamepad": self.gamepad.position(button)})

    # --- images ------------------------------------------------------------

    def image_formats(self) -> frozenset[str]:
        """What Android's decoders read from a file (ImageDecoder, API 28+):
        the browser list minus the vector and icon formats."""
        return _ANDROID_IMAGE_FORMATS

    def _ensure_image(self, source: Any) -> None:
        """Tell the View, once per asset id, which file holds an image. It
        decodes the file on a thread of its own and redraws when it has it;
        the views share one cache, so one message serves every window.

        A path goes as it is. A RasterImage is encoded to a file first, on a
        worker thread, so neither decoding nor encoding happens on the UI
        thread; until it lands the frame draws nothing in its place."""
        from ..image import is_raster

        asset = _asset_id(source)
        if asset in self._sent_images:
            return
        self._sent_images.add(asset)
        transport = _BridgeTransport(self._bridge)
        if not is_raster(source):
            transport.send(json.dumps({"type": "asset", "id": asset, "path": str(source)}))
            return

        def encode() -> None:
            encoded = _encode_raster(source)
            if encoded is None:
                return
            data, mime = encoded
            suffix = ".png" if mime == "image/png" else ".jpg"
            fd, path = tempfile.mkstemp(prefix="puikit-raster-", suffix=suffix)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            transport.send(json.dumps({"type": "asset", "id": asset, "path": path, "temp": True}))

        threading.Thread(target=encode, name="puikit-raster-encode", daemon=True).start()

    # --- output ------------------------------------------------------------

    def present(self) -> None:
        frame, self._back = self._back, []
        server = self._server
        if server is None:
            return
        # The View must hold every image this frame draws before the frame
        # names it (sent once per distinct source; see _ensure_image).
        for cmd in frame:
            if cmd[0] == "image":
                self._ensure_image(cmd[3])
        t0 = time.perf_counter()
        ops = self._serialize(frame)
        w, h = self._canvas_px or (
            self._initial_size[0] * self._base_w,
            self._initial_size[1] * self._base_h,
        )
        msg: dict[str, Any] = {"type": "frame", "w": w, "h": h, "ops": ops,
                               "ser_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
        if self._pending_key_t is not None:
            msg["key_t"] = self._pending_key_t
            self._pending_key_t = None
        server.send(json.dumps(msg))
