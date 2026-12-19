"""Widget-rendered menus — the fallback for backends without ``native_menus``.

Two widgets realize the backend-agnostic ``puikit.menu`` model in-window:

- ``MenuBar`` — a horizontal strip of top-level titles placed in the app's
  layout. On a ``native_menus`` backend it instead registers the model as the
  *OS* menu bar (``Panel.set_menu_bar``) and collapses to zero height, so the
  app places one ``MenuBar`` and never branches on the capability.
- ``MenuPopup`` — the floating list pushed as a modal Panel layer, shared by a
  bar entry dropping down and by a context menu (``Panel.popup_menu``). It
  handles separators, submenus (each opens a nested popup), live
  enabled/checked predicates, the keyboard, and the mouse.

Both reuse the same idioms as the DropDown popup: a framed, padded list on
vector backends; popup-background contrast on a character grid.
"""

from __future__ import annotations

from collections.abc import Callable

from .._accessibility import MENU, MENU_BAR, MENU_ITEM, Accessible, AccessiblePart
from ..backend import DEFAULT_STYLE, Style
from ..event import Event, EventType
from ..layout import LayoutContext, SizeRequest
from ..menu import Menu, MenuItem, MenuSeparator
from ..panel import DrawContext, Rect
from ..theme import DEFAULT_THEME
from .base import CONTROL_HEIGHT, Widget, tap_pitch


def _label_fg(ctx: DrawContext, theme, bg, enabled: bool):
    """A menu label's colour on ``bg``: the text colour made legible there,
    or for a disabled item that colour halfway to ``bg``. Drawn with auto-ink
    off - auto-ink raises any colour to body contrast, so a disabled label in
    the muted colour came out as dark as an enabled one on a light popup
    (xefm#1019)."""
    fg = ctx.ink(theme.text, on=bg)
    if enabled:
        return fg
    return tuple(round(a + (b - a) * 0.5) for a, b in zip(tuple(fg)[:3], tuple(bg)[:3]))

# Popup row height in base units: one cell on a grid, a little taller (centered
# text + padding) on vector backends — matching the other controls.
MENU_ROW_H = CONTROL_HEIGHT
_SUBMENU_ARROW = "▸"
_CHECK_MARK = "✓"
# Columns reserved left of the label for the check/submenu marker, and right
# padding, so labels and shortcuts line up across rows.
_MARKER_W = 2
_PAD = 1
# Horizontal padding on each side of a top-level MenuBar title, in base units.
# Real padding, NOT space glyphs: a space is a full cell on a terminal but only
# ~a quarter of one in a proportional GUI font, so space-padded titles crowd
# together on GUI. One whole base unit each side reads as one cell on a grid and
# the same gap on GUI, so the bar stays evenly spaced on both.
_TITLE_PAD = 1.0
#: Between a bar entry's icon and its label, in base units.
_ICON_GAP = 0.4


def popup_geometry(
    menu: Menu, measure: Callable[[str], float], vector: bool, tap: float = 0.0
) -> tuple[float, float, float]:
    """(width, height, row_h) of ``menu``'s popup in base units. Width fits the
    widest ``marker + label + shortcut`` row; height is one row per entry
    (separators included). Used by the Panel and the MenuBar to size the layer
    before it is pushed. ``tap`` is the least row height a finger needs
    (``Panel.tap_height``; 0.0 where nothing is tapped)."""
    row_h = max(MENU_ROW_H, tap) if vector else 1.0
    text_w = 0.0
    for entry in menu.items:
        if not isinstance(entry, MenuItem):
            continue
        w = measure(entry.mnemonic_label())
        if entry.shortcut:
            w += 2.0 + measure(entry.shortcut)
        elif entry.submenu is not None:
            w += 2.0
        text_w = max(text_w, w)
    width = _MARKER_W + text_w + 2 * _PAD
    sep_h = separator_height(row_h, vector)
    height = sum(sep_h if isinstance(e, MenuSeparator) else row_h for e in menu.items) or row_h
    return (width, height, row_h)


def separator_height(row_h: float, vector: bool) -> float:
    """A separator row's height in base units for items ``row_h`` tall: the
    item's on a grid and where items keep the pointer's pitch, half of that
    pitch where they are taller for a finger (``tap``) - a separator is only
    looked at, never tapped."""
    if not vector or row_h <= MENU_ROW_H:
        return row_h
    return MENU_ROW_H / 2.0


