"""WebBackend tests that run without a browser.

The transport round-trip uses a tiny hand-rolled WebSocket client (a raw socket
+ the RFC 6455 handshake and masked framing) so the server's hand-rolled framing
is exercised both ways, headless.
"""

import base64
import dataclasses
import hashlib
import json
import os
import socket
import struct
import time

import pytest

from puikit import Font, FontSlant, FontWeight, Panel, Style, TextAttribute
from puikit.backends import create_backend
from puikit.backends import _ttf, web_backend
from puikit.backends._web_server import WebServer
from puikit.backends.web_backend import (
    PROFILE_WEB,
    WebBackend,
    _css_color,
    translate_key,
)
from puikit.event import EventType
from puikit.widgets import Button, Label

_FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "puikit", "fonts")


# --- TrueType metrics reader ------------------------------------------------


def test_ttf_mono_is_fixed_advance():
    mono = _ttf.load(os.path.join(_FONT_DIR, "NotoSansMono-Regular.ttf"))
    advances = {round(mono.advance(ord(c)), 6) for c in "MilW10@.,;xyz"}
    assert len(advances) == 1  # every glyph shares one advance -> monospaced
    assert mono.units_per_em > 0
    assert mono.line_height > 1.0  # ascent + descent + gap, in em


def test_ttf_proportional_varies():
    sans = _ttf.load(os.path.join(_FONT_DIR, "NotoSans-Regular.ttf"))
    assert sans.advance(ord("i")) < sans.advance(ord("W"))
    # A summed run equals the sum of its glyph advances (no kerning).
    total = sans.advance(ord("H")) + sans.advance(ord("i"))
    assert sans.advance_text("Hi") == pytest.approx(total)


def test_ttf_cache_returns_same_object():
    a = _ttf.load(os.path.join(_FONT_DIR, "NotoSans-Bold.ttf"))
    b = _ttf.load(os.path.join(_FONT_DIR, "NotoSans-Bold.ttf"))
    assert a is b


# --- measurement seam -------------------------------------------------------


def _backend() -> WebBackend:
    b = WebBackend(open_browser=False)
    b._canvas_px = (800, 600)  # pretend a tab connected at 800x600 CSS px
    return b


def test_grid_font_measures_in_whole_columns():
    b = _backend()
    assert b.measure_text("Hello") == pytest.approx(5.0)
    assert b.measure_text("") == pytest.approx(0.0)
    # The base grid font is exactly one base unit tall by definition.
    assert b.measure_line_height() == pytest.approx(1.0)
    fm = b.font_metrics()
    assert fm.ascent + fm.descent == pytest.approx(1.0)
    assert fm.ascent > 0 and fm.descent > 0


def test_proportional_narrower_than_grid():
    b = _backend()
    prop = Style(font=Font())  # proportional UI face
    assert b.measure_text("Hello", prop) < b.measure_text("Hello")


def test_measure_scales_with_font_size():
    b = _backend()
    small = Style(font=Font(size=10))
    big = Style(font=Font(size=20))
    assert b.measure_text("Widgets", big) == pytest.approx(
        2 * b.measure_text("Widgets", small), rel=1e-3
    )
    assert b.measure_font_size(big) == 20


def test_missing_glyphs_measured_by_em_width():
    # A glyph NO bundled face has (an astral emoji) is measured by its em width —
    # the browser draws it from an OS fallback whose advance Python can't see, so
    # ~1 em for a wide glyph is the estimate. (CJK is no longer "missing": it is
    # measured exactly from the bundled Noto CJK face — see test_cjk_fonts.)
    # Proportional style, since a grid-aligned font measures in whole columns.
    b = _backend()
    prop = Style(font=Font(size=14.0, monospace=False))
    face = b._face(prop)
    one_em = face.px / b._base_w
    emoji = "\U0001F600"  # 😀 — in neither the Latin nor the CJK faces
    assert not any(t.has_glyph(ord(emoji)) for t in face.tables)
    assert b.measure_text(emoji, prop) == pytest.approx(one_em)  # em-width estimate


def test_measurement_is_cached():
    # Proportional per-character measurement is pure Python here, and a wrapping
    # widget re-measures every render; the cache keeps repeated frames cheap.
    # (Grid text measures by column and skips this cache.)
    b = _backend()
    prop = Style(font=Font(size=14.0, monospace=False))
    b._measure_cache.clear()
    first = b.measure_text("日本語のテキスト", prop)
    assert b._measure_cache  # populated
    again = b.measure_text("日本語のテキスト", prop)
    assert again == first  # served from cache, identical
    # A different face (bold) is a distinct cache key, not a collision.
    bold = b.measure_text("日本語のテキスト",
                          Style(font=Font(size=14.0, monospace=False), attr=TextAttribute.BOLD))
    assert isinstance(bold, float)


def test_geometry_from_canvas_size():
    b = _backend()
    bw, bh = b.base_pixel_size
    assert b.size == (int(800 / bw), int(600 / bh))
    assert b.size_units[0] == pytest.approx(800 / bw)
    # Before a tab connects, the seed size is reported.
    fresh = WebBackend(width=42, height=13, open_browser=False)
    assert fresh.size == (42, 13)


# --- keyboard contract ------------------------------------------------------


def _key(key, **mods):
    e = translate_key(key, mods)
    return None if e is None else (e.key, e.char, e.modifiers)


def test_translate_key_letters_keep_case_rule():
    assert _key("a") == ("a", "a", frozenset())
    # Shift+A: key lowercased, Shift kept (distinct from plain "a").
    assert _key("A", shift=True) == ("a", "A", frozenset({"shift"}))


