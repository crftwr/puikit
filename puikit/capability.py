"""Capability profiles for PuiKit backends.

Backends declare what they can do via a CapabilityProfile. The Panel layer
interprets the profile and resolves fallbacks; apps and widgets never look
at capabilities directly.
"""

from __future__ import annotations


class CapabilityProfile(dict):
    """A capability table. Unknown capabilities are reported as unsupported."""

    def __missing__(self, key: str) -> bool:
        return False

    def supports(self, name: str) -> bool:
        return bool(self.get(name, False))


PROFILE_TUI = CapabilityProfile(
    pixel_layout=False,
    hairline=False,  # sub-unit divider lines (zero base unit cost)
    vector_shapes=False,     # rounded rects / ellipses / vector marks (a modern,
                             # non-character look for controls); grid backends fall
                             # back to box-drawing + ASCII marks in the Panel layer
    fonts=False,             # real faces, sizes, weights, slants
    proportional_text=False,  # variable-advance text (no character grid)
    layering=False,
    transparency=False,
    shadow=False,
    animation=False,         # COMPOSITED transitions (fade/scale): real alpha and
                             # sub-unit transforms a terminal cannot paint, so these
                             # stay immediate on TUI. GEOMETRY transitions (slide,
                             # size-grow) are NOT gated here — the Panel expresses
                             # them by interpolating the widget's rect (see
                             # animation_ticks), so they animate on TUI too.
    animation_ticks=True,    # timed re-render ticks: a terminal cannot composite a
                             # transition, but its event loop can wake on a timer, so
                             # the Panel re-renders each frame to drive both
                             # self-driven motion (a busy spinner, a blinking caret)
                             # AND geometry transitions (a drawer sliding in, a panel
                             # growing) at whole-base-unit granularity. Distinct from
                             # "animation" so the Panel routes only composited
                             # transitions to the backend while running geometry ones
                             # (and ticks) itself.
    drag_and_drop=False,     # drop-IN: accept files/text dropped onto the app
    os_drag_drop=False,      # drag-OUT: be an OS drag *source* (e.g. drag a file
                             # to Finder). Needs a native window/view, so a
                             # terminal app can never be one; the Panel falls
                             # back to copying paths to the clipboard.
    os_open=False,           # no OS shell to open a URL; Panel copies it instead
    os_share=False,          # share_files: hand files to the OS share sheet
                             # (NSSharingServicePicker, Windows Share, an
                             # Android ACTION_SEND chooser). Needs a native
                             # window to anchor the sheet, so no terminal
                             # backend has it; there is no fallback.
    ime=False,
    clipboard_rich=False,
    clipboard_files=False,   # files on the OS clipboard (Finder / Explorer copy &
                             # paste). Without it the app keeps its own; the
                             # Panel's file-clipboard calls are harmless no-ops.
    native_file_dialog=False,
    system_tray=False,
    system_notifications=False,  # post_notification: Notification Center / toast
    native_menus=False,      # OS menu bar / context menus (NSMenu, HMENU, ...);
                             # the Panel falls back to a widget-rendered menu
    hover=False,
    pointer_shape=False,     # request a NAMED pointer shape (CSS/X cursor name)
                             # under the pointer. A terminal app does not own its
                             # window's mouse cursor; at most it can ASK the
                             # emulator via OSC 22, which is emulator-gated and
                             # unprobeable, so this stays off by default. Never a
                             # custom-drawn cursor. The Panel issues one intent
                             # (a region's "cursor" hint) and no-ops where absent.
    media_keys=False,
    icons=False,
    images=False,
    colored_underlines=False,  # an underline whose rule takes a color of its own
                               # (Style.underline_color), independent of the text.
                               # Off for the class: curses cannot color a rule at
                               # all, and a terminal is only sent SGR 58 when it
                               # is recognized as parsing sub-parameters, so
                               # VTBackend flips this on per instance
                               # (vt_backend._supports_underline_color). Widgets
                               # read it the way they read `images` — not to draw
                               # the underline, which degrades on its own, but
                               # where the FALLBACK should be something better
                               # than a colorless rule.
    post_effects=False,      # full-screen composited effect (CRT/phosphor look).
                             # Needs real pixels to filter the rendered frame; a
                             # character grid has none, so it stays off and
                             # set_post_effect no-ops.
    ctrl_letter_keys=False,  # every Ctrl+letter arrives as that letter with Ctrl.
                             # Off on a terminal, where Ctrl+I/J/M/H send the bytes
                             # of Tab, Enter and Backspace and arrive as those keys
                             # (keyboard contract §4a) — so an app can say a
                             # binding on one of them will never fire here.
)

