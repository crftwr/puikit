"""AndroidBackend (prototype, xefm#1059): the web backend's ops over a bridge.

The Kotlin side is replaced by a fake bridge that answers ``hello`` with a
``resize`` (as the View does) and records the frames it is sent.
"""

import json
import os
import threading

import pytest

from puikit import Event, EventType, Panel
from puikit.backends import create_backend
from puikit.backends.android_backend import PROFILE_ANDROID, AndroidBackend
from puikit.backends.web_backend import FramePieces
from puikit.widgets import Label


class FakeBridge:
    def __init__(self, window_id="main", size=(768.0, 432.0), can_open=True, silent=False):
        self.backend = None
        #: A View that cannot lay out yet (its screen is off): no answer to hello.
        self.silent = silent
        self.child_silent = False
        self.window_id = window_id
        self.size = size
        self.can_open = can_open
        self.frames = []
        self.messages = []
        self.children = {}
        self.specs = []
        self.pieces = FramePieces()

    def onMessage(self, text):
        msg = json.loads(text)
        if msg["type"] == "defs":
            self.pieces.take(msg)
            return
        msg = self.pieces.take(msg) or msg
        self.messages.append(msg)
        if msg["type"] == "hello" and not self.silent:
            self.backend.deliver(
                json.dumps({"type": "resize", "w": self.size[0], "h": self.size[1]}),
                self.window_id)
        elif msg["type"] == "frame":
            self.frames.append(msg)

    def openWindow(self, window_id, spec):
        self.specs.append(json.loads(spec))
        if not self.can_open:
            return None
        child = FakeBridge(window_id, (472.0, 411.0), silent=self.child_silent)
        child.backend = self.backend
        self.children[window_id] = child
        return child

    def texts(self, frame=-1):
        return [op[3] for op in self.frames[frame]["ops"] if op[0] == "text"]


def make(**kwargs):
    bridge = FakeBridge(**kwargs)
    backend = create_backend("android", bridge=bridge)
    bridge.backend = backend
    return bridge, backend


def run_briefly(backend, handler=lambda e: None):
    threading.Timer(0.2, backend.quit).start()
    backend.run_event_loop(handler)


def test_registered_and_profiled():
    _, backend = make()
    assert isinstance(backend, AndroidBackend)
    assert PROFILE_ANDROID.supports("multi_window")
    assert PROFILE_ANDROID.supports("touch")
    assert PROFILE_ANDROID.supports("background_shader")


def test_open_waits_for_the_view_size_and_frames_go_to_the_bridge():
    bridge, backend = make()
    with backend:
        hello = [m for m in bridge.messages if m["type"] == "hello"]
        assert len(hello) == 1 and hello[0]["font_dir"]
        assert backend.size_units[0] == pytest.approx(768.0 / backend.base_pixel_size[0])
        panel = Panel(backend)
        panel.add(Label("Hello"), x=1, y=1, w=10, h=1)
        panel.render()
    assert bridge.texts() == ["Hello"]


def _pad(backend, button, up=False):
    msg = {"type": "gamepad", "button": button, "mods": {}}
    if up:
        msg["up"] = True
    backend.deliver(json.dumps(msg))


def _drain(backend):
    out = []
    while not backend._queue.empty():
        out.append(backend._queue.get_nowait())
    return out


def test_gamepad_buttons_go_through_layout_then_the_key_table():
    _, backend = make()
    with backend:
        for button in ("a", "b", "y", "l2", "dpad_down"):
            _pad(backend, button)
        backend.deliver(json.dumps({"type": "key", "key": "ArrowDown", "mods": {"ctrl": True}}))
        events = _drain(backend)
    # A sits south = confirm, B east = cancel, the D-pad the arrows; the rest by position
    assert [(e.key, e.hints.get("gamepad")) for e in events[:5]] == [
        ("confirm", "south"), ("cancel", "east"), ("north", "north"), ("l2", "l2"),
        ("down", "dpad_down")]
    assert (events[5].key, events[5].modifiers) == ("down", frozenset({"ctrl"}))


