"""Backend interface definition.

A Backend turns drawing intents into actual output and native input into
Event objects. Core primitives must be implemented by every backend;
extended primitives are optional and the Panel layer provides fallbacks
based on the backend's CapabilityProfile.
"""

from __future__ import annotations

from .clipboard import ClipboardFiles  # noqa: F401 — the file clipboard's type

import logging
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import IntFlag
from typing import TYPE_CHECKING, Any

from . import _watchdog
from ._deprecation import warn_deprecated
from .capability import CapabilityProfile
from .event import Event
from .font import Font, FontMetrics

if TYPE_CHECKING:
    from .background import Scene, Shader, Wallpaper
    from .posteffect import PostEffect


class TextAttribute(IntFlag):
    NORMAL = 0
    BOLD = 1
    UNDERLINE = 2
    REVERSE = 4
    DIM = 8
    BLINK = 16
    ITALIC = 32
    STRIKETHROUGH = 64
    # A heavier underline, used to mark the IME conversion clause currently
    # selected for editing (the "target clause" cycled with left/right) apart
    # from the rest of the composition's thin underline. Callers set it
    # alongside UNDERLINE, so backends that can't draw a thick rule (the text
    # grid) still render a plain underline from the UNDERLINE bit and simply
    # ignore this one.
    UNDERLINE_THICK = 128


# RGB, or RGBA with a 4th alpha channel (0-255 per channel; alpha 255 = opaque,
# a 3-tuple is implicitly opaque). Transparency-capable backends composite an
# RGBA color per pixel; others have the Panel layer flatten it over the pane
# background to an opaque RGB before it reaches the backend.
Color = tuple[int, int, int] | tuple[int, int, int, int]


#: A fully-transparent background (RGBA, alpha 0). Text drawn with this as its
#: ``bg`` renders its glyphs only — no background fill — on transparency-capable
#: backends, so it composites over whatever was already drawn beneath it (e.g. a
#: cursor outline that must stay unbroken). Because it is not ``None``, the Panel
#: style resolver leaves it in place instead of inheriting the pane background;
#: backends without per-pixel transparency have that resolver flatten it back to
#: the pane background (an opaque approximation) before it reaches them.
TRANSPARENT: "Color" = (0, 0, 0, 0)


def is_transparent(color: "Color | None") -> bool:
    """True when ``color`` is a fully-transparent RGBA (alpha 0), i.e. a request
    to paint no background at all — distinct from ``None`` (inherit the pane's)."""
    return color is not None and len(color) == 4 and color[3] == 0


@dataclass(frozen=True)
class Style:
    fg: Color | None = None
    bg: Color | None = None
    attr: TextAttribute = TextAttribute.NORMAL
    # Optional font for text. None -> the backend's base monospaced grid font,
    # so every existing widget renders unchanged. A `fonts`-capable backend
    # renders a real face/size/weight/slant (proportional when monospace=False);
    # backends without `fonts` have the Panel fold weight/slant into `attr` and
    # drop the rest (see docs/font_system.md §6).
    font: Font | None = None
    # Color of the rule drawn for UNDERLINE / UNDERLINE_THICK, independent of the
    # text color. None (the default) draws it in `fg`, which is what every
    # underline did before this field existed. Only read when an underline
    # attribute is set.
    #
    # It is a HINT, not a guarantee, and it degrades in one direction only: a
    # backend that cannot color a rule separately still draws the underline, in
    # `fg`. The VT backend emits SGR 58 in the sub-parameter form
    # (`58:2::r:g:b`), and only to a terminal known to implement colored
    # underlines — one that cannot even parse the sub-parameter may abandon the
    # whole sequence at the first colon and lose the underline with it, which is
    # a cue lost rather than a color
    # (`vt_backend._supports_underline_color`). Honored by `VTBackend`,
    # `MacOSBackend` and `WindowsBackend`; ignored by the curses and web backends.
    underline_color: Color | None = None

    # A Style is a key everywhere a frame is drawn - every text run's resolve
    # is memoized by it, a display list is compared by it - and a frozen
    # dataclass hashes and compares by walking its fields in Python on every
    # call. It never changes, so its hash is worked out once, and an object
    # is equal to itself without a look at its fields.
    def __hash__(self) -> int:
        h = self.__dict__.get("_hash")
        if h is None:
            h = hash((self.fg, self.bg, self.attr, self.font, self.underline_color))
            object.__setattr__(self, "_hash", h)
        return h

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if other.__class__ is not Style:
            return NotImplemented
        return (hash(self) == hash(other) and self.fg == other.fg and self.bg == other.bg
                and self.attr == other.attr and self.font == other.font
                and self.underline_color == other.underline_color)


DEFAULT_STYLE = Style()


@dataclass(frozen=True)
class DeviceScreen:
    """One of a device's screens (:meth:`Backend.device_screens`), whether
    the app uses it or not - a dual-screen handheld's other screen left to
    other apps still counts.

    - ``id``: the backend's name for it, stable across starts; what
      ``Backend.main_window.update_platform_options`` takes to move it there.
    - ``size``: its size in the units ``screen_frames()`` reports (dp on
      Android).
    - ``inches``: its physical width and height, or None where unknown - the
      larger screen by area is the physically larger one.
    - ``position``: where it sits on the device (``"top"``, ``"bottom"``),
      from the backend's table of known devices; None where unknown (the
      platform itself never says).
    - ``main``: the main window is on it.
    """

    id: str
    size: tuple[float, float]
    inches: tuple[float, float] | None = None
    position: str | None = None
    main: bool = False


@dataclass(frozen=True)
class WindowStyle:
    """How a GUI backend's window is framed and layered (capability
    ``window_styles``). Passed to a GUI backend's constructor; every default
    reproduces the pre-WindowStyle behavior (a normal resizable app window),
    so ``None`` and ``WindowStyle()`` are equivalent.

    Fields (append-only, per the API compatibility policy):

    - ``frameless``: no title bar or border (macOS borderless NSWindow /
      Win32 WS_POPUP). A frameless window does not take keyboard focus on
      macOS (borderless windows cannot become key) — intended for tooltip /
      balloon style overlays.
    - ``topmost``: float above normal windows (NSFloatingWindowLevel /
      WS_EX_TOPMOST).
    - ``activates``: when False, showing the window does not steal focus
      from the active application (ordered front without activation /
      WS_EX_NOACTIVATE + SW_SHOWNA). On its own this is for **display-only**
      overlays: the window takes no keyboard focus, and on macOS a *click* on
      it still activates the application even though a borderless window
      cannot become key. ``overlay_input`` is how an overlay becomes usable.
    - ``resizable``: user-resizable frame (ignored when ``frameless``).
    - ``tool``: keep the window out of the taskbar / Alt-Tab list
      (WS_EX_TOOLWINDOW). Windows-only today; no-op on macOS.
    - ``overlay_input``: what input reaches the window while its application
      is **not** active — the axis ``activates=False`` leaves open. Ignored
      when ``activates`` is True.

      - ``"none"`` (default): display-only. A balloon, a toast.
      - ``"mouse"``: clicks reach the window and the keyboard does not move —
        the application underneath keeps its focus, its caret and its
        selection. The shape for a picker driven from *elsewhere* (a global
        hotkey, an input hook) that must not disturb what it is acting on.
      - ``"keyboard"``: the window takes keyboard focus without activating
        the application — the Spotlight / command-palette behavior. Because
        it becomes the key window, the text input system serves it, so an
        input method composes in it, which no other value can offer.

      The three are a ladder: ``"keyboard"`` includes clicks, ``"mouse"``
      includes display. macOS realizes them as an ``NSPanel`` with
      ``NSWindowStyleMaskNonactivatingPanel`` (plus ``becomesKeyOnlyIfNeeded``
      for ``"mouse"``); the mask needs a titled panel, so pair it with
      ``frameless`` to hide the title bar it forces. Windows couples keyboard
      focus to activation and ``WS_EX_NOACTIVATE`` refuses focus by design, so
      both values degrade there to plain ``activates=False``. An unrecognized
      value degrades the same way.
    - ``movable``: whether the **user** may drag the window. False takes that
      from the OS and leaves it to the app - which a window drawing its own
      chrome has to do, because on macOS ``frameless`` hides a title bar it
      cannot remove: the mask that makes a window non-activating is defined
      only for a titled panel, and AppKit goes on dragging the window by that
      invisible bar. An app with its own drag handle then gets both gestures
      at once, and an app resizing from its top edge gets the window sliding
      out from under the edge it is dragging. Programmatic ``move_to_px`` /
      ``set_frame_px`` are unaffected. No-op on Windows, where a frameless
      popup has nothing the window manager would drag it by.
    - ``takes_first_click``: whether the click that activates the application
      is *also* delivered to the window (macOS ``acceptsFirstMouse:``). The
      macOS convention is to spend that click on activation alone, which is
      right for a window whose controls should not be pressed by a glance at
      it - and wrong for a gesture that cannot be split in two. A drag starts
      on a press, so a press that never arrives starts nothing: the user has
      to click the window forward and only then drag, which reads as the first
      drag out of a background window being ignored. A file list, a canvas, a
      shelf to drag items off - anything Finder-like - wants this True.
      macOS-only in effect: Windows delivers the activating click either way
      (``DefWindowProc`` answers ``WM_MOUSEACTIVATE`` with ``MA_ACTIVATE``), so
      the field changes nothing there. A window with ``activates=False`` takes
      the click regardless of this field - it has no activation to spend it on.

    Backends without the ``window_styles`` capability accept the parameter
    and ignore it (the base recipe: unknown requests degrade, not raise)."""

    frameless: bool = False
    topmost: bool = False
    activates: bool = True
    resizable: bool = True
    tool: bool = False
    overlay_input: str = "none"
    movable: bool = True
    takes_first_click: bool = False


EventHandler = Callable[[Event], None]


class CapabilityNotSupported(Exception):
    """Raised when an extended primitive is called on a backend without it."""


