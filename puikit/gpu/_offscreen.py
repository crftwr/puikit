"""``puikit.gpu.Offscreen``: a render graph drawn to pixels, with no window
(@preview, #308) - for tests, thumbnails and tools.

It is the public way to run a graph offscreen. The device it draws with is
layer 1, internal since PuiKit 1.54, so it is not handed out: what comes back
is pixels.
"""

from __future__ import annotations

from typing import Any, Mapping

from . import TEXTURE_FORMATS, GpuError


class Offscreen:
    """Draws ``graph`` offscreen, frame by frame, on this machine's GPU
    (Metal on macOS, Direct3D 11 on Windows).

    ::

        off = gpu.Offscreen(graph, params={"tint": (255, 160, 64)})
        pixels = off.render(480, 300, time=12.0)       # RGBA rows, top first
        off.set_params(tint=(64, 160, 255))

    The graph keeps its state between calls: what its ``once`` and
    ``change`` passes baked, and its parameters' values. The graph's images
    are loaded before the constructor returns, so every frame has them. Raises
    :class:`~puikit.gpu.GpuError` when this machine has no GPU backend
    (:meth:`available` says so beforehand) or the graph cannot be built.
    """

    def __init__(self, graph: Any, params: "Mapping[str, Any] | None" = None) -> None:
        from ._device import Device, available_backends
        from ._runner import GraphRunner, ParamState
        self.graph = graph
        names = available_backends()
        #: The GPU backend drawing it (``"metal"``, ``"d3d11"``).
        self.backend = names[0] if names else ""
        self._device = Device(self.backend or None)
        self._runner = GraphRunner(graph, ParamState(graph.params, params))
        # Its images decode on a thread; wait, so the first frame has them.
        self._runner.wait_for_images()

    @staticmethod
    def available() -> bool:
        """Whether this machine has a GPU backend to draw with."""
        from ._device import available_backends
        return bool(available_backends())

    def set_params(self, transition: "float | None" = 0.0, **values: Any) -> None:
        """Change parameters for the next frames: at once (``transition`` 0,
        the default), or approached over ``transition`` seconds (``None``:
        each parameter's ``smooth``) of the ``time`` the frames are rendered
        at."""
        self._runner.params.set(values, transition=transition)

    def render(self, width: int, height: int, *, time: float = 0.0, seed: float = 0.0,
               seed_prev: "float | None" = None, seed_mix: float = 1.0, scale: float = 1.0,
               opacity: float = 1.0,
               clear: "tuple[float, float, float, float]" = (0.0, 0.0, 0.0, 0.0),
               format: str = "rgba8unorm") -> bytes:
        """One frame at ``time`` seconds, ``width`` x ``height`` pixels in
        ``format``: its rows, top first, tightly packed. ``seed``,
        ``seed_prev``, ``seed_mix``, ``scale`` (render pixels per point) and
        ``opacity`` are the frame's built-ins, as a backend hands a Scene
        them; ``clear`` is what the screen starts as (transparent)."""
        from ._runner import render
        if format not in TEXTURE_FORMATS:
            raise GpuError(f"format {format!r} is not one of {', '.join(sorted(TEXTURE_FORMATS))}")
        texture = render(self._device, self.graph, int(width), int(height), time=time,
                         format=format, clear=clear, runner=self._runner, seed=seed,
                         seed_prev=seed_prev, seed_mix=seed_mix, scale=scale, opacity=opacity)
        if self._runner.error is not None:
            raise GpuError(self._runner.error)
        return bytes(self._device.read_texture(texture))
