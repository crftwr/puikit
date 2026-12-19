"""What a window shows, described for the OS's accessibility.

Built from the last frame's display list, and only when the OS asks: every text
is there with its place, and the group markers say which widget drew it. So an
app and a widget of its own are described without a word from them. A built-in
control says more itself, through ``Widget._accessible`` and
``Widget._accessible_text``.

Nothing here knows a platform: a backend whose display list has PuiKit's
``text`` / ``group_*`` / ``clip_*`` commands turns the :class:`Node` tree into
its OS's elements (``backends/_macos_accessibility.py``).
"""

from __future__ import annotations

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
ROW = "row"
TEXT = "text"

#: ``Widget._accessible_text`` - what the texts a widget draws are. None (the
#: default) is ROWS for a widget that handles events and STATIC for one that
#: does not; saying ROWS also takes in what the widget's children draw (a list
#: whose rows are widgets).
ROWS = "rows"      # a line of them is one thing to press
ITEMS = "items"    # each is a thing to press (tabs, menu titles)
STATIC = "static"  # only to be read

#: Texts further apart than this, in base units, are separate words.
_GAP = 0.3

Box = tuple[float, float, float, float]


@dataclass
class Accessible:
    """What a control says about itself."""

    role: str
    label: str | None = None
    value: Any = None
    placeholder: str | None = None
    #: The value is hidden on the screen, and ``value`` holds only the mask.
    secure: bool = False
    #: How much of the widget's width the control covers (the rest of its slot
    #: takes no click).
    width: float = float("inf")
    #: Puts a text in as if typed. A bound method, held weakly.
    write: Callable[[str], None] | None = None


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
    write: Any = None  # weakref.WeakMethod
    children: list["Node"] = field(default_factory=list)


@dataclass
class _Open:
    """A group being read."""

    node: Node | None          # None: the window itself
    children: list[Node]
    widget: Any = None
    mode: str = STATIC
    texts: list[tuple[float, float, float, str]] = field(default_factory=list)
    described: bool = False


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
    said = getattr(widget, "_accessible", None)
    said = said() if said is not None else None
    if said is not None:
        if box[2] <= 0 or box[3] <= 0:
            return _Open(None, [], described=True)
        box = (box[0], box[1], min(box[2], max(0.0, rect.x + said.width - box[0])), box[3])
        node = Node(
            _key((op[1],), used), said.role, box, said.label, said.value, said.placeholder,
            said.secure, widget is focused, type(widget).__name__,
            (box[0] + box[2] / 2, box[1] + box[3] / 2),
            weakref.WeakMethod(said.write) if said.write is not None else None,
        )
        return _Open(node, node.children, widget, described=True)
    if up.mode == ROWS and up.widget is not None and _says(up.widget) == ROWS:
        # A row drawn by a widget of its own is still the list's row.
        return _Open(None, up.children, up.widget, ROWS, up.texts)
    node = Node(_key((op[1],), used), GROUP, box, focused=widget is focused and widget is not None,
                kind=type(widget).__name__ if widget is not None else None)
    return _Open(node, node.children, widget, _mode(widget))


def _says(widget: Any) -> str | None:
    return getattr(widget, "_accessible_text", None)


def _mode(widget: Any) -> str:
    if widget is None:
        return STATIC
    said = _says(widget)
    if said is not None:
        return said
    from .widgets.base import Widget

    handles = getattr(type(widget), "handle_event", None)
    return STATIC if handles is None or handles is Widget.handle_event else ROWS


def _close(done: _Open, up: _Open, used: set) -> None:
    node = done.node
    if node is None:
        return
    if not done.described:
        _flush(done, used)
        if not node.children:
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
    top.texts.append((x, y, w, shown))


def _flush(done: _Open, used: set) -> None:
    """Turn the texts a group drew into elements, a line at a time."""
    if not done.texts:
        return
    lines: dict[float, list] = {}
    for text in done.texts:
        lines.setdefault(round(text[1] * 2) / 2, []).append(text)
    owner = id(done.widget) if done.widget is not None else 0
    role = TEXT if done.mode == STATIC else ROW
    kids = []
    for at in sorted(lines):
        line = sorted(lines[at], key=lambda t: t[0])
        for run in ([[t] for t in line] if done.mode == ITEMS else [line]):
            words = _join(run)
            if not any(c.isalnum() for c in words):
                continue  # a rule, an arrow, a scroll mark
            x0, y0 = run[0][0], min(t[1] for t in run)
            box = (x0, y0, max(t[0] + t[2] for t in run) - x0, 1.0)
            # The middle of the longest piece: the name in a row, not the mark
            # before it, which may do something else (a tree's expander).
            px, py, pw, _ = max(run, key=lambda t: t[2])
            key = _key((owner, "text", round(x0, 1), round(y0, 1), words), used)
            kids.append(Node(
                key, role, box,
                label=None if role == TEXT else words,
                value=words if role == TEXT else None,
                press=None if role == TEXT else (px + pw / 2, py + 0.5),
            ))
    # In reading order with the widgets among them.
    done.children[:] = sorted(done.children + kids, key=lambda n: (round(n.box[1] * 2), n.box[0])) \
        if kids and done.children else done.children + kids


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
