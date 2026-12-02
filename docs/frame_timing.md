# Frame Timing and Partial Redraw

When a frame starts, what it redraws, and how both were measured. Written
from the terminal key-latency work (xefm#1034, December 2026); the numbers
below are from that work and are the reference for any later change here.

## 1. Principles

**The UI loop never waits.** A thread that has work does it at once: queued
events are handled as soon as they are there, and a changed screen starts
drawing as soon as it is known. The only wait is the one that keeps an idle
loop from spinning: the OS's own wait for the next event. A frame that starts
early is likelier to be done for the next display refresh; a frame that waits
for a refresh first is already late for it.

**Queued input first, then one frame.** One thread handles both events and
frames, so when both are owed the order is: every event already queued (each
is cheap, ~0.1 ms), then one frame that shows them all. That is
`Panel.render`'s deferral (`_defer_for_input`): a frame is put off while
`input_pending()` says more input waits, and the owed frame is drawn by a
zero-delay timer, which the backends run after pending input. When that timer
runs it draws even if input is still reported: that input is input the
backend has not handed over yet, and deferring again would only re-arm the
timer in a busy loop (macOS holds a posted event back for a display refresh;
the loop re-armed 400+ times in one bench run). `DEFER_MAX_SECONDS` (0.1 s) is
a guard against input that arrives faster than it is handled, not a pace.

**A partial redraw is computed against what the target holds.** A backend that
redraws only the rows that changed must diff the new display list against the
list whose pixels are actually in the target, not against the list presented
last. Frames are dropped (a render thread draws only the newest list, a
compositor shows only the last frame of a refresh), and a diff against the
last presented list would leave the rows a dropped frame changed undrawn.

**Animations are a different clock.** Backgrounds and post effects are not
event-driven; they run on the display's refresh (see `backgrounds.md`,
`post_effects.md`) and are outside this document.

## 2. Per backend

| Backend | When a frame starts | Partial redraw | Dropped frames |
|---|---|---|---|
| macOS | `present()` marks the changed rows (`setNeedsDisplayInRect`) and rasterizes at once (`displayIfNeeded`) | AppKit's dirty region | AppKit unions every mark until it draws; the union of consecutive diffs covers the diff from what is on screen |
| Windows | `present()` invalidates the window; `WM_PAINT` (sent when the message queue holds nothing else) draws, or hands the list to the render thread (free-threaded builds) | Bands of the UI bitmap | Diff against `_ui_pixels_front`, the list the bitmap holds, cleared while a draw is in progress; `Present` with sync interval 0 never blocks |
| Web | The frame is sent at once; the page draws each frame as it arrives | Bands of the canvas (`dirty`) | Every frame reaches the page, in order; the canvas keeps what was drawn |
| Android | The frame is sent at once; `PocketView` draws on the next Choreographer frame | None: every op of the newest frame is drawn | A newer frame replaces an undrawn one; it is drawn whole |

## 3. Measurements (xefm#1034)

A `TerminalView` running a TUI editor (`fresh` on macOS, `micro` on Windows)
scrolls a file: 600 Down keys, one every 30 ms. Logged per event, no screen
recording (see §5). An *update* is one complete redraw from the program
(the end of a synchronized-output frame on macOS, an output chunk over 1000
bytes on Windows). An update is *skipped* when a frame shows it together with
the next one.

### macOS (Tart VM, 60 Hz)

Update to the end of the first raster that started after it:

| | p50 | p90 | skipped |
|---|---|---|---|
| PuiKit 1.41.0 | 25-28 ms | 56-62 ms | 23-42 % |
| row diff, raster at AppKit's display cycle | 21-23 ms | 27-41 ms | 2-10 % |
| row diff, raster in `present()` (**adopted**) | 15-16 ms | 22-27 ms | 1.4-2.2 % |
| render thread, bitmap as layer contents | 20-22 ms | 28-36 ms | 0.7-2.9 % |
| render thread, IOSurfaces as layer contents | 18-21 ms | 27-32 ms | 0.9-2.0 % |

At AppKit's display cycle, `drawRect` ran about 7 ms after `present()`: the
next refresh. The thread is free meanwhile (it sleeps), so events are not
held, but the frame starts late.

The render-thread variants (code kept on the local branch
`mac-render-thread-experiment`) freed the UI thread completely (frames put
off for input: 0-3 per run instead of 30-130), but a raster on the thread cost
12-16 ms against 9-10 ms on the main thread. A bitmap handed to the layer is
copied on the next draw (copy-on-write); IOSurfaces avoid the copy, but with
two or three surfaces in turn the one being drawn is frames behind, so a
scroll redraws it whole almost every frame (584 of 608). Worth another look
only where the UI thread's own work is heavy, which a terminal is not.

### Windows (VMware ARM64 guest, free-threaded 3.15t)

| | skipped | render (p50) |
|---|---|---|
| PuiKit 1.41.0 | 17 % | - |
| row diff, bands of the UI bitmap | 1-2.5 % | 6-7 ms |

The rest is ConPTY's: it coalesces the program's output (about 520 updates for
600 keys). Event dispatch took 0.1-0.2 ms; no frame was dropped twice in a
row.

### Things that did not help

- **Drawing once a refresh has passed with input waiting** (deferral bounded
  by 1/60 s or the last frame's cost): fewer frames put off, skipped updates
  unchanged (3.9-4.2 % -> 3.5-3.7 % on macOS). Replaced by the queue-first
  rule of §1.
- **Holding the UI thread for a program's answer to a key** (up to 12 ms,
  so the frame after the key would show it): no gain in latency or skipped
  updates on either platform once unchanged frames cost nothing, and on
  Windows it held event handling for up to 20 ms. Removed.

## 4. What is left

- A macOS key reaches the app only at a display refresh in the Tart VM: key
  dispatch clusters at 17 and 34 ms after the last raster's start, whether the
  key is posted with `NSApp.postEvent` (from any thread) or through the window
  server (`CGEventPost`). Outside PuiKit; not yet checked on real hardware.
- Updates closer together than a refresh (16.7 ms) cannot both be shown; they
  make most of the remaining skips.

## 5. Measuring: pitfalls met

- **Screen recording in the guest slows the frame it records** (Windows:
  raster 8.8 -> 12 ms with ffmpeg ddagrab). Measure from logs.
- **Count only rasters that started after the update.** A raster already
  running when an update arrives does not show it; counting the next raster
  end instead made one variant look twice as fast as it was.
- **A posted macOS key is not a real key's timing**, as above; compare
  variants under the same injection.
- **CFRunLoop observers** added from Python never fired inside the app in the
  VM (they do on a plain run loop); a thread polling
  `CFRunLoopIsWaiting(CFRunLoopGetMain())` showed when the main loop slept.
- **Run-to-run spread is large** (the same variant gave 1.5 % and 7.5 %
  skipped); run each variant at least twice, interleaved.
