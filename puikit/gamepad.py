"""Gamepad buttons: where a button is, then what key it stands for.

A platform names its face buttons after letters (Android's
``KEYCODE_BUTTON_A``), but which physical button carries which letter is not
fixed - some pads have A at the bottom of the four, others on the right, and
handhelds let the user swap them. So a press is resolved in two steps, each a
plain table:

1. **Layout** - face-button letter -> physical position (``"a"`` ->
   ``"south"``). Only the four face buttons vary; the shoulders, triggers,
   START / SELECT, the stick clicks and the D-pad are named for where they are.
2. **Keys** - a position, with the gamepad modifiers held, -> the key it
   delivers. The confirm and cancel buttons are keys of their own,
   ``"south"`` -> ``"confirm"`` and ``"east"`` -> ``"cancel"``, which stand for
   Enter and Escape (``event.KEY_EQUIVALENTS``): every widget that answers
   those answers them (``Event.means``), and an app can still bind them apart
   from the keyboard. The rest become keyboard keys: the D-pad -> the arrows,
   ``"l1-dpad_down"`` -> ``"pagedown"``. A combination the table does not list arrives as itself -
   the position as the event's key, the held gamepad modifiers in its
   modifiers - for the app's own bindings (XeFM writes it ``L1-DPAD_LEFT``,
   like ``Alt-LEFT``).

**Gamepad modifiers.** L1 and R1 act as modifiers by default: held, they
change what the next button means. Pressed and released alone - no other
button in between - one is a key of its own, ``l1`` / ``r1``, on the release
(an app can step through its tabs with them). A combination is written
modifier first, ``l1-dpad_down``, ``l1-r1-north``.

Which buttons are modifiers is the app's to choose (``Backend.set_gamepad``):
someone who keeps their index fingers on the triggers picks L2 and R2. Any of
:data:`MODIFIER_CHOICES` may be one - the shoulders, the triggers, the stick
clicks; the face buttons and the D-pad never are. The default key table
follows: its paging goes with the first modifier, whichever button that is.
"""

from __future__ import annotations

from collections.abc import Mapping

# --- positions -----------------------------------------------------------------

SOUTH = "south"     # the four face buttons, by where they sit
EAST = "east"
WEST = "west"
NORTH = "north"
DPAD_UP = "dpad_up"
DPAD_DOWN = "dpad_down"
DPAD_LEFT = "dpad_left"
DPAD_RIGHT = "dpad_right"
L1 = "l1"           # shoulder buttons, then the triggers behind them
R1 = "r1"
L2 = "l2"
R2 = "r2"
START = "start"
SELECT = "select"
THUMB_L = "thumb_l"  # pressing a stick in
THUMB_R = "thumb_r"

FACE = (SOUTH, EAST, WEST, NORTH)
POSITIONS = (*FACE, DPAD_UP, DPAD_DOWN, DPAD_LEFT, DPAD_RIGHT,
             L1, R1, L2, R2, START, SELECT, THUMB_L, THUMB_R)

#: The buttons that act as modifiers by default, in the order a combination
#: names them.
MODIFIERS = (L1, R1)

#: The buttons that may be modifiers: not the face buttons or the D-pad, which
#: a widget needs as keys, nor START / SELECT.
MODIFIER_CHOICES = (L1, R1, L2, R2, THUMB_L, THUMB_R)

# --- layout: button -> position ---------------------------------------------

#: Where the lettered face buttons sit: Android's own assumption (A at the
#: bottom). A pad with A on the right is {"a": EAST, "b": SOUTH, "x": NORTH,
#: "y": WEST}.
DEFAULT_LAYOUT: dict[str, str] = {"a": SOUTH, "b": EAST, "x": WEST, "y": NORTH}

#: The buttons whose name is already their position (platform name -> position).
FIXED_BUTTONS: dict[str, str] = {
    "dpad_up": DPAD_UP, "dpad_down": DPAD_DOWN,
    "dpad_left": DPAD_LEFT, "dpad_right": DPAD_RIGHT,
    "l1": L1, "r1": R1, "l2": L2, "r2": R2,
    "start": START, "select": SELECT,
    "thumbl": THUMB_L, "thumbr": THUMB_R,
}

# --- keys: (modifiers-)position -> key ------------------------------------------

