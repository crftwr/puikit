# Accessibility

What a PuiKit window tells the OS's accessibility, which assistive tools, UI
automation and AI agents read. An app does nothing for it, and a widget of its
own is described as well, by what it draws. A widget that knows more than it
draws says so ([below](#a-widget-of-your-own)).

Status: macOS. Windows (UI Automation) and change notifications are still to come
([#336](https://github.com/crftwr/puikit/issues/336)).

## How it is made

The last frame's display list has every text with its place, and the group
markers say which widget drew it. When the OS asks, the list is read into a
tree of nodes (`puikit/_accessibility.py`, which knows no platform), and the
backend turns the nodes into its OS's elements
(`backends/_macos_accessibility.py`).

- **Nothing is built until the OS asks.** Drawing only notes which widget a
  group is of. The tree is made once for each frame that is asked about.
- **An element looks itself up each time.** It is a key into the tree, so a
  client that keeps one reads the present, or is told the element is gone.
- **Only the main thread reads a frame.** An app that asks about itself from
  another thread gets what was read last.

## What is described

| On the screen | Element |
|---|---|
| `Button` | button, with its label or an image's `alt` |
| `Checkbox` | check box, with its label and state |
| `DropDown` | pop-up button, with the option shown |
| `ComboBox` | combo box, with its text; can be written |
| `TextEdit`, `TextArea` | text field or text area, with text and placeholder; can be written and focused |
| a masked `TextEdit` | secure text field; its value is the mask, never the text |
| `ListView`, `TreeView` | list or outline, with a row for each on the screen and which is selected |
| `RadioGroup`, `Tabs` | radio buttons or tabs, with which is on |
| `MenuPopup`, `MenuBar` | menu items, with the shortcut, the check and whether they are enabled |
| texts of any other widget that handles events | a row for each line, which can be pressed |
| other texts | static text |

Any other widget is a group around what it draws, with its class name as the
identifier. Under a modal layer nothing is listed: it cannot be used.

## Acting on it

**Pressing is a click.** The press sends the mouse events of a click to the
element's place, so the widget and the app cannot tell the two apart. The window
can be behind others and does not come forward. The element is looked up again
just before: if it has gone or a dialog has covered it, nothing is clicked.

**Writing is typing.** The text replaces what the field held and `on_change`
is called. A `TextEdit` takes it as one line. A `ComboBox` takes it as accepted
with Enter, and one without `allow_custom` takes only its options.

## A widget of your own

Drawn texts do not say which row is selected, or that two columns are one file
name. A widget that shows such things overrides `accessible()` (@preview):

```python
from puikit import Accessible, AccessiblePart, Rect

class FilePane(Widget):
    def accessible(self):
        return Accessible("list", label=self.path, parts=[
            AccessiblePart(
                Rect(0, i - self.top, float("inf"), 1),  # in the widget's coordinates
                label=f.name, value=f.size_and_date,
                selected=f in self.marked, current=i == self.cursor, key=f.path,
            ) for i, f in self.rows_on_screen()
        ])
```

- **It is asked only when the OS wants to know**, after a frame was drawn. So it
  costs nothing while nobody asks. Answer from the state the last `draw` left.
- **A part is pressed with a click in the middle of its `rect`**, through
  `handle_event` as ever. One with `enabled=False` cannot be pressed.
- **`key` says which thing it is.** A press looks the part up by its key just
  before the click, so give the thing itself (a path), not its position: another
  file that took the row is then not clicked.
- **`selected` is what the widget shows as chosen or marked; `current` is where
  the keyboard is.** The current part is told as the focused element while the
  widget has the focus.
- **Without a `label`, a part is called by the text drawn in its `rect`**, also
  when a child widget drew it. What is drawn outside the parts is told as text.
- Child widgets are described as usual, beside the parts.

A control that is one thing gives a role such as `"button"` or `"checkbox"`
with its `value`, and no parts. The roles are listed at `Accessible` and
`AccessiblePart` in `puikit/_accessibility.py`; one a platform does not know is
taken as a plain group or row. If `accessible()` fails, that is logged and the
widget is described by what it draws.

An app that also runs on PuiKit 1.60 or older imports the two names inside the
method: no older version calls it.

## Known limits

- The current part of a widget without the focus is not told.
- A line of a widget that does not describe itself is its texts joined with a
  space.
- Links in a `MarkdownView` are text, and cannot be pressed.
- A picture with no text beside it is not listed, unless it is a `Button` with
  `alt`. So give an image button its `alt`.
