# Frame Timing

When a frame starts, what it draws, and how both were measured. Written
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

**A changed list draws the whole UI; an equal one draws nothing.** The
backends redraw the whole UI for every display list that differs from the
one their target holds, and nothing for one equal to it (an app rendering
when nothing it shows changed). Partial redraws - only the rows that changed,
or a scroll moved as pixels - were tried and not adopted (§3, "Things that
did not help"): what they apply to is too narrow to explain. Where drawing
becomes the bottleneck, it calls for another approach. The equality is
against the list whose pixels the target holds, not the list presented last:
a render thread draws only the newest list, so the last presented may never
have been drawn.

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

| Backend | When a frame starts | An equal list | Dropped frames |
|---|---|---|---|
| macOS | `present()` marks the view (`setNeedsDisplay`) and rasterizes at once (`displayIfNeeded`) | Not marked (`_frame_unchanged`) | AppKit draws once for every mark since it last drew |
| Windows | `present()` invalidates the window; `WM_PAINT` (sent when the message queue holds nothing else) draws, or hands the list to the render thread (free-threaded builds) | The UI bitmap is kept (`_ui_unchanged`, against `_ui_pixels_front`, the list it holds) | The render thread draws only the newest list; `Present` with sync interval 0 never blocks |
| Web | The frame is queued at once and sent by a thread of the server's; the page draws each frame as it arrives and says so | Not sent (`_frame_unchanged`) | A newer frame replaces one not sent; at most two are on their way undrawn |
| Android | The frame is sent at once; `PocketView` draws on the next Choreographer frame | Sent marked unchanged only to carry a key's time | A newer frame replaces an undrawn one; it is drawn whole |
| Terminal (VT, curses) | `present()` writes the changed cells at once | Nothing to write | None: a frame is written whole before the loop goes on |

The same contract on every backend, each in its own means:

| | macOS | Windows | Web / Android | Terminal |
|---|---|---|---|---|
| `input_pending` (a key, button or wheel waits; pointer moves never count) | peeks the app's queue | `PeekMessage` | the rest of the batch being handled, and the queue | VT: reads what the terminal sent, kept in order; curses: one character, pushed back (a mouse report does not count: telling a move takes it off the queue) |
| `call_later(0)` (after the input waiting) | a zero-delay `NSTimer` | the loop's own list, run when no input waits | queued behind the events | the loop's own list, run before it waits again |
| `call_later(d)` | `NSTimer` | `WM_TIMER` | a timer thread queues it | the loop's wait cut short (`_loop_timers`) |
| Animation ticks | 60 Hz timer | 60 Hz, paced by the loop | 60 Hz ticker thread, by the clock | every 50 ms by the clock |

**Where they differ, and why** - a difference without a reason is a bug:

- **Where the pixels are made.** On every backend the UI thread builds the
  display list and the pixels are made somewhere else; what differs is where
  the boundary lies (section 3, *Where the pixels are made*):
  - macOS: the UI thread replays the list into the context AppKit hands
    `drawRect_`, which records (`kCGContextTypeDisplayList`) and does not
    paint; Core Animation turns the record into pixels on the GPU, on neither
    the app's CPU nor WindowServer's. Painting it ourselves, on a render
    thread or on the UI thread into an IOSurface, gives that up: 1.4-3.5
    times the raster time.
  - Windows: in free-threaded builds a render thread replays the list into
    Direct2D, which hands it to the GPU; the UI thread only builds the list.
    With the GIL the UI thread does both: two Python threads would take
    turns.
  - The web: the page draws in the browser, another process by nature; a
    sender thread takes the frame off the UI thread.
  - Android: the list is built on a Python thread of its own (the main
    thread must never wait for the GIL) and drawn on a draw thread of its
    own into a `SurfaceView` (XeFM Pocket's `PocketView`), whose GPU work is
    Android's own render thread.
- **When drawing starts.** At once everywhere, and a frame drawn before the
  next composite replaces the one before it: every backend draws
  speculatively, ahead of the display. The difference is how deep the queue
  is behind the drawing:

  - Windows (DWM), macOS (the layer's contents) and the web (the canvas):
    the composite takes whatever was drawn last, so a frame drawn early costs
    only its drawing, and Windows presents up to every key (97 a second at
    100 keys), the web page draws every frame it gets (91-97).
  - Android: a buffer posted to the `SurfaceView` is handed to SurfaceFlinger
    at once and shown for a refresh whatever comes after; behind it is one
    slot, which a newer buffer replaces. Measured on the emulator (API 35,
    BLAST), three posts in a row showed two buffers a refresh apart - the
    first and the last - 99 times in 100, each post returning in 0.3-2 ms;
    the GL background surface did the same with `eglSwapInterval(0)` (with
    the default 1, sometimes all three, in order). A newer frame drawn in the
    same refresh is therefore shown a refresh after the first whatever the
    view does, and the frames in between are drawn for nothing - on the
    emulator about 12 ms of GPU each, taken from the newest frame's. So
    `PocketView` posts the first frame of a refresh at once and the newest
    one at the next refresh (Choreographer), which shows the same frames at
    the same refreshes without those draws. Nothing piles up: the view keeps
    only the newest frame text, a buffer queue has a fixed number of buffers
    (a post waits for one when none is free), and its one waiting slot is
    replaced.
- **Frames dropped.** The terminal writes each frame before going on, so none
  waits to be dropped; the others hand a frame to a thread or a process that
  may be busy, and keep only the newest.
- **Tick rates.** 60 Hz on every GUI backend; 50 ms in a terminal, the
  cadence the curses backend always had (each tick is terminal output). The
  web and Android ticked at 30 until December 2026, chosen so a perpetual
  animation would not saturate the socket and starve input. That reason went
  with the sender thread (a frame not yet sent is replaced by the newer one,
  at most two are in flight) and with pieces (a frame sends only what the page
  does not hold), so they tick at 60 as the desktop does. The ticker keeps to
  the clock: a tick that comes late does not bring the missed ones after it.
  Measured with a spinner that changes on every tick while XeFM takes a key
  every 30 ms: 60.0 ticks a second arrive on both (gap p50 16.7 ms, p90 21 ms
  while keys arrive, 17-20 ms without), and a key reaches the screen as soon
  as it did at 30 (web, key to drawn: p50 10-13 ms, p90 17-18, as without the
  spinner; Android emulator, key to present: p50 20-22 ms, p90 29, as without).
  On Android a key's frame finishes drawing later (p50 8-12 ms against 5-6
  at 30), since it waits behind the tick's frame for the next refresh, but it
  is presented at the same refresh.
- **Until December 2026** the web, Android and terminal backends had no
  `call_later` of their own: the base class's ran at the next animation tick,
  so a frame Panel put off behind input waited up to 33 ms (web, Android) or
  until the keys stopped (terminal, whose ticks ran only on an idle wake, so
  a held key also stopped every animation); and the terminal had no
  `input_pending`, so it drew a frame per key. Fixed; the same holds now.

The measurements below were taken while the backends still redrew only the
rows that changed ("row diff"); they are kept as they were measured.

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
| row diff, raster in `present()` (the raster in `present()` **adopted**) | 15-16 ms | 22-27 ms | 1.4-2.2 % |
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
12-16 ms against 9-10 ms on the main thread (why, found later: section 3,
*Where the pixels are made*). A bitmap handed to the layer is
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
blurred: 20 ms of a 28 ms frame). These fixes followed:

- **The UI thread no longer waits for the render thread.** `set_clear_color`
  (called on every `Panel.render`) and each main-thread callback's image-cache
  drain took the render lock and waited out the frame in progress: 600 waits,
  4 s of a 20 s scroll. Both now lock only to change something; the UI thread's
  work per output went from 11-12 to 9.4-9.9 ms.
- **The timer draws no frame right after one** (12 ms): with a shader, frames
  went from 75-80 to 64-72 a second, Present not waiting for the refresh.
- **The text buffer is cleared whole before a page** of shadow runs, not
  only its slots: the blur reads past a slot's edge, and what an earlier page
  left beside it shaded this one's shadow. The drop shadow itself still costs
  a whole UI bitmap per changed frame (33 ms in the VM); with the whole of
  Shinagawa the VM's GPU is the limit (50-100 ms, unsteady).
- **The text shadow keeps each run's shadow from list to list.** It drew
  every run of a new list into the text buffer and blurred the whole buffer
  again, so a key that changed one row of a terminal re-blurred all of them
  (20-25 ms of a 33-41 ms frame). The buffer is now an atlas: a run's slot is
  kept under a key of what its pixels depend on - its commands relative to
  its first (text and style, colour included), its size and where its glyphs
  fall within a pixel, not where on screen it is - so a scrolled row finds
  its slot again, and only new runs are drawn and blurred (4-5 a frame in a
  scrolling terminal, of ~330). Each slot holds its run's shadow and glyphs
  composed (source-over is associative), so the frame draws a run with one
  bitmap draw. A run is one row's text, cut to its clip and to the window.

  The runs a list brings are drawn as **one band**: their glyphs into a
  scratch bitmap the window's size, its blur drawn into the band at the
  shadow's offset, the glyphs over it - one blur and two draws, however many
  runs. A run is padded by the shadow's reach (three sigmas, moved by the
  offset: more below than above), so no shadow crosses into another slot.
  Only that composite is kept (4 bytes a pixel; the glyphs, the blurred
  alpha and the composite were three bitmaps, 9). The bands are a **ring**:
  the next goes below the last, and room for it is made by dropping the
  oldest; a run of a dropped band the list still draws goes into the new
  band, drawn again. So the free room is one stretch and never fragments; a
  run shown all along is drawn again once a lap. The buffer grows only when
  a band does not fit, or when runs moved from dropped bands crowd it, and
  then once, to twice what is needed.

  Measured to the GPU's end in the VM (2568 px wide, the window's drop
  shadow): a blur pass costs ~1.2 ms however small, plus ~0.5 ms a million
  pixels; the same 2048 rows in 32 parts 19-24 ms, in one 3.2 ms; 32
  run-sized slots one by one 6-8 ms, one band over them 2.3-2.7 ms. Glyphs
  and compositing cost ~0.1 ms a run each, and making the bitmaps 150-190 ms
  for 81 MB, 400-570 for 268 MB - so the count of passes and of bitmaps made
  is what to cut, not the area. The shelf atlas before the ring opened
  XeFM's text viewer the first time in a 641 ms frame (the buffer grew
  twice, ~550 ms) and changed directory in up to 73 ms; with the ring, 40
  and 7 ms.

