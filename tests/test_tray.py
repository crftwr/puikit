"""set_tray contract tests that run on any OS: the base signature, the base
capability error, and the memory backend's recording. The GUI backends' tray
behavior is tested in their platform-gated modules (test_macos_backend.py /
test_windows_backend.py)."""

import inspect

import pytest

from puikit.backend import Backend, CapabilityNotSupported
from puikit.backends.memory_backend import MemoryBackend


def test_base_signature_is_additive():
    # Pre-image callers pass (title, menu, tooltip) positionally; image must
    # extend the end with a None default, per the additive API policy.
    sig = inspect.signature(Backend.set_tray)
    assert list(sig.parameters) == ["self", "title", "menu", "tooltip", "image",
                                    "badge", "on_click", "on_menu"]
    assert all(sig.parameters[name].default is None
               for name in ("title", "menu", "tooltip", "image", "badge", "on_click",
                            "on_menu"))


def test_base_raises_capability_not_supported():
    with pytest.raises(CapabilityNotSupported):
        Backend.set_tray(None, "K")


def test_memory_backend_records_image():
    backend = MemoryBackend(width=20, height=5)
    backend.set_tray("K", None, tooltip="Keyhac", image="/x/keyhac.ico")
    backend.set_tray(image="/x/MenuExtraTemplate.png")
    backend.set_tray()  # remove
    assert backend.tray_calls == [
        ("K", None, "Keyhac", "/x/keyhac.ico"),
        (None, None, None, "/x/MenuExtraTemplate.png"),
        (None, None, None, None),
    ]


def test_memory_backend_records_badge_apart_from_the_calls():
    """badge is appended last with a None default, and recorded in its own
    list: tray_calls keeps the 4-tuples existing callers unpack."""
    backend = MemoryBackend(width=20, height=5)
    backend.set_tray("K", None, "Keyhac", "/x/keyhac.ico")
    backend.set_tray(image="/x/keyhac.ico", badge=(230, 40, 40))
    assert backend.tray_calls == [("K", None, "Keyhac", "/x/keyhac.ico"),
                                  (None, None, None, "/x/keyhac.ico")]
    assert backend.tray_badges == [None, (230, 40, 40)]


def test_set_tray_image_is_a_base_no_op():
    """A new Backend method with a base no-op, per the additive policy: an
    animation driver can call it on any backend."""
    assert Backend.set_tray_image(None, "/x/frame.png") is None


def test_memory_backend_records_image_swaps():
    backend = MemoryBackend(width=20, height=5)
    backend.set_tray(image="/x/a.png")
    backend.set_tray_image("/x/b.png")
    backend.set_tray_image("/x/a.png")
    assert backend.tray_images == ["/x/b.png", "/x/a.png"]
    assert len(backend.tray_calls) == 1, "the item itself was not restated"


def test_main_window_active_defaults_to_visible():
    """An additive Backend method: a backend without window activation
    answers as it does for visibility."""
    backend = MemoryBackend(width=20, height=5)
    assert Backend._is_main_window_active(backend) == backend.main_window.is_visible()


def test_memory_backend_models_a_covered_window():
    backend = MemoryBackend(width=20, height=5)
    backend.open()
    assert backend.main_window.is_visible() and backend.main_window.is_active()
    backend.main_window_active = False          # shown, but behind another
    assert backend.main_window.is_visible()
    assert not backend.main_window.is_active()


def test_post_notification_is_a_base_no_op_reporting_nothing_was_posted():
    backend = MemoryBackend(width=20, height=5)
    assert backend.post_notification("Done", "All 12 items") is False
    assert backend.capabilities["system_notifications"] is False
    sig = inspect.signature(Backend.post_notification)
    assert list(sig.parameters) == ["self", "title", "text", "on_click"]
    assert sig.parameters["text"].default == ""
    assert sig.parameters["on_click"].default is None


def test_tray_frame_and_highlight_are_base_no_ops():
    """Additive: a backend without a tray answers None and ignores the look."""
    assert Backend.tray_frame_px(None) is None
    assert Backend.set_tray_highlighted(None, True) is None


def test_memory_backend_click_calls_on_click():
    backend = MemoryBackend(width=20, height=5)
    clicks = []
    assert not backend.click_tray()  # no item
    backend.set_tray(image="/x/a.png", on_click=lambda: clicks.append(1))
    assert backend.click_tray()
    backend.set_tray(image="/x/a.png")  # each call states it afresh
    assert not backend.click_tray()
    assert clicks == [1]


def test_memory_backend_tray_frame_only_with_an_item():
    backend = MemoryBackend(width=20, height=5)
    backend.tray_frame = (100.0, 0.0, 24.0, 24.0)
    assert backend.tray_frame_px() is None
    backend.set_tray(image="/x/a.png")
    assert backend.tray_frame_px() == (100.0, 0.0, 24.0, 24.0)
    backend.set_tray_highlighted(True)
    assert backend.tray_highlighted
    backend.set_tray()  # removed
    assert backend.tray_frame_px() is None and not backend.tray_highlighted


def test_memory_backend_calls_on_menu_before_the_menu_only_with_on_click():
    backend = MemoryBackend(width=20, height=5)
    called = []
    backend.set_tray(image="/x/a.png", menu="M", on_click=lambda: None,
                     on_menu=lambda: called.append(1))
    assert backend.open_tray_menu() == "M" and called == [1]
    backend.set_tray(image="/x/a.png", menu="M", on_menu=lambda: called.append(2))
    backend.open_tray_menu()
    assert called == [1], "without on_click any click opens the menu, as before"


def test_memory_backend_secondary_click_without_a_menu_calls_on_click():
    backend = MemoryBackend(width=20, height=5)
    clicks = []
    backend.set_tray(image="/x/a.png", on_click=lambda: clicks.append(1))
    assert backend.open_tray_menu() is None and clicks == [1]


def test_window_opacity_is_a_base_no_op_and_recorded_in_memory():
    from puikit.backend import WindowHandle
    assert WindowHandle.set_opacity(None, 0.5) is None
    backend = MemoryBackend(width=20, height=5)
    window = backend.create_window(10, 4)
    assert window.opacity == 1.0
    window.set_opacity(1.7)
    assert window.opacity == 1.0
    window.set_opacity(0.25)
    assert window.opacity == 0.25


def test_a_window_can_start_hidden():
    backend = MemoryBackend(width=20, height=5)
    assert backend.create_window(10, 4).visible
    window = backend.create_window(10, 4, start_hidden=True)
    assert not window.visible
    window.show()
    assert window.visible


def test_memory_backend_records_busy_and_blinking():
    backend = MemoryBackend()
    backend.set_tray(image="/x/keyhac.ico", badge=(255, 149, 0))
    backend.set_tray_busy(True)
    backend.set_tray_blinking(True)
    assert backend.tray_busy and backend.tray_blinking
    backend.set_tray()
    assert not backend.tray_busy and not backend.tray_blinking, "gone with the item"
