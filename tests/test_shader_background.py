"""The Shader background kind: the descriptor, the uniform contract, and the
Metal renderer.

The renderer tests run headless — MetalBackground can draw to an offscreen texture
as readily as to a layer, so the GPU path is exercised and its output inspected
without ever opening a window. They skip where Metal is unavailable.
"""

import dataclasses
import gc
import re
from collections import Counter
from pathlib import Path

import pytest

from puikit import Pass, Shader, Target
from puikit.background import SHADER_ENTRY, SHADER_PRELUDE
from puikit.backends import _metal
from puikit.backends._metal import HAVE_METAL, MetalBackground, UNIFORM_BYTES
from puikit.backends.memory_backend import MemoryBackend
from puikit import PROFILE_TUI

pytestmark_metal = pytest.mark.skipif(not HAVE_METAL, reason="Metal unavailable")

#: A shader that paints the ink color everywhere — the simplest way to prove a
#: uniform reached the GPU, since the output pixel *is* the uniform.
FLAT_INK = """
fragment float4 puikit_bg_fragment(float4 pos [[position]],
                                   constant BackgroundUniforms &u [[buffer(0)]]) {
    return float4(u.ink.rgb, 1.0);
}
"""

#: Paints a horizontal gradient, so the output varies across the frame.
GRADIENT = """
fragment float4 puikit_bg_fragment(float4 pos [[position]],
                                   constant BackgroundUniforms &u [[buffer(0)]]) {
    float2 uv = pos.xy / u.resolution;
    return float4(uv.x, uv.y, 0.5, 1.0);
}
"""

#: Encodes the time uniform into the red channel, to prove animation is driven.
TIME_RAMP = """
fragment float4 puikit_bg_fragment(float4 pos [[position]],
                                   constant BackgroundUniforms &u [[buffer(0)]]) {
    return float4(fract(u.time), 0.0, 0.0, 1.0);
}
"""


#: Fills a window-sized target and shows it, the shape of a scene that rebuilds
#: its targets when the window changes size.
SIZED_TARGET_MSL = """
fragment float4 fill(float4 pos [[position]]) { return float4(0.5); }
fragment float4 show(float4 pos [[position]], texture2d<float> half_ [[texture(0)]],
                     sampler s [[sampler(0)]]) {
    return half_.sample(s, float2(0.5));
}
"""


#: How many more objects may be alive after the second half of a run than after
#: the first. Each half makes dozens of them, so a leak is well past this.
OBJECT_SLACK = 3


def _sized_target_shader():
    return Shader(source=SIZED_TARGET_MSL, targets=(Target("half", scale=1.0),),
                  passes=(Pass("fill", "half"), Pass("show", inputs=("half",))))


class _TrackedMaker:
    """Stands in for a Metal object that makes others, weakly recording what each
    ``new*`` call returns. The runtime cannot list an object's instances, but a
    weak reference to each one says whether it is still alive."""

    def __init__(self, real, log):
        self._real, self._log = real, log

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if not name.startswith("new"):
            return attr

        def make(*args):
            import objc
            result = attr(*args)
            made = result[0] if isinstance(result, tuple) else result
            if made is None:
                return result
            self._log.append((name, objc.WeakRef(made)))
            if name.startswith("newLibrary"):
                # A library makes the shader functions.
                return _TrackedMaker(made, self._log), result[1]
            return result
        return make


def _live(log):
    """How many logged objects are still alive, by the ``new*`` call that made them."""
    gc.collect()
    return Counter(name for name, ref in log if ref() is not None)


def _pixel(texture, x=0, y=0):
    """One pixel as (r, g, b, a), 0..255. The texture is BGRA, so unswizzle."""
    px = MetalBackground.texture_pixels(texture)
    w = int(texture.width())
    i = (y * w + x) * 4
    b, g, r, a = px[i], px[i + 1], px[i + 2], px[i + 3]
    return (r, g, b, a)


# --- the descriptor ------------------------------------------------------------