def test_l1_is_a_gamepad_modifier():
    _, backend = make()
    with backend:
        _pad(backend, "l1")                      # alone: no key
        _pad(backend, "dpad_down")               # listed: L1-DPAD_DOWN = PageDown
        _pad(backend, "dpad_left")               # unlisted: dpad_left with l1 held
        _pad(backend, "l1", up=True)
        _pad(backend, "dpad_left")               # released: the plain arrow again
        events = _drain(backend)
    assert [(e.key, e.modifiers) for e in events] == [
        ("pagedown", frozenset()), ("dpad_left", frozenset({"l1"})), ("left", frozenset())]


def test_another_layout_is_another_table():
    from puikit.gamepad import EAST, NORTH, SOUTH, WEST, GamepadMap

    _, backend = make()
    backend.gamepad = GamepadMap({"a": EAST, "b": SOUTH, "x": NORTH, "y": WEST})
    with backend:
        _pad(backend, "a")
        _pad(backend, "b")
        a, b = _drain(backend)
    assert (a.key, b.key) == ("cancel", "confirm")   # A sits on the right there


def test_set_gamepad_makes_the_triggers_the_modifiers():
    _, backend = make()
    backend.set_gamepad(modifiers=("l2", "r2"))
    with backend:
        _pad(backend, "l2")
        _pad(backend, "dpad_down")               # paging follows the first modifier
        _pad(backend, "dpad_left")
        _pad(backend, "l2", up=True)
        _pad(backend, "l1")                      # a plain button now
        events = _drain(backend)
    assert [(e.key, e.modifiers) for e in events] == [
        ("pagedown", frozenset()), ("dpad_left", frozenset({"l2"})), ("l1", frozenset())]


def test_key_timestamp_rides_on_the_next_frame_only():
    bridge, backend = make()
    with backend:
        panel = Panel(backend)
        label = Label("one")
        panel.add(label, x=1, y=1, w=10, h=1)
        backend.deliver(json.dumps({"type": "key", "key": "a", "mods": {}, "t": 42}))
        backend._queue.queue.clear()    # the key handled (input_pending would defer)
        panel.render()
        label.text = "two"          # a frame unchanged would not be sent at all
        panel.render()
    assert bridge.frames[-2]["key_t"] == 42
    assert "key_t" not in bridge.frames[-1]


def test_an_unchanged_frame_is_not_sent_but_a_timed_key_still_is():
    bridge, backend = make()
    with backend:
        panel = Panel(backend)
        panel.add(Label("same"), x=1, y=1, w=10, h=1)
        panel.render()
        sent = len(bridge.frames)
        panel.render()
        assert len(bridge.frames) == sent
        backend.deliver(json.dumps({"type": "key", "key": "a", "mods": {}, "t": 5}))
        backend._queue.queue.clear()    # the key handled (input_pending would defer)
        panel.render()
        assert len(bridge.frames) == sent + 1
        assert bridge.frames[-1]["key_t"] == 5 and bridge.frames[-1]["dirty"] == []


def test_secondary_window_gets_its_own_frames_and_events():
    bridge, backend = make()
    with backend:
        top = Panel(backend)
        top.add(Label("top"), x=1, y=1, w=10, h=1)
        top.render()
        window = backend.create_window(40, 10)
        bottom = Panel(backend, window=window)
        bottom.add(Label("bottom"), x=1, y=1, w=10, h=1)
        bottom.render()
        assert window.size_units[0] == pytest.approx(472.0 / backend.base_pixel_size[0])
        backend.deliver(json.dumps({"type": "key", "key": "x", "mods": {}, "t": 7}),
                        window.window_id)
        run_briefly(backend)
    child = bridge.children[window.window_id]
    assert bridge.texts() == ["top"]
    assert child.texts() == ["bottom"]
    assert child.frames[-1]["key_t"] == 7  # the bound Panel re-rendered on the key


def test_main_panel_rendered_from_a_window_handler_goes_to_main():
    bridge, backend = make()
    with backend:
        top = Panel(backend)
        status = Label("before")
        top.add(status, x=1, y=1, w=10, h=1)
        top.render()
        window = backend.create_window(40, 10)
        bottom = Panel(backend, window=window)

        def on_bottom(event):
            status.text = "after"
            top.render()
            bottom.render()

        window.on_event = on_bottom
        backend.deliver(json.dumps({"type": "key", "key": "x", "mods": {}}), window.window_id)
        run_briefly(backend)
    assert bridge.texts() == ["after"]
    assert "after" not in bridge.children[window.window_id].texts()


