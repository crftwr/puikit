# Accessibility

What a PuiKit window tells the OS's accessibility, which assistive tools, UI
automation and AI agents read. An app does nothing for it, and a widget of its
own is described as well.

Status: macOS. Windows (UI Automation), a public way for a widget to describe
itself, and change notifications are still to come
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
| texts of a widget that handles events | a row for each line, which can be pressed |
| `Tabs`, `MenuBar` | a row for each tab or title |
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

## Known limits

- What is only drawn is not told: the row under the cursor, what is selected,
  which pane is active.
- A row is the texts on one line, so columns are joined with a space.
- Links in a `MarkdownView` are text, and cannot be pressed.
- A picture with no text beside it is not listed, unless it is a `Button` with
  `alt`. So give an image button its `alt`.
