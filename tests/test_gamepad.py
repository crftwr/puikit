"""puikit.gamepad: a button resolves through its layout, then a meaning."""

from puikit.gamepad import (ANDROID_LAYOUTS, DEFAULT_MEANINGS, FACE_EAST, FACE_NORTH,
                            FACE_SOUTH, FACE_WEST, POSITIONS, GamepadMap)


def test_layouts_place_every_android_button_on_a_known_position():
    for layout in ANDROID_LAYOUTS.values():
        assert set(layout.values()) <= set(POSITIONS)
        assert {layout[b] for b in "abxy"} == {FACE_SOUTH, FACE_EAST, FACE_WEST, FACE_NORTH}


def test_xbox_and_nintendo_swap_the_face_letters():
    xbox, nintendo = ANDROID_LAYOUTS["xbox"], ANDROID_LAYOUTS["nintendo"]
    assert (xbox["a"], xbox["b"]) == (FACE_SOUTH, FACE_EAST)
    assert (nintendo["a"], nintendo["b"]) == (FACE_EAST, FACE_SOUTH)


def test_meanings_cover_confirm_and_cancel_only_by_default():
    assert DEFAULT_MEANINGS == {FACE_SOUTH: "enter", FACE_EAST: "escape"}


def test_a_position_without_a_meaning_keeps_its_name():
    gmap = GamepadMap(ANDROID_LAYOUTS["xbox"])
    assert gmap.key("y") == "gamepad_face_north"
    assert gmap.key("start") == "gamepad_start"
    assert gmap.key("unknown") is None


def test_meanings_are_a_table_of_their_own():
    gmap = GamepadMap(ANDROID_LAYOUTS["xbox"], {FACE_NORTH: "space"})
    assert gmap.key("y") == "space"
    assert gmap.key("a") == "gamepad_face_south"
