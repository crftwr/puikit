"""The foreground: a scene over the UI and its post effect (set_foreground),
and each scene's share of the GPU (set_scene_budget)."""
import sys

import pytest

from puikit import Shader
from puikit.backends import _render_scale as rs
from puikit.backends._render_scale import ScaleCalibration
from puikit.backends.memory_backend import MemoryBackend

# Discards the left half, draws the right half opaque: what the left half is
# cleared to shows through.
HALF = """
fragment float4 puikit_bg_fragment(float4 pos [[position]],
                                   constant BackgroundUniforms &u [[buffer(0)]]) {
    if (pos.x < u.resolution.x * 0.5) discard_fragment();
    return float4(0.2, 0.4, 0.6, 1.0);
}
"""


def test_the_base_backend_takes_both_calls_and_does_nothing():
    b = MemoryBackend()
    b.set_foreground(Shader(source=HALF))
    b.set_scene_budget(background=0.1, foreground=0.5)
    assert not b.capabilities.supports("foreground_shader")


# --- the budget -------------------------------------------------------------

def test_a_calibration_measures_against_its_own_budget():
    cal = ScaleCalibration(budget=0.5)
    cal.begin(("s", 1, 1), fade_in=True, now=0.0)
    cal.record(1.0, 30, 0.1)
    assert cal.allowed == pytest.approx(0.5 * 1000 / 30)
    assert ScaleCalibration().budget == rs.BUDGET == 0.25


def test_a_new_budget_measures_the_scene_again():
    cal = ScaleCalibration()
    cal.begin(("s", 1, 1), fade_in=True, now=0.0, adaptive=False)   # decided at once
    assert not cal.measuring
    cal.set_budget(0.1)
    assert cal.budget == 0.1 and cal.key != ("s", 1, 1)
    cal.begin(("s", 1, 1), fade_in=True, now=1.0)
    assert cal.measuring                     # measured again, against 10 %
    cal.set_budget(5.0)
    assert cal.budget == 1.0                 # clamped


def test_a_budget_before_any_scene_does_not_invent_one():
    cal = ScaleCalibration()
    cal.reset()
    cal.set_budget(0.5)
    assert cal.pending


# --- macOS ------------------------------------------------------------------

def _macos():
    mb = pytest.importorskip("puikit.backends.macos_backend")
    if not mb._HAS_METAL or mb.CAMetalLayer is None:
        pytest.skip("Metal unavailable")
    return mb


def _pixel(texture, x, y):
    from puikit.backends._metal import MetalBackground
    px = MetalBackground.texture_pixels(texture)
    i = (y * int(texture.width()) + x) * 4
    b, g, r, a = px[i], px[i + 1], px[i + 2], px[i + 3]
    return (r, g, b, a)


def test_a_transparent_renderer_clears_to_nothing_not_to_the_backdrop():
    mb = _macos()
    from puikit.backends._metal import MetalBackground
    scene = Shader(source=HALF, backdrop=(200, 0, 0))
    opaque, clear = MetalBackground(), MetalBackground()
    clear.transparent = True
    for r in (opaque, clear):
        assert r.set_shader(scene)
    assert _pixel(opaque.render_to_texture(16, 8, 0.0), 2, 4) == (200, 0, 0, 255)
    assert _pixel(clear.render_to_texture(16, 8, 0.0), 2, 4) == (0, 0, 0, 0)
    assert _pixel(clear.render_to_texture(16, 8, 0.0), 12, 4)[3] == 255   # the scene


def _with_container(mb):
    from AppKit import NSView
    from Foundation import NSMakeRect
    be = mb.MacOSBackend()
    be._container = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._view = mb._PuiKitView.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 100))
    be._container.addSubview_(be._view)
    return be


def test_macos_declares_the_foreground_with_the_background():
    mb = _macos()
    caps = mb.MacOSBackend().capabilities
    assert caps.supports("foreground_shader") == caps.supports("background_shader")


def test_macos_puts_the_foreground_over_the_ui_and_the_post_effect():
    mb = _macos()
    from puikit import PostEffect
    be = _with_container(mb)
    be.set_post_effect(PostEffect(scanline=0.3))
    be.set_foreground(Shader(source=HALF))
    layer = be._fg_layer
    assert layer is not None and layer.superlayer() is be._container.layer()
    assert not layer.isOpaque()
    assert layer.zPosition() > be._fx_layer.zPosition() > be._view.layer().zPosition()
    assert be._fg_metal.transparent
    assert be._fg_motion.running                       # its tick is armed
    be.set_foreground(None)
    assert be._fg_layer is None and layer.superlayer() is None
    assert be._foreground_tick() is False              # and retires


def test_macos_a_foreground_set_before_the_window_waits_for_it():
    mb = _macos()
    be = mb.MacOSBackend()
    be.set_foreground(Shader(source=HALF))
    assert be._foreground is not None and be._fg_layer is None
    assert not be._fg_motion.running


