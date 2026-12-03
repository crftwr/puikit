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

**An animated background rides on the UI's frames.** A background is not
event-driven, but whenever the UI draws a frame, the background's frame is
started first: it is the GPU's work and the UI's raster is the CPU's, so the
two overlap and reach the screen together. Between UI frames a timer keeps it
moving. Windows does this by construction (the shader is the backdrop of the
one swap chain); macOS starts the shader's own layer from `present()` (§3).

**How a strategy is chosen.** First the architecture whose frame rate and
steadiness are best with no animated background; then, on that architecture,
the way to add a heavy background that costs the UI least. A background is
not a reason to pick a different UI architecture, and a UI architecture is
not judged without the background case.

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

With a heavy background (XeFM's Shinagawa: the `wave` shader behind, a text
shadow, chrome at 70 % opacity; two runs each):

| | UI update to raster p50 / p90 | UI skipped | background frames/s | background gap p90 / max |
|---|---|---|---|---|
| raster at AppKit's display cycle | 28-31 / 43-50 ms | 13-18 % | 26-34 | 54-68 / 92-108 ms |
| raster in `present()` (adopted) | 23-24.5 / 34-36 ms | 7-9.5 % | 24 | 70-72 / 113-136 ms |
| render thread, IOSurfaces | 46-69 / 66-102 ms | 13-38 % | 59-60 | 20-21 / 38-68 ms |

Until the change below, the background shader was drawn on the main thread by
the animation timer alone, so whatever held the main thread held the
background: rasterizing in `present()` kept the UI fastest but left the
background at 24 frames a second while scrolling (an `NSTimer` that misses
its time skips the fire, it does not catch up). The render thread freed the
main thread (the background kept 60) but its raster, shadowed and whole every
frame, took 31-45 ms.

**The background drawn with each UI frame (adopted).** `present()` starts the
background's frame before it rasterizes the UI; the timer draws it only when
no UI frame has for 12 ms. Four runs each, interleaved; the first half of a
Tart session ran slower for both, so the halves are shown apart:

| | half | UI update to raster p50 / p90 | UI skipped | UI raster p50 | background frames/s | background gap p50 / p90 / max |
|---|---|---|---|---|---|---|
| timer only | first | 24-25 / 38-41 ms | 8.5-10 % | 11-12 ms | 20-24 | 40-49 / 72-82 / 124-164 ms |
| with the UI | first | 24-26 / 45-46 ms | 9-12 % | 11.5-15 ms | 48-51 | 17-20 / 32-34 / 89-144 ms |
| timer only | second | 23.6-23.7 / 34 ms | 6.3-7.1 % | 9.8-9.9 ms | 26 | 32-34 / 69-71 / 112 ms |
| with the UI | second | 20 / 37 ms | 4.4-6.0 % | 9.4-9.5 ms | 57 | 16.8 / 23 / 43-45 ms |

The background doubles its frame rate at even gaps; the UI is no worse (the
differences are within run-to-run spread). The main thread spends 0.5-0.75 ms
per background frame (0.37 from the timer), the GPU's work overlapping the
UI's raster.

**A background that yields** (tried before the adopted change, on hold until
checked by eye; code, bench and
how to rerun it on the local branch `mac-bg-thread-experiment`,
`experiments/xefm1034/README.md`). The background drawn on a thread of its
own, from a display link, the UI rasterized in `present()` as adopted:

| | UI update to raster p50 / p90 | UI skipped | UI raster p50 | background frames/s | background gap p50 / p90 |
|---|---|---|---|---|---|
| as shipped (main-thread timer), 4 runs | 22-27 / 32-44 ms | 5-12 % | 9.4-12.5 ms | 19-28 | 31-53 / 60-84 ms |
| own thread, every refresh, 4 runs | 27.5-30 / 53-60 ms | 16-17 % | 13-16 ms | 56-59 | 16.7 / 18-20 ms |
| own thread, skips a refresh the UI drew at, 3 runs | 23-24 / 31-43 ms | 4-10 % | 9.3-11 ms | 13-15 | 66-85 / 117 ms |
| ... but never two in a row, 2 runs | 24-25 / 32-40 ms | 8-12 % | 10-11 ms | 32-33 | 33 / 35 ms |