def fit_popup(
    x: float, y: float, w: float, h: float, row_h: float,
    screen: tuple[float, float], bar_w: float, top: float = 0.0,
) -> tuple[float, float, float, float]:
    """Place a ``w`` x ``h`` popup whose top-left wants to be (x, y) on a
    ``screen`` (width, height): nudged left/up to stay on it, and - when the
    whole list is taller than the screen - cut to the rows that fit and widened
    by ``bar_w`` for the scrollbar the popup then draws (MenuPopup scrolls).
    A list taller than the room below ``y`` but not the screen moves up rather
    than scrolls, as before. ``top`` is the highest the popup may sit: a
    MenuBar pulldown (and its submenus) passes the bar's bottom edge, so a
    long menu is cut to scroll below the bar rather than moved up over it.
    Returns (x, y, w, h)."""
    sw, sh = screen
    top = max(0.0, min(top, sh))
    room = sh - top
    if h > room:
        rows = max(1, int(room / row_h)) if row_h > 0 else 1
        h = rows * row_h
        w += bar_w
    x = max(0.0, min(x, sw - w))
    y = max(top, min(y, sh - h))
    return (x, y, w, h)


class MenuPopup(Widget):
    """A floating menu list pushed as a modal Panel layer.

    Modal: it owns events while open. Up/down move the cursor (skipping
    separators and disabled rows), enter fires the item and dismisses the whole
    chain, right enters the cursor row's submenu, escape (and left, inside a
    submenu) backs out one level, and an outside click cancels. Submenus open
    as nested popups to the right of their row.

    A pulldown hanging off a ``MenuBar`` carries ``bar``: there ←/→ with no
    submenu to enter hop to the adjacent bar entry's pulldown, and Alt+letter
    jumps straight to the bar entry with that mnemonic — the desktop menu
    convention (xefm#304). A plain letter is an item mnemonic in any menu:
    a unique first-letter match on an enabled row activates it, several
    matches cycle the cursor. A context menu has no bar to walk, so without
    it ← keeps closing and → keeps firing like enter."""

    def __init__(
        self,
        menu: Menu,
        row_h: float = 1.0,
        parent: "MenuPopup | None" = None,
        on_close: Callable[[], None] | None = None,
        bar: "MenuBar | None" = None,
        top: float = 0.0,
        sep_h: float | None = None,
    ):
        self.menu = menu
        # A separator's height: lower than an item's on a touch screen
        # (separator_height), the item's otherwise.
        self._sep_h = row_h if sep_h is None else sep_h
        # The highest this popup and its submenus may sit (fit_popup): the
        # bar's bottom edge for a MenuBar pulldown, so none covers the bar.
        self.top = top
        self._row_h = row_h
        self.parent = parent
        # Root popup only: called once the whole chain is torn down (e.g. the
        # Panel's on_done for a context menu).
        self.on_close = on_close
        # Root popup only, set when this is a MenuBar pulldown: the bar to walk
        # with ←/→ and Alt+letter once this chain has dismissed itself.
        self.bar = bar
        self._panel = None
        self._width = 0.0
        self._abs: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self._child: "MenuPopup | None" = None
        self._child_row = -1      # the row whose submenu is open
        self._hover_cancel: Callable[[], None] | None = None  # pending submenu open
        # Scroll offset in base units, for a list taller than the screen: the
        # Panel cuts the layer to what fits (fit_popup) and the rows slide
        # under it. _view_h is the layer's height from the last draw.
        self.offset = 0.0
        self._view_h = 0.0
        self._scrolls = False
        self.cursor = self._first_selectable()

    # --- selection helpers ----------------------------------------------------

    def _selectable(self, index: int) -> bool:
        entry = self.menu.items[index]
        return isinstance(entry, MenuItem) and entry.is_enabled()

    def _first_selectable(self) -> int:
        for i in range(len(self.menu.items)):
            if self._selectable(i):
                return i
        return -1

    def _step_cursor(self, direction: int) -> None:
        n = len(self.menu.items)
        if n == 0:
            return
        i = self.cursor
        for _ in range(n):
            i = (i + direction) % n
            if self._selectable(i):
                self.cursor = i
                self._reveal(i)
                return

    # --- scrolling -------------------------------------------------------------

    def _height_of(self, index: int) -> float:
        return self._sep_h if isinstance(self.menu.items[index], MenuSeparator) else self._row_h

    def _top_of(self, index: int) -> float:
        """Row ``index``'s top in the list, unscrolled: separators may be
        lower than items."""
        return sum(self._height_of(i) for i in range(index))

    def _content_h(self) -> float:
        return self._top_of(len(self.menu.items))

    def _max_offset(self) -> float:
        return max(0.0, self._content_h() - self._view_h)

    def _clamp_offset(self) -> None:
        self.offset = max(0.0, min(self.offset, self._max_offset()))

    def _reveal(self, index: int) -> None:
        """Scroll just enough that row ``index`` is wholly in view - what the
        keyboard does when the cursor walks past an edge."""
        if self._view_h <= 0:
            return
        top, h = self._top_of(index), self._height_of(index)
        if top < self.offset:
            self.offset = top
        elif top + h > self.offset + self._view_h:
            self.offset = top + h - self._view_h
        self._clamp_offset()

    def _row_at(self, local_y: float) -> int:
        """The item index under a y in this popup's own coordinates (scroll
        applied), or -1 outside the list."""
        if not (0 <= local_y < (self._view_h or self._content_h())):
            return -1
        y = local_y + self.offset
        top = 0.0
        for i in range(len(self.menu.items)):
            top += self._height_of(i)
            if y < top:
                return i
        return -1

    def _content_w(self) -> float:
        """The rows' width: the layer's, less the scrollbar column when the
        list scrolls."""
        if self._scrolls and self._panel is not None:
            return max(0.0, self._width - self._panel.backend.scrollbar_units)
        return self._width

    # --- drawing -------------------------------------------------------------

    def _hover_row(self, ctx: DrawContext) -> int | None:
        pointer = ctx.pointer
        if pointer is None:
            return None
        px, py = pointer
        rx, ry, rw, rh = ctx.screen_rect
        if not (rx <= px < rx + self._content_w() and ry <= py < ry + rh):
            return None
        row = self._row_at(py - ry)
        return row if row >= 0 else None

    def draw(self, ctx: DrawContext) -> None:
        self._panel = ctx.panel
        self._abs = ctx.screen_rect
        if self._child is None:
            # The deepest popup of the chain is the modal layer, so it takes the
            # pointer for the whole window and routes it: the bar it hangs from,
            # itself, or a popup further up the chain (_pointer_moved).
            sw, sh = ctx.panel.backend.size_units
            ctx.request_pointer_motion(
                self._pointer_moved, region=(-self._abs[0], -self._abs[1], sw, sh))
        theme = ctx.theme or DEFAULT_THEME
        wu, hu = ctx.size_units
        self._width = wu
        self._view_h = hu
        row_h = self._row_h
        self._scrolls = self._content_h() > hu + 1e-6
        self._clamp_offset()
        full_w = wu
        if self._scrolls:
            wu = max(0.0, wu - ctx.panel.backend.scrollbar_units)
        text_dy = (row_h - 1.0) / 2.0
        ctx.fill_rect(0, 0, wu, hu, Style(bg=theme.popup_bg))
        hover = self._hover_row(ctx)
        # A pointing hand over an actionable row (an enabled item, not a
        # separator or disabled row); one intent, resolved per backend.
        if hover is not None:
            entry = self.menu.items[hover]
            if isinstance(entry, MenuItem) and entry.is_enabled():
                ctx.set_cursor("pointer")

        next_top = -self.offset
        for i, entry in enumerate(self.menu.items):
            top, h = next_top, self._height_of(i)
            next_top += h
            if top + h <= 0:
                continue
            if top >= hu:
                break
            if isinstance(entry, MenuSeparator):
                # A hairline on GUI, a ─ run on grid — the Panel layer picks.
                ctx.draw_hairline(
                    _PAD, top + h / 2.0, max(0.0, wu - 2 * _PAD),
                    style=Style(fg=theme.popup_border, bg=theme.popup_bg),
                )
                continue
            enabled = entry.is_enabled()
            if i == self.cursor:
                row_bg = theme.selection_bg
            elif i == hover and enabled:
                row_bg = getattr(theme, "popup_hover_bg", None) or theme.hover_bg
            else:
                row_bg = theme.popup_bg
            if row_bg != theme.popup_bg:
                ctx.fill_rect(0, top, wu, row_h, Style(bg=row_bg))
            fg = _label_fg(ctx, theme, row_bg, enabled)
            # Check marker in the reserved left column.
            if entry.is_checked():
                ctx.draw_text(_PAD, top + text_dy, _CHECK_MARK, Style(fg=fg, bg=row_bg),
                              ink=False)
            label_x = _MARKER_W
            avail = max(0, int(wu) - label_x - _PAD)
            ctx.draw_text(label_x, top + text_dy, entry.mnemonic_label()[:avail], Style(fg=fg, bg=row_bg),
                          ink=False)
            # Right-aligned shortcut hint, or the submenu arrow.
            if entry.submenu is not None:
                ctx.draw_text(wu - _PAD - 1, top + text_dy, _SUBMENU_ARROW,
                              Style(fg=fg, bg=row_bg), ink=False)
            elif entry.shortcut:
                sx = wu - _PAD - ctx.measure_text(entry.shortcut)
                hint = (Style(fg=theme.muted_text, bg=row_bg) if enabled
                        else Style(fg=fg, bg=row_bg))
                # An enabled item's hint is muted and auto-inked as before; a
                # disabled one's takes the label's dimmed colour as it is.
                ctx.draw_text(sx, top + text_dy, entry.shortcut, hint, ink=enabled)

        if self._scrolls:
            ratio = hu / self._content_h()
            span = self._max_offset()
            pos = self.offset / span if span > 0 else 0.0
            ctx.draw_scrollbar(wu, 0, hu, max(0.0, min(1.0, pos)), ratio)

        if ctx.vector_shapes:
            ctx.round_rect(0, 0, full_w, hu, Style(fg=theme.popup_border), radius=5.0)

    # --- chain teardown -------------------------------------------------------

    def _pop_if_top(self) -> None:
        panel = self._panel
        if panel is not None and panel._layers and panel._layers[-1].widget is self:
            panel.pop_layer()

    def _back(self) -> None:
        """Close just this level, returning to the parent (or finishing the
        whole menu when this is the root)."""
        self._cancel_hover_open()
        self._pop_if_top()
        if self.parent is not None:
            self.parent._child = None
        elif self.on_close is not None:
            self.on_close()

    def _dismiss(self) -> None:
        """Tear down the whole chain from this (active) popup up to the root."""
        self._cancel_hover_open()
        self._pop_if_top()
        if self.parent is not None:
            self.parent._dismiss()
        elif self.on_close is not None:
            self.on_close()

    def _open_submenu(self, index: int) -> None:
        entry = self.menu.items[index]
        if not isinstance(entry, MenuItem) or entry.submenu is None or self._panel is None:
            return
        rx, ry, rw, _rh = self._abs
        vector = self._panel.backend.capabilities.supports("vector_shapes")
        backend = self._panel.backend
        w, h, row_h = popup_geometry(entry.submenu, backend.measure_text, vector,
                                     tap=self._panel.tap_height)
        child = MenuPopup(entry.submenu, row_h=row_h, parent=self, top=self.top,
                          sep_h=separator_height(row_h, vector))
        self._child = child
        self._child_row = index
        # Open to the right of this row, nudged on-screen (and cut to a
        # scrolling list when taller than the screen).
        x, y, w, h = fit_popup(
            rx + rw, ry + self._top_of(index) - self.offset, w, h, row_h,
            backend.size_units, backend.scrollbar_units, top=self.top)
        # One above this popup's own layer, wherever that is: a popup opened
        # over a modal dialog sits above 60, and its submenu must follow it.
        own = next((slot.z for slot in self._panel._layers if slot.widget is self), 60)
        self._panel.push_layer(
            child, z=own + 1,
            hints={"shadow": True, "x": x, "y": y, "w": w, "h": h},
        )

    def _bar(self) -> "MenuBar | None":
        root = self
        while root.parent is not None:
            root = root.parent
        return root.bar

    def _navigate_bar(self, direction: int) -> bool:
        """When this chain hangs off a MenuBar, close the whole chain and ask
        the bar to open the adjacent pulldown. False when there is no bar."""
        bar = self._bar()
        if bar is None:
            return False
        self._dismiss()
        bar._navigate(direction)
        return True

    def _jump_bar_mnemonic(self, letter: str) -> bool:
        """Alt+letter while open: close the chain and open the bar entry with
        that mnemonic. False (nothing closed) when no bar entry matches."""
        bar = self._bar()
        index = bar.mnemonic_index(letter) if bar is not None else None
        if index is None:
            return False
        self._dismiss()
        bar._do_open(index)
        return True

    # --- item mnemonics -------------------------------------------------------

    def _jump_mnemonic(self, letter: str) -> None:
        """A plain letter is an item mnemonic, resolved the way Windows menus
        do: a unique first-letter match among the enabled rows activates it
        outright (a submenu parent opens); several matches only cycle the
        cursor through them, so enter commits the one the user means."""
        matches = [
            i for i in range(len(self.menu.items))
            if self._selectable(i)
            and self.menu.items[i].mnemonic_letter() == letter
        ]
        if not matches:
            return
        if len(matches) == 1:
            self.cursor = matches[0]
            self._reveal(self.cursor)
            self._activate(matches[0])
            return
        after = [i for i in matches if i > self.cursor]
        self.cursor = after[0] if after else matches[0]
        self._reveal(self.cursor)

    # --- hover (motion with no button held) ------------------------------------

    #: How long the pointer rests on a row before its submenu opens, so a sweep
    #: across the rows does not open and close every submenu on the way.
    SUBMENU_HOVER_DELAY = 0.25

    def _chain(self) -> list["MenuPopup"]:
        """This popup and its parents, innermost first."""
        out, p = [], self
        while p is not None:
            out.append(p)
            p = p.parent
        return out

    def _pointer_moved(self, event: Event) -> bool:
        """Bare motion, taken by the deepest popup for the whole window: over a
        bar title, switch to that pulldown; over a row of a popup in the chain,
        hover it (_hover_row_at). Returns whether the frame changes."""
        sx = self._abs[0] + (event.x or 0.0)
        sy = self._abs[1] + (event.y or 0.0)
        bar = self._bar()
        if bar is not None:
            index = bar._title_at(sx, sy)
            if index is not None and index != bar._index:
                self._dismiss()
                bar._do_open(index)
                return True
        for popup in self._chain():
            rx, ry, rw, rh = popup._abs
            if rx <= sx < rx + rw and ry <= sy < ry + rh:
                if sx >= rx + popup._content_w():
                    return False  # the scrollbar column: no row there
                return popup._hover_row_at(popup._row_at(sy - ry))
        return False

    def _hover_row_at(self, row: int) -> bool:
        """The pointer rests on ``row`` of this popup: the cursor follows it, a
        submenu open on another row closes, and this row's submenu opens once
        the pointer has stayed SUBMENU_HOVER_DELAY."""
        if not (0 <= row < len(self.menu.items)) or not self._selectable(row):
            self._cancel_hover_open()
            return False
        changed = self.cursor != row
        self.cursor = row
        if self._child is not None and row != self._child_row:
            self._close_children()
            changed = True
        entry = self.menu.items[row]
        if entry.submenu is not None and self._child is None:
            self._schedule_hover_open(row)
        elif entry.submenu is None:
            self._cancel_hover_open()
        return changed

    def _close_children(self) -> None:
        while self._child is not None:
            deepest = self._child
            while deepest._child is not None:
                deepest = deepest._child
            deepest._cancel_hover_open()
            deepest._back()

    def _schedule_hover_open(self, row: int) -> None:
        if self._panel is None:
            return
        self._cancel_hover_open()

        def fire() -> None:
            self._hover_cancel = None
            if self._child is None and self.cursor == row and self._panel is not None:
                self._open_submenu(row)
                self._panel.render()

        self._hover_cancel = self._panel.call_later(self.SUBMENU_HOVER_DELAY, fire)

    def _cancel_hover_open(self) -> None:
        if self._hover_cancel is not None:
            self._hover_cancel()
            self._hover_cancel = None

    # --- events --------------------------------------------------------------

    def _activate(self, index: int) -> None:
        entry = self.menu.items[index]
        if not isinstance(entry, MenuItem) or not entry.is_enabled():
            return
        if entry.submenu is not None:
            self._open_submenu(index)
            return
        # Tear the menu chain down *before* firing the callback: an action may
        # itself push a layer (a message box, a dialog), and once it does this
        # popup is no longer the top layer, so a later _dismiss() would skip it
        # (see _pop_if_top) and leave the menu open behind the new overlay.
        self._dismiss()
        entry.activate()

    def accessible(self) -> Accessible:
        parts, top = [], -self.offset
        for i, entry in enumerate(self.menu.items):
            h = self._height_of(i)
            if isinstance(entry, MenuItem):
                parts.append(AccessiblePart(
                    Rect(0.0, top, self._content_w(), h), label=entry.label,
                    value=entry.shortcut, role=MENU_ITEM, enabled=entry.is_enabled(),
                    checked=True if entry.is_checked() else None,
                    current=i == self.cursor, key=(i, entry.label),
                ))
            top += h
        return Accessible(MENU, parts=parts)

    def handle_event(self, event: Event) -> bool:
        if event.type is EventType.KEY:
            key = event.key
            in_range = 0 <= self.cursor < len(self.menu.items)
            if key == "up":
                self._step_cursor(-1)
            elif key == "down":
                self._step_cursor(1)
            elif event.means("enter") or event.char == " ":
                if in_range:
                    self._activate(self.cursor)
            elif key == "right":
                # → enters the cursor row's submenu; with none to enter, a bar
                # pulldown hops to the next menu, a context menu fires the row.
                entry = self.menu.items[self.cursor] if in_range else None
                if (isinstance(entry, MenuItem) and entry.is_enabled()
                        and entry.submenu is not None):
                    self._open_submenu(self.cursor)
                elif not self._navigate_bar(1) and in_range:
                    self._activate(self.cursor)
            elif key == "left":
                # ← backs out of a submenu; at the root of a bar pulldown it
                # hops to the previous menu instead of closing outright.
                if self.parent is not None or not self._navigate_bar(-1):
                    self._back()
            elif event.means("escape"):
                self._back()
            elif key in ("f10", "alt"):
                # The menu-activation key toggles: pressed with the menu
                # already open, it closes the whole chain (as on Windows).
                self._dismiss()
            elif isinstance(key, str) and len(key) == 1 and key.isalpha():
                mods = frozenset(event.modifiers or ())
                if mods == frozenset({"alt"}):
                    self._jump_bar_mnemonic(key)
                elif not mods & {"ctrl", "cmd", "alt"}:
                    self._jump_mnemonic(key)
            return True
        if event.type is EventType.MOUSE_SCROLL:
            # A wheel notch or a touch swipe slides the list when it is cut to
            # the screen; the cursor stays where it is. Swallowed either way.
            if self._scrolls:
                amount = event.hints.get("scroll_units")
                if amount is None:
                    amount = float(event.scroll or 0) * self._row_h
                self.offset -= amount
                self._clamp_offset()
                self._close_children()
            return True
        if event.type is EventType.MOUSE_CLICK:
            on_bar = (self._scrolls and event.x is not None and event.y is not None
                      and self._content_w() <= event.x < self._width
                      and 0 <= event.y < self._view_h)
            if on_bar:
                # A click on the scrollbar jumps the list to that point.
                self.offset = (event.y / self._view_h) * self._max_offset() if self._view_h else 0.0
                self._clamp_offset()
                return True
            row = self._row_at(event.y) if event.y is not None else -1
            inside_x = event.x is not None and 0 <= event.x < self._width
            inside = inside_x and row >= 0
            if inside and self._selectable(row):
                self.cursor = row
                self._activate(row)
            elif inside:
                pass  # a disabled item or a separator: nothing to do, stay open
            elif not self._click_to_ancestor(event):
                self._dismiss()  # click outside cancels the whole menu
            return True
        return True  # modal: swallow everything else

    def _click_to_ancestor(self, event: Event) -> bool:
        """A click outside this submenu that lands on a popup it hangs from:
        that popup takes it, its submenus below closed first. A submenu is the
        top layer, so a click on its parent's row - the one whose hover opened
        it - reached it and closed the whole chain as a click outside (xefm#1019,
        the terminal's widget menus). Whether an ancestor took it."""
        if event.x is None or event.y is None:
            return False
        sx, sy = self._abs[0] + event.x, self._abs[1] + event.y
        popup = self.parent
        while popup is not None:
            px, py, pw, ph = popup._abs
            if px <= sx < px + pw and py <= sy < py + ph:
                row = popup._row_at(sy - py)
                if row == popup._child_row and popup._child is not None:
                    return True  # its row: the submenu it opened stays
                popup._close_children()
                popup.handle_event(event.translated(self._abs[0] - px, self._abs[1] - py))
                return True
            popup = popup.parent
        return False


