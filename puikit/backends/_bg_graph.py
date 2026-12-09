"""The pass graph of a :class:`~puikit.background.Shader`, resolved for a renderer.

Shared by the Metal (``_metal.py``) and Direct3D 11 (``_d3d_shader.py``)
renderers, so the two agree on what a graph means and only differ in how they
allocate a target, bind an input and draw: :func:`plan` checks the graph and
turns names into slots, :func:`once_work` lays out the bake, and
:func:`pass_uniforms` packs what each pass is told about itself.

A shader with no passes is the single-pass form, planned as one frame pass —
``puikit_bg_fragment`` to the screen with every texture bound by position — so
a renderer has one code path for both.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from ..background import MAX_PASS_INPUTS, SHADER_ENTRY

#: Bytes in ``PassUniforms``: params, target, and one float4 per input slot.
PASS_UNIFORM_BYTES = 16 * (2 + MAX_PASS_INPUTS)

#: Slices of ``once`` passes run per frame while a background bakes: enough to
#: finish a 144-slice volume in about half a second, few enough to hide in a frame.
BAKE_SLICES_PER_FRAME = 8

#: What an input refers to: ``("texture", i)`` is ``Shader.textures[i]``,
#: ``("target", j)`` is ``Plan.targets[j]``.
Ref = "tuple[str, int]"


@dataclass(frozen=True)
class Step:
    """One pass, resolved: ``output`` a target index or ``None`` for the screen."""

    entry: str
    output: "int | None"
    inputs: "tuple[tuple[str, int], ...]"
    params: "tuple[float, ...]"
    once: bool
    vertex: str = ""
    vertices: int = 3
    instances: int = 1
    primitive: str = "triangles"
    blend: str = "replace"
    depth: bool = False
    clear: bool = False


@dataclass(frozen=True)
class Plan:
    targets: tuple
    once: "tuple[Step, ...]"
    frame: "tuple[Step, ...]"
    error: "str | None" = None

    @property
    def entries(self) -> "set[tuple[str, str | None]]":
        """Every (entry, output format) a renderer must build a pipeline for;
        ``None`` is the screen."""
        return {(s.entry, None if s.output is None else self.targets[s.output].format)
                for s in self.once + self.frame}


def functions(step: Step, translated: bool) -> "tuple[str | None, str]":
    """(vertex function or None for the full-screen triangle, fragment
    function) of ``step``. A scene translated from ``source_glsl`` names them
    as the translation does (``_glsl_dialects.stage_function``); a native
    source (MSL, HLSL) defines ``Pass.vertex`` and ``Pass.entry`` itself."""
    if not step.vertex:
        return None, step.entry
    if not translated:
        return step.vertex, step.entry
    from .._glsl_dialects import stage_function
    screen = step.output is None
    stage = "points" if step.primitive == "points" else "vertex"
    return stage_function(step.vertex, screen, stage), stage_function(step.entry, screen, "mesh")


def pipeline_key(plan_: "Plan", step: Step, translated: bool) -> tuple:
    """What a pipeline (state) for ``step`` depends on: its functions, the
    output's format (``None`` the screen) and depth buffer, and its blend."""
    vertex, fragment = functions(step, translated)
    target = None if step.output is None else plan_.targets[step.output]
    return (vertex, fragment, None if target is None else target.format,
            bool(target is not None and getattr(target, "depth", False) and not target.is_3d),
            step.blend if step.vertex else "replace")


def step_label(plan_: "Plan", step: Step) -> str:
    """What a pass is called in a GPU capture and in the pass times
    (_pass_times): ``entry -> target``, ``vertex/entry -> target`` for a
    geometry pass, ``screen`` for the frame's own output."""
    name = "screen" if step.output is None else plan_.targets[step.output].name
    return f"{step.vertex}/{step.entry} -> {name}" if step.vertex else f"{step.entry} -> {name}"


def frame_labels(plan_: "Plan") -> "list[str]":
    """:func:`step_label` of each frame pass, numbered (``#1``, ``#2``) where
    two passes would be called alike, so each keeps a time of its own."""
    labels = [step_label(plan_, step) for step in plan_.frame]
    seen: "dict[str, int]" = {}
    out = []
    for label in labels:
        if labels.count(label) > 1:
            seen[label] = seen.get(label, 0) + 1
            label = f"{label} #{seen[label]}"
        out.append(label)
    return out


