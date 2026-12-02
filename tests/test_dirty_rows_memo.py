"""_dirty_rows: a list split once is reused as the next frame's old list, and
a view whose rows mostly changed is drawn whole (xefm#1034)."""
from puikit.backends import _dirty_rows as dr


def _text(y, s):
    return ("text", 0.0, float(y), s)


def test_the_next_frame_reuses_the_last_split_and_agrees_with_a_fresh_one(monkeypatch):
    a = [_text(0, "a"), _text(1, "b"), _text(2, "c")]
    b = [_text(0, "a"), _text(1, "B"), _text(2, "c")]
    c = [_text(0, "A"), _text(1, "B"), _text(2, "c")]
    assert dr.changed_rows(a, b) == [(1, 2)]
    calls = []
    real = dr.bands_of
    monkeypatch.setattr(dr, "bands_of", lambda cmds: calls.append(cmds) or real(cmds))
    assert dr.changed_rows(b, c) == [(0, 1)]
    assert calls == [c]                      # b came from the last call
    assert dr.changed_rows(a, c) == [(0, 2)]  # another old list is split afresh
    assert calls == [c, a, c]


def test_mostly():
    assert dr.mostly([(0, 40)], 48)
    assert not dr.mostly([(0, 10), (20, 30)], 48)
