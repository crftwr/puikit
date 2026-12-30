"""Closing a macOS window must break what Python's gc cannot see (Keyhac #325),
and take the window out of the backend's per-window records (Keyhac #377)."""

import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="AppKit")


def _handle():
    from puikit.backends.macos_backend import _NO_CURSOR_WINDOW, MacWindowHandle
    nswindow = SimpleNamespace(setDelegate_=lambda d: None, orderOut_=lambda s: None)
    view = SimpleNamespace(pk_window=None)
    delegate = SimpleNamespace(handle=None)
    backend = SimpleNamespace(_secondary_windows=[], _clear_colors={},
                              _pointer_cursors={}, _cursor_window=_NO_CURSOR_WINDOW)
    handle = MacWindowHandle(backend, nswindow, view, delegate, None)
    view.pk_window = handle
    delegate.handle = handle
    backend._secondary_windows.append(handle)
    return handle, view, delegate


def _recorded(handle):
    """What rendering and hovering the window leave behind: a clear color
    every frame, a pointer shape and the pointer's window while it is over it."""
    backend = handle._backend
    backend._clear_colors[handle] = (30, 30, 30)
    backend._clear_colors[None] = (0, 0, 0)          # the main window's
    backend._pointer_cursors[handle] = ("text", None)
    backend._cursor_window = handle
    return backend


def test_close_breaks_both_references_back_to_the_handle():
    handle, view, delegate = _handle()
    handle.close()
    assert view.pk_window is None and delegate.handle is None


def test_a_close_by_the_user_breaks_them_too():
    handle, view, delegate = _handle()
    closed = []
    handle.on_close = lambda: closed.append(delegate.handle)
    handle._on_user_close()
    assert view.pk_window is None and delegate.handle is None
    assert closed == [None]


def test_close_takes_the_window_out_of_the_backends_records():
    # Each is keyed by the handle, and the handle holds the app's window object
    # through on_event / on_close: a record left behind kept a closed chooser,
    # its rows and its NSWindow alive for good (Keyhac #377).
    from puikit.backends.macos_backend import _NO_CURSOR_WINDOW
    handle, _view, _delegate = _handle()
    backend = _recorded(handle)
    handle.close()
    assert handle not in backend._clear_colors
    assert handle not in backend._pointer_cursors
    assert backend._cursor_window is _NO_CURSOR_WINDOW
    assert backend._clear_colors == {None: (0, 0, 0)}


def test_a_close_by_the_user_takes_it_out_too():
    handle, _view, _delegate = _handle()
    backend = _recorded(handle)
    handle._on_user_close()
    assert handle not in backend._clear_colors
    assert handle not in backend._pointer_cursors


def test_closing_another_window_leaves_the_pointers_window_alone():
    first, _v1, _d1 = _handle()
    second, _v2, _d2 = _handle()
    second._backend = first._backend
    backend = _recorded(first)
    second.close()
    assert backend._cursor_window is first
    assert first in backend._clear_colors


def test_close_lets_go_of_the_apps_callbacks():
    # on_event is a bound Panel's own method, and the Panel names the handle:
    # left for the gc, which does not count a window's megabytes, closed
    # windows piled up (605 MB in ExoHands).
    handle, _view, _delegate = _handle()
    handle.on_event = handle.on_close = lambda *a: None
    handle.close()
    assert handle.on_event is None and handle.on_close is None


def test_a_frame_drawn_after_the_close_leaves_no_record():
    # A handler may close its own window; its Panel still renders after it.
    from puikit.backends.macos_backend import MacOSBackend
    backend = MacOSBackend()
    handle, _view, _delegate = _handle()
    handle._backend = backend
    handle.close()
    backend._active_win = handle
    backend.set_clear_color((1, 2, 3))
    backend.set_pointer_shape("text")
    assert handle not in backend._clear_colors
    assert handle not in backend._pointer_cursors


_REAL_WINDOWS = textwrap.dedent("""
    import gc, weakref
    import objc
    from puikit import Item, Panel, VSplit
    from puikit.backend import WindowStyle
    from puikit.backends.macos_backend import MacOSBackend
    from puikit.widgets import TextBlock

    backend = MacOSBackend(activation_policy="accessory", start_hidden=True)
    backend.open()
    gc.collect()
    gc.disable()          # closing alone has to be enough
    handles, windows = [], []

    def one(close):
        window = backend.create_window(30, 10, start_hidden=True, style=WindowStyle(
            frameless=True, tool=True, activates=False, overlay_input="mouse"))
        panel = Panel(backend, window=window)
        panel.set_layout(VSplit(Item(TextBlock("some text", wrap=True))))
        panel.render()
        panel.render()
        handles.append(weakref.ref(window))
        windows.append(objc.WeakRef(window.nswindow))
        close(window)
        panel.render()    # what a handler that closed its own window does

    for close in (lambda w: w.close(), lambda w: w._on_user_close()) * 2:
        with objc.autorelease_pool():
            one(close)
    alive = (sum(r() is not None for r in handles), sum(r() is not None for r in windows))
    print("alive", *alive)
""")


def test_a_closed_window_is_freed_at_once():
    # The records above are the ones known; this finds the next one too: a
    # record of painted states, added later, kept every closed window again.
    done = subprocess.run([sys.executable, "-c", _REAL_WINDOWS], capture_output=True,
                          text=True, timeout=60,
                          cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["alive", "0", "0"]


def test_closing_the_backend_cuts_the_main_views_way_back():
    # #195: AppKit still holds the main view after close() and can call into
    # it on the next turn of the run loop (a pending display, among others).
    # With view.backend still set, that call went into a backend whose window
    # and view were gone, and CFRunLoopRun / NSApp.run - or a second backend's
    # event loop - died of SIGTRAP. Every view and delegate callback stops at
    # `backend is None`, so close() has to set it.
    from puikit.backends.macos_backend import MacOSBackend
    backend = MacOSBackend()
    window = SimpleNamespace(setDelegate_=lambda d: None, orderOut_=lambda s: None)
    view = SimpleNamespace(backend=backend)
    delegate = SimpleNamespace(backend=backend)
    backend._window, backend._view, backend._delegate = window, view, delegate
    backend.close()
    assert view.backend is None and delegate.backend is None
    assert backend._window is None and backend._view is None and backend._delegate is None