def _failed(error: str) -> Plan:
    return Plan((), (), (), error)


def plan(shader) -> Plan:
    """Check ``shader``'s graph and resolve it. A graph that does not hold
    together comes back with ``error`` set and nothing to run."""
    textures = tuple(getattr(shader, "textures", ()) or ())
    targets = tuple(getattr(shader, "targets", ()) or ())
    passes = tuple(getattr(shader, "passes", ()) or ())
    if not passes:
        if targets:
            return _failed("targets without passes")
        step = Step(SHADER_ENTRY, None, tuple(("texture", i) for i in range(len(textures))),
                    (0.0,) * 4, False)
        return Plan((), (), (step,))

    names: "dict[str, tuple[str, int]]" = {}
    for i, tex in enumerate(textures):
        if tex.name:
            if tex.name in names:
                return _failed(f"texture name {tex.name!r} repeats")
            names[tex.name] = ("texture", i)
    for j, target in enumerate(targets):
        if not target.name:
            return _failed("a target has no name")
        if target.name in names:
            return _failed(f"name {target.name!r} repeats")
        names[target.name] = ("target", j)

    baked: "set[int]" = set()       # targets a once pass wrote
    written: "set[int]" = set()     # targets written before the frame pass at hand
    once, frame = [], []
    for k, p in enumerate(passes):
        last = k == len(passes) - 1
        where = f"pass {k} ({p.entry})"
        if p.output is None:
            if not last or p.once:
                return _failed(f"{where}: only the last pass draws to the screen")
            out = None
        else:
            if last:
                return _failed(f"{where}: the last pass must draw to the screen")
            ref = names.get(p.output)
            if ref is None or ref[0] != "target":
                return _failed(f"{where}: no target named {p.output!r}")
            out = ref[1]
        if len(p.inputs) > MAX_PASS_INPUTS:
            return _failed(f"{where}: more than {MAX_PASS_INPUTS} inputs")
        refs = []
        for name in p.inputs:
            ref = names.get(name)
            if ref is None:
                return _failed(f"{where}: no texture or target named {name!r}")
            if ref[0] == "target":
                if ref[1] == out:
                    return _failed(f"{where}: reads its own output {name!r}")
                ready = baked if p.once else baked | written
                if ref[1] not in ready:
                    return _failed(f"{where}: reads {name!r} before any pass writes it")
            refs.append(ref)
        if p.once:
            if targets[out].size is None:
                return _failed(f"{where}: a once pass needs a target with an absolute size")
            baked.add(out)
        elif out is not None:
            if out in baked:
                return _failed(f"{where}: writes {p.output!r}, which a once pass baked")
            written.add(out)
        (once if p.once else frame).append(Step(
            p.entry, out, tuple(refs), p.params, p.once,
            getattr(p, "vertex", ""), getattr(p, "vertices", 3), getattr(p, "instances", 1),
            getattr(p, "primitive", "triangles"), getattr(p, "blend", "replace"),
            getattr(p, "depth", False), getattr(p, "clear", False)))
    return Plan(targets, tuple(once), tuple(frame))


def once_work(plan_: Plan) -> "list[tuple[Step, int]]":
    """Every (step, slice) the bake runs, in order: one per slice of a 3D output,
    one for a 2D one."""
    work = []
    for step in plan_.once:
        depth = plan_.targets[step.output].extent(1, 1)[2]
        work.extend((step, z) for z in range(depth))
    return work


def pass_uniforms(step: Step, output: "tuple[int, int, int]", slice_: int,
                  inputs: "list[tuple[int, int, int]]") -> bytes:
    """Pack ``PassUniforms`` (see the preludes) for one draw."""
    values = [*step.params, float(output[0]), float(output[1]), float(output[2]),
              float(slice_)]
    for i in range(MAX_PASS_INPUTS):
        # (width, height, depth[, fraction in use]): see PassUniforms.inputs.
        w, h, d, *used = inputs[i] if i < len(inputs) else (0, 0, 0, 0.0)
        values += [float(w), float(h), float(d), float(used[0]) if used else 1.0]
    return struct.pack(f"{len(values)}f", *values)
