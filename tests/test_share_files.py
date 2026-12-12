"""The share sheet (capability ``os_share``): the Panel's call, the base
backend's default, the memory backend's record and Android's bridge message.
The macOS and Windows sheets are OS UI a test cannot drive; they are checked
by hand."""

import json

from puikit import PROFILE_GUI_DESKTOP, PROFILE_TUI, Panel
from puikit.backend import Backend
from puikit.capability import CapabilityProfile
from puikit.backends.memory_backend import MemoryBackend

from test_android_backend import make


def test_no_profile_shares_by_default():
    # Each GUI backend declares it itself, once it shows a real sheet.
    assert not PROFILE_GUI_DESKTOP.supports("os_share")
    assert not PROFILE_TUI.supports("os_share")


def test_the_base_backend_shows_nothing():
    assert Backend.share_files(MemoryBackend(), ["/tmp/a"]) is False


def test_without_the_capability_the_panel_does_not_ask():
    backend = MemoryBackend()
    panel = Panel(backend)
    assert panel.share_files(["/tmp/a.txt"]) is False
    assert backend.shared == []


def test_with_the_capability_the_paths_and_anchor_reach_the_backend():
    backend = MemoryBackend(capabilities=CapabilityProfile({**PROFILE_TUI, "os_share": True}))
    panel = Panel(backend)
    assert panel.share_files(["/tmp/a.txt", "/tmp/b.png"], anchor=(2, 5, 40, 1)) is True
    assert backend.shared == [(["/tmp/a.txt", "/tmp/b.png"], (2, 5, 40, 1))]


def test_nothing_to_share_is_not_shared():
    backend = MemoryBackend(capabilities=CapabilityProfile({**PROFILE_TUI, "os_share": True}))
    assert Panel(backend).share_files([]) is False
    assert backend.shared == []


def test_android_sends_the_paths_to_the_app():
    bridge, backend = make()
    with backend:
        assert backend.capabilities.supports("os_share")
        assert backend.share_files(["/sdcard/a.jpg", "/sdcard/b.jpg"], (0, 0, 10, 1))
    shares = [m for m in bridge.messages if m["type"] == "share"]
    assert shares == [{"type": "share", "paths": ["/sdcard/a.jpg", "/sdcard/b.jpg"]}]
