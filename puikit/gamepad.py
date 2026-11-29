"""Gamepad buttons: where a button is, then what it means.

A platform names its buttons after letters (Android's ``KEYCODE_BUTTON_A``),
but which physical button carries which letter is not fixed: an Xbox-style
pad has A at the bottom of the face buttons, a Nintendo-style one has it on
the right, and handhelds let the user swap them. So a button press is
resolved in two steps, each a plain table:

1. **Layout** - platform button name -> physical position
   (``"a"`` -> ``"face_south"``). Facts about the device.
2. **Meanings** - position -> the key the app receives. The confirm and cancel
   positions become ``"enter"`` and ``"escape"``, which every PuiKit widget
   already answers; every other position arrives under its own name,
   ``"gamepad_<position>"`` (``"gamepad_face_north"``, ``"gamepad_l2"``), for the
   app's own key bindings.

Neither table is user-configurable yet. A backend holds a :class:`GamepadMap`
built from the defaults, so choosing another layout or meaning later is
handing it different tables, not changing the backend.

The D-pad is not here: platforms deliver it as the arrow keys already.
"""

from __future__ import annotations

from collections.abc import Mapping

# --- physical positions ------------------------------------------------------

FACE_SOUTH = "face_south"   # bottom face button
FACE_EAST = "face_east"     # right face button
FACE_WEST = "face_west"     # left face button
FACE_NORTH = "face_north"   # top face button
L1 = "l1"                   # shoulder buttons, then the triggers behind them
R1 = "r1"
L2 = "l2"
R2 = "r2"
START = "start"
SELECT = "select"
THUMB_L = "thumb_l"         # pressing a stick in
THUMB_R = "thumb_r"

POSITIONS = (FACE_SOUTH, FACE_EAST, FACE_WEST, FACE_NORTH, L1, R1, L2, R2,
             START, SELECT, THUMB_L, THUMB_R)

# --- layouts: platform button -> position --------------------------------------

#: Shared by both Android layouts: everything but the four face buttons.
_ANDROID_COMMON = {
    "l1": L1, "r1": R1, "l2": L2, "r2": R2,
    "start": START, "select": SELECT,
    "thumbl": THUMB_L, "thumbr": THUMB_R,
}

#: Android button names (``KEYCODE_BUTTON_<NAME>``, lower-cased) -> position.
#: ``xbox`` is what Android itself assumes - A at the bottom - and the default.
ANDROID_LAYOUTS: dict[str, dict[str, str]] = {
    "xbox": {"a": FACE_SOUTH, "b": FACE_EAST, "x": FACE_WEST, "y": FACE_NORTH,
             **_ANDROID_COMMON},
    "nintendo": {"a": FACE_EAST, "b": FACE_SOUTH, "x": FACE_NORTH, "y": FACE_WEST,
                 **_ANDROID_COMMON},
}

# --- meanings: position -> key ----------------------------------------------------

#: The positions with a meaning every widget understands: confirm at the
#: bottom, cancel on the right - the convention Android and most pads follow.
DEFAULT_MEANINGS: dict[str, str] = {
    FACE_SOUTH: "enter",
    FACE_EAST: "escape",
}

#: Prefix of the key name a position without a meaning arrives under.
KEY_PREFIX = "gamepad_"


class GamepadMap:
    """Resolves a platform button name to the key an app receives."""

    def __init__(self, layout: Mapping[str, str],
                 meanings: Mapping[str, str] = DEFAULT_MEANINGS):
        self.layout = dict(layout)
        self.meanings = dict(meanings)

    def position(self, button: str) -> str | None:
        """The physical position of a platform button, None when unknown."""
        return self.layout.get(button)

    def key(self, button: str) -> str | None:
        """The key for a platform button: its position's meaning, else
        ``gamepad_<position>``; None for a button the layout does not know."""
        position = self.position(button)
        if position is None:
            return None
        return self.meanings.get(position, KEY_PREFIX + position)
