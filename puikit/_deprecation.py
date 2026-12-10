"""One way to say a public name is going away (CLAUDE.md, "When it cannot be additive").

A warning that does not name both the replacement and the version that
removes the old spelling is not a migration path, so both are required.
"""

from __future__ import annotations

import warnings
from typing import Any, Callable


def warn_deprecated(what: str, *, use: str, removed_in: str, stacklevel: int = 3) -> None:
    """Warn that ``what`` is deprecated, naming its replacement and the release that drops it.

    ``stacklevel`` defaults to 3 so the warning points at the app's call of the
    public function that calls this, not at PuiKit.
    """
    warnings.warn(f"{what} is deprecated and will be removed in PuiKit {removed_in}; use {use} instead.",
                  DeprecationWarning, stacklevel=stacklevel)


def module_getattr(module: str, moved: "dict[str, tuple[Any, str, str]]",
                   extra: "Callable[[str], Any] | None" = None) -> "Callable[[str], Any]":
    """A module ``__getattr__`` for names that left its public API: each name in
    ``moved`` maps to ``(load, use, removed_in)``; reading it warns (as
    :func:`warn_deprecated`) and returns ``load()``. ``extra`` answers the
    module's other lazily loaded names, with no warning."""

    def __getattr__(name: str) -> Any:
        entry = moved.get(name)
        if entry is not None:
            load, use, removed_in = entry
            warn_deprecated(f"{module}.{name}", use=use, removed_in=removed_in)
            return load()
        if extra is not None:
            return extra(name)
        raise AttributeError(f"module {module!r} has no attribute {name!r}")

    return __getattr__