def test_translate_key_shifted_symbol_drops_shift():
    # Shift+1 -> "!": the glyph is the identity and Shift is dropped.
    assert _key("!", shift=True) == ("!", "!", frozenset())


def test_translate_key_named_and_modifiers():
    assert _key("ArrowUp") == ("up", None, frozenset())
    assert _key("Enter") == ("enter", None, frozenset())
    assert _key("F5") == ("f5", None, frozenset())
    assert _key("ContextMenu") == ("apps", None, frozenset())
    assert _key("ContextMenu", shift=True) == ("apps", None, frozenset({"shift"}))
    assert _key(" ") == ("space", " ", frozenset())
    # Meta maps to the "cmd" command modifier (matching the macOS backend).
    assert _key("c", meta=True) == ("c", "c", frozenset({"cmd"}))
    assert _key("c", ctrl=True) == ("c", "c", frozenset({"ctrl"}))


def test_translate_key_ideographic_space_is_a_glyph():
    # Not isprintable(), but typed text (xefm#508) — and not the "space" key.
    assert _key("\u3000") == ("\u3000", "\u3000", frozenset())


def test_translate_key_ignores_bare_modifiers():
    assert translate_key("Shift", {"shift": True}) is None
    assert translate_key("Meta", {"meta": True}) is None


# --- mouse events -----------------------------------------------------------


def test_mouse_down_up_move_drag():
    b = _backend()
    bw, bh = b.base_pixel_size
    down = b._mouse_event({"kind": "down", "x": 2 * bw, "y": 3 * bh, "button": "left", "mods": {}})
    assert down.type is EventType.MOUSE_DOWN
    assert down.x == pytest.approx(2.0) and down.y == pytest.approx(3.0)
    # A move while a button is held is a drag; released, it is a plain move.
    drag = b._mouse_event({"kind": "move", "x": 0, "y": 0, "mods": {}})
    assert drag.type is EventType.MOUSE_DRAG
    b._mouse_event({"kind": "up", "x": 0, "y": 0, "button": "left", "mods": {}})
    move = b._mouse_event({"kind": "move", "x": 0, "y": 0, "mods": {}})
    assert move.type is EventType.MOUSE_MOVE


def test_mouse_cancel_ends_the_press_without_a_click():
    # A touch that turned into a scroll: the press ends off the window,
    # flagged, so the Panel fires no click and no drag follows.
    from puikit import Panel
    from puikit.widgets import Widget

    b = _backend()
    seen = []

    class Probe(Widget):
        def draw(self, ctx):
            pass

        def handle_event(self, event):
            seen.append((event.type, event.hints.get("cancel")))
            return True

    panel = Panel(b)
    panel.add(Probe(), x=0, y=0, w=10, h=5)
    bw, bh = b.base_pixel_size
    panel.dispatch_event(b._mouse_event({"kind": "down", "x": 2 * bw, "y": 2 * bh,
                                         "button": "left", "mods": {}}))
    up = b._mouse_event({"kind": "cancel", "mods": {}})
    assert up.type is EventType.MOUSE_UP and up.hints == {"cancel": True}
    panel.dispatch_event(up)
    assert (EventType.MOUSE_CLICK, None) not in seen
    assert (EventType.MOUSE_UP, True) in seen
    assert b._mouse_event({"kind": "move", "x": 0, "y": 0, "mods": {}}).type is EventType.MOUSE_MOVE
    assert b._mouse_event({"kind": "cancel", "mods": {}}) is None   # nothing held


def test_mouse_scroll_direction_and_units():
    b = _backend()
    down = b._mouse_event({"kind": "scroll", "x": 0, "y": 0, "dy": 10, "mods": {}})
    up = b._mouse_event({"kind": "scroll", "x": 0, "y": 0, "dy": -10, "mods": {}})
    assert down.scroll == -1 and up.scroll == 1  # browser deltaY is +down
    assert down.hints["scroll_units"] < 0 < up.hints["scroll_units"]


# --- capability profile -----------------------------------------------------


def test_profile_is_web_gui_with_v1_overrides():
    caps = PROFILE_WEB
    assert caps.supports("pixel_layout")
    assert caps.supports("fonts") and caps.supports("proportional_text")
    assert caps.supports("vector_shapes") and caps.supports("images")
    assert caps.supports("transparency") and caps.supports("shadow")
    assert caps.supports("hover") and caps.supports("pointer_shape")
    assert caps.supports("ime")  # composition via a hidden page <input>
    # Deferred axes are advertised off so the Panel substitutes its fallbacks.
    assert not caps.supports("animation")
    assert caps.supports("animation_ticks")
    assert not caps.supports("icons")


def test_shader_background_capability_and_message():
    from puikit.background import Shader

    b = _backend()

    class FakeServer:
        def __init__(self):
            self.msgs = []

        def send(self, text):
            self.msgs.append(json.loads(text))
            return True

    b._server = FakeServer()
    assert b.capabilities.supports("background_shader")
    assert b.has_wallpaper is False
    sh = Shader(source="msl", source_glsl="vec4 puikit_bg_fragment(vec2 p){return vec4(1.0);}",
                ink=(90, 140, 200), backdrop=(12, 14, 20), speed=2.0, opacity=0.7)
    b.set_background(sh)
    assert b.has_wallpaper is True
    msg = [m for m in b._server.msgs if m.get("type") == "background"][-1]
    assert msg["kind"] == "shader"
    assert msg["source"].startswith("#version 300 es")  # GLSL ES 3.00 prelude prepended
    assert msg["speed"] == 2.0
    assert msg["idle"] == "freeze"                       # Shader's default rest
    assert msg["adaptive_scale"] is True                 # measured by default
    assert msg["ink"][0] == pytest.approx(90 / 255)
    b.set_background(dataclasses.replace(sh, adaptive_scale=False))
    assert [m for m in b._server.msgs if m.get("type") == "background"][-1]["adaptive_scale"] is False
    # A scene with no web (GLSL) translation clears — nothing to render on web.
    b.set_background(Shader(source="msl", source_hlsl="hlsl"))
    assert b.has_wallpaper is False
    assert b._server.msgs[-1]["kind"] == "none"


