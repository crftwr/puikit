"""A PuiKit view's elements for macOS accessibility (NSAccessibility).

:class:`Tree` holds what ``puikit/_accessibility.py`` made of the view's last
frame, and is brought up to date when the OS asks and the frame is a new one;
while nobody asks, nothing is built. An element handed to the OS is only a key
into it: a client may keep one for long, and what it says and does is looked up
anew each time - or it is gone.
"""

from __future__ import annotations

import logging
import weakref

import objc
from AppKit import (
    NSAccessibilityElement,
    NSAccessibilityPostNotification,
    NSAccessibilityUIElementDestroyedNotification,
    NSEvent,
)
from Foundation import NSMakeRect, NSPointInRect, NSThread, NSZeroRect
from PyObjCTools import AppHelper

from .. import _accessibility as ax
from ..event import Event, EventType

_log = logging.getLogger(__name__)

_ROLES = {
    ax.BUTTON: "AXButton",
    ax.CHECKBOX: "AXCheckBox",
    ax.POPUP: "AXPopUpButton",
    ax.COMBO_BOX: "AXComboBox",
    ax.TEXT_FIELD: "AXTextField",
    ax.TEXT_AREA: "AXTextArea",
    ax.GROUP: "AXGroup",
    ax.LIST: "AXList",
    ax.TREE: "AXOutline",
    ax.RADIO_GROUP: "AXRadioGroup",
    ax.TABS: "AXTabGroup",
    ax.MENU: "AXMenu",
    ax.MENU_BAR: "AXGroup",
    ax.ROW: "AXRow",
    ax.RADIO: "AXRadioButton",
    ax.TAB: "AXRadioButton",
    ax.MENU_ITEM: "AXMenuItem",
    ax.TEXT: "AXStaticText",
}

#: A click here means "type in it", which is what asking for the focus says; it
#: offers no press, as a native field does not.
_FIELDS = frozenset({ax.TEXT_FIELD, ax.TEXT_AREA})


class _PuiKitElement(NSAccessibilityElement):
    """One node of a Tree, by its key. Holds the tree weakly, and no other
    element: a cycle through Objective-C objects is never collected."""

    tree = None  # weakref.ref, set right after alloc/init
    key = None

    def _pk_node(self):
        tree = self.tree() if self.tree is not None else None
        return tree.node(self.key) if tree is not None else None

    def isAccessibilityElement(self):
        return True

    def isAccessibilityEnabled(self):
        node = self._pk_node()
        return node is not None and node.enabled

    def accessibilityRole(self):
        node = self._pk_node()
        return _ROLES[node.role] if node is not None else "AXUnknown"

    def accessibilitySubrole(self):
        node = self._pk_node()
        if node is None:
            return None
        return "AXSecureTextField" if node.secure else \
            "AXTabButton" if node.role == ax.TAB else None

    def accessibilityLabel(self):
        node = self._pk_node()
        return node.label if node is not None else None

    def accessibilityIdentifier(self):
        node = self._pk_node()
        return node.kind if node is not None else None

    def accessibilityPlaceholderValue(self):
        node = self._pk_node()
        return node.placeholder if node is not None else None

    def accessibilityValue(self):
        node = self._pk_node()
        if node is None:
            return None
        return int(node.value) if isinstance(node.value, bool) else node.value

    def accessibilityFrame(self):
        node = self._pk_node()
        return self.tree().on_screen(node.box) if node is not None else NSZeroRect

    def accessibilityParent(self):
        tree = self.tree() if self.tree is not None else None
        return tree.parent(self.key) if tree is not None else None

    def accessibilityChildren(self):
        node = self._pk_node()
        return self.tree().elements(node.children) if node is not None else []

    def isAccessibilityFocused(self):
        node = self._pk_node()
        # With the keyboard on one of its rows, the row has the focus.
        return node is not None and (node.current or (
            node.focused and not any(child.current for child in node.children)))

    def isAccessibilitySelected(self):
        node = self._pk_node()
        return node is not None and node.selected

    def accessibilitySelectedChildren(self):
        node = self._pk_node()
        return self.tree().elements([c for c in node.children if c.selected]) \
            if node is not None else []

    def accessibilitySelectedRows(self):
        return self.accessibilitySelectedChildren()

    def isAccessibilitySelectorAllowed_(self, selector):
        name = selector.decode() if isinstance(selector, bytes) else str(selector)
        if name in ("accessibilityPerformPress", "setAccessibilityFocused:",
                    "setAccessibilityValue:"):
            node = self._pk_node()
            if node is None:
                return False
            if name == "setAccessibilityValue:":
                return node.write is not None
            is_field = node.role in _FIELDS
            return node.press is not None and is_field == (name == "setAccessibilityFocused:")
        return objc.super(_PuiKitElement, self).isAccessibilitySelectorAllowed_(selector)

    def accessibilityPerformPress(self):
        node = self._pk_node()
        if node is None or node.press is None or node.role in _FIELDS:
            return False
        self.tree().click_later(self.key)
        return True

    def setAccessibilityFocused_(self, focused):
        node = self._pk_node()
        if focused and node is not None and node.role in _FIELDS and not node.focused:
            self.tree().click_later(self.key)

    def setAccessibilityValue_(self, value):
        node = self._pk_node()
        if node is not None and node.write is not None:
            self.tree().write(node, "" if value is None else str(value))


