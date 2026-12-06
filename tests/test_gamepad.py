"""puikit.gamepad: a button resolves through its layout, then the key table,
with L1 / R1 held as gamepad modifiers."""

from puikit.gamepad import (DEFAULT_KEYS, DEFAULT_LAYOUT, EAST, FACE, NORTH, POSITIONS,
                            SOUTH, WEST, GamepadMap, combination)


def test_the_default_layout_places_the_four_letters_on_the_four_faces():
    assert set(DEFAULT_LAYOUT.values()) == set(FACE)
    assert (DEFAULT_LAYOUT["a"], DEFAULT_LAYOUT["b"]) == (SOUTH, EAST)


def test_every_table_key_names_known_positions():
    for spec in DEFAULT_KEYS:
        assert spec.split("-")[-1] in POSITIONS


def test_combinations_name_modifiers_first_in_a_fixed_order():
    assert combination({"r1", "l1"}, NORTH) == "l1-r1-north"
    assert combination(set(), WEST) == "west"


def test_confirm_cancel_and_arrows_by_default():
    gmap = GamepadMap()
    assert gmap.press("a") == ("confirm", frozenset())
    assert gmap.press("b") == ("cancel", frozenset())
    assert gmap.press("dpad_up") == ("up", frozenset())
    assert gmap.press("y") == ("north", frozenset())
    assert gmap.press("start") == ("start", frozenset())
    assert gmap.press("unknown") is None


def test_modifiers_are_held_until_released():
    gmap = GamepadMap()
    assert gmap.press("l1") is None
    assert gmap.press("r1") is None
    assert gmap.press("x") == ("west", frozenset({"l1", "r1"}))
    gmap.release("r1")
    assert gmap.press("dpad_up") == ("pageup", frozenset())
    gmap.release("l1")
    assert gmap.press("dpad_up") == ("up", frozenset())


def test_the_layout_is_only_the_face_letters():
    gmap = GamepadMap({"a": EAST, "b": SOUTH, "x": NORTH, "y": WEST})
    assert gmap.press("a") == ("cancel", frozenset())
    assert gmap.press("l2") == ("l2", frozenset())     # fixed buttons unaffected


def test_a_modifier_tapped_alone_is_a_key_of_its_own():
    from puikit.gamepad import GamepadMap
    pad = GamepadMap()
    assert pad.press("l1") is None
    assert pad.release("l1") == ("l1", frozenset())
    # Used as a modifier, it stays one: no key of its own on release.
    pad.press("l1")
    assert pad.press("dpad_down") == ("pagedown", frozenset())
    assert pad.release("l1") is None
    # Both shoulders together: neither is alone.
    pad.press("l1"); pad.press("r1")
    assert pad.release("r1") is None and pad.release("l1") is None


def test_the_triggers_can_be_the_modifiers():
    gmap = GamepadMap(modifiers=("l2", "r2"))
    assert gmap.press("l2") is None
    assert gmap.press("dpad_down") == ("pagedown", frozenset())  # paging follows
    assert gmap.press("x") == ("west", frozenset({"l2"}))
    assert gmap.release("l2") is None
    # L1 is a plain button now, a key on the press.
    assert gmap.press("l1") == ("l1", frozenset())
    assert gmap.press("l2") is None
    assert gmap.release("l2") == ("l2", frozenset())             # tapped alone


def test_combinations_follow_the_maps_own_order():
    gmap = GamepadMap(modifiers=("r2", "l2"))
    gmap.press("l2"); gmap.press("r2")
    assert gmap.press("y") == ("north", frozenset({"l2", "r2"}))
    assert combination({"l2", "r2"}, NORTH, ("r2", "l2")) == "r2-l2-north"


def test_no_modifiers_at_all():
    gmap = GamepadMap(modifiers=())
    assert gmap.press("l1") == ("l1", frozenset())
    assert gmap.press("dpad_down") == ("down", frozenset())


def test_a_face_button_or_the_dpad_cannot_be_a_modifier():
    import pytest
    for wrong in (("south",), ("dpad_up",), ("start",), ("l1", "l1")):
        with pytest.raises(ValueError):
            GamepadMap(modifiers=wrong)


def test_set_gamepad_on_any_backend():
    from puikit.backends.memory_backend import MemoryBackend
    backend = MemoryBackend(width=10, height=5)
    backend.set_gamepad(modifiers=("l2", "r2"))
    assert backend.gamepad.modifiers == ("l2", "r2")
    backend.set_gamepad()
    assert backend.gamepad.modifiers == ("l1", "r1")


def test_confirm_and_cancel_mean_enter_and_escape():
    from puikit.event import Event, EventType

    confirm = Event(EventType.KEY, key="confirm")
    cancel = Event(EventType.KEY, key="cancel")
    assert confirm.means("enter") and not confirm.means("escape")
    assert cancel.means("escape") and not cancel.means("enter")
    assert (confirm.keyboard_key, cancel.keyboard_key) == ("enter", "escape")
    enter = Event(EventType.KEY, key="enter")
    assert enter.means("enter") and not enter.means("confirm")
    assert enter.keyboard_key == "enter"


def test_confirm_on_the_right_puts_cancel_at_the_bottom():
    from puikit.gamepad import default_keys
    keys = default_keys(confirm=EAST)
    assert (keys[EAST], keys[SOUTH]) == ("confirm", "cancel")
    gmap = GamepadMap(confirm=EAST)
    assert gmap.press("a") == ("cancel", frozenset())     # A at the bottom
    assert gmap.press("b") == ("confirm", frozenset())


def test_confirm_must_be_the_bottom_or_the_right_button():
    import pytest
    with pytest.raises(ValueError):
        GamepadMap(confirm=NORTH)


def test_set_gamepad_chooses_the_confirm_button():
    from puikit.backends.memory_backend import MemoryBackend
    backend = MemoryBackend(width=10, height=5)
    backend.set_gamepad(confirm=EAST)
    assert backend.gamepad.confirm == EAST
    backend.set_gamepad()
    assert backend.gamepad.confirm == SOUTH
