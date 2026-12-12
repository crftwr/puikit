# Drag & Drop

"Drag and drop" is two unrelated features wearing one name. PuiKit keeps them
separate, because they live on different sides of the process boundary and have
very different backend support.

## Two features

### 1. Intra-app drag — *gesture, not capability*

Dragging **inside** the PuiKit window: a file from one pane to another, a list
reorder, a splitter. This is built entirely on the `MOUSE_DRAG` event stream
every mouse-capable backend already emits (the curses backend parses xterm SGR
mouse reporting; see `puikit/backends/curses_backend.py`). It is a widget/Panel
concern — press, track, hit-test the drop target, release — and needs **no
capability flag**. TUI supports it today; the LogView's drag-select is the
existing proof.

### 2. OS-integrated drag-out — *capability `os_drag_drop`*

Dragging a file **out** of the app onto another application (Finder, an editor).
This requires the app to be an OS drag *source*:

- macOS: a native `NSView` adopting `NSDraggingSource`, calling
  `beginDraggingSessionWithItems:event:source:` with file-URL pasteboard items,
  started from the live `mouseDragged:` event.

A terminal app **cannot** do this. In TUI mode the program is a guest speaking a
byte stream to the terminal emulator; the emulator owns the `NSView`, the window,
and any OS drag session. No escape-sequence vocabulary (xterm/OSC/SGR) lets the
inner program initiate a system file drag. So `os_drag_drop` sits under *System
Integration* alongside the native file dialog and system tray — all need a
native window the terminal denies you — and is `False` for TUI.

This is exactly why XeFM can export files by drag only from its native
backends, never from curses.

## The share sheet (`os_share`)

**@preview** (since 1.58): the call's shape may still change before it is
promised, once the Windows verb has been used for a while and an iOS backend
has tried the anchor.

The third way files leave the app is the platform's share sheet: the user
picks where they go (mail, messages, AirDrop, Nearby Sharing, Quick Share, a
cloud drive). One Panel call carries it:

```python
panel.share_files(paths, anchor=(x, y, w, h))   # -> True if a sheet was shown
```

`anchor` is the base-unit rect of what is being shared (the row under the
cursor) for a sheet that is a popover to point at; `None` centres it. The
sheet is asynchronous: True means it was shown, not that anything was sent.

- **macOS** shows `NSSharingServicePicker` for the file URLs, hanging below
  the anchor in the window in front.
- **Windows** shows the system share sheet through WinRT's
  `DataTransferManager` (`IDataTransferManagerInterop.ShowShareUIForWindow`):
  each path becomes a `StorageFile`, and the window's `DataRequested`
  handler hands them over (`_win32_share.py`). Windows places the sheet
  itself. Explorer's own shell verb, `Windows.ModernShare`, fails with
  "invalid window handle" outside an Explorer view and is not used.
- **Android** sends the app a `share` message; the app starts an
  `ACTION_SEND` (one file) or `ACTION_SEND_MULTIPLE` chooser through its
  FileProvider. The sheet rises from the bottom, so `anchor` is unused.
- **iOS**, when a backend comes, maps onto `UIActivityViewController`, whose
  popover on iPad takes `anchor` as its source rect. That is why the call
  takes a rect, not a point.

Without the capability (every terminal backend, the web backend) the call
returns False and shows nothing. There is no fallback the way drag-out has
one: copying the paths would replace the user's clipboard, and a terminal
has no window to anchor a sheet to. An app offers its Share command only
where `os_share` is supported. `MemoryBackend` records each call in
`backend.shared` as `(paths, anchor)`; a test sets `os_share` in the
backend's profile to pretend.

## Capability mapping

| Backend       | `drag_and_drop` (drop-in) | `os_drag_drop` (drag-out) |
|---------------|---------------------------|---------------------------|
| TUI (curses)  | False                     | False                     |
| GUI-Web       | True (browser-limited)    | False (no OS drag source) |
| GUI-Desktop   | True                      | **True** (NSDraggingSource) |
| Mobile        | inherits Web (False)      | False                     |
| Game          | False                     | False                     |

`MacOSBackend` implements this: its content view adopts `NSDraggingSource` and
`begin_file_drag` starts a real `beginDraggingSessionWithItems:event:source:`
session, one file-URL `NSDraggingItem` per path, imaged with the Finder icon.
The session begins from the live mouse `NSEvent` the view caches on each
`mouseDown:`/`mouseDragged:`, as AppKit requires.

## The intent API

The app issues one intent and never branches on the backend:

```python
# In a file list's drag handler, on a MOUSE_DRAG that leaves the pane:
started = panel.begin_file_drag(
    selected_paths, event,
    operations=("copy", "move"),
    on_complete=lambda op: paths_moved(selected_paths) if op == "move" else None,
)
```

- `Panel.begin_file_drag(paths, event=None, operations=("copy",), on_complete=None) -> bool`
  resolves the capability.
- On `os_drag_drop` backends it delegates to `Backend.begin_file_drag`, which
  starts a real OS drag session and returns `True`.
- On every other backend — TUI especially — it **falls back to copying the
  paths to the clipboard** (newline-joined) and returns `False`. Not a real
  drag, but the idiomatic terminal substitute: the user pastes the path into
  the target app. The curses clipboard bridges via OSC 52.

