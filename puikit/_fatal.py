"""Stop the app on a programming error that would otherwise be hidden.

Some mistakes cannot be survived honestly: carrying on means drawing a wrong
frame, or - as with a clip popped that was never pushed - having AppKit abort
the process later with a message that names nothing in Python ("Attempt to pop
an empty graphics context stack", SIGTRAP). Papering over them hides the bug
instead. :func:`fatal` says what went wrong, where (the stack that did it) and
what to do instead, then ends the process.

An exception would not do: on macOS one escaping an event handler is logged by
AppKit and the app runs on, its frame half drawn. The message goes to the log
(the app's log, when it routes the ``logging`` module) and to the process's
original stderr, so it is seen whether the app was started from a terminal or
not.
"""

from __future__ import annotations

import logging
import os
import sys
import traceback
from typing import Callable, NoReturn

_logger = logging.getLogger("puikit")

#: Exit status: EX_SOFTWARE ("internal software error", sysexits.h).
EXIT_STATUS = 70


def _exit(status: int) -> NoReturn:
    os._exit(status)


#: How the process ends; a test replaces it to see the message instead.
exit_process: Callable[[int], NoReturn] = _exit


def fatal(what: str, fix: str) -> NoReturn:
    """End the process over a programming error: ``what`` happened, and
    ``fix`` says what the code should do instead. The stack of the caller is
    part of the message. ASCII only: stderr may be a cp932 pipe (xefm#829)."""
    stack = "".join(traceback.format_stack()[:-1])
    message = (
        f"PuiKit: fatal programming error - {what}\n"
        f"{fix}\n"
        f"The process is ending rather than carrying on with a broken frame.\n"
        f"Stack (most recent call last):\n{stack}"
    )
    try:
        _logger.critical(message)
        logging.shutdown()                       # flush the app's log files
    except Exception:  # noqa: BLE001 - the message still goes to stderr
        pass
    stream = sys.__stderr__
    if stream is not None:
        try:
            stream.write(message.encode("ascii", "replace").decode("ascii"))
            stream.flush()
        except Exception:  # noqa: BLE001 - nothing more to report it with
            pass
    exit_process(EXIT_STATUS)
    raise SystemExit(EXIT_STATUS)                # a test's exit_process returned
