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
    assert gmap.press("a") == ("enter", frozenset())
    assert gmap.press("b") == ("escape", frozenset())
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
    assert gmap.press("a") == ("escape", frozenset())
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