This keeps the framework contract intact: the app declares "export these files
by drag," and the backend decides how to realize it.

### Copy vs. move

`operations` is the set the source offers — any of `"copy"`, `"move"`, `"link"`.
The destination app chooses one (Finder picks by modifier key / drop target).

The file bytes are always *copied* to the receiver; a move differs only in that
the **source** must then delete the originals. **PuiKit never deletes files.**
Instead the chosen operation is reported back through `on_complete(op)` once the
session ends (`op` is `"copy"` / `"move"` / `"link"`, or `"none"` if cancelled),
and the *app* performs the move and any undo bookkeeping. This keeps the
consequential deletion in the app layer — where xefm's file-manager logic and
undo already live — rather than buried in the framework.

On macOS this rides the view's `draggingSession:sourceOperationMaskForDraggingContext:`
(the offered mask) and `draggingSession:endedAtPoint:operation:` (the result).
The clipboard fallback is copy semantics, so it reports `"copy"`; a terminal
cannot express a cross-app move.

## Dragging out of a window that is not in front

A drag begins on the press. macOS, by convention, spends the click that
activates an application on activation alone — so on a window that has not
declared otherwise, the first press into a background window never reaches the
view, and the drag the user is making does nothing. They let go, click again,
and only that second gesture drags.

An app whose window is made of draggable things asks for the click:

```python
backend = create_backend("gui", style=WindowStyle(takes_first_click=True))
```

The flag is `acceptsFirstMouse:` (see `docs/window_management.md`), macOS-only
in effect — Windows delivers the activating click either way. The cost is that
*every* first click now acts, which is the same bargain Finder makes: clicking
a file in a background window both brings the window forward and selects the
file.

## Drop-in (`drag_and_drop`)

Receiving files/text dropped *onto* the app is the mirror image and is tracked
separately by `drag_and_drop`. GUI backends register the view as a drag
*destination* and deliver a drop as an event; the terminal's only related
behavior is that many emulators paste a dropped file's path as ordinary text
input (arriving as `KEY`/paste, not a positioned drop).

A drop arrives as a positioned `FILE_DROP` event that the Panel routes to the
widget under the drop point. It carries:

- `hints["paths"]`: the dropped files, as local paths.
- `hints["operation"]`: what the user asked for with the platform's drag
  modifiers, or `None` when no modifier was held.
- `modifiers`: the keys held at the drop.

| Platform | Copy | Move | Link (alias / shortcut) |
|---|---|---|---|
| macOS | Option | Command | Command+Option |
| Windows | Ctrl | Shift | Ctrl+Shift, or Alt |

With no modifier the operation is `None`, because the right default depends on
where the files land. Finder and Explorer move within one volume and copy
across volumes, and only the app knows the target directory. While the user
hovers, the cursor badge shows the operation the held keys ask for, and a copy
otherwise. The rules are pure functions in `puikit/backends/_drop_policy.py`.

While the user hovers, the backend also sends a positioned `FILE_DRAG_OVER`
event with the same `paths`, `operation` and `modifiers`. It asks what a drop
at that point would do. The widget under the pointer answers by setting
`hints["effect"]` to `"copy"`, `"move"`, `"link"`, or `"none"` (refuse), and
the cursor badge then shows that answer. For example, a file list that moves
within one volume shows a move for an unmodified drag. If no widget answers,
the badge falls back to the modifier rule above. The event arrives on every
pointer move, so the answer must be cheap, and the event does not ask for a
repaint.

## The file clipboard (`clipboard_files`)

Copy and paste of *files* between applications (Finder's and Explorer's
Copy / Cut / Paste) is drag-out's sibling. The same files leave the app, but
through the clipboard rather than the pointer. Three Panel calls carry it:

```python
panel.set_clipboard_files(paths, cut=False)   # -> True if the OS clipboard now holds them
panel.get_clipboard_files()                   # -> ClipboardFiles(paths, cut) | None
panel.clipboard_change_count()                # -> int | None
```

- **macOS** writes file `NSURL`s and reads them back (file URLs only).
  macOS has no cut for files (Finder moves on Cmd-Opt-V), so `cut` is not
  written and always reads back False.
- **Windows** writes `CF_HDROP` (a `DROPFILES` header and the wide paths,
  double-NUL terminated) plus a registered **"Preferred DropEffect"** DWORD,
  `DROPEFFECT_MOVE` for a cut, exactly as Explorer does. Reading it back
  turns an Explorer Cut into `cut=True`.
- **`clipboard_change_count`** is `changeCount` on macOS and
  `GetClipboardSequenceNumber` on Windows. It changes on every write by any
  application. An app records it right after its own write, and a
  different value later means another application has replaced the
  clipboard.

Without the capability (every terminal backend, and so every Linux setup)
the three calls are no-ops: `False`, `None`, `None`. There is no text
fallback the way drag-out has one. An app that offers a file clipboard keeps
its own in any case, and the OS clipboard is only the bridge to other
applications. Writing paths as text would silently replace whatever text the
user had copied.

`MemoryBackend` keeps a process-local file clipboard with a counter (and
plain text replaces it), so an app's tests can play "another application"
by writing to it.