def test_post_effect_capability_and_message():
    from puikit.posteffect import CRT

    b = _backend()

    class FakeServer:
        def __init__(self):
            self.msgs = []

        def send(self, text):
            self.msgs.append(json.loads(text))
            return True

    b._server = FakeServer()
    assert b.capabilities.supports("post_effects")
    b.set_post_effect(CRT)
    msg = [m for m in b._server.msgs if m.get("type") == "posteffect"][-1]
    assert msg["on"] is True
    assert msg["bloom"] == CRT.bloom and msg["scanline"] == CRT.scanline
    assert msg["glow"] == CRT.glow and msg["roll"] == CRT.roll
    # Reduced motion drops the self-driven fields (roll / flicker).
    b.set_reduced_motion(True)
    msg = [m for m in b._server.msgs if m.get("type") == "posteffect"][-1]
    assert msg["roll"] == 0.0 and msg["flicker"] == 0.0
    b.set_reduced_motion(False)
    # A tint carries through; clearing sends on:False.
    b.set_post_effect(CRT.with_tint((51, 245, 121)))
    assert b._server.msgs[-1]["tint"] == [51, 245, 121]
    b.set_post_effect(None)
    assert b._server.msgs[-1] == {"type": "posteffect", "on": False}


def test_surface_opacity_dissolves_base_but_not_overlays():
    b = _backend()
    b.set_surface_opacity(0.3)
    b.clear()
    b.fill_rect(0, 0, 10, 2, Style(bg=(50, 60, 70)))       # base surface -> dissolves
    b.begin_group("dlg", None, opaque=True)
    b.fill_rect(0, 0, 10, 2, Style(bg=(50, 60, 70)))       # opaque overlay -> solid
    b.end_group("dlg")
    fills = [o for o in b._serialize(b._back) if o[0] == "fill"]
    assert fills[0][-1].endswith("0.300)")   # surface fill translucent
    assert fills[1][-1].endswith("1.000)")   # overlay fill opaque


def test_factory_aliases():
    for name in ("web", "webbrowser", "browser"):
        b = create_backend(name, open_browser=False)
        assert isinstance(b, WebBackend)


# --- frame serialization ----------------------------------------------------


def _ops_after(draw):
    b = _backend()
    b.clear()
    draw(b)
    return b._serialize(b._back)


def test_serialize_fill_and_text_to_pixels():
    b = _backend()
    bw, bh = b.base_pixel_size
    b.clear()
    b.fill_rect(0, 0, 10, 2, Style(bg=(10, 20, 30)))
    b.draw_text(1, 1, "Hi", Style(fg=(255, 0, 0)))
    ops = b._serialize(b._back)
    # Pixels go out rounded to 1/100 (a full float repr bloated the frame).
    assert ops[0] == ["fill", 0.0, 0.0, round(10 * bw, 2), round(2 * bh, 2), "rgba(10,20,30,1.000)"]
    # Default style is grid-aligned -> a gtext op; "Hi" is one primary-font cell.
    text = ops[-1]
    assert text[0] == "gtext"
    assert text[2] == "rgba(255,0,0,1.000)"          # fg color
    assert text[6] == pytest.approx(1 * bw)          # run x in px
    cells = text[-1]
    assert len(cells) == 1 and cells[0][0] == "Hi"
    assert cells[0][1] == pytest.approx(1 * bw)      # cell x at column 1
    assert all(round(v, 2) == v for v in text[6:8])  # pixels to 1/100


def test_frame_json_keeps_each_commands_ops_and_matches_dumping_them():
    """present() writes a frame from each command's JSON kept between frames
    (_serialize_json, xefm#1034): the text is what dumping the ops writes,
    the same again from the memo, and new once the base unit changes."""
    from puikit import Font
    b = _backend()

    def draw():
        b.clear()
        b.fill_rect(0, 0, 10, 2, Style(bg=(10, 20, 30)))
        b.draw_text(1, 1, "Hi あ", Style(fg=(255, 0, 0)))
        b.draw_text(1, 2, "sans", Style(fg=(1, 2, 3), font=Font(monospace=False)))
        b.draw_box(0, 0, 5, 3, hints={"fill": True}, style=Style(bg=(4, 5, 6)))   # a dict: not kept
        b.draw_scrollbar(9, 0, 3, 0.2, 0.5, Style())
        return b._back
    frame = draw()
    want = json.dumps(b._serialize(frame), separators=(",", ":"))
    assert b._serialize_json(frame) == want
    assert b._serialize_json(draw()) == want                 # from the memo
    assert len(b._ser_memo) == 4                             # all but the box
    msg = json.loads(b._frame_json({"type": "frame", "w": 1.0, "h": 2.0}, want))
    assert msg["type"] == "frame" and msg["ops"] == json.loads(want)
    b._base_w *= 2                                           # what the ops depend on
    frame = draw()
    assert b._serialize_json(frame) == json.dumps(b._serialize(frame), separators=(",", ":"))
    assert b._serialize_json(frame) != want