class ScreenMarker:
    """A rectangle drawn *on the screen*, over whatever is already there
    (capability ``screen_markers``).

    For marking something rather than being used: an outline around the
    control an assistive tool is pointing at, a label placed over each of
    them, a tooltip beside the caret. It is never interactive - clicks,
    scrolls and hovers pass through it to the application underneath, which
    is the whole point of a mark that points at something clickable.

    **An intent, not a window.** How it is drawn is the backend's business:
    macOS uses one transparent click-through window, Windows can outline with
    thin opaque windows and fill with one. Asking for a *transparent window*
    instead would have made this macOS-only, because per-pixel alpha there is
    a change to how a backend presents every frame rather than a style flag -
    while "outline this rectangle" has an implementation on both.

    Positions and sizes are in the portable top-left screen coordinates
    ``Backend.screen_frames()`` and ``WindowHandle.frame_px()`` report.
    """

    def set_rect(self, x: float, y: float,
                 w: float | None = None, h: float | None = None) -> None:
        """Move and resize. ``w``/``h`` of None size to the text again.

        Animating a mark is this in a loop: ``request_animation_ticks`` is
        already the way a caller drives a frame, and an outline that morphs
        between two rectangles is a caller moving it. Nothing here fades -
        opacity over time is exactly what a backend without per-pixel alpha
        cannot do, so putting it in the vocabulary would undo the portability
        this shape exists for.
        """

    def restack(self) -> None:
        """Put a mark made with ``above=`` back just above its window.

        The OS does not tie the two together: when the window comes to the
        front the mark stays where it was, behind it. Call this when the order
        of the windows may have changed. While the window is not on the screen
        (minimized, hidden, on another desktop, closed) the mark is hidden,
        and a later call shows it again. Does nothing without ``above=``."""

    def close(self) -> None:
        """Take it off the screen. Idempotent."""

    @property
    def closed(self) -> bool:
        return True


class WindowHandle:
    """A secondary window created by Backend.create_window() (capability
    ``multi_window``).

    Fidelity per backend (docs/window_management.md): a real OS window on
    GUI-Desktop, a real browser window on Web (planned), a framed layer on
    TUI (planned). Apps hold the handle and bind a Panel to it with
    ``Panel(backend, window=handle)`` — the Panel then renders into this
    window and receives its events.

    - ``on_event``: callable receiving this window's events. A bound Panel
      installs itself here (dispatch + render) unless the app already set one.
    - ``on_close``: called when the user closes the window. Closing a
      secondary window never quits the app (only the main window does).
    """

    on_event: Callable[[Event], None] | None = None
    on_close: Callable[[], None] | None = None

    def show(self) -> None: ...
    def hide(self) -> None: ...
    def close(self) -> None: ...

    def is_visible(self) -> bool:
        """Whether the window is shown on screen. Base: while not closed -
        a backend that can say more (hidden, never shown) does."""
        return not self.closed

    def update_platform_options(self, platform_options=None) -> None:
        """Change what ``create_window(platform_options=...)`` gave this
        window, after it is open - the same shape, read the same way. The
        handle stays the same: its Panel, ``on_event`` and contents carry
        over, and a RESIZE follows when the window's size changed. Each
        backend's ``create_window`` lists what it takes; one that takes none
        ignores this."""
    def set_title(self, title: str) -> None: ...

    def frame_px(self) -> tuple[float, float, float, float] | None:
        """The window frame (x, y, w, h) in portable screen coordinates:
        top-left origin with the primary screen's top-left corner at (0, 0),
        in the backend's native scale (macOS points / Windows physical
        pixels). This is the space CoreGraphics (CGDisplayBounds,
        CGWindowList) already uses on macOS and the virtual screen uses on
        Windows; only AppKit's bottom-left origin differs, and the macOS
        backend flips internally. Backend.screen_frames() reports the same
        space. Returns None where the position is unknown (the base, and
        windows without a native frame)."""
        return None

    def move_to_px(self, x: float, y: float) -> None:
        """Move the window's top-left corner to (x, y) in the same portable
        coordinates frame_px() reports. Absolute, like DOM moveTo (a
        relative move_by_px may arrive later). The base is a no-op.

        (Replaces 1.0.5's provisional native-coordinates move_px(), which
        meant a different origin per OS and was removed with no callers.)"""

    def resize_to_px(self, w: float, h: float) -> None:
        """Resize the window to (w, h) in the same portable coordinates
        frame_px() reports, **keeping its top-left corner where it is**.
        Absolute, like move_to_px; the base is a no-op.

        The corner matters: AppKit measures a frame from the bottom-left, so
        a window that only had its size set would walk its visible top edge
        up the screen as it grew. Holding the top-left still is also what a
        caller dragging a grip in the bottom-right corner means.

        The **frame**, not the drawable area — the pair to frame_px, so
        move_to_px and resize_to_px together set exactly the rect frame_px
        reads back. ``size_units`` keeps reporting the drawable size, which
        for a framed window is smaller by its chrome; for a frameless one
        the two are the same rectangle.

        ``WindowStyle.resizable`` does not gate this: it says whether the
        *user* may drag the frame, and a frameless window has no frame to
        drag, which is exactly the window that has to draw its own grip and
        resize itself."""

    def set_frame_px(self, x: float, y: float, w: float, h: float) -> None:
        """Move **and** resize in one step, in the coordinates ``frame_px``
        reports. The base is a no-op.

        What a resize from the top or left edge needs: those hold the far
        side still, so the window's origin moves by whatever its size gains.
        Doing that as ``move_to_px`` then ``resize_to_px`` puts the window
        through an intermediate frame with the new origin and the old size —
        one where the *far* edge, the one the user is holding still, is
        somewhere else. The eye catches it as the opposite edge twitching
        with every step of the drag."""

    def set_opacity(self, opacity: float) -> None:
        """How opaque the whole window is, 0.0 to 1.0, for fading it in and
        out as a macOS popover or menu does. A no-op where the backend cannot
        (the base): there the window simply shows and hides.

        For a window that fades in, make it with
        ``create_window(start_hidden=True)``, set 0.0, ``show()`` it, render,
        and raise the opacity from there: nothing is seen before its content."""

    @property
    def corner_radius_px(self) -> float:
        """The radius the platform clips this window's corners to, in the
        same pixels ``frame_px`` reports. 0 where they are square (the base,
        and a borderless window on macOS).

        Here because it is a fact about the window, and an app that draws its
        own chrome cannot see it any other way: a window's own border, drawn
        square at its extent, loses exactly its four corners to this clip —
        with nothing in the drawing API to explain why. It is the platform's
        number, so it is the platform layer's to know."""
        return 0.0

    @property
    def closed(self) -> bool:
        return False

    def is_active(self) -> bool:
        """Whether this window is the one taking keyboard input now: shown,
        and the key window (macOS) or the foreground window (Windows). A text
        caret blinks only in an active window, so a window that is hidden or
        behind another one costs no redraws.

        A window that never takes keyboard focus (``activates=False``, and
        on macOS an ``overlay_input`` other than ``"keyboard"``) is active
        while it is shown: the OS will never make it key, so whatever keys it
        gets, the app routes to it itself - a picker driven by a global hook.
        Base returns True, for backends without window activation."""
        return True

    @property
    def size_units(self) -> tuple[float, float]:
        """Drawable size in base units (the window's analogue of
        Backend.size_units)."""
        return (0.0, 0.0)


_logger = logging.getLogger(__name__)


def _run_tick_callbacks(callbacks: list) -> list:
    """Run one frame of animation-tick callbacks, fault-isolated; return the
    survivors (callbacks that returned True).

    Every backend's tick dispatch routes through here instead of a bare
    ``[cb for cb in callbacks if cb()]``: with the bare comprehension, one
    raising callback aborted the whole frame — the survivor list was never
    assigned (so nothing unregistered, the raiser included), every callback
    after the raiser was skipped, and on timer-driven backends the swallowed
    exception then repeated every frame forever (xefm#333). Here a raising
    callback is logged and dropped, and the rest of the frame still runs.

    Iterates ``callbacks`` itself (not a copy), preserving the comprehension's
    semantics for a callback registered *mid-frame* by another callback (e.g. a
    spinner whose draw registers its own tick during a render): appended to the
    live list, it is reached by this same pass. Callers that deliberately
    snapshot first (the web backend, for thread-safety) keep doing so.
    """
    survivors = []
    # One frame of ticks is one unit of UI-thread work, and every backend's tick
    # dispatch comes through here — so bracketing it here covers all of them for
    # the stall detector (puikit._watchdog), which is off unless asked for.
    _watchdog.enter("animation tick")
    try:
        for cb in callbacks:
            try:
                if cb():
                    survivors.append(cb)
            except Exception:
                _logger.exception(
                    "animation tick callback %r raised; unregistering it", cb
                )
    finally:
        _watchdog.leave()
    return survivors



class MainWindowHandle(WindowHandle):
    """The main window as a :class:`WindowHandle` (``Backend.main_window``).

    - ``show()`` / ``hide()``: hide it without closing it - the programmatic
      counterpart of the close button under ``main_window_close="hide"`` -
      and show it again.
    - ``is_visible()``: shown on screen (False while hidden, or when opened
      with ``start_hidden=True``). True where the backend cannot hide it.
    - ``is_active()``: shown *and* the window taking keyboard input now - not
      merely visible, which a covered window also is; for acting on "the
      user has looked at it". Where the backend has no window activation,
      the same as ``is_visible()``.
    - ``update_platform_options()``: what the backend's ``create_window``
      takes for a secondary window, for this one; each backend lists its
      options (Android: ``{"screen": id}``).
    - ``size_units``: the backend's.
    - ``close()`` does nothing: closing the main window is ending the app,
      which is ``Backend.quit()``. ``closed`` is always False.
    - ``on_event`` / ``on_close`` are not used: the main window's events go
      to the handler ``run_event_loop`` was given.
    - ``set_title``, ``frame_px`` and the other geometry calls are the base's
      (nothing, None) until a backend gives its main window them.
    """

    def __init__(self, backend: "Backend"):
        self._backend = backend

    # An override of a deprecated public name is an app's (PuiKit's own
    # backends override the hooks), and it wins: a backend subclass written
    # before main_window keeps working through the handle.
    def _call(self, legacy_name: str, hook: str):
        legacy = self._backend._legacy(legacy_name)
        return legacy(self._backend) if legacy is not None else getattr(self._backend, hook)()

    def show(self) -> None:
        self._call("show_main_window", "_show_main_window")

    def hide(self) -> None:
        self._call("hide_main_window", "_hide_main_window")

    def close(self) -> None:
        """Nothing: the main window closes when the app ends (``quit()``)."""

    @property
    def closed(self) -> bool:
        return False

    def is_visible(self) -> bool:
        return bool(self._call("is_main_window_visible", "_is_main_window_visible"))

    def is_active(self) -> bool:
        if self._backend._legacy("is_main_window_active") is None \
                and self._backend._legacy("is_main_window_visible") is not None:
            return self.is_visible()     # an older backend: visibility is the answer
        return bool(self._call("is_main_window_active", "_is_main_window_active"))

    def update_platform_options(self, platform_options=None) -> None:
        self._backend._update_main_platform_options(platform_options)

    @property
    def size_units(self) -> tuple[float, float]:
        return self._backend.size_units

