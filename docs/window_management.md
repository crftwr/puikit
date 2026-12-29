# Window management: `WindowStyle`, activation policy, `call_later`

Three additive extensions for apps whose windows are not one classic
resizable document window — the first customer is Keyhac 2 (a menu-bar-only
keyboard tool whose UI is a console window, a chooser popup, and a balloon
tooltip). All three follow the additive recipe: every default reproduces the
pre-extension behavior exactly.

## `WindowStyle` (capability `window_styles`)

```python
from puikit import WindowStyle
from puikit.backends import create_backend

backend = create_backend(
    "gui", width=40, height=8, title="Balloon",
    style=WindowStyle(frameless=True, topmost=True, activates=False,
                      resizable=False, tool=True),
)
```

| Field | Default | macOS | Windows |
|---|---|---|---|
| `frameless` | `False` | borderless `NSWindow` (no title bar; cannot become key) | `WS_POPUP` |
| `topmost` | `False` | `NSFloatingWindowLevel`; `False`: `NSNormalWindowLevel`, also for the `NSPanel` of `overlay_input`, which AppKit makes floating | `WS_EX_TOPMOST` |
| `activates` | `True` | `False`: `orderFrontRegardless()` — shown without key status or app activation | `False`: `WS_EX_NOACTIVATE` + `SW_SHOWNA` |
| `resizable` | `True` | drops `NSWindowStyleMaskResizable` | drops `WS_THICKFRAME \| WS_MAXIMIZEBOX` |
| `tool` | `False` | no-op today | `WS_EX_TOOLWINDOW` (out of taskbar / Alt-Tab) |
| `overlay_input` | `"none"` | with `activates=False`: `"mouse"` / `"keyboard"` build an `NSPanel` + `NSWindowStyleMaskNonactivatingPanel \| Titled \| UtilityWindow`; `"mouse"` adds `becomesKeyOnlyIfNeeded` | no equivalent; ignored |
| `takes_first_click` | `False` | `True`: `acceptsFirstMouse:` — the click that activates the app is also delivered as a press | already the behavior (`WM_MOUSEACTIVATE` → `MA_ACTIVATE`); ignored |

- `style=None` (the default) ≡ `WindowStyle()` ≡ the classic window.
- Backends without the `window_styles` capability (curses, web, memory)
  accept the parameter and ignore it; `MemoryBackend` records it
  (`backend.window_style`) for tests.
- `activates=False` **on its own** is for display-only overlays (a balloon, a
  toast): no keyboard focus, and on macOS a *click* still activates the
  application even though a borderless window cannot become key.
- `overlay_input` opens the axis `activates=False` leaves closed: **what input
  reaches the window while its application is not active.** One field rather
  than a flag per mechanism, because the values are a ladder and no
  combination of them would be meaningful.

  | value | reaches the window | the target window |
  |---|---|---|
  | `"none"` (default) | nothing | untouched |
  | `"mouse"` | clicks | keeps its focus, caret and selection |
  | `"keyboard"` | clicks and keys | loses key status |

  `"keyboard"` is the **command palette** shape — Spotlight and the launcher
  apps. Because the window becomes key, `NSTextInputClient` serves it, so an
  input method composes in it, which no other value can offer. `"mouse"` is
  the shape for a picker driven from *elsewhere* — a global hotkey, an input
  hook — which must not disturb what it is acting on.

  macOS-only in effect. Windows couples keyboard focus to activation and
  `WS_EX_NOACTIVATE` refuses focus by design, so both values degrade there to
  plain `activates=False`; a Windows app that needs to be typed into has to
  activate. An unrecognized value degrades the same way.

  A `"mouse"` window stays out of the keyboard when it is clicked, too: the
  view says it does not need the panel to become key, which a view that takes
  text input otherwise does. That holds below the title bar the panel mask
  forces: while the user may drag the window (`movable=True`, the default),
  a click in that band, about 24 points along the top edge, still makes the
  panel key and goes to the drag instead of the view. A `"mouse"` window
  that has to keep the keyboard where it is everywhere needs
  `movable=False`.

  The mask needs a *titled* panel (a borderless panel cannot become key
  either), so the window carries a title bar — add `frameless=True` to hide it
  (full-size content view + transparent titlebar + hidden title), which also
  puts the content rect back to the frame rect so it measures like any other
  frameless window. `hidesOnDeactivate` is turned off, or a utility panel would
  hide itself whenever the owning application is not active, which for this
  window is always.
