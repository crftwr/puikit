"""Event model shared by all backends.

Backends translate native input into Event objects. Backend-specific extras
travel in ``hints`` so the core model stays uniform.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EventType(str, Enum):
    KEY = "key"
    # A backend reports a raw left-button press and release as MOUSE_DOWN /
    # MOUSE_UP; the Panel owns the press→activate gesture, synthesizing a
    # MOUSE_CLICK only on a release over the same widget the press began on (so a
    # drag-off cancels). Widgets that need the raw press (drag-select) handle
    # MOUSE_DOWN; widgets that act on activation handle MOUSE_CLICK. A backend
    # with no press/release distinction may still emit MOUSE_CLICK directly.
    MOUSE_DOWN = "mouse_down"
    MOUSE_UP = "mouse_up"
    MOUSE_CLICK = "mouse_click"
    MOUSE_DRAG = "mouse_drag"
    MOUSE_MOVE = "mouse_move"
    MOUSE_SCROLL = "mouse_scroll"
    # A touch screen's long press: the gesture asking for a context menu at a
    # point (``x``/``y``, positioned like a click). Only a widget that offers
    # one - the menu of what is under the finger - acts on it; everything
    # else ignores it, so a press held on a button, a tab or a dialog does
    # nothing rather than click it (a long press used to arrive as a right
    # click, and most widgets act on any click). A pointer's right click
    # stays a right-button MOUSE_CLICK; a widget with a context menu takes
    # both. When one is handled the Panel asks the backend for its
    # acknowledgement (``Backend.touch_feedback``: a short vibration).
    CONTEXT_MENU = "context_menu"
    # Files were dropped onto the window from another app (drop-IN, the
    # ``drag_and_drop`` capability). Positioned like a mouse event (``x``/``y`` in
    # base units, at the drop point); the dropped filesystem paths travel in
    # ``hints["paths"]`` (a list of str). Backends without the capability never
    # emit it. ``hints["operation"]`` is the operation the user asked for with
    # the platform's drag modifiers — "copy", "move" or "link" — or None when
    # they held none, leaving the default (same volume: move, else copy, as
    # Finder and Explorer do) to the app, which knows where the drop lands.
    # ``modifiers`` holds the keys held at the drop.
    FILE_DROP = "file_drop"
    # Files dragged over a widget, before any drop: positioned like FILE_DROP,
    # with the same ``hints["paths"]``, ``hints["operation"]`` and
    # ``modifiers``. It asks what dropping here would do, so the cursor badge
    # can say so: a widget that knows answers by setting ``hints["effect"]`` to
    # "copy", "move", "link" or "none" (refused). Unanswered, the backend shows
    # the operation the modifiers ask for, else a copy. Sent on every pointer
    # move during the drag, so an answer must be cheap; it is not a request to
    # repaint.
    FILE_DRAG_OVER = "file_drag_over"
    IME_COMPOSITION = "ime_composition"
    RESIZE = "resize"


@dataclass(frozen=True)
class Event:
    type: EventType
    # KEY: symbolic key name ("up", "enter", "escape", "a", ...). A gamepad's
    # confirm and cancel buttons are keys of their own, "confirm" and "cancel"
    # (:data:`KEY_EQUIVALENTS`): test for what a key does with :meth:`means`.
    key: str | None = None
    # KEY: printable character, if any
    char: str | None = None
    # Mouse events: position in base-unit coordinates. May be fractional on
    # pixel-layout backends until translated() floors to whole widget-local units.
    x: float | None = None
    y: float | None = None
    # MOUSE_CLICK / MOUSE_DRAG: "left", "middle", "right"; MOUSE_CLICK also
    # "back" / "forward" (the side buttons), reported as an atomic click on press.
    # Every mouse event carries the keyboard ``modifiers`` held with it, on
    # every backend that can see them.
    button: str | None = None
    # MOUSE_SCROLL: positive = up/away, negative = down/toward (a discrete notch).
    # A precise (trackpad) scroll also carries sub-unit deltas in hints:
    # ``scroll_units`` (vertical) and ``scroll_units_x`` (horizontal), in base
    # units, for pixel-granular smooth scrolling. One with no position (x and y
    # None) is aimed at the focus, as a key is - a gamepad's stick scrolls what
    # has focus, wherever the pointer last was (:func:`aimed_at_focus`).
    scroll: int = 0
    modifiers: frozenset[str] = frozenset()
    # Mouse events whose x/y the Panel pulled back onto the widget's edge (a
    # gesture dragged out of the window) also carry the *unclamped* pointer
    # position here, as ``pointer_x`` / ``pointer_y`` in the same coordinates as
    # x/y. Absent means x/y already is the pointer. A widget that reacts to how
    # far outside itself a drag has gone (edge auto-scroll) reads it; everything
    # else ignores it and sees the clamped, in-bounds coordinate as before.
    hints: dict[str, Any] = field(default_factory=dict)

    def means(self, key: str) -> bool:
        """Whether this KEY event does what keyboard ``key`` does: it is that
        key, or a key that stands for it (:data:`KEY_EQUIVALENTS` - the
        gamepad's ``confirm`` means ``enter``, its ``cancel`` ``escape``).
        A widget that closes on Escape tests ``event.means("escape")``, so the
        cancel button closes it too, while an app can still bind ``cancel``
        apart from Escape."""
        return self.key == key or KEY_EQUIVALENTS.get(self.key or "") == key

    @property
    def keyboard_key(self) -> str | None:
        """The keyboard key this KEY event stands for: ``enter`` for the
        gamepad's ``confirm``, ``escape`` for its ``cancel``, else ``key``
        itself. What a terminal sends to the program in it."""
        return KEY_EQUIVALENTS.get(self.key or "", self.key)

    def translated(self, dx: float, dy: float) -> "Event":
        """A copy with mouse coordinates shifted by (dx, dy).

        Coordinates keep their sub-unit precision (pixel-layout backends place
        widgets at fractional base-unit origins): the shift is a pure
        translation, so routing hit-tests a widget's edges exactly where it was
        drawn — matching the geometric hover/press cue, which reads the raw
        pointer. Widgets that address a whole cell (a list row, a text column)
        floor the value themselves where they need it."""
        if self.x is None or self.y is None:
            return self
        hints = self.hints
        if "pointer_x" in hints or "pointer_y" in hints:
            # The unclamped pointer is in the same frame as x/y, so it has to
            # travel with them — otherwise it reads as this widget's coordinate
            # while still measured from an ancestor's origin. Copied, never
            # mutated: one hints dict is shared by every translation of an event.
            hints = {**hints}
            if "pointer_x" in hints:
                hints["pointer_x"] += dx
            if "pointer_y" in hints:
                hints["pointer_y"] += dy
        return Event(
            type=self.type,
            key=self.key,
            char=self.char,
            x=self.x + dx,
            y=self.y + dy,
            button=self.button,
            scroll=self.scroll,
            modifiers=self.modifiers,
            hints=hints,
        )


#: Keys that are not on a keyboard but do what a keyboard key does: a
#: gamepad's confirm button (A on most pads) and cancel button (B) arrive as
#: ``confirm`` and ``cancel`` (``puikit.gamepad``), so an app can give them a
#: meaning of their own - the file list's cancel going up a level - while every
#: widget that answers Enter or Escape answers them too (:meth:`Event.means`).
KEY_EQUIVALENTS: dict[str, str] = {
    "confirm": "enter",
    "cancel": "escape",
}


#: Control characters that name a contract key, shared by every backend that
#: reads characters (keyboard contract §1, §4a). A backend adds only what is
#: its own — macOS's keypad Enter (0x03) and back-tab (0x19) — never by copying
#: this: a terminal that took 0x03 as enter would turn Ctrl+C into Enter.
#:
#: On a terminal these also decide Ctrl+I/J/M/H and Ctrl+[, which send the very
#: bytes of Tab, Enter (LF, CR), Backspace and Escape; there the named key wins.
#: A GUI backend sees the letter key and delivers Ctrl+letter instead.
CONTROL_CHAR_KEYS = {
    "\t": "tab",
    "\n": "enter",
    "\r": "enter",
    "\x1b": "escape",
    "\x08": "backspace",
    # 0x7F: what a terminal's Backspace sends, and Ctrl+Backspace on Windows.
    "\x7f": "backspace",
}


def is_typed_char(char: str) -> bool:
    """Whether ``char`` is a character a key can produce as text: what
    ``str.isprintable()`` accepts, plus every space separator (category Zs).

    ``isprintable()`` alone admits only the ASCII space among the Zs characters,
    so the IDEOGRAPHIC SPACE (U+3000) that a Japanese IME types for the space
    bar, and NO-BREAK SPACE (U+00A0), were dropped at every backend and never
    reached a text field (xefm#508)."""
    return char.isprintable() or (
        len(char) == 1 and unicodedata.category(char) == "Zs")


def char_key_event(char: str, modifiers: frozenset[str] = frozenset()) -> "Event":
    """Build a KEY ``Event`` for a single *produced printable character*, applying
    the keyboard contract (``doc/dev/PUIKIT_KEYBOARD_CONTRACT.md``) in one place
    so every backend agrees on the printable-glyph case:

    - **space** -> ``key="space"`` (a named key, so ``Shift+Space`` is expressible
      like ``Shift+A``), with ``char=" "`` kept so text fields still insert it.
    - **a letter** -> ``key`` lowercased, ``char`` as typed, ``modifiers`` kept —
      so ``Shift+A`` is ``key="a"`` + ``{"shift"}``, distinct from ``"a"`` (Rule 2).
    - **anything else** (digit, punctuation, shifted symbol) -> the produced glyph
      *is* the identity (Rule 3). Shift is already baked into that glyph, so it is
      **dropped** from ``modifiers``; ``ctrl``/``alt``/``cmd`` stay (they don't
      change the glyph). This is why ``Shift+1`` is ``("!", {})`` on every
      backend, never ``("!", {"shift"})`` on one and ``("!", {})`` on another.

    Each backend still translates its own named / control / function keys; this
    owns only the printable-glyph path they all share. ``modifiers`` is whatever
    the backend can detect (a terminal reports none for a printable; a GUI window
    reports the real chord)."""
    if char == " ":
        return Event(type=EventType.KEY, key="space", char=" ", modifiers=modifiers)
    if char.isalpha():
        return Event(type=EventType.KEY, key=char.lower(), char=char, modifiers=modifiers)
    return Event(type=EventType.KEY, key=char, char=char, modifiers=modifiers - {"shift"})


def aimed_at_focus(event: "Event") -> bool:
    """Whether ``event`` is a scroll with no position - a gamepad's stick -
    which the Panel and the containers route to the focused widget, as a key,
    rather than to the widget under a pointer."""
    return event.type is EventType.MOUSE_SCROLL and event.x is None