| terminal with the drop shadow | key to shown p50 / p90 | skipped | UI bitmap p50 |
|---|---|---|---|
| shadows drawn again per list | 63-75 / 81-98 ms | 20-29 % | 33.5-41 ms |
| shadows kept, shelf atlas | 29-34 / 36-52 ms | 1-7 % | 17-19.5 ms |
| shadows kept, ring of bands (**adopted**) | 26.5 / 31.7 ms | 0.6 % | - |
| no shadow, for reference | 20 / 23 ms | 0.4 % | 9 ms |

  XeFM with Shinagawa: key to shown p50 13 -> 10 ms, its frame 6.8 -> 3.4 ms
  (the default theme's is 2.8). Pixel-identical to a frame drawn with the
  atlas emptied (the ring too). What is left of the terminal's frame is mostly Python: the
  runs worked out (4 ms) and keyed (4.5 ms) for every new list.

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

**The app's side, December 2026** (XeFM Pocket, `pocket-surface-frames`).
Measured to the frame *shown* now: SurfaceFlinger's present time for each
buffer (`dumpsys SurfaceFlinger --latency`, read every second - the emulator
keeps 128), matched to the frame drawn. The earlier numbers above end at
`onDraw`, ~20 ms before the screen.

| key / update to shown p50 (p90) | XeFM | XeFM, Shinagawa | XeFM, Sci-Fi (post effect) | terminal |
|---|---|---|---|---|
| `View`, drawn in `onDraw` | 35 (42) ms | 40 (47) | 52 (59) | 40.5 (53) |
| `SurfaceView` drawn by a thread of the app's own as a frame arrives | 22-24 (30) | 30.5 (38) | 37.5 (44) | 36 (49) |
| + frames as kept pieces (web below) | 22 (30) | | | 41.7 (54) |
| + one buffer a display refresh | 22.7 (30) | 24-29 (32-36) | | 31.3 (40) |
| + a piece's drawing kept (`Picture`) | 22.5 (29) | | | 30.4 (40) |

- A `View` draws only at the next Choreographer frame, ~9 ms after the
  frame arrived; drawn into a surface at once, as every other backend
  starts drawing, the frame is shown 13 ms sooner.
- The JSON is parsed on the draw thread, not inside the call Python waits
  on, and only the newest frame's; Python hands it over and goes on.
- Frames as pieces drew a terminal's frame 7 ms sooner yet showed it later:
  ~53 frames a second, a buffer posted while one was still queued for the
  refresh waited a refresh of its own (13.6 ms from GPU done to shown).
  The draw thread now posts one buffer a refresh: the first frame after a
  refresh at once, one more at the next refresh (Choreographer), the newest.
- Python's present() for a terminal frame: 17 -> 4 ms; the frame 104 -> 14
  KB. What is left is mostly the emulator's GPU (~12 ms from posted to done)
  and the widgets' own drawing (~6 ms).

### Web (headless Chromium 1600x1000 at 2x, in a container; 600 keys, every 30 ms)

Key pressed in the page to the frame drawn by the page (its `onmessage`);
the page draws a frame as it arrives.

| key to drawn p50 (p90) | XeFM | terminal | terminal frame |
|---|---|---|---|
| before | 7.2 (7.6) ms | 15.8 (29-31) | 75 KB |
| frames from a sender thread, the newest replacing one not sent | 7.3 (7.8) | 16 (25) | |
| each command's JSON kept | 5.1 (5.6) | 13.5-14 (23-25) | |
| frames as kept pieces (+ `TCP_NODELAY`) | 5.0 (5.5) | 10 (11.8) | 10 KB |

The text shadow costs the page 0.5 ms a frame (canvas shadows); no atlas
needed. Shinagawa's shader in the container's software WebGL takes 140 ms a
frame, which is what made the sender thread matter: before it, the UI thread
blocked on the socket for up to 4.4 s.

### Terminal backends (XeFM on the VT backend in a pty, in a container)

| | key to frame p50 (p90), keys every 30 ms | after the last of 400 keys every 10 ms |
|---|---|---|
| a frame per key | 11.5 (12.7) ms | output went on 607 ms |
| frames put off behind input (`input_pending`, `call_later(0)`) | 11.4 (12.6-13.4) | 19-22 ms |

### XeFM's picture themes on every backend (December 2026)

XeFM scrolling its 3000-file list, keys every 30 ms (33 a second) and every
10 ms (100 a second, more than a 60 Hz display shows), two runs each: no
background, Shinagawa (the `wave` shader, no `frame_rate`) and Pelagic
(`frame_rate` 30, its scene clock held at one moment so every frame costs
the same), both with their 0.5 text shadow. "Shown" is what each backend can
observe: Android SurfaceFlinger's present, the web page's end of drawing the
frame (headless Chromium on the host's GPU, XeFM in a container), macOS the
end of the raster in `present()`, Windows the render thread's Present.

| | keys/s | none | Shinagawa | Pelagic |
|---|---|---|---|---|
| Android (emulator), key to shown p50 | 33 | 22-23 ms | 26-28 ms | 24.5-26 ms |
| | 100 | 29 ms, UI 60/s | 29-32 ms, UI 53-59/s | 29-32 ms, UI 57-58/s |
| Web, key to drawn p50 | 33 | 11-12 ms | 11.5-12 ms | 10-10.5 ms |
| | 100 | 10-11 ms | 12 ms | 11-12 ms |
| macOS (Tart VM), key to raster p50 | 33 | 10-11 ms | 12-17 ms | 11.5 ms |
| | 100 | 17-18 ms, UI 60/s | 19-21 ms, UI 60/s | 18-19 ms, UI 60/s |
| Windows (VMware), key to Present p50 | 33 | 7 ms | 8.5 ms | 14-19 ms |
| | 100 | 7 ms, UI 97/s | 8.5-17 ms | 18-31 ms, UI 45-70/s |

At 100 keys a second every backend but Windows shows a frame each refresh
(60); Windows presents without waiting for one (sync interval 0), so it
draws up to every key, and the web page draws each frame it receives (91-97 a
second) though it shows 60. Windows under Pelagic is the VM's GPU: the key
injector in the same guest ran hundreds of ms late, so its numbers say
nothing of a real machine; the first Shinagawa run there stalled the same way.

**The background's own frame rate** was short of what the scene asks on every
backend that gates it: Android and the web drew Shinagawa (60 there by
default) at 39-40 frames a second and Pelagic at 22-23, macOS Pelagic at
21-24. Each drew a frame only once `1/frame_rate` had passed since the last,
checked at display ticks that are never exactly a refresh apart, so a tick a
little early skipped and the frame waited a whole tick more. A frame is now
due once the interval less half a tick has passed (`_frame_gate.FrameGate`;
the web client and Android's `BackgroundView` the same rule): Android and the
web 60 and 30, macOS Pelagic 28-32, the UI's numbers unchanged. Windows' VM
could not show it (its GPU is the limit under Pelagic).

### The background's scale, measured on the machine (December 2026)

A scene's resolution costs what the GPU makes of it: Pelagic at its own scale
took 23-30 ms a frame in the VMware guest, and 30 of them a second left the UI
53-80 frames a second at 100 keys. Every backend now renders the scene at a
*fraction* of its scale, measured once (`_render_scale`; the web client and
Android's `ScaleCalibration` are ports of it):

- **No steps, nothing rebuilt.** The drawable and the drawable-sized targets
  keep the scene's own scale; a frame draws into their corner (a viewport per
  pass; `PassUniforms.inputs[i].w` the fraction in use, which a pass reading
  such a target multiplies its coordinates by - XeFM's lens does, through
  `lens_fit`) and the part drawn is shown stretched: Direct2D's source rect,
  the layer's `contentsRect` (macOS), the canvas's CSS box (web), a
  `SurfaceControl` source crop (Android). Each lands with the frame it shows:
  macOS presents inside the transaction that sets it while the fraction
  changes, the web sets the box in the frame's own task, Android 14 puts the
  transaction with the frame (`applyTransactionToFrame`).
- **Measured as it appears.** A new background (start, theme switch) is
  hidden until measurable, then fades in while the fraction rises from 0.3,
  0.05 a frame, each frame timed to the GPU's end (an event query on Windows,
  the command buffer's own GPU time on macOS, a one-pixel read in the page,
  `glFinish` on Android's GL thread); past four samples the cost is fitted as
  `a + b f^2` and the rise stops where the next step would pass a quarter of
  the GPU's time at the scene's rate. After a resize the fraction in use is
  timed and eased to the new fit. Otherwise it stays.

Chosen fractions (Pelagic draws 30 a second, Shinagawa 60):

| | Pelagic | Shinagawa |
|---|---|---|
| Windows (VMware guest) | 0.37-0.47 | 0.36-0.42 |
| macOS (Tart guest) | 0.38-0.63 | 0.78 |
| Android (emulator) | 0.68-0.70 | 0.86 |

In the VMware guest at 100 keys, Pelagic's key to shown went from p50 19-33
to 8.1-8.4 ms. The window's own frames (macOS, Windows), the page (web) and
the emulator's screen show the scene rising out of the backdrop over about
0.4 s with no jump in placement or scale.

### Rows as blocks (`DrawContext.draw_block`, December 2026)

TerminalView replayed each row's recorded calls through the context, a call
per run every frame, and on the web and Android every one of those calls was
serialized again in `present`. With the rows drawn as blocks (`rendering_system.md`,
*Blocks*), a terminal running a TUI editor, keys every 30 ms, per output (p50):

| | before | blocks |
|---|---|---|
| Windows (VMware guest): the rows' drawing / output to shown | 5.5 / 18.9 ms | 1.7-1.8 / 15.3 ms |
| macOS (Tart guest): the rows' drawing | 2.2-2.3 ms | 1.2-1.3 ms |
| Android (emulator): `Panel.render` / `present` / output to shown | 10.1-10.4 / 4.0 / 30-31.5 ms | 4.4 / 1.3 / 22 ms |

XeFM's file list (already replaying its rows) on the web: `Panel.render` 5.7
-> 5.0-5.2 ms, a frame 3.5 -> 1.8 KB. Windows' render thread drew these frames
in about 1 ms, so the design's atlas and replayed command lists for blocks are
not built.

Checking keys (`PUIKIT_BLOCK_CHECK=1`) over a scrolling terminal found rows
drawn two ways depending on where they were: the fills memory kept the last
256 fills, so the view's ground fill was pushed out by the rows' and text far
down no longer knew it sat on it (a second coat behind it on a translucent
surface). Large fills are now kept apart.

### Where the pixels are made (December 2026)

Each backend's frame with and without a thread of its own for the pixels,
once the rest of this work was in. Free-threaded 3.15t, a key every 30 ms,
two runs each; the background's scale pinned at 0.4 and not measured, so the
same work is drawn either way (measuring it waits for the GPU, on the UI
thread where there is no render thread).

**Windows** (VMware ARM64 guest; update to render end):

| | render thread | UI thread |
|---|---|---|
| XeFM, no background | 6.3-6.6 / 7.7-14.6 ms | 5.9-6.1 / 7.4-9.8 ms |
| XeFM, Shinagawa | 8.0-8.1 / 9.3-9.7 ms | 11.2 / 12.9-13.3 ms |
| XeFM, Pelagic (still) | 7.9-8.0 / 9.1-9.8 ms | 11.7-13.8 / 13.8-21.5 ms |
| terminal, no background | 15.7-17.7 / 17.8-24.4 ms | 14.8-14.9 / 18.6-19.0 ms |
| terminal, Shinagawa (shader, shadow) | 26.2-26.4 / 32.8-32.9 ms, 0 % skipped | 37.5-42.0 / 58.9-62.3 ms, 7-10 % skipped |

The same when the frame is light; when it is heavy (a shadow takes up to
21-24 ms a frame) the UI thread drawing it holds input and output alike: it
handled about 430 updates against 535. The render thread stays.

**macOS** (Tart VM; key or update to raster end, and the raster):

| | render thread, IOSurfaces | UI thread, IOSurfaces | UI thread, AppKit (shipped) |
|---|---|---|---|
| XeFM, no background | 11.0-11.8 ms; raster 6.2-6.8 | 10.5-11.2 ms; 6.1-6.4 | 9.0-10.0 ms; 3.8-4.2 |
| XeFM, Shinagawa | 21.8-22.7 ms; 16.6-17.2 | 27.5-28.7 ms; 16.4-17.2 | 11.4-11.9 ms; 4.7 |
| terminal, no background | 15.6-17.5 ms; 12.0-13.8 | 16.1-16.8 ms; 12.5-13.2 | 13.7-14.3 ms; 8.9-9.6 |
| terminal, Shinagawa | 50-57 ms; 32.6-35.5 | 52.6-53.8 ms; 30.0-31.1 | 21-22 ms; 9.6-10.0 |

The thread does not matter, the target does: an IOSurface (a
`CGBitmapContext`) is painted on the CPU, while the context AppKit hands
`drawRect_` is a `kCGContextTypeDisplayList` that only records. The IOSurface
was as slow in sRGB, device RGB or the window's space, as RGBA or BGRA, and
in memory CoreGraphics allocated itself (its own row alignment); at scale 1
instead of 2 its raster halved (Shinagawa 17.7 -> 9.3 ms), so the cost is the
pixels. WindowServer's CPU time over the 20 s of keys was the same either way
(no background 0.89-0.98 s, Shinagawa 1.63-1.74, Pelagic 1.28-1.42) while the
app's own differed by about 11 ms a frame (Shinagawa 9.2 against 15.5-15.9 s):
the record becomes pixels on the GPU. So macOS already draws on another
"thread" - the GPU, through Core Animation - and its boundary is AppKit's
(the record is made in `drawRect_`, on the main thread). The experiment is on
the local branch `mac-render-thread-remeasure` (`PUIKIT_MAC_RENDER_THREAD=1`
or `sync`; `PUIKIT_MAC_RT_SPACE`, `_MEM`, `_FMT`, `_SCALE`;
`PUIKIT_MAC_CTX_LOG` writes what each context is).

### Things that did not help

- **Moving a scroll's pixels instead of drawing them.** Lines the old list
  drew higher or lower were moved in the UI bitmap (`CopyFromBitmap` through
  a scratch bitmap) and only the rows around the block drawn. It saves
  drawing, not building the list: the UI thread's work per output was the
  same either way (8-11 ms on a terminal). It paid only where a frame is
  costly to draw - a terminal scrolling under the drop shadow, update to
  shown p50 57-83 -> 25-34 ms; without the shadow 22.5 -> 21 ms - and never
  ran in XeFM's file list, whose scrollbar changes on every scroll. A move
  copies every pixel of its block, so anything else drawn there that stays
  put (a badge, an image, a cursor, a shadow, a clip's edge) must keep it
  from moving. Not adopted: the cases it applies to are too narrow to
  explain. A rectangle diff with a move per clip (branch
  `rect-diff-experiment`: a list in one pane, in a dialog, under a layer)
  was pixel-exact but slower everywhere measured - its diff cost 3-4 ms on
  XeFM's list (whose whole frame draws in 2.8 ms) and 19 ms on a terminal's.
  Where drawing is the bottleneck, it calls for another approach.

- **Redrawing only the rows that changed** ("row diff", macOS, Windows and
  the web): each display list was split by rows - text and fills to the rows
  they cover, every other command to all - and only rows whose commands
  differed were cleared and drawn again, in full-width bands. It applies
  only where nothing but text and fills changed: a scrollbar's thumb, a
  cursor drawn as a shape or any image that moved drew the whole UI, so a
  scroll always did, and XeFM's file list never drew a band in the VM. It
  paid in a terminal (a key changing a row or two: macOS update to raster
  21 -> 15 ms with the raster in `present()`), but the cases are too narrow
  to explain. Not adopted; what it found along the way stays: an equal list
  draws nothing, and the text buffer is cleared whole.

- **Building no frame while the last one waits to be drawn** (Windows' render
  thread, the web's frame slot, Android's draw thread): Panel put a frame off
  while the one handed over was not taken yet, and built it once it was, so
  no frame was built only to be replaced. Measured, no frame was built for
  nothing on the web or Android (every frame sent was drawn), and on Windows
  the terminal under the drop shadow got worse - update to shown p90 31.7 ->
  37-38 ms, skipped 0.6 -> 1.3-1.9 %: an update arriving while the render
  thread drew waited for the frame after the one already built, where the
  newest frame used to replace that one. While building a frame costs less
  than drawing one and cores are free, the newest frame winning shows new
  content sooner. Withdrawn; it would pay only for a drawer that falls far
  behind, where the UI thread still never waits and the newest still wins.
- **Drawing once a refresh has passed with input waiting** (deferral bounded
  by 1/60 s or the last frame's cost): fewer frames put off, skipped updates
  unchanged (3.9-4.2 % -> 3.5-3.7 % on macOS). Replaced by the queue-first
  rule of §1.
- **Holding the UI thread for a program's answer to a key** (up to 12 ms,
  so the frame after the key would show it): no gain in latency or skipped
  updates on either platform once unchanged frames cost nothing, and on
  Windows it held event handling for up to 20 ms. Removed.

## 4. What is left

To be judged again at the end of this work (xefm#1034), when the backends
are as they will be - reasons above that rest on measurements taken before:

- Android's one buffer a refresh, on a real device: there a frame's GPU work
  is cheap, and posting every frame as it arrives may show the newest one a
  little sooner (the paced one waits for the refresh to start drawing).
  Measure both on hardware.
- A view whose buffers are not taken (a window out of sight, the second
  screen) makes a post wait for a free buffer: 17 ms for the third of three
  posts in the probe above. XeFM Pocket's views share one draw thread, so
  that wait holds up the other windows' frames. Find which windows draw
  while not shown, and whether they should.
- Post effects. Before, the web and Android ran one fragment shader over the
  kept UI surface and the background (Android's is the web's, ported);
  Windows ran Direct2D's built-in effects over a command list of the frame
  and painted scanlines, vignette and roll as fills on top; macOS painted
  those into the UI raster and colors through layer content filters
  (built-in CIFilters only), so every tick of a roll recorded the whole UI
  again and the GPU painted it again. Decided (December 2026):
  - An effect never rewrites the UI's pixels: it is composited over them.
  - The backends look as alike as they can; an effect can be made to reach
    the UI alone, or the background too.
  - Room for effects to come (a CRT's curvature, block noise), but not at a
    cost in performance: where an effect would cost, its variety gives way.
  - macOS: the UI's pixels are made by Core Animation on the GPU, out of the
    app's reach (custom CIFilters are dropped there), and painting them
    ourselves costs 1.4-3.5 times (section 3). So scanlines, vignette and
    roll move to a layer of their own over the UI (below), and an effect on the UI's own
    pixels (curvature, block noise) is drawn within what CoreGraphics does
    while the UI is drawn, or with a built-in CIFilter if one serves - not as
    a post effect.
  - The window, back to front: the **background** (a shader's scene, a
    wallpaper), the **UI**, the **post effect**, and the **foreground**. The
    post effect belongs to the UI's side, so each part may be realized as
    cheaply as a backend can - without a layer where that serves (macOS's
    colour filters on the view, Windows' fills over its kept UI) - and on
    macOS its moving parts are a layer over the UI (Core Animation layers: a
    repeated row, a gradient, a band moved by an animation). The foreground
    pairs with the background and is not limited to effects (something
    crossing in front of the UI, as a scene); it goes over everything,
    post effect included. Its own API is designed apart (`set_foreground`,
    starting as preview); `PostEffect` stays as it is.
  - Settled: no backend draws the UI again for a post effect's overlays -
    macOS and Android give them a layer of their own, Windows and the web
    draw them over a UI bitmap they keep - and all four draw macOS's look
    ([`post_effects.md`](post_effects.md) §4). Flicker is drawn by none
    (macOS never drew it).

- The Windows text shadow's heaviest frames are the ones that bring many new
  runs at once (XeFM's viewer opened the first time: 40 ms) and the one that
  grows its buffer. Kept as an idea, not tried: cap the new runs a frame
  takes and carry the rest to the next frames - a steady frame rate for some
  text shown a few frames late ([`windows_backend.md`](windows_backend.md)
  §3, "The text drop shadow").

- A macOS key reaches the app only at a display refresh in the Tart VM: key
  dispatch clusters at 17 and 34 ms after the last raster's start, whether the
  key is posted with `NSApp.postEvent` (from any thread) or through the window
  server (`CGEventPost`). Outside PuiKit; not yet checked on real hardware.
- Updates closer together than a refresh (16.7 ms) cannot both be shown; they
  make most of the remaining skips.

## 5. Measuring: pitfalls met

- **On macOS, `drawRect_`'s time is a record's, not a raster's.** AppKit's
  context records (`kCGContextTypeDisplayList`); the pixels are made later on
  the GPU. Compare it only with another path that records, or count CPU time
  of the app and WindowServer around it.
- **The Tart guest gives the bench no screen-recording permission**:
  `CGDisplayStreamCreate` returns nothing. Polling the window's own pixels
  (`CGWindowListCreateImage`, two one-pixel columns) took 9 ms a poll and
  tripled WindowServer's CPU time - too coarse and too heavy to time a frame
  to the screen. On real hardware, allow screen recording once and use the
  display stream.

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