PROFILE_GUI_WEB = CapabilityProfile(
    pixel_layout=True,
    hairline=True,
    vector_shapes=True,
    fonts=True,
    proportional_text=True,
    layering=True,
    transparency=True,
    shadow=True,
    animation=True,
    drag_and_drop=True,    # drop-IN, browser-limited
    os_drag_drop=False,    # drag-OUT: no OS file-drag source from the browser
    os_open=True,          # open a clicked URL/file in the OS handler
    ime=True,
    clipboard_rich=False,  # security-limited
    native_file_dialog=False,
    system_tray=False,
    native_menus=False,    # no OS-level app menu bar in the browser
    hover=True,
    pointer_shape=True,    # native cursor: CSS `cursor` / NSCursor / SetCursor
    media_keys=False,
    icons=True,
    images=True,
    post_effects=False,    # off until a backend implements the composite pass;
                           # each GUI backend flips it True in its own PROFILE as
                           # the feature lands (macOS: Core Image content filters).
    ctrl_letter_keys=True,  # the letter key is seen, not its control code
)

PROFILE_GUI_DESKTOP = CapabilityProfile(
    {
        **PROFILE_GUI_WEB,
        "clipboard_rich": True,
        "clipboard_files": True,
        "native_file_dialog": True,
        "system_tray": True,
        "system_notifications": True,
        "native_menus": True,
        "os_drag_drop": True,  # native NSDraggingSource: drag files to other apps
        "colored_underlines": True,  # NSUnderlineColorAttributeName / its own brush
        "gpu_acceleration": True,
        "media_keys": True,
        # WindowStyle requests (frameless / topmost / no-activate /
        # overlay_input / tool) are honored at window creation, each as far as
        # the platform can. Backends without this accept the parameter and
        # ignore it; so does any single request the platform has no answer for
        # (overlay_input on Windows, tool on macOS) - unknown requests degrade,
        # they do not raise, so an app never branches on the backend.
        # Rectangles drawn on the screen over other applications, for
        # marking something rather than being used - see ScreenMarker. The
        # backend chooses how; the request is the intent.
        "screen_markers": True,
        "window_styles": True,
        # create_window(): real secondary OS windows. Declared for the
        # GUI-Desktop class; each backend flips it on as its implementation
        # lands (macOS first; Windows overrides False until its per-hwnd
        # render-target work is done).
        "multi_window": True,
        # A native run loop on a dedicated UI thread can accept work scheduled
        # from worker threads, so apps can be fully event-driven (no idle poll).
        "main_thread_dispatch": True,
    }
)

PROFILE_MOBILE = CapabilityProfile(
    {
        **PROFILE_GUI_WEB,
        "system_tray": False,
        "system_notifications": False,
        "media_keys": False,
        "native_file_dialog": False,
        "touch": True,
        "virtual_keyboard": True,
        "gpu_acceleration": True,
    }
)

PROFILE_GAME = CapabilityProfile(
    pixel_layout=True,
    hairline=True,
    vector_shapes=True,
    fonts=True,
    proportional_text=True,
    layering=True,
    transparency=True,
    shadow=False,          # app-rendered if needed
    animation=True,
    drag_and_drop=False,
    ime=False,
    clipboard_rich=False,
    native_file_dialog=False,
    system_tray=False,
    hover=True,
    pointer_shape=True,
    media_keys=False,
    touch=True,            # platform-dependent
    gamepad=True,
    gpu_acceleration=True,
    icons=True,
    images=True,
)