def _block_commands(backend: Any, block: Any) -> list:
    """The display-list commands ``block``'s calls put on ``backend._back``
    with the block at the origin: for a backend whose draw_block puts them on
    its list moved (``_moved_command``)."""
    kept = backend._back
    backend._back = []
    try:
        block.expand(backend, 0.0, 0.0)
        return backend._back
    finally:
        backend._back = kept


def _moved_command(cmd: tuple, x: float, y: float) -> tuple:
    """A display-list command moved by (x, y): one whose second and third
    fields are its position (a clip's end, which has none, as it is)."""
    if len(cmd) > 2 and cmd[0] not in ("group_begin", "group_end") \
            and isinstance(cmd[1], (int, float)) and isinstance(cmd[2], (int, float)):
        return (cmd[0], cmd[1] + x, cmd[2] + y) + cmd[3:]
    return cmd


class Backend(ABC):
    """Abstract base class for all PuiKit backends."""

    PROFILE: CapabilityProfile = CapabilityProfile()

    @property
    def capabilities(self) -> CapabilityProfile:
        return self.PROFILE

    # --- lifecycle ---------------------------------------------------------

    @abstractmethod
    def open(self) -> None:
        """Initialize the backend (window, terminal mode, ...)."""

    @abstractmethod
    def close(self) -> None:
        """Tear down the backend and restore the environment."""

    def __enter__(self) -> "Backend":
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- geometry ----------------------------------------------------------

    @property
    @abstractmethod
    def size(self) -> tuple[int, int]:
        """Drawable area in whole base units (width, height)."""

    @property
    def size_units(self) -> tuple[float, float]:
        """Exact drawable area in base units. Pixel-layout backends return
        fractional values when the window is not a whole number of base units,
        so layouts can fill it to the last pixel."""
        w, h = self.size
        return (float(w), float(h))

    @property
    def base_size(self) -> tuple[int, int]:
        """Size of one base unit in pixels. (1, 1) for TUI backends."""
        return (1, 1)

    @property
    def base_pixel_size(self) -> tuple[float, float]:
        """The *true physical* pixel size of one base unit, for aspect-sensitive
        math (e.g. image-fit geometry). On pixel backends this equals
        ``base_size``. A character-grid backend reports ``base_size == (1, 1)``
        because the cell is its layout unit, but a cell is not square, so it
        overrides this to report the cell's real pixel dimensions — code that
        needs the correct aspect ratio must read this, not ``base_size``."""
        return self.base_size

    @property
    def logical_pixel_scale(self) -> float:
        """How many of ``base_pixel_size``'s pixels make one logical pixel - a
        CSS pixel, the unit an image's natural size is shown in. 1.0 where the
        base unit is measured in logical units already (macOS points). The
        Windows backend measures it in device pixels, so it reports its DPI
        scale (1.5 at 150%). @preview."""
        return 1.0

    @property
    def tap_height(self) -> float:
        """The least height, in base units, of a part a finger taps - a row,
        a menu item, a button - where the screen is touched (capability
        ``touch``): a physical size, so the same on every screen whatever its
        density or the font size. 0.0 where nothing is tapped: a widget then
        keeps its own height. Read through ``DrawContext.tap_height`` /
        ``LayoutContext.tap_height``, which are 0.0 on a character grid."""
        return 0.0

    @property
    def scrollbar_units(self) -> float:
        """Backend's fixed scrollbar thickness, in base units. Font-independent:
        a scrollbar that asks the layout to size it (size="content") gets this
        width. One base unit on whole-unit backends; GUI backends may override."""
        return 1.0

    def measure_text(self, text: str, style: Style = DEFAULT_STYLE) -> float:
        """Displayed width of ``text`` in base units (fractional on GUI). Whole-unit
        backends count display columns (East Asian wide characters count as two);
        GUI backends with a proportional or sized font measure natively and divide
        by the base unit width, so the result stays in the shared base unit. Used
        by widgets that size themselves to text (a label, a button) — the layout
        never calls a font directly."""
        from .text import display_width

        return float(display_width(text))

    def measure_line_height(self, style: Style = DEFAULT_STYLE) -> float:
        """Vertical advance of one text row in base units. The base grid font
        (font=None) is one base unit by definition; a taller per-Style font
        needs more, so a multi-line widget asks here for its row pitch instead
        of assuming one base unit. Whole-unit backends fold the font away and
        always answer 1.0 — like measure_text, this routes font metrics through
        the backend so the widget never reads a font."""
        return 1.0

    # Nominal point size of the base grid font, the size a Font that names no
    # size of its own resolves to. Backends with a differently sized base font
    # override measure_font_size.
    BASE_FONT_SIZE = 14.0

    def measure_font_size(self, style: Style = DEFAULT_STYLE) -> float:
        """Resolved point size of ``style``'s font, in points. A widget that
        derives one size from another (a heading scaled off the body size) reads
        the body's absolute size here and keeps only the ratio, so the absolute
        size stays the backend's. Whole-unit backends fold the font away on
        screen but still answer the nominal size, so the same relative math runs
        on every backend."""
        font = style.font
        if font is not None and font.size is not None:
            return float(font.size)
        return self.BASE_FONT_SIZE

    def font_metrics(self, style: Style = DEFAULT_STYLE) -> FontMetrics:
        """Ascent/descent of ``style``'s resolved font, in base units (their
        sum is ``measure_line_height``). A widget mixing fonts on one row uses
        these to size the row and to place each run's baseline consistently (see
        ``draw_text_baseline``). Whole-unit backends fold the font away: one
        whole base unit of ascent, no descent — like ``measure_line_height``
        answering 1.0, so the same widget code runs on every backend."""
        return FontMetrics(ascent=1.0, descent=0.0)

    def draw_text_baseline(
        self, x: float, baseline_y: float, text: str, style: Style = DEFAULT_STYLE
    ) -> None:
        """Draw ``text`` so its baseline sits at ``baseline_y`` (base units),
        rather than positioning by the top of the line box like ``draw_text``.
        Lets a widget align runs of different fonts on a shared baseline. The
        default expresses it in terms of the existing primitives — top of box =
        baseline minus the font's ascent — so a backend only overrides this if
        it can place a baseline more directly."""
        top = baseline_y - self.font_metrics(style).ascent
        self.draw_text(x, top, text, style)

    # --- core drawing primitives (all backends implement) -------------------

    @abstractmethod
    def clear(self) -> None: ...

    @abstractmethod
    def draw_text(self, x: int, y: int, text: str, style: Style = DEFAULT_STYLE) -> None: ...

    @abstractmethod
    def draw_box(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        """Rectangle outline. With hints={"fill": True} the interior is
        filled (TUI: spaces with the style's background; GUI: filled rect)."""

    @abstractmethod
    def dim_rect(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        scrim: tuple[Color, Color] | None = None,
        per_cell: bool = False,
        fade: bool = False,
    ) -> None:
        """Dim already-drawn content in the region, e.g. below a dialog layer.
        GUI: translucent dark overlay; TUI: approximated with dim/dark
        attributes. ``scrim`` is an optional (fg, bg) pair a whole-cell backend
        recolors every cell with instead of its built-in modal scrim — used by
        the Panel's 2-frame ``fade`` to wash a group toward its own (possibly
        light) background rather than a fixed dark veil. ``per_cell`` asks a
        whole-cell backend to composite the veil (the scrim's bg) over each
        cell's own color instead of flattening to one pair, so the page shows
        through faintly — the TUI stand-in for the translucent overlay a
        compositing backend always draws. ``fade`` asks a whole-cell backend to
        play the 2-frame ``fade`` as opacity: blend each cell's own fg toward its
        own bg (keeping the bg), so the intermediate frame follows the actual
        grid cells rather than collapsing every surface to the ``scrim`` pair
        (the scrim is then only the fallback for untouched cells). Compositing
        backends alpha-blend and ignore all three hints."""

    def flash_rect(self, x: int, y: int, w: int, h: int, color: Color) -> None:
        """Tint already-drawn content in the region with ``color`` for one
        frame — the stepped (terminal) stand-in for a composited highlight
        overlay, used only by the Panel's 2-frame ``highlight`` effect. The
        default is a no-op: compositing backends realize highlight through their
        own alpha overlay (``animate``) and never reach this."""

    @abstractmethod
    def draw_scrollbar(
        self, x: int, y: int, h: int, pos: float, ratio: float,
        style: Style = DEFAULT_STYLE, orientation: str = "vertical",
        surface: tuple[int, int, int] | None = None,
    ) -> None:
        """A scrollbar of length ``h`` along its axis, anchored at ``(x, y)``.
        ``pos`` (0..1) is the thumb position, ``ratio`` (0..1) the visible
        fraction of the content. ``orientation`` is "vertical" (``h`` runs down)
        or "horizontal" (``h`` runs right). A vector backend draws the horizontal
        bar the same px thickness as the vertical one (a base-unit *row* would be
        too thick), centered in its row.

        ``surface`` is the client-area background behind the bar. On a character
        grid the horizontal bar is a lower-half-block glyph, so its *upper* half
        shows this color (None → the terminal default); the vector backends, which
        only paint the thin bar itself, ignore it (the row already shows the
        surface around it)."""

    def draw_block(self, block: Any, x: float, y: float) -> None:
        """Draw a recorded block (``DrawContext.draw_block``) with its top-left
        at (``x``, ``y``): what its build drew there. This draws it as the
        plain calls it was recorded from; a backend may do better with one
        (keep what it makes of it in ``block.backend_data``) as long as what is
        drawn is the same. ``block.ops`` are ``(name, args, kwargs)`` of
        ``fill_rect`` and ``draw_text`` calls, x and y from the block's
        top-left; ``block.size`` is its extent."""
        block.expand(self, x, y)

    @abstractmethod
    def fill_rect(self, x: float, y: float, w: float, h: float, style: Style = DEFAULT_STYLE,
                  *, opacity: float | None = None) -> None:
        """Fill the region with the style's background color (TUI: spaces
        with the background; GUI: solid rect). Used for pane backgrounds.

        ``opacity`` is the least opacity this fill keeps while the surfaces are
        translucent (:meth:`set_surface_opacity`): a *mark* drawn as a fill — a
        selected row — that must not dissolve into the background the way the
        surface around it does. ``None`` (the default) composites at the surface
        opacity like every other fill. A backend that cannot composite (a grid)
        paints every fill opaque and ignores it."""

    @abstractmethod
    def push_clip(self, x: float, y: float, w: float, h: float) -> None:
        """Restrict subsequent drawing to the rect, intersected with any
        enclosing clip. On GUI backends the rect lives in the current
        (possibly animated) transform, so clips travel with transitions."""

    @abstractmethod
    def pop_clip(self) -> None:
        """Remove the most recent clip rect."""

    @abstractmethod
    def present(self) -> None:
        """Flush pending drawing to the screen."""

    # --- extended drawing primitives (GUI only; Panel handles fallback) -----

    def draw_icon(self, x: int, y: int, icon_name: str, style: Style = DEFAULT_STYLE) -> None:
        raise CapabilityNotSupported("icons")

    def draw_shadow(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        radius: float | None = None,
        corners: "tuple[str, ...] | None" = None,
        bg: "Color | None" = None,
    ) -> None:
        """Cast a drop shadow from the layer's silhouette. ``radius`` (device
        pixels) and ``corners`` (a subset of ``"tl"``/``"tr"``/``"br"``/``"bl"``)
        round the silhouette so the shadow matches a rounded panel; ``None``
        means a square rect / all four corners.

        ``bg`` is the layer's own surface color, used to fill the opaque caster
        silhouette the shadow is cast from. It must match the color the layer
        paints on top: the caster is only meant to be hidden behind the content,
        but content that fills a whole-unit-snapped rect can leave a sub-unit
        sliver of the caster exposed at the layer edge, so a mismatched (e.g.
        hardcoded window-dark) caster reads there as a hard TUI-style fringe
        rather than a soft shadow. ``None`` falls back to the window background."""
        raise CapabilityNotSupported("shadow")

    def shadow_rect(
        self, x: int, y: int, w: int, h: int, base_bg: "Color | None" = None
    ) -> None:
        """Stepped drop-shadow stand-in: darken the page cells in a one-cell halo
        around the layer rect (the TUI equivalent of a soft GUI shadow), reading
        the underlying colors so text stays rendered. The Panel calls this for a
        ``shadow`` hint on backends without real ``shadow`` compositing; a backend
        that can't darken in place ignores it. ``base_bg`` is the page background
        behind the layer, used where a cell has no recorded color."""

    def draw_round_rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        radius: float | None,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        """Rounded rectangle in base-unit coordinates. ``radius`` is the corner
        radius in device pixels; ``None`` means fully rounded (a pill/circle).
        With hints={"fill": True} the interior is filled with ``style.bg``; a
        non-None ``style.fg`` strokes the outline (hints "line_width" in device
        pixels, default 1). The modern, non-character control face — the Panel
        layer falls back to ``fill_rect``/``draw_box`` on backends without the
        ``vector_shapes`` capability."""
        raise CapabilityNotSupported("vector_shapes")

    def draw_check(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        """A check-mark glyph inscribed in the (base-unit) rect, stroked with
        ``style.fg``. Used by the checkbox's vector face; backends without
        ``vector_shapes`` never receive it (the Panel layer draws "[x]" text)."""
        raise CapabilityNotSupported("vector_shapes")

    def draw_chevron(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        expanded: bool,
        style: Style = DEFAULT_STYLE,
        hints: dict[str, Any] | None = None,
    ) -> None:
        """A disclosure chevron inscribed in the (base-unit) rect, stroked with
        ``style.fg``: a right-pointing ``>`` when ``expanded`` is False, a
        down-pointing ``⌄`` when True. Used by tree / list expander marks so the
        disclosure reads as UI chrome rather than a font glyph; backends without
        ``vector_shapes`` never receive it (the Panel layer keeps the ▸/▾
        character inline in the row's text)."""
        raise CapabilityNotSupported("vector_shapes")

    def draw_polyline(
        self, x: float, y: float, points: Any, style: Style = DEFAULT_STYLE,
        width: float = 1.0,
    ) -> None:
        """One open line through ``points`` - an ``array('d')`` of x0, y0, x1,
        y1, ... in base units from (x, y), two points or more - stroked with
        ``style.fg``, ``width`` device-independent pixels wide, its joints
        round where the backend can. The array is the backend's to keep, and
        is not hashable: a line that changes every frame must not fill a memo
        of commands. Backends without ``vector_shapes`` never receive it (the
        Panel layer fills the cells the line passes through)."""
        raise CapabilityNotSupported("vector_shapes")

    # --- animation (capability "animation"; Panel gates the calls) -----------

    def animate(self, widget: Any, hints: dict[str, Any] | None = None) -> None:
        """Start a render-level transition for the widget's next appearance,
        e.g. hints={"transition": "fade", "duration_ms": 200}."""
        raise CapabilityNotSupported("animation")

    def request_animation_ticks(self, callback: Callable[[], bool]) -> None:
        """Register a callback invoked on each animation frame (~60fps) for
        layout-level animations driven above the backend (e.g. the Panel's
        "size" transition). The callback returns False to unregister."""
        raise CapabilityNotSupported("animation")

    def call_on_main_thread(self, callback: Callable[[], None]) -> None:
        """Schedule ``callback`` to run on the event-loop (UI) thread, waking a
        blocked loop if necessary. Thread-safe: the whole point is for a worker
        thread to hand UI work back without polling. Gated on the
        ``main_thread_dispatch`` capability — only backends that run a native
        loop on a distinct thread provide it; a single-threaded poll-loop backend
        drains its own producers each iteration and does not need it."""
        raise CapabilityNotSupported("main_thread_dispatch")

    # --- command grouping ----------------------------------------------------

    def begin_group(self, key: Any, rect: Any = None, opaque: bool = False) -> None:
        """Called by the Panel before a widget draws, with the widget's rect
        in base units. Backends that render per-widget effects (animation alpha,
        transforms, ...) use the markers; the default is a no-op. ``opaque`` marks
        an overlay group whose surface fills must occlude rather than dissolve
        over an active background (see :meth:`set_background`); backends without
        that effect ignore it."""

    def end_group(self, key: Any) -> None:
        """Counterpart of begin_group."""

    def _note_panel(self, panel: Any) -> None:
        """The Panel whose frame is about to be presented, in the window being
        drawn. A backend that describes its windows to the OS's accessibility
        asks it, when the OS does, what has the focus and which layer takes all
        input. Keep it weakly. The default is a no-op."""

    def draw_image(
        self, x: int, y: int, source: Any, hints: dict[str, Any] | None = None
    ) -> None:
        """Draw an image at ``(x, y)``. ``source`` is a filesystem path the
        backend opens itself, or a :class:`~puikit.image.RasterImage` of decoded
        RGBA8 pixels handed straight over — see :meth:`image_formats` for which
        of the two a caller should reach for."""
        raise CapabilityNotSupported("images")

    def draw_scene_view(self, x: float, y: float, w: float, h: float, view: Any) -> None:
        """Show a :class:`~puikit.widgets.SceneView` in the rect (capability
        ``scene_view``): the backend gives it a GPU surface under the UI, calls
        ``view.render_frame`` once per frame with a target to draw into, and
        leaves the rect of the UI transparent over it."""
        raise CapabilityNotSupported("scene_view")

    def image_size(self, source: Any) -> tuple[int, int] | None:
        """Natural ``(width, height)`` of the image in pixels, or None if
        unknown. Lets the layout size an ImageView to its aspect ratio
        (fit="width"/"height") on every backend, even where the image cannot
        be drawn.

        A :class:`~puikit.image.RasterImage` answers from its own size. A path
        goes through the dependency-free header parse (puikit.image); a backend
        with a native loader overrides this to ask it instead, which is what
        makes the size — and so the layout — available for every format that
        backend can actually draw, not just the four the header parse knows."""
        from . import _resvg
        from .image import image_size, is_raster

        if is_raster(source):
            return source.size
        if _resvg.is_svg(source):
            # resvg, when it is installed, is every backend's SVG decoder.
            return _resvg.size(source)
        return image_size(source)

    def image_formats(self) -> frozenset[str]:
        """Lowercase file extensions, dot included, that this backend can draw
        **from a path** — the formats its own decoder reads.

        Empty by default, which claims nothing rather than promising wrongly: a
        backend that has not answered may still draw the handful of formats every
        decoder reads, and a caller must not conclude from an empty set that
        nothing works. What the set is *for* is the other direction. An
        application that can decode a format itself needs to know whether it has
        to: a suffix listed here travels as a path, with no decode on the
        application's side and no pixels copied, and one that is not listed is
        the application's own to open and hand over as a
        :class:`~puikit.image.RasterImage`.

        It is a property of the running system, not of the format. The macOS
        answer comes from ImageIO, which reads HEIC, camera RAW and JPEG XL out
        of the box; the Windows one from the installed WIC decoders, so the same
        HEIC is listed only on a machine where the codec is actually present;
        the terminal backends answer with what Pillow has, plugins included. A
        caller asks rather than assuming, and gets the truth for the machine it
        is on."""
        return frozenset()

    # --- native menus (capability "native_menus"; Panel gates the calls) -----

    def set_menu_bar(
        self, menu: Any, is_active: Callable[[], bool] | None = None
    ) -> None:
        """Install ``menu`` (a puikit.menu.Menu whose items carry submenus) as
        the OS application menu bar. ``None`` clears it. Backends without the
        ``native_menus`` capability never receive this — the Panel falls back
        to a widget-rendered MenuBar placed in the app's own layout.

        ``is_active`` is asked — each time one of the bar's menus opens, and
        again before an item fires — whether this bar is the one the active
        surface owns. A False answer greys every item and refuses to fire it,
        which is how a bar that lives outside the Panel's layer stack still
        follows a modal layer. ``None`` (the default) means always active.
        A context menu from :meth:`popup_menu` is never gated: it is raised by
        whatever surface is already on top."""
        raise CapabilityNotSupported("native_menus")

    def popup_menu(
        self, menu: Any, x: float, y: float, on_done: Callable[[], None] | None = None
    ) -> None:
        """Pop up ``menu`` as an OS context menu, its top-left near base-unit
        position (x, y). The OS owns the interaction and fires each chosen
        item's callback; ``on_done`` is invoked when the menu closes. Backends
        without ``native_menus`` never receive this — the Panel falls back to a
        widget-rendered popup layer."""
        raise CapabilityNotSupported("native_menus")

    # --- clipboard ----------------------------------------------------------

    def get_clipboard(self) -> str:
        """Current plain-text clipboard contents (empty string if none).

        The default is a process-local buffer, so widgets get working
        copy/paste on every backend (curses, headless tests, ...) even where no
        OS clipboard is reachable. Backends with a real system clipboard
        (``clipboard_rich`` or otherwise) override both accessors to bridge to
        it; the Panel/widget layer never branches on the capability."""
        return getattr(self, "_clipboard", "")

    def set_clipboard(self, text: str) -> None:
        """Replace the plain-text clipboard contents. See ``get_clipboard``."""
        self._clipboard = text

    def set_clipboard_rich(
        self, text: str, *, html: str | None = None, rtf: str | None = None
    ) -> None:
        """Replace the clipboard with plain ``text`` plus optional rich
        representations (``html`` / ``rtf``) a rich editor pastes with its
        formatting intact — bold, links, headings — while a plain-text target
        still receives ``text``.

        The default keeps only the plain text (dropping the rich reps), so a
        widget always calls this unconditionally and gets working copy on every
        backend; only a backend advertising ``clipboard_rich`` overrides it to
        write the extra pasteboard types. The Panel/widget layer never branches
        on the capability."""
        self.set_clipboard(text)

    # --- file clipboard (capability "clipboard_files") ---------------------------

    def set_clipboard_files(self, paths: list[str], cut: bool = False) -> bool:
        """Put ``paths`` (local files) on the OS clipboard, so another
        application — Finder, Explorer — can paste them. ``cut`` asks the
        pasting application to move them, where the platform has such a
        thing (Windows); elsewhere it is ignored.

        Returns True if the OS clipboard now holds the files. The default has
        no OS clipboard for files and returns False — an app keeps its own
        file clipboard regardless, so a backend without one costs only the
        interop. Only backends with ``clipboard_files`` override this."""
        return False

    def get_clipboard_files(self) -> "ClipboardFiles | None":
        """The files on the OS clipboard (copied in Finder or Explorer, or by
        :meth:`set_clipboard_files`), or None when it holds none. The default
        has no OS file clipboard and returns None."""
        return None

    def clipboard_change_count(self) -> int | None:
        """A number that changes whenever anything writes the OS clipboard —
        macOS ``changeCount``, Windows' clipboard sequence number — so an app
        can tell whether another application has replaced what it put there.
        None where the backend cannot say (no OS clipboard for files)."""
        return None

    # --- pointer shape (capability "pointer_shape"; Panel gates the calls) ----

    def set_pointer_shape(self, shape: str | None) -> None:
        """Request the pointer shape under the mouse, named with a CSS/X cursor
        name (``"text"``, ``"pointer"``, ``"crosshair"``, ``"not-allowed"``,
        ``"grabbing"``, ...); ``None`` resets to the default arrow.

        Only backends with the ``pointer_shape`` capability act on this. A GUI
        backend sets a real OS cursor (``NSCursor`` / ``SetCursor`` / CSS
        ``cursor``); a terminal backend can at most *ask* its emulator (OSC 22),
        which is emulator-gated and silently ignored where unsupported. The
        Panel resolves the hovered region's ``cursor`` hint into one intent and
        never branches; the default no-ops, so backends without the capability
        need no override."""

    # --- reduced motion -------------------------------------------------------

    #: Class-level default so every backend has the attribute without being made
    #: to call ``super().__init__()``; ``set_reduced_motion`` shadows it per
    #: instance.
    _reduced_motion: bool = False

    @property
    def reduced_motion(self) -> bool:
        """Whether decorative motion is suppressed — the framework's
        ``prefers-reduced-motion`` equivalent. Read by the Panel (which resolves
        every transition to its final state instead of playing it) and by a
        backend that owns self-driven motion (a background shader's clock, a post
        effect's flicker/roll)."""
        return self._reduced_motion

    def set_reduced_motion(self, enabled: bool) -> None:
        """Suppress or restore decorative motion across the whole app.

        This is an accessibility/perf setting, not a rendering one, so it is
        deliberately *not* a capability: a capability describes what a backend
        *can* do, while this is what the user has asked it *not* to do, and it
        can flip at runtime. Everything animated resolves to its **final state**
        rather than freezing mid-transition, so the UI never lands in a
        half-played pose.

        What it must not touch: ``request_animation_ticks``. That tick drives
        *functional* work as well as decoration — draining a background thread's
        results into the UI, following a growing log — and silencing it would
        turn a motion preference into a broken app. A decorative self-driven
        widget instead reads ``reduced_motion`` and draws its resting frame.
        """
        self._reduced_motion = bool(enabled)
        self._on_reduced_motion_changed()

    def _on_reduced_motion_changed(self) -> None:
        """Hook for a backend that must re-apply owned motion (re-issuing its
        background with a frozen clock, dropping a post effect's animated
        fields). The default does nothing, so a backend with no self-driven
        motion needs no override."""

    # --- post-processing effect (capability "post_effects") ------------------

    def set_post_effect(self, effect: "PostEffect | None") -> None:
        """Composite a full-screen effect (a CRT / phosphor "look") over the
        rendered frame, or clear it with ``None``. See ``puikit.posteffect``.

        Only backends with the ``post_effects`` capability act on this: a
        pixel-owning GUI backend runs the frame through an image-filter chain
        (macOS Core Image, Windows Direct2D effects); a character-grid terminal
        has no sub-cell pixels to filter, so the default no-ops and a monochrome
        theme is the closest a TUI gets to the look. Apps set it once (typically
        from the active theme's recommendation) and never branch on the backend —
        the call is always safe. A backend that implements it must re-apply the
        stored effect across window resizes on its own."""

    # --- background behind the UI --------------------------------------------

    def set_background(self, background: "Shader | Scene | Wallpaper | None") -> None:
        """Set what is drawn *behind* the display list — the app's one background,
        of three kinds (see ``puikit.background``):

        * ``None`` → **solid**: nothing behind the UI but the surfaces' own color.
        * a ``Shader`` → **shader**: a GPU fragment shader painted across the
          window, with its own redraw tick. Gated on the ``background_shader``
          capability; a backend without it no-ops on this kind alone.
        * a ``Scene`` → the app's own ``draw(frame)`` with ``puikit.gpu``, run as
          a Shader is (tick, idle rules, render scale). Gated on
          ``background_scene``; @preview (#308).
        * a ``Wallpaper`` → **wallpaper**: a single static image, drawn (no tick).
          Gated on ``background``.

        A pixel-owning GUI backend draws the background under every widget; a
        character-grid terminal has no sub-cell pixels, so the default no-ops. Apps
        set it once (from the active theme) and never branch on the backend — the
        call is always safe. A backend that implements it keeps a shader running
        and re-fits the background across window resizes on its own."""

    def set_foreground(self, scene: "Shader | Scene | None") -> None:
        """Set a scene drawn *over* everything else - the UI and its post effect
        included - as ``set_background`` sets one behind it.

        Provisional: new in this release, its details may still change before a
        later release states it settled (xefm#1034).

        Back to front the window is background, UI, post effect, foreground.
        The scene is a ``Shader`` like a background's (the same sources,
        ``speed``, ``ink``, ``resolution_scale``, ``frame_rate``, ``idle``,
        ``adaptive_scale``), with two differences: it is cleared to transparent,
        not to a ``backdrop``, and its output is premultiplied colour whose
        alpha is how much it covers (0 shows what is under it). It never takes
        input: every click and scroll reaches the UI. ``opacity`` is advisory,
        as a background's; keeping the UI legible is the scene's own
        responsibility. It runs and parks as a background does (idle, reduced
        motion, frame rate) and has its own share of the GPU
        (``set_scene_budget``). Gated on the ``foreground_shader`` capability;
        a backend without it no-ops, so the call is always safe."""

    def set_scene_budget(self, background: float = 0.25, foreground: float = 0.25) -> None:
        """The share of the GPU's time each scene may take, ``0.01``..``1``: a
        backend renders an ``adaptive_scale`` scene at the largest fraction of
        its scale whose frames fit (measured on the machine, again when this
        changes). A quarter each by default; lower on battery, higher where the
        GPU is idle and the look matters. A post effect is never counted.
        Provisional, as ``set_foreground``."""

    def set_scene_params(self, layer: str, transition: "float | None" = None,
                         **values: Any) -> None:
        """Change parameters of the running ``layer`` (``"background"`` or
        ``"foreground"``) scene, a ``Scene(graph=...)`` (#308, @preview).

        Values take effect on the next frame, approached over each
        parameter's ``smooth`` seconds or ``transition`` if given (``0``
        jumps). Calls between two frames fold into one. A change wakes a
        parked scene until it has settled. A name the graph does not declare,
        or a value of the wrong shape, raises ``ValueError``. A backend that
        runs no scene there takes the call and does nothing, so an app never
        branches on the backend."""

    def set_clear_color(self, color: "Color | None") -> None:
        """The color the window is cleared to before anything is drawn, for the
        window being drawn (the main one, or the one a Panel bound to another
        is rendering into). The Panel sets it on every render from its theme's
        page (``content``) surface, so whatever no widget covers - normally
        nothing, but a transition fading two screens across each other shows
        it - is the theme's background rather than a fixed dark default. A
        background naming its own ``backdrop`` (a shader, a wallpaper) still
        wins. ``None`` goes back to the backend default. A character grid has
        no clear of its own to recolor, so the default no-ops."""

    def set_surface_opacity(self, opacity: float) -> None:
        """Opacity of the UI's *surface* fills (pane / row backgrounds), ``0``..``1``.
        ``1`` (the default) keeps the UI fully opaque; lower values composite the
        surfaces translucently so a wallpaper behind them — an animated 3D scene, a
        future static image — shows *through*, and ``0`` makes them fully
        transparent. Only flat surface fills are affected; text, strokes, and framed
        dialog boxes stay opaque so the UI stays legible, and an opaque overlay group
        (a modal dialog) is exempt so it occludes rather than dissolves.

        This is deliberately separate from any one background (``set_background``):
        it is the app/theme's single "how see-through is the UI" knob, reused across
        wallpaper kinds. Only a pixel-owning backend that composites acts on a value
        below ``1``; a character-grid terminal has no sub-cell alpha, so it draws
        opaque. The value is stored either way (see :attr:`surface_opacity`) — the
        call is always safe."""
        self._surface_opacity = 0.0 if opacity < 0.0 else 1.0 if opacity > 1.0 else float(opacity)

    @property
    def surface_opacity(self) -> float:
        """The current surface opacity (0..1, see :meth:`set_surface_opacity`); 1.0
        (fully opaque) when none was set."""
        return getattr(self, "_surface_opacity", 1.0)

    @property
    def has_wallpaper(self) -> bool:
        """Whether something is drawn *behind* the UI for a surface to reveal — an
        animated 3D scene today (see :meth:`set_background`), a static image
        later. The Panel reads it to decide whether a ``reveal_mode="transparent"``
        slot skips its fill: that is gated on a wallpaper *existing*, not on the
        surface opacity (which only governs how far the reveal-applied chrome
        dissolves), so a pane stays transparent even at ``opacity == 1``. The base is
        ``False`` — a backend that cannot composite draws every surface opaque."""
        return False

    # --- text input / IME activation -----------------------------------------

    def begin_text_input(self) -> None:
        """Engage the platform text-input system because a text widget took
        focus. The Panel calls this when focus lands on a widget that declares
        ``wants_text_input`` (a ``TextEdit``/``ComboBox``).

        Only after this does a GUI backend route key presses through the OS text
        services (IME composition, dead keys, layout translation) and deliver
        committed characters / ``IME_COMPOSITION`` preedit. **While inactive a
        GUI backend must deliver plain command KEY events instead**, so a
        single-letter binding (a file-manager's ``j`` / ``f``) dispatches as a
        command even when a CJK input source is selected — otherwise the IME
        would swallow it into composition. The default no-ops: a terminal has no
        IME, and a still backend nothing to engage."""

    def end_text_input(self) -> None:
        """Disengage the text-input system because focus left the text widget
        (its inverse). The default no-ops."""

    # --- open a URL / file (capability "os_open"; Panel falls back) ----------

    def open_url(self, url: str) -> bool:
        """Open ``url`` in the OS handler (a browser for ``http(s)``, the default
        app for a file path), used for a clicked hyperlink.

        Only backends with the ``os_open`` capability really launch a handler —
        it needs an OS shell a terminal app does not own. The default copies the
        URL to the clipboard so the user can paste it, and returns False; the
        Panel issues one ``open_url`` intent and never branches."""
        self.set_clipboard(url)
        return False

    # --- share files (capability "os_share"; no fallback) -------------------

    def share_files(
        self, paths: list[str], anchor: tuple[float, float, float, float] | None = None
    ) -> bool:
        """Offer ``paths`` (local files) to other apps through the platform's
        share sheet - the user picks where they go (mail, messages, AirDrop,
        Quick Share, a cloud drive, ...). ``anchor`` is the base-unit rect
        ``(x, y, w, h)`` the sheet points at where it is a popover (macOS;
        iOS on iPad), the window's middle when None.

        Only backends with ``os_share`` show a sheet. It is asynchronous: True
        means it was shown, not that anything was sent. The default shows
        nothing and returns False; there is no fallback, since copying paths
        would replace whatever the user had on the clipboard."""
        return False

    # --- touch devices --------------------------------------------------------

    def set_soft_keyboard(self, visible: bool) -> None:
        """Show (or hide) the platform's on-screen keyboard - its IME, with
        whatever input methods the user has, kana-kanji conversion included -
        for the text widget that has focus (capability "virtual_keyboard").
        What it types arrives as committed characters and
        ``IME_COMPOSITION`` preedit, as from a desktop IME. An app with an
        on-screen keyboard of its own calls it only when the user asks for
        the platform's. The default no-ops."""

    def touch_feedback(self) -> None:
        """Acknowledge a touch gesture that did something - a long press that
        opened a context menu (``EventType.CONTEXT_MENU``, handled) - the
        way the platform does: Android vibrates briefly. The Panel calls it;
        the default no-ops."""

    def set_gamepad(self, *, modifiers=None, layout=None, confirm=None) -> None:
        """Choose how a gamepad's buttons read (capability "gamepad"):
        ``modifiers``, the buttons that act as modifiers (positions from
        ``puikit.gamepad.MODIFIER_CHOICES``, L1 and R1 when None),
        ``layout``, where the lettered face buttons sit (``{"a": "south",
        ...}``, Android's when None), and ``confirm``, where the confirm
        button sits (``"south"`` or ``"east"``, the bottom one when None;
        cancel is the other). The key table follows the modifiers and the
        confirm button (``puikit.gamepad.default_keys``). Held keys are let
        go. A backend with no gamepad keeps the setting and does nothing with
        it."""
        from .gamepad import DEFAULT_LAYOUT, MODIFIERS, SOUTH, GamepadMap
        self.gamepad = GamepadMap(DEFAULT_LAYOUT if layout is None else layout,
                                  modifiers=MODIFIERS if modifiers is None else modifiers,
                                  confirm=SOUTH if confirm is None else confirm)

    def hardware_keyboard(self) -> bool | None:
        """Whether a physical keyboard is attached to a touch device (a
        handheld's dock, a tablet's cover): an app with an on-screen keyboard
        of its own can then keep it out of the way. None where unknown - the
        default, and every desktop."""
        return None

    # --- work that must go on out of sight ----------------------------------

    def begin_background_work(self, label: str = "") -> Any:
        """Tell the platform that work is under way which must go on while
        the app is out of sight - a copy, a download: on Android a foreground
        service (the app keeps running, with ``label`` in its notification),
        and on a desktop what keeps the process from being throttled. Returns
        a token for :meth:`end_background_work`; the work ends when every
        token has. The default does nothing and returns None."""
        return None

    def end_background_work(self, token: Any) -> None:
        """The work :meth:`begin_background_work` announced is over."""

    # --- drag source (capability "os_drag_drop"; Panel gates the calls) ------

    def begin_file_drag(
        self,
        paths: list[str],
        event: Event | None = None,
        operations: tuple[str, ...] = ("copy",),
        on_complete: Callable[[str], None] | None = None,
    ) -> bool:
        """Begin an OS drag session exporting ``paths`` as files, so the user
        can drop them onto another application (Finder, an editor, ...).

        Only backends with the ``os_drag_drop`` capability implement this:
        being a drag *source* requires a native window/view (macOS
        ``NSDraggingSource``), which a terminal app does not own. The Panel
        gates the call on the capability and, where it is missing, falls back to
        copying the paths to the clipboard — so the app issues one intent and
        never branches. ``event`` is the originating ``MOUSE_DRAG`` event when
        available (a native session must start from the live mouse event).

        ``operations`` is the set of operations the source offers — any of
        ``"copy"``, ``"move"``, ``"link"``; the destination app chooses one.
        The bytes are always copied to the receiver: for ``"move"`` the *source*
        is responsible for removing the originals. PuiKit never deletes files —
        it reports the chosen operation through ``on_complete(op)`` (``op`` is
        ``"copy"`` / ``"move"`` / ``"link"`` / ``"none"`` if cancelled) so the
        app performs the move (and any undo bookkeeping) itself.

        Returns True if a real drag session began."""
        raise CapabilityNotSupported("os_drag_drop")

    # --- event loop ---------------------------------------------------------

    @abstractmethod
    def run_event_loop(self, handler: EventHandler) -> None:
        """Run until quit() is called, delivering events to ``handler``."""

    @property
    def color_depth(self) -> int:
        """How many colors this backend actually shows: ``24`` (24-bit color),
        ``256`` (the xterm palette) or ``16`` (the ANSI colors). @preview.

        24 everywhere, unless the user set ``PUIKIT_COLOR_DEPTH`` for a terminal
        that cannot show 24-bit color; the VT backend then maps every color to
        the nearest palette entry by itself. An app needs to do nothing, but
        may read this to pick a theme made for fewer colors
        (docs/color_system.md, "Terminals with fewer colors")."""
        return 24

    @abstractmethod
    def run_event_loop_iteration(self, handler: EventHandler, timeout_ms: int = 0) -> bool:
        """Process pending input (usually one event), waiting up to
        ``timeout_ms`` for some (``0`` never waits). Returns False once
        quit() was requested, True otherwise: the loop is still alive.

        Supported for apps, not only tests: pumping this from the UI thread
        (for example from an asyncio task) drives the same loop
        ``run_event_loop`` does, timers and animation ticks included. The
        contract is in docs/window_management.md, "Driving the loop
        yourself"."""

    @abstractmethod
    def quit(self) -> None:
        """Request the event loop to stop after the current iteration."""

    # --- quit requests ------------------------------------------------------

    def set_quit_handler(self, handler: Callable[[], None] | None,
                         shortcut: str | None = None) -> None:
        """Hand the platform's requests to quit to ``handler`` instead of
        quitting at once: the macOS application menu's Quit and the Dock's,
        and the main window's close button (Alt-F4 on Windows). The app
        decides, and calls :meth:`quit` when it does quit — after asking, or
        saving its state. ``None`` restores the default, where those requests
        quit immediately.

        ``shortcut`` is the hint the macOS application menu's Quit item shows,
        in ``MenuItem.shortcut`` form (``"Cmd-Q"``, ``"Q"``). Like every
        puikit shortcut it is display-only: the keystroke reaches the app's
        own key handling, so the app's keymap decides what it does. With a
        handler and no shortcut, the item shows none.

        A backend whose platform sends no such requests (a terminal) only
        records the handler. A main window closed with
        ``main_window_close="hide"`` still hides; that is not a request to
        quit."""
        self._quit_handler = handler
        self._quit_shortcut = shortcut

    def _quit_request(self) -> bool:
        """Pass a platform quit request to the app's handler. True when a
        handler took it, so the caller must not quit; False when there is none
        and the caller quits as it always has."""
        handler = getattr(self, "_quit_handler", None)
        if handler is None:
            return False
        handler()
        return True

    # --- going to the background --------------------------------------------

    def set_background_handler(self, handler: Callable[[], None] | None) -> None:
        """Call ``handler`` when the app goes to the background on a platform
        that may then end the process without asking it to quit: Android, when
        the activity stops (Back at the root, Home, another app on top). Save
        state there - no quit request (:meth:`set_quit_handler`) or
        :meth:`quit` follows a process the platform kills.

        It runs on the UI thread, once each time the app leaves the
        foreground. A backend whose platform always asks before ending the
        app (desktops, terminals) only records the handler, so the app sets
        it unconditionally. ``None`` clears it."""
        self._background_handler = handler

    def _went_to_background(self) -> None:
        """Run the app's background handler, if it set one. UI thread only;
        a failing handler is logged, never raised into the event loop."""
        handler = getattr(self, "_background_handler", None)
        if handler is None:
            return
        try:
            handler()
        except Exception:
            logging.getLogger(__name__).exception("background handler failed")

    # --- multi-window (capability "multi_window") -----------------------------

    def set_tray(self, title: str | None = None, menu: Any = None,
                 tooltip: str | None = None, image: str | None = None,
                 badge: tuple[int, int, int] | None = None,
                 on_click: Callable[[], None] | None = None,
                 on_menu: Callable[[], None] | None = None) -> None:
        """System tray icon / macOS menu bar extra (capability "system_tray").
        ``title`` is short text/emoji shown in the bar. ``image`` is a path to
        an icon file shown instead of the text; formats are per-OS (the caller
        picks the asset, like an app icon): a ``.ico`` on Windows, anything
        NSImage loads on macOS — PNG, or SVG on macOS 11+ (vector, so no
        Retina variant is needed) — where a ``…Template`` file name means
        AppKit template rendering (alpha = ink, recolored for dark mode /
        highlight) and an ``@2x`` sibling file is picked up for Retina. An image the OS cannot
        load falls back to the text / app icon. ``menu`` is a puikit Menu
        opened on click; passing neither ``title`` nor ``image`` removes the
        item.

        ``badge`` is an ``(r, g, b)`` color for a small filled dot at the
        icon's top-right corner, the way an app marks something waiting to
        be seen (an unread error, a pending update); ``None`` (the default)
        shows none, and each call states the badge afresh. It is drawn *over*
        the image rather than baked into it, which is what lets it carry a
        color on macOS: a ``…Template`` image is ink only, recolored by the
        system, and stays so with a red dot beside it.

        ``on_click`` makes the item open the app's own window instead, the
        way a menu bar extra opens a popover and a tray icon a flyout: a
        primary click calls it on the main thread, and ``menu`` opens on a
        secondary click (right click, or Control-click on macOS); with no
        ``menu``, a secondary click calls it too. Without it
        any click opens ``menu``, as before. Each call states it afresh;
        ``tray_frame_px`` says where to put such a window. ``on_menu``, with
        ``on_click``, is called just before that menu opens, for the app to
        put its window away first, as a popover goes when its item's menu is
        opened. It has to do that at once: while the menu is open, macOS runs
        no ordinary timer, so an animation would wait for the menu."""
        raise CapabilityNotSupported("system_tray")

    def tray_frame_px(self) -> tuple[float, float, float, float] | None:
        """Where the tray item is: its ``(x, y, w, h)`` in the portable
        screen coordinates ``screen_frames()`` / ``WindowHandle.frame_px()``
        use, or None - no item, a backend without one, or an icon the OS
        keeps out of sight (Windows' overflow area while it is closed). A
        window opened from ``set_tray``'s ``on_click`` goes just below it
        (macOS's menu bar) or just above it (a taskbar at the bottom)."""
        return None

    def set_tray_highlighted(self, highlighted: bool) -> None:
        """Show the tray item pressed while the window it opened is open, as
        macOS does for a menu bar extra's popover. A no-op where the OS has
        no such look (Windows) or there is no item."""

    def set_tray_busy(self, busy: bool) -> None:
        """Show that the app works on, by a thin bar under the tray item's
        image, a short stroke moving along it: for work whose end is not
        known. It stays through ``set_tray`` calls until turned off. A no-op
        where the backend has no way to draw it, or there is no item."""

    def set_tray_blinking(self, blinking: bool) -> None:
        """Make the badge ``set_tray`` gave pulse: quickly to its full colour,
        and slowly fainter again, over and over, until turned off or the
        badge goes. A no-op without a badge, or where the backend cannot."""

    def post_notification(self, title: str, text: str = "",
                          on_click: Callable[[], None] | None = None) -> bool:
        """Post a native OS notification (capability "system_notifications").

        Notification Center on macOS, a toast on Windows. The OS decides
        whether it is shown: Focus or Do Not Disturb can hold it back.

        Returns whether it was handed to the OS. Where this returns False,
        nothing was posted: the
        base no-op, a macOS process with no application bundle or whose
        notifications the user has refused, or a Windows process with no tray
        icon to post from. macOS asks the user for permission the first time,
        and the first notification waits for the answer, so a refusal shows up
        as False from the next call on.

        ``on_click`` runs on the main thread when the user clicks the
        notification. It is held only as long as this process lives, and for a
        limited number of notifications. On Windows the OS does not say which
        notification was clicked, so only the latest one's runs."""
        return False

    def set_tray_image(self, image: str | None) -> None:
        """Swap the tray icon's image and nothing else - for animating it.

        ``set_tray`` states the whole item, menu included, and rebuilding a
        native menu several times a second is both wasteful and liable to
        disturb one the user has open. This keeps the menu, the tooltip and
        the badge as the last ``set_tray`` left them. ``image`` takes the
        same files ``set_tray`` does; ``None`` restores no image. Without a
        tray item (or without the capability) it does nothing - base no-op,
        so an animation driver can call it unconditionally."""

    def show_main_window(self) -> None:
        """Deprecated: ``main_window.show()``. Removed in PuiKit 2.0."""
        warn_deprecated("Backend.show_main_window()", use="Backend.main_window.show()",
                        removed_in="2.0")
        self._show_main_window()

    def hide_main_window(self) -> None:
        """Deprecated: ``main_window.hide()``. Removed in PuiKit 2.0."""
        warn_deprecated("Backend.hide_main_window()", use="Backend.main_window.hide()",
                        removed_in="2.0")
        self._hide_main_window()

    def is_main_window_visible(self) -> bool:
        """Deprecated: ``main_window.is_visible()``. Removed in PuiKit 2.0."""
        warn_deprecated("Backend.is_main_window_visible()",
                        use="Backend.main_window.is_visible()", removed_in="2.0")
        return self._is_main_window_visible()

    def is_main_window_active(self) -> bool:
        """Deprecated: ``main_window.is_active()``. Removed in PuiKit 2.0."""
        warn_deprecated("Backend.is_main_window_active()",
                        use="Backend.main_window.is_active()", removed_in="2.0")
        return self._is_main_window_active()

    def set_base_font(self, font: Font) -> None:
        """Replace the base font while the app runs: what ``base_font=`` at the
        constructor names, and through it the base unit (docs/font_system.md
        §3) and the size of every font that names none.

        Windows keep their pixel frames and hold more or fewer base units, so
        each gets a RESIZE event to lay out again and render. A widget that
        stored a length it measured re-measures on it. A Style naming its own
        ``Font.size`` keeps that size; that is the app's to restate.

        Before ``open()`` this is the same as having passed it to the
        constructor. Base is a no-op: a terminal has one font, and the backends
        that take a base font but not at run time (memory) keep theirs."""

    def set_appearance(self, appearance: str | None) -> None:
        """Pick the light or dark variant of what the OS draws for this app: the
        title bars on both GUI desktops, and on macOS the native menus too.
        ``"light"`` or ``"dark"`` pin it, None follows the OS. Nothing the Panel
        draws reads this; that is ``Panel.theme``.

        A backend never calls this for itself, so an app that does not ask gets
        the OS's own default. Windows does not recolor a title bar when the OS
        setting changes, so an app following the OS calls this again with None
        when ``effective_appearance()`` changes. Base is a no-op."""

    def set_system_bar_color(self, color: "Color | None") -> None:
        """The colour behind the system's own bars where they stay over the
        app: on Android one screen keeps its status bar (the clock, the
        battery), and the window starts under it, on a band of this colour -
        the app's top bar's, so the two read as one. Its icons are drawn dark
        or light to suit. None: the system's default. Base is a no-op."""

    def effective_appearance(self) -> str | None:
        """``"light"`` or ``"dark"``: what ``set_appearance`` pinned, otherwise
        what the OS says now. None where the backend cannot say. Read it to
        match a Theme to the OS; the OS sends no event, so poll."""
        return None

    def pointer_position_px(self) -> tuple[float, float] | None:
        """Where the pointer is **now**, in the portable screen coordinates
        ``screen_frames()`` / ``WindowHandle.frame_px()`` report. None where
        the backend cannot say (the base, a terminal).

        Asked of the OS rather than read off an event, and that is the whole
        point of it: a mouse event carries its position *relative to a
        window*, frozen when the event was posted (``locationInWindow`` on
        macOS, ``lParam`` on Windows). An app that **moves that window while
        the gesture runs** — dragging a frameless window by its content,
        resizing it from its top or left edge — cannot recover a screen
        position from such an event: adding the window's current origin to a
        location measured against its previous one overstates the travel by
        exactly the move, and the correction feeds the next frame. The window
        oscillates.

        A pointer position that never mentions a window is immune to that.
        Everything else should keep using the event: it is coalesced with the
        gesture, and this is the live pointer, which is a different question
        once events queue up."""
        return None

    def mark_screen(
        self,
        x: float,
        y: float,
        w: float | None = None,
        h: float | None = None,
        *,
        text: str = "",
        style: Style = DEFAULT_STYLE,
        radius: float | None = None,
        fill: bool = False,
        line_width: float = 1.0,
        max_width: float | None = None,
        timeout: float | None = None,
        flash: bool = False,
        above: int | None = None,
    ) -> ScreenMarker:
        """Draw a rectangle on the screen and return a handle to it
        (capability ``screen_markers``).

        Args:
            x, y: Top-left corner, in the portable screen coordinates
                ``screen_frames()`` reports.
            w, h: Size, or None to size to ``text``.
            text: What to draw inside, ``\n`` separating lines. A mark with
                no text is an outline or a wash of colour.
            style: ``fg`` strokes the outline and draws the text, ``bg``
                fills. The same two roles they have in ``draw_round_rect``.
            radius: Corner radius in device pixels; None for square corners.
                Dropped by a backend that outlines with separate edges.
            fill: Paint the interior with ``style.bg``.
            line_width: Outline thickness in device pixels.
            max_width: Wrap ``text`` at this width when sizing to content.
                **This is what opts into wrapping**: without it the only line
                breaks are the ones in the text. With an explicit ``w`` the
                text wraps to that instead, since there is a width to wrap to.
            timeout: Close it after this many seconds. What a tooltip wants,
                and portable in a way a fade is not.
            flash: Come up bright and settle to `style`, so the eye finds the
                mark on a screen it did not choose. A **colour** transition,
                which is why it is here at all: puikit already calls a colour
                flash a "highlight" and already tweens colour on a backend
                that cannot composite, so this asks for nothing an opacity
                fade would have asked for. Fading is still not offered - that
                one needs per-pixel alpha and would take the portability this
                whole shape exists for.
            above: Put the mark just above this window, of any application,
                instead of above everything: a window in front of it then
                covers the mark too. The OS's own number for the window: the
                ``CGWindowID`` on macOS, the ``HWND`` on Windows. The order
                is set once; see :meth:`ScreenMarker.restack`.

        Returns:
            A :class:`ScreenMarker`. The base returns one that is already
            closed, so a backend without the capability costs the caller
            nothing and needs no branch.
        """
        return ScreenMarker()

    #: The key this backend reads in ``platform_options`` (see
    #: :meth:`create_window`): the name :func:`create_backend` takes for it.
    #: Empty for a backend that takes no platform options.
    PLATFORM_NAME = ""

    def device_screens(self) -> "list[DeviceScreen]":
        """Every screen the device has, used or not (:class:`DeviceScreen`),
        the main window's first. Empty where the backend cannot say - every
        desktop backend today, whose monitors ``screen_frames()`` reports."""
        return []

    # --- the main window as a WindowHandle ----------------------------------

    @property
    def main_window(self) -> "MainWindowHandle":
        """The main window - the one the backend opened itself - as a
        :class:`WindowHandle`, so an app handles it the way it handles the
        windows ``create_window`` gives it: ``show()``, ``hide()``,
        ``is_visible()``, ``is_active()``, ``update_platform_options()``,
        ``size_units``. The same object every time. See
        :class:`MainWindowHandle` for what differs."""
        handle = self.__dict__.get("_main_window_handle")
        if handle is None:
            handle = self.__dict__["_main_window_handle"] = MainWindowHandle(self)
        return handle

    # What MainWindowHandle calls; a backend overrides these. Each base falls
    # back to an override of the deprecated public name, so a backend written
    # before main_window keeps working through the handle.

    def _legacy(self, name: str):
        own = getattr(type(self), name, None)
        return None if own is getattr(Backend, name) else own

    def _show_main_window(self) -> None:
        legacy = self._legacy("show_main_window")
        if legacy is not None:
            legacy(self)

    def _hide_main_window(self) -> None:
        legacy = self._legacy("hide_main_window")
        if legacy is not None:
            legacy(self)

    def _is_main_window_visible(self) -> bool:
        legacy = self._legacy("is_main_window_visible")
        return bool(legacy(self)) if legacy is not None else True

    def _is_main_window_active(self) -> bool:
        legacy = self._legacy("is_main_window_active")
        return bool(legacy(self)) if legacy is not None else self._is_main_window_visible()

    def _update_main_platform_options(self, platform_options) -> None:
        self._own_platform_options(platform_options, ())

    def create_window(self, width: int, height: int, title: str = "",
                      style: "WindowStyle | None" = None, *,
                      platform_options: "Mapping[str, Mapping[str, Any]] | None" = None,
                      start_hidden: bool = False,
                      ) -> WindowHandle:
        """Create a secondary window (base units). UI-thread-only. The main
        window (the backend itself) must be open first — secondary windows
        share its base unit and fonts. Bind a Panel with
        ``Panel(backend, window=handle)``.

        The window is on the screen at once, before anything is drawn in it.
        With ``start_hidden`` it is not until ``show()``, so it can be placed
        and rendered first.

        ``platform_options`` holds what only one platform understands, keyed
        by the platform's backend name, so an app passes the same dict to
        every backend and each reads its own entry, ignoring the others::

            backend.create_window(40, 8, platform_options={
                "android": {"display": "main"},
            })

        A backend refuses an option it does not know in its own entry
        (``ValueError``), so a misspelling does not pass unnoticed. Which
        options each backend takes is in its ``create_window``."""
        raise CapabilityNotSupported("multi_window")

    def _own_platform_options(self, platform_options, known: tuple[str, ...]) -> dict:
        """This backend's entry of ``platform_options`` (empty when there is
        none), checked against the option names it takes."""
        if platform_options is None:
            return {}
        if not isinstance(platform_options, Mapping):
            raise TypeError("platform_options must be a mapping of platform name to options")
        own = platform_options.get(self.PLATFORM_NAME) if self.PLATFORM_NAME else None
        if own is None:
            return {}
        unknown = sorted(set(own) - set(known))
        if unknown:
            raise ValueError(f"unknown {self.PLATFORM_NAME} window option(s): {', '.join(unknown)}"
                             f" (known: {', '.join(known) or 'none'})")
        return dict(own)

    @contextmanager
    def _window_scope(self, window: WindowHandle | None):
        """Route rendering (draw primitives, present, size queries) to
        ``window`` for the duration. The Panel brackets render/dispatch with
        this; the base is a no-op so single-window backends cost nothing."""
        yield

    # --- UI-thread guard ------------------------------------------------------

    def _note_ui_thread(self) -> None:
        """Record the calling thread as the UI thread. Every backend's open()
        calls this, so UI-thread-only APIs can enforce their contract via
        _assert_ui_thread and misuse fails identically on every backend —
        instead of diverging per platform (e.g. an NSTimer scheduled from a
        worker thread attaches to that thread's non-running run loop and
        silently never fires).

        It is also where the UI-thread stall detector (:mod:`puikit._watchdog`)
        picks up its subject: whichever thread runs the loop is the one whose
        stalls matter."""
        self._ui_thread_ident = threading.get_ident()
        _watchdog.install(threading.current_thread())

    def _assert_ui_thread(self, api: str) -> None:
        """Raise when called off the UI thread. Inert until _note_ui_thread
        has run (i.e. before open()), so headless construction in tests is
        unaffected."""
        ui = getattr(self, "_ui_thread_ident", None)
        if ui is not None and threading.get_ident() != ui:
            raise RuntimeError(
                f"{api} must be called from the UI thread; from a worker "
                f"thread, hand it over with call_on_main_thread(lambda: {api}(...))."
            )

    def _watch_handler(self, handler: EventHandler) -> EventHandler:
        """``handler``, bracketed for the UI-thread stall detector.

        Event loops pass the app's handler through this on the way in, so a
        handler that takes too long is reported with the stack it was in. Returns
        the handler unchanged while the detector is off (see puikit._watchdog),
        which is why a loop may wrap on every iteration."""
        return _watchdog.wrap_handler(handler)

    def _watch_callback(self, callback: Callable, label: str = "timer callback") -> Callable:
        """``callback``, bracketed the same way for the stall detector. For the
        UI-thread work a backend runs outside event dispatch — a timer firing."""
        return _watchdog.wrap_callback(callback, label)

    def _watchdog_paused(self):
        """Stop the stall detector's clock around a nested OS loop — a native
        menu tracking session, an OS drag, a shell-out. The app is not painting
        because the user is busy in that loop, which is not a stall."""
        return _watchdog.paused()

    def input_pending(self) -> bool:
        """True while user input (a key, a mouse button, the wheel) is waiting
        in the queue, not yet dispatched. Panel.render reads it to skip a frame
        the next event would replace anyway. The base answers False — every
        frame is drawn — which is always correct, only slower under a flood."""
        return False

    def call_later(self, delay_seconds: float, callback: Callable[[], None]) -> Callable[[], None]:
        """Schedule ``callback`` to run once on the UI thread after
        ``delay_seconds``. Returns a zero-argument cancel function; calling it
        after the timer fired is a harmless no-op.

        UI-thread-only, and enforced: once the backend is open, calling this
        (or the returned cancel) from another thread raises RuntimeError on
        every backend. From a worker thread, pair with
        ``call_on_main_thread``. The base implementation rides the animation
        tick (so any backend with ``animation_ticks`` gets a working timer at
        tick granularity); native backends override it with a real OS timer
        (NSTimer / WM_TIMER)."""
        self._assert_ui_thread("call_later")
        # A timer callback runs on the UI thread outside any event dispatch, so
        # it is bracketed here rather than by the loop's handler wrapper.
        callback = _watchdog.wrap_callback(callback, "timer callback")
        deadline = time.monotonic() + delay_seconds
        state = {"cancelled": False}

        def _tick() -> bool:
            if state["cancelled"]:
                return False
            if time.monotonic() >= deadline:
                state["cancelled"] = True
                callback()
                return False
            return True

        self.request_animation_ticks(_tick)

        def cancel() -> None:
            self._assert_ui_thread("cancel (from call_later)")
            state["cancelled"] = True

        return cancel

    # --- shell-out ----------------------------------------------------------

    @contextmanager
    def suspended(self):
        """Temporarily hand the display back to the terminal/OS so a full-screen
        child process (an editor, a subshell) can own it, then reclaim it.

        The base implementation is a no-op: on GUI backends a launched program
        opens in its own window and nothing needs releasing. Terminal backends
        override this to leave curses/raw mode on entry and restore it on exit.
        Use as ``with backend.suspended(): subprocess.run(...)``."""
        # The child owns the display (or its own window) and the caller blocks
        # until it exits — a deliberate wait, not a stall worth reporting.
        with _watchdog.paused():
            yield
