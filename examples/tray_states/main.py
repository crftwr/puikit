"""The tray icon's states, one after another: to see them on a real desktop.

Run from the repository root:

    python examples/tray_states/main.py [--image path/to/TrayTemplate.ico]

Every few seconds the icon goes to the next of: nothing, busy (a stroke going
along a bar under the image), a badge that pulses (orange, then blue), and
busy with a pulsing badge. The window says which is shown. An image named
``…Template.ico`` (``.png`` on macOS) is a shape drawn in the taskbar's or
the menu bar's ink. q or Esc quits.
"""

import argparse

from puikit import EventType, Panel
from puikit.backends import create_backend
from puikit.widgets import Label

ORANGE, BLUE = (255, 149, 0), (0, 122, 204)
STATES = [
    ("Nothing", None, False),
    ("Busy", None, True),
    ("Needs you: orange, pulsing", ORANGE, False),
    ("Unread: blue, pulsing", BLUE, False),
    ("Needs you and busy", ORANGE, True),
]


def main() -> None:
    parser = argparse.ArgumentParser(description="PuiKit tray states")
    parser.add_argument("--image", default=None, help="the tray image (.ico on Windows)")
    parser.add_argument("--every", type=float, default=5.0, help="seconds per state")
    args = parser.parse_args()

    backend = create_backend("gui")
    with backend:
        panel = Panel(backend)
        shown = Label("")
        panel.add(Label("Tray states: watch the icon. q to quit."), x=2, y=1, w=50, h=1)
        panel.add(shown, x=2, y=3, w=50, h=1)
        at = [0]

        def show() -> None:
            name, badge, busy = STATES[at[0] % len(STATES)]
            shown.text = f"Now: {name}"
            backend.set_tray(title="Tray states", tooltip=name, image=args.image, badge=badge)
            backend.set_tray_busy(busy)
            backend.set_tray_blinking(badge is not None)
            panel.render()
            at[0] += 1
            backend.call_later(args.every, show)

        show()

        def on_event(event) -> None:
            if event.type is EventType.KEY and event.key in ("q", "escape"):
                backend.set_tray()
                backend.quit()
                return
            panel.dispatch_event(event)
            panel.render()

        backend.run_event_loop(on_event)


if __name__ == "__main__":
    main()