class MenuBar(Widget):
    """A top-level menu bar. Placed once in the app's layout (a content-sized
    row). On a ``native_menus`` backend it registers ``menu`` as the OS menu
    bar and claims no in-window space; otherwise it renders an in-window strip
    of the top-level titles, each opening a ``MenuPopup`` below it.

    Deliberately NOT a focus stop: no desktop puts the menu bar in the Tab
    order, and taking focus on click is exactly how a bar entry stayed
    highlighted after its pulldown closed (xefm#304 — the pulldown is modal,
    so the outside click that dismissed it could never move focus back). The
    open entry's title is highlighted from the pulldown's open state instead.
    Keyboard access is the app binding its menu-activation key (F10, a bare
    Alt tap) to :meth:`open_menu`, and Alt+letter to :meth:`open_menu_mnemonic`
    (Alt+F → File, by title first letter); once a pulldown is open, ←/→ and
    Alt+letter walk the bar and plain letters pick items (``MenuPopup``,
    which receives this bar as its ``bar``)."""


    def __init__(self, menu: Menu, style: Style = DEFAULT_STYLE, height: float | None = None):
        # A Menu whose items each carry a submenu (their labels are the bar
        # entries). Plain items without a submenu still work (they fire on click).
        self.menu = menu
        self.style = style
        #: The bar's height in base units on a pixel layout (``None``: a
        #: control's, ``CONTROL_HEIGHT``) - taller for a finger on a touch
        #: screen. A character grid keeps its one row. Settable; the next
        #: layout takes it.
        self.height = height
        self._panel = None
        self._installed_native = False
        self._abs: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 1.0)
        self._entry_x: list[tuple[int, int, MenuItem]] = []  # (x0, x1, item) per render
        self._index = 0      # entry of the open (or last-open) pulldown
        self._open = False   # whether that pulldown is up right now

    def set_menu(self, menu: Menu) -> None:
        """Swap in a rebuilt menu — for an app whose labels are derived from
        something that can change while it runs (xefm#382: the shortcut hints
        beside each item name the live keymap, and a config reload rebinds it).

        The in-window bar just draws the new titles on the next frame. An OS bar
        is already installed by then, and installing is the only way to change
        it — ``set_menu_bar`` replaces the platform bar wholesale — so it is
        re-registered here rather than left showing the menu built at startup."""
        self.menu = menu
        # Title spans belong to the titles that were drawn; the next draw lays
        # out the new ones. Until then a click maps to nothing, which is right:
        # better than opening the entry that used to be at those pixels.
        self._entry_x = []
        self._index = min(self._index, max(0, len(self._entries()) - 1))
        if self._installed_native and self._panel is not None:
            self._panel.set_menu_bar(menu)

    # --- geometry -------------------------------------------------------------

    def measure(self, ctx: LayoutContext, axis: str, available: float) -> SizeRequest:
        if axis == "y":
            if ctx.native_menus:
                return SizeRequest(min=0.0, preferred=0.0, max=0.0)
            h = 1.0 if ctx.snap else tap_pitch(ctx, self.height or CONTROL_HEIGHT)
            return SizeRequest(min=h, preferred=h, max=h)
        return SizeRequest()

    def _entries(self) -> list[MenuItem]:
        return self.menu.selectable

    # --- drawing -------------------------------------------------------------

    def draw(self, ctx: DrawContext) -> None:
        self._panel = ctx.panel
        self._abs = ctx.screen_rect
        if ctx.native_menus:
            # The OS owns the bar; register it once and take no in-window space.
            if not self._installed_native and ctx.panel is not None:
                ctx.panel.set_menu_bar(self.menu)
                self._installed_native = True
            return

        theme = ctx.theme or DEFAULT_THEME
        wu, hu = ctx.size_units
        ty = (hu - 1.0) / 2.0
        ctx.fill_rect(0, 0, wu, hu, Style(bg=theme.popup_bg))
        entries = self._entries()
        self._entry_x = []
        x = float(_PAD)
        # Icons are an ornament worth drawing only as pictures on a pixel
        # layout: a grid row would show each as its alt glyph.
        pictures = ctx.images and ctx.pixel_layout
        icon_h = min(1.4, max(0.0, hu - 0.4))
        base_w, base_h = ctx.base_pixel_size
        icon_w = icon_h * (base_h / base_w if base_w else 1.0)
        for i, item in enumerate(entries):
            # The title reads as selected exactly while its pulldown is open —
            # never from focus, which the bar does not take (xefm#304).
            open_here = self._open and i == self._index
            bg = theme.selection_bg if open_here else theme.popup_bg
            fg = _label_fg(ctx, theme, bg, item.is_enabled())
            icon = item.icon
            if callable(icon):
                icon = icon(tuple(fg)[:3])
            lead = icon_w + _ICON_GAP if pictures and icon is not None else 0.0
            # Pad with real base units, not surrounding spaces (which collapse to
            # a thin gap under a proportional font); the span the title occupies
            # is the padding plus the icon and the measured label.
            w = ctx.measure_text(item.mnemonic_label())
            span = _TITLE_PAD + lead + w + _TITLE_PAD
            if open_here:
                ctx.fill_rect(x, 0, span, hu, Style(bg=theme.selection_bg))
            if lead:
                ctx.draw_image(x + _TITLE_PAD, (hu - icon_h) / 2.0, icon,
                               hints={"w": icon_w, "h": icon_h, "fit": "contain", "alt": ""})
            ctx.draw_text(x + _TITLE_PAD + lead, ty, item.mnemonic_label(), Style(fg=fg, bg=bg), ink=False)
            self._entry_x.append((x, x + span, item))
            x += span

        # A pointing hand over an enabled top-level title, so the bar reads as
        # clickable. Pointer taken in widget-local coords (screen pointer minus
        # this widget's origin), tested against the title spans built above.
        pointer = ctx.pointer
        if pointer is not None:
            rx, ry, _rw, rh = self._abs
            lx, ly = pointer[0] - rx, pointer[1] - ry
            if 0 <= ly < rh and any(
                x0 <= lx < x1 and item.is_enabled() for x0, x1, item in self._entry_x
            ):
                ctx.set_cursor("pointer")

    # --- opening --------------------------------------------------------------

    @property
    def takes_activation_key(self) -> bool:
        """Whether an activation key (F10, a bare Alt tap) opens this bar.

        False once the OS bar has taken the menu over, where activation belongs
        to the platform and :meth:`open_menu` answers nothing. An app asks the
        bar this — never the backend's capabilities — so that a help screen or a
        shortcut hint can leave out a key that would do nothing, without the app
        learning what a ``native_menus`` backend is.

        True before the first draw: nothing has been installed yet, and the
        in-window bar is what a bar is until a backend says otherwise."""
        return not self._installed_native

    def open_menu(self, index: int = 0) -> bool:
        """Open the pulldown of bar entry ``index`` — what the app's
        menu-activation key (F10, a bare Alt tap) calls. Once open, ←/→ walk
        the bar and escape closes. Returns False without opening on a
        ``native_menus`` backend (the OS bar owns activation there), before
        the first draw, and while a pulldown is already up (the open pulldown
        is modal, so the activation key reaching the *bar* again means a
        programmatic double call, not the user)."""
        if self._installed_native or self._panel is None or self._open:
            return False
        entries = self._entries()
        if not entries:
            return False
        self._do_open(index % len(entries))
        return True

    def mnemonic_index(self, letter: str) -> int | None:
        """The enabled bar entry whose mnemonic is ``letter``
        (case-insensitive), or None. The mnemonic is the title's first letter
        unless the item names one — File is Alt+F without any markup in the
        label, and ファイル is Alt+F with ``mnemonic="F"``."""
        letter = letter.lower()
        for i, item in enumerate(self._entries()):
            if item.mnemonic_letter() == letter and item.is_enabled():
                return i
        return None

    def open_menu_mnemonic(self, letter: str) -> bool:
        """Open the pulldown whose title starts with ``letter`` — what the
        app's Alt+letter accelerator calls (Alt+F → File). Same refusals as
        :meth:`open_menu`, plus False when no enabled title matches. With a
        pulldown already open, Alt+letter reaches the modal popup instead,
        which jumps between bar entries itself."""
        if self._installed_native or self._panel is None or self._open:
            return False
        index = self.mnemonic_index(letter)
        if index is None:
            return False
        self._do_open(index)
        return True

    def _do_open(self, index: int) -> None:
        entries = self._entries()
        if self._panel is None or not (0 <= index < len(entries)):
            return
        item = entries[index]
        menu = item.submenu if item.submenu is not None else Menu(item)
        # The entry's left edge from the last render; a pre-render open (no
        # spans yet) falls back to the bar's own left edge.
        x0 = self._entry_x[index][0] if index < len(self._entry_x) else float(_PAD)
        rx, ry, _rw, rh = self._abs
        self._index = index
        self._open = True
        self._panel.popup_menu(
            menu, rx + x0, ry + rh,
            on_done=self._pulldown_closed, bar=self,
        )

    def _pulldown_closed(self) -> None:
        self._open = False

    def _title_at(self, sx: float, sy: float) -> int | None:
        """The enabled bar entry under screen point (sx, sy), or None."""
        rx, ry, _rw, rh = self._abs
        if not (ry <= sy < ry + rh):
            return None
        lx = sx - rx
        for i, (x0, x1, item) in enumerate(self._entry_x):
            if x0 <= lx < x1 and item.is_enabled():
                return i
        return None

    def _navigate(self, direction: int) -> None:
        """←/→ handed up from the open pulldown, which has already dismissed
        itself: open the neighboring entry's pulldown, wrapping at the ends."""
        entries = self._entries()
        if entries:
            self._do_open((self._index + direction) % len(entries))

    # --- events --------------------------------------------------------------

    def accessible(self) -> Accessible:
        return Accessible(MENU_BAR, parts=[
            AccessiblePart(
                Rect(x0, 0.0, x1 - x0, float("inf")), label=item.label, role=MENU_ITEM,
                enabled=item.is_enabled(), selected=self._open and i == self._index,
                key=(i, item.label),
            ) for i, (x0, x1, item) in enumerate(self._entry_x)
        ])

    def handle_event(self, event: Event) -> bool:
        if event.type is EventType.MOUSE_CLICK and event.x is not None:
            for i, (x0, x1, _item) in enumerate(self._entry_x):
                if x0 <= event.x < x1:
                    self._do_open(i)
                    return True
        return False