Drawn every refresh, the background makes the UI's raster dearer (CPU and GPU
taken, not the main thread). A scrolling UI draws at nearly every refresh, so
a background that always yields barely draws; yielding at most once in a row
keeps it at a steady 30 with the UI as fast as shipped. Not yet tried: the
same rule on the main thread (a display link instead of the timer, the
shader's time from the link's `targetTimestamp`).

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

Render thread and when the frame starts, both with the row diff (two runs
each):

| | update to render end p50 / p90 | skipped | UI thread per output p50 / p90 |
|---|---|---|---|
| render thread, frame on `WM_PAINT` (**as shipped**) | 20-21 / 27 ms | 1.7-2.3 % | 11.5 / 17.3 ms |
| render thread, requested from `present()` | 20-21 / 27-34 ms | 2.6-8.8 % | 10.7 / 16.4-17.3 ms |
| no render thread, frame on `WM_PAINT` | 20 / 29-30 ms | 5.8-6.4 % | 9.3 / 11.5 ms |
| no render thread, drawn in `present()` | 19 / 29 ms | 7.9-8.3 % | 14-16 / 21 ms |

`WM_PAINT` hands the frame to the render thread 0.13 ms (p50) after the
output was handled, so starting it from `present()` gains nothing. Per output
the UI thread spends 9-10 ms in `TerminalView.draw` (the terminal's rows), 0.07
ms writing the output to the terminal, 0.02 ms presenting; garbage collection
pauses 6 times a run, 15-47 ms at most. `TerminalView.draw` is the next thing
to look at on Windows.

**With a heavy background.** XeFM's Shinagawa parts one at a time (render
thread, two runs each; "update to shown" counts a frame only if it drew the
list presented after the update, since the timer draws frames too):

| | update to shown p50 / p90 | skipped | frames/s | render p90 |
|---|---|---|---|---|
| no background | 21-22 / 27-31 ms | 1.6-2.7 % | 54-56 | 11 ms |
| surface opacity only | 21.7-21.9 / 27-28 ms | 2.4-2.7 % | 55 | 11-12 ms |
| shader + opacity | 23 / 29-33 ms | 3.8-4.6 % | 80-83 | 11 ms |
| drop shadow only | 55-56 / 72-73 ms | 14-19 % | 26-27 | 33 ms |

The shader costs the UI thread 0.09 ms a frame; the cost is the text shadow,
which drew the whole UI bitmap again on every frame (its runs packed and
blurred: 20 ms of a 28 ms frame). Three fixes followed:

- **The UI thread no longer waits for the render thread.** `set_clear_color`
  (called on every `Panel.render`) and each main-thread callback's image-cache
  drain took the render lock and waited out the frame in progress: 600 waits,
  4 s of a 20 s scroll. Both now lock only to change something; the UI thread's
  work per output went from 11-12 to 9.4-9.9 ms.
- **The timer draws no frame right after one** (12 ms): with a shader, frames
  went from 75-80 to 64-72 a second, Present not waiting for the refresh.
- **A scroll moves pixels** (`_dirty_rows.changed_rows_moving`): a scroll
  changes every row, so the row diff drew the whole bitmap (10.8 ms of a
  frame; 33 ms with the shadow). Lines of the new list that the old one drew
  higher or lower (compared without their top, so a grid off the base rows
  matches) are moved in the bitmap (`CopyFromBitmap` through a scratch
  bitmap, 0.08 ms), and only the rows around the block's edges and those
  changed otherwise are drawn. The shadow now redraws bands too: a band's clip
  reaches as far as a shadow does, a run touching a band is drawn whole, and
  the text buffer is cleared whole before a page, since the blur reads past a
  slot's edge. A move is whole-width, so whatever else is drawn across the
  block or its source must look the same moved (`_moves_alike`): a fill, a
  scrim or a clip covering it top to bottom, a frame whose top and bottom
  lie outside. A badge, an image, a cursor, a shadow or a clip edge there
  would leave its copy a row off, and the frame is drawn instead.

| | update to shown p50 / p90 | skipped | UI bitmap per frame p50 |
|---|---|---|---|
| no background, every row drawn | 22.3-22.7 / 25.6-33 ms | 1.3-6 % | 10.3-10.8 ms |
| no background, moved | 20.4-22.2 / 24.4-28 ms | 1.3-3.7 % | 8.2-10.2 ms |
| drop shadow, every row drawn | 57-83 / 75-122 ms | 12-34 % | 32-44 ms |
| drop shadow, moved | 25-34 / 34-135 ms | 3-18 % | 13-15 ms |