def test_a_frame_goes_as_pieces_the_page_keeps_and_a_moved_row_is_the_same_piece():
    """A frame is a list of pieces the page keeps (_frame_parts, xefm#1034):
    put together it is what serializing the frame gives, a row that moved is
    the same piece placed lower (nothing defined again), a command that
    cannot be a key goes as the frame's own piece, and a new base unit
    starts the pieces over."""
    b = _backend()
    server = _FakeServer()
    b._server = server
    defs = []
    real_take = server.pieces.take

    def take(msg):
        if msg.get("type") == "defs":
            defs.append(msg)
        return real_take(msg)
    server.pieces.take = take

    def frame(rows):
        b.clear()
        for y, text in rows:
            b.fill_rect(0, y, 10, 1, Style(bg=(10, 20, 30)))
            b.draw_text(1, y, text, Style(fg=(255, 0, 0)))
        b.draw_box(0, 0, 5, 3, hints={"fill": True}, style=Style(bg=(4, 5, 6)))
        display = list(b._back)
        b.present()
        return display, server.sent[-1]

    def same(display, sent):
        want = b._serialize(display)
        got = sent["ops"]
        assert len(got) == len(want)
        for g, w in zip(got, want):
            assert g[0] == w[0]
            for a, c in zip(g, w):
                if isinstance(a, float):
                    assert abs(a - c) <= 0.011
                else:
                    assert a == c
    display, sent = frame([(0, "alpha"), (1, "beta"), (2, "gamma")])
    same(display, sent)
    # The three rows' fills are one piece, row-relative; the texts are three.
    assert defs[-1]["reset"] is True and len(defs[-1]["defs"]) == 4
    n = len(defs)
    display, sent = frame([(1, "alpha"), (2, "beta"), (3, "gamma")])  # scrolled down a row
    same(display, sent)
    assert len(defs) == n                    # nothing new to define
    assert sent["tdefs"]                     # the box, a dict of hints: the frame's own
    b._base_h *= 1.5
    display, sent = frame([(1, "alpha")])
    same(display, sent)
    assert defs[-1]["reset"] is True


def test_serialize_reverse_swaps_and_dim_alpha():
    ops = _ops_after(
        lambda b: b.draw_text(0, 0, "x", Style(fg=(255, 255, 255), bg=(0, 0, 0),
                                               attr=TextAttribute.REVERSE))
    )
    # Reverse: the background band is painted with the original fg (white).
    fill = [o for o in ops if o[0] == "fill"][0]
    assert fill[-1] == "rgba(255,255,255,1.000)"
    dim = _ops_after(lambda b: b.draw_text(0, 0, "x", Style(fg=(200, 200, 200),
                                                            attr=TextAttribute.DIM)))
    # Grid gtext op: [., font, color, baseline, ...]; color at index 2.
    assert dim[-1][2].endswith("0.550)")  # dimmed foreground alpha


def test_serialize_vector_faces():
    checks = _ops_after(lambda b: b.draw_check(0, 0, 2, 1, Style(fg=(1, 2, 3))))
    assert checks[0][0] == "check"
    chevrons = _ops_after(lambda b: b.draw_chevron(0, 0, 2, 1, True, Style(fg=(1, 2, 3))))
    assert chevrons[0][0] == "chevron" and chevrons[0][-2] is True
    rrect = _ops_after(lambda b: b.draw_round_rect(0, 0, 4, 2, 3.0,
                                                   Style(bg=(9, 9, 9)), hints={"fill": True}))
    assert rrect[0][0] == "rrect" and rrect[0][5] == 3.0


def test_serialize_shadow_radius_passthrough():
    # A bare modal (square draw_box panel) casts with radius=None -> the client
    # must draw a SQUARE silhouette, not a pill (draw_shadow's contract), so the
    # op carries None; a rounded panel passes a real radius through unchanged.
    square = _ops_after(lambda b: b.draw_shadow(0, 0, 20, 8))
    assert square[0][0] == "shadow" and square[0][5] is None
    rounded = _ops_after(lambda b: b.draw_shadow(0, 0, 20, 8, radius=8.0))
    assert rounded[0][5] == 8.0


def test_serialize_clip_pair_and_scrollbar():
    ops = _ops_after(lambda b: (b.push_clip(0, 0, 4, 4), b.pop_clip()))
    assert ops[0][0] == "clip" and ops[1][0] == "unclip"
    sb = _ops_after(lambda b: b.draw_scrollbar(0, 0, 10, 0.5, 0.3))
    assert sb[0][0] == "sbar" and sb[0][-1] == "vertical"


def test_panel_render_sends_a_frame():
    b = _backend()

    b._server = _FakeServer()
    panel = Panel(b)
    panel.add(Label("Hi"), x=0, y=0, w=10, h=1)
    panel.add(Button("OK"), x=0, y=2, w=8, h=1)
    panel.render()
    frame = b._server.sent[-1]
    assert frame["type"] == "frame"
    assert isinstance(frame["ops"], list) and frame["ops"]
    # The frame carries the CSS size it was laid out for, so the client can size
    # its backing store to the frame (not the live window) and avoid a resize
    # black flash.
    assert frame["w"] == pytest.approx(800) and frame["h"] == pytest.approx(600)


def _drain_queue(b):
    import queue as _q
    out = []
    while True:
        try:
            out.append(b._queue.get_nowait())
        except _q.Empty:
            return out


def test_ime_preedit_and_commit_events():
    from puikit.backends.web_backend import _TICK  # noqa: F401 (ensure import path)

    b = _backend()
    b._on_message('{"type":"ime_preedit","text":"にほん","caret":3}')
    b._on_message('{"type":"ime_commit","text":"日本"}')
    events = _drain_queue(b)
    # preedit event, a clearing preedit, then one KEY per committed character.
    assert events[0].type is EventType.IME_COMPOSITION
    assert events[0].hints["preedit"] == "にほん"
    assert events[1].type is EventType.IME_COMPOSITION and events[1].hints["preedit"] == ""
    assert [e.char for e in events[2:]] == ["日", "本"]
    assert all(e.type is EventType.KEY for e in events[2:])