def test_no_secondary_display_is_capability_not_supported():
    from puikit.backend import CapabilityNotSupported

    _, backend = make(can_open=False)
    with backend:
        with pytest.raises(CapabilityNotSupported):
            backend.create_window(40, 10)


def test_display_option_reaches_the_app_with_the_height_in_dp():
    bridge, backend = make()
    with backend:
        backend.create_window(40, 10)
        backend.create_window(40, 6, platform_options={"android": {"display": "main"}})
        with pytest.raises(ValueError):
            backend.create_window(40, 6, platform_options={"android": {"display": "bottom"}})
        with pytest.raises(ValueError):    # a misspelt option name
            backend.create_window(40, 6, platform_options={"android": {"dispaly": "main"}})
        # Another platform's entry is not this backend's business.
        backend.create_window(40, 6, platform_options={"windows": {"monitor": 2}})
    assert [s["display"] for s in bridge.specs] == [None, "main", None]
    assert bridge.specs[1]["h"] == pytest.approx(6 * backend.base_pixel_size[1])


def test_a_registered_bridge_serves_backends_created_by_name(monkeypatch):
    from puikit.backends import android_backend

    bridge = FakeBridge()
    monkeypatch.setattr(android_backend, "_default_bridge", None)
    with pytest.raises(RuntimeError):
        create_backend("android")
    android_backend.set_bridge(bridge)
    backend = create_backend("android")
    bridge.backend = backend
    with backend:
        Panel(backend).render()
    assert bridge.frames


def test_the_gui_alias_is_android_on_android(monkeypatch):
    from puikit.backends import android_backend

    monkeypatch.setattr("sys.platform", "android")
    monkeypatch.setattr(android_backend, "_default_bridge", FakeBridge())
    from puikit import WindowStyle

    backend = create_backend("gui", style=WindowStyle(takes_first_click=True),
                             frame_autosave_name="Main")  # desktop-only, ignored
    assert isinstance(backend, AndroidBackend)


def test_module_deliver_reaches_the_newest_backend():
    from puikit.backends import android_backend

    _, backend = make()
    android_backend.deliver(json.dumps({"type": "gamepad", "button": "x", "mods": {}}))
    assert backend._queue.get_nowait().key == "west"


def test_an_image_file_is_announced_once_by_path(tmp_path):
    from PIL import Image as PILImage

    path = tmp_path / "pic.png"
    PILImage.new("RGB", (8, 4), (255, 0, 0)).save(path)
    bridge, backend = make()
    with backend:
        backend.draw_image(0, 0, str(path), {"w": 4, "h": 2})
        backend.present()
        backend.draw_image(0, 0, str(path), {"w": 4, "h": 2})
        backend.present()
    assets = [m for m in bridge.messages if m["type"] == "asset"]
    assert len(assets) == 1 and assets[0]["path"] == str(path)
    img_ops = [op for op in bridge.frames[-1]["ops"] if op[0] == "img"]
    assert img_ops and img_ops[0][1] == assets[0]["id"]


def test_a_raster_is_written_to_a_file_off_the_ui_thread():
    import time

    from puikit.image import RasterImage

    raster = RasterImage(4, 4, bytes([0, 255, 0, 255]) * 16)
    bridge, backend = make()
    with backend:
        backend.draw_image(0, 0, raster, {"w": 2, "h": 2})
        backend.present()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(m["type"] == "asset" for m in bridge.messages):
            time.sleep(0.01)
    asset = next(m for m in bridge.messages if m["type"] == "asset")
    assert asset["temp"] and os.path.getsize(asset["path"]) > 0
    os.unlink(asset["path"])


def test_a_window_that_does_not_activate_passes_keys_to_the_main_window():
    from puikit import WindowStyle

    bridge, backend = make()
    with backend:
        window = backend.create_window(40, 10, style=WindowStyle(activates=False))
        assert bridge.specs[-1]["focusable"] is False
        backend.deliver(json.dumps({"type": "gamepad", "button": "y", "mods": {}}), window.window_id)
        event = backend._queue.get_nowait()
    assert isinstance(event, Event) and event.key == "north"   # a main-window event