Each run ends by grabbing the window, drawing the list again whole, grabbing
it again and comparing: after the fixes above, every run was identical to
the pixel, with and without the shadow, and in bands of five rows as in one.
Moving gains little without a shadow: the diff and the bands' passes are
Python (4 ms of an 8.5 ms moved frame in the VM). With the whole of
Shinagawa the VM's GPU stays the limit (50-100 ms, unsteady).

- **A frame put off behind input no longer waits for a timer**: Panel puts
  a frame off while input waits and draws it from `call_later(0)` - after
  every key, since its release is already queued. On Windows that was a
  `SetTimer`, which fires no sooner than 10 ms and only once the queue is
  empty (10-16 ms). The event loop now runs `call_later(0)` itself as soon as
  no key or button waits; a 10 ms timer stays as a fallback for a modal loop
  of Windows' own (a menu, a window drag). XeFM's file list, key to shown:

| | p50 / p90 before | p50 / p90 after |
|---|---|---|
| default theme | 24.9-25.2 / 34-35 ms | **7.8 / 9.0 ms** |
| Shinagawa | 28.9 / 39.5 ms | **12.6 / 15.9 ms** |

  (A terminal draws when its program answers, not from a put-off frame:
  unchanged.) Of the 7.8 ms, Panel builds the display list in 5.7 ms, 5 of
  them the two panes, and the render thread draws it in 3.

### Android (emulator, PuiKit's Python thread, GIL build)

Python builds the display list, serializes it to JSON and hands it to Kotlin
(`Bridge.onMessage`); `PocketView` draws the newest frame whole on the next
Choreographer frame. An update here is a burst of output (one redraw arrives
in 1-2 KB chunks); it is *drawn* when `onDraw` has replayed a frame sent after
it. Two runs each:

| | update to drawn p50 / p90 | frames drawn | UI thread per output p50 |
|---|---|---|---|
| PuiKit 1.41.0 | 44 / 55-58 ms | 430 | 41 ms |
| row diff | 37 / 48-50 ms | 502-504 | 25.7-25.9 ms |
| + `call_on_main_thread` (no 30 Hz tick) | 35-37 / 48-49 ms | 509-515 | 23.5-25.3 ms |
| + pixels to 1/100, compact JSON | **31.5-32 / 43-44 ms** | 588-591 | 22 ms |
| ... with the JSON parsed off PuiKit's thread | 33.5 / 45 ms | **750-758** | **18.4 ms** |

Where a frame's time went before the last two steps: serializing 8.9 ms, then
Kotlin parsing the 139 KB of JSON (`JSONObject(text)`, inside the call Python
waits on) 12.8 ms; `onDraw` 3.3 ms; from the frame's arrival to the end of
`onDraw` 11-12 ms, the wait for the next Choreographer frame included. Rounding
the pixels took the JSON to 95 KB and the parse to 7.8 ms. Parsing on a
thread of Kotlin's own frees PuiKit's thread (half again as many frames
drawn) but adds ~2 ms to each frame. What is left: serializing (~10 ms, about
10 us per op, colours and the font string formatted per op) and the wait for
the next Choreographer frame (drawing at once needs a `SurfaceView`).

### Things that did not help

- **Rectangle diffs with a move per clip** (branch `rect-diff-experiment`):
  every command taken with its clip and rectangle, so a list scrolling in one
  pane, in a dialog or under a static layer moves only its own clip's block
  and redraws only what does not agree with the move (the scrollbar's strip,
  a layer's overlap). Pixel-exact in a pixel-model simulation and in the VM,
  but slower everywhere measured: XeFM draws a whole frame in 2.8 ms (6 ms
  with Shinagawa) in the VM, and the diff alone took 3-4 ms there (update to
  shown p50 25.0 -> 28.6 ms, 29.3 -> 36.8 ms); on a terminal's list it took
  19 ms (21.3 -> 42.6 ms). Moving pays only where a frame is costly to draw
  and its diff cheap - a terminal's whole-width scroll, which the row diff
  already moves.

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