def test_resize_fires_on_any_pixel_change():
    b = WebBackend(open_browser=False)
    b._awaiting_connect = True                           # open() waiting
    b._on_message('{"type":"resize","w":800,"h":600}')  # first = connect, no event
    b._awaiting_connect = False
    assert _drain_queue(b) == []
    b._on_message('{"type":"resize","w":801,"h":600}')  # sub-cell change still repaints
    events = _drain_queue(b)
    assert len(events) == 1 and events[0].type is EventType.RESIZE


def test_a_first_size_after_open_gave_up_is_a_resize():
    # open() renders for the seed size once it stops waiting (a page opened
    # late, a View whose screen was off); the real size must then repaint.
    b = WebBackend(open_browser=False)
    b._on_message('{"type":"resize","w":800,"h":600}')
    events = _drain_queue(b)
    assert len(events) == 1 and events[0].type is EventType.RESIZE


def test_drain_coalesces_ticks():
    from puikit.backends.web_backend import _TICK
    from puikit.event import Event

    b = WebBackend(open_browser=False)
    ran = {"ticks": 0, "events": 0}
    b.request_animation_ticks(lambda: (ran.__setitem__("ticks", ran["ticks"] + 1) or True))
    for _ in range(5):
        b._queue.put(_TICK)
    b._queue.put(Event(EventType.KEY, key="a"))
    for _ in range(5):
        b._queue.put(_TICK)
    first = b._queue.get_nowait()
    b._drain(first, lambda e: ran.__setitem__("events", ran["events"] + 1))
    b._stop_ticker()
    # Ten queued ticks collapse to a single re-render; the event is still handled.
    assert ran["ticks"] == 1 and ran["events"] == 1


def test_css_color_rgb_and_rgba():
    assert _css_color((1, 2, 3)) == "rgba(1,2,3,1.000)"
    assert _css_color((1, 2, 3, 128)).endswith("0.502)")
    assert _css_color(None) is None


# --- transport round-trip (real socket, hand-rolled WS client) --------------

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_connect(port):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(b"0123456789abcdef").decode()
    s.sendall(
        f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
    )
    resp = b""
    while b"\r\n\r\n" not in resp:
        resp += s.recv(1024)
    assert b"101" in resp.split(b"\r\n")[0]
    expect = base64.b64encode(hashlib.sha1((key + _WS_MAGIC).encode()).digest()).decode()
    assert expect.encode() in resp
    return s


def _ws_send_text(s, text):
    payload = text.encode()
    mask = b"\x1a\x2b\x3c\x4d"
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    header = bytearray([0x81, 0x80 | len(payload)])  # FIN+text, MASK set, short len
    s.sendall(bytes(header) + mask + masked)


