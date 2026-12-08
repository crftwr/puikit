"""The least height of a part a finger taps (Backend.tap_height): a touch
screen's rows, menu items and controls are at least that tall, and nothing
changes anywhere else."""

from types import SimpleNamespace

from puikit import Panel, PROFILE_GUI_DESKTOP, PROFILE_TUI
from puikit.backend import Backend
from puikit.backends.memory_backend import MemoryBackend
from puikit.capability import CapabilityProfile
from puikit.layout import LayoutContext
from puikit.menu import Menu, MenuItem
from puikit.panel import _tap_height
from puikit.widgets import Button, Checkbox, ListView
from puikit.widgets.base import CONTROL_HEIGHT, control_height, tap_pitch
from puikit.widgets.menu import MENU_ROW_H, popup_geometry

TOUCH = CapabilityProfile({**PROFILE_GUI_DESKTOP, "touch": True})


class _TouchBackend(MemoryBackend):
    @property
    def tap_height(self) -> float:
        return 2.0


def test_a_backend_asks_for_nothing_by_default():
    assert Backend.tap_height.fget(None) == 0.0


def test_only_a_touch_screen_laid_out_in_pixels_has_one():
    assert _tap_height(_TouchBackend(capabilities=TOUCH), TOUCH) == 2.0
    assert _tap_height(_TouchBackend(capabilities=PROFILE_GUI_DESKTOP), PROFILE_GUI_DESKTOP) == 0.0
    grid_touch = CapabilityProfile({**PROFILE_TUI, "touch": True})
    assert _tap_height(_TouchBackend(capabilities=grid_touch), grid_touch) == 0.0


def test_android_measures_it_in_dp():
    from puikit.backends.android_backend import TAP_DP, AndroidBackend
    backend = AndroidBackend.__new__(AndroidBackend)
    backend._base_h = 20.0                      # a base unit is 20 dp tall
    assert backend.tap_height == TAP_DP / 20.0
    backend._base_h = 0.0
    assert backend.tap_height == 0.0


def test_helpers_keep_a_taller_height():
    touch = SimpleNamespace(tap_height=2.0)
    assert tap_pitch(touch, 1.0) == 2.0
    assert tap_pitch(touch, 3.0) == 3.0
    assert tap_pitch(SimpleNamespace(), 1.0) == 1.0
    assert control_height(touch) == 2.0
    assert control_height(SimpleNamespace(tap_height=0.0)) == CONTROL_HEIGHT


def test_controls_measure_at_least_the_tap_height():
    touch = LayoutContext(8, 16, snap=False, vector_shapes=True, tap_height=2.2)
    plain = LayoutContext(8, 16, snap=False, vector_shapes=True)
    grid = LayoutContext(1, 1, snap=True, tap_height=2.2)
    button = Button("OK")
    assert button.measure(touch, "y", 10).preferred == 2.2
    assert button.measure(plain, "y", 10).preferred == CONTROL_HEIGHT
    assert button.measure(grid, "y", 10).preferred == 1.0
    assert Checkbox("x").measure(touch, "y", 10).preferred == 2.2


def test_menu_rows_take_the_tap_height():
    menu = Menu(MenuItem("Open"), MenuItem("Close"))
    measure = lambda t: float(len(t))  # noqa: E731
    assert popup_geometry(menu, measure, True)[2] == MENU_ROW_H
    w, h, row_h = popup_geometry(menu, measure, True, tap=2.0)
    assert row_h == 2.0 and h == 4.0
    assert popup_geometry(menu, measure, False, tap=2.0)[2] == 1.0


def test_list_rows_take_the_tap_height():
    backend = _TouchBackend(width=20, height=10, capabilities=TOUCH)
    panel = Panel(backend)
    lv = ListView(["one", "two", "three"])
    panel.add(lv, x=0, y=0, w=20, h=10)
    panel.render()
    assert lv._row_h == 2.0
    assert panel.tap_height == 2.0

    plain = Panel(MemoryBackend(width=20, height=10, capabilities=PROFILE_GUI_DESKTOP))
    lv2 = ListView(["one"])
    plain.add(lv2, x=0, y=0, w=20, h=10)
    plain.render()
    assert lv2._row_h < 2.0


def test_an_app_can_keep_a_window_dense():
    backend = _TouchBackend(width=20, height=10, capabilities=TOUCH)
    panel = Panel(backend)
    lv = ListView(["one", "two"])
    panel.add(lv, x=0, y=0, w=20, h=10)
    panel.tap_targets = False
    panel.render()
    assert panel.tap_height == 0.0 and lv._row_h < 2.0
    assert panel.layout_context().tap_height == 0.0
    panel.tap_targets = True
    panel.render()
    assert lv._row_h == 2.0


def test_a_separator_stays_low_when_items_grow_for_a_finger():
    from puikit.menu import MenuSeparator
    from puikit.widgets.menu import MenuPopup, separator_height
    assert separator_height(MENU_ROW_H, True) == MENU_ROW_H     # a pointer's menu: as before
    assert separator_height(1.0, False) == 1.0                  # a grid: a row
    assert separator_height(2.0, True) == MENU_ROW_H / 2
    menu = Menu(MenuItem("Open"), MenuSeparator(), MenuItem("Close"))
    measure = lambda t: float(len(t))  # noqa: E731
    assert popup_geometry(menu, measure, True, tap=2.0)[1] == 4.0 + MENU_ROW_H / 2
    popup = MenuPopup(menu, row_h=2.0, sep_h=0.75)
    popup._view_h = 4.75
    assert popup._content_h() == 4.75
    assert [popup._row_at(y) for y in (1.9, 2.1, 2.8, 4.7)] == [0, 1, 2, 2]
    assert popup._top_of(2) == 2.75