def test_back_arrives_as_the_back_key():
    _, backend = make()
    with backend:
        backend.deliver(json.dumps({"type": "key", "key": "BrowserBack", "mods": {}}))
        events = _drain(backend)
    assert [e.key for e in events] == ["back"]


def test_hiding_the_main_window_sends_the_task_back_and_visibility_follows():
    bridge, backend = make()
    with backend:
        assert backend.main_window.is_visible()
        backend.main_window.hide()
        assert {"type": "hide"} in bridge.messages
        assert not backend.main_window.is_visible()
        backend.deliver(json.dumps({"type": "visibility", "visible": True}))
        assert backend.main_window.is_visible()


def test_stopping_the_activity_runs_the_background_handler_on_the_ui_thread():
    bridge, backend = make()
    calls = []
    with backend:
        backend.set_background_handler(lambda: calls.append(threading.current_thread()))
        backend.deliver(json.dumps({"type": "visibility", "visible": True}))
        backend.main_window.hide()          # Back at the root: the flag drops first
        backend.deliver(json.dumps({"type": "visibility", "visible": False}))
        assert calls == []                  # queued, not run on the input thread
        run_briefly(backend)
    assert calls == [threading.current_thread()]


def test_screens_and_a_docked_window_resize():
    bridge, backend = make()
    with backend:
        assert backend.screen_frames() == []
        backend.deliver(json.dumps({"type": "displays", "screens": [[768, 432], [472, 411]]}))
        assert backend.screen_frames() == [((0.0, 0.0, 768.0, 432.0), (0.0, 0.0, 768.0, 432.0)),
                                           ((768.0, 0.0, 472.0, 411.0), (768.0, 0.0, 472.0, 411.0))]
        window = backend.create_window(60, 12)
        window.resize_to_px(768, 120)
        child = bridge.children[window.window_id]
        assert {"type": "resize_to", "w": 768.0, "h": 120.0} in child.messages


def test_platform_calls_go_to_the_app():
    bridge, backend = make()
    bridge.clipboard = "from android"
    bridge.getClipboard = lambda: bridge.clipboard
    with backend:
        assert backend.capabilities.supports("os_open")
        assert backend.open_url("/sdcard/a.pdf")
        backend.set_clipboard("copied")
        backend.post_notification("Copy done", "3 files")
        backend.set_soft_keyboard(True)
        token = backend.begin_background_work("Copying")
        backend.end_background_work(token)
        assert backend.get_clipboard() == "from android"
    kinds = [m["type"] for m in bridge.messages]
    for kind in ("open_url", "clipboard", "notify", "soft_keyboard"):
        assert kind in kinds
    work = [m for m in bridge.messages if m["type"] == "background_work"]
    assert [w["active"] for w in work] == [True, False] and work[0]["text"] == "Copying"


def test_a_screen_or_keyboard_coming_or_going_is_a_resize():
    _, backend = make()
    with backend:
        assert backend.hardware_keyboard() is None
        backend.deliver(json.dumps({"type": "displays", "screens": [[768, 432], [472, 411]]}))
        backend.deliver(json.dumps({"type": "hardware_keyboard", "present": False}))
        assert _drain(backend) == []                       # the first reports
        backend.deliver(json.dumps({"type": "displays", "screens": [[768, 432]]}))
        backend.deliver(json.dumps({"type": "hardware_keyboard", "present": True}))
        assert [e.type for e in _drain(backend)] == [EventType.RESIZE, EventType.RESIZE]
        assert backend.hardware_keyboard() is True


def test_the_system_bar_color_goes_to_the_app_once():
    bridge, backend = make()
    with backend:
        backend.set_system_bar_color((238, 232, 224))
        backend.set_system_bar_color((238, 232, 224, 255))   # the same colour
        backend.set_system_bar_color(None)
    sent = [m["color"] for m in bridge.messages if m["type"] == "system_bar_color"]
    assert sent == [[238, 232, 224], None]