class TestDescriptor:

    def test_defaults(self):
        s = Shader(source="x")
        assert s.speed == 1.0 and s.opacity == 1.0
        assert s.ink is None and s.backdrop is None
        assert not s.is_noop
        # Holding the last frame is the default rest state: it is what every
        # backend did before the field existed, and it is right for any scene whose
        # frames are composed images rather than pure motion.
        assert s.idle == "freeze" and not s.fades_when_idle

    def test_idle_fade_is_opt_in_per_scene(self):
        assert Shader(source="x", idle="fade").fades_when_idle

    def test_an_unknown_idle_mode_holds_the_frame(self):
        # A typo costs the fade, not the background.
        assert Shader(source="x", idle="dissolve").idle == "freeze"

    def test_opacity_is_clamped(self):
        assert Shader(source="x", opacity=5.0).opacity == 1.0
        assert Shader(source="x", opacity=-1.0).opacity == 0.0

    def test_is_noop(self):
        # No source and full transparency both mean "draws nothing", so the
        # backend can drop the background without inspecting the shader.
        assert Shader(source="").is_noop
        assert Shader(source="x", opacity=0.0).is_noop
        assert not Shader(source="x", opacity=0.01).is_noop

    def test_frozen(self):
        with pytest.raises(Exception):
            Shader(source="x").speed = 2.0  # type: ignore[misc]

    def test_program_prepends_the_prelude(self):
        # The app writes only a fragment function; the uniform struct and vertex
        # stage come from the prelude, so an app shader cannot break them.
        s = Shader(source=FLAT_INK)
        assert s.program.startswith(SHADER_PRELUDE)
        assert FLAT_INK in s.program
        assert "puikit_bg_vertex" in s.program
        assert "BackgroundUniforms" in s.program

    def test_it_is_a_distinct_background_kind(self):
        # The backend dispatches on type: a shader takes the GPU layer path, a
        # wallpaper is drawn by the UI render pass.
        from puikit import Wallpaper
        assert not isinstance(Shader(source="x"), Wallpaper)
        assert {f.name for f in dataclasses.fields(Shader)} == {
            "source", "speed", "opacity", "ink", "backdrop", "resolution_scale",
            "source_hlsl", "source_glsl", "idle", "textures", "frame_rate", "targets", "passes",
            "pixel_density", "label", "adaptive_scale"}

    def test_resolution_scale_is_clamped_above_zero(self):
        # Zero would ask for a zero-sized drawable, which is an error rather than
        # a cheap frame, so the floor is deliberately not 0.
        assert Shader(source="x", resolution_scale=0.0).resolution_scale == 0.1
        assert Shader(source="x", resolution_scale=-3).resolution_scale == 0.1
        assert Shader(source="x", resolution_scale=9).resolution_scale == 1.0
        assert Shader(source="x").resolution_scale == 1.0


# --- capability gating ---------------------------------------------------------

class TestCapability:

    def test_tui_does_not_support_it(self):
        assert not PROFILE_TUI.supports("background_shader")

    def test_unknown_capability_defaults_to_unsupported(self):
        # Backends that never heard of the capability report False rather than
        # raising, which is what lets this ship without touching every profile.
        assert not MemoryBackend().capabilities.supports("background_shader")

    def test_setting_one_without_the_capability_is_a_safe_noop(self):
        MemoryBackend().set_background(Shader(source=FLAT_INK))

    def test_macos_declares_it_when_metal_is_present(self):
        mb = pytest.importorskip("puikit.backends.macos_backend")
        supported = mb.MacOSBackend().capabilities.supports("background_shader")
        assert supported == (HAVE_METAL and mb.CAMetalLayer is not None)


class TestFrameRate:
    """A shader must drive the frame timer at the animation rate.

    It is the one animated thing that does *not* repaint the UI, which makes it
    easy to leave out of the "is anything animating?" test — and the symptom is
    subtle: it still animates, just at the 10Hz idle-poll rate. Per-frame cost
    looks identical either way, so only the achieved rate reveals it.
    """

    def _backend(self, background):
        mb = pytest.importorskip("puikit.backends.macos_backend")
        be = mb.MacOSBackend()
        be._background = background
        return be

    def _wants_fast(self, be):
        return (bool(be._animations) or be._roll_active()
                or isinstance(be._background, Shader))

    def test_a_shader_asks_for_the_animation_rate(self):
        assert self._wants_fast(self._backend(Shader(source=FLAT_INK)))

    def test_a_static_background_does_not(self):
        # A wallpaper never changes and no background at all needs nothing, so
        # neither should hold the timer at 60Hz.
        from puikit import Wallpaper
        assert not self._wants_fast(self._backend(None))
        assert not self._wants_fast(self._backend(Wallpaper(image="x.png")))

    def test_the_two_rates_are_what_they_claim(self):
        mb = pytest.importorskip("puikit.backends.macos_backend")
        assert mb.MacOSBackend._ANIM_INTERVAL == pytest.approx(1 / 60.0)
        assert mb.MacOSBackend._IDLE_TICK_INTERVAL == pytest.approx(1 / 10.0)


# --- the Metal renderer --------------------------------------------------------

