"""Panel.size_units answers for the Panel's own window, whichever window's
event handler asks: a menu on a second screen opening a dialog on the first
sized it for the second (``backend.size_units`` follows the scope)."""

from puikit import Panel
from puikit.backends.memory_backend import MemoryBackend


def test_each_panel_reports_its_own_window_from_any_scope():
    backend = MemoryBackend(width=200, height=50)
    backend.open()
    try:
        window = backend.create_window(40, 20)
        main, second = Panel(backend), Panel(backend, window=window)
        assert main.size_units == (200.0, 50.0)
        assert second.size_units == (40.0, 20.0)
        # Asked from inside the other window's scope - its event handler.
        with backend._window_scope(window):
            assert backend.size_units == (40.0, 20.0)
            assert main.size_units == (200.0, 50.0)
        with backend._window_scope(None):
            assert second.size_units == (40.0, 20.0)
    finally:
        backend.close()


def test_a_layer_pushed_from_the_other_window_is_placed_in_its_own():
    backend = MemoryBackend(width=200, height=50)
    backend.open()
    try:
        window = backend.create_window(40, 20)
        main = Panel(backend)

        class Box:
            focusable = False

            def draw(self, ctx):
                pass

        box = Box()
        with backend._window_scope(window):
            main.push_layer(box, hints={"w": 100, "h": 10})
        slot = main._layers[-1]
        assert slot.widget is box
        assert slot.rect.x == 50 and slot.rect.y == 20     # centered in 200x50
    finally:
        backend.close()


def test_a_message_box_opened_from_the_other_window_fits_its_own():
    from puikit.widgets.message_box import show_message_box
    backend = MemoryBackend(width=200, height=50)
    backend.open()
    try:
        window = backend.create_window(30, 12)
        main = Panel(backend)
        with backend._window_scope(window):
            show_message_box(main, "word " * 80, title="Wide")
        slot = main._layers[-1]
        assert slot.rect.w > 30          # sized for the 200-wide main window
    finally:
        backend.close()