def test_the_right_stick_scrolls_whatever_has_focus():
    from puikit.event import aimed_at_focus
    _, backend = make()
    with backend:
        base_w, base_h = backend.base_pixel_size
        backend.deliver(json.dumps({"type": "stick_scroll", "dx": 0.0, "dy": 0.0}))
        backend.deliver(json.dumps({"type": "stick_scroll", "dx": 4.0, "dy": 8.0}))
        events = _drain(backend)
    assert len(events) == 1                      # a still stick sends nothing
    scroll = events[0]
    assert scroll.type is EventType.MOUSE_SCROLL and aimed_at_focus(scroll)
    # The browser's sign: tilted down reveals what is below, a scroll down.
    assert scroll.hints["scroll_units"] == -8.0 / base_h
    assert scroll.hints["scroll_units_x"] == -4.0 / base_w


def _device(**extra):
    return {"manufacturer": "Acme", "model": "Duo", "screens": [
        {"id": "default", "w": 768, "h": 432, "inches": [4.8, 2.7], "main": True},
        {"id": "other", "w": 472, "h": 411, "inches": [2.95, 2.57], "main": False}], **extra}


def test_device_screens_list_every_screen_main_first():
    _, backend = make()
    with backend:
        assert backend.device_screens() == []
        device = _device()
        device["screens"].reverse()                    # the main one comes first anyway
        backend.deliver(json.dumps({"type": "displays", "screens": [[768, 432]],
                                    "device": device}))
        screens = backend.device_screens()
    assert [s.id for s in screens] == ["default", "other"]
    assert screens[0].main and screens[0].inches == (4.8, 2.7) and screens[1].size == (472.0, 411.0)
    assert all(s.position is None for s in screens)      # an unknown model


def test_a_known_model_says_which_screen_is_on_top(monkeypatch):
    from puikit.backends import android_backend
    monkeypatch.setitem(android_backend._SCREEN_POSITIONS, ("acme", "duo"),
                        {"default": "bottom", "other": "top"})
    _, backend = make()
    with backend:
        backend.deliver(json.dumps({"type": "displays", "screens": [[768, 432]],
                                    "device": _device()}))
        assert [s.position for s in backend.device_screens()] == ["bottom", "top"]


def test_the_main_windows_platform_options_move_the_activity():
    import pytest
    bridge, backend = make()
    with backend:
        backend.deliver(json.dumps({"type": "displays", "screens": [[768, 432], [472, 411]],
                                    "device": _device()}))
        backend.main_window.update_platform_options({"android": {"screen": "other"},
                                                     "macos": {"whatever": 1}})
        backend.main_window.update_platform_options()                     # nothing to change
        with pytest.raises(ValueError):
            backend.main_window.update_platform_options({"android": {"screen": "third"}})
        with pytest.raises(ValueError):
            backend.main_window.update_platform_options({"android": {"display": "main"}})
    assert [m for m in bridge.messages if m["type"] == "place_main"] == [
        {"type": "place_main", "screen": "other"}]


def test_a_backend_without_device_screens_takes_main_window_options_unguarded():
    from puikit.backends import create_backend
    backend = create_backend("memory")
    assert backend.device_screens() == []
    backend.main_window.update_platform_options({"android": {"screen": "other"}})


def test_a_secondary_window_moves_and_keeps_its_handle():
    import pytest
    bridge, backend = make()
    with backend:
        window = backend.create_window(60, 12, platform_options={"android": {"display": "secondary"}})
        first = bridge.children[window.window_id]
        _drain(backend)
        window.update_platform_options({"android": {"display": "main"}, "macos": {"x": 1}})
        second = bridge.children[window.window_id]
        assert second is not first                       # a new surface ...
        assert {"type": "close"} in first.messages       # ... the old one closed
        assert bridge.specs[-1]["display"] == "main" and bridge.specs[-1]["h"] > 0
        assert backend._windows[window.window_id] is window   # the same handle
        queued = []
        while not backend._queue.empty():
            queued.append(backend._queue.get_nowait())
        assert any(isinstance(q, tuple) and q[0] is window and q[1].type is EventType.RESIZE
                   for q in queued)
        with pytest.raises(ValueError):
            window.update_platform_options({"android": {"display": "third"}})


def test_other_backends_take_window_options_unguarded():
    from puikit.backends import create_backend
    backend = create_backend("memory")
    backend.open()
    try:
        window = backend.create_window(40, 10)
        window.update_platform_options({"android": {"display": "main"}})
        backend.main_window.update_platform_options({"android": {"screen": "other"}})
    finally:
        backend.close()