@pytestmark_metal
class TestRenderer:

    def test_uniform_buffer_is_16_byte_aligned(self):
        # The struct ends in two float4s, which Metal aligns to 16 bytes; the
        # packing in _metal.py and the struct in the prelude must agree.
        assert UNIFORM_BYTES % 16 == 0

    def test_compiles_and_draws(self):
        r = MetalBackground()
        assert r.available
        assert r.set_shader(Shader(source=GRADIENT))
        assert r.error is None
        tex = r.render_to_texture(64, 32, 0.0)
        assert tex is not None
        px = MetalBackground.texture_pixels(tex)
        assert len({bytes(px[i:i + 4]) for i in range(0, len(px), 4)}) > 2

    def test_ink_uniform_reaches_the_shader(self):
        # The whole point of the uniform block: a scene stays on-palette because
        # the theme's colors arrive as uniforms. Painting ink flat lets us read
        # the uniform straight back out of the framebuffer.
        r = MetalBackground()
        assert r.set_shader(Shader(source=FLAT_INK, ink=(200, 224, 245)))
        rgb = _pixel(r.render_to_texture(8, 8, 0.0))[:3]
        assert all(abs(a - b) <= 1 for a, b in zip(rgb, (200, 224, 245))), rgb

    def test_time_uniform_advances(self):
        r = MetalBackground()
        assert r.set_shader(Shader(source=TIME_RAMP))
        first = _pixel(r.render_to_texture(8, 8, 0.0))[0]
        later = _pixel(r.render_to_texture(8, 8, 0.5))[0]
        assert first != later

    def test_speed_scales_time(self):
        # speed multiplies the time uniform, so speed=0 freezes the scene — the
        # same contract the segment scenes honour.
        frozen = MetalBackground()
        assert frozen.set_shader(Shader(source=TIME_RAMP, speed=0.0))
        assert (_pixel(frozen.render_to_texture(8, 8, 0.0))[0]
                == _pixel(frozen.render_to_texture(8, 8, 9.0))[0])

    def test_backdrop_is_the_clear_color(self):
        # A shader that discards nothing still needs a defined clear, and it must
        # be the theme backdrop so a light theme does not flash dark.
        r = MetalBackground()
        transparent = """
fragment float4 puikit_bg_fragment(float4 pos [[position]],
                                   constant BackgroundUniforms &u [[buffer(0)]]) {
    return float4(u.backdrop.rgb, 1.0);
}
"""
        assert r.set_shader(Shader(source=transparent, backdrop=(16, 30, 50)))
        rgb = _pixel(r.render_to_texture(8, 8, 0.0))[:3]
        assert all(abs(a - b) <= 1 for a, b in zip(rgb, (16, 30, 50))), rgb

    def test_bad_source_fails_without_raising(self):
        # A shader with a typo must cost a blank background and an error string,
        # not a crash in the middle of a theme switch.
        r = MetalBackground()
        assert not r.set_shader(Shader(source="this is not MSL"))
        assert r.error and "error" in r.error.lower()
        assert r.render_to_texture(8, 8, 0.0) is None

    def test_source_missing_the_entry_point_is_rejected(self):
        r = MetalBackground()
        ok = r.set_shader(Shader(source="""
fragment float4 wrongly_named(float4 pos [[position]],
                              constant BackgroundUniforms &u [[buffer(0)]]) {
    return u.ink;
}
"""))
        assert not ok
        assert SHADER_ENTRY in (r.error or "")

    def test_recompiles_only_when_the_source_changes(self):
        # A theme switch that keeps the same shader must not pay the Metal
        # compiler again; only new source does.
        r = MetalBackground()
        assert r.set_shader(Shader(source=FLAT_INK, ink=(10, 20, 30)))
        first = r._pipes[(None, SHADER_ENTRY, None, False, "replace")]
        assert r.set_shader(Shader(source=FLAT_INK, ink=(200, 100, 50)))
        assert r._pipes[(None, SHADER_ENTRY, None, False, "replace")] is first   # same source: pipeline reused
        assert _pixel(r.render_to_texture(8, 8, 0.0))[:3] == (200, 100, 50)
        assert r.set_shader(Shader(source=GRADIENT))
        assert r._pipes[(None, SHADER_ENTRY, None, False, "replace")] is not first   # new source: recompiled

    def test_render_without_a_shader_is_a_noop(self):
        assert MetalBackground().render_to_texture(8, 8, 0.0) is None