#: Where the confirm button may sit; the cancel button is the other one.
CONFIRM_CHOICES = (SOUTH, EAST)


def default_keys(modifiers=MODIFIERS, confirm: str = SOUTH) -> dict[str, str]:
    """What a widget needs to be driven by a pad alone: confirm and cancel
    (``confirm`` / ``cancel``, standing for Enter and Escape), the arrows, and paging with the first of ``modifiers`` held (L1 by
    default).

    ``confirm`` is where the confirm button sits, one of
    :data:`CONFIRM_CHOICES`: the bottom button by default, as on Android and
    an Xbox pad; the right one where the custom is the other way round (a
    Nintendo-style handheld, whose A is on the right). Cancel is the other."""
    if confirm not in CONFIRM_CHOICES:
        raise ValueError(f"gamepad confirm must be one of {', '.join(CONFIRM_CHOICES)}: {confirm!r}")
    keys = {
        confirm: "confirm",
        EAST if confirm == SOUTH else SOUTH: "cancel",
        DPAD_UP: "up",
        DPAD_DOWN: "down",
        DPAD_LEFT: "left",
        DPAD_RIGHT: "right",
    }
    if modifiers:
        keys[f"{modifiers[0]}-{DPAD_UP}"] = "pageup"
        keys[f"{modifiers[0]}-{DPAD_DOWN}"] = "pagedown"
    return keys


#: The key table with the default modifiers.
DEFAULT_KEYS: dict[str, str] = default_keys()


def combination(modifiers, position: str, order=MODIFIERS) -> str:
    """The table key for ``position`` pressed with ``modifiers`` held, the
    modifiers named in ``order`` (the map's own)."""
    held = [m for m in order if m in modifiers]
    return "-".join([*held, position])


class GamepadMap:
    """Resolves gamepad presses, keeping which modifiers are held."""

    def __init__(self, layout: Mapping[str, str] = DEFAULT_LAYOUT,
                 keys: Mapping[str, str] | None = None,
                 modifiers=MODIFIERS, confirm: str = SOUTH):
        """``modifiers``: the positions that act as modifiers, in the order a
        combination names them - each one of :data:`MODIFIER_CHOICES`.
        ``keys`` defaults to :func:`default_keys` for them and ``confirm``,
        where the confirm button sits."""
        modifiers = tuple(modifiers)
        wrong = [m for m in modifiers if m not in MODIFIER_CHOICES]
        if wrong or len(set(modifiers)) != len(modifiers):
            raise ValueError(f"gamepad modifiers must be distinct, from "
                             f"{', '.join(MODIFIER_CHOICES)}: {modifiers!r}")
        self.modifiers = modifiers
        self.layout = {**FIXED_BUTTONS, **layout}
        self.confirm = confirm
        self.keys = dict(default_keys(modifiers, confirm) if keys is None else keys)
        self.held: set[str] = set()
        #: Modifiers held with no other button pressed since they went down:
        #: released, each is a key of its own.
        self._alone: set[str] = set()

    def position(self, button: str) -> str | None:
        """The physical position of a platform button, None when unknown."""
        return self.layout.get(button)

    def press(self, button: str) -> tuple[str, frozenset[str]] | None:
        """A button went down: ``(key, gamepad modifiers)`` to deliver, or
        None (a modifier, or a button the layout does not know). A listed
        combination becomes its key with no gamepad modifiers left; an
        unlisted one is the position itself, the held modifiers beside it."""
        position = self.position(button)
        if position is None:
            return None
        if position in self.modifiers:
            self.held.add(position)
            self._alone = {position} if len(self.held) == 1 else set()
            return None
        self._alone.clear()
        key = self.keys.get(combination(self.held, position, self.modifiers))
        if key is not None:
            return key, frozenset()
        return position, frozenset(self.held)

    def release(self, button: str) -> tuple[str, frozenset[str]] | None:
        """A button went up: a modifier stops being held. One pressed and
        released alone is delivered now, as ``(its position, no modifiers)``
        through the key table like any press; None otherwise."""
        position = self.position(button)
        if position not in self.modifiers:
            return None
        self.held.discard(position)
        if position not in self._alone:
            return None
        self._alone.discard(position)
        return self.keys.get(position, position), frozenset()