def _ws_recv_text(s):
    b1 = s.recv(1)
    b2 = s.recv(1)[0]
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack(">H", s.recv(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", s.recv(8))[0]
    data = b""
    while len(data) < length:
        data += s.recv(length - len(data))
    return data.decode()


def test_transport_handshake_and_roundtrip():
    received = []
    connected = []
    server = WebServer(
        asset_dir="/nonexistent",
        font_dir="/nonexistent",
        on_message=received.append,
        on_connect=lambda: connected.append(True),
    )
    port = server.start()
    try:
        s = _ws_connect(port)
        # Give the server thread a moment to register the connection.
        for _ in range(50):
            if connected:
                break
            time.sleep(0.02)
        assert connected

        # client -> server (masked)
        _ws_send_text(s, json.dumps({"type": "resize", "w": 640, "h": 480}))
        for _ in range(50):
            if received:
                break
            time.sleep(0.02)
        assert received and json.loads(received[0])["w"] == 640

        # server -> client (unmasked)
        assert server.send(json.dumps({"type": "frame", "ops": []}))
        msg = json.loads(_ws_recv_text(s))
        assert msg["type"] == "frame"
        s.close()
    finally:
        server.close()


def test_a_page_that_has_not_drawn_its_frame_is_sent_only_the_newest_after_it():
    """The UI thread never waits on the socket: frames go from a sender
    thread, at most two on their way. Frames made while the page has not said
    it drew the last one replace each other; other messages all go, in
    order, without waiting for the page."""
    connected = []
    server = WebServer("/nonexistent", "/nonexistent", lambda m: None, lambda: connected.append(True))
    port = server.start()
    try:
        s = _ws_connect(port)
        for _ in range(50):
            if connected:
                break
            time.sleep(0.02)
        for n in (1, 2):                                          # two on their way
            assert server.send_frame('{"type":"frame","n":%d}' % n)
            assert json.loads(_ws_recv_text(s))["n"] == n
        for n in (3, 4, 5):
            server.send_frame('{"type":"frame","n":%d}' % n)
        server.send('{"type":"cursor","shape":"text"}')
        assert json.loads(_ws_recv_text(s))["type"] == "cursor"   # not held for the page
        s.settimeout(0.3)
        with pytest.raises(socket.timeout):
            _ws_recv_text(s)                                      # 3-5 wait for "drawn"
        s.settimeout(5)
        _ws_send_text(s, '{"type":"drawn"}')
        assert json.loads(_ws_recv_text(s))["n"] == 5             # only the newest
        s.close()
    finally:
        server.close()


def test_a_zero_delay_call_runs_behind_the_input_queued_before_it():
    """call_later(0) - Panel's frame put off behind input - is queued with the
    events, not left for the next 30 Hz animation tick (xefm#1034)."""
    from puikit import Event
    b = WebBackend()
    log = []

    def handler(e):
        log.append(e.key)
        if e.key == "a":
            b.call_later(0, lambda: log.append("later"))
            assert b.input_pending()                # b, later in this batch
    b._queue.put(Event(EventType.KEY, key="b"))
    b._drain(Event(EventType.KEY, key="a"), handler)
    b._drain(b._queue.get_nowait(), handler)
    assert log == ["a", "b", "later"]


def test_a_delayed_call_arrives_from_a_timer_and_can_be_cancelled():
    b = WebBackend()
    log = []
    b.call_later(0.02, lambda: log.append("late"))
    cancel = b.call_later(0.02, lambda: log.append("never"))
    cancel()
    time.sleep(0.1)
    while not b._queue.empty():
        b._drain(b._queue.get_nowait(), lambda e: None)
    assert log == ["late"]


def test_gtext_breaks_out_glyphs_that_do_not_advance_one_column():
    # A gtext cell is one fillText, so the browser lays it out at the font's own
    # advances: every glyph batched into a cell must advance exactly one base
    # unit, or it slides the rest of the cell off the column grid. Two ways a
    # single-column glyph fails that, and both must be broken out.
    b = _backend()
    bw = b.base_pixel_size[0]

    def cells(text):
        ops = _ops_after(lambda bk: bk.draw_text(0, 0, text, Style(fg=(1, 2, 3))))
        gtext = [o for o in ops if o[0] == "gtext"][0]
        return [(c[0], round(c[1] / bw)) for c in gtext[-1]]

    # Not covered by the primary face -> browser fallback draws it at its own
    # advance. Everything after it must still start on its own column.
    assert cells("Deselected: ♡aaa") == [
        ("Deselected: ", 0), ("♡", 12), ("aaa", 13),
    ]
    # Covered by the primary face but double-advance, and East-Asian-Ambiguous
    # so display_width calls it one column: the case a coverage-only test misses.
    assert b._face(Style()).tables[0].has_glyph(0x25B6)
    assert cells("cols ▶ after") == [("cols ", 0), ("▶", 5), (" after", 6)]
    # Wide CJK keeps its two columns; Latin either side stays batched.
    assert cells("a漢b") == [("a", 0), ("漢", 1), ("b", 3)]
    # Pure ASCII stays exactly one cell (one fillText), as before.
    assert cells("Selected: test.txt") == [("Selected: test.txt", 0)]


def test_gtext_marks_solo_cells_with_the_cell_to_seat_them_in():
    # A solo glyph was drawn for whatever box its face gives it, which can be
    # wider than the column the grid allows, so the client has to seat its ink
    # inside the cell. It can only do that if the op says how wide the cell is —
    # and only for solo cells: a batched run must never be touched.
    b = _backend()
    bw = b.base_pixel_size[0]
    ops = _ops_after(lambda bk: bk.draw_text(0, 0, "ab♡c漢d", Style(fg=(1, 2, 3))))
    cells = [o for o in ops if o[0] == "gtext"][0][-1]
    assert [c[0] for c in cells] == ["ab", "♡", "c", "漢", "d"]
    # Batched runs carry no cell width; solo glyphs carry their column span.
    assert [len(c) for c in cells] == [2, 3, 2, 3, 2]
    assert cells[1][2] == pytest.approx(bw)       # ♡ -> one column
    assert cells[3][2] == pytest.approx(2 * bw)   # 漢 -> two columns


# --- images: fetched by the page, not pushed down the socket -----------------


class _FakeServer:
    """Keeps what it is sent, a frame with its pieces put together ("ops")."""

    def __init__(self):
        self.sent = []
        self.pieces = web_backend.FramePieces()

    def send(self, text):
        msg = json.loads(text)
        if msg.get("type") == "defs":
            self.pieces.take(msg)
            return True
        self.sent.append(self.pieces.take(msg) or msg)
        return True


def _http_get(port, path):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
    data = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ")[1])
    headers = dict(line.split(b": ", 1) for line in head.split(b"\r\n")[1:])
    return status, headers, body


def test_an_image_path_goes_down_the_socket_as_a_url_only(tmp_path):
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"\xff\xd8\xff" + b"x" * 5000)
    b = _backend()
    b._server = _FakeServer()
    b._ensure_image(str(photo))
    b._ensure_image(str(photo))          # once per asset
    (msg,) = b._server.sent
    assert msg["type"] == "asset"
    assert msg["url"].startswith("/image/")
    assert "photo" not in msg["url"] and len(json.dumps(msg)) < 400
    token = msg["url"][len("/image/"):]
    assert b._image_response(token) == (str(photo), "image/jpeg")
    assert b._image_response("not-a-token") is None


def test_a_reloaded_page_is_told_the_same_url(tmp_path):
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"\x89PNG")
    b = _backend()
    b._server = _FakeServer()
    b._ensure_image(str(photo))
    b._sent_images.clear()               # what a reconnect does
    b._ensure_image(str(photo))
    first, second = [m for m in b._server.sent if m["type"] == "asset"]
    assert first["url"] == second["url"]  # so the browser's cache answers


def test_a_raster_is_encoded_when_fetched_and_dropped_with_the_raster():
    pytest.importorskip("PIL.Image")
    from puikit.image import RasterImage

    raster = RasterImage(4, 4, bytes((1, 2, 3, 255)) * 16)
    b = _backend()
    b._server = _FakeServer()
    b._ensure_image(raster)
    token = b._server.sent[0]["url"][len("/image/"):]
    data, ctype = b._image_response(token)
    assert ctype == "image/jpeg"
    del raster
    import gc
    gc.collect()
    assert b._image_response(token) is None


