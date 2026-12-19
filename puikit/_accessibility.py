"""What a window shows, described for the OS's accessibility.

Built from the last frame's display list, and only when the OS asks: every text
is there with its place, and the group markers say which widget drew it. So an
app and a widget of its own are described without a word from them. A widget
that knows more - what is selected, what a row is called - says it through
``Widget.accessible``, with an :class:`Accessible`.

Nothing here knows a platform: a backend whose display list has PuiKit's
``text`` / ``group_*`` / ``clip_*`` commands turns the :class:`Node` tree into
its OS's elements (``backends/_macos_accessibility.py``).
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

# Roles. The platform's own names are the backend's.
BUTTON = "button"
CHECKBOX = "checkbox"
POPUP = "popup"
COMBO_BOX = "combo box"
TEXT_FIELD = "text field"
TEXT_AREA = "text area"
GROUP = "group"
LIST = "list"
TREE = "tree"
RADIO_GROUP = "radio group"
TABS = "tabs"
MENU = "menu"
MENU_BAR = "menu bar"
# Roles of a part.
ROW = "row"
RADIO = "radio"
TAB = "tab"
MENU_ITEM = "menu item"
TEXT = "text"

_WHOLE = frozenset({BUTTON, CHECKBOX, POPUP, COMBO_BOX, TEXT_FIELD, TEXT_AREA})
_PARTED = frozenset({GROUP, LIST, TREE, RADIO_GROUP, TABS, MENU, MENU_BAR})
_PART_ROLES = frozenset({ROW, RADIO, TAB, MENU_ITEM})

_log = logging.getLogger(__name__)

#: Texts further apart than this, in base units, are separate words.
_GAP = 0.3

Box = tuple[float, float, float, float]


@dataclass
class AccessiblePart:
    """One thing inside a widget that can be pointed at: a row, a tab
    (@preview)."""

    #: Where it is, in the widget's own coordinates (a ``Rect``, base units).
    #: What reaches past the widget is cut, so ``w`` may be infinite.
    rect: Any
    #: None: the text drawn inside ``rect``.
    label: str | None = None
    #: What goes with the label: a file's size and date, a menu item's shortcut.
    value: str | None = None
    #: "row", "radio", "tab" or "menu item"; another is taken as "row".
    role: str = ROW
    #: Chosen or marked, as the widget shows it.
    selected: bool = False
    #: The keyboard is on it, when the widget has the focus.
    current: bool = False
    #: On or off, for what has such a state; else None.
    checked: bool | None = None
    #: Whether a click does something.
    enabled: bool = True
    #: What stays the same while the part is the same thing, and only then, such
    #: as a file's path: the part is then still found after the list scrolled,
    #: and another in its place is not taken for it. None: its label.
    key: Any = None


@dataclass
class Accessible:
    """What a widget says about itself (@preview)."""

    #: A control is one thing: "button", "checkbox", "popup", "combo box",
    #: "text field" or "text area". Others hold their parts and child widgets:
    #: "group", "list", "tree", "radio group", "tabs", "menu" or "menu bar".
    #: Another is taken as "group".
    role: str = GROUP
    label: str | None = None
    value: Any = None
    placeholder: str | None = None
    #: The value is hidden on the screen, and ``value`` holds only the mask.
    secure: bool = False
    #: How much of the widget's width the control covers (the rest of its slot
    #: takes no click).
    width: float = float("inf")
    #: Puts a text in as if typed. A bound method is held weakly.
    write: Callable[[str], None] | None = None
    #: The parts on the screen, in reading order. What the widget draws outside
    #: them is text to be read.
    parts: list[AccessiblePart] | None = None


@dataclass
class Node:
    """One element. ``key`` is the same in the next frame for the same thing."""

    key: tuple
    role: str
    box: Box
    label: str | None = None
    value: Any = None
    placeholder: str | None = None
    secure: bool = False
    focused: bool = False
    #: The widget's class, for tools that look for a part by name.
    kind: str | None = None
    #: Where a click works it, in base units; None for what takes no click.
    press: tuple[float, float] | None = None
    write: Callable[[], Any] | None = None  # gives the writer, or None
    selected: bool = False
    current: bool = False
    enabled: bool = True
    children: list["Node"] = field(default_factory=list)


@dataclass
class _Open:
    """A group being read."""

    node: Node | None          # None: the window itself
    children: list[Node]
    widget: Any = None
    pressable: bool = False
    texts: list[tuple[float, float, float, str]] = field(default_factory=list)
    described: bool = False
    #: The parts texts may belong to: this widget's, or those of the one around.
    parts: list["_Part"] = field(default_factory=list)
    own_parts: bool = False


@dataclass
class _Part:
    node: Node
    said: AccessiblePart
    texts: list[tuple[float, float, float, str]] = field(default_factory=list)


def build(
    ops: Iterable[tuple],
    widgets: dict[int, Any],
    measure: Callable[[str, Any], float],
    modal: Any = None,
    focused: Any = None,
) -> list[Node]:
    """The elements of one frame. ``widgets`` maps the ids in the group markers
    to their widgets, ``measure`` gives a text's width in base units. What is
    under ``modal`` (the layer that takes all input) is left out: it cannot be
    used, and is often covered."""
    ops = _from_modal(list(ops), modal)
    root = _Open(None, [])
    stack = [root]
    clips: list[Box] = []
    used: set[tuple] = set()
    for op in ops:
        kind = op[0]
        if kind == "text":
            _, x, y, text, style = op
            top = stack[-1]
            if not top.described:
                _add_text(top, x, y, text, style, measure, clips[-1] if clips else None)
        elif kind == "group_begin":
            stack.append(_open(stack[-1], op, widgets, clips, focused, used))
        elif kind == "group_end":
            if len(stack) > 1:
                _close(stack.pop(), stack[-1], used)
        elif kind == "clip_push":
            box = tuple(op[1:5])
            clips.append(_cut(box, clips[-1]) if clips else box)
        elif kind == "clip_pop":
            if clips:
                clips.pop()
    while len(stack) > 1:
        _close(stack.pop(), stack[-1], used)
    _flush(root, used)
    return root.children


def _from_modal(ops: list[tuple], modal: Any) -> list[tuple]:
    if modal is None:
        return ops
    depth = 0
    for i, op in enumerate(ops):
        if op[0] == "group_begin":
            if depth == 0 and op[1] == id(modal):
                return ops[i:]
            depth += 1
        elif op[0] == "group_end":
            depth -= 1
    return ops  # opened since the frame was drawn


def _open(up: _Open, op: tuple, widgets: dict, clips: list, focused: Any, used: set) -> _Open:
    widget, rect = widgets.get(op[1]), op[2]
    if up.described:
        return _Open(None, [], described=True)  # inside a control: its own matter
    box: Box = (rect.x, rect.y, rect.w, rect.h) if rect is not None else (0.0, 0.0, 0.0, 0.0)
    if clips:
        box = _cut(box, clips[-1])
    said = _ask(widget)
    if said is not None and said.role in _WHOLE:
        if box[2] <= 0 or box[3] <= 0:
            return _Open(None, [], described=True)
        box = (box[0], box[1], min(box[2], max(0.0, rect.x + said.width - box[0])), box[3])
        node = Node(
            _key((op[1],), used), said.role, box, said.label, said.value, said.placeholder,
            said.secure, widget is focused, type(widget).__name__,
            (box[0] + box[2] / 2, box[1] + box[3] / 2),
            _weakly(said.write),
        )
        return _Open(node, node.children, widget, described=True)
    node = Node(_key((op[1],), used), GROUP, box, focused=widget is focused and widget is not None,
                kind=type(widget).__name__ if widget is not None else None)
    if said is None:
        return _Open(node, node.children, widget, _pressable(widget), parts=up.parts)
    node.role = said.role if said.role in _PARTED else GROUP
    node.label, node.value = said.label, said.value
    if said.parts is None:
        return _Open(node, node.children, widget, _pressable(widget), parts=up.parts)
    parts = []
    for part in said.parts:
        r = part.rect
        at = _cut((rect.x + r.x, rect.y + r.y, r.w, r.h), box)
        if at[2] <= 0 or at[3] <= 0:
            continue
        name = part.key if part.key is not None else part.label
        if name is None:
            name = (round(r.x, 1), round(r.y, 1))
        parts.append(_Part(Node(
            _key((op[1], "part", name), used),
            part.role if part.role in _PART_ROLES else ROW, at, part.label,
            part.checked if part.checked is not None else part.value,
            press=(at[0] + at[2] / 2, at[1] + at[3] / 2) if part.enabled else None,
            selected=part.selected, enabled=part.enabled,
            current=part.current and node.focused,
        ), part))
    return _Open(node, node.children, widget, parts=parts, own_parts=True)


def _ask(widget: Any) -> Accessible | None:
    ask = getattr(widget, "accessible", None)
    if not callable(ask):
        return None
    try:
        said = ask()
    except Exception:
        _log.exception("%s.accessible() failed", type(widget).__name__)
        return None
    return said if isinstance(said, Accessible) else None


def _weakly(write: Callable | None) -> Callable[[], Any] | None:
    if write is None:
        return None
    return weakref.WeakMethod(write) if hasattr(write, "__self__") else lambda: write


def _pressable(widget: Any) -> bool:
    """Whether a click on the texts a widget draws does something: so it seems
    for one that handles events, unless it says otherwise."""
    if widget is None or getattr(widget, "_accessible_text", None) == "static":
        return False
    from .widgets.base import Widget

    handles = getattr(type(widget), "handle_event", None)
    return handles is not None and handles is not Widget.handle_event


def _close(done: _Open, up: _Open, used: set) -> None:
    node = done.node
    if node is None:
        return
    if not done.described:
        _flush(done, used)
        if not node.children and node.label is None:
            return
    up.children.append(node)


def _add_text(
    top: _Open, x: float, y: float, text: str, style: Any,
    measure: Callable[[str, Any], float], clip: Box | None,
) -> None:
    shown = text.strip()
    if not shown:
        return
    lead = text[: len(text) - len(text.lstrip())]
    if lead:
        x += measure(lead, style)
    w = measure(shown, style)
    if clip is not None:
        cx, cy, cw, ch = clip
        # A row scrolled half out still reads; one with less than half does not.
        if not (cy <= y + 0.5 <= cy + ch and x < cx + cw and x + w > cx):
            return
        right = min(x + w, cx + cw)
        x = max(x, cx)
        w = right - x
    for part in top.parts:
        px, py, pw, ph = part.node.box
        if py <= y + 0.5 < py + ph and px <= x + min(w, 1.0) / 2 < px + pw:
            part.texts.append((x, y, w, shown))
            return
    top.texts.append((x, y, w, shown))


def _flush(done: _Open, used: set) -> None:
    """Turn the texts a group drew into elements, a line at a time."""
    own = []
    for part in done.parts if done.own_parts else ():
        if part.said.label is None:
            part.node.label = _join(sorted(part.texts, key=lambda t: t[0])) or None
            if part.said.key is None:  # known by its place alone until now
                part.node.key = _key(part.node.key + (part.node.label,), used)
        own.append(part.node)
    done.children[:] = _in_order(done.children, own)
    lines: dict[float, list] = {}
    for text in done.texts:
        lines.setdefault(round(text[1] * 2) / 2, []).append(text)
    owner = id(done.widget) if done.widget is not None else 0
    role = ROW if done.pressable else TEXT
    kids = []
    for at in sorted(lines):
        line = sorted(lines[at], key=lambda t: t[0])
        words = _join(line)
        if not any(c.isalnum() for c in words):
            continue  # a rule, an arrow, a scroll mark
        x0, y0 = line[0][0], min(t[1] for t in line)
        box = (x0, y0, max(t[0] + t[2] for t in line) - x0, 1.0)
        # The middle of the longest piece: the name in a row, not the mark
        # before it, which may do something else (a tree's expander).
        px, py, pw, _ = max(line, key=lambda t: t[2])
        key = _key((owner, "text", round(x0, 1), round(y0, 1), words), used)
        kids.append(Node(
            key, role, box,
            label=None if role == TEXT else words,
            value=words if role == TEXT else None,
            press=None if role == TEXT else (px + pw / 2, py + 0.5),
        ))
    done.children[:] = _in_order(done.children, kids)


def _in_order(widgets: list[Node], own: list[Node]) -> list[Node]:
    """A widget's own things and its child widgets, as they are read."""
    if not widgets or not own:
        return widgets + own
    return sorted(widgets + own, key=lambda n: (round(n.box[1] * 2), n.box[0]))


def _join(run: list[tuple[float, float, float, str]]) -> str:
    out, end = "", None
    for x, _y, w, text in run:
        if end is not None and x - end > _GAP:
            out += " "
        out += text
        end = x + w
    return out


def _key(key: tuple, used: set) -> tuple:
    n = 0
    unique = key
    while unique in used:
        n += 1
        unique = key + (n,)
    used.add(unique)
    return unique


def _cut(a: Box, b: Box) -> Box:
    x, y = max(a[0], b[0]), max(a[1], b[1])
    return (x, y, max(0.0, min(a[0] + a[2], b[0] + b[2]) - x),
            max(0.0, min(a[1] + a[3], b[1] + b[3]) - y))
