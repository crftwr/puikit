"""Backend-agnostic menu model.

A menu is *intent*, not geometry: the same ``Menu`` tree drives a real OS menu
on ``native_menus`` backends (macOS installs an ``NSMenu``) and an in-window,
widget-rendered menu on every other backend (TUI). Apps build one model and
hand it to the Panel; the Panel resolves how it is realized per backend, so
no app branches on the capability.

The model carries everything a menu needs and nothing about how it looks:

- ``MenuItem`` — a label, an ``on_select`` callback, an optional ``submenu``,
  an optional keyboard ``shortcut`` *hint* (display only), and ``enabled`` /
  ``checked`` that are either a bool or a **predicate** (``Callable[[], bool]``)
  evaluated each time the menu opens, so items enable/disable on custom
  conditions without the app rebuilding the tree.
- ``mnemonic`` — the letter that picks the item from the keyboard (Alt+F for
  File). By default it is the label's first letter. An app names another one
  when two items would share a first letter (Spanish Archivo and Ayuda: Ayuda
  takes ``u``), or when its labels are not in an alphabet at all (a Japanese
  UI). A letter the label contains is its mnemonic where it stands - Win32
  marks it ``Ay&uda``; one it does not contain is written after the label
  the way Windows does in such languages: ``ファイル(F)``, ``コピー(C)…``.
  macOS shows none.
- ``MenuSeparator`` (and the shared ``SEPARATOR`` instance) — a divider line
  between groups of items.
- ``Menu`` — an ordered list of items and separators, with an optional title
  (the title is what a menu-bar entry or a submenu parent shows).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Union


class MenuSeparator:
    """A divider between groups of menu items. Stateless, so a single shared
    instance (``SEPARATOR``) can be reused everywhere."""

    __slots__ = ()


#: Shared separator instance — ``Menu(item_a, SEPARATOR, item_b)``.
SEPARATOR = MenuSeparator()


@dataclass
class MenuItem:
    """One selectable row in a menu.

    ``enabled`` and ``checked`` accept a bool *or* a zero-arg predicate; the
    predicate is evaluated when the menu opens (the native backend through
    ``validateMenuItem:``, the widget fallback at draw time), which is how an
    item reflects a custom, live condition. A ``submenu`` makes the item a
    parent that opens a nested menu instead of firing ``on_select``."""

    label: str
    on_select: Callable[[], None] | None = None
    enabled: bool | Callable[[], bool] = True
    checked: bool | Callable[[], bool] = False
    submenu: "Menu | None" = None
    #: Display-only accelerator hint (e.g. "Cmd+C"); the menu does not bind it.
    shortcut: str | None = None
    #: The letter that picks this item from the keyboard. ``None`` means the
    #: label's first letter, which is what an English label wants.
    mnemonic: str | None = None
    #: A picture drawn before the label on an in-window ``MenuBar`` entry,
    #: where the backend draws images on a pixel layout (elsewhere, and in
    #: pulldowns and OS menu bars, the label alone). An image ``draw_image``
    #: takes, or a callable given the label's color (an RGB tuple) that
    #: returns one - for a monochrome icon tinted to the theme - or None.
    icon: Any = None

    def mnemonic_letter(self) -> str:
        """The lowercase letter that picks this item: ``mnemonic`` when given,
        else the label's first character ("" for an empty label)."""
        if self.mnemonic:
            return self.mnemonic[:1].lower()
        return self.label.lstrip()[:1].lower()

    def mnemonic_index(self) -> int | None:
        """Where in the label the mnemonic stands: the first occurrence of the
        letter (case-insensitive), the label's first letter when no mnemonic is
        named, or None when the label does not contain it."""
        if not self.mnemonic:
            stripped = self.label.lstrip()
            return len(self.label) - len(stripped) if stripped else None
        index = self.label.lower().find(self.mnemonic[:1].lower())
        return index if index >= 0 else None

    def mnemonic_label(self) -> str:
        """The label as a menu that shows mnemonics draws it: unchanged when the
        label contains its mnemonic (``Ayuda`` picked by ``u``), else with
        ``(M)`` after it, ahead of a trailing ellipsis - ``コピー(C)…`` - as
        Windows writes a mnemonic its label does not contain."""
        if not self.mnemonic:
            return self.label
        letter = self.mnemonic[:1]
        if self.mnemonic_index() is not None:
            return self.label
        for tail in ("…", "..."):
            if self.label.endswith(tail):
                return f"{self.label[:-len(tail)]}({letter.upper()}){tail}"
        return f"{self.label}({letter.upper()})"

    def is_enabled(self) -> bool:
        return self.enabled() if callable(self.enabled) else bool(self.enabled)

    def is_checked(self) -> bool:
        return self.checked() if callable(self.checked) else bool(self.checked)

    def activate(self) -> None:
        """Fire the item's callback (a no-op for a disabled item or a parent
        with no callback of its own)."""
        if self.is_enabled() and self.on_select is not None:
            self.on_select()


MenuEntry = Union[MenuItem, MenuSeparator]


@dataclass
class Menu:
    """An ordered list of items and separators, optionally titled.

    For a menu bar, build a top-level ``Menu`` whose items each carry a
    ``submenu`` — every top-level item is one bar entry, its ``submenu`` the
    list that drops down."""

    items: list[MenuEntry] = field(default_factory=list)
    title: str | None = None

    def __init__(self, *items: MenuEntry, title: str | None = None):
        self.items = list(items)
        self.title = title

    def add(self, entry: MenuEntry) -> "Menu":
        self.items.append(entry)
        return self

    @property
    def selectable(self) -> list[MenuItem]:
        """The item rows (separators excluded), in order."""
        return [it for it in self.items if isinstance(it, MenuItem)]