def test_a_shader_background_goes_to_the_main_window_with_its_idle_rest():
    from puikit.background import Shader
    bridge, backend = make()
    with backend:
        window = backend.create_window(60, 12)
        glsl = "vec4 puikit_bg_fragment(vec2 p){return vec4(1.0);}"
        with backend._window_scope(window):      # even while the panel renders
            backend.set_background(Shader(source="msl", source_glsl=glsl, idle="fade"))
        assert backend.has_wallpaper
        child = bridge.children[window.window_id]
        assert not [m for m in child.messages if m["type"] == "background"]
        msg = [m for m in bridge.messages if m["type"] == "background"][-1]
        assert msg["kind"] == "shader" and msg["idle"] == "fade"
        assert msg["source"].startswith("#version 300 es")
        # With textures (or passes) it goes as a graph, in the pass form.
        from puikit.background import ShaderTexture
        backend.set_background(Shader(source="msl", source_glsl=glsl,
                                      textures=(ShaderTexture(path="/x.png"),)))
        assert [m for m in bridge.messages if m["type"] == "background"][-1]["kind"] == "graph"


def test_a_scene_with_passes_goes_as_its_graph():
    from puikit.background import Pass, Shader, ShaderTexture, Target
    bridge, backend = make()
    glsl = ("vec4 scene(vec4 pos) { return vec4(1.0); }\n"
            "vec4 show(vec4 pos) { return vec4(0.5); }\n")
    shader = Shader(source="msl", source_glsl=glsl,
                    textures=(ShaderTexture(path="/data/day.jpg", srgb=True, name="day"),),
                    targets=(Target("hdr", scale=0.5),),
                    passes=(Pass("scene", "hdr", inputs=("day",)),
                            Pass("show", None, inputs=("hdr",), params=(2.0,))))
    with backend:
        backend.set_background(shader)
        assert backend.has_wallpaper
    msg = [m for m in bridge.messages if m["type"] == "background"][-1]
    assert msg["kind"] == "graph" and msg["once"] == []
    assert [s["output"] for s in msg["frame"]] == [0, None]
    assert msg["frame"][0]["inputs"] == [["texture", 0]]
    assert msg["frame"][1]["inputs"] == [["target", 0]] and msg["frame"][1]["params"][0] == 2.0
    assert msg["textures"][0] == {"path": "/data/day.jpg", "srgb": True, "wrap_u": "repeat",
                                  "wrap_v": "clamp", "mipmaps": True}
    assert msg["targets"] == [{"scale": 0.5, "size": None, "format": "rgba16f"}]
    screen = msg["programs"][msg["frame"][1]["program"]]
    assert "#define PUIKIT_ENTRY show" in screen and "#define PUIKIT_SCREEN 1" in screen
    assert "PUIKIT_SCREEN" not in msg["programs"][msg["frame"][0]["program"]].split("void main")[0] \
        .replace("#ifdef PUIKIT_SCREEN", "")


def test_a_broken_graph_draws_the_backdrop():
    from puikit.background import Pass, Shader
    bridge, backend = make()
    with backend:
        backend.set_background(Shader(source="msl", source_glsl="x",
                                      passes=(Pass("a", "nowhere"), Pass("b", None))))
        assert not backend.has_wallpaper
    assert [m for m in bridge.messages if m["type"] == "background"][-1]["kind"] == "none"


def test_a_scene_with_only_hlsl_runs_as_its_translation():
    from puikit.background import Pass, Shader, Target
    bridge, backend = make()
    hlsl = ("float4 scene(float4 pos : SV_Position) : SV_Target { return float4(1, 1, 1, 1); }\n"
            "Texture2D src : register(t0); SamplerState s : register(s0);\n"
            "float4 show(float4 pos : SV_Position) : SV_Target "
            "{ return src.SampleLevel(s, pos.xy / pass_target.xy, 0); }\n")
    with backend:
        backend.set_background(Shader(source="msl", source_hlsl=hlsl,
                                      targets=(Target("hdr"),),
                                      passes=(Pass("scene", "hdr"), Pass("show", None, inputs=("hdr",)))))
    msg = [m for m in bridge.messages if m["type"] == "background"][-1]
    assert msg["kind"] == "graph"
    assert any("uniform sampler2D puikit_s0_src;" in p for p in msg["programs"])


