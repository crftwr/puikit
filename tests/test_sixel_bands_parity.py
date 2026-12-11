"""The numpy and pure-Python _sixel_bands paths give the same bands (#115).

_sixel_bands picks its path by whether numpy imports, so on any one machine
every other sixel test runs only one of them: Windows always has numpy, a
plain macOS/Linux dev install never does. This drives both in one process,
hiding numpy with ``sys.modules["numpy"] = None``, and compares them on the
shapes most likely to diverge.
"""

import random
import sys

import pytest

np = pytest.importorskip("numpy")

from puikit.backends import _terminal_graphics as tg  # noqa: E402


def _bands(raw, width, height, *, numpy):
    saved = sys.modules.get("numpy")
    if not numpy:
        sys.modules["numpy"] = None          # `import numpy` raises ImportError
    try:
        return [(top, {int(k): bytes(v) for k, v in band.items()})
                for top, band in tg._sixel_bands(raw, width, height)]
    finally:
        if saved is not None:
            sys.modules["numpy"] = saved
        else:
            sys.modules.pop("numpy", None)


def _random(width, height, colors, seed):
    rng = random.Random(seed)
    return bytes(rng.randrange(colors) for _ in range(width * height))


CASES = {
    "height-multiple-of-6": (40, 24, _random(40, 24, 16, 1)),
    "height-not-multiple-of-6": (37, 23, _random(37, 23, 64, 2)),
    "short-final-band-of-one-row": (20, 13, _random(20, 13, 8, 3)),
    "single-colour": (30, 12, bytes([7]) * (30 * 12)),
    "near-256-colours": (256, 6, bytes(i % 250 for i in range(256 * 6))),
    "all-256-colours": (64, 24, _random(64, 24, 256, 4)),
    "width-1": (1, 17, _random(1, 17, 5, 5)),
    "height-1": (50, 1, _random(50, 1, 12, 6)),
    "index-above-63": (16, 8, bytes(200 + (i % 50) for i in range(16 * 8))),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_numpy_and_python_paths_match(name):
    width, height, raw = CASES[name]
    fast = _bands(raw, width, height, numpy=True)
    slow = _bands(raw, width, height, numpy=False)
    assert fast == slow


def test_the_python_path_really_ran_without_numpy():
    # Guard the guard: if hiding numpy stopped working, both sides would take
    # the numpy path and the parity test above would prove nothing.
    raw = _random(10, 6, 4, 7)
    sys.modules["numpy"] = None
    try:
        with pytest.raises(ImportError):
            import numpy  # noqa: F401
        assert _bands(raw, 10, 6, numpy=False)
    finally:
        sys.modules["numpy"] = np