def test_the_server_streams_a_registered_image_and_nothing_else(tmp_path):
    photo = tmp_path / "photo.jpg"
    body = b"\xff\xd8\xff" + os.urandom(300_000)
    photo.write_bytes(body)
    secret = tmp_path / "secret.txt"
    secret.write_text("no")
    registry = {"tok": (str(photo), "image/jpeg")}
    server = WebServer("/nonexistent", "/nonexistent", lambda m: None, lambda: None,
                       image=registry.get)
    port = server.start()
    try:
        status, headers, got = _http_get(port, "/image/tok")
        assert status == 200 and got == body
        assert headers[b"Content-Type"] == b"image/jpeg"
        assert b"immutable" in headers[b"Cache-Control"]
        assert _http_get(port, "/image/other")[0] == 404
        assert _http_get(port, "/image/../" + str(secret))[0] == 404
    finally:
        server.close()


# --- background scenes with passes and textures ---------------------------------


def _graph_shader(tmp_path):
    from puikit.background import Pass, Shader, ShaderTexture, Target
    day = tmp_path / "day.jpg"
    day.write_bytes(b"\xff\xd8\xff" + b"x" * 100)
    glsl = ("vec4 scene(vec4 pos) { return vec4(1.0); }\n"
            "vec4 show(vec4 pos) { return vec4(0.5); }\n")
    return day, Shader(source="msl", source_glsl=glsl, idle="fade",
                       textures=(ShaderTexture(path=str(day), srgb=True, name="day"),),
                       targets=(Target("hdr", scale=0.5),),
                       passes=(Pass("scene", "hdr", inputs=("day",)),
                               Pass("show", None, inputs=("hdr",))))


def test_a_scene_with_passes_goes_as_its_graph_with_texture_urls(tmp_path):
    day, shader = _graph_shader(tmp_path)
    b = _backend()
    b._server = _FakeServer()
    b.set_background(shader)
    assert b.has_wallpaper
    (msg,) = b._server.sent
    assert msg["kind"] == "graph" and msg["idle"] == "fade"
    assert [s["output"] for s in msg["frame"]] == [0, None]
    (tex,) = msg["textures"]
    assert set(tex) == {"url", "srgb", "wrap_u", "wrap_v", "mipmaps"} and tex["srgb"]
    assert str(day) not in json.dumps(msg)
    assert b._image_response(tex["url"][len("/image/"):]) == (str(day), "image/jpeg")


def test_a_texture_url_outlives_the_image_tokens(tmp_path):
    day, shader = _graph_shader(tmp_path)
    b = _backend()
    b._server = _FakeServer()
    b.set_background(shader)
    url = b._server.sent[-1]["textures"][0]["url"]
    for i in range(web_backend._IMAGE_TOKENS_MAX + 5):
        photo = tmp_path / f"p{i}.png"
        photo.write_bytes(b"x")
        b._ensure_image(str(photo))
    b._on_connect()                       # a reload: the same scene, the same URL
    graph = [m for m in b._server.sent if m.get("type") == "background"][-1]
    assert graph["textures"][0]["url"] == url
    assert b._image_response(url[len("/image/"):]) == (str(day), "image/jpeg")


def test_a_scene_with_only_hlsl_runs_on_web_as_its_translation():
    from puikit.background import Pass, Shader, Target
    hlsl = ("float4 scene(float4 pos : SV_Position) : SV_Target { return float4(1, 1, 1, 1); }\n"
            "Texture2D src : register(t0); SamplerState s : register(s0);\n"
            "float4 show(float4 pos : SV_Position) : SV_Target "
            "{ return src.SampleLevel(s, pos.xy / pass_target.xy, 0); }\n")
    b = _backend()
    b._server = _FakeServer()
    b.set_background(Shader(source="msl", source_hlsl=hlsl, targets=(Target("hdr"),),
                            passes=(Pass("scene", "hdr"), Pass("show", None, inputs=("hdr",)))))
    msg = b._server.sent[-1]
    assert msg["kind"] == "graph"
    assert any("uniform sampler2D puikit_s0_src;" in p for p in msg["programs"])


def test_the_post_effect_carries_drop_shadow():
    from puikit.posteffect import PostEffect
    b = _backend()
    b._server = _FakeServer()
    b.set_post_effect(PostEffect(drop_shadow=0.8))
    assert b._server.sent[-1] == {**b._server.sent[-1], "type": "posteffect", "on": True,
                                  "drop_shadow": 0.8}


def test_the_client_runs_graphs_and_draws_the_text_shadow():
    # The page's side of the two messages above (client.js is not run here).
    with open(os.path.join(os.path.dirname(web_backend.__file__), "web", "client.js"),
              encoding="utf-8") as f:
        js = f.read()
    assert 'msg.kind === "graph"' in js and "puikit_s(\\d)_" in js
    assert "msg.drop_shadow" in js and "shadowOffsetY = textShadow.dy" in js


# --- frames: only the rows that changed ----------------------------------------


def _present(b, commands):
    b._back = list(commands)
    b.present()
    return b._server.sent[-1] if b._server.sent else None


def test_an_unchanged_frame_is_not_sent():
    """A frame equal to the one the page shows is not sent; any change sends
    the whole frame, and a reloaded page gets one whatever it was sent."""
    from puikit import Style
    b = _backend()
    b._server = _FakeServer()
    row = lambda y, t: ("text", 0, y, t, Style())
    first = _present(b, [row(0, "a"), row(1, "b"), row(2, "c")])
    assert len(first["ops"]) == 3 and "dirty" not in first
    second = _present(b, [row(0, "a"), row(1, "B"), row(2, "c")])
    assert len(second["ops"]) == 3 and "dirty" not in second
    sent = len(b._server.sent)
    _present(b, [row(0, "a"), row(1, "B"), row(2, "c")])
    assert len(b._server.sent) == sent                # nothing new: not sent
    b._on_connect()                                   # a reloaded page starts blank
    assert _present(b, [row(0, "a"), row(1, "B"), row(2, "c")])["type"] == "frame"


