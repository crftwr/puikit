"""Text split into lines at any line break, not only "\\n" (#217).

A string with Windows line ends split at "\\n" alone leaves a "\\r" on each
line, and a one-line draw then gets a line break: DirectWrite starts a new
line there even in a NO_WRAP layout, and on the terminal backends a bare CR
moves the cursor.
"""

import dataclasses

import pytest

from puikit.text import _split_lines
from puikit.widgets import TextBlock
from puikit.widgets.markdown_view import parse_markdown
from puikit.widgets.message_box import MessageBox


@pytest.mark.parametrize("text, lines", [
    ("a\r\nb", ["a", "b"]),
    ("a\rb\nc", ["a", "b", "c"]),
    ("a\r\n\r\nb", ["a", "", "b"]),
    ("a\n", ["a", ""]),                       # shaped like str.split("\n")
    ("", [""]),
    ("a\x0bb\x0cc\x85d e f", list("abcdef")),
    ("a\x1cb", ["a\x1cb"]),                   # not a break, unlike splitlines
])
def test_split_lines(text, lines):
    assert _split_lines(text) == lines


def test_split_lines_matches_split_on_plain_text():
    for text in ["", "one", "one\ntwo", "one\n\ntwo\n", "\n"]:
        assert _split_lines(text) == text.split("\n")


def test_text_block_lines_drop_carriage_returns():
    assert TextBlock("first\r\nsecond\r\n").lines == ["first", "second", ""]


def test_message_box_lines_drop_carriage_returns():
    box = MessageBox("Delete this?\r\nIt cannot be undone.")
    assert box._lines() == ["Delete this?", "It cannot be undone."]


def _plain(sems):
    return [dataclasses.astuple(s) if dataclasses.is_dataclass(s) else repr(s)
            for s in sems]


def test_markdown_crlf_parses_like_lf():
    lf = ("# Title\n\npara one\nline two\n\n```\ncode  \nx\n```\n\n"
          "| a | b |\n|---|---|\n| 1 | 2 |\n")
    assert _plain(parse_markdown(lf.replace("\n", "\r\n"))) == _plain(parse_markdown(lf))
    assert _plain(parse_markdown(lf.replace("\n", "\r"))) == _plain(parse_markdown(lf))