def test_macos_the_foreground_keeps_the_container_layered():
    """Dropping a background's layer gives up the container's layer backing -
    not while the foreground lives in it."""
    mb = _macos()
    from Quartz import CALayer
    be = _with_container(mb)
    be.set_foreground(Shader(source=HALF))
    be._metal_layer = CALayer.layer()
    be._container.layer().insertSublayer_atIndex_(be._metal_layer, 0)
    be._drop_shader_layer()
    assert be._fg_layer.superlayer() is be._container.layer()


def test_macos_each_scene_has_its_own_budget():
    mb = _macos()
    be = mb.MacOSBackend()
    be.set_scene_budget(background=0.1, foreground=0.4)
    assert be._bg_scale.budget == 0.1 and be._fg_scale.budget == 0.4


# --- Windows ----------------------------------------------------------------

HALF_HLSL = """
float4 puikit_bg_fragment(float4 pos : SV_Position) : SV_Target {
    if (pos.x < resolution.x * 0.5) discard;
    return float4(0.2, 0.4, 0.6, 1.0);
}
"""


def _d3d():
    if sys.platform != "win32":
        pytest.skip("Windows only")
    from puikit.backends._d3d_shader import HAVE_D3D_SHADER, D3DShaderBackground
    if not HAVE_D3D_SHADER:
        pytest.skip("D3D shader support unavailable")
    return D3DShaderBackground


def test_windows_a_transparent_renderer_clears_to_nothing():
    D3D = _d3d()
    scene = Shader(source="", source_hlsl=HALF_HLSL, backdrop=(200, 0, 0))
    opaque, clear = D3D(), D3D()
    clear.transparent = True
    try:
        for r in (opaque, clear):
            assert r.set_shader(scene)
        px = opaque.render_pixels(16, 8, 0.0)
        assert (px[(4 * 16 + 2) * 4 + 2], px[(4 * 16 + 2) * 4 + 3]) == (200, 255)   # backdrop
        px = clear.render_pixels(16, 8, 0.0)
        assert bytes(px[(4 * 16 + 2) * 4:(4 * 16 + 2) * 4 + 4]) == b"\0\0\0\0"
        assert px[(4 * 16 + 12) * 4 + 3] == 255                                   # the scene
    finally:
        opaque.close()
        clear.close()


def test_windows_declares_the_foreground_with_the_background():
    if sys.platform != "win32":
        pytest.skip("Windows only")
    from puikit.backends.windows_backend import WindowsBackend
    caps = WindowsBackend().capabilities
    assert caps.supports("foreground_shader") == caps.supports("background_shader")


def test_windows_the_foreground_before_a_device_waits_for_it():
    if sys.platform != "win32":
        pytest.skip("Windows only")
    from puikit.backends.windows_backend import WindowsBackend
    be = WindowsBackend()
    be.set_foreground(Shader(source="", source_hlsl=HALF_HLSL))
    assert be._foreground is not None and be._fg_d3d is None
    be.set_scene_budget(background=0.1, foreground=0.4)
    assert be._bg_scale.budget == 0.1 and be._fg_scale.budget == 0.4
    be.set_foreground(None)
    assert be._foreground is None


# --- web ----------------------------------------------------------------------

GLSL = "vec4 puikit_bg_fragment(vec2 pos){ return vec4(0.2, 0.4, 0.6, 1.0) * 0.5; }"


def _web():
    import json
    from puikit.backends.web_backend import WebBackend

    class FakeServer:
        def __init__(self):
            self.msgs = []

        def send(self, text):
            self.msgs.append(json.loads(text))
            return True

    b = WebBackend()
    b._server = FakeServer()
    return b


def test_web_sends_the_foreground_as_its_own_message():
    b = _web()
    assert b.capabilities.supports("foreground_shader")
    b.set_foreground(Shader(source="msl", source_glsl=GLSL, frame_rate=30.0))
    msg = b._server.msgs[-1]
    assert msg["type"] == "foreground" and msg["kind"] == "shader"
    assert msg["source"].startswith("#version 300 es") and msg["frame_rate"] == 30.0
    assert not [m for m in b._server.msgs if m.get("type") == "background"]   # apart
    b.set_foreground(None)
    assert b._server.msgs[-1] == {"type": "foreground", "kind": "none"}


def test_web_sends_the_budget_and_resends_both_on_a_reload():
    b = _web()
    b.set_scene_budget(background=0.1, foreground=0.4)
    assert b._server.msgs[-1] == {"type": "budget", "background": 0.1, "foreground": 0.4}
    b.set_foreground(Shader(source="msl", source_glsl=GLSL))
    b._server.msgs.clear()
    b._on_connect()
    types = [m["type"] for m in b._server.msgs]
    assert "foreground" in types and "budget" in types


def test_android_does_not_claim_a_foreground_yet():
    from puikit.backends.android_backend import PROFILE_ANDROID
    assert not PROFILE_ANDROID.supports("foreground_shader")