def test_input_pending_sees_input_queued_or_left_in_the_batch():
    from puikit import Event, EventType
    b = _backend()
    assert not b.input_pending()
    b._queue.put(Event(type=EventType.MOUSE_MOVE, x=1, y=1))
    assert not b.input_pending()                      # a pointer move is not input
    b._queue.put(Event(type=EventType.KEY, key="a"))
    assert b.input_pending()
    b._queue.queue.clear()
    seen = []
    first = Event(type=EventType.KEY, key="x")
    b._queue.put(Event(type=EventType.KEY, key="y"))
    b._drain(first, lambda e: seen.append(b.input_pending()))
    assert seen == [True, False]


# --- blocks (DrawContext.draw_block) -----------------------------------------


def _block_frames(blocks, frames=3):
    from puikit import Panel, Style
    from puikit.widgets import Widget

    class Rows(Widget):
        def __init__(self):
            super().__init__()
            self.shift = 0

        def draw(self, ctx):
            for i, text in enumerate(["alpha", "beta", "alpha", "gamma"]):
                y = i + self.shift

                def build(b, text=text):
                    b.fill_rect(0, 0, 12, 1, Style(bg=(20, 40, 90)))
                    b.draw_text(1, 0, text, Style(fg=(250, 200, 80), bg=(20, 40, 90)))
                    b.draw_text(7, 0, "|", Style(fg=(120, 120, 120)))
                if blocks:
                    ctx.draw_block(text, 0, y, (12, 1), build)
                else:
                    class Pen:
                        def fill_rect(s, x, yy, w, h, st, **k):
                            ctx.fill_rect(x, y + yy, w, h, st, **k)

                        def draw_text(s, x, yy, t, st, **k):
                            ctx.draw_text(x, y + yy, t, st, **k)
                    build(Pen())
    b = _backend()
    b._server = _FakeServer()
    panel = Panel(b)
    w = Rows()
    panel.add(w, x=1, y=1, w=14, h=8)
    out = []
    for f in range(frames):
        w.shift = f % 2
        panel.render()
        out.append(b._server.sent[-1]["ops"])
    return out


def test_a_block_reaches_the_page_as_the_calls_it_was_recorded_from():
    assert _block_frames(blocks=True) == _block_frames(blocks=False)


def test_a_block_is_one_piece_drawn_again_when_it_moves():
    from puikit import Panel, Style
    from puikit.widgets import Widget

    class One(Widget):
        y = 0

        def draw(self, ctx):
            ctx.draw_block("k", 0, self.y, (6, 1),
                           lambda b: (b.fill_rect(0, 0, 6, 1, Style(bg=(1, 2, 3))),
                                      b.draw_text(0, 0, "ab", Style(fg=(9, 9, 9)))))
    b = _backend()
    sent = []
    b._server = type("S", (), {"send": lambda s, t: sent.append(json.loads(t)) or True})()
    panel = Panel(b)
    w = One()
    panel.add(w, x=0, y=0, w=10, h=5)
    panel.render()
    w.y = 2
    panel.render()
    frames = [m for m in sent if m.get("type") == "frame"]
    defs = [d for m in sent if m.get("type") == "defs" for d in m["defs"]]
    # The block went down once; the second frame names it again, moved.
    block_pieces = [d for d in defs if any(op[0] == "text" for op in d[1])]
    assert len(block_pieces) == 1
    pid = block_pieces[0][0]
    assert pid in frames[0]["list"]
    assert [pid, b._px_h(2)] in frames[1]["list"]


def test_set_base_font_changes_the_unit_and_the_faces():
    b = _backend()
    w0, h0 = b.base_pixel_size
    css0 = b._face(Style()).css
    epoch = b._measure_epoch
    b.set_base_font(Font(size=b._base_pt * 2, monospace=True))
    w1, h1 = b.base_pixel_size
    assert w1 == pytest.approx(w0 * 2) and h1 == pytest.approx(h0 * 2)
    assert b._face(Style()).css != css0
    assert b._measure_epoch == epoch + 1
    # The grid font is still one unit per column.
    assert b.measure_text("Hello") == pytest.approx(5.0)


def test_mouse_cancel_over_a_modal_layer_is_no_click():
    # A modal layer owns every release, wherever it lands; a cancelled press
    # (a finger that went on to scroll, or held for a long press) still must
    # not become a click there: its point is off the window, and a dialog read
    # it as a click outside and closed (xefm: the Help dialog scrolled by
    # finger, a menu item held).
    from puikit import Panel
    from puikit.widgets import Widget

    b = _backend()
    seen = []

    class Modal(Widget):
        focusable = True

        def draw(self, ctx):
            pass

        def handle_event(self, event):
            seen.append(event.type)
            return True

    panel = Panel(b)
    panel.push_layer(Modal(), hints={"x": 0, "y": 0, "w": 10, "h": 5})
    bw, bh = b.base_pixel_size
    panel.dispatch_event(b._mouse_event({"kind": "down", "x": 2 * bw, "y": 2 * bh,
                                         "button": "left", "mods": {}}))
    panel.dispatch_event(b._mouse_event({"kind": "cancel", "mods": {}}))
    assert EventType.MOUSE_UP in seen
    assert EventType.MOUSE_CLICK not in seen
