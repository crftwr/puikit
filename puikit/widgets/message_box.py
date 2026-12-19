"""A modal message box (alert / confirm), shown as a Panel layer.

``show_message_box`` pushes a ``MessageBox`` as a layer with the same
shadow + dim_below intent the demo dialogs use, so GUI raises it with a real
drop shadow over a dimmed page and TUI falls back to draw order — one modal,
every backend. The box shows an icon, a title, a (multi-line) message, and a
row of buttons; left/right or tab move between buttons, enter/space activates
the focused one, escape picks the cancel button (or does nothing when the
box is not ``dismissable``), and a click activates a button directly. A box
with one button - a message to read - also closes on a click outside it, as a
picker does; a question (two buttons or more) stays until it is answered. With
``default=None`` no button is focused until a key puts the focus on one. It pops
itself and reports the chosen label through ``on_result``.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Any

from ..backend import DEFAULT_STYLE, Style, TextAttribute
from ..event import Event, EventType
from ..font import Font
from ..layout import LayoutContext
from ..panel import DrawContext
from ..text import _split_lines, wrap_text
from .button import Button
from .markdown_view import MarkdownView

# Horizontal gap between adjacent buttons in the row, in base units.
_BUTTON_GAP = 1.0

# Vector (GUI) vertical rhythm, in base units. On a character grid the box uses
# whole rows; on a vector backend those read as an airy, over-tall dialog, so the
# header is sized to the measured title line — an equal pad above and below its
# line box, so it is thin and balanced — and one uniform gap separates the bands
# (title→message, message→buttons, buttons→bottom), so they read evenly spaced.
_GUI_GAP = 0.65
_GUI_TITLE_PAD = 0.18


def _gui_title_bar_h(line_h: float) -> float:
    """Vector title-bar height: the title line box framed by an equal pad above
    and below. Shared by draw() and the size calc so they agree."""
    return line_h + 2.0 * _GUI_TITLE_PAD


class MessageBox:
    """Modal layer content for an alert/confirm dialog. Construct via
    ``show_message_box`` rather than directly; it sizes and pushes the layer."""

    _accessible_text = "static"  # its own texts are only read

    def __init__(
        self,
        message: str,
        title: str = "",
        buttons: Sequence[str] = ("OK",),
        icon: str = "info",
        default: int | None = 0,
        cancel: int | None = None,
        on_result: Callable[[str], None] | None = None,
        markdown: bool = False,
        dismissable: bool = True,
        on_link: Callable[[str], bool] | None = None,
    ):
        self.message = message
        self.title = title
        self.buttons = list(buttons)
        self.icon = icon
        # When set, the message is rendered as Markdown (via a MarkdownView) so a
        # caller can style parts of it — a `code` span for a filename or path,
        # **bold**, *italic*, a link — instead of one flat run. Built lazily in
        # draw() once the theme is known, so its spans sit on the popup surface.
        self.markdown = markdown
        self._md: MarkdownView | None = None
        # A markdown message's links go to the MarkdownView's ``on_link`` first:
        # True when the caller handled the href (an in-app page), False to let
        # the view open it through the Panel as usual.
        self.on_link = on_link
        # The default button (initially focused, so the one a bare Enter
        # presses) and the one escape chooses (defaults to the last button, the
        # conventional Cancel slot). None for a box that may appear while the
        # user is typing: no button is focused, so an Enter or a Space meant for
        # something else presses nothing, until an arrow or Tab focuses one.
        self.default = (
            None if default is None else max(0, min(default, len(self.buttons) - 1))
        )
        self.focused = self.default
        self.cancel = cancel if cancel is not None else len(self.buttons) - 1
        # False for a question that must be answered: every button is an
        # answer, none is Cancel, so escape does nothing.
        self.dismissable = dismissable
        self.on_result = on_result
        self._panel: Any = None
        # The box's extent as last drawn: a click outside it closes a box with
        # one button.
        self._box: tuple[float, float] | None = None
        # The row of buttons rendered as real Button widgets, so the message box
        # shares the regular button's flat fill, focus ring, and hover/pressed
        # cues on every backend instead of hand-painting its own. Every button is
        # a neutral "secondary": Enter presses the *focused* button, and with
        # none focused it presses nothing, so the focus ring already says what
        # Enter does. An accent fill pinned to the default would only repeat
        # that while focus is still there, and once focus moves it would mark a
        # second button that Enter no longer presses.
        self._widgets = [
            Button(
                label,
                variant="secondary",
                on_click=(lambda i=i: self._close(i)),
            )
            for i, label in enumerate(self.buttons)
        ]
        # Absolute-to-local button rects (x0, x1, y0, y1) captured during draw,
        # so a click can be routed to the button it landed on.
        self._button_x: list[tuple[float, float, float, float]] = []
        # The markdown message region (x0, y0, x1, y1), captured during draw, so
        # a click on the message can be routed to the MarkdownView — the view
        # owns the link hit-testing that makes a link in the message clickable.
        self._md_rect: tuple[float, float, float, float] | None = None
        # A plain message broken at the box's width (show_message_box), so a
        # line wider than the screen - a long path - is not cut off: what the
        # user cannot see they cannot agree to.
        self._rows: list[str] | None = None

    # --- drawing -------------------------------------------------------------

    def _lines(self) -> list[str]:
        # The rows show_message_box wrapped the message to, where it did.
        return self._rows if self._rows is not None else _split_lines(self.message)

    def _row_metrics(self, lc: LayoutContext) -> tuple[list[float], float]:
        """Per-button widths and the shared row height, each button measuring
        itself exactly as the layout would size a content button — so the box
        reserves the same widths the buttons draw at."""
        if not self._widgets:
            return [], 0.0
        height = self._widgets[0].measure(lc, "y", 0.0).preferred
        widths = [w.measure(lc, "x", height).preferred for w in self._widgets]
        return widths, height

    def draw(self, ctx: DrawContext) -> None:
        self._panel = ctx.panel
        # The dialog surface follows the theme's popup role, not the backend's
        # hardcoded default fill — otherwise a light theme would draw a dark box
        # (and, with text defaulting to the theme's dark foreground, invisible
        # text). Frame it in the popup border color the same way.
        theme = ctx.theme
        box_style = (
            Style(bg=theme.popup_bg, fg=theme.popup_border) if theme is not None else DEFAULT_STYLE
        )
        # Frame the box at its *exact* extent, not ctx.width/ctx.height — those
        # truncate the layer's fractional size to whole units, so a box with a
        # fractional height (the GUI rhythm below) would draw its frame short of
        # the fill (the Panel fills the full fractional rect). size_units is the
        # true extent; whole-unit backends round it back to the same cells.
        box_w, box_h = ctx.size_units
        self._box = (box_w, box_h)
        ctx.draw_box(0, 0, box_w, box_h, box_style, hints={"fill": True})
        # The icon, title, and message must sit on the dialog *surface*, so pin
        # their background to the box fill (popup_bg). A bg-less run instead
        # inherits the layer's default background — the backend's dark fill —
        # which paints a dark band behind the text and a dark square behind the
        # icon, invisible on a light theme's white dialog. The foreground falls
        # through to the theme text color (resolved by the Panel's text seam).
        surface_bg = theme.popup_bg if theme is not None else None
        title_style = Style(bg=surface_bg, attr=TextAttribute.BOLD)
        msg_style = Style(bg=surface_bg)
        # On a character grid the header takes whole rows (icon/title on row 1, the
        # rule on row 2, the message from row 3). On a vector backend those full
        # base-unit rows read as an airy, over-tall header, so the header is sized
        # to the measured title line — an equal pad above/below its line box, thin
        # and balanced — with the message a uniform gap below the rule. (Kept in
        # step with xefm.dialog_geometry.draw_title_bar and the size calc below.)
        tight = ctx.vector_shapes
        if tight:
            head_y = _GUI_TITLE_PAD
            rule_y = _gui_title_bar_h(ctx.line_height(title_style))
            msg_y0 = rule_y + _GUI_GAP
        else:
            head_y, rule_y, msg_y0 = 1.0, 2.0, 3.0
        if self.icon:
            ctx.draw_icon(2, head_y, self.icon, msg_style)
        if self.title:
            ctx.draw_text(5, head_y, self.title, title_style)
            # A rule beneath the title (and icon), connecting to the box frame, so
            # the title reads as a distinct bar separated from the message rather
            # than floating above it; drawn on the popup surface in the frame color.
            rule_style = (
                Style(fg=theme.popup_border, bg=surface_bg) if theme is not None else DEFAULT_STYLE
            )
            ctx.draw_frame_divider(rule_y, style=rule_style)

        # Button row along the bottom, centered as a group and drawn as real
        # Button widgets via draw_child — so each carries the flat fill, focus
        # ring, and hover/pressed cues of the regular button. The focused button
        # is marked through the "focused" hint (the layer holds the focus, so the
        # ring lights on exactly one button), and moving focus moves the ring —
        # the one cue for what Enter presses. Laid out
        # first so the message region knows where the buttons begin.
        lc = ctx.layout_context()
        widths, bh = self._row_metrics(lc)
        total = sum(widths) + _BUTTON_GAP * (len(widths) - 1)
        wu, hu = ctx.size_units
        bx = max(2.0, (wu - total) / 2.0)
        # Buttons bottom-anchored one gap above the bottom frame; on vector that
        # gap equals the message→button and title→message gaps, so the three read
        # evenly (the grid keeps its whole-row spacing).
        by = max(0.0, hu - bh - (_GUI_GAP if tight else 1.0))
        if lc.snap:
            # Whole-unit backends round each draw coordinate independently, so a
            # half-unit row origin (an odd-width box centering an even-width row)
            # would desync the button's bracket focus cue from its centered label
            # — the closing "]" lands one column short. Snap the origin to the
            # base unit grid so brackets and label round in step.
            bx, by = round(bx), round(by)

        if self.markdown:
            # Rich message: render through a MarkdownView so inline `code`,
            # **bold**, *italic*, and links style parts of the text. Its spans
            # must sit on the popup surface, so pin the view's base background to
            # popup_bg (re-parse only when it actually changes — e.g. a theme
            # toggle — so a static dialog re-lays out once). The region spans from
            # the message row down to the button row; the view top-aligns and
            # virtualizes, so extra space is just blank surface.
            md_style = Style(bg=surface_bg)
            if self._md is None:
                self._md = MarkdownView(self.message, style=md_style, on_link=self.on_link)
            elif self._md.style != md_style:
                self._md.style = md_style
                self._md.set_source(self.message)
            md_w, md_h = max(1.0, wu - 4.0), max(1.0, by - msg_y0)
            self._md_rect = (2.0, msg_y0, 2.0 + md_w, msg_y0 + md_h)
            ctx.draw_child(self._md, 2, msg_y0, md_w, md_h)
        else:
            for i, line in enumerate(self._lines()):
                # Draw the whole line and let draw_text clip it: it truncates
                # per-font (columns for monospace, pixel clip rect for the
                # proportional GUI font). Slicing by ``ctx.width`` characters here
                # would instead chop proportional text — the box is sized in base
                # units, but a proportional glyph is narrower than a base unit, so
                # a line has more characters than the box has units and the tail
                # gets cut even though it fits.
                ctx.draw_text(2, msg_y0 + i, line, msg_style)

        self._button_x = []
        for i, (widget, w) in enumerate(zip(self._widgets, widths)):
            ctx.draw_child(widget, bx, by, w, bh, hints={"focused": i == self.focused})
            self._button_x.append((bx, bx + w, by, by + bh))
            bx += w + _BUTTON_GAP

    def press(self, button: str) -> bool:
        """Answer the box with ``button`` (one of its labels) as a click on it
        would: close it and report the label. For a second place that offers
        the same choice - a touch panel's buttons, a remote control. False
        when the box has no such button."""
        if button not in self.buttons:
            return False
        self._close(self.buttons.index(button))
        return True

    # --- events --------------------------------------------------------------

    def _close(self, index: int) -> None:
        # Remove this box's own layer, not whatever is topmost: another layer
        # may have been pushed above it since (and a second activation must not
        # pop an unrelated layer).
        if self._panel is not None:
            self._panel.remove_layer(self)
        if self.on_result is not None and 0 <= index < len(self.buttons):
            self.on_result(self.buttons[index])

    def handle_event(self, event: Event) -> bool:
        # A message too tall for the box scrolls: the wheel over it, and the
        # keys a viewer scrolls with (the arrows stay with the buttons).
        if self._md is not None:
            if event.type is EventType.MOUSE_SCROLL and self._md_rect is not None \
                    and event.x is not None and event.y is not None:
                x0, y0, x1, y1 = self._md_rect
                if x0 <= event.x < x1 and y0 <= event.y < y1:
                    self._md.handle_event(event.translated(-x0, -y0))
                return True
            if event.type is EventType.KEY and event.key in ("pageup", "pagedown",
                                                             "home", "end"):
                self._md.handle_event(event)
                return True
        if event.type is EventType.KEY:
            n = len(self._widgets)
            if event.key in ("left", "up"):
                # From no focus, the end the key points to.
                self.focused = 0 if self.focused is None else (self.focused - 1) % n
            elif event.key in ("right", "down", "tab"):
                self.focused = n - 1 if self.focused is None else (self.focused + 1) % n
            elif event.means("escape"):
                if self.dismissable:
                    self._close(self.cancel)
            elif self.focused is not None:
                # enter / space activate the focused button — delegated so the
                # same on_click path a mouse takes fires (one activation seam).
                self._widgets[self.focused].handle_event(event)
            return True
        if event.type is EventType.MOUSE_CLICK and event.x is not None:
            ey = event.y or 0
            for i, (x0, x1, y0, y1) in enumerate(self._button_x):
                if x0 <= event.x < x1 and y0 <= ey < y1:
                    self._widgets[i].handle_event(event)
                    return True
            # A click on a markdown message is forwarded to the MarkdownView,
            # which hit-tests its own link spans — so a link in the message
            # opens; anywhere else on the message it is a no-op.
            if self._md is not None and self._md_rect is not None:
                x0, y0, x1, y1 = self._md_rect
                if x0 <= event.x < x1 and y0 <= ey < y1:
                    self._md.handle_event(event.translated(-x0, -y0))
                    return True
            # A click outside a message (one button: nothing to decide) puts it
            # away, as a click outside a picker does; a question stays up -
            # its answer has consequences, and a stray tap is not one.
            if self._closes_on_outside_click() and self._box is not None:
                bw, bh = self._box
                if not (0 <= event.x < bw and 0 <= ey < bh):
                    self._close(self.cancel)
        return True  # modal: swallow everything else

    def _closes_on_outside_click(self) -> bool:
        return self.dismissable and len(self.buttons) == 1


def _room(panel: Any) -> tuple[float, float]:
    """The extent a box may take: the Panel's own window's, whichever
    window's event handler opens it (``Panel.size_units``)."""
    size = getattr(panel, "size_units", None)
    return size if size is not None else panel.backend.size_units


