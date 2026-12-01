"""start_hidden / hide_main_window / is_main_window_visible (additive API).

The GUI backends implement these against a real window (ShowWindow/orderOut);
here the base-class contract and the MemoryBackend stand-in are pinned so
tray-app show/hide logic is testable headlessly.
"""

from puikit.backend import Backend
from puikit.backends.memory_backend import MemoryBackend


class TestBaseContract:

    def test_base_defaults(self):
        # A backend that cannot hide its surface: hide is a no-op, visibility
        # reports True — safe to call unconditionally from apps.
        bare = MemoryBackend.__new__(MemoryBackend)
        assert Backend._is_main_window_visible(bare)
        Backend._hide_main_window(bare)
        Backend._show_main_window(bare)


class TestMemoryBackendVisibility:

    def test_open_shows_by_default(self):
        backend = MemoryBackend()
        assert not backend.main_window.is_visible()  # not open yet
        backend.open()
        assert backend.main_window.is_visible()

    def test_start_hidden(self):
        backend = MemoryBackend(start_hidden=True)
        backend.open()
        assert not backend.main_window.is_visible()
        backend.main_window.show()
        assert backend.main_window.is_visible()

    def test_hide_and_reshow(self):
        backend = MemoryBackend()
        backend.open()
        backend.main_window.hide()
        assert not backend.main_window.is_visible()
        backend.main_window.show()
        assert backend.main_window.is_visible()

    def test_old_positional_ctor_still_binds(self):
        # Compat checklist: start_hidden was appended after activation_policy.
        backend = MemoryBackend(40, 12, None, None, "accessory")
        assert backend.size == (40, 12)
        assert backend.activation_policy == "accessory"
        assert backend._start_hidden is False


class TestMainWindowHandle:

    def test_the_main_window_is_a_window_handle(self):
        from puikit import MainWindowHandle, WindowHandle
        backend = MemoryBackend(width=20, height=5)
        backend.open()
        handle = backend.main_window
        assert isinstance(handle, MainWindowHandle) and isinstance(handle, WindowHandle)
        assert backend.main_window is handle                  # the same object every time
        assert handle.size_units == backend.size_units
        handle.close()                                       # nothing: quit() ends the app
        assert not handle.closed and handle.is_visible()
        handle.hide()
        assert not handle.is_visible()
        handle.show()
        assert handle.is_visible()

    def test_the_old_names_warn_and_still_work(self):
        import pytest
        backend = MemoryBackend(width=20, height=5)
        backend.open()
        with pytest.deprecated_call(match="main_window.hide"):
            backend.hide_main_window()
        assert not backend.main_window.is_visible()
        with pytest.deprecated_call(match="main_window.show"):
            backend.show_main_window()
        with pytest.deprecated_call(match="main_window.is_visible"):
            assert backend.is_main_window_visible()
        with pytest.deprecated_call(match="2.0"):
            assert backend.is_main_window_active()

    def test_a_backend_overriding_the_old_names_works_through_the_handle(self):
        class Older(MemoryBackend):
            hidden = False

            def hide_main_window(self):
                self.hidden = True

            def is_main_window_visible(self):
                return not self.hidden

        backend = Older(width=20, height=5)
        backend.open()
        backend.main_window.hide()
        assert backend.hidden and not backend.main_window.is_visible()
        assert not backend.main_window.is_active()           # follows visibility
