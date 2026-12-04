"""WebBackend (and AndroidBackend) call_on_main_thread: the callback runs on
the loop thread, in order with the events queued before it (xefm#1034).

Run with: python -m pytest tests/test_web_backend_main_thread.py -v
"""

import threading

from puikit import Event, EventType, Panel
from puikit.backends.web_backend import WebBackend


def _backend():
    return WebBackend(width=20, height=5, open_browser=False)


def test_web_backend_advertises_main_thread_dispatch():
    assert _backend().capabilities.supports("main_thread_dispatch")


def test_callback_runs_on_the_loop_thread_in_order_with_events():
    b = _backend()
    seen = []
    b._queue.put(Event(type=EventType.KEY, key="a"))
    worker = threading.Thread(target=lambda: b.call_on_main_thread(
        lambda: seen.append(("call", threading.get_ident()))))
    worker.start()
    worker.join()
    b._queue.put(Event(type=EventType.KEY, key="b"))
    b.run_event_loop_iteration(lambda e: seen.append(e.key), timeout_ms=100)
    assert seen == ["a", ("call", threading.get_ident()), "b"]


def test_a_failing_callback_does_not_stop_the_batch():
    b = _backend()
    seen = []
    b.call_on_main_thread(lambda: 1 / 0)
    b._queue.put(Event(type=EventType.KEY, key="x"))
    b.run_event_loop_iteration(lambda e: seen.append(e.key), timeout_ms=100)
    assert seen == ["x"]


def test_panel_dispatches_through_it():
    b = _backend()
    panel = Panel(b)
    ran = []
    assert panel.call_on_main_thread(lambda: ran.append(1)) is True
    b.run_event_loop_iteration(lambda e: None, timeout_ms=100)
    assert ran == [1]