class Tree:
    """The elements of one view."""

    def __init__(self, view):
        # Weakly: the view holds this, and Python's gc sees no cycle through it.
        self._view = objc.WeakRef(view)
        self._frame = None
        self._top: list[ax.Node] = []
        self._nodes: dict[tuple, ax.Node] = {}
        self._parents: dict[tuple, tuple | None] = {}
        self._elements: dict[tuple, _PuiKitElement] = {}

    # --- reading -------------------------------------------------------------

    def _refresh(self) -> None:
        if not NSThread.isMainThread():
            # Another process is answered on the main thread. Only this one,
            # asking about itself from a thread of its own, comes here: it gets
            # what was read last, as a frame may be being drawn.
            return
        view = self._view()
        backend = view.backend if view is not None else None
        if backend is None:
            self._top, self._nodes, self._parents = [], {}, {}
            self._drop()
            return
        frame = backend._frames_presented
        if frame == self._frame:
            return
        self._frame = frame
        with backend._window_scope(getattr(view, "pk_window", None)):
            panel = backend._shown_panel() if backend._shown_panel is not None else None
            modal = panel._top_interactive_slot() if panel is not None else None
            self._top = ax.build(
                backend._front, backend._front_widgets, backend.measure_text,
                modal=modal.widget if modal is not None else None,
                focused=panel.focused_leaf() if panel is not None else None,
            )
        self._nodes, self._parents = {}, {}
        self._index(self._top, None)
        self._drop()

    def _index(self, nodes: list[ax.Node], parent: tuple | None) -> None:
        for node in nodes:
            self._nodes[node.key] = node
            self._parents[node.key] = parent
            self._index(node.children, node.key)

    def _drop(self) -> None:
        """Tell the OS of the elements that are no more, so a client holding
        one is told it is invalid."""
        for key in [k for k in self._elements if k not in self._nodes]:
            element = self._elements.pop(key)
            NSAccessibilityPostNotification(
                element, NSAccessibilityUIElementDestroyedNotification)

    def node(self, key: tuple) -> ax.Node | None:
        self._refresh()
        return self._nodes.get(key)

    def top(self) -> list[_PuiKitElement]:
        self._refresh()
        return self.elements(self._top)

    def elements(self, nodes: list[ax.Node]) -> list[_PuiKitElement]:
        return [self._element(node.key) for node in nodes]

    def _element(self, key: tuple) -> _PuiKitElement:
        element = self._elements.get(key)
        if element is None:
            element = self._elements[key] = _PuiKitElement.alloc().init()
            element.tree = weakref.ref(self)
            element.key = key
        return element

    def parent(self, key: tuple):
        self._refresh()
        up = self._parents.get(key)
        return self._element(up) if up is not None else self._view()

    def focused(self):
        self._refresh()
        found = None
        for node in self._nodes.values():
            if node.current:
                return self._element(node.key)
            if node.focused:
                found = node
        return self._element(found.key) if found is not None else None

    def at(self, point):
        """The innermost element at a point of the screen, or None."""
        self._refresh()
        found, nodes = None, self._top
        while True:
            # The last drawn is on top.
            for node in reversed(nodes):
                if NSPointInRect(point, self.on_screen(node.box)):
                    found, nodes = node, node.children
                    break
            else:
                return self._element(found.key) if found is not None else None

    def on_screen(self, box: ax.Box):
        view = self._view()
        if view is None or view.window() is None:
            return NSZeroRect
        bw, bh = view.backend._base_w, view.backend._base_h
        x, y, w, h = box
        rect = view.convertRect_toView_(NSMakeRect(x * bw, y * bh, w * bw, h * bh), None)
        return view.window().convertRectToScreen_(rect)

    # --- acting --------------------------------------------------------------

    def click_later(self, key: tuple) -> None:
        """Click the element once the OS has its answer: what the click opens
        may keep the loop, and the client would wait for it."""
        AppHelper.callAfter(self._click, key)

    def _click(self, key: tuple) -> None:
        # Looked up again, and the widgets asked again: what is at that place
        # now may be something else, even before a frame shows it.
        self._frame = None
        node = self.node(key)
        if node is None or node.press is None:
            return
        view = self._view()
        x, y = node.press
        for kind in (EventType.MOUSE_DOWN, EventType.MOUSE_UP):
            view._pk_dispatch(Event(type=kind, x=x, y=y, button="left"))
        if view.backend is None or view.window() is None:
            return  # the click closed it
        # The pointer is still where the person has it.
        view._pk_dispatch(Event(type=EventType.MOUSE_MOVE, **_pointer(view)))

    def write(self, node: ax.Node, text: str) -> None:
        if not NSThread.isMainThread():
            AppHelper.callAfter(self.write, node, text)
            return
        write = node.write()
        if write is None:
            return
        try:
            write(text)
        except Exception:
            # The app's on_change; an exception must not reach AppKit.
            _log.exception("writing a text through accessibility")
        view = self._view()
        if view is None or view.backend is None:
            return
        backend = view.backend
        with backend._window_scope(getattr(view, "pk_window", None)):
            panel = backend._shown_panel() if backend._shown_panel is not None else None
        if panel is not None:
            panel.render()


def _pointer(view) -> dict[str, float]:
    window = view.window()
    point = view.convertPoint_fromView_(
        window.convertPointFromScreen_(NSEvent.mouseLocation()), None)
    if not NSPointInRect(point, view.bounds()) or not window.isKeyWindow():
        return {"x": -1.0, "y": -1.0}
    return {"x": point.x / view.backend._base_w, "y": point.y / view.backend._base_h}