- `takes_first_click` decides who gets the click that brings the application
  forward. macOS spends it on activation alone, which protects a window whose
  controls should not be pressed by a glance at it — and breaks any gesture
  that cannot be split in two. A drag begins on a press, so a press that never
  arrives begins nothing: dragging a row out of a background window does
  nothing at all until the window has been clicked forward first (xefm#431).
  A file list, a canvas, a shelf to drag items off — anything Finder-like —
  asks for `True`. macOS-only in effect: Windows delivers that click either
  way. A window with `activates=False` takes it regardless of the field, since
  it has no activation to spend it on.
- The **pointer shape is per window**. Each window's `Panel` pushes a shape
  once per frame from its own hover state, so one shared slot let two open
  windows overwrite each other every frame — a popup's I-beam against a
  background window's arrow, seen as a flickering pointer. A shape is applied
  immediately only for the window the pointer is inside; a background window's
  request is recorded and takes effect when the pointer arrives.
- A window with `activates=False` also tracks the mouse **always** rather than
  only while key — it is never key, and under `NSTrackingActiveInKeyWindow` it
  would get no `mouseMoved` (no hover) and no `cursorUpdate`, leaving the
  pointer shape to be fought over between it and the application underneath.

## Activation policy (macOS agent apps)

```python
MacOSBackend(..., activation_policy="accessory")
```

- `"regular"` (default): Dock icon; opening the window activates the app —
  identical to the old behavior.
- `"accessory"`: an agent app — no Dock icon, and opening a window never
  steals focus from the frontmost app (the window still becomes key when
  clicked). Pair with `LSUIElement` in the app bundle for a menu-bar-only
  app.
- Unrecognized values degrade to `"regular"`. `WindowsBackend` accepts the
  parameter for signature parity and ignores it (no Dock on Windows; taskbar
  presence is `WindowStyle.tool`).

## Multi-window (capability `multi_window`)

**Status: shipped on macOS, Windows and MemoryBackend; Web and TUI planned.**

```python
win = backend.create_window(34, 4, title="Balloon",
                            style=WindowStyle(frameless=True, topmost=True,
                                              activates=False))
panel = Panel(backend, window=win)      # renders into win, receives its events
panel.add(Label("hello"), 0, 0, 20, 1)
panel.render()
win.hide(); win.show(); win.close()     # closing a secondary never quits the app
win.on_close = ...                       # user clicked close
```

- `create_window` is UI-thread-only and requires the backend to be open
  (secondary windows share the main window's base unit and fonts).
- `create_window(..., start_hidden=True)` keeps the window off the screen
  until `show()`. Without it the window is shown before anything is drawn in
  it.
- `win.set_opacity(0.0 to 1.0)` is for fading a whole window in and out
  (`NSWindow.alphaValue`; `WS_EX_LAYERED` with one alpha on Windows; a no-op
  elsewhere). To fade in: make it with `start_hidden=True`, set 0.0,
  `show()`, render, then raise the opacity.
- What only one platform understands goes in `platform_options`, keyed by
  the backend's name (`create_backend`'s, e.g. `"android"`). Each backend
  reads its own entry and ignores the others, so one call serves every
  platform; an unknown option in a backend's own entry is a `ValueError`.
  Today only Android takes one - `{"android": {"display": "main" |
  "secondary"}}`, which screen of a dual-screen device the window goes to
  (left out: the second screen where there is one, else docked along the
  bottom of the main one). A desktop window's monitor is not a platform
  option: it is the window's position, which every backend understands.
- `win.update_platform_options(...)` changes a window's platform options
  after it is open, in the same shape. On Android a new `display` moves the
  window: its surface is opened again where it now goes, the handle (its
  Panel, `on_event`) stays, and a RESIZE follows.
- A bound Panel installs itself as `win.on_event` (dispatch + render) unless
  the app set its own handler first.
- Per-window fidelity today: each secondary window has its own display list,
  input routing and — on Windows — its own IME input context (mode-gated at
  creation, inline preedit routed to its Panel; see
  [`windows_backend.md`](windows_backend.md) §6). Backgrounds and post effects
  remain main-window features for now.
- On Windows each secondary window is a real `HWND` with its own DXGI swap
  chain, but they all share the backend's one D3D11 device, Direct2D device
  context, fonts and base unit — rendering retargets that context at the
  window's swap-chain bitmap. A device-loss recreate rebuilds every window's
  surface.
- `MemoryBackend` windows record everything (`win.snapshot()`,
  `win.style_at()`), so multi-window UIs are testable headlessly.
- `WindowHandle.is_active()` says whether the window is taking keyboard input
  now: shown, and the key window of the active app (macOS; a panel that takes
  keys without activating the app counts while it is key) or the foreground
  window (Windows). A text caret blinks only in the active window, the main
  one included (`backend.main_window.is_active()`). Elsewhere it is drawn
  steady, so a field left focused in a hidden or covered window costs no
  redraws. A window that never takes keyboard focus (`activates=False`, with
  an `overlay_input` other than `"keyboard"` on macOS) counts as active while
  it is shown, since whatever keys it gets, the app routes to it itself: a
  picker driven by a global hook blinks its caret while it is up. The base returns True; a `MemoryBackend` window answers its
  `visible` and `active` attributes.
- Geometry is one rectangle read and written in the same portable top-left
  coordinates: `frame_px()` reads it, `move_to_px(x, y)` sets the corner,
  `resize_to_px(w, h)` sets the size holding that corner still (AppKit
  measures from the bottom-left, so a window sized without this walks its top
  edge up the screen), and `set_frame_px(x, y, w, h)` sets both at once —
  which is what a resize from the *top* or *left* edge needs, since those
  hold the far side still and would otherwise pass through a frame with the
  new origin and the old size, visibly twitching the edge the user is holding. `size_units` stays the *drawable* size — the same
  rectangle for a frameless window, smaller by the chrome for a framed one.
  `WindowStyle.resizable` governs the user's grip on the frame, not these: a
  frameless window has no frame to drag, which is exactly the window that
  draws its own grip and resizes itself.
- A window that draws its own chrome should also ask for `movable=False`.
  On macOS `frameless` hides a title bar it cannot remove — the mask that
  makes a window non-activating is defined only for a titled panel — and
  AppKit goes on dragging the window by that invisible bar. An app with its
  own drag handle then runs two gestures at once, and an app resizing from
  its top edge watches the window slide out from under the edge it is
  dragging. Programmatic moves are unaffected.
- Two more facts that window needs, because it is drawing what the window
  manager would have drawn:
  - `WindowHandle.corner_radius_px` — what the platform clips the window's
    corners to (15 pt on macOS for anything with a frame under it, 0 for a
    genuinely borderless window; 8 px on Windows 11's default rounding, 0
    before it). A border drawn square at the window's extent loses exactly
    its four corners to that clip, with nothing in the drawing API to say why.
  - A `MOUSE_MOVE` when the pointer **enters** the window, not only when it
    leaves. Crossing a window's edge and stopping there produces an entry and
    no move — every move event in that gesture was outside the window — so an
    app shaping the pointer per region had nothing to shape it from until the
    hand moved again, and an edge approached from outside said nothing.
    (Windows already sends `WM_MOUSEMOVE` on entry.)
  - `Backend.pointer_position_px()` — where the pointer is *now*, asked of
    the OS. A mouse event's position is measured against a window and frozen
    when the event was posted, so an app that moves that window mid-gesture
    cannot recover a screen position from it: adding the current origin to a
    location taken against the previous one overstates the travel by exactly
    the move, and the correction feeds the next frame. Everything that does
    not move its own window should keep reading the event.

**Decided fidelity mapping** (2026-07): secondary windows are **real windows
on every backend that has them** — native OS windows on GUI-Desktop, real
browser windows on Web — and degrade to **layers only on TUI**, where the
emulator owns the single terminal surface and no other kind of window can
exist.

| Intent | GUI-Desktop | Web | TUI |
|---|---|---|---|
| `create_window(...)` | a real OS window (`NSWindow` / `HWND`) | a real browser window (`window.open` companion page, same server session, own canvas + socket) | a framed, z-ordered layer on the one terminal surface |
| `topmost` | window level / `WS_EX_TOPMOST` | best-effort (`window.focus` on show; browsers do not expose true always-on-top) | a higher layer `z` |
| `frameless` | borderless window | browser-chrome-limited (popup features) | no frame box around the layer |
| `activates=False` | no focus stealing | open without `focus()` | non-interactive layer; keys keep flowing below |
| `movable=False` | the user cannot drag it (the app still can) | — | — |
| `takes_first_click` | the activating click also presses | n/a (a page has no activation click to spend) | n/a |
| `overlay_input` | clicks, or keys, without app activation | — | — (macOS-only in effect) |
| position/size | screen coordinates | `window.open` features (best-effort; browser-gated) | a rect on the terminal surface |
| z-order between windows | OS compositor | browser window manager | layer `z`; topmost *interactive* layer is modal |
| screen geometry | `screen_frames()` | `window.screen` (per browser window) | the terminal size — one "screen" |

The app keeps issuing one intent — "give me a small topmost surface next to
X" — and the backend realizes it at its own fidelity, the same fallback
philosophy as menus (native `NSMenu`/`HMENU` vs. the widget-rendered menu):
widget and app code never branches.

Consequences of the mapping:

- Web fidelity is browser-gated and honest about it: popup blockers can
  require the open to happen inside a user gesture, and `topmost`/geometry
  are best-effort. Where a popup cannot open, the backend degrades that
  window to a layer in the main canvas rather than failing the app.
- A TUI "window" cannot escape the terminal: a balloon that would float over
  *another app's* window on GUI can only float over PuiKit's own surface —
  a documented fidelity limit (like `os_drag_drop` falling back to the
  clipboard), not something to emulate around.
- Modality stays consistent everywhere: the topmost interactive surface owns
  input, so a chooser popup behaves identically whether it is an OS window,
  a browser window, or a layer.

### The main window as a handle: `Backend.main_window`

`backend.main_window` is the window the backend opened itself, as a
`WindowHandle` (a `MainWindowHandle`), so an app treats it like the ones
`create_window` returns:

| | |
|---|---|
| `show()` / `hide()` | hide it without closing it (the programmatic counterpart of the close button under `main_window_close="hide"`) and show it again |
| `is_visible()` | shown on screen; True where the backend cannot hide it |
| `is_active()` | shown and taking keyboard input now (not merely visible); the same as `is_visible()` without window activation |
| `update_platform_options(...)` | the backend's own options for it, in `create_window`'s shape - Android: `{"android": {"screen": id}}` moves the activity to one of `device_screens()` |
| `size_units` | the backend's |
| `close()` | nothing: the main window closes with the app (`quit()`); `closed` is always False |

Its events still go to the handler `run_event_loop` was given; `on_event` /
`on_close` are not used. `set_title`, `frame_px` and the other geometry calls
are the base's (nothing, None) until a backend gives its main window them.

**Deprecated** (removed in PuiKit 2.0, warning since 1.39): the main-window
methods on `Backend` itself.

| Deprecated | Use |
|---|---|
| `backend.show_main_window()` | `backend.main_window.show()` |
| `backend.hide_main_window()` | `backend.main_window.hide()` |
| `backend.is_main_window_visible()` | `backend.main_window.is_visible()` |
| `backend.is_main_window_active()` | `backend.main_window.is_active()` |

A backend subclass that overrides the old names keeps working through the
handle until then; PuiKit's own backends implement `_show_main_window` and the
other hooks the handle calls.

### A device's screens: `Backend.device_screens()`

Every screen the device has, used or not, the main window's first, as
`DeviceScreen(id, size, inches, position, main)`. Empty where the backend
cannot say (the desktop backends, whose monitors `screen_frames()` reports).
On Android the ids are `"default"` (display 0) and `"other"`, and `position`
("top" / "bottom") comes from the backend's table of known models, keyed by
Build.MANUFACTURER and Build.MODEL, as a terminal emulator is told by its
TERM_PROGRAM: Android itself never says which screen is on top. An app picks
where its windows go from this list - the main window with
`main_window.update_platform_options`, a secondary one with its `display`
option.

## `Backend.call_later(delay_seconds, callback) -> cancel`

One-shot timer on the UI thread; returns a zero-argument cancel function
(calling it after firing is a no-op).

- Base implementation rides `request_animation_ticks`, so any backend with
  `animation_ticks` gets a working timer at tick granularity — no capability
  flag needed.
- `MacOSBackend`: real one-shot `NSTimer`. `WindowsBackend`: `WM_TIMER` with
  its own id range (never collides with the animation timer). Both avoid
  dragging the 60 fps tick alive during the wait.
- `MemoryBackend`: records into `backend.later_timers`; tests fire pending
  timers deterministically with `backend.fire_timers()`.
- **UI-thread-only, and enforced.** Once the backend is open, calling
  `call_later` (or the returned cancel) from another thread raises
  `RuntimeError` — identically on every backend. Without the guard the
  failure diverged per platform: an `NSTimer` scheduled from a worker thread
  attaches to that thread's non-running run loop and *silently never fires*,
  while the same mistake happened to work on Windows and the tick-fallback
  backends. From a worker thread, hand the schedule over:
  `panel.call_on_main_thread(lambda: panel.call_later(1.0, fn))`. (The guard
  arms in `open()`; before it, headless construction stays unrestricted.)


## Driving the loop yourself: `Backend.run_event_loop_iteration(handler, timeout_ms=0) -> bool`

`run_event_loop` blocks until quit. An app that needs its own loop on the UI
thread, most often an `asyncio` loop beside the UI, pumps
`run_event_loop_iteration` instead. This is a supported way to build an app,
not only a test tool, and it is the one design that keeps a single code path
across every backend: `call_on_main_thread` (a UI thread plus a worker thread)
exists only where the backend has the `main_thread_dispatch` capability.

```python
import asyncio

async def main(backend, panel):
    def on_event(event):
        panel.dispatch_event(event)
        panel.render()

    while backend.run_event_loop_iteration(on_event, 50):
        await asyncio.sleep(0)      # let the other tasks run

with backend:
    panel = Panel(backend)
    ...
    asyncio.run(main(backend, panel))
```

What a caller can depend on, on every backend:

- **The return value means "the loop is still alive".** `False` once `quit()`
  was requested (by the app, or by the platform: the main window closed, the
  application menu's Quit); the caller should stop pumping. `True` otherwise,
  whether or not an event arrived.
- **Events go to `handler` on the calling thread**, as under
  `run_event_loop`. How many one call delivers is the backend's business:
  usually one (a coalesced burst of wheel or drag reports counts as one), and
  the web backend hands over everything already queued. Write the handler so
  it does not care, as `run_event_loop`'s already must.
- **`timeout_ms` bounds the wait.** With nothing pending the call waits up to
  `timeout_ms` for input, and returns early when an event arrives. `0` never
  waits. The backend may wake sooner than asked for its own work: a
  `call_later` timer that falls due, or an animation tick.
- **Timers and animation run inside the pump.** `call_later` callbacks and
  `request_animation_ticks` callbacks fire during these calls, so an app that
  pumps steadily gets them as it would under `run_event_loop`. An app that
  stops pumping stops them too.
- **Call it from the UI thread**, the thread that opened the backend.

Choosing `timeout_ms`: it is how long the loop may sit in its input read while
other `asyncio` tasks wait. 10-50 ms keeps a keypress feeling instant and
costs nothing visible beside work that runs every few seconds; the terminal
backends' own `run_event_loop` uses 50. A smaller value only spends CPU
waking. If the other tasks need finer timing than that, give them a shorter
`timeout_ms` rather than `0` in a busy loop.

Per backend, for the curious: the terminal backends read input with the
timeout; macOS asks `NSApp` for the next event until the deadline; Windows
peeks the message queue and, with nothing there, sleeps up to
`min(timeout_ms, 50)` and never past the next animation frame; the web backend
waits on its event queue; `MemoryBackend` never waits.

## Quit requests: `Panel.set_quit_handler(handler, shortcut=None)`

The platform asks an app to quit in places the app never sees as a key: the
macOS application menu's **Quit** (⌘Q) and the Dock's, logout, and the main
window's close button (Alt-F4 on Windows). By default those end the process
at once. An app that has to ask first, or save state on the way out, sets a
handler, and the request goes to it instead. The app calls `backend.quit()`
when it decides to.

- **macOS.**
  - The application menu's Quit item becomes an ordinary puikit item.
    Choosing it calls the handler, and its key equivalent is `shortcut`,
    display-only like every `MenuItem.shortcut`: the keystroke reaches the
    app's key handling, so the app's keymap decides what ⌘Q does. The item
    is never greyed by the modality gate.
  - `terminate:` (the Dock, logout) is caught by an NSApp delegate
    (`applicationShouldTerminate:` returns `NSTerminateCancel`).
  - The close button goes through `windowShouldClose:`.
  - Cancelling `terminate:` at logout makes macOS report that the app
    interrupted it until the app quits.
- **Windows.** The main window's `WM_CLOSE` calls the handler instead of
  destroying the window.
- **Everywhere else** (terminals, the web backend, `MemoryBackend`), the
  handler is only recorded, so the app sets it unconditionally.
- `main_window_close="hide"` is unchanged: a hidden window is not a request
  to quit. `None` restores the default.

## Going to the background: `Panel.set_background_handler(handler)`

Android does not ask an app to quit. Back at the root, Home or another app
stops the activity, and the platform may later kill the process without
another word, so neither the quit handler nor `backend.quit()` ever runs. An
app that saves state on the way out also sets a background handler, and saves
there:

```python
panel.set_quit_handler(on_quit)             # desktop: asked before quitting
panel.set_background_handler(save_state)    # Android: may be killed after this
```

- **Android.** Called on the UI thread each time the activity stops. The
  process keeps running and may come back to the foreground, so save, don't
  tear down.
- **Everywhere else**, the handler is only recorded: those platforms ask
  before ending the app. A handler that raises is logged, not propagated.
  `None` clears it.

## Light and dark: `set_appearance` / `effective_appearance`

**Status: shipped on macOS and Windows; a no-op elsewhere.**

`Panel.theme` colors what the Panel draws. The OS draws the rest (title bars, on
macOS the native menus too), and that is what these are for:

```python
backend.set_appearance("light")   # or "dark"; None follows the OS
backend.effective_appearance()    # "light" | "dark" | None if unknown
```

To follow the OS, call `set_appearance(None)`, pick a Theme from
`effective_appearance()`, and poll: no event says the setting changed. On a
change, set the new Theme and call `set_appearance(None)` again, since Windows
does not recolor a title bar by itself. An app that never calls `set_appearance`
gets the OS's own default, as before.

## Screen marks (capability `screen_markers`)

```python
outline = backend.mark_screen(x, y, w, h, style=Style(fg=(255, 90, 90)),
                              line_width=3.0, radius=8.0)
label = backend.mark_screen(x, y, text="A", fill=True,
                            style=Style(fg=(255, 255, 255), bg=(30, 90, 200)))
tip = backend.mark_screen(x, y, text=long_text, max_width=220, fill=True,
                          timeout=3.0, style=Style(bg=(250, 240, 170)))
```

A rectangle drawn **on the screen**, over whatever is already there, for
*marking* something rather than being used — an outline around the control
something is pointing at, a label over each of them, a tooltip beside the
caret. Never interactive: clicks, scrolls and hovers pass through to the
application underneath, which is the point of a mark that points at something
clickable.

**Why an intent and not a window.** The obvious shape is a transparent,
click-through window an app fills with widgets, and it was built that way
first. As a *published* shape it cannot be portable: a see-through window on
Windows is `WS_EX_LAYERED` with per-pixel alpha, and a layered window cannot
present a DXGI swap chain — so it is not a flag one could set on an ordinary
puikit window, it is a different way of putting pixels on the screen.
"Outline this rectangle" has an implementation on both, so the request is the
intent and the mechanism is the backend's — and because the mechanism is
private, Windows is free to use exactly that layered window *here*, where
nothing else draws through it. The cost is generality: a mark is a rectangle,
some text and nothing else. No consumer wanted more, and one that does can be
answered without breaking anyone, which a published window flag could not be.

| | |
|---|---|
| `x`, `y` | top-left, in the coordinates `screen_frames()` reports |
| `w`, `h` | the size, or `None` to fit `text` |
| `text` | `\n` separates lines; a mark with none is an outline or a wash |
| `style` | `fg` strokes and draws text, `bg` fills — as in `draw_round_rect` |
| `radius`, `fill`, `line_width` | the same vocabulary again |
| `max_width` | **opts into wrapping** when sizing to content |
| `timeout` | close after N seconds |
| `flash` | come up bright and settle to `style` |
| `above` | just above this window of any application, not above everything |

`ScreenMarker.set_rect()` moves and resizes — and re-wraps, because a width is
a width whenever it arrives: a mark made narrower otherwise keeps lines that no
longer fit inside it. It re-flows only when the width actually changed, since
this is what an animation calls every frame. **Animating a mark is that in a
loop**, driven by `request_animation_ticks` like any other frame. Nothing
fades — opacity over time is exactly what a backend without per-pixel alpha
cannot do, so putting it in the vocabulary would undo the portability the
shape exists for.

`flash=True` is the one animation the primitive does itself, and it is a
**colour** transition for that same reason: puikit already calls a colour
flash a "highlight" and already tweens colour on a backend that cannot
composite, so it asks for nothing an opacity fade would have asked for. It
lifts the mark's colours toward white and settles over 200 ms, the Panel's own
default transition length. Use it when the mark appears somewhere the user is
not already looking, which is most of the time — the screen was not chosen by
whoever put the mark on it.

`above=` takes the OS's own number for a window (the `CGWindowID` on macOS,
the `HWND` on Windows) and puts the mark **just above that window**: what
covers the window covers the mark. Use it for a mark that says something about
a window the user need not be looking at. The OS does not tie the two
together - a window that comes to the front leaves its mark behind - so call
`ScreenMarker.restack()` when the order may have changed. While the window is
not on the screen the mark is hidden, and the next `restack()` after it is back
shows it. Unlike other marks, one made this way stays on its window's desktop.

A backend without the capability returns a mark that is **already closed**, so
a caller needs no branch and an unsupported request costs nothing.

**macOS** draws one borderless floating window per mark:
`ignoresMouseEvents`, `setOpaque_(False)` with a clear background, and no
shadow — macOS derives the shadow from the alpha channel, so a window painting
nothing has one that must be invalidated by hand on every content change and a
mark being moved would trail the previous frame. It joins all Spaces, because
what it points at is on the screen in front of the user. Closing the backend
closes every mark: they are floating windows of their own, and stopping
without them would leave rectangles painted over the screen with nothing left
to remove them.

**Windows** draws one layered, click-through popup per mark:
`WS_EX_LAYERED` for the per-pixel alpha, `WS_EX_TRANSPARENT` so clicks reach
what the mark points at, `WS_EX_NOACTIVATE` and `WS_EX_TOOLWINDOW` so it
neither takes the foreground nor appears in Alt-Tab. Its pixels are handed to
the compositor whole by `UpdateLayeredWindow`, from a 32-bit top-down DIB
section that Direct2D renders into through an `ID2D1DCRenderTarget` — a
layered window gets no `WM_PAINT` and presents no swap chain, so that one call
*is* the paint. The DC render target needs no D3D device, so a mark is
untouched by a device-loss recreate; text draws with grayscale antialiasing,
since subpixel AA would need to know the pixels behind the glyph and behind a
mark is another application. Closing the backend closes every mark, as on
macOS.