def test_a_post_effect_goes_to_the_main_window():
    from puikit.posteffect import PostEffect
    bridge, backend = make()
    with backend:
        assert backend.capabilities.supports("post_effects")
        window = backend.create_window(60, 12)
        with backend._window_scope(window):
            backend.set_post_effect(PostEffect(bloom=0.5, scanline=0.3))
    msg = [m for m in bridge.messages if m["type"] == "posteffect"][-1]
    assert msg["on"] and msg["bloom"] == 0.5 and msg["scanline"] == 0.3
    assert msg["drop_shadow"] == 0.0
    assert not [m for m in bridge.children[window.window_id].messages if m["type"] == "posteffect"]


def test_a_notification_click_reaches_the_ui_thread_from_the_input_thread():
    """The click arrives on the thread input comes in on, where call_later
    (UI-thread-only) raised; it is handed to the UI thread instead."""
    bridge, backend = make()
    backend.open()
    try:
        clicked = []
        backend._notify_click = lambda: clicked.append(threading.get_ident())
        worker = threading.Thread(target=backend.deliver,
                                  args=(json.dumps({"type": "notification_clicked"}),))
        worker.start()
        worker.join()
        run_briefly(backend)
        assert clicked == [threading.get_ident()]
    finally:
        backend.close()


def test_a_window_opened_with_the_screen_off_is_resized_when_its_size_comes(monkeypatch):
    # Started with the screen off, a View lays out only when the screen comes
    # on - after create_window gave up waiting. That first size must reach the
    # window as a RESIZE, or what was drawn at no size stays (a blank panel).
    monkeypatch.setattr(AndroidBackend, "_SIZE_TIMEOUT", 0.05)
    bridge, backend = make()
    bridge.child_silent = True
    events = []
    with backend:
        window = backend.create_window(40, 10)
        window.on_event = events.append
        assert window.size_units == (0.0, 0.0) or window.canvas_px is None
        backend.deliver(json.dumps({"type": "resize", "w": 472.0, "h": 65.0}), window.window_id)
        run_briefly(backend)
    assert [e.type for e in events] == [EventType.RESIZE]
    assert window.size_units[1] == pytest.approx(65.0 / backend.base_pixel_size[1])


def test_a_first_size_the_opener_waited_for_is_no_resize():
    bridge, backend = make()
    events = []
    with backend:
        window = backend.create_window(40, 10)
        window.on_event = events.append
        run_briefly(backend)
    assert events == []


def test_a_main_window_opened_with_the_screen_off_is_resized_when_its_size_comes(monkeypatch):
    import threading as _t
    real_wait = _t.Event.wait
    bridge, backend = make(silent=True)
    monkeypatch.setattr(backend._connected, "wait", lambda timeout=None: real_wait(backend._connected, 0.05))
    events = []
    with backend:
        backend.deliver(json.dumps({"type": "resize", "w": 768.0, "h": 432.0}))
        run_briefly(backend, events.append)
    assert [e.type for e in events] == [EventType.RESIZE]


def test_set_base_font_resizes_every_surface_and_moves_the_measure_epoch():
    """View > Font Size in XeFM Pocket: a new base font changes the unit,
    and the main surface and each secondary one get a RESIZE."""
    from puikit import Font
    bridge, backend = make()
    with backend:
        window = backend.create_window(40, 10)
        _drain(backend)
        w0, h0 = backend.base_pixel_size
        epoch = backend._measure_epoch
        units = backend.size_units
        backend.set_base_font(Font(size=24.0, monospace=True))
        w1, h1 = backend.base_pixel_size
        assert w1 > w0 and h1 > h0
        assert backend._measure_epoch == epoch + 1
        assert backend.size_units[0] < units[0]
        events = _drain(backend)
    kinds = [(e[0] is window, e[1].type) if isinstance(e, tuple) else (False, e.type)
             for e in events]
    assert (False, EventType.RESIZE) in kinds
    assert (True, EventType.RESIZE) in kinds


def test_a_button_event_names_the_button_as_reported():
    _, backend = make()
    with backend:
        _pad(backend, "b")
        (event,) = _drain(backend)
    assert event.hints["gamepad"] == "east"
    assert event.hints["gamepad_button"] == "b"