@pytestmark_metal
class TestNewObjectsAreOwned:
    """A Metal ``new*`` result is released with its Python reference (xefm#852)."""

    def test_every_new_call_is_declared(self):
        source = Path(_metal.__file__).read_text(encoding="utf-8")
        called = {name.replace("_", ":").encode()
                  for name in re.findall(r"\.(new[A-Z]\w*)\(", source)}
        assert called == set(_metal._NEW_SELECTORS)

    def _tracked(self):
        """A renderer on the sized-target scene, and the log of what it creates."""
        log = []
        r = MetalBackground()
        r._device = _TrackedMaker(r._device, log)
        assert r.set_shader(_sized_target_shader()), r.error
        return r, log

    def _draw(self, r, sizes):
        import objc
        for size in sizes:
            with objc.autorelease_pool():
                r.render_to_texture(size, size, 0.0)

    # Each test compares two later counts instead of naming one: what a healthy
    # scene keeps alive is Metal's business, and only growth is a leak. The slack
    # is for the odd object Metal lets go of a moment after a frame completes.

    def test_drawing_frames_does_not_accumulate_objects(self):
        r, log = self._tracked()
        self._draw(r, [16] * 20)
        before = _live(log)
        self._draw(r, [16] * 20)
        grown = _live(log) - before
        assert grown.total() <= OBJECT_SLACK, grown

    def test_resizing_does_not_accumulate_objects(self):
        r, log = self._tracked()
        self._draw(r, range(16, 36))
        before = _live(log)
        self._draw(r, range(36, 56))
        grown = _live(log) - before
        assert grown.total() <= OBJECT_SLACK, grown

    def test_switching_shaders_does_not_accumulate_objects(self):
        r, log = self._tracked()

        def switch():
            for shader in (Shader(source=GRADIENT), _sized_target_shader()) * 5:
                assert r.set_shader(shader), r.error
                self._draw(r, [16])

        switch()
        before = _live(log)
        switch()
        grown = _live(log) - before
        assert grown.total() <= OBJECT_SLACK, grown


class TestPixelDensity:
    """Shader.pixel_density: a render scale in points, not in display pixels."""

    def test_unset_keeps_the_resolution_scale(self):
        s = Shader(source="x", resolution_scale=0.5)
        assert s.render_scale(2.0) == s.render_scale(1.0) == 0.5

    def test_a_density_renders_alike_on_every_display(self):
        s = Shader(source="x", resolution_scale=0.5, pixel_density=1.0)
        assert s.render_scale(2.0) == 0.5          # Retina: half, as before
        assert s.render_scale(1.0) == 1.0          # standard: full, the same render
        assert s.render_scale(1.5) == pytest.approx(2 / 3)

    def test_the_display_caps_it(self):
        assert Shader(source="x", pixel_density=3.0).render_scale(2.0) == 1.0
        assert Shader(source="x", pixel_density=0.01).render_scale(2.0) == 0.1

    def test_negative_is_unset(self):
        assert Shader(source="x", pixel_density=-1).pixel_density == 0.0


@pytest.mark.skipif(not HAVE_METAL, reason="Metal unavailable")
def test_the_pixel_scale_uniform_reaches_the_shader():
    r = MetalBackground()
    assert r.set_shader(Shader(source="""
fragment float4 puikit_bg_fragment(float4 pos [[position]],
                                   constant BackgroundUniforms &u [[buffer(0)]]) {
    return float4(u.pixel_scale / 4.0, 0.0, 0.0, 1.0);
}
"""))
    assert abs(_pixel(r.render_to_texture(4, 4, 0.0, pixel_scale=2.0))[0] - 128) <= 1


class TestShaderCacheDir:
    """Where the Direct3D backend keeps compiled shaders (puikit.background)."""

    def test_the_app_chooses_the_folder(self, monkeypatch, tmp_path):
        from puikit import background
        monkeypatch.delenv("PUIKIT_SHADER_CACHE", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setattr(background, "_shader_cache_dir", None)
        assert background.shader_cache_dir() == tmp_path / "local" / "PuiKit" / "shader-cache"
        background.set_shader_cache_dir(tmp_path / "app")
        assert background.shader_cache_dir() == tmp_path / "app"
        background.set_shader_cache_dir(None)
        assert background.shader_cache_dir() == tmp_path / "local" / "PuiKit" / "shader-cache"

    def test_the_environment_wins(self, monkeypatch, tmp_path):
        from puikit import background
        monkeypatch.setattr(background, "_shader_cache_dir", tmp_path / "app")
        monkeypatch.setenv("PUIKIT_SHADER_CACHE", str(tmp_path / "env"))
        assert background.shader_cache_dir() == tmp_path / "env"
        monkeypatch.setenv("PUIKIT_SHADER_CACHE", "off")
        assert background.shader_cache_dir() is None

    def test_no_default_without_localappdata(self, monkeypatch):
        from puikit import background
        monkeypatch.delenv("PUIKIT_SHADER_CACHE", raising=False)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        monkeypatch.setattr(background, "_shader_cache_dir", None)
        assert background.shader_cache_dir() is None