def show_message_box(
    panel: Any,
    message: str,
    title: str = "",
    buttons: Sequence[str] = ("OK",),
    icon: str = "info",
    default: int | None = 0,
    cancel: int | None = None,
    on_result: Callable[[str], None] | None = None,
    z: int = 70,
    dim_below: bool = False,
    markdown: bool = False,
    dismissable: bool = True,
    on_link: Callable[[str], bool] | None = None,
) -> MessageBox:
    """Push a modal MessageBox layer over ``panel`` and return it.

    The box is sized to its title, message, and buttons; GUI renders a drop
    shadow over the page, TUI falls back to draw order. By default the page is
    not dimmed (drop shadow only); pass ``dim_below=True`` to dim it. The chosen
    button label is reported through ``on_result``.

    Pass ``markdown=True`` to render the message as Markdown (via a MarkdownView)
    so a caller can style parts of it — an inline ``code`` span for a filename or
    path, ``**bold**``, ``*italic*``, ``[links](url)``. A link (or bare URL) is
    clickable: the box routes message clicks to the view, which opens the URL
    through the Panel (``os_open`` backends launch the browser; TUI copies it).
    Separate visual lines with a blank line (a paragraph break) or end a line
    with a backslash (a hard break), since consecutive non-blank lines otherwise
    fold into one wrapped paragraph.

    Pass ``on_link`` to give a markdown message's links a meaning of the
    caller's own - an in-app page behind ``[Licenses](app:licenses)``: it sees
    every href first and returns True when it handled it, False to have the
    link opened through the Panel as usual (``MarkdownView``'s ``on_link``). The
    box stays up either way; call ``press`` from the callback to close it.

    Pass ``dismissable=False`` for a question that must be answered: escape
    then does nothing, and only a button closes the box.

    Pass ``default=None`` for a question that can come up on its own, over what
    the user is typing: no button starts focused, and enter and space do nothing
    until one is. Left focuses the leftmost button and right (or tab) the
    rightmost; from there the keys work as usual. Escape and clicks are not
    affected."""
    box = MessageBox(
        message, title=title, buttons=buttons, icon=icon,
        default=default, cancel=cancel, on_result=on_result, markdown=markdown,
        dismissable=dismissable, on_link=on_link,
    )
    # Size the box to the text as it will actually render: measure through the
    # backend with the proportional UI font (the GUI default) — the title bold,
    # since it draws bold — so a proportional message is not boxed at the wider
    # monospace column count. A whole-unit backend returns column counts, so the
    # terminal box is unchanged.
    mt = panel.backend.measure_text
    prop = Style(font=Font())
    prop_bold = Style(font=Font(), attr=TextAttribute.BOLD)
    if markdown:
        # Parse once; measure each semantic line's *unwrapped* width — a `code`
        # run in the monospace face it draws in, so a code chip is not under-boxed
        # against the narrower proportional font. Spans are reused below to count
        # wrapped rows at the final width.
        from .markdown_view import _CODE_PAD, DEFAULT_CODE_FONT, DEFAULT_TEXT_FONT, parse_markdown

        sems = parse_markdown(message)

        def _sem_spans(sem: Any) -> list:
            return [
                (text, Style(font=DEFAULT_CODE_FONT if "code" in roles else DEFAULT_TEXT_FONT), None)
                for text, roles, _ in sem.runs
            ]

        def _sem_prefix_w(sem: Any) -> float:
            return mt(sem.prefix, prop) if sem.prefix else 0.0

        def _sem_w(sem: Any) -> float:
            if sem.block == "code":
                # One run per source line, drawn in the code face inside the
                # block's side padding: the widest line, not their sum.
                code = Style(font=DEFAULT_CODE_FONT)
                return max((mt(t, code) for t, _, _ in sem.runs), default=0.0) + 2 * _CODE_PAD
            # The widest hard-break segment, not the whole flow's sum: a literal
            # "\n" run (a trailing-backslash / two-trailing-space break) starts a
            # fresh row, so a hard-broken paragraph sizes to its longest line —
            # summing would box it at all its lines laid end to end.
            widths = [0.0]
            for t, st, _ in _sem_spans(sem):
                first, *rest = t.split("\n")
                widths[-1] += mt(first, st)
                widths.extend(mt(part, st) for part in rest)
            return _sem_prefix_w(sem) + max(widths)

        msg_w = max((_sem_w(s) for s in sems), default=0.0)
    else:
        lines = _split_lines(message)
        msg_w = max((mt(line, prop) for line in lines), default=0.0)
        n_rows = len(lines)
    # Reserve the buttons' own measured widths (the same intrinsic sizing the
    # layout uses for a content button), so the box is exactly wide enough for
    # the row it draws.
    caps = panel.backend.capabilities
    lc = panel.layout_context()
    btn_widths, btn_h = box._row_metrics(lc)
    label_w = sum(btn_widths) + _BUTTON_GAP * (len(btn_widths) - 1)
    content_w = max(
        mt(title, prop_bold) + 5,
        msg_w + 4,
        label_w + 4,
    )
    w = max(28, min(math.ceil(content_w) + 4, _room(panel)[0]))
    if not markdown:
        # The width draw() writes in (from x=2 to the frame): a line wider
        # than that wraps instead of running under the frame.
        avail = max(1.0, float(w) - 4.0)
        box._rows = [row for line in lines
                     for row in wrap_text(line, avail, lambda t: mt(t, prop))]
        n_rows = len(box._rows)
    if markdown:
        # The height the MarkdownView lays the message out to at the final
        # content width (w - 4, matching draw()'s region) - its own layout, so
        # a wrapped path, a code block's padding and taller code lines all
        # count, and the box is not cut short.
        avail = max(1.0, float(w) - 4.0)
        n_rows = max(1.0, MarkdownView(message).measure(lc, "y", avail).preferred)
    # Header + message + button row + borders. On a grid these are whole rows
    # (message top-anchored, buttons bottom-anchored, slack between them). On a
    # vector backend the box is sized to the measured rhythm draw() lays out so
    # the three gaps come out equal: title bar, gap, message, gap, buttons, gap —
    # i.e. h = title_bar + n_rows + button_h + 3·gap (plus a hair for the frame).
    if caps.supports("vector_shapes"):
        # draw() reserves the title bar with or without a title.
        title_bar = _gui_title_bar_h(panel.backend.measure_line_height(prop_bold))
        h = title_bar + n_rows + btn_h + 3.0 * _GUI_GAP
    else:
        h = n_rows + 7
    # Never taller than the screen: a long message scrolls inside the box
    # (wheel, PageUp/PageDown) instead of running off it.
    h = min(h, _room(panel)[1] - 2.0)
    box._panel = panel
    panel.push_layer(
        box, z=z, hints={"shadow": True, "dim_below": dim_below, "w": float(w), "h": float(h)}
    )
    panel.animate(box, hints={"transition": "fade", "duration_ms": 150})
    return box

